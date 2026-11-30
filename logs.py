"""Log watching for the Jira Inbox: Slack log channels + Papertrail, grouped into recurring errors.

Each log line is analysed (source, environment, region, severity), then grouped by a fingerprint:
the same error with different ids, numbers, paths or timestamps lands in one group that keeps
its count, first seen and last seen. Info lines are dropped; errors and warnings are kept.

Group states: open -> acked (cleared into History at the next log sweep, comes back if it recurs)
              open -> ignored (stays in the Ignored tab; repeats keep counting there, never re-open)
"""
import ast, hashlib, json, re, time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

SEEN_CAP = 30000  # occurrence ids remembered for de-duplication (overlapping re-fetches, resets)
RECENT = 20       # recent occurrences kept per group for the detail pane
HITS_WINDOW = timedelta(hours=24)  # hits only feed the 24h count and strip
HITS_CAP = 2000          # hit timestamps kept per group (enough for the 24h strip and counts)
GROUP_TTL = timedelta(days=15)  # open/cleared groups not seen this long are dropped; ignored ones are kept
GROUP_CAP = 30000        # safety limit only (~1000 new groups a day); GROUP_TTL is what normally drops groups
QUIET = timedelta(hours=24)  # a group quiet this long keeps only its last QUIET_RECENT occurrences, to bound state.json
QUIET_RECENT = 3
PT_PAGE = 1000           # classic Papertrail page size; a short page means we reached the end
HOUR = 3600

ERROR_RX = re.compile(r"traceback|exception|\berror\b|errno|fatal|critical|\bfailed\b|failure|panic|segfault", re.I)
WARN_RX = re.compile(r"warn|not found|invalid|mismatch|deprecated|timed? ?out|retry|refused|denied|unauthori[sz]ed", re.I)
PT_ERROR_SEV = {"emergency", "alert", "critical", "error"}


# ---------- analysis ----------
def unslack(t):
    """Slack escapes &<> and wraps links as <url|label>; undo that to get the text the app posted."""
    t = re.sub(r"<((?:https?|mailto):[^|><]+)(?:\|[^><]*)?>", r"\1", t or "")  # [^<] keeps it linear on "<http:<http:..."
    return t.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _maybe_json(v):
    """JSON, or a Python dict/list printed with repr() (common in these apps' logs), else v unchanged."""
    if isinstance(v, str) and v[:1] in '{["':
        try:
            return json.loads(v)
        except ValueError:
            pass
        if v[:1] in "{[" and len(v) < 50000:
            try:
                out = ast.literal_eval(v)
                return out if isinstance(out, (dict, list)) else v
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                pass
    return v


def _embedded(text):
    """Find the structured part of a line: whole JSON, JSON after a prefix like "<Flask 'mobile'>: 17590 ERROR {",
    a "Message": "..." pair inside a broken/split JSON line, or a "Message:   ..." field in key-value text."""
    v = _maybe_json(text)
    if not isinstance(v, str):
        return v
    i = text.find("{")
    if i > 0:
        v = _maybe_json(text[i:])
        if not isinstance(v, str):
            return v
    m = re.search(r'"(?:message|msg)"\s*:\s*"((?:[^"\\]|\\.)*)"', text, re.I)
    if m:
        try:
            return {"message": json.loads(f'"{m[1]}"')}
        except ValueError:
            return {"message": m[1]}
    m = re.search(r"(?:^|\s)Message:\s+(.+?)(?:\s{3,}[A-Z][\w ]{0,30}:\s|$)", text, re.S)
    if m:
        return {"message": m[1]}
    return text


# "-- SERVICE: NOTIFIER, ENV: LOCAL -- REGION: UK -- 2026-11-17 14:09:00,248 <id> WARNING message..."
SVC_RX = re.compile(r"^--[ \t]*SERVICE:[ \t]*(?P<svc>[^,\n]+),[ \t]*ENV:[ \t]*(?P<env>[^-\s](?:[^-\n]*[^-\s])?)[ \t]*--"
                    r"[ \t]*(?:REGION:[ \t]*(?P<reg>\S+)[ \t]*--[ \t]*)?(?P<rest>.*)$", re.S)  # no overlapping quantifiers: linear time
# "<date> <time>[,ms] [id] LEVEL message" (python logging default-ish layouts)
STAMP_RX = re.compile(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d[\d,.:]*\s+(?:\S+\s+)?(?P<lvl>CRITICAL|FATAL|ERROR|WARNING|WARN|INFO|DEBUG)\s+(?P<msg>.*)$", re.S)


def _tb_title(msg):
    """'Error processing X: boom Traceback (most recent call last): ... AttributeError: y' -> 'Error processing X: boom | AttributeError: y'"""
    head, _, tb = msg.partition("Traceback (most recent call last)")
    last = re.findall(r"(?:^|\s)([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt)\b:?.*?)(?=\s{2,}|$)", tb.strip())
    head = head.strip()
    return f"{head} | {last[-1].strip()}" if head and last else (head or (last[-1].strip() if last else msg))


def _clean(s):
    """Drop Slack emoji codes (:sad_pepe:) and squash whitespace so the title reads as one line."""
    return re.sub(r"\s+", " ", re.sub(r":[a-z0-9_+-]+:", " ", str(s))).strip()


def _last_line(tb):
    tb = _maybe_json(tb)
    lines = [l.strip() for l in str(tb).splitlines() if l.strip()]
    return lines[-1] if lines else ""


MAX_NEST = 8  # printed dicts inside messages rarely nest deeper; a crafted [[[[...]]]] must not blow the stack


def headline(body, depth=0):
    """One line that names the error, used for the title and the fingerprint."""
    if depth > MAX_NEST:
        return _clean(str(body))[:500]
    body = _maybe_json(body)
    if isinstance(body, str):
        b = body.strip()
        if "Traceback (most recent call last)" in b:
            head = b.partition("Traceback (most recent call last)")[0].strip().rstrip(":").strip()
            last = _last_line(b)
            return _clean(f"{head} | {last}" if head and last else head or last)[:500]
        return _clean(b.splitlines()[0])[:500] if b else ""
    if isinstance(body, list):
        return headline(body[0], depth + 1) if body else ""
    if not isinstance(body, dict):
        return str(body)
    body = {str(k).lower(): v for k, v in body.items()}  # apps log "Message", "message" and "msg"
    msg = body.get("message") or body.get("msg") or ""
    if isinstance(msg, str):
        inner = _maybe_json(msg.strip())
        if isinstance(inner, (dict, list)):  # message is itself a printed dict, e.g. an after_request record
            return headline(inner, depth + 1)
        msg = _clean(msg)
    exc = next((body[k] for k in ("exc_text", "exc_info") if isinstance(body.get(k), str) and "Traceback" in body[k]), "")
    tb = body.get("traceback") or exc or (body.get("error") if "Traceback" in str(body.get("error", "")) else "")
    if tb:
        last = _last_line(tb)
        return f"{msg} | {last}" if msg and last and msg not in last else (last or str(msg))
    if body.get("response_code") is not None:
        url = re.sub(r"^https?://[^/]+", "", str(body.get("base_url") or body.get("url") or ""))
        resp = _maybe_json(body.get("response"))
        resp = resp[0] if isinstance(resp, list) and resp else resp
        resp = re.sub(r"\s+", " ", json.dumps(_maybe_json(resp)) if not isinstance(resp, str) else resp)[:160]
        return f"{body.get('method', '')} {url} -> {body['response_code']} {resp}".strip()
    if msg:
        return str(msg) if isinstance(msg, str) else json.dumps(msg)
    if body.get("error"):
        return str(body["error"])
    if body.get("method") and (body.get("base_url") or body.get("url")):
        return f"{body['method']} {re.sub(r'^https?://[^/]+', '', str(body.get('base_url') or body.get('url')))}"
    parts = [f"{k}: {headline(v) if isinstance(v, (dict, list)) else v}" for k, v in list(body.items())[:2]]
    return "; ".join(parts)


def normalize(s):
    s = s.lower()
    s = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "#", s)
    s = re.sub(r"\b[0-9a-f]{12,}\b", "#", s)
    s = re.sub(r"\b(?=[0-9a-f]*\d)[0-9a-f]{6,11}\b", "#", s)  # short refs: "Reference: 517dd44b"
    s = re.sub(r'((?:request|trace|correlation)_?id)"?\s*[:=]\s*"?[\w-]+', r"\1=#", s)
    s = re.sub(r"\d+", "#", s)
    s = re.sub(r"'[^']*#[^']*'", "'…'", s)  # quoted values that carry ids, e.g. file paths
    s = re.sub(r"\s+", " ", s).strip()
    return s[:400]


def env_of(*names):
    s = " ".join(n for n in names if n).lower()
    if re.search(r"stag|uat|preprod|pre-prod|sandbox", s):
        return "staging"
    if re.search(r"(^|[^a-z])(dev|develop|development|local|test|testing|qa)([^a-z]|$)", s):
        return "dev"
    return "prod"


def region_of(*names):
    s = " ".join(n for n in names if n).lower()
    if re.search(r"(^|[^a-z])uk([^a-z]|$)", s):
        return "UK"
    if re.search(r"(^|[^a-z])us([^a-z]|$)", s):
        return "US"
    return ""


def severity_of(text, body=None, hint=""):
    hint = (hint or "").lower()
    code = body.get("response_code") if isinstance(body, dict) else None
    if hint in PT_ERROR_SEV or ERROR_RX.search(text) or (isinstance(code, int) and code >= 500):
        return "error"
    if hint in ("warning", "warn") or WARN_RX.search(text) or (isinstance(code, int) and 400 <= code < 500):
        return "warning"
    return "info"


def analyse(text, origin_names=(), sev_hint=""):
    """text: the raw log line. origin_names: channel/host/program names that can carry env/region."""
    m = SVC_RX.match(text.strip())
    if m:
        source = " - ".join(x.strip() for x in (m["svc"], m["env"], m["reg"] or "") if x and x.strip())
        rest = m["rest"].strip()
        lv = STAMP_RX.match(rest)
        msg, lvl = (lv["msg"].strip(), lv["lvl"]) if lv else (rest, "")
        hint = {"warn": "warning", "fatal": "critical"}.get(lvl.lower(), lvl.lower()) or sev_hint
        head = _clean(_tb_title(msg))
        return {"source": source, "env": env_of(source, *origin_names), "region": region_of(source, *origin_names),
                "severity": ("error" if hint in PT_ERROR_SEV else "warning" if hint == "warning" else "info") if lvl
                else severity_of(text, None, hint), "title": head[:300], "detail": text[:4000]}
    # Slack bot header lines before the payload: ":this_is_fine: API-server\n (PRODUCTION-UK) :this_is_fine:\n{...}"
    header, payload = "", text.strip()
    lines = payload.split("\n")
    k = next((i for i, l in enumerate(lines[:4]) if l.lstrip()[:1] in '{["'), 0)
    if k:
        header, payload = _clean(" ".join(lines[:k])), "\n".join(lines[k:]).strip()
    elif re.match(r"^:[a-z0-9_+-]+:", payload) and payload.count(":") >= 2:  # header only, message on its own
        header = _clean(lines[0])
    data = _embedded(payload)
    if isinstance(data, str) and data[:1] == '"':
        try:
            data = json.loads(data)
        except ValueError:
            pass
    source, body = "", data
    if isinstance(data, dict) and len(data) == 1 and str(next(iter(data))).lower() not in ("message", "msg"):
        source, body = next(iter(data.items()))
    elif isinstance(data, dict):  # python logging JSON: "Env": " ::: API - DEVELOPMENT - UK ::: " names the deployment
        env = next((v for k, v in data.items() if str(k).lower() == "env" and isinstance(v, str)), "")
        source = re.sub(r"[:\s]+", " ", env).strip()
    if not source:
        m = re.match(r"<Flask '([^']+)'>", text.strip())
        source = m[1] if m else header
    head = headline(body) or _clean(text.strip()[:300])
    return {"source": source, "env": env_of(source, *origin_names), "region": region_of(source, *origin_names),
            "severity": severity_of(text, body if isinstance(body, dict) else None, sev_hint),
            "title": head[:300], "detail": text[:4000]}


def fingerprint(origin, place, source, title):
    return hashlib.sha1(f"{origin}|{place}|{source}|{normalize(title)}".encode()).hexdigest()[:16]


# ---------- grouping ----------
def blank():
    return {"groups": {}, "seen": [], "slack": {"cursors": {}, "channels": {}, "team_url": ""},
            "papertrail": {"min_id": None}, "since": None, "errors": {}, "last_sweep": None, "ver": ANALYSER}


ANALYSER = 3  # bump when title/grouping rules change; stored groups are then rebuilt


def rebuild(L):
    """Grouping rules changed: drop groups and seen ids so the next sweep regroups everything from L["since"].
    Ignored groups are re-keyed under the new rules (counts restart) so Ignore survives the change."""
    keep = {}
    for g in L["groups"].values():
        if g["state"] != "ignored":
            continue
        parts = g["place"].split(" / ")
        place = " / ".join(x for x in ([_host(parts[0])] + parts[1:] if g["origin"] == "papertrail" else parts) if x)
        a = analyse(g.get("detail") or g["title"], tuple(place.split(" / ")))
        fp = fingerprint(g["origin"], place, a["source"], a["title"])
        keep[fp] = dict(g, id=fp, place=place, source=a["source"], env=a["env"], region=a["region"], title=a["title"],
                        count=0, since_open=0, hits=[], recent=[])
    L.update(groups=keep, seen=[], ver=ANALYSER)
    L["slack"]["cursors"] = {}
    L["papertrail"]["min_id"] = None
    L["papertrail"].pop("swo_since", None)


def ingest(L, seen, occ):
    """occ: {oid, origin, place, place_id, at (datetime), text, link, ref, names, sev_hint}. Returns True if new."""
    if occ["oid"] in seen:
        return False
    seen.add(occ["oid"])
    L["seen"].append(occ["oid"])
    a = analyse(occ["text"], occ.get("names", ()), occ.get("sev_hint", ""))
    if a["severity"] == "info":
        return False
    fp = fingerprint(occ["origin"], occ["place"], a["source"], a["title"])
    at = iso(occ["at"])
    g = L["groups"].get(fp)
    if g is None:
        g = L["groups"][fp] = {
            "id": fp, "origin": occ["origin"], "place": occ["place"], "place_id": occ["place_id"],
            "source": a["source"], "env": a["env"], "region": a["region"], "severity": a["severity"],
            "title": a["title"], "count": 0, "since_open": 0, "first_seen": at, "last_seen": at,
            "state": "open", "hits": [], "recent": []}
    g["count"] += 1
    g["first_seen"] = min(g["first_seen"], at)
    newest = at >= g["last_seen"]
    if newest:
        g.update(last_seen=at, title=a["title"], detail=a["detail"], link=occ["link"], ref=occ["ref"])
    if a["severity"] == "error":
        g["severity"] = "error"
    if g["state"] in ("acked", "cleared") and newest:
        g.update(state="open", since_open=0, reopened_at=at)  # an acknowledged error came back
    g["since_open"] += 1
    g["hits"].append(int(occ["at"].timestamp()))
    g["recent"].append({"at": at, "link": occ["link"], "text": a["detail"][:400]})
    g["recent"] = sorted(g["recent"], key=lambda r: r["at"])[-RECENT:]
    return True


def trim(L):
    now = datetime.now(timezone.utc)
    cutoff = int((now - HITS_WINDOW).timestamp())
    for g in L["groups"].values():
        g["hits"] = sorted(h for h in g["hits"] if h >= cutoff)[-HITS_CAP:]
    del L["seen"][:-SEEN_CAP]
    quiet = iso(now - QUIET)
    for g in L["groups"].values():
        if g["last_seen"] < quiet:
            g["recent"] = g["recent"][-QUIET_RECENT:]
    stale = iso(now - GROUP_TTL)
    live = sorted((g for g in L["groups"].values() if g["state"] != "ignored"), key=lambda g: g["last_seen"], reverse=True)
    for i, g in enumerate(live):
        if i >= GROUP_CAP or g["last_seen"] < stale:
            del L["groups"][g["id"]]


def view(g):
    now = time.time()
    out = {k: v for k, v in g.items() if k != "hits"}
    out["count_24h"] = sum(1 for h in g["hits"] if h >= now - 24 * HOUR)
    # 24 hourly buckets, oldest first, for the frequency strip
    out["hourly"] = [sum(1 for h in g["hits"] if now - HOUR * (24 - i) <= h < now - HOUR * (23 - i)) for i in range(24)]
    return out


# ---------- HTTP ----------
def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


AUTH_HEADERS = ("Authorization", "X-papertrail-token")  # urllib stores header names capitalize()d


class _DropAuthOffHost(HTTPRedirectHandler):
    """urllib copies every header onto redirects; never send a token to another host or over plain http."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        old, nxt = urlparse(req.full_url), urlparse(newurl)
        if new and (nxt.hostname != old.hostname or (old.scheme == "https" and nxt.scheme != "https")):
            for h in AUTH_HEADERS:
                new.remove_header(h)
        return new


http_open = build_opener(_DropAuthOffHost).open
RETRIES = 3  # extra tries on HTTP 429


def _get_json(url, headers, data=None, method=None, label=None):
    for attempt in range(RETRIES + 1):
        req = Request(url, data=data, method=method, headers=headers)
        try:
            with http_open(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except HTTPError as e:
            if e.code == 429 and attempt < RETRIES:
                wait = e.headers.get("Retry-After", "5")
                time.sleep(min(int(wait) if wait.isdigit() else 5, 60))  # a hostile/odd header can't stall the sweep
                continue
            raise RuntimeError(f"{label or url.split('?')[0]} -> HTTP {e.code}: {e.read()[:300].decode(errors='replace')}")


K8S_CHANNEL = re.compile(r"k8s|kube", re.I)  # Kubernetes alert channels: read by k8s.py for the status strip, not the Logs list


class Slack:
    def __init__(self, token, base="https://slack.com/api"):
        self.token, self.base = token, base.rstrip("/")

    def call(self, method, http="GET", **params):
        h = {"Authorization": f"Bearer {self.token}"}
        if http == "GET":
            r = _get_json(f"{self.base}/{method}?{urlencode(params)}", h)
        else:
            h["Content-Type"] = "application/json; charset=utf-8"
            r = _get_json(f"{self.base}/{method}", h, json.dumps(params).encode(), "POST")
        if not r.get("ok"):
            raise RuntimeError(f"Slack {method}: {r.get('error')}" + (f" (needs {r['needed']})" if r.get("needed") else ""))
        return r

    def team_url(self):
        return self.call("auth.test").get("url", "")

    def channels(self, wanted):
        """SLACK_CHANNELS if set; else a bot token (xoxb) uses every channel the app was added to,
        a user token only your channels whose name contains 'log'."""
        out, cursor = {}, ""
        bot = self.token.startswith("xoxb-")
        while True:
            r = self.call("users.conversations", types="public_channel,private_channel",
                          exclude_archived="true", limit=200, cursor=cursor)
            for c in r.get("channels", []):
                name = c.get("name", "")
                keep = name in wanted if wanted else (bot or "log" in name or K8S_CHANNEL.search(name))
                if keep:
                    out[c["id"]] = name
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out

    def history(self, channel, oldest, pages=10):
        msgs, cursor = [], ""
        for _ in range(pages):
            r = self.call("conversations.history", channel=channel, oldest=oldest, limit=200,
                          inclusive="false", cursor=cursor)
            msgs += r.get("messages", [])
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not (r.get("has_more") and cursor):
                break
        return msgs

    def reply(self, channel, thread_ts, text):
        return self.call("chat.postMessage", http="POST", channel=channel, thread_ts=thread_ts, text=text)


def slack_link(team_url, cid, ts):
    return f"{team_url}archives/{cid}/p{ts.replace('.', '')}"


def slack_text(m):
    t = m.get("text") or ""
    for a in m.get("attachments") or []:
        t += "\n" + (a.get("text") or a.get("fallback") or "")
    return unslack(t).strip()


def collect_slack(sl, L, wanted):
    """Fetch new messages from every log channel. Returns occurrences; only touches L's Slack cursors (pass a snapshot)."""
    S = L["slack"]
    if not S.get("team_url"):
        S["team_url"] = sl.team_url()
    S["channels"] = sl.channels(wanted)
    start = L["since"]
    occs = []
    S.pop("page_error", None)
    for cid, name in S["channels"].items():
        if K8S_CHANNEL.search(name):
            continue
        oldest = S["cursors"].get(cid) or start
        newest = oldest
        try:
            msgs = sl.history(cid, oldest)
        except Exception as e:  # keep what other channels returned; this one retries from its old cursor
            S["page_error"] = f"#{name}: {e}"
            continue
        for m in msgs:
            if m.get("subtype") in ("channel_join", "channel_leave", "channel_topic", "channel_purpose"):
                continue
            text = slack_text(m)
            if not text:
                continue
            ts = m["ts"]
            newest = max(newest, ts, key=float)
            occs.append({"oid": f"slack:{cid}:{ts}", "origin": "slack", "place": name, "place_id": cid,
                         "at": datetime.fromtimestamp(float(ts), timezone.utc), "text": text, "names": (name,),
                         "link": slack_link(S["team_url"], cid, ts), "ref": ts})
        S["cursors"][cid] = newest
    return occs


def _host(h):
    """Bare IPs change per pod/container, so they would split one error into many groups."""
    return "" if re.fullmatch(r"[\d.:]+", h or "") else (h or "")


SWO_REGIONS = ("na-01", "na-02", "eu-01", "ap-01")


def collect_papertrail(token, L, query, base="https://papertrailapp.com/api/v1", pages=10, swo_base=None):
    """Classic Papertrail first; accounts moved to SolarWinds Observability reject that with 401,
    so then find the SWO region that accepts the token and use its /v1/logs API from then on."""
    P = L["papertrail"]
    if P.get("swo_base"):
        return collect_swo(token, L, query, P["swo_base"], pages)
    try:
        return collect_classic(token, L, query, base, pages)
    except RuntimeError as e:
        if "HTTP 401" not in str(e):
            raise
    tried = [swo_base] if swo_base else [f"https://api.{r}.cloud.solarwinds.com/v1" for r in SWO_REGIONS]
    for b in tried:
        try:
            _get_json(f"{b}/logs?pageSize=1", {"Authorization": f"Bearer {token}"})
        except RuntimeError:
            continue
        P["swo_base"] = b
        return collect_swo(token, L, query, b, pages)
    raise RuntimeError("Token rejected by Papertrail and by every SolarWinds Observability region "
                       f"({', '.join(SWO_REGIONS)}). It needs to be a SolarWinds API Access token, not an ingestion token.")


# Request shapes tried in order when SolarWinds answers 400; the first that works is remembered.
# Dropping `filter` is safe: info lines are dropped later by severity anyway.
SWO_SHAPES = [
    {"filter": True, "direction": "backward", "pageSize": 1000},
    {"filter": True, "direction": "backward", "pageSize": 100},
    {"filter": True, "direction": "backward"},
    {"filter": True},
    {"filter": False, "direction": "backward", "pageSize": 100},
    {"filter": False},
]


def _swo_params(shape, query, start, end):
    p = {"startTime": start, "endTime": end}
    if shape.get("filter"):
        p["filter"] = query
    p.update({k: v for k, v in shape.items() if k != "filter"})
    return p


def collect_swo(token, L, query, base, pages=10):
    P = L["papertrail"]
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    start = P.get("swo_since") or datetime.fromtimestamp(float(L["since"]), timezone.utc).strftime(fmt)
    end = datetime.now(timezone.utc).strftime(fmt)
    hdr = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    shapes = [P["swo_shape"]] if P.get("swo_shape") else SWO_SHAPES
    errs = []
    for shape in shapes:
        url = f"{base}/logs?{urlencode(_swo_params(shape, query, start, end))}"
        try:
            r = _get_json(url, hdr)
        except RuntimeError as e:
            if "HTTP 400" not in str(e):
                raise
            errs.append(f"{sorted(_swo_params(shape, query, start, end))}: {str(e).split(': ', 1)[-1][:120]}")
            continue
        P["swo_shape"] = shape
        break
    else:
        P.pop("swo_shape", None)
        raise RuntimeError("SolarWinds rejected every request shape. " + " | ".join(errs))
    occs, newest = [], start
    for n in range(pages):
        for e in r.get("logs") or []:
            at = datetime.fromisoformat(e["time"].replace("Z", "+00:00"))
            names = (_host(e.get("hostname")), e.get("program") or "")
            occs.append({"oid": f"swo:{e['id']}", "origin": "papertrail", "place": " / ".join(x for x in names if x),
                         "place_id": e.get("hostname") or "", "names": names, "sev_hint": e.get("severity", ""),
                         "at": at, "text": e.get("message", ""), "ref": str(e["id"]), "link": ""})
            newest = max(newest, at.astimezone(timezone.utc).strftime(fmt))
        nxt = (r.get("pageInfo") or {}).get("nextPage") or ""
        if not nxt or n == pages - 1:
            break
        # nextPage may be a full URL, a path or a bare token; only ever send the token back to the same API host
        host = "{0.scheme}://{0.netloc}".format(urlparse(base))
        nurl = (nxt if nxt.startswith("http") else host + nxt if nxt.startswith("/")
                else f"{base}/logs?{urlencode(_swo_params(P['swo_shape'], query, start, end) | {'skipToken': nxt})}")
        if not nurl.startswith(host + "/"):
            break
        try:
            r = _get_json(nurl, hdr)
        except RuntimeError as e:  # keep what we have; the cursor moves to the newest line so the next run resumes
            P["swo_page_error"] = f"{str(e)[:200]} (nextPage started {nxt[:60]!r})"
            break
        P.pop("swo_page_error", None)
    P["swo_since"] = newest  # not `end`: lines can be indexed late; overlap is deduped by id
    return occs


def collect_classic(token, L, query, base, pages=10):
    P = L["papertrail"]
    occs = []
    for _ in range(pages):
        params = {"q": query, "limit": PT_PAGE}
        if P.get("min_id"):
            params["min_id"] = P["min_id"]
        else:
            params["min_time"] = int(float(L["since"]))
        r = _get_json(f"{base.rstrip('/')}/events/search.json?{urlencode(params)}", {"X-Papertrail-Token": token})
        evs = r.get("events", [])
        for e in evs:
            names = (_host(e.get("source_name") or e.get("hostname")), e.get("program") or "")
            occs.append({"oid": f"pt:{e['id']}", "origin": "papertrail", "place": " / ".join(n for n in names if n),
                         "place_id": str(e.get("source_id", "")), "names": names, "sev_hint": e.get("severity", ""),
                         "at": datetime.fromisoformat(e["received_at"].replace("Z", "+00:00")),
                         "text": e.get("message", ""), "ref": str(e["id"]),
                         "link": f"https://my.papertrailapp.com/events?centered_on_id={e['id']}"})
        if r.get("max_id"):
            P["min_id"] = r["max_id"]
        if not r.get("reached_record_limit") and len(evs) < PT_PAGE:
            break
    return occs
