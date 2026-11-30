# Jira Attention Inbox

A local web page that shows only what needs you:
- Jira comments waiting for your reply;
- error logs from Slack and Papertrail/SolarWinds;
- Kubernetes alerts (CPU, memory, new releases);
- the automatic Bitbucket PR reviews run by Claude Code.

It is Python standard library only, with no dependencies, and runs on your own machine. It works on desktop, phone and tablet.

![Data flow: Jira, Slack and Papertrail feed inbox.py, which saves to state.json and serves the browser](docs/data-flow.svg)

The browser never talks to Jira, Slack, SolarWinds or Bitbucket. The server holds the tokens and fetches in the background. It saves everything in `data/state.json`, so refreshing the page is instant.

## What you see

| Where | Shows |
|---|---|
| **Inbox** | Jira comments that @mention you, or ask a question on your tickets. Reply (with @mentions) or acknowledge to clear. |
| **FYI** | Comments that tag you "for visibility" (`FYI`, `CC`… on the same line). They disappear 24 hours after arriving. |
| **Logs** | Errors from Slack log channels and Papertrail/SolarWinds, grouped by message with counts. Fetched every 10 min, never more often. A repeating error moves back to the top. A group with no repeat for 15 days is dropped. |
| **Ignored / History** | Log patterns you muted, and everything you cleared. Anything cleared can be restored. |
| **Assigned to you** chip | Count of your open Jira tickets (Closed and Released excluded), linking to the search. |
| **Fetching from** chip | The sweep start point. Set it to fetch again from an earlier time. |
| **Reviews** chip | PRs the automatic reviewer handled in the last 24 h: green = approved, amber = changes requested. Open one for the verdict, the posted comment, the author DM and the session log. Paste a PR link and press **Review** to review it now. |
| **Clusters** chip | Kubernetes alerts per app: red = memory, amber = CPU throttling, blue = new tag, green = healthy. |

Keyboard: `j`/`k` move, `a` acknowledge, `i` ignore, `r` reply, `/` search, `Esc` close.

On a phone the page shows one screen at a time and has a bottom tab bar. The Android back gesture returns to the list, and the drop-downs open as bottom sheets. On a tablet the list and the detail view sit side by side.

## Requirements

- Python 3.11 or newer, on Linux or macOS. Nothing else to install.
- A Jira Cloud account and API token.
- Optional:
  - a Slack app token (log channels, Kubernetes alert channels);
  - a Papertrail or SolarWinds Observability API token;
  - systemd (run at login), Tailscale (other devices).
- Optional, for automatic PR reviews: Bitbucket Cloud, the [Claude Code](https://docs.claude.com/en/docs/claude-code)
  CLI logged in on this machine, `curl`, `jq` and cron. See [Automatic PR reviews](#automatic-pr-reviews).

## Quick start

```bash
git clone <repo-url> ~/tools/jira-inbox
cd ~/tools/jira-inbox
./start.sh
```

The first run creates `~/.config/jira-inbox/credentials` (mode 600) from `credentials.example`
and tells you what to fill in: at least `JIRA_SITE`, `JIRA_EMAIL` and `JIRA_TOKEN`. Run
`./start.sh` again. It starts the server and checks that it answers. Then open http://127.0.0.1:8765.

`start.sh` is the one command for everything. It is safe to run any time and never overwrites a
file you already have:

| Command | Does |
|---|---|
| `./start.sh` | Checks each requirement and prints `ok`, `note` or `MISSING` with the fix. Sets up what is missing, schedules PR reviews once they are ready, then starts (or restarts) the inbox. |
| `./start.sh --check` | Reports what is set up and what is missing. Changes nothing. |
| `./start.sh --no-reviews` | Starts the inbox only and removes the PR-review crons. |

Optional settings (port, allowed hosts, intervals) go in `~/.config/jira-inbox/env`. Copy them
from [`env.example`](env.example).

To run at login with systemd, check `ExecStart` in `jira-inbox.service` first. Once installed,
`./start.sh` restarts the service instead of starting its own copy.

```bash
mkdir -p ~/.config/systemd/user
cp jira-inbox.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now jira-inbox
journalctl --user -u jira-inbox -f       # server output
```

For page changes (`static/index.html`), a browser reload is enough. For Python changes, run `./start.sh` again.

## Configuration files

| File | Where | Holds |
|---|---|---|
| [`credentials.example`](credentials.example) | `~/.config/jira-inbox/credentials`, `chmod 600` (created by `start.sh`) | `JIRA_SITE`, `JIRA_EMAIL`, `JIRA_TOKEN`; optional `SLACK_TOKEN`, `SLACK_CHANNELS`, `PAPERTRAIL_TOKEN`, `PAPERTRAIL_QUERY`; `BITBUCKET_API_EMAIL`, `BITBUCKET_API_TOKEN` for PR reviews |
| [`env.example`](env.example) | copy to `~/.config/jira-inbox/env` (read by the systemd unit), or export in the shell | `INBOX_PORT`, `INBOX_ALLOWED_HOSTS`, `JIRA_SITE`, intervals, `PR_*` and `BITBUCKET_*` settings, API bases |
| [`review/config.example.json`](review/config.example.json) | `~/.claude/pr-review/config.json` (created by `start.sh`) | PR reviews: Bitbucket workspace, repos to watch, approval rule, optional Slack DMs |

Every key and its default are in the [guide](docs/GUIDE.md#setup), along with how to create each token. Never commit the real files: `.gitignore` excludes `credentials`, `env`, `.env` and `data/`.

## Automatic PR reviews

Optional. On a schedule, cron starts a fresh headless Claude Code session (`claude -p "/review-prs"`).
The session:
- finds the open Bitbucket PRs where you are a reviewer and have not approved;
- reviews each one and posts the review as a PR comment, with inline comments per finding;
- approves PRs with no blocker or major findings;
- can DM each author on Slack;
- exits. No session stays open.

Reviews use your Claude Code login, so they count against your Claude plan or API key. Comments and
approvals appear under your Bitbucket account.

The loop ships in [`review/`](review): the `/review-prs` command, the `pr-reviewer` agent, the
`bb.sh` Bitbucket helper, the writing rules every comment and DM follows, and an example config.
To set it up on any machine:

1. Install the [Claude Code](https://docs.claude.com/en/docs/claude-code) CLI. Run `claude` once
   and log in.
2. Create a Bitbucket API token with scopes `read:user:bitbucket`, `read:repository:bitbucket`,
   `read:pullrequest:bitbucket` and `write:pullrequest:bitbucket`. Put it in the credentials file
   as `BITBUCKET_API_EMAIL` (your Atlassian email) and `BITBUCKET_API_TOKEN`.
3. Run `./start.sh` as that same user. It links the review files into `~/.claude` (it keeps any
   you already have) and creates `~/.claude/pr-review/config.json`.
4. In that config, set `bitbucket.workspace` and `bitbucket.repos`.
5. Run `./start.sh` again. When every item says `ok`, it registers the crons.
6. Optional: test one PR now with `python3 prrun.py manual <repo> <pr-id>`, then read `data/pr-runs/cron.log`.

Optional extras:
- the `pr-review-toolkit` Claude Code plugin, for specialist review agents;
- the Slack plugin, for DMs to authors (`slack_fallback` in the config).

| When | Runs |
|---|---|
| Weekdays 07:00–19:40, every 20 min | `prrun.py cron` |
| Weekdays 20:12, 00:12, 04:12 | `prrun.py cron` |
| Weekends every 4 h at :06 | `prrun.py cron` |
| Every minute | `prrun.py queue`: starts Review-button requests from a server run by another user |
| At boot | `start.sh --boot`: re-registers crons, starts the server if down, one catch-up review |

How the runs behave:
- A lock stops two reviews from running at once.
- A PR is reviewed again only when its head commit or its comments change.
- Each session is named `pr-review-<date>T<time>`. Find it with `claude --resume`.
- Sessions stop after 90 min (`PR_TIMEOUT`).
- Records go to `data/pr-runs/` (kept 5 days): the run record, a readable session log, `cron.log` (one line per tick) and `boot.log`.

The Reviews chip in the inbox shows the last 24 hours of reviews. Its **Review** button reviews any
PR from the list now. The chip is hidden until a review list is configured.

Setup details, config keys, customising the review, and troubleshooting: [guide, Automatic PR reviews](docs/GUIDE.md#automatic-pr-reviews).

## Other devices (Tailscale)

1. Add your machine's tailnet name to `INBOX_ALLOWED_HOSTS` in `~/.config/jira-inbox/env`, then restart the service.
2. Publish the port inside your tailnet only:
   ```bash
   sudo tailscale serve --bg --https=443 http://127.0.0.1:8765
   ```

**Never use `tailscale funnel`.** It makes the page public, and anyone reaching it can post Jira comments as you.

## Tests

```bash
python3 test_inbox.py        # 46 tests, standard unittest, no network
```

A fake server stands in for Jira, Slack, Papertrail, SolarWinds and Bitbucket. Your real state and credentials are never touched. To click through the UI against the fake, see [guide, Testing](docs/GUIDE.md#testing).

## Project layout

| File | Role |
|---|---|
| `inbox.py` | HTTP server, Jira client and inbox rules, sweep threads, API |
| `logs.py` | Slack and Papertrail/SolarWinds collection, log analysis, grouping, shared HTTP helper |
| `k8s.py` | Kubernetes alert channels into per-app status |
| `prs.py` | Reviews chip data; starts or queues manual reviews |
| `prrun.py` | One headless review session per cron tick or manual review, then exits |
| `start.sh` | Setup and start: checks requirements, installs the review loop, registers crons, starts and checks the server |
| `review/` | The PR review loop for Claude Code: `review-prs.md` command, `pr-reviewer.md` agent, `bb.sh` Bitbucket helper, `state.sh` state helper, `writing-rules.md`, `config.example.json` |
| `static/index.html` | The whole UI (HTML, CSS, JS; responsive) |
| `static/purify.min.js` | Vendored DOMPurify 3.2.4 |
| `test_inbox.py` | Test suite and fake services |
| `jira-inbox.service` | systemd user unit |
| `credentials.example`, `env.example` | Templates for the credentials and settings files |
| `docs/GUIDE.md` | Full guide: every rule, setting, API endpoint, troubleshooting, security model |

`data/` is created at runtime. It holds `state.json` (mode 0600, Jira comments and production log lines) and `pr-runs/`, and is git-ignored.

## Security

- Listens on 127.0.0.1 only and checks the `Host` header against an allow-list.
- Every change (POST) needs a per-run key, so other sites can't act as you.
- Tokens never reach the browser.
- Jira HTML is sanitised, and the page has a strict Content Security Policy.
- Attachments are sandboxed.
- Anyone who can open the page can act as you, so keep it on loopback or your own tailnet.
- PR reviews run in Claude Code's `dontAsk` mode with a short tool allow-list, because PR text is
  written by others.

Full model: [guide, Safety and security model](docs/GUIDE.md#safety-and-security-model).

There are no built-in sites: set your Jira site with `JIRA_SITE` and your Bitbucket workspace in `~/.claude/pr-review/config.json`.
