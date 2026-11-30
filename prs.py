"""PR reviews for the inbox: what the /review-prs loop reviewed in the last 24 h, its sessions, and manual starts.

The loop owns ~/.claude/pr-review/state.json; this module only reads it. prrun.py writes one record and one log per session.
"""
import json, os, re, subprocess, sys, threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import logs
import prrun

PR_DIR = prrun.PR_DIR
BB_API = os.environ.get("BB_API", "https://api.bitbucket.org/2.0")
WINDOW = timedelta(hours=24)  # reviews drop off the panel after this
STALE_RUN = timedelta(hours=3)  # a "running" record older than this lost its process (reboot, kill)
INFO_RETRY = timedelta(minutes=10)  # a PR Bitbucket refused (deleted, no access) is asked for again after this
SLACK = timedelta(minutes=10)  # the loop stamps reviewed_at by hand, so allow some drift when matching it to a session
LOG_CAP = 400_000  # bytes of a session log sent to the browser (the tail)
PR_URL = re.compile(r"^https?://(?:www\.)?bitbucket\.org/([\w.-]+)/([\w.-]+)/pull-requests/(\d{1,7})(?:[/?#].*)?$", re.A)
RUN_ID = re.compile(r"^\d{8}T\d{6}-\d+$")
SEVERITY = ("blocker", "major", "minor", "nit")
# outside systemd (tests, a terminal) there is no unit to escape, so start the runner directly
LAUNCH = ["systemd-run", "--user", "--collect", "--quiet"] if os.environ.get("INVOCATION_ID") else []
_cache = {"mtime": None, "data": None}
_comments = {}
_info = {}  # repo#id -> {"author", "title"} from Bitbucket; PR authors don't change
_info_busy = threading.Lock()


def when(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _read(name):
    try:
        return json.loads((PR_DIR / name).read_text())
    except (OSError, ValueError):
        return {}


def _state():
    """state.json is ~2 MB and only changes once per run, so re-parse it only when it changes."""
    try:
        m = (PR_DIR / "state.json").stat().st_mtime
    except OSError:
        return {}
    if m != _cache["mtime"]:
        _cache.update(mtime=m, data=_read("state.json"))
    return _cache["data"]


def config():
    c = _read("config.json")
    return {"workspace": c.get("bitbucket", {}).get("workspace", ""),
            "repos": c.get("bitbucket", {}).get("repos", [])}


def tags(r):
    """Finding counts: the loop's own counts when it wrote them, else the numbers in its one-line verdict."""
    c = r.get("counts") if isinstance(r.get("counts"), dict) else {}
    if not c:
        for n, kind in re.findall(r"(\d+)\s*(blocker|major|minor|nit)s?\b", r.get("verdict") or "", re.I):
            c[kind.lower()] = c.get(kind.lower(), 0) + int(n)
    return {k: c[k] for k in SEVERITY if isinstance(c.get(k), int) and c[k] > 0}


def reviews(now):
    latest = {}
    for r in _state().get("reviewed") or []:
        if not r.get("reviewed_at") or now - when(r["reviewed_at"]) > WINDOW:
            continue
        k = f"{r.get('repo')}#{r.get('id')}"
        prev = latest.get(k)
        if not prev or r["reviewed_at"] >= prev["reviewed_at"]:
            latest[k] = {"key": k, "repo": r.get("repo"), "id": r.get("id"), "url": r.get("url") if str(r.get("url") or "").startswith("https://bitbucket.org/") else None, "approved": bool(r.get("approved")),
                         "verdict": r.get("verdict") or "", "branch": r.get("dest_branch") or "", "author": r.get("author") or "",
                         "tags": tags(r), "comment_id": r.get("comment_id"), "reviewed_at": r["reviewed_at"],
                         "times": (prev or {}).get("times", 0) + 1}
        else:
            prev["times"] += 1
    return sorted(latest.values(), key=lambda r: r["reviewed_at"], reverse=True)


def runs(now):
    out = []
    for f in prrun.RUNS.glob("*.json"):
        try:
            r = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        t = when(r.get("ended") or r.get("started") or r["queued"])
        if r["status"] in ("running", "queued") and now - t > STALE_RUN:
            r.update(status="failed", active=[], summary="The review process stopped without finishing.")
        if r["status"] in ("running", "queued") or now - t <= WINDOW:
            out.append({k: r.get(k) for k in ("id", "trigger", "repo", "pr", "status", "queued", "started", "ended", "summary",
                                               "denied", "session", "log", "cost")}
                       | {k: r.get(k) or [] for k in ("prs", "active", "messages")})
            if "prs" not in r:  # recorded before prrun tracked PRs and named sessions: its summary names the PRs
                out[-1].update(prs=prrun.pr_keys(r.get("summary"), config()["repos"]),
                               session=f"unnamed {'scheduled' if r['trigger'] == 'cron' else 'manual'} run {r['id']}")
    return sorted(out, key=lambda r: r["queued"], reverse=True)


def _session_of(review, rs, now):
    """The headless session that wrote this review: it dispatched the PR, and was live when the review landed."""
    t = when(review["reviewed_at"])
    for r in rs:
        if review["key"] not in r["prs"] or not r.get("started"):
            continue
        end = when(r["ended"]) if r.get("ended") else now
        if when(r["started"]) - SLACK <= t <= end + SLACK:
            return r
    return None


def _fetch_info(keys):
    ws = config()["workspace"]

    def one(k):
        repo, pr = k.split("#")
        try:
            p = logs._get_json(f"{BB_API}/repositories/{ws}/{repo}/pullrequests/{pr}", {"Authorization": _auth(), "Accept": "application/json"},
                               label="Bitbucket PR") or {}
            _info[k] = {"author": (p.get("author") or {}).get("display_name", ""), "title": p.get("title", "")}
        except Exception:  # shown without author; tried again after INFO_RETRY
            _info[k] = {"failed_at": datetime.now(timezone.utc)}
    try:
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(one, keys))
    finally:
        _info_busy.release()


def _ensure_info(keys):
    now = datetime.now(timezone.utc)
    missing = [k for k in dict.fromkeys(keys) if k not in _info or now - _info[k].get("failed_at", now) > INFO_RETRY]
    if missing and _info_busy.acquire(blocking=False):
        threading.Thread(target=_fetch_info, args=(missing,), daemon=True).start()
    return bool(missing)


def view(now):
    rs, rv = runs(now), reviews(now)
    live = [r for r in rs if r["status"] == "running"]
    reviewing = [{"key": k, "repo": k.split("#")[0], "id": int(k.split("#")[1]), "session": r["session"], "run": r["id"],
                  "since": r["started"]} for r in live for k in r["active"]]
    pending = _ensure_info([x["key"] for x in rv + reviewing])
    for x in rv + reviewing:
        x.update({k: v for k, v in _info.get(x["key"], {}).items() if k != "failed_at" and v and not x.get(k)})
    for x in rv:
        s = _session_of(x, rs, now)
        x["session"], x["run"] = (s["session"], s["id"] if s.get("log") else None) if s else (None, None)
        x["messages"] = [m for m in (s or {}).get("messages", []) if x["key"] in m.get("prs", [])]
    return {"reviews": rv, "reviewing": reviewing, "runs": rs, "repos": config()["repos"], "workspace": config()["workspace"],
            "last_cron": next((r for r in rs if r["trigger"] == "cron"), None), "info_pending": pending}


def parse_url(url):
    m = PR_URL.match(str(url).strip())
    if not m:
        raise ValueError("Paste a Bitbucket pull request link, like https://bitbucket.org/<workspace>/<repo>/pull-requests/123")
    ws, repo, pr = m.groups()
    c = config()
    if ws != c["workspace"]:
        raise ValueError(f"That PR is in the {ws} workspace; reviews cover {c['workspace']} only")
    if repo not in c["repos"]:
        raise ValueError(f"{repo} is not in the review list (~/.claude/pr-review/config.json)")
    return repo, pr


def start(url):
    repo, pr = parse_url(url)
    if os.getuid() != prrun.OWNER_UID:  # server runs as another user: the owner's cron starts it within a minute
        prrun.enqueue(repo, pr)
        return {"repo": repo, "pr": int(pr), "queued": True}
    subprocess.Popen([*LAUNCH, sys.executable, str(Path(prrun.__file__)), "manual", repo, pr],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return {"repo": repo, "pr": int(pr)}


def log(rid):
    """A session's readable log (or cron.log), tail only. Ids are checked, so no path from the browser reaches the disk."""
    if rid != "cron" and not RUN_ID.match(rid or ""):
        raise ValueError("unknown session log")
    f = prrun.RUNS / ("cron.log" if rid == "cron" else f"{rid}.log")
    try:
        with open(f, "rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - LOG_CAP))
            text = fh.read().decode(errors="replace")
    except FileNotFoundError:
        raise ValueError("That session has no log (it ran before logging was added, or is older than 5 days)")
    return {"text": text, "cut": size > LOG_CAP}


_auth = prrun.bb_auth


def comment(repo, pr, cid):
    """The review comment as Bitbucket rendered it. Only ids the loop recorded are fetched."""
    if not any(r["repo"] == repo and str(r["id"]) == str(pr) and str(r["comment_id"]) == str(cid) for r in reviews(datetime.now(timezone.utc))):
        raise ValueError("unknown review comment")
    if cid not in _comments:
        if len(_comments) > 200:
            _comments.clear()
        url = f"{BB_API}/repositories/{config()['workspace']}/{repo}/pullrequests/{pr}/comments/{cid}"
        c = logs._get_json(url, {"Authorization": _auth(), "Accept": "application/json"}, label="Bitbucket comment")
        _comments[cid] = {"html": (c.get("content") or {}).get("html") or "", "created": c.get("created_on"),
                          "author": (c.get("user") or {}).get("display_name", "")}
    return _comments[cid]
