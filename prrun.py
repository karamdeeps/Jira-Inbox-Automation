#!/usr/bin/env python3
"""Run one headless /review-prs session and record it, then exit.

  prrun.py cron                 scheduled sweep (crontab); skipped if another review is running
  prrun.py manual <repo> <pr>   review one PR now, even if it was reviewed before; waits its turn
  prrun.py queue                start the manual reviews another user's inbox server queued (crontab, every minute)

Each run is a fresh `claude -p` session named pr-review-<local time> that ends when the command
finishes. While it runs, its event stream is read live into:
  data/pr-runs/<id>.json   the record the inbox's Reviews panel reads (PRs in review now, Slack DMs sent)
  data/pr-runs/<id>.log    a readable log of the session: what it ran, each review agent, each DM
  data/pr-runs/cron.log    one line per tick: started, skipped, finished
All three are kept 5 days.
"""
import base64, fcntl, json, os, pwd, re, shutil, signal, subprocess, sys, threading, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = Path(os.environ.get("PR_RUNS_DIR", HERE / "data" / "pr-runs"))
# The reviews run under the Claude login of whoever owns this folder, even when another user's
# inbox server imports this module, so every path is under the owner's home, not the caller's.
OWNER_UID = HERE.stat().st_uid
OWNER_HOME = Path(pwd.getpwuid(OWNER_UID).pw_dir)
QUEUE = RUNS / "queue"  # manual requests from an inbox server running as another user
PR_DIR = Path(os.environ.get("PR_REVIEW_DIR", OWNER_HOME / ".claude" / "pr-review"))
CRED_FILE = Path(os.environ.get("INBOX_CREDENTIALS", OWNER_HOME / ".config" / "jira-inbox" / "credentials"))
CLAUDE = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or str(OWNER_HOME / ".local" / "bin" / "claude")
TIMEOUT = int(os.environ.get("PR_TIMEOUT", str(90 * 60)))
KEEP = timedelta(days=5)
REPO_RX = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
DONE = ("completed", "failed", "killed", "stopped", "error")
# PR text is untrusted, so sessions run in dontAsk mode (review.permission_mode overrides it) and may
# use only these tools: file writes only under /tmp, state through state.sh, Bitbucket through bb.sh.
# No general shell commands: a write to ~/.bashrc, `git fetch --upload-pack=...`, or even
# `date -f <file>` (prints the file's lines) would let a crafted PR run code or read secrets.
ALLOWED = ["Read", "Grep", "Glob", "Skill", "Task", "Agent", "Edit(//tmp/**)",
           "Bash(~/.claude/pr-review/state.sh:*)", f"Bash({OWNER_HOME}/.claude/pr-review/state.sh:*)",
           "Bash(~/.claude/pr-review/bb.sh:*)", f"Bash({OWNER_HOME}/.claude/pr-review/bb.sh:*)"]
# Never readable, so a crafted PR cannot get a secret into a posted comment.
DENIED = ["Read(~/.ssh/**)", "Read(~/.config/**)", "Read(~/.aws/**)", "Read(~/.gnupg/**)", "Read(~/.netrc)",
          "Read(~/.git-credentials)", "Read(~/.bb_env)", "Read(~/.env)", "Read(**/.env)",
          "Read(~/.claude/.credentials.json)", "Read(~/.claude/settings.json)", "Read(~/.claude/settings.local.json)",
          f"Read(/{CRED_FILE})", f"Read(/{HERE}/data/**)"]
SLACK = ["mcp__plugin_slack_slack"]  # only when slack_fallback.enabled
# Browser tools only when review.use_chrome is on; the run closes the tabs it opens (review-prs.md).
BROWSER = ["mcp__claude-in-chrome", "mcp__plugin_playwright_playwright", "mcp__playwright",
           "mcp__plugin_chrome-devtools-mcp_chrome-devtools", "mcp__chrome-devtools"]


def stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local(fmt="%Y-%m-%d %H:%M:%S"):
    return datetime.now().astimezone().strftime(fmt)


def write(rec):
    tmp = RUNS / f".{rec['id']}.tmp"
    tmp.write_text(json.dumps(rec))
    tmp.replace(RUNS / f"{rec['id']}.json")


def note(msg):
    with open(RUNS / "cron.log", "a") as f:
        f.write(f"{local()}  {msg}\n")


def prune():
    cut = time.time() - KEEP.total_seconds()
    for f in [*RUNS.glob("*.json"), *RUNS.glob("*.log")]:
        if f.name != "cron.log" and f.stat().st_mtime < cut:
            f.unlink(missing_ok=True)
    log = RUNS / "cron.log"
    if not log.exists():
        return
    oldest, keep, out = (datetime.now() - KEEP).strftime("%Y-%m-%d %H:%M:%S"), False, []
    for line in log.read_text().splitlines(keepends=True):
        if re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", line):
            keep = line[:19] >= oldest
        if keep:  # undated lines (a traceback) go with the dated line above them
            out.append(line)
    with open(log, "r+") as f:  # rewrite in place: cron's own >> redirect keeps appending to this inode
        f.write("".join(out))
        f.truncate()


def settings():
    try:
        return json.loads((PR_DIR / "config.json").read_text())
    except (OSError, ValueError):
        return {}


def workdir():
    """Where sessions start (local clones live under it): PR_WORKDIR, review.workdir, ~/Projects, home."""
    w = os.environ.get("PR_WORKDIR") or (settings().get("review") or {}).get("workdir")
    if w:
        return os.path.expanduser(w)
    return str(OWNER_HOME / "Projects") if (OWNER_HOME / "Projects").is_dir() else str(OWNER_HOME)


def _kv(path):
    out = {}
    try:
        for line in Path(path).read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip().removeprefix("export ").strip()] = v.strip().strip("'\"")
    except (OSError, ValueError):
        pass
    return out


def bb_creds():
    """Bitbucket email and token: the environment, the inbox credentials file, else the env block of ~/.claude/settings.json."""
    try:
        claude_env = json.loads((OWNER_HOME / ".claude" / "settings.json").read_text()).get("env") or {}
    except (OSError, ValueError):
        claude_env = {}
    sources = (os.environ, _kv(CRED_FILE), claude_env)
    pick = lambda k: next((s[k] for s in sources if s.get(k)), "")
    return pick("BITBUCKET_API_EMAIL"), pick("BITBUCKET_API_TOKEN")


def bb_auth():
    user, token = bb_creds()
    if not (user and token):
        raise RuntimeError(f"No Bitbucket token: set BITBUCKET_API_EMAIL and BITBUCKET_API_TOKEN in {CRED_FILE}")
    return "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()


def config():
    c = settings()
    names = {v: k for k, v in ((c.get("slack_fallback") or {}).get("author_slack_ids") or {}).items() if not k.startswith("_")}
    owner = (c.get("slack_fallback") or {}).get("dm_user_id")
    if owner:
        names[owner] = "you"
    return (c.get("bitbucket") or {}).get("repos") or [], names


def pr_keys(text, repos):
    """repo#id for every PR a dispatch prompt names: PR links, repo#123, or repo: x ... pr_id: 123."""
    text, keys = text or "", []
    for m in re.finditer(r"bitbucket\.org/[\w.-]+/([\w.-]+)/pull-requests/(\d+)", text):
        keys.append(f"{m[1]}#{m[2]}")
    for m in re.finditer(r"([\w.-]+)\s*#\s*(\d+)", text):
        if m[1] in repos:
            keys.append(f"{m[1]}#{m[2]}")
    m = re.search(r"\brepo\b\W{0,3}([\w.-]+).{0,120}?\bpr(?:_id)?\b\W{0,3}(\d+)", text, re.S | re.I)
    if m and m[1] in repos:
        keys.append(f"{m[1]}#{m[2]}")
    return list(dict.fromkeys(keys))


def brief(name, inp):
    """One line for the log: what a tool call was about."""
    if name == "Bash":
        return inp.get("command", "")[:300]
    if name in ("Agent", "Task"):
        return inp.get("description", "")
    for k in ("file_path", "pattern", "skill", "url", "query"):
        if inp.get(k):
            return str(inp[k])[:300]
    return json.dumps(inp)[:200]


class Session:
    """Reads the claude stream-json events: keeps the run record current and writes the readable log."""

    def __init__(self, rec, log):
        self.rec, self.log = rec, log
        self.repos, self.names = config()
        self.active, self.background, self.labels = {}, set(), {}
        self.result, self.denied = None, []
        rec.update(prs=[], active=[], messages=[])

    def line(self, text, who=None):
        self.log.write(f"{local('%H:%M:%S')}  {f'[{who}] ' if who else ''}{text}\n")
        self.log.flush()

    def changed(self):
        self.rec["active"] = list(dict.fromkeys(k for ks in self.active.values() for k in ks))
        write(self.rec)

    def feed(self, raw):
        try:
            ev = json.loads(raw)
        except ValueError:
            if raw.strip():
                self.line(raw.rstrip()[:500])
            return
        kind, who = ev.get("type"), self.labels.get(ev.get("parent_tool_use_id"))
        if kind == "assistant":
            for c in ev.get("message", {}).get("content") or []:
                if c.get("type") == "text" and not who and c.get("text", "").strip():
                    self.line(c["text"].strip()[:3000])
                elif c.get("type") == "tool_use":
                    self.tool(c, who)
        elif kind == "user":
            for c in ev.get("message", {}).get("content") or []:
                if not isinstance(c, dict) or c.get("type") != "tool_result":
                    continue
                if c.get("is_error"):
                    body = c.get("content")
                    body = body if isinstance(body, str) else " ".join(x.get("text", "") for x in body or [] if isinstance(x, dict))
                    self.line(f"  error: {body.strip()[:300]}", who)
                tid = c.get("tool_use_id")
                if tid in self.active and tid not in self.background:  # a foreground agent: its result is its end
                    self.active.pop(tid)
                    self.changed()
        elif kind == "system" and ev.get("subtype") == "task_started":
            self.background.add(ev.get("tool_use_id"))
        elif kind == "system" and ev.get("subtype") == "task_notification":
            tid = ev.get("tool_use_id")
            self.line(f"agent {ev.get('status', 'done')}: {self.labels.get(tid, ev.get('description', ''))}")
            if ev.get("status") in DONE and self.active.pop(tid, None) is not None:
                self.changed()
        elif kind == "result":
            self.denied += [d.get("tool_name") for d in ev.get("permission_denials") or []]
            self.rec["cost"] = ev.get("total_cost_usd", self.rec.get("cost"))
            self.rec["session_id"] = ev.get("session_id") or self.rec.get("session_id")
            if (ev.get("result") or "").strip() or self.result is None:
                self.result = ev

    def tool(self, c, who):
        name, inp = c.get("name", ""), c.get("input") or {}
        if name in ("Agent", "Task"):
            keys = pr_keys(f"{inp.get('description', '')}\n{inp.get('prompt', '')}", self.repos)
            label = self.labels[c.get("id")] = ", ".join(keys) or inp.get("description", "agent")
            self.line(f"agent started: {inp.get('description', '')}" + (f"  ({label})" if keys else ""), who)
            if keys and not who:
                self.active[c.get("id")] = keys
                self.rec["prs"] = list(dict.fromkeys(self.rec["prs"] + keys))
                self.changed()
        elif re.search(r"slack_(send|schedule)_message$", name):
            to, text = inp.get("channel_id", ""), inp.get("message") or inp.get("text") or ""
            self.rec["messages"].append({"at": stamp(), "to": to, "to_name": self.names.get(to, ""), "text": text[:8000],
                                         "prs": pr_keys(text, self.repos)})
            self.line(f"Slack DM to {self.names.get(to) or to}:\n{text}\n", who)
            write(self.rec)
        else:
            self.line(f"{name}  {brief(name, inp)}", who)


def command(trigger, repo, pr, name):
    prompt = f"/review-prs {repo} #{pr} force" if trigger == "manual" else "/review-prs"
    cfg = settings()
    review = cfg.get("review") or {}
    browser = bool(review.get("use_chrome"))
    slack = bool((cfg.get("slack_fallback") or {}).get("enabled"))
    return [CLAUDE, "-p", prompt, "--output-format", "stream-json", "--verbose", *(["--chrome"] if browser else []),
            "--permission-mode", review.get("permission_mode") or "dontAsk", "-n", name,
            "--disallowedTools", *DENIED,
            "--allowedTools", *ALLOWED, *(BROWSER if browser else []), *(SLACK if slack else [])]


def reap(p):
    """Kill everything the session started (MCP servers, npm, chrome-devtools, subagents).
    The session runs in its own process group, so killing the group frees the memory they hold."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            return  # nothing left in the group
        time.sleep(3 if sig == signal.SIGTERM else 0)


def run(trigger, repo=None, pr=None):
    RUNS.mkdir(parents=True, exist_ok=True)
    prune()
    rid = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + f"-{os.getpid()}"
    rec = {"id": rid, "trigger": trigger, "repo": repo, "pr": pr, "queued": stamp(), "status": "queued", "pid": os.getpid()}
    what = f"{repo}#{pr}" if repo else "scheduled sweep"
    with open(RUNS / ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if trigger == "cron":
                note(f"{trigger:6}  skipped: another review session is still running")
                return 0  # the next tick catches up
            write(rec)
            note(f"{trigger:6}  queued {what} behind the running session")
            fcntl.flock(lock, fcntl.LOCK_EX)  # manual: wait for the running review to finish
        name = local("pr-review-%Y-%m-%dT%H:%M:%S")
        rec.update(status="running", started=stamp(), session=name, log=f"{rid}.log")
        write(rec)
        note(f"{trigger:6}  {name}  started ({what})")
        env = {**os.environ, "CLAUDE_CONFIG_DIR": str(OWNER_HOME / ".claude")}
        user, token = bb_creds()  # bb.sh, run by the session, reads these
        if user and token:
            env.update(BITBUCKET_API_EMAIL=user, BITBUCKET_API_TOKEN=token)
        with open(RUNS / rec["log"], "w") as log:
            log.write(f"{name}  {trigger} run: {what}\n\n")
            s = Session(rec, log)
            try:
                p = subprocess.Popen(command(trigger, repo, pr, name), cwd=workdir(), env=env, text=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=True)  # own process group, so reap() can clean up
                timed_out = threading.Event()
                timer = threading.Timer(TIMEOUT, lambda: (timed_out.set(), reap(p)))
                timer.start()
                for raw in p.stdout:
                    s.feed(raw)
                p.wait()
                timer.cancel()
                reap(p)  # job done: free anything the session left running
                out = s.result or {}
                if timed_out.is_set():
                    rec.update(status="failed", summary=f"Stopped after {TIMEOUT // 60} minutes.")
                else:
                    rec.update(status="failed" if p.returncode or out.get("is_error") or not out else "ok",
                               summary=(out.get("result") or f"The session exited with code {p.returncode} and no result. See the log.")[-4000:])
            except OSError as e:
                rec.update(status="failed", summary=str(e)[-4000:])
            rec.update(denied=s.denied, active=[], ended=stamp())
            log.write(f"\n{local('%H:%M:%S')}  session ended: {rec['status']}\n\n{rec['summary']}\n")
        write(rec)
        mins = (datetime.fromisoformat(rec["ended"][:-1]) - datetime.fromisoformat(rec["started"][:-1])).seconds // 60
        note(f"{trigger:6}  {name}  {rec['status']} after {mins} min, {len(rec['prs'])} PR(s) reviewed, "
             f"{len(rec['messages'])} Slack DM(s), ${rec.get('cost') or 0:.2f}, log {rec['log']}")
    return 0 if rec["status"] == "ok" else 1


def enqueue(repo, pr):
    """Called by an inbox server that is not the owner: it can't use the owner's Claude login, so cron starts it."""
    QUEUE.mkdir(parents=True, exist_ok=True)  # normally made by the owner's queue tick; see own_queue()
    tmp = QUEUE / f".{os.getpid()}.tmp"
    tmp.write_text(json.dumps({"repo": repo, "pr": int(pr)}))
    tmp.chmod(0o644)  # the owner must be able to read it whatever this user's umask
    tmp.replace(QUEUE / f"{time.time_ns()}.json")


def own_queue():
    """The queue belongs to the owner, mode 1733: any user may drop a request in, only the owner lists or removes them.
    A queue made by another user's server (the owner can't enter it) is moved aside and replaced."""
    try:
        if QUEUE.exists() and QUEUE.stat().st_uid != OWNER_UID:
            QUEUE.rename(QUEUE.with_name(f"queue.foreign-{time.time_ns()}"))
            note("queue   moved aside a queue folder made by another user; press Review again for anything it held")
        QUEUE.mkdir(parents=True, exist_ok=True)
        QUEUE.chmod(0o1733)
        return True
    except OSError as e:
        note(f"queue   cannot use {QUEUE}: {e}")
        return False


def drain():
    rc = 0
    if os.getuid() != OWNER_UID or not own_queue():
        return 1
    for f in sorted(QUEUE.glob("*.json")):
        claimed = f.with_suffix(".taken")
        try:
            f.rename(claimed)  # a second drain started by the next minute's tick skips it
            req = json.loads(claimed.read_text())
        except (OSError, ValueError):
            continue
        finally:
            try:
                claimed.unlink(missing_ok=True)
            except OSError:
                pass
        repo, pr = str(req.get("repo", "")), str(req.get("pr", ""))
        # the queue is writable by another user: check again, and only for a configured repo
        if REPO_RX.match(repo) and repo in config()[0] and pr.isascii() and pr.isdigit():
            rc |= run("manual", repo, int(pr))
    return rc


def main(argv):
    if argv[:1] == ["cron"]:
        return run("cron")
    if argv[:1] == ["queue"]:
        return drain()
    if len(argv) == 3 and argv[0] == "manual" and REPO_RX.match(argv[1]) and argv[2].isascii() and argv[2].isdigit():
        return run("manual", argv[1], int(argv[2]))
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
