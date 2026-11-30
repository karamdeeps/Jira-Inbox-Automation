#!/usr/bin/env python3
"""Jira Attention Inbox: local server listing Jira comments that need you.

Rules (see classify):
  1. A comment @mentions you, you did not write it, and your mention is not
     preceded on the same line by FYI / FYV / CC / "for visibility" / "in the loop".
  2. A comment on a ticket assigned to you, with no @mentions, that contains a "?"
     (question marks inside links don't count).
  A hit is skipped/auto-cleared once you comment on that ticket after it, or the ticket is resolved.

The sweep cursor is persisted, so a restart resumes from the last successful sweep.
Run:  python3 inbox.py   then open http://127.0.0.1:8765
"""
import base64, json, os, re, secrets, shutil, threading, time, traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

import k8s
import logs
import prs

HERE = Path(__file__).resolve().parent
STATE_FILE = Path(os.environ.get("INBOX_STATE", HERE / "data" / "state.json"))
CRED_FILE = Path(os.environ.get("INBOX_CREDENTIALS", Path.home() / ".config" / "jira-inbox" / "credentials"))
SITE = os.environ.get("JIRA_SITE", "").rstrip("/")  # or JIRA_SITE in the credentials file, read by connect()
PORT = int(os.environ.get("INBOX_PORT", "8765"))
SWEEP_SECONDS = int(os.environ.get("INBOX_SWEEP_SECONDS", "600"))
LOG_SECONDS = max(600, int(os.environ.get("INBOX_LOG_SECONDS", "600")))  # Slack and Papertrail: every 10 min, never more often
K8S_SECONDS = max(600, int(os.environ.get("INBOX_K8S_SECONDS", "600")))  # cluster status from Slack: every 10 min, never more often
SLACK_API = os.environ.get("SLACK_API", "https://slack.com/api")
PAPERTRAIL_API = os.environ.get("PAPERTRAIL_API", "https://papertrailapp.com/api/v1")
SWO_API = os.environ.get("SWO_API")  # pin a SolarWinds region base, e.g. https://api.eu-01.cloud.solarwinds.com/v1
ALLOWED_HOSTS = {"127.0.0.1", "localhost"} | {
    h.strip().lower().rstrip(".") for h in os.environ.get("INBOX_ALLOWED_HOSTS", "").split(",") if h.strip()}
FYI_TTL = timedelta(hours=24)  # FYI items vanish this long after they land in the FYI tab
OVERLAP = timedelta(minutes=2)  # JQL has minute precision; re-scan a little, dedupe by comment id
HISTORY_CAP = 3000
FYI = re.compile(r"\b(fyi|fyv|cc|for (?:your )?visibility|(?:keep|keeping) (?:you )?in (?:the )?loop|in the loop)\b", re.I)

LOCK = threading.RLock()
WAKE = threading.Event()
LOG_WAKE = threading.Event()
KEY = secrets.token_urlsafe(24)  # required on every POST so other sites can't drive this server
ATT_KEY = secrets.token_urlsafe(24)  # read-only key for attachment URLs, which end up in history and copied links
EXPIRED_CAP = 5000  # expired FYI ids remembered so they are never re-added
RETRY_SECONDS = 60  # wait after a failed Jira connection
J = {"base": SITE, "auth": "", "me": None, "tz": "UTC", "name": ""}
state = {}


# ---------- utils ----------
def now():
    return datetime.now(timezone.utc)


def parse(ts):
    return datetime.fromisoformat(ts)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def load_state():
    global state
    try:
        state = json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        state = {}
    state.setdefault("cursor", iso(now() - timedelta(days=1)))
    state.setdefault("items", {})
    state.setdefault("history", [])
    state.setdefault("expired", [])  # FYI ids that aged out: never re-added, never shown
    for k, v in k8s.blank().items():
        state.setdefault("k8s", {}).setdefault(k, v)
    L = state.setdefault("logs", logs.blank())
    stale = L.get("ver") != logs.ANALYSER  # read before the defaults below fill in the current version
    for k, v in logs.blank().items():
        L.setdefault(k, v)
    L["since"] = L["since"] or str((now() - timedelta(days=1)).timestamp())
    if stale:
        logs.rebuild(L)
    L["sweeping"] = False
    state.update(started_at=iso(now()), sweeping=False)
    save_state()


def save_state():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)  # holds Jira comments and production log lines
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh)
    os.chmod(tmp, 0o600)  # the tmp may pre-exist with wider mode
    os.replace(tmp, STATE_FILE)  # atomic: a crash never leaves a half-written state file


# ---------- Jira client ----------
def creds():
    vals = {}
    if CRED_FILE.exists():
        for line in CRED_FILE.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip().removeprefix("export ").strip()] = v.strip().strip("'\"")
    for k in ("JIRA_EMAIL", "JIRA_TOKEN", "SLACK_TOKEN", "SLACK_CHANNELS", "PAPERTRAIL_TOKEN", "PAPERTRAIL_QUERY"):
        if os.environ.get(k):
            vals[k] = os.environ[k]
    return vals


def api(method, path, body=None, params=None, base=None):
    url = (base or J["base"]) + path + ("?" + urlencode(params) if params else "")
    data = json.dumps(body).encode() if body is not None else None
    return logs._get_json(url, {"Authorization": J["auth"], "Accept": "application/json", "Content-Type": "application/json"},
                          data, method, label=f"Jira {method} {path}")


def connect():
    """Resolve auth + base URL. Classic tokens work on the site; scoped tokens need the api.atlassian.com gateway."""
    global SITE
    vals = creds()
    email, token = vals.get("JIRA_EMAIL"), vals.get("JIRA_TOKEN")
    if not (email and token):
        raise RuntimeError(f"No credentials. Put JIRA_EMAIL=... and JIRA_TOKEN=... in {CRED_FILE}")
    SITE = SITE or vals.get("JIRA_SITE", "").rstrip("/")
    if not SITE:
        raise RuntimeError(f"No Jira site. Put JIRA_SITE=https://<your-site>.atlassian.net in {CRED_FILE}")
    J["auth"] = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
    try:
        me = api("GET", "/rest/api/3/myself", base=SITE)
        J["base"] = SITE
    except RuntimeError as site_err:
        if "HTTP 401" not in str(site_err) or os.environ.get("JIRA_SITE"):
            raise
        with urlopen(SITE + "/_edge/tenant_info", timeout=15) as r:
            cid = json.load(r)["cloudId"]
        gw = f"https://api.atlassian.com/ex/jira/{cid}"
        me = api("GET", "/rest/api/3/myself", base=gw)  # raises with the real reason (e.g. scope) if this fails too
        J["base"] = gw
    J.update(me=me["accountId"], tz=me.get("timeZone") or "UTC", name=me.get("displayName", ""))


def search(jql, fields):
    token = None
    while True:
        body = {"jql": jql, "fields": fields, "maxResults": 100}
        if token:
            body["nextPageToken"] = token
        page = api("POST", "/rest/api/3/search/jql", body)
        yield from page.get("issues", [])
        token = page.get("nextPageToken")
        if page.get("isLast", True) or not token:
            return


def comments(key, rendered=False):
    out, start = [], 0
    while True:
        params = {"startAt": start, "maxResults": 100, "orderBy": "created"}
        if rendered:
            params["expand"] = "renderedBody"
        page = api("GET", f"/rest/api/3/issue/{quote(key)}/comment", params=params)
        out += page["comments"]
        start += len(page["comments"])
        if not page["comments"] or start >= page.get("total", 0):
            return out


# ---------- rules ----------
def adf_lines(adf):
    """Split an ADF document into visual lines of inline nodes (paragraphs and hard breaks end a line)."""
    lines = [[]]

    def walk(n):
        t = n.get("type")
        if t == "hardBreak":
            lines.append([])
        elif "content" in n:
            for c in n["content"]:
                walk(c)
            lines.append([])
        elif t:
            lines[-1].append(n)

    walk(adf or {})
    return [l for l in lines if l]


def node_text(n):
    a = n.get("attrs", {})
    return {"text": n.get("text", ""), "mention": a.get("text", ""), "emoji": a.get("text", ""),
            "inlineCard": a.get("url", "")}.get(n["type"], "")


def plain_text(adf):
    return "\n".join("".join(node_text(n) for n in line) for line in adf_lines(adf))


def classify(comment, me, assigned_to_me):
    """Return 'mention', 'question', 'fyi' (mentioned only after an FYI word) or None."""
    if (comment.get("author") or {}).get("accountId") == me:
        return None
    mentioned = direct = any_mention = question = False
    for line in adf_lines(comment.get("body")):
        before = ""
        for n in line:
            if n["type"] == "mention":
                any_mention = True
                if n.get("attrs", {}).get("id") == me:
                    mentioned = True
                    direct = direct or not FYI.search(before)
            elif n["type"] == "text" and "?" in n.get("text", "") and not any(
                    m.get("type") == "link" for m in n.get("marks", [])):
                question = True
            before += node_text(n)
    if mentioned:
        return "mention" if direct else "fyi"
    if assigned_to_me and question and not any_mention:
        return "question"
    return None


# ---------- sweep ----------
ISSUE_FIELDS = ["summary", "status", "assignee", "priority", "issuetype", "resolution", "updated"]


def person(p):
    p = p or {}
    return {"id": p.get("accountId"), "name": p.get("displayName", "Unknown"),
            "avatar": (p.get("avatarUrls") or {}).get("48x48")}


def clear(item_id, how):
    it = state["items"].pop(item_id)
    it.update(cleared_how=how, cleared_at=iso(now()))
    state["history"].insert(0, it)
    del state["history"][HISTORY_CAP:]


ASSIGNED_JQL = "assignee = currentUser() AND resolution = Unresolved AND status NOT IN (Closed, Released)"  # Closed tickets here carry no resolution


def sweep():
    me = J["me"]
    with LOCK:
        since = parse(state["cursor"]) - OVERLAP
        state["sweeping"] = True
    started = now()
    try:
        tz = ZoneInfo(J["tz"])
        jql = (f'updated >= "{since.astimezone(tz):%Y/%m/%d %H:%M}" AND '
               f'(comment ~ "{me}" OR assignee = currentUser()) ORDER BY updated ASC')
        seen_history = {h["id"] for h in state["history"]} | set(state["expired"])
        for issue in search(jql, ISSUE_FIELDS):
            f, key = issue["fields"], issue["key"]
            cs = comments(key)
            mine = [parse(c["created"]) for c in cs if (c.get("author") or {}).get("accountId") == me]
            my_last = max(mine) if mine else None
            assigned = (f.get("assignee") or {}).get("accountId") == me
            with LOCK:
                for c in cs:
                    cid = c.get("id")
                    if not cid or not c.get("created") or not c.get("updated"):
                        continue  # malformed comment: skip it rather than stall the cursor forever
                    if cid in state["items"] or cid in seen_history or parse(c["updated"]) < since:
                        continue
                    if my_last and my_last > parse(c["created"]):
                        continue  # already answered in Jira
                    rule = classify(c, me, assigned)
                    if rule:
                        state["items"][cid] = {
                            "id": cid, "key": key, "summary": f.get("summary", ""),
                            **status_fields(f),
                            "priority": (f.get("priority") or {}).get("name", ""),
                            "author": person(c.get("author")), "created": c["created"],
                            "text": plain_text(c.get("body"))[:600], "rule": rule, "state": "open",
                            "bucket": "fyi" if rule == "fyi" else "inbox", "added_at": iso(now())}
                for it in [i for i in state["items"].values() if i["key"] == key and i["state"] == "open"]:
                    it.update(summary=f.get("summary", ""), **status_fields(f))
                    if my_last and my_last > parse(it["created"]):
                        clear(it["id"], "you commented in Jira")
                    elif f.get("resolution"):
                        clear(it["id"], "ticket resolved")
        with LOCK:
            cutoff = now() - FYI_TTL
            for iid in [i for i, it in state["items"].items()
                        if it.get("bucket") == "fyi" and it["state"] == "open" and parse(it.get("added_at", it["created"])) < cutoff]:
                del state["items"][iid]  # FYI expiry is not an action: dropped, not sent to History
                state["expired"].append(iid)
            del state["expired"][:-EXPIRED_CAP]
            for iid in [i for i, it in state["items"].items() if it["state"] == "acked"]:
                clear(iid, state["items"][iid].get("acked_how", "acknowledged"))
            state.update(cursor=iso(started), last_sweep=iso(now()), last_error=None)
        try:
            n = api("POST", "/rest/api/3/search/approximate-count", {"jql": ASSIGNED_JQL})["count"]
            with LOCK:
                state["assigned_count"] = n
        except Exception as e:  # a missing count must not fail the sweep; keep the last known value
            print("assigned count failed:", e)
    except Exception as e:
        traceback.print_exc()
        with LOCK:
            state["last_error"] = f"{type(e).__name__}: {e}"  # cursor not advanced: next sweep retries same window
    finally:
        with LOCK:
            state["sweeping"] = False
            state["next_sweep"] = iso(now() + timedelta(seconds=SWEEP_SECONDS))
            save_state()


def sweeper():
    while True:
        if J["me"] is None:
            try:
                connect()
                with LOCK:
                    state["last_error"] = None
            except Exception as e:
                with LOCK:
                    state["last_error"] = f"Connection: {e}"
                    state["next_sweep"] = iso(now() + timedelta(seconds=RETRY_SECONDS))
                WAKE.wait(RETRY_SECONDS)
                WAKE.clear()
                continue
        sweep()
        WAKE.wait(SWEEP_SECONDS)
        WAKE.clear()


# ---------- log watching (Slack + Papertrail) ----------
PT_DEFAULT_QUERY = "error OR exception OR traceback OR fatal OR critical"


def log_sources():
    c = creds()
    return {"slack": bool(c.get("SLACK_TOKEN")), "papertrail": bool(c.get("PAPERTRAIL_TOKEN"))}


def log_history(g, how):
    """A cleared log group goes to the shared History, shaped like an inbox item so the list can show it."""
    stamp = iso(now())
    state["history"].insert(0, {
        "id": f"log:{g['id']}:{stamp}", "kind": "log", "group": g["id"], "bucket": "logs",
        "key": ("#" + g["place"]) if g["origin"] == "slack" else g["place"], "summary": g["title"],
        "status": " ".join(x for x in (g["env"], g["region"]) if x), "author": {"id": "", "name": g["source"] or g["origin"], "avatar": ""},
        "text": f"{g['count']} times, last {g['last_seen']}", "created": g["last_seen"],
        "cleared_how": how, "cleared_at": stamp})
    del state["history"][HISTORY_CAP:]


def log_sweep():
    c = creds()
    with LOCK:
        L = state["logs"]
        L["sweeping"] = True
        snap = json.loads(json.dumps({k: L[k] for k in ("slack", "papertrail", "since")}))
    occs, errors = [], {}
    if c.get("SLACK_TOKEN"):
        try:
            wanted = {n.strip().lstrip("#") for n in c.get("SLACK_CHANNELS", "").split(",") if n.strip()}
            occs += logs.collect_slack(logs.Slack(c["SLACK_TOKEN"], SLACK_API), snap, wanted)
            if snap["slack"].get("page_error"):
                errors["slack"] = "Partly fetched: " + snap["slack"]["page_error"]
        except Exception as e:
            traceback.print_exc()
            errors["slack"] = str(e)
    if c.get("PAPERTRAIL_TOKEN"):
        try:
            occs += logs.collect_papertrail(c["PAPERTRAIL_TOKEN"], snap, c.get("PAPERTRAIL_QUERY") or PT_DEFAULT_QUERY, PAPERTRAIL_API, swo_base=SWO_API)
        except Exception as e:
            traceback.print_exc()
            errors["papertrail"] = str(e)
        else:
            if snap["papertrail"].get("swo_page_error"):
                errors["papertrail"] = "Partly fetched: " + snap["papertrail"]["swo_page_error"]
    with LOCK:
        L = state["logs"]
        if L["since"] == snap["since"]:  # a reset during the fetch wins over this run's cursors
            L["slack"], L["papertrail"] = snap["slack"], snap["papertrail"]
        seen = set(L["seen"])
        for o in sorted(occs, key=lambda o: o["at"]):
            try:
                logs.ingest(L, seen, o)
            except Exception:  # skip one unparseable line, keep the rest of the batch
                traceback.print_exc()
        for g in L["groups"].values():
            if g["state"] == "acked":
                g["state"] = "cleared"
                log_history(g, g.get("acked_how", "acknowledged"))
        logs.trim(L)
        L.update(errors=errors, last_sweep=iso(now()), sweeping=False,
                 next_sweep=iso(now() + timedelta(seconds=LOG_SECONDS)))
        save_state()


def k8s_sweep():
    c = creds()
    with LOCK:
        K = state["k8s"]
        chans = {cid: n for cid, n in state["logs"]["slack"]["channels"].items() if logs.K8S_CHANNEL.search(n)}
        snap = {"cursors": dict(K["cursors"]), "team_url": K.get("team_url") or state["logs"]["slack"].get("team_url")}
    if not chans:
        return
    t = now()
    try:
        evs = k8s.collect(logs.Slack(c["SLACK_TOKEN"], SLACK_API), snap, chans, t)
        err = ""
    except Exception as e:
        traceback.print_exc()
        evs, err = [], str(e)
    with LOCK:
        K = state["k8s"]
        if not err:
            K["cursors"].update(snap["cursors"])
        K["team_url"] = snap.get("team_url") or ""
        for e in evs:
            k8s.ingest(K, *e)
        k8s.expire(K, t)
        dirty = bool(evs) or err != K["error"]
        K.update(error=err, last=iso(t))
        if dirty:
            save_state()


def k8s_sweeper():
    while True:
        if creds().get("SLACK_TOKEN"):
            try:
                k8s_sweep()
            except Exception:
                traceback.print_exc()
        time.sleep(K8S_SECONDS)


def log_sweeper():
    while True:
        if any(log_sources().values()):
            try:
                log_sweep()
            except Exception:  # one bad batch must not kill the watcher thread for good
                traceback.print_exc()
                with LOCK:
                    state["logs"]["sweeping"] = False
        LOG_WAKE.wait(LOG_SECONDS)
        LOG_WAKE.clear()


# ---------- detail / reply ----------
def absolutize(html):
    html = re.sub(r'(src|href)="/(?!/)', rf'\1="{SITE}/', html or "")
    # Jira attachment links need Jira auth the browser may lack; route them through /api/attachment.
    # (?<=") : only whole attribute values, so an external URL that merely contains a Jira link never gets our key
    return re.sub(rf'(?<="){re.escape(SITE)}/(?:rest/api/3/attachment/(content|thumbnail)/(\d+)|secure/(attachment|thumbnail)/(\d+)/[^"]*)',
                  lambda m: att_url(m[2] or m[4], thumb="thumbnail" in (m[1] or m[3])), html)


def att_url(aid, thumb=False, dl=False):
    return f"/api/attachment/{aid}?k={ATT_KEY}" + ("&thumb=1" if thumb else "") + ("&dl=1" if dl else "")


MEDIA_URL = re.compile(r"https://[a-z0-9.-]+\.atlassian\.(?:com|net)/", re.I)  # where Jira may send attachment downloads
INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "video/mp4", "video/webm", "application/pdf"}


class MediaOnly(HTTPRedirectHandler):
    """Every further hop of an attachment download must stay on Atlassian media over https."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not MEDIA_URL.match(newurl):
            raise RuntimeError(f"attachment: unexpected redirect to {urlparse(newurl).scheme}://{urlparse(newurl).hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def attachment_stream(aid, thumb):
    """Jira answers 303 to a signed api.media.atlassian.com URL; fetch that without our auth header."""
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *a):
            return None
    path = f"/rest/api/3/attachment/{'thumbnail' if thumb else 'content'}/{aid}"
    try:
        r = build_opener(NoRedirect).open(Request(J["base"] + path, headers={"Authorization": J["auth"]}), timeout=30)
    except HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise RuntimeError(f"attachment {aid}: HTTP {e.code}")
        loc = e.headers.get("Location", "")
        if not MEDIA_URL.match(loc):  # no file://, no internal hosts
            raise RuntimeError(f"attachment {aid}: unexpected redirect to {urlparse(loc).scheme}://{urlparse(loc).hostname}")
        r = build_opener(MediaOnly).open(loc, timeout=60)
    return r


def issue_detail(key):
    i = api("GET", f"/rest/api/3/issue/{quote(key)}", params={
        "fields": "summary,status,priority,issuetype,assignee,reporter,created,updated,description,attachment,labels,resolution",
        "expand": "renderedFields"})
    f, r = i["fields"], i.get("renderedFields") or {}
    return {
        "key": i["key"], "url": f"{SITE}/browse/{i['key']}", "summary": f.get("summary", ""),
        **status_fields(f), "priority": (f.get("priority") or {}).get("name", ""),
        "type": (f.get("issuetype") or {}).get("name", ""), "assignee": person(f.get("assignee")),
        "reporter": person(f.get("reporter")), "created": f.get("created"), "labels": f.get("labels", []),
        "resolution": (f.get("resolution") or {}).get("name"),
        "attachments": [{"id": a["id"], "name": a["filename"], "mime": a.get("mimeType", ""), "size": a.get("size", 0),
                         "created": a.get("created"), "url": att_url(a["id"]), "download": att_url(a["id"], dl=True),
                         "thumb": att_url(a["id"], thumb=True) if a.get("mimeType", "").startswith("image/") else None}
                        for a in f.get("attachment") or []],
        "description": absolutize(r.get("description")),
        "comments": [{"id": c["id"], "author": person(c.get("author")), "created": c["created"],
                      "html": absolutize(c.get("renderedBody"))} for c in comments(key, rendered=True)],
    }


# ---------- HTTP ----------
def page_headers(nonce):
    """CSP is a second wall behind DOMPurify: even injected markup can't run script or post the key elsewhere."""
    return {
        "Content-Security-Policy": (
            f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' https: data:; media-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'"),
        "X-Frame-Options": "DENY",  # clickjacking: a framed inbox could be tricked into sending a reply
        "Referrer-Policy": "no-referrer"}


def status_fields(f):
    s = f.get("status") or {}
    return {"status": s.get("name", ""), "status_cat": (s.get("statusCategory") or {}).get("key", "")}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def attachment(self, aid, q):
        if not secrets.compare_digest(q.get("k", ""), ATT_KEY) or not (aid.isascii() and aid.isdigit()):
            return self.send(403, {"error": "forbidden"})
        meta = api("GET", f"/rest/api/3/attachment/{aid}")
        thumb = q.get("thumb") == "1"
        with attachment_stream(aid, thumb) as r:
            ctype = (r.headers.get("Content-Type") or meta.get("mimeType") or "application/octet-stream").split(";")[0].strip()
            inline = ctype in INLINE_TYPES and q.get("dl") != "1"
            name = meta.get("filename") or f"attachment-{aid}"
            self.send_response(200)
            # Anything not on the allow-list (html, svg, js...) is forced to download so it can't run on this origin.
            self.send_header("Content-Type", ctype if inline else "application/octet-stream")
            self.send_header("Content-Disposition", f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name)}")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; img-src 'self'; media-src 'self'")
            self.send_header("Cache-Control", "private, max-age=3600")
            if r.headers.get("Content-Length"):
                self.send_header("Content-Length", r.headers["Content-Length"])
            self.end_headers()
            shutil.copyfileobj(r, self.wfile, 256 * 1024)

    def host_ok(self):  # blocks DNS-rebinding: only answer to loopback or explicitly allowed names (e.g. tailscale serve)
        return self.headers.get("Host", "").split(":")[0].lower().rstrip(".") in ALLOWED_HOSTS

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, {"error": "bad host"})
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                nonce = secrets.token_urlsafe(16)
                html = (HERE / "static" / "index.html").read_text().replace("__INBOX_KEY__", KEY) \
                    .replace("__INBOX_ATT_KEY__", ATT_KEY).replace("<script", f'<script nonce="{nonce}"')
                return self.send(200, html.encode(), "text/html; charset=utf-8", page_headers(nonce))
            if u.path == "/purify.min.js":
                return self.send(200, (HERE / "static" / "purify.min.js").read_bytes(), "text/javascript")
            if u.path == "/api/state":
                with LOCK:
                    items = sorted(state["items"].values(), key=lambda i: parse(i["created"]))
                    return self.send(200, {
                        "items": items, "cursor": state["cursor"], "last_sweep": state.get("last_sweep"),
                        "next_sweep": state.get("next_sweep"), "sweeping": state.get("sweeping"),
                        "error": state.get("last_error"), "me": {"id": J["me"], "name": J["name"]},
                        "site": SITE, "history_count": len(state["history"]),
                        "assigned": {"count": state.get("assigned_count"), "jql": ASSIGNED_JQL},
                        "logs": {"open": sum(g["state"] == "open" for g in state["logs"]["groups"].values()),
                                 "ignored": sum(g["state"] == "ignored" for g in state["logs"]["groups"].values()),
                                 "sweeping": state["logs"].get("sweeping"),
                                 "last_sweep": state["logs"].get("last_sweep"), "next_sweep": state["logs"].get("next_sweep")}})
            if u.path == "/api/logs":
                with LOCK:
                    L = state["logs"]
                    return self.send(200, {
                        "sources": log_sources(), "errors": L["errors"], "last_sweep": L.get("last_sweep"),
                        "next_sweep": L.get("next_sweep"), "sweeping": L.get("sweeping"),
                        "channels": sorted(n for n in L["slack"]["channels"].values() if not logs.K8S_CHANNEL.search(n)),
                        "groups": sorted((logs.view(g) for g in L["groups"].values()), key=lambda g: g["last_seen"], reverse=True)})
            if u.path == "/api/k8s":
                with LOCK:
                    K = state["k8s"]
                    return self.send(200, {"apps": k8s.view(K, now()), "seq": K["seq"], "error": K["error"], "last": K["last"],
                                           "channels": sorted(n for n in state["logs"]["slack"]["channels"].values() if logs.K8S_CHANNEL.search(n))})
            if u.path == "/api/prs":
                return self.send(200, prs.view(now()))
            if u.path == "/api/prs/log":
                return self.send(200, prs.log(q.get("id", "")))
            if u.path == "/api/prs/comment":
                return self.send(200, prs.comment(q.get("repo", ""), q.get("pr", ""), q.get("cid", "")))
            if u.path == "/api/history":
                with LOCK:
                    return self.send(200, state["history"][:500])
            if u.path.startswith("/api/attachment/"):
                return self.attachment(u.path.rsplit("/", 1)[1], q)
            if u.path.startswith("/api/issue/"):
                return self.send(200, issue_detail(u.path.rsplit("/", 1)[1]))
            if u.path == "/api/users":
                users = api("GET", "/rest/api/3/user/viewissue/search",
                            params={"issueKey": q.get("key", ""), "query": q.get("q", ""), "maxResults": 8})
                return self.send(200, [person(x) for x in users if x.get("accountType") == "atlassian"])
            self.send(404, {"error": "not found"})
        except Exception as e:
            self.send(502, {"error": str(e)})

    def do_POST(self):
        if not self.host_ok() or not secrets.compare_digest(self.headers.get("X-Inbox-Key", ""), KEY):
            return self.send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            p = urlparse(self.path).path
            with LOCK:
                if p in ("/api/ack", "/api/unack"):
                    it = state["items"].get(body["id"])
                    if it:
                        it["state"] = "acked" if p == "/api/ack" else "open"
                        it["acked_how"] = "acknowledged"
                    save_state()
                    return self.send(200, {"ok": True})
                if p.startswith("/api/logs/") and p != "/api/logs/reply":
                    act = p.rsplit("/", 1)[1]
                    if act == "sweep":
                        LOG_WAKE.set()
                        return self.send(200, {"ok": True})
                    g = state["logs"]["groups"][body["id"]]
                    if act == "ack":
                        g.update(state="acked", acked_how="acknowledged")
                    elif act in ("unack", "unignore"):
                        g.update(state="open", since_open=0 if act == "unignore" else g["since_open"])
                    elif act == "ignore":
                        g.update(state="ignored", ignored_at=iso(now()))
                    else:
                        raise ValueError("unknown action")
                    save_state()
                    return self.send(200, {"ok": True})
                if p == "/api/restore":
                    for n, h in enumerate(state["history"]):
                        if h["id"] == body["id"] and h.get("kind") == "log":
                            state["history"].pop(n)
                            g = state["logs"]["groups"].get(h["group"])
                            if g:
                                g.update(state="open", since_open=0)
                            break
                        if h["id"] == body["id"]:
                            it = state["history"].pop(n)
                            it.update(state="open", cleared_how=None, cleared_at=None, added_at=iso(now()))
                            state["items"][it["id"]] = it
                            break
                    save_state()
                    return self.send(200, {"ok": True})
                if p == "/api/reset":
                    since = parse(body["since"])
                    if since.tzinfo is None:
                        raise ValueError("since must include a timezone")
                    state["cursor"] = iso(since)
                    L = state["logs"]  # logs re-fetch from the same point; seen ids stop double counting
                    L.update(since=str(since.timestamp()))
                    L["slack"]["cursors"], L["papertrail"]["min_id"] = {}, None
                    L["papertrail"].pop("swo_since", None)
                    save_state()
                    WAKE.set()
                    LOG_WAKE.set()
                    return self.send(200, {"ok": True, "cursor": state["cursor"]})
                if p == "/api/sweep":  # "what" keeps the Jira and log refreshes (and their spinners) apart
                    what = body.get("what")
                    if what != "logs":
                        WAKE.set()
                    if what != "jira":
                        LOG_WAKE.set()
                    return self.send(200, {"ok": True})
            if p == "/api/prs/review":
                return self.send(200, {"ok": True, **prs.start(body.get("url", ""))})
            if p == "/api/logs/reply":
                text = str(body.get("text", "")).strip()
                with LOCK:
                    g = dict(state["logs"]["groups"][body["id"]])
                if g["origin"] != "slack" or not text:
                    raise ValueError("comments go to Slack threads only, and need text")
                logs.Slack(creds()["SLACK_TOKEN"], SLACK_API).reply(g["place_id"], g["ref"], text)
                with LOCK:
                    state["logs"]["groups"][body["id"]].update(state="acked", acked_how="commented in Slack")
                    save_state()
                return self.send(200, {"ok": True})
            if p == "/api/reply":
                adf = body["adf"]
                if not (isinstance(adf, dict) and adf.get("type") == "doc"):
                    raise ValueError("adf must be an ADF doc")
                api("POST", f"/rest/api/3/issue/{quote(body['key'])}/comment", {"body": adf})
                with LOCK:
                    it = state["items"].get(body.get("id"))
                    if it:
                        it.update(state="acked", acked_how="replied from inbox")
                    save_state()
                return self.send(200, {"ok": True})
            self.send(404, {"error": "not found"})
        except Exception as e:
            self.send(400, {"error": str(e)})


def main():
    load_state()
    threading.Thread(target=sweeper, daemon=True).start()
    threading.Thread(target=log_sweeper, daemon=True).start()
    threading.Thread(target=k8s_sweeper, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"Jira Inbox on http://127.0.0.1:{PORT}  (resuming from {state['cursor']})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
