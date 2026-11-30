"""Tests for the rules, the persisted cursor and the HTTP flow, against a fake Jira.

python3 test_inbox.py            run tests
python3 test_inbox.py fake 9911  run only the fake Jira (for UI checks: JIRA_SITE=http://127.0.0.1:9911)
"""
import json, os, subprocess, sys, tempfile, threading, time, unittest
from unittest.mock import patch
from pathlib import Path
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

ME = "ME"


def adf(*lines):
    """lines of tokens: str -> text, ('@', id, name) -> mention, ('link', text) -> linked text."""
    paras = []
    for line in lines:
        content = []
        for t in line:
            if isinstance(t, str):
                content.append({"type": "text", "text": t})
            elif t[0] == "@":
                content.append({"type": "mention", "attrs": {"id": t[1], "text": "@" + t[2]}})
            else:
                content.append({"type": "text", "text": t[1], "marks": [{"type": "link", "attrs": {"href": t[1]}}]})
        paras.append({"type": "paragraph", "content": content})
    return {"type": "doc", "version": 1, "content": paras}


def user(i, name):
    return {"accountId": i, "displayName": name, "accountType": "atlassian", "avatarUrls": {"48x48": ""}}


def ts(minutes_ago):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def comment(cid, author, body, minutes_ago):
    t = ts(minutes_ago)
    return {"id": cid, "author": author, "body": body, "created": t, "updated": t}


ALICE, BOB, KD = user("A", "Alice Smith"), user("B", "Bob Jones"), user(ME, "Sam.Lee")


def fake_db():
    return {
        "OPS-1": {"fields": {"summary": "Returns export missing consignments", "status": {"name": "In Progress"},
                             "assignee": BOB, "reporter": ALICE, "priority": {"name": "High"},
                             "issuetype": {"name": "Bug"}, "resolution": None,
                             "description": "<p>Export from <b>Returns</b> drops consignment rows.</p>"},
                  "comments": [
                      comment("101", ALICE, adf(["Hi ", ("@", ME, "Sam.Lee"), " can you estimate this fix by Friday?"]), 300),
                      comment("102", BOB, adf(["Patched on staging."], ["FYI ", ("@", "A", "Alice Smith"), " ", ("@", ME, "Sam.Lee")]), 200),
                  ]},
        "OPS-2": {"fields": {"summary": "Manifest search by order type", "status": {"name": "To Do"},
                             "assignee": KD, "reporter": ALICE, "priority": {"name": "Medium"},
                             "issuetype": {"name": "Story"}, "resolution": None, "description": "<p>Add filter.</p>"},
                  "comments": [
                      comment("201", ALICE, adf(["Is the API change needed for this?"]), 100),
                      comment("202", BOB, adf(["See ", ("link", "https://x.test/?a=1")]), 90),
                  ]},
    }


DB = fake_db()
POSTED = []


def epoch(minutes_ago):
    return f"{(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).timestamp():.6f}"


def slack_msg(minutes_ago, payload):
    return {"type": "message", "bot_id": "B1", "ts": epoch(minutes_ago),
            "text": json.dumps(payload).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")}


TB = "Traceback (most recent call last):\n  File \"app.py\", line 15348, in file_from_s3\nAttributeError: 'NoneType' object has no attribute 'get_key'\n"
SLACK = {
    "C1": ("api_logs", [
        slack_msg(300, {"uk-api-prod": "Service level config: Premium not found for customer: 2048, using defaults"}),
        slack_msg(120, {"uk-api-prod": "Service level config: Premium not found for customer: 2091, using defaults"}),
        slack_msg(30, {"us-api-prod": {"method": "POST", "base_url": "https://x.test/v2/orders/10675183/confirm-date",
                                       "response": ["{\"error\": \"upstream timeout\"}"], "response_code": 502}}),
        slack_msg(20, {"staging-kube-api": "Event data not found for event code:BEP0257. Please review"}),
        slack_msg(10, {"uk-api-prod": "Deploy finished OK"}),
    ]),
    "C2": ("mobile_logs", [
        slack_msg(240, {"MOBILE - UK": {"message": "'NoneType' object has no attribute 'get_key'", "traceback": TB}}),
        slack_msg(60, {"MOBILE - UK": {"message": "'NoneType' object has no attribute 'get_key'", "traceback": TB}}),
        slack_msg(5, {"MOBILE - UK": {"message": "'NoneType' object has no attribute 'get_key'", "traceback": TB}}),
    ]),
    "C3": ("general", [slack_msg(5, {"x": "error everywhere"})]),
    "C4": ("uk-k8s-alerts", [
        {"ts": epoch(50), "text": "<!here>\n\n:rocket: *Keel Deployment Update*\nSuccessfully updated deployment prod-api-server-app-ns/apiserver-api-server 2.3.41-&gt;2.3.42"},
        {"ts": epoch(40), "attachments": [{"title": "[FIRING] CPUThrottlingHigh", "text": "*Namespace:* prod-mobile-app-ns\n\n*Description:* 42.86% throttling of CPU in namespace prod-mobile-app-ns for container mobile-beat in pod p on cluster ."}]},
        {"ts": epoch(30), "attachments": [{"title": "[FIRING] KubeHpaMaxedOut", "text": "*Namespace:* prod-api-app-ns"}]},
    ]),
}
SLACK_POSTS = []
BB_COMMENTS = []
PT_EVENTS = [
    {"id": "9001", "received_at": ts(50).replace(".000+0000", "Z"), "source_name": "uk-web-prod-1", "program": "web",
     "severity": "Error", "message": "Database connection failed: timeout after 30s (pool 4)"},
    {"id": "9002", "received_at": ts(15).replace(".000+0000", "Z"), "source_name": "us-web-prod-2", "program": "web",
     "severity": "Error", "message": "Database connection failed: timeout after 31s (pool 2)"},
]


SWO_CALLS = []
PNG = b"\x89PNG\r\n\x1a\nfake"
ATTS = {"5001": ("shot.png", "image/png", PNG), "5002": ("evil.html", "text/html", b"<script>alert(1)</script>"),
        "5003": ("creds.txt", "text/plain", b""), "5004": ("hop.png", "image/png", PNG)}  # 5004's media URL redirects off-host  # 5003's download redirects to file:// (must be refused)


class FakeJira(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        p = urlparse(self.path).path
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        if p.startswith("/slack/"):
            if self.headers.get("Authorization") != "Bearer xoxp-test":
                return self.reply({"ok": False, "error": "invalid_auth"})
            m = p.split("/")[2]
            if m == "auth.test":
                return self.reply({"ok": True, "url": "https://example.slack.test/"})
            if m == "users.conversations":
                return self.reply({"ok": True, "channels": [{"id": k, "name": v[0]} for k, v in SLACK.items()]})
            if m == "conversations.history":
                msgs = [x for x in SLACK[q["channel"]][1] if float(x["ts"]) > float(q["oldest"])]
                return self.reply({"ok": True, "messages": sorted(msgs, key=lambda x: -float(x["ts"])), "has_more": False})
        if p == "/swo/v1/logs":
            if self.headers.get("Authorization") != "Bearer swo-test":
                return self.reply({"message": "unauthorized"}, 401)
            SWO_CALLS.append(q)
            if q.get("pageSize") == "1000":  # real SWO rejected our first shape with this
                return self.reply({"message": "Request is invalid"}, 400)
            if q.get("pageSize") == "1":
                return self.reply({"logs": [], "pageInfo": {"prevPage": "", "nextPage": ""}})
            ev = lambda i, t, sev, m: {"id": i, "time": t, "message": m, "hostname": "uk-web-prod-1", "severity": sev, "program": "web"}
            if q.get("skipToken") == "p2":
                return self.reply({"logs": [ev("s3", "2026-11-17T10:00:09Z", "ERROR", "Database connection failed: timeout after 9s")],
                                   "pageInfo": {"prevPage": "p1", "nextPage": ""}})
            return self.reply({"logs": [ev("s1", "2026-11-17T10:00:01Z", "ERROR", "Database connection failed: timeout after 3s"),
                                        ev("s2", "2026-11-17T10:00:05Z", "WARN", "Slow query 812ms")],
                               "pageInfo": {"prevPage": "", "nextPage": "/swo/v1/logs?skipToken=p2"}})
        if p == "/pt/events/search.json":
            if self.headers.get("X-Papertrail-Token") != "pt-test":
                return self.reply({"message": "unauthorized"}, 401)
            evs = [e for e in PT_EVENTS if int(e["id"]) > int(q.get("min_id", 0))]
            return self.reply({"events": evs, "max_id": max([e["id"] for e in evs], default=q.get("min_id")),
                               "reached_record_limit": False})
        bb_pr = {"id": 8158, "title": "Fix totals", "state": "OPEN", "author": {"display_name": "Bob Builder"},
                 "source": {"commit": {"hash": "abc123"}, "branch": {"name": "fix"}}, "destination": {"branch": {"name": "main"}},
                 "updated_on": "2026-11-20T10:00:00+00:00", "links": {"html": {"href": "https://bitbucket.org/acme/api-server/pull-requests/8158"}},
                 "participants": [{"user": {"uuid": "{me}", "display_name": "Same Name"}, "role": "REVIEWER", "approved": False},
                                  {"user": {"uuid": "{other}", "display_name": "Same Name"}, "role": "REVIEWER", "approved": True}]}
        if p == "/bb/user":
            return self.reply({"uuid": "{me}"})
        if p == "/bb/repositories/acme/api-server/pullrequests/8158":
            return self.reply(bb_pr)
        if p == "/bb/repositories/acme/api-server/pullrequests":
            return self.reply({"values": [bb_pr] if 'reviewers.uuid="{me}"' in q.get("q", "") else []})
        if p == "/bb/repositories/acme/api-server/pullrequests/8158/comments/904":
            if not self.headers.get("Authorization", "").startswith("Basic "):
                return self.reply({"error": "auth"}, 401)
            return self.reply({"content": {"html": "<p><strong>Clean</strong> 0 blocker</p>"}, "user": {"display_name": "Me"}})
        if p == "/redir":  # cross-host when the test calls 127.0.0.1 and we bounce to localhost
            self.send_response(302)
            self.send_header("Location", f"http://{q.get('to', 'localhost')}:{self.server.server_port}/echo-auth")
            return self.end_headers()
        if p == "/echo-auth":
            return self.reply({"auth": bool(self.headers.get("Authorization") or self.headers.get("X-Papertrail-Token"))})
        if p == "/media/5004":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/media/5001")
            return self.end_headers()
        if p.startswith("/media/"):  # stands in for the signed api.media.atlassian.com URL: no auth header allowed
            name, mime, data = ATTS[p.split("/")[2]]
            self.send_response(400 if self.headers.get("Authorization") else 200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if p.startswith("/rest/api/3/attachment/"):
            aid = p.rsplit("/", 1)[1]
            if "/content/" in p or "/thumbnail/" in p:
                self.send_response(303)
                self.send_header("Location", "file:///etc/hostname" if aid == "5003" else f"http://127.0.0.1:{self.server.server_port}/media/{aid}")
                return self.end_headers()
            name, mime, data = ATTS[aid]
            return self.reply({"id": aid, "filename": name, "mimeType": mime, "size": len(data)})
        if p == "/rest/api/3/myself":
            return self.reply({"accountId": ME, "displayName": "Sam.Lee", "timeZone": "Europe/London"})
        if p == "/rest/api/3/user/viewissue/search":
            return self.reply([ALICE, BOB, user("C", "Carol White"), {"accountId": "bot", "accountType": "app"}])
        parts = p.split("/")
        if p.endswith("/comment"):
            cs = DB[parts[5]]["comments"]
            out = [dict(c, renderedBody="<p>" + c["id"] + ": rendered</p>") for c in cs]
            return self.reply({"comments": out, "total": len(out), "startAt": 0})
        if p.startswith("/rest/api/3/issue/"):
            i = DB[parts[5]]
            return self.reply({"key": parts[5], "fields": dict(i["fields"], created=ts(900), labels=[], attachment=[
                {"id": k, "filename": n, "mimeType": m, "size": len(b), "content": f"{inbox.SITE}/rest/api/3/attachment/content/{k}"}
                for k, (n, m, b) in ATTS.items()]),
                "renderedFields": {"description": i["fields"]["description"] + '<img src="/rest/api/3/attachment/content/5001" alt="shot.png">'}})
        self.reply({"error": p}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        p = urlparse(self.path).path
        if p.startswith("/bb/") and p.endswith("/comments"):
            BB_COMMENTS.append(body)
            return self.reply({"id": 990 + len(BB_COMMENTS), "links": {"html": {"href": "x"}}})
        if p == "/slack/chat.postMessage":
            SLACK_POSTS.append(body)
            return self.reply({"ok": True, "ts": "1.1"})
        if p == "/rest/api/3/search/jql":
            FakeJira.last_jql = body["jql"]
            return self.reply({"issues": [{"key": k, "fields": v["fields"]} for k, v in DB.items()], "isLast": True})
        if p == "/rest/api/3/search/approximate-count":
            FakeJira.count_jql = body["jql"]
            return self.reply({"count": sum((v["fields"].get("assignee") or {}).get("accountId") == ME
                                            and not v["fields"].get("resolution") for v in DB.values())})
        if p.endswith("/comment"):
            key = p.split("/")[5]
            POSTED.append((key, body))
            DB[key]["comments"].append(comment(str(900 + len(POSTED)), KD, body["body"], 0))
            return self.reply({"id": "x"}, 201)
        self.reply({}, 404)


def start(handler, port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__" and len(sys.argv) > 2 and sys.argv[1] == "fake":
    start(FakeJira, int(sys.argv[2]))
    print("fake jira on", sys.argv[2], flush=True)
    threading.Event().wait()

# --- configure inbox against the fake before import ---
TMP = tempfile.mkdtemp()
FAKE = start(FakeJira)
os.environ.update(JIRA_SITE=f"http://127.0.0.1:{FAKE.server_port}", INBOX_STATE=f"{TMP}/state.json",
                  INBOX_CREDENTIALS=f"{TMP}/creds", INBOX_PORT="0",
                  SLACK_API=f"http://127.0.0.1:{FAKE.server_port}/slack", PAPERTRAIL_API=f"http://127.0.0.1:{FAKE.server_port}/pt")
os.makedirs(f"{TMP}/pr-review"); os.environ.pop("INVOCATION_ID", None)
STREAM = [  # what claude -p --output-format stream-json prints: one PR agent, one Slack DM, the result
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Agent",
                                                   "input": {"description": "Review PR", "prompt": "repo: api-server\npr_id: 8158"}}]}},
    {"type": "system", "subtype": "task_started", "tool_use_id": "t1"},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Async agent launched"}]}},
    "SLEEP",
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "mcp__plugin_slack_slack__slack_send_message",
                                                   "input": {"channel_id": "U1", "message": "https://bitbucket.org/acme/api-server/pull-requests/8158 APPROVED"}}]}},
    {"type": "system", "subtype": "task_notification", "tool_use_id": "t1", "status": "completed"},
    {"type": "result", "result": "reviewed 1", "is_error": False, "session_id": "s1", "total_cost_usd": 0.5}]
open(f"{TMP}/claude", "w").write(f'#!/bin/sh\nprintf "%s\\n" "$@" > {TMP}/claude-args\n' + "".join(
    'sleep "${FAKE_CLAUDE_SLEEP:-0}"\n' if e == "SLEEP" else f"printf '%s\\n' '{json.dumps(e)}'\n" for e in STREAM))
os.chmod(f"{TMP}/claude", 0o755)
os.environ.update(PR_REVIEW_DIR=f"{TMP}/pr-review", PR_RUNS_DIR=f"{TMP}/pr-runs", CLAUDE_BIN=f"{TMP}/claude", PR_WORKDIR=TMP,
                  BB_API=f"http://127.0.0.1:{FAKE.server_port}/bb", BITBUCKET_API_EMAIL="me@example.com", BITBUCKET_API_TOKEN="bb")
open(f"{TMP}/creds", "w").write("JIRA_EMAIL=me@example.com\nJIRA_TOKEN=t\nSLACK_TOKEN=xoxp-test\nPAPERTRAIL_TOKEN=pt-test\n")
import inbox  # noqa: E402
inbox.MEDIA_URL = __import__("re").compile(rf"http://127\.0\.0\.1:{FAKE.server_port}/media/")  # the fake stands in for atlassian media
import k8s  # noqa: E402
import logs  # noqa: E402
import prrun  # noqa: E402
import prs  # noqa: E402


class Rules(unittest.TestCase):
    def c(self, body, author=ALICE):
        return {"author": author, "body": body}

    def test_direct_mention(self):
        self.assertEqual(inbox.classify(self.c(adf([("@", ME, "K"), " please check"])), ME, False), "mention")

    def test_fyi_mention_excluded(self):  # mirrors a real ticket's shape
        body = adf(["Please check now."], ["FYI ", ("@", "T", "Tanya"), " ", ("@", ME, "K")])
        self.assertEqual(inbox.classify(self.c(body), ME, False), "fyi")

    def test_each_fyi_word(self):
        for w in ["FYI", "fyv", "cc", "CC:", "for visibility", "keeping you in the loop", "in the loop"]:
            self.assertEqual(inbox.classify(self.c(adf([f"{w} ", ("@", ME, "K")])), ME, False), "fyi", w)

    def test_fyi_only_scopes_its_own_line(self):
        body = adf([("@", ME, "K"), " can you check"], ["FYI ", ("@", "T", "Tanya")])
        self.assertEqual(inbox.classify(self.c(body), ME, False), "mention")

    def test_fyi_word_inside_other_word_ignored(self):
        self.assertEqual(inbox.classify(self.c(adf(["Access ", ("@", ME, "K")])), ME, False), "mention")

    def test_own_comment_ignored(self):
        self.assertIsNone(inbox.classify(self.c(adf([("@", ME, "K"), " note"]), KD), ME, True))

    def test_rule5_question_on_assigned(self):
        self.assertEqual(inbox.classify(self.c(adf(["Any ETA?"])), ME, True), "question")
        self.assertIsNone(inbox.classify(self.c(adf(["Any ETA?"])), ME, False))

    def test_rule5_ignores_link_qmark_and_mentions_of_others(self):
        self.assertIsNone(inbox.classify(self.c(adf([("link", "https://x/?a=1")])), ME, True))
        self.assertIsNone(inbox.classify(self.c(adf([("@", "B", "Bob"), " done?"])), ME, True))


class Flow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        inbox.load_state()
        inbox.state["cursor"] = inbox.iso(datetime.now(timezone.utc) - timedelta(days=1))
        inbox.connect()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), inbox.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"

    def call(self, path, body=None, key=None):
        req = Request(self.url + path, method="POST" if body is not None else "GET",
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json", "X-Inbox-Key": key or inbox.KEY})
        with urlopen(req) as r:
            return json.load(r)

    def test_flow(self):
        inbox.sweep()
        self.assertIn('comment ~ "ME"', FakeJira.last_jql)
        self.assertIn("ORDER BY updated ASC", FakeJira.last_jql)
        st = self.call("/api/state")
        self.assertIsNone(st["error"])
        self.assertEqual(st["assigned"]["count"], 1)
        self.assertIn("resolution = Unresolved", FakeJira.count_jql)
        inb = [i for i in st["items"] if i["bucket"] == "inbox"]
        self.assertEqual([i["id"] for i in inb], ["101", "201"])  # 202 only a link; oldest first
        self.assertEqual(inb[1]["rule"], "question")
        self.assertEqual([(i["id"], i["rule"]) for i in st["items"] if i["bucket"] == "fyi"], [("102", "fyi")])

        # FYI expires 24h after landing, without going to History, and is never re-added
        inbox.state["items"]["102"]["added_at"] = inbox.iso(datetime.now(timezone.utc) - timedelta(hours=25))
        inbox.sweep()
        self.assertNotIn("102", [i["id"] for i in self.call("/api/state")["items"]])
        self.assertNotIn("102", [h["id"] for h in self.call("/api/history")])
        self.assertIn("102", inbox.state["expired"])

        # cursor persisted to disk; a restart resumes from it
        saved = json.loads(inbox.STATE_FILE.read_text())["cursor"]
        inbox.load_state()
        self.assertEqual(inbox.state["cursor"], saved)

        # wrong key is rejected
        with self.assertRaises(Exception):
            self.call("/api/ack", {"id": "101"}, key="nope")

        # acknowledge -> still listed (dimmed) until the next sweep, then history
        self.call("/api/ack", {"id": "101"})
        self.assertEqual(inbox.state["items"]["101"]["state"], "acked")
        inbox.sweep()
        st = self.call("/api/state")
        self.assertEqual([i["id"] for i in st["items"]], ["201"])
        self.assertEqual(self.call("/api/history")[0]["cleared_how"], "acknowledged")

        # reset to an earlier time re-scans but does not resurrect cleared items
        self.call("/api/reset", {"since": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()})
        inbox.sweep()
        self.assertEqual([i["id"] for i in self.call("/api/state")["items"]], ["201"])

        # users for mentions: apps filtered out
        self.assertEqual([u["name"] for u in self.call("/api/users?key=OPS-2&q=a")],
                         ["Alice Smith", "Bob Jones", "Carol White"])

        # detail
        d = self.call("/api/issue/OPS-2")
        self.assertEqual(len(d["comments"]), 2)
        self.assertEqual(d["url"], f"{inbox.SITE}/browse/OPS-2")

        # reply with a mention -> posted ADF, item acked, cleared at next sweep
        doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [
            {"type": "mention", "attrs": {"id": "C", "text": "@Carol White"}}, {"type": "text", "text": " please confirm"}]}]}
        self.call("/api/reply", {"id": "201", "key": "OPS-2", "adf": doc})
        self.assertEqual(POSTED[-1], ("OPS-2", {"body": doc}))
        inbox.sweep()
        self.assertEqual(self.call("/api/state")["items"], [])
        self.assertEqual(self.call("/api/history")[0]["cleared_how"], "replied from inbox")

        # replying in Jira itself auto-clears a new ask
        DB["OPS-1"]["comments"].append(comment("103", ALICE, adf([("@", ME, "K"), " another one"]), 1))
        inbox.sweep()
        self.assertEqual([i["id"] for i in self.call("/api/state")["items"]], ["103"])
        DB["OPS-1"]["comments"].append(comment("104", KD, adf(["done"]), 0))
        inbox.sweep()
        self.assertEqual(self.call("/api/state")["items"], [])
        self.assertEqual(self.call("/api/history")[0]["cleared_how"], "you commented in Jira")


    def test_attachments(self):
        d = self.call("/api/issue/OPS-2")
        png, html = d["attachments"][:2]
        self.assertEqual((png["name"], png["mime"]), ("shot.png", "image/png"))
        self.assertIn(f'src="/api/attachment/5001?k={inbox.ATT_KEY}"', d["description"])
        with urlopen(self.url + png["url"]) as r:
            self.assertEqual((r.read(), r.headers["Content-Type"]), (PNG, "image/png"))
            self.assertTrue(r.headers["Content-Disposition"].startswith("inline"))
        with urlopen(self.url + png["download"]) as r:
            self.assertIn("attachment; filename*=UTF-8''shot.png", r.headers["Content-Disposition"])
        with urlopen(self.url + html["url"]) as r:  # never served as runnable html on our origin
            self.assertEqual(r.headers["Content-Type"], "application/octet-stream")
            self.assertTrue(r.headers["Content-Disposition"].startswith("attachment"))
            self.assertIn("sandbox", r.headers["Content-Security-Policy"])
        for bad in ("/api/attachment/5001", "/api/attachment/5001?k=wrong", f"/api/attachment/..%2f?k={inbox.ATT_KEY}", f"/api/attachment/5001?k={inbox.KEY}"):  # POST key is not an attachment key
            with self.assertRaises(HTTPError) as e:
                urlopen(self.url + bad)
            self.assertEqual(e.exception.code, 403)
        with self.assertRaises(HTTPError) as e:  # Jira redirecting to file:// must not serve a local file
            urlopen(f"{self.url}/api/attachment/5003?k={inbox.ATT_KEY}")
        self.assertEqual(e.exception.code, 502)
        with self.assertRaises(HTTPError) as e:  # a later hop that leaves Atlassian media is refused too
            urlopen(f"{self.url}/api/attachment/5004?k={inbox.ATT_KEY}")
        self.assertEqual(e.exception.code, 502)

    def test_page_headers(self):
        with urlopen(self.url + "/") as r:
            csp, html = r.headers["Content-Security-Policy"], r.read().decode()
            self.assertEqual((r.headers["X-Frame-Options"], r.headers["Referrer-Policy"]), ("DENY", "no-referrer"))
        nonce = csp.split("'nonce-")[1].split("'")[0]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(html.count("<script"), html.count(f'<script nonce="{nonce}"'))  # every script carries this run's nonce
        self.assertNotIn("__INBOX_ATT_KEY__", html)

    def test_logs(self):
        def groups():
            return {(g["place"], g["source"]): g for g in self.call("/api/logs")["groups"]}
        inbox.log_sweep()
        r = self.call("/api/logs")
        self.assertEqual(r["errors"], {})
        self.assertEqual(r["channels"], ["api_logs", "mobile_logs"])  # only channels with "log" in the name; k8s alerts go to the strip
        self.assertFalse(any(g["place"] == "uk-k8s-alerts" for g in r["groups"]))
        inbox.k8s_sweep()
        k = self.call("/api/k8s")
        self.assertEqual((k["channels"], k["error"]), (["uk-k8s-alerts"], ""))
        self.assertEqual({a["app"]: a["status"] for a in k["apps"]}, {"mobile": "cpu", "api-server": "tag"})
        bot = logs.Slack("xoxb-x")
        bot.call = lambda *a, **k: {"channels": [{"id": "C1", "name": "general"}, {"id": "C2", "name": "x_logs"}]}
        self.assertEqual(bot.channels(set()), {"C1": "general", "C2": "x_logs"})  # bot token: every channel it was added to
        g = groups()
        self.assertNotIn(("api_logs", "uk-api-prod") , {k for k, v in g.items() if "Deploy" in v["title"]})  # info dropped
        sl = g[("api_logs", "uk-api-prod")]
        self.assertEqual((sl["count"], sl["severity"], sl["env"], sl["region"]), (2, "warning", "prod", "UK"))  # 2048+2091 grouped
        ep = g[("mobile_logs", "MOBILE - UK")]
        self.assertEqual((ep["count"], ep["severity"]), (3, "error"))
        self.assertTrue(ep["first_seen"] < ep["last_seen"])
        self.assertEqual(ep["count_24h"], 3)
        self.assertIn("/archives/C2/p", ep["link"])
        self.assertEqual(g[("api_logs", "us-api-prod")]["region"], "US")
        self.assertEqual(g[("api_logs", "staging-kube-api")]["env"], "staging")
        pt = [v for v in g.values() if v["origin"] == "papertrail"]
        self.assertEqual(len(pt), 2)  # same text on two hosts: UK and US stay separate groups
        self.assertEqual({v["region"] for v in pt}, {"UK", "US"})

        # a second sweep with nothing new changes nothing (cursors + seen ids)
        inbox.log_sweep()
        self.assertEqual(groups()[("mobile_logs", "MOBILE - UK")]["count"], 3)

        # acknowledge -> cleared into shared History at next sweep -> comes back when it recurs
        self.call("/api/logs/ack", {"id": ep["id"]})
        inbox.log_sweep()
        self.assertEqual(groups()[("mobile_logs", "MOBILE - UK")]["state"], "cleared")
        h = self.call("/api/history")[0]
        self.assertEqual((h["kind"], h["bucket"], h["key"]), ("log", "logs", "#mobile_logs"))
        SLACK["C2"][1].append(slack_msg(0, {"MOBILE - UK": {"message": "'NoneType' object has no attribute 'get_key'", "traceback": TB}}))
        inbox.log_sweep()
        back = groups()[("mobile_logs", "MOBILE - UK")]
        self.assertEqual((back["state"], back["count"], back["since_open"]), ("open", 4, 1))

        # ignore -> repeats keep counting but stay ignored; unignore brings it back
        self.call("/api/logs/ignore", {"id": back["id"]})
        SLACK["C2"][1].append(slack_msg(0, {"MOBILE - UK": {"message": "'NoneType' object has no attribute 'get_key'", "traceback": TB}}))
        inbox.log_sweep()
        ig = groups()[("mobile_logs", "MOBILE - UK")]
        self.assertEqual((ig["state"], ig["count"]), ("ignored", 5))
        self.assertEqual(self.call("/api/state")["logs"]["ignored"], 1)
        self.call("/api/logs/unignore", {"id": ig["id"]})
        self.assertEqual(groups()[("mobile_logs", "MOBILE - UK")]["state"], "open")

        # comment -> threaded reply on the latest occurrence, group acked
        self.call("/api/logs/reply", {"id": ig["id"], "text": "Looking into the S3 bucket config"})
        self.assertEqual(SLACK_POSTS[-1]["channel"], "C2")
        self.assertEqual(SLACK_POSTS[-1]["thread_ts"], ig["ref"])
        self.assertEqual(groups()[("mobile_logs", "MOBILE - UK")]["state"], "acked")

        # restore from History reopens the group
        inbox.log_sweep()
        self.call("/api/restore", {"id": self.call("/api/history")[0]["id"]})
        self.assertEqual(groups()[("mobile_logs", "MOBILE - UK")]["state"], "open")


class Titles(unittest.TestCase):  # shapes seen in the real SolarWinds/Papertrail feed, 2026-11-17
    def t(self, text, hint="ERROR"):
        return logs.analyse(text, (), hint)

    def test_python_logging_json(self):
        a = self.t('{ "Levelname": "ERROR", "Env": " ::: API - DEVELOPMENT - UK ::: ", "Name": "core_api.utility.phone", '
                   '"Lineno": 57, "Exc_info": null, "Message": "(1) The string supplied did not seem to be a phone number." }')
        self.assertEqual((a["title"], a["source"], a["env"], a["region"]),
                         ("(1) The string supplied did not seem to be a phone number.", "API - DEVELOPMENT - UK", "dev", "UK"))

    def test_repr_dict_message(self):
        msg = repr({"ip": "1.2.3.4", "method": "GET", "base_url": "https://api.example.com/v1/order/feedback/get",
                    "response_code": 404, "response": '{"message": "No feedback"}'})
        a = self.t(json.dumps({"Levelname": "ERROR", "Env": " ::: API - PRODUCTION ::: ", "Message": msg}))
        self.assertEqual(a["title"], 'GET /v1/order/feedback/get -> 404 {"message": "No feedback"}')

    def test_prefix_then_json(self):
        a = self.t("<Flask 'mobile'>: 17590 ERROR {   \"message\": \"Image_upload breaks due to case 2 Exception:\", \"data\": \"x\" }")
        self.assertEqual((a["title"], a["source"]), ("Image_upload breaks due to case 2 Exception:", "mobile"))

    def test_key_value_text(self):
        a = self.t("<11>   Message type:   ERROR   Location:   /app/utils.py:7799   Message:   Error predicting cost for order 1: boom")
        self.assertEqual(a["title"], "Error predicting cost for order 1: boom")

    def test_service_header(self):
        a = self.t("-- SERVICE: NOTIFIER, ENV: LOCAL -- REGION: UK -- 2026-11-17 14:08:51,867 92c6-68lt6 ERROR "
                   "Error processing Zoom webhook: 'NoneType' object has no attribute 'get' Traceback (most recent call last):"
                   "   File \"x.py\", line 3, in f     y   AttributeError: 'NoneType' object has no attribute 'get'", "")
        self.assertEqual((a["source"], a["env"], a["region"], a["severity"]), ("NOTIFIER - LOCAL - UK", "dev", "UK", "error"))
        self.assertTrue(a["title"].startswith("Error processing Zoom webhook: 'NoneType'"))
        w = self.t("-- SERVICE: NOTIFIER, ENV: LOCAL -- REGION: UK -- 2026-11-17 14:09:00,248 92c6-68lt6 WARNING "
                   "code 'x' is not numeric; defaulting error_code to 400", "")
        self.assertEqual(w["severity"], "warning")  # stated level wins over the word "error"

    def test_emoji_codes_dropped(self):
        a = self.t('{"Env": " ::: PORTAL - STAGING ::: ", "Msg": ":sad_pepe: STAGING :sad_pepe: \\nAmbiguous account numbers"}')
        self.assertEqual((a["title"], a["env"]), ("STAGING Ambiguous account numbers", "staging"))

    def test_slack_header_and_refs(self):
        a = self.t(':sad_pepe: API-server\n        (TESTING-UK) :sad_pepe:\n{"Levelname": "ERROR", "Msg": "Failed to update order activity. Database error. Reference: 517dd44b"}', "")
        self.assertEqual((a["source"], a["env"], a["region"]), ("API-server (TESTING-UK)", "dev", "UK"))
        self.assertEqual(a["title"], "Failed to update order activity. Database error. Reference: 517dd44b")
        self.assertEqual(logs.normalize(a["title"]), logs.normalize("Failed to update order activity. Database error. Reference: f84b2e10"))
        b = self.t(':this_is_fine: API_SERVER - WORKER (PRODUCTION-Worker-UK) :this_is_fine:\n "job(4138): Error: Traceback (most recent call last):\\n  File \\"x.py\\", line 1\\nVendorError: boom"', "")
        self.assertEqual((b["title"], b["env"]), ("job(4138): Error | VendorError: boom", "prod"))

    def test_rebuild_on_upgrade(self):
        L = logs.blank(); L.pop("ver"); L["groups"] = {"x": {"state": "open"}}; L["seen"] = ["pt:1"]
        st = {"logs": L}
        stale = st["logs"].get("ver") != logs.ANALYSER
        self.assertTrue(stale)
        logs.rebuild(L)
        self.assertEqual((L["groups"], L["seen"], L["ver"]), ({}, [], logs.ANALYSER))

    def test_ip_hosts_do_not_split_groups(self):
        self.assertEqual((logs._host("203.0.113.7"), logs._host("uk-web-prod-1")), ("", "uk-web-prod-1"))


class Hardening(unittest.TestCase):
    def test_token_not_sent_off_host(self):
        base, auth = f"127.0.0.1:{FAKE.server_port}", {"Authorization": "Bearer secret"}
        self.assertEqual(logs._get_json(f"http://{base}/redir?to=localhost", auth), {"auth": False})
        self.assertEqual(logs._get_json(f"http://{base}/redir?to=127.0.0.1", auth), {"auth": True})

    def test_papertrail_token_not_sent_off_host(self):
        base = f"127.0.0.1:{FAKE.server_port}"
        self.assertEqual(logs._get_json(f"http://{base}/redir?to=localhost", {"X-Papertrail-Token": "s"}), {"auth": False})

    def test_deep_nesting_does_not_crash(self):
        deep = "[" * 3000 + "]" * 3000
        self.assertIsInstance(logs.analyse(deep)["title"], str)
        self.assertIsInstance(logs.headline([[[[[[[[[[[["x"]]]]]]]]]]]]), str)

    def test_service_header_regex_linear(self):
        t = time.time()
        logs.SVC_RX.match("-- SERVICE: a, ENV: " + " " * 4000 + "x")
        logs.SVC_RX.match("-- SERVICE: a, ENV: b --" + " \t" * 4000)
        self.assertLess(time.time() - t, 0.2)

    def test_external_url_containing_jira_link_keeps_no_key(self):
        evil = f'<img src="https://evil.test/?u={inbox.SITE}/rest/api/3/attachment/content/5001">'
        self.assertNotIn(inbox.ATT_KEY, inbox.absolutize(evil))
        ok = f'<img src="{inbox.SITE}/rest/api/3/attachment/content/5001">'
        self.assertIn(inbox.ATT_KEY, inbox.absolutize(ok))

    def test_k8s_apps_capped(self):
        K, t = k8s.blank(), datetime.now(timezone.utc)
        for i in range(k8s.APP_CAP + 20):
            ev = {"kind": "tag", "firing": True, "app": f"a{i}", "ns": "", "alert": "d", "what": "d 1 to 2", "version": "2"}
            k8s.ingest(K, "UK", ev, t - timedelta(seconds=i), "")
        k8s.ingest(K, "UK", dict(ev, app="old", version="3"), t - timedelta(days=40), "")
        k8s.expire(K, t)
        self.assertEqual(len(K["apps"]), k8s.APP_CAP)
        self.assertNotIn("UK|old", K["apps"])

    def test_unslack_linear(self):
        t = time.time()
        logs.unslack("<http:" * 8000)
        self.assertLess(time.time() - t, 0.5)
        self.assertEqual(logs.unslack("see <https://x.test/a|here> &lt;b&gt;"), "see https://x.test/a <b>")

    def test_trim_caps_groups(self):
        now = datetime.now(timezone.utc)
        g = lambda i, days, st="open": {"id": i, "state": st, "hits": [], "recent": [], "last_seen": logs.iso(now - timedelta(days=days))}
        L = {"seen": [], "groups": {x["id"]: x for x in [g("new", 0), g("old", 30), g("old-ignored", 30, "ignored")]
                                    + [g(f"n{i}", 1) for i in range(logs.GROUP_CAP)]}}
        logs.trim(L)
        self.assertNotIn("old", L["groups"])
        self.assertIn("old-ignored", L["groups"])  # ignore rules are kept forever
        self.assertEqual(sum(x["state"] != "ignored" for x in L["groups"].values()), logs.GROUP_CAP)
        self.assertIn("new", L["groups"])

    def test_trim_keeps_quiet_groups_fifteen_days(self):
        now = datetime.now(timezone.utc)
        rec = [{"at": "x", "text": str(i)} for i in range(logs.RECENT)]
        g = lambda i, days: {"id": i, "state": "open", "hits": [], "recent": list(rec), "last_seen": logs.iso(now - timedelta(days=days))}
        L = {"seen": [], "groups": {x["id"]: x for x in [g("today", 0), g("d14", 14), g("d16", 16)]}}
        logs.trim(L)
        self.assertEqual(sorted(L["groups"]), ["d14", "today"])  # 15 days without a repeat drops it, not 24 h
        self.assertEqual(len(L["groups"]["today"]["recent"]), logs.RECENT)
        self.assertEqual(len(L["groups"]["d14"]["recent"]), logs.QUIET_RECENT)  # quiet groups are slimmed, not dropped

    def test_status_fields(self):
        f = {"status": {"name": "Done", "statusCategory": {"key": "done"}}}
        self.assertEqual(inbox.status_fields(f), {"status": "Done", "status_cat": "done"})
        self.assertEqual(inbox.status_fields({}), {"status": "", "status_cat": ""})


class K8s(unittest.TestCase):  # message shapes copied from #uk-k8s-alerts / #us_k8s_alerts, 2026-11-17
    CPU = {"attachments": [{"title": "[FIRING] CPUThrottlingHigh", "text": "*Severity:* info\n\n*Namespace:* prod-mobile-app-ns\n\n"
           "*Summary:* Processes experience elevated CPU throttling.\n\n*Description:* 42.86% throttling of CPU in namespace "
           "prod-mobile-app-ns for container mobile-beat in pod mobile-prod-beat-96465c7d8-kb7sq on cluster .\n\n*Runbook:* <https://x>"}]}
    CPU_OK = {"attachments": [{"title": "[RESOLVED] CPUThrottlingHigh", "text": "*Severity:* info\n\n*Namespace:* prod-mobile-app-ns\n\n*Description:* \n"}]}
    MEM = {"attachments": [{"title": "[FIRING] KubeMemoryOvercommit", "text": "*Namespace:* \n\n*Summary:* Cluster has overcommitted memory resource requests.\n"}]}
    HPA = {"attachments": [{"title": "[FIRING] KubeHpaMaxedOut", "text": "*Namespace:* prod-api-app-ns\n"}]}

    @staticmethod
    def keel(dep):
        return {"text": f"<!here>\n\n:rocket: *Keel Deployment Update*\nSuccessfully updated deployment prod-api-server-app-ns/{dep} 2.3.41-&gt;2.3.42"}

    def test_parse(self):
        (c,) = k8s.parse(k8s.message_text(self.CPU))
        self.assertEqual((c["kind"], c["firing"], c["app"], c["what"]), ("cpu", True, "mobile", "42.86% throttled in mobile-beat"))
        (m,) = k8s.parse(k8s.message_text(self.MEM))
        self.assertEqual((m["kind"], m["app"]), ("mem", "cluster"))
        self.assertEqual(k8s.parse(k8s.message_text(self.HPA)), [])  # not CPU / memory / tag: ignored
        (t,) = k8s.parse(k8s.message_text(self.keel("apiserver-api-server-worker")))
        self.assertEqual((t["kind"], t["app"], t["version"]), ("tag", "api-server", "2.3.42"))
        self.assertEqual(k8s.app_of("us-prod-data-sync-app-ns"), "data-sync")
        self.assertEqual((k8s.cluster_of("uk-k8s-alerts"), k8s.cluster_of("us_k8s_alerts")), ("UK", "US"))

    def test_status_flow(self):
        K, t0 = k8s.blank(), datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
        msgs = [self.keel("apiserver-api-server"), self.keel("apiserver-api-server-worker"), self.CPU, self.CPU, self.MEM]

        class Sl:
            def team_url(self): return "https://t.slack.com/"
            def history(self, cid, oldest): return [dict(m, ts=f"{int(t0.timestamp()) + i}.000100") for i, m in enumerate(msgs)]
        evs = k8s.collect(Sl(), K, {"C1": "uk-k8s-alerts"}, t0)
        new = [k8s.ingest(K, *e) for e in evs]
        self.assertEqual(new, [True, False, True, False, True])  # 2nd deployment of the same rollout and the repeat CPU alert don't re-notify
        v = {a["app"]: a for a in k8s.view(K, t0)}
        self.assertEqual((v["api-server"]["status"], v["api-server"]["tag"]["deploys"]), ("tag", ["apiserver-api-server", "apiserver-api-server-worker"]))
        self.assertEqual((v["mobile"]["status"], v["cluster"]["status"]), ("cpu", "mem"))
        self.assertTrue(k8s.ingest(K, "UK", k8s.parse(k8s.message_text(self.CPU_OK))[0], t0, ""))
        later = t0 + timedelta(hours=5)
        k8s.expire(K, later)
        v = {a["app"]: a["status"] for a in k8s.view(K, later)}
        self.assertEqual(v, {"api-server": "ok", "mobile": "ok", "cluster": "ok"})  # resolved, stale and old tag all go green


class SolarWinds(unittest.TestCase):
    def test_swo_fallback(self):
        L = logs.blank(); L["since"] = "1794900000"
        pt = f"http://127.0.0.1:{FAKE.server_port}/pt"
        swo = f"http://127.0.0.1:{FAKE.server_port}/swo/v1"
        occs = logs.collect_papertrail("swo-test", L, "error OR warn", pt, swo_base=swo)  # classic 401s, SWO accepts
        self.assertEqual(L["papertrail"]["swo_base"], swo)
        self.assertEqual([o["oid"] for o in occs], ["swo:s1", "swo:s2", "swo:s3"])  # followed nextPage
        self.assertEqual(logs.severity_of("Slow query", None, "WARN"), "warning")
        self.assertEqual(L["papertrail"]["swo_since"], "2026-11-17T10:00:09Z")
        self.assertEqual(SWO_CALLS[1]["startTime"], "2026-11-17T07:20:00Z")
        self.assertEqual(L["papertrail"]["swo_shape"]["pageSize"], 100)  # fell back after the 400
        n = len(SWO_CALLS)
        logs.collect_papertrail("swo-test", L, "error", pt)  # remembered region + shape: straight in, from the new cursor
        self.assertEqual((SWO_CALLS[n]["startTime"], SWO_CALLS[n]["pageSize"]), ("2026-11-17T10:00:09Z", "100"))
        with self.assertRaisesRegex(RuntimeError, "ingestion token"):
            logs.collect_papertrail("bad", logs.blank() | {"since": "1794900000"}, "error", pt, swo_base=swo)


class Reviews(unittest.TestCase):
    def setUp(self):
        t = datetime.now(timezone.utc)
        z = lambda h: (t - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rv = [{"repo": "api-server", "id": 8158, "approved": False, "verdict": "old", "reviewed_at": z(5), "comment_id": 903},
              {"repo": "api-server", "id": 8158, "approved": True, "verdict": "clean", "reviewed_at": z(1), "comment_id": 904},
              {"repo": "gateway", "id": 1, "approved": True, "verdict": "x", "reviewed_at": z(30)},  # older than 24 h
              {"repo": "billing-api", "id": 2, "approved": False, "verdict": "y", "reviewed_at": None}]
        (prs.PR_DIR / "state.json").write_text(json.dumps({"reviewed": rv}))
        (prs.PR_DIR / "config.json").write_text(json.dumps({"bitbucket": {"workspace": "acme", "repos": ["api-server", "billing-api"]},
                                                             "slack_fallback": {"author_slack_ids": {"Bob Builder": "U1"}}}))
        prs._cache["mtime"] = None
        prs._comments.clear()

    def wait_run(self, n=1):
        for _ in range(100):
            done = [r for r in prs.runs(datetime.now(timezone.utc)) if r["status"] not in ("queued", "running")]
            if len(done) >= n:
                return done
            time.sleep(0.05)
        self.fail("runner did not finish")

    def test_reviews_window_and_dedupe(self):
        r = prs.reviews(datetime.now(timezone.utc))
        self.assertEqual([(x["key"], x["approved"], x["times"], x["comment_id"]) for x in r], [("api-server#8158", True, 2, 904)])

    def test_manual_start_queues_when_server_is_another_user(self):
        bb = "https://bitbucket.org/acme"
        owner, real_run, ran = prrun.OWNER_UID, prrun.run, []
        prrun.OWNER_UID, prrun.run = -1, lambda *a: ran.append(a) or 0
        try:
            self.assertEqual(prs.start(f"{bb}/api-server/pull-requests/8158"), {"repo": "api-server", "pr": 8158, "queued": True})
            (prrun.QUEUE / "1.json").write_text('{"repo": "../etc", "pr": 1}')  # the queue is writable by another user
            self.assertEqual(prrun.main(["queue"]), 1)  # only the owner drains: nothing ran, nothing removed
            self.assertEqual((ran, len(list(prrun.QUEUE.glob("*.json")))), ([], 2))
            prrun.OWNER_UID = owner
            self.assertEqual(prrun.main(["queue"]), 0)
            self.assertEqual(prrun.QUEUE.stat().st_mode & 0o7777, 0o1733)
            self.assertEqual(ran, [("manual", "api-server", 8158)])
            self.assertEqual(list(prrun.QUEUE.iterdir()), [])
        finally:
            prrun.OWNER_UID, prrun.run = owner, real_run

    def test_bitbucket_token_sources(self):
        cred = Path(TMP) / "bb-creds"
        cred.write_text("# x\nexport BITBUCKET_API_EMAIL='file@example.com'\nBITBUCKET_API_TOKEN=\"t-file\"\n")
        saved, prrun.CRED_FILE = prrun.CRED_FILE, cred
        try:
            self.assertEqual(prrun.bb_creds(), ("me@example.com", "bb"))  # the environment wins
            with patch.dict(os.environ, {"BITBUCKET_API_EMAIL": "", "BITBUCKET_API_TOKEN": ""}):
                self.assertEqual(prrun.bb_creds(), ("file@example.com", "t-file"))
        finally:
            prrun.CRED_FILE = saved

    def test_config_example_is_usable(self):
        ex = json.loads((Path(__file__).parent / "review" / "config.example.json").read_text())
        (prs.PR_DIR / "config.json").write_text(json.dumps(ex))
        self.assertEqual(prs.config(), {"workspace": "your-workspace", "repos": ["your-repo", "another-repo"]})
        self.assertFalse(ex["review"]["use_chrome"])

    def test_bb_helper(self):
        cred = Path(TMP) / "bb-creds2"
        cred.write_text("BITBUCKET_API_EMAIL=a@example.com\nBITBUCKET_API_TOKEN=tok\n")
        env = {**os.environ, "BITBUCKET_API_EMAIL": "", "BITBUCKET_API_TOKEN": "", "INBOX_CREDENTIALS": str(cred),
               "PR_REVIEW_CONFIG": str(prs.PR_DIR / "config.json")}
        bb = lambda *a, **kw: subprocess.run([str(Path(__file__).parent / "review" / "bb.sh"), *a], env={**env, **kw},
                                             capture_output=True, text=True, timeout=30)
        self.assertEqual(bb("approved", "api-server", "8158").stdout.strip(), "false")  # matched by uuid, not the shared name
        self.assertEqual(json.loads(bb("info", "api-server", "8158").stdout)["head_commit"], "abc123")
        rows = bb("open-for-me", "24").stdout.splitlines()
        self.assertEqual([r.split("\t")[:3] for r in rows[1:]], [["api-server", "8158", "abc123"]])
        self.assertEqual(bb("info", "api-server", "1", INBOX_CREDENTIALS="/nonexistent").returncode, 78)
        # arguments may come from PR text: unconfigured repos, bad ids and path traversal are refused
        self.assertEqual(bb("comment", "other-repo", "1", "-").returncode, 64)
        self.assertEqual(bb("info", "api-server", "1;id").returncode, 64)
        self.assertEqual(bb("file", "api-server", "abc1234", "../../etc").returncode, 64)
        body = Path("/tmp") / f"bbtest-{os.getpid()}.md"
        body.write_text("**Clean**: 0 blocker")
        try:
            r = bb("comment", "api-server", "8158", str(body))
            self.assertEqual((r.returncode, BB_COMMENTS[-1]["content"]["raw"]), (0, "**Clean**: 0 blocker"))
            r = bb("inline-comment", "api-server", "8158", "a.py", "12", str(body))
            self.assertEqual((r.returncode, BB_COMMENTS[-1]["inline"]), (0, {"path": "a.py", "to": 12}))
        finally:
            body.unlink()
        self.assertEqual(bb("comment", "api-server", "8158", "/etc/passwd").returncode, 64)  # body files only from /tmp
        self.assertEqual(bb("diff-to", "api-server", "8158", "/home/x.diff").returncode, 64)
        self.assertEqual(bb("diff-to", "api-server", "../../x", "/tmp/a.diff").returncode, 64)  # id checked for every command
        self.assertEqual(bb("file", "api-server", "abc1234", "a.py?x=1").returncode, 64)
        self.assertEqual(bb("file", "api-server", "abc1234", "%2e%2e/x").returncode, 64)

    def test_state_helper(self):
        state, cfg = Path(TMP) / "st.json", Path(TMP) / "st-config.json"
        cfg.write_text('{"bitbucket": {"repos": ["a", "b"]}}')
        sh = lambda *a, inp="": subprocess.run([str(Path(__file__).parent / "review" / "state.sh"), *a], input=inp,
                                               env={**os.environ, "PR_REVIEW_STATE": str(state), "PR_REVIEW_CONFIG": str(cfg)},
                                               capture_output=True, text=True, timeout=30)
        self.assertEqual(sh("upsert", inp='{"repo": "a", "id": 1, "verdict": "old"}').stdout.strip(), "1")
        f = Path("/tmp") / f"sttest-{os.getpid()}.json"
        f.write_text('[{"repo": "a", "id": 1, "verdict": "new"}, {"repo": "b", "id": 1}]')
        try:
            self.assertEqual(sh("upsert", str(f)).returncode, 0)
        finally:
            f.unlink()
        self.assertEqual([(e["repo"], e.get("verdict")) for e in json.loads(state.read_text())["reviewed"]],
                         [("a", "new"), ("b", None)])  # replaced by repo + id, not duplicated
        self.assertEqual(sh("upsert", inp='{"id": 2}').returncode, 65)
        # entries come from a session that read PR text: unknown repos, script URLs and extra fields are refused or dropped
        self.assertEqual(sh("upsert", inp='{"repo": "evil", "id": 3}').returncode, 65)
        bad = sh("upsert", inp='{"repo": "a", "id": 4, "url": "javascript:alert(1)"}')
        self.assertEqual((bad.returncode, bad.stderr.strip()), (65, "ERROR: state not saved: url must be a bitbucket.org link"))
        self.assertEqual(sh("upsert", inp='{"repo": "a", "id": 5, "x": "<script>"}').returncode, 0)
        self.assertNotIn("x", json.loads(state.read_text())["reviewed"][-1])
        self.assertRegex(sh("now").stdout.strip(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(sh("upsert", "/etc/hostname").returncode, 64)

    def test_manual_start_validates_and_forces(self):
        bb = "https://bitbucket.org/acme"
        for url in (f"{bb}/not-a-repo/pull-requests/1", f"{bb}/api-server/pull-requests/12a", f"{bb}/api-server/pull-requests/",
                    "https://bitbucket.org/other/api-server/pull-requests/1", "api-server#1", f"{bb}/api-server/pull-requests/١٢",
                    "https://evil.example/bitbucket.org/acme/api-server/pull-requests/1"):
            with self.assertRaises(ValueError, msg=url):
                prs.start(url)
        for f in [*prrun.RUNS.glob("*.json"), *prrun.RUNS.glob("*.log")]:
            f.unlink()
        os.environ["FAKE_CLAUDE_SLEEP"] = "1"
        try:
            self.assertEqual(prs.start(f"{bb}/api-server/pull-requests/8158/diff#chg"), {"repo": "api-server", "pr": 8158})
            for _ in range(60):  # mid-run: the PR its agent is on shows as being reviewed, under the session's name
                now_ = prs.view(datetime.now(timezone.utc))["reviewing"]
                if now_:
                    break
                time.sleep(0.05)
            self.assertEqual([x["key"] for x in now_], ["api-server#8158"])
            self.assertRegex(now_[0]["session"], r"^pr-review-\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        finally:
            os.environ.pop("FAKE_CLAUDE_SLEEP")
        run = self.wait_run()[0]
        self.assertEqual((run["status"], run["trigger"], run["repo"], run["pr"], run["summary"], run["active"]),
                         ("ok", "manual", "api-server", 8158, "reviewed 1", []))
        self.assertEqual([(m["to_name"], m["prs"]) for m in run["messages"]], [("Bob Builder", ["api-server#8158"])])
        args = open(f"{TMP}/claude-args").read().split("\n")
        self.assertEqual(args[:2], ["-p", "/review-prs api-server #8158 force"])
        self.assertNotIn("--chrome", args)  # opt-in: review.use_chrome
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")  # only the allow-list runs
        self.assertFalse({"Write", "Edit", "mcp__claude-in-chrome", "mcp__plugin_slack_slack"} & set(args))
        self.assertFalse([a for a in args if a.startswith(("Bash(git", "Bash(jq"))])  # no general shell commands
        self.assertIn("Read(~/.ssh/**)", args[args.index("--disallowedTools"):args.index("--allowedTools")])
        cfg = json.loads((prs.PR_DIR / "config.json").read_text())
        (prs.PR_DIR / "config.json").write_text(json.dumps({**cfg, "review": {"use_chrome": True}}))
        try:
            cmd = prrun.command("cron", None, None, "x")
            self.assertIn("--chrome", cmd)
            self.assertIn("mcp__claude-in-chrome", cmd)  # browser tools come with use_chrome
        finally:
            (prs.PR_DIR / "config.json").write_text(json.dumps(cfg))
        self.assertEqual(args[args.index("-n") + 1], run["session"])
        text = prs.log(run["id"])["text"]
        self.assertIn("Slack DM to Bob Builder", text)
        self.assertIn("agent completed: api-server#8158", text)
        self.assertIn("started (api-server#8158)", prs.log("cron")["text"])
        for bad in ("../state", "cron.log", "", "20261119T120001-1/../../x"):
            with self.assertRaises(ValueError):
                prs.log(bad)
        # the review it wrote is tied back to that session, with the DM that went out
        rv = json.loads((prs.PR_DIR / "state.json").read_text())
        rv["reviewed"].append({"repo": "api-server", "id": 8158, "approved": False, "verdict": "1 blocker; 2 minors", "comment_id": 905,
                               "reviewed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        (prs.PR_DIR / "state.json").write_text(json.dumps(rv)); prs._cache["mtime"] = None
        r = prs.view(datetime.now(timezone.utc))["reviews"][0]
        self.assertEqual((r["session"], r["tags"], len(r["messages"])), (run["session"], {"blocker": 1, "minor": 2}, 1))

    def test_prune_keeps_five_days(self):
        prrun.RUNS.mkdir(parents=True, exist_ok=True)
        old, new = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d %H:%M:%S"), (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        (prrun.RUNS / "cron.log").write_text(f"{old}  cron    gone\nTraceback (old)\n{new}  cron    kept\nTraceback (new)\n")
        stale = prrun.RUNS / "20200101T000000-1.log"
        stale.write_text("x"); os.utime(stale, (0, 0))
        prrun.prune()
        self.assertEqual((prrun.RUNS / "cron.log").read_text(), f"{new}  cron    kept\nTraceback (new)\n")
        self.assertFalse(stale.exists())

    def test_cron_skips_while_a_review_runs(self):
        import fcntl
        prrun.RUNS.mkdir(parents=True, exist_ok=True)
        for f in prrun.RUNS.glob("*.json"):
            f.unlink()
        with open(prrun.RUNS / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(prrun.run("cron"), 0)
        self.assertEqual(list(prrun.RUNS.glob("*.json")), [])  # skipped quietly, no record
        self.assertEqual(prrun.main(["manual", "api-server", "1;rm"]), 2)

    def test_stale_running_record_shows_failed(self):
        prrun.RUNS.mkdir(parents=True, exist_ok=True)
        old = (datetime.now(timezone.utc) - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (prrun.RUNS / "x.json").write_text(json.dumps({"id": "x", "trigger": "cron", "status": "running", "queued": old, "started": old}))
        self.assertEqual([r["status"] for r in prs.runs(datetime.now(timezone.utc)) if r["id"] == "x"], ["failed"])
        (prrun.RUNS / "x.json").unlink()

    def test_comment_only_for_recorded_reviews(self):
        self.assertIn("<strong>Clean</strong>", prs.comment("api-server", "8158", "904")["html"])
        with self.assertRaises(ValueError):
            prs.comment("api-server", "8158", "999")  # not a comment the loop posted: never proxied

    def test_endpoints(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), inbox.H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}"
        with urlopen(url + "/api/prs") as r:
            d = json.load(r)
        self.assertEqual((len(d["reviews"]), d["repos"]), (1, ["api-server", "billing-api"]))
        req = Request(url + "/api/prs/review", data=b'{"url":"https://bitbucket.org/acme/api-server/pull-requests/1"}', method="POST", headers={"X-Inbox-Key": "nope"})
        with self.assertRaises(HTTPError) as e:
            urlopen(req)
        self.assertEqual(e.exception.code, 403)
        req = Request(url + "/api/prs/review", data=b'{"url":"https://bitbucket.org/acme/evil/pull-requests/1"}', method="POST", headers={"X-Inbox-Key": inbox.KEY})
        with self.assertRaises(HTTPError) as e:
            urlopen(req)
        self.assertEqual(e.exception.code, 400)
        srv.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=1)
