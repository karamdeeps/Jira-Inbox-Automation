"""Kubernetes alert channels (#uk-k8s-alerts, #us_k8s_alerts) -> per-app live status.

Only three things matter here: a new image tag rolled out (Keel), CPU throttling, and memory trouble
(Alertmanager). Everything else in those channels (HPA maxed, pod not ready, etcd...) is ignored.
"""
import re
from datetime import datetime, timedelta, timezone

from logs import iso, slack_link, unslack

KEEP_EVENTS = 6
TAG_FRESH = timedelta(hours=2)    # a "new tag" marker shows this long after the rollout
ALERT_STALE = timedelta(hours=4)  # firing alert with no repeat and no RESOLVED this long: assume it cleared
BACKFILL = timedelta(hours=6)     # first read of a channel: enough to catch alerts still firing
ROLLOUT = timedelta(minutes=10)   # Keel updates of one app within this window are one rollout
APP_TTL = timedelta(days=30)      # quiet apps with nothing firing are forgotten after this
APP_CAP = 500                     # namespaces come from Slack text; cap so state can't grow without limit

ALERT_RX = re.compile(r"\[(FIRING|RESOLVED)(?::\d+)?\]\s*([A-Za-z0-9_]+)")
KEEL_RX = re.compile(r"updated deployment\s+([\w.-]+)/([\w.-]+)\s+(\S+?)\s*(?:->|-&gt;|→)\s*(\S+)", re.I)
FIELD_RX = re.compile(r"\*?(Namespace|Summary|Description):\*?[ \t]*([^\n]*)")


def blank():
    return {"apps": {}, "cursors": {}, "seq": 0, "error": "", "last": None}


def cluster_of(channel):
    m = re.match(r"(uk|us|eu)\b|^(uk|us|eu)[_-]", channel, re.I)
    return (m.group(1) or m.group(2)).upper() if m else channel


def app_of(ns):
    """prod-api-server-app-ns -> api-server; empty / system namespaces -> cluster."""
    if not ns or ns in ("kube-system", "grafana-prometheus", "monitoring"):
        return "cluster"
    return re.sub(r"-app-ns$|-ns$", "", re.sub(r"^(?:(?:uk|us|eu)-)?prod-", "", ns)) or ns


def message_text(m):
    """Alertmanager puts everything in attachments (title + text), Keel in text; blocks as a fallback."""
    parts = [m.get("text") or ""]
    for a in m.get("attachments") or []:
        parts += [a.get("pretext") or "", a.get("title") or "", a.get("text") or a.get("fallback") or ""]
        parts += [f"*{f.get('title')}:* {f.get('value')}" for f in a.get("fields") or []]
    for b in m.get("blocks") or []:
        t = b.get("text")
        if isinstance(t, dict):
            parts.append(t.get("text") or "")
        parts += [f.get("text") or "" for f in b.get("fields") or [] if isinstance(f, dict)]
    return unslack("\n".join(p for p in parts if p))


def kind_of(alert, desc):
    a = alert.lower()
    if "cpu" in a:
        return "cpu"
    if "memory" in a or "oom" in a or "oomkilled" in desc.lower():
        return "mem"
    return None


def parse(text):
    """-> list of events: {kind: tag|cpu|mem, firing, app, ns, alert, what}."""
    out = []
    for ns, dep, old, new in KEEL_RX.findall(text):
        out.append({"kind": "tag", "firing": True, "app": app_of(ns), "ns": ns, "alert": dep,
                    "what": f"{dep} {old} to {new}", "version": new})
    if out:
        return out
    m = ALERT_RX.search(text)
    if not m:
        return out
    f = {k.lower(): v.strip() for k, v in FIELD_RX.findall(text)}
    kind = kind_of(m.group(2), f.get("description", ""))
    if not kind:
        return out
    desc = f.get("description", "")
    pct = re.search(r"([\d.]+%) throttling", desc)
    ctr = re.search(r"for container (\S+)", desc)
    what = " in ".join(x for x in (pct.group(1) + " throttled" if pct else "", ctr.group(1) if ctr else "") if x)
    out.append({"kind": kind, "firing": m.group(1) == "FIRING", "app": app_of(f.get("namespace", "")),
                "ns": f.get("namespace", ""), "alert": m.group(2), "what": what or f.get("summary", "") or m.group(2)})
    return out


def ingest(K, cluster, ev, at, link):
    """Update one app's status. Returns True when a new event was recorded (worth a notification)."""
    key = f"{cluster}|{ev['app']}"
    a = K["apps"].setdefault(key, {"cluster": cluster, "app": ev["app"], "cpu": {}, "mem": {}, "tag": None, "events": []})
    stamp = iso(at)
    if ev["kind"] == "tag":
        t = a["tag"]
        if t and t["version"] == ev["version"] and at - datetime.fromisoformat(t["at"]) < ROLLOUT:
            if ev["alert"] not in t["deploys"]:  # same rollout, another deployment of the app (worker, beat...)
                t["deploys"].append(ev["alert"])
                a["events"][0]["what"] = f"{len(t['deploys'])} deployments to {ev['version']}"
            return False
        a["tag"] = {"version": ev["version"], "at": stamp, "deploys": [ev["alert"]], "link": link}
    else:
        active = a[ev["kind"]]
        akey = f"{ev['alert']}|{ev['ns']}"  # RESOLVED carries no container, so key on alert + namespace
        if ev["firing"]:
            if akey in active:  # repeat of an alert already showing: refresh, don't re-notify
                active[akey].update(last=stamp, what=ev["what"] if "%" in ev["what"] else active[akey]["what"])
                return False
            active[akey] = {"alert": ev["alert"], "what": ev["what"], "since": stamp, "last": stamp, "link": link}
        elif active.pop(akey, None) is None:
            return False
    K["seq"] += 1
    a["events"].insert(0, {"seq": K["seq"], "at": stamp, "kind": ev["kind"], "firing": ev["firing"],
                           "alert": ev["alert"], "what": ev["what"], "link": link})
    del a["events"][KEEP_EVENTS:]
    return True


def expire(K, now):
    for a in K["apps"].values():
        for kind in ("cpu", "mem"):
            for k in [k for k, v in a[kind].items() if now - datetime.fromisoformat(v["last"]) > ALERT_STALE]:
                del a[kind][k]
    last = lambda a: a["events"][0]["at"] if a["events"] else ""
    keep = sorted(K["apps"].items(), key=lambda kv: last(kv[1]), reverse=True)
    for i, (key, a) in enumerate(keep):
        quiet = not a["cpu"] and not a["mem"] and (not last(a) or now - datetime.fromisoformat(last(a)) > APP_TTL)
        if i >= APP_CAP or quiet:
            del K["apps"][key]


def view(K, now):
    apps = []
    for a in K["apps"].values():
        tag = a["tag"] if a["tag"] and now - datetime.fromisoformat(a["tag"]["at"]) < TAG_FRESH else None
        status = "mem" if a["mem"] else "cpu" if a["cpu"] else "tag" if tag else "ok"
        apps.append({"cluster": a["cluster"], "app": a["app"], "status": status, "tag": tag,
                     "cpu": list(a["cpu"].values()), "mem": list(a["mem"].values()), "events": a["events"]})
    rank = {"mem": 0, "cpu": 1, "tag": 2, "ok": 3}
    apps.sort(key=lambda x: (x["cluster"], rank[x["status"]], x["app"]))
    return apps


def collect(sl, K, channels, now):
    """Read new messages from the k8s channels; returns [(cluster, event, at, link)] oldest first.
    Advances K's cursors and team_url, so pass a snapshot."""
    team = K.get("team_url") or sl.team_url()
    K["team_url"] = team
    out = []
    for cid, name in channels.items():
        oldest = K["cursors"].get(cid) or str((now - BACKFILL).timestamp())
        newest = oldest
        for m in sl.history(cid, oldest):
            ts = m["ts"]
            newest = max(newest, ts, key=float)
            at = datetime.fromtimestamp(float(ts), timezone.utc)
            for ev in parse(message_text(m)):
                out.append((cluster_of(name), ev, at, slack_link(team, cid, ts)))
        K["cursors"][cid] = newest
    out.sort(key=lambda o: o[2])
    return out
