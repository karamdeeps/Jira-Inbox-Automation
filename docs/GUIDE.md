# Jira Attention Inbox: full guide

Short version: [README](../README.md).

A small local web page (http://127.0.0.1:8765) that shows only the Jira comments that need you,
with the full ticket beside each one and a reply box that posts back to Jira (with @mentions).
It also watches your Slack log channels and Papertrail / SolarWinds Observability for errors,
your Kubernetes alert channels for CPU, memory and new-image events, and shows the automatic
Bitbucket PR reviews run by Claude Code. The page works on desktop, phone and tablet.

It is one Python process with no third-party dependencies, plus one HTML page.

## What it shows

### Inbox
A comment lands in the Inbox when either rule matches:

1. It **@mentions you**, someone else wrote it, and your mention is **not** preceded on the same
   line by `FYI`, `FYV`, `CC`, `for visibility` / `for your visibility`, `keeping you in the loop`
   or `in the loop`. The check is per line: an `FYI` on another line does not count, and the word
   must stand alone (`Access @you` is still a direct mention).
2. It is on a ticket **assigned to you**, has **no @mentions at all**, and contains a `?`.
   A `?` inside a link does not count.

A comment is skipped, or cleared into History, when you comment on that ticket after it (from the
inbox or in Jira) or when the ticket is resolved. Your own comments never land.

### FYI tab
A comment where every @mention of you comes after one of the FYI words on its line goes to the
**FYI** tab, not the Inbox. The tab is searchable (ticket, person, text, status).
An FYI is **dropped 24 hours after it lands** if you don't act on it. Dropped FYIs are gone:
they are not searchable, do not go to History, and are never re-added.
Acknowledging or replying to an FYI sends it to History, the same as for Inbox items.

### Logs and Ignored tabs (Slack + Papertrail / SolarWinds)
Every 10 minutes (never more often) the server reads new messages from your Slack log channels and new Papertrail
events. It keeps errors and warnings, drops info lines, and groups repeats of the same error.

- **Titles.** Each line is parsed for its real message: JSON payloads, Python `repr()` dicts,
  `-- SERVICE: X, ENV: Y -- REGION: Z --` headers, Python logging layouts, tracebacks (title becomes
  `message | LastException: text`), HTTP call records (`POST /path -> 502 ...`). Slack emoji codes
  such as `:this_is_fine:` are removed.
- **Grouping (fingerprint).** A group is keyed on origin, channel or host, source and a normalised
  title. Numbers, UUIDs, hex ids, request/trace ids and quoted paths are ignored, so
  "not found for customer: 2048" and "...: 2091" are one group. Bare IP hostnames are ignored too,
  so one error on many pods stays one group.
- **Per group:** total count, count in the last 24 h, an hourly strip for the last 24 h, first
  seen, last seen, the latest occurrence in full, and the last 20 occurrences with links.
- **Order and retention.** The list is sorted by last seen, so a group that happens again moves
  back to the top. A group is kept until it has had no new occurrence for 15 days, then dropped.
  Ignored groups are never dropped.
- **Region and environment.** Region (UK / US) and environment (prod / staging / dev) come from the
  source tag (for example `uk-api-prod`, `MOBILE - UK`, `STAGING - UK`), the channel name, or the
  Papertrail host and program. `stag`, `uat`, `preprod`, `sandbox` mean staging; `dev`, `local`,
  `test`, `qa` mean dev. No env word means prod.
- **Severity.** Traceback, exception, error, errno, fatal, critical, failed, failure, panic,
  segfault or HTTP 5xx means **error**. Warn, not found, invalid, mismatch, deprecated, timeout,
  retry, refused, denied, unauthorised or HTTP 4xx means **warning**. Papertrail's own severity and
  a logging level in the line count too. Once a group has seen an error it stays an error.
- **Source badge.** Each row shows **Slack** or **Papertrail** (SolarWinds events show as Papertrail).
- **Filter chips:** severity, environment, region (including "No region") and source.
  The source chips only show when both Slack and Papertrail are connected.
- **Acknowledge** (`A`): cleared into History at the next log refresh. If the error **happens
  again** it comes back to Logs, marked "Came back", with the count since.
- **Ignore** (`I`): moves the group to **Ignored**. Future repeats go straight there and are still
  counted. **Stop ignoring** puts it back in Logs.
- **Comment in Slack:** posts a thread reply on the latest occurrence, as the token's user (or bot).
  It also acknowledges the group. Papertrail has no comments, so Papertrail groups only have
  **Open in Papertrail**. SolarWinds events have no per-event link, so those groups have no
  **Open in** button.
- **Open in Slack / Papertrail** jumps to the exact message or event.

Which Slack channels are read:
- With `SLACK_CHANNELS=api_logs,mobile_logs,...` in the credentials file: exactly those.
- Otherwise, with a user token (`xoxp-`): every channel you are in with `log` in its name.
- Otherwise, with a bot token (`xoxb-`): every channel the bot was added to.

Channels with `k8s` or `kube` in the name are never shown in Logs. They feed the Clusters chip.

Papertrail search defaults to `error OR exception OR traceback OR fatal OR critical`.
Override it with `PAPERTRAIL_QUERY=...`.

### History tab
Everything cleared, newest first, with how and when: "acknowledged", "replied from inbox",
"you commented in Jira", "ticket resolved", "commented in Slack". **Restore to Inbox / FYI / Logs**
puts an item back where it came from. The page shows the newest 500; the server keeps 3000.

### Clusters chip (Kubernetes alert channels)
Slack channels with `k8s` or `kube` in the name (for example `#uk-k8s-alerts` and
`#us_k8s_alerts`) are not shown in the Logs tab. They are read every 10 minutes
(`INBOX_K8S_SECONDS`, never more often) into one **Clusters** chip in the top bar. The chip shows only counts, for
example red memory 1, amber CPU 2, blue tag 2, or a green dot when all is quiet.

Click it for the drop-down: apps needing attention per cluster (UK, US), a find box,
"Show N healthy apps", and each app expands to its last 6 events with Slack links. The app name
comes from the namespace (`prod-api-server-app-ns` becomes `api-server`). System namespaces
(`kube-system`, `monitoring`, `grafana-prometheus`) show as `cluster`.

- Red memory chip: a memory alert is firing (`KubeMemoryOvercommit`, `NodeMemoryMajorPagesFaults`, OOM).
- Amber gauge: `CPUThrottlingHigh` (or another CPU alert) is firing.
- Blue tag: Keel rolled out a new image tag in the last 2 hours. Several deployments of one app
  moving to the same tag within 10 minutes count as one rollout.
- Green dot: none of the above.

An app turns green when Alertmanager posts `[RESOLVED]`, or after 4 hours with no repeat.
Other alerts in those channels (HPA maxed, pod not ready, etcd) are ignored. On the first read of a
channel the server looks back 6 hours, to catch alerts that are still firing.
Hover the chip, any app or the `?` for what each icon means.

New tags and new CPU or memory alerts show a message at the bottom of the page. The bell in the
drop-down turns on desktop notifications (only while the page is open in a tab).
The chip is hidden until at least one k8s channel is visible to the Slack token.

### Ticket details pane
Select an item and the right side shows the ask (who, when, the comment), the reply box, and the
whole ticket: status, priority, type, assignee, reporter, labels, resolution, description and every
comment, oldest first. **Open in Jira** opens the ticket. Jira HTML is sanitised before display.

The top bar also has an **Assigned to you** chip: the count of your open tickets
(`assignee = currentUser() AND resolution = Unresolved AND status NOT IN (Closed, Released)`),
linking to that search in Jira. Closed and Released are excluded because those tickets often carry
no resolution.

### Attachments
Attachments show as tiles under the description. Click any image (tile, or inline in the
description or a comment) to preview it full screen. `←` / `→` step through every image on the
ticket, `Esc` closes, and clicking outside the image closes too. Every tile and the preview have
**Download**. Other files open or download from their tile.

### Replies and @mentions
Type `@` in the reply box to search people who can see the ticket (up to 8 matches; `↑` / `↓`,
`Enter` or `Tab` picks, `Esc` closes). `Ctrl+Enter` (or `Cmd+Enter`) sends.
Sending posts a Jira comment as you and clears the item into History.

### Reviews chip (automatic PR reviews)
The **Reviews** chip shows the Bitbucket pull requests the automatic reviewer handled in the last
24 hours: a green check for approved, amber for changes requested, with the counts of blocker,
major, minor and nit findings. Click a row for the one-line verdict, the comment posted on the PR,
the Slack DM sent to the author and the session log. **Reviewing now** lists PRs a running session is
on. Recent sessions (cron and manual) are listed with status, duration and cost.

Paste a PR link (or type a repo and PR number) and press **Review** to review it now, even if it was
reviewed before. Only repos in the review list (`bitbucket.repos` in
`~/.claude/pr-review/config.json`) and its workspace are accepted. How the reviews run is in
[Automatic PR reviews](#automatic-pr-reviews). The chip is hidden until a review list is configured.

### Phone and tablet
Below 768 px wide (and on short touch screens in landscape) the page switches to a phone layout:
- one screen at a time: tap a row to open it; the back button or the Android back gesture returns
  to the list at the same scroll position;
- tabs in a bottom bar with icons and badges;
- the Assigned, From, Reviews and Clusters drop-downs open as bottom sheets; tap outside to close;
- log filter chips in one row that scrolls sideways;
- the bottom bar hides while you type, so the reply box stays above the keyboard.

From 768 px to 1366 px (tablets in either orientation) the list and the detail view sit side by
side. Above 1366 px the desktop three-column layout is used. On touch screens every control is at
least 44 px, keyboard-shortcut hints are hidden, and the `?` help icons open their text on tap.

Switching tabs shows the last loaded data at once (or placeholder rows the first time) and a thin
progress bar at the top of the screen until the server answers.

## Architecture

### Components
- **`inbox.py`**: the HTTP server (`ThreadingHTTPServer` on `127.0.0.1:INBOX_PORT`) and three
  background threads:
  - Jira sweep every `INBOX_SWEEP_SECONDS` (600 s). It retries the connection every 60 s while
    Jira is unreachable or the credentials are wrong.
  - Log sweep every `INBOX_LOG_SECONDS` (600 s, minimum 600), only when a Slack or Papertrail token is set.
  - Kubernetes sweep every `INBOX_K8S_SECONDS` (600 s, minimum 600), only when a Slack token is set.
- **`logs.py`**: Slack and Papertrail / SolarWinds collectors, line analysis (title, source,
  env, region, severity), fingerprints and grouping, and the shared HTTP helper.
- **`k8s.py`**: parses Alertmanager and Keel messages from the k8s channels into per-app status.
- **`prs.py`**: data for the Reviews chip. Reads the review loop's `state.json` and the run records
  in `data/pr-runs/`, fetches PR authors and posted comments from Bitbucket, starts manual reviews.
- **`prrun.py`**: runs one headless `claude -p "/review-prs"` session (cron tick or manual review),
  records it in `data/pr-runs/`, then exits. See [Automatic PR reviews](#automatic-pr-reviews).
- **`start.sh`**: setup and start in one command. Checks what is missing, creates the credentials
  and review config from the examples, installs the review loop into `~/.claude`, registers the
  PR-review crons and boot hook when ready, starts the server and checks it answers.
- **`review/`**: the PR review loop run by Claude Code: the `/review-prs` command, the
  `pr-reviewer` agent, the `bb.sh` Bitbucket helper, `writing-rules.md` and
  `config.example.json`.
- **`static/index.html`**: the single-page app. It polls `/api/state` (and `/api/logs` or
  `/api/history` on those tabs), `/api/k8s` and `/api/prs` every 30 s.
- **`static/purify.min.js`**: vendored DOMPurify 3.2.4, used to sanitise Jira HTML.

### Data flow

![Data flow: Jira, Slack and Papertrail feed inbox.py, which saves to state.json and serves the browser](data-flow.svg)

The browser never talks to Jira, Slack or SolarWinds. Every call goes through the server, which
holds the tokens. Attachments are streamed through the server as well.

### State file
`data/state.json` (override with `INBOX_STATE`). It is written atomically (temp file then
rename) with mode `0600`, because it holds Jira comment text and production log lines.

| Key | Holds |
|---|---|
| `cursor` | Jira sweep start point. Saved after each successful sweep; a restart resumes from here. Defaults to 24 h ago. |
| `items` | Open and acknowledged Inbox / FYI items, keyed by Jira comment id. |
| `history` | Cleared items (Jira and log groups), newest first. Capped at 3000. |
| `expired` | Ids of FYIs that aged out, so they are never re-added. Capped at 5000. |
| `logs` | Log groups, seen occurrence ids (capped at 30000), Slack per-channel cursors and channel list, Papertrail / SolarWinds cursors and detected region, `since`, errors, analyser version `ver`. |
| `k8s` | Per-app cluster status, per-channel cursors, event sequence number, last error. |
| `last_sweep`, `next_sweep`, `sweeping`, `last_error`, `assigned_count`, `started_at` | Status shown in the page. |

Log group caps: 20 recent occurrences each (3 once a group has been quiet for 24 hours); hit
timestamps for the last 24 hours (at most 2000); open and cleared groups with no new occurrence for
15 days are dropped; at most 30000 non-ignored groups (a safety limit only). Ignored groups are
kept. Each app keeps its last 6 cluster events; quiet apps are forgotten after 30 days (at most 500).

### API
GET endpoints check the Host header only. POST endpoints also need the per-run key in the
`X-Inbox-Key` header. Attachment URLs need the separate attachment key as `?k=`.

| Method | Path | Purpose | Key |
|---|---|---|---|
| GET | `/` | The page, with both keys and a CSP nonce injected | none |
| GET | `/purify.min.js` | Vendored DOMPurify | none |
| GET | `/api/state` | Inbox / FYI items, cursor, sweep status, error, counts | none |
| GET | `/api/logs` | Log groups, channels, sources, errors | none |
| GET | `/api/k8s` | Cluster app status, sequence, k8s channels | none |
| GET | `/api/history` | Newest 500 history entries | none |
| GET | `/api/issue/<KEY>` | Ticket detail with rendered HTML, comments, attachments | none |
| GET | `/api/users?key=<KEY>&q=<text>` | People who can see the ticket, for @mentions | none |
| GET | `/api/attachment/<id>?k=<att key>[&thumb=1][&dl=1]` | Stream an attachment from Jira | attachment key |
| POST | `/api/ack`, `/api/unack` | Acknowledge or undo, body `{"id"}` | POST key |
| POST | `/api/reply` | Post a Jira comment, body `{"key", "id", "adf"}` (ADF doc) | POST key |
| POST | `/api/restore` | Move a history entry back, body `{"id"}` | POST key |
| POST | `/api/reset` | Set the fetch start point, body `{"since"}` (ISO time with timezone) | POST key |
| GET | `/api/prs` | Reviews in the last 24 h, PRs in review now, recent sessions, repo list | none |
| GET | `/api/prs/log?id=<run id or cron>` | Tail of a session log (or `cron.log`) | none |
| GET | `/api/prs/comment?repo=&pr=&cid=` | A posted review comment, as Bitbucket rendered it | none |
| POST | `/api/sweep` | Run the sweeps now, body `{"what": "jira"}` or `{"what": "logs"}` (both if omitted) | POST key |
| POST | `/api/logs/ack`, `/unack`, `/ignore`, `/unignore` | Change a log group, body `{"id"}` | POST key |
| POST | `/api/logs/sweep` | Run the log sweep now | POST key |
| POST | `/api/logs/reply` | Thread reply in Slack, body `{"id", "text"}` | POST key |
| POST | `/api/prs/review` | Review one PR now, body `{"url"}` (PR link) | POST key |

### Design decisions
- **Standard library only.** No `pip install`, no virtualenv, nothing to patch.
  The only vendored file is DOMPurify.
- **Snapshot, then lock.** Each sweep copies the cursors it needs under the lock, does the slow
  network fetch without the lock, then merges the results under the lock. The page stays
  responsive during a sweep. A reset made during a log fetch wins over that fetch's cursors.
- **Dedupe by id.** Jira comments are keyed by comment id; JQL has minute precision, so each sweep
  re-scans 2 extra minutes. Log occurrences are keyed by Slack `channel:ts`, Papertrail event id or
  SolarWinds event id, so overlapping re-fetches and resets never double count.
- **A failed sweep does not move the cursor.** The next sweep retries the same window.
- **Rebuild on analyser change.** When the title or grouping rules change, `logs.ANALYSER` is bumped.
  On start, stored groups from an older version are dropped and re-fetched from `since`. Ignored
  groups are re-keyed under the new rules (counts restart), so Ignore survives the change.
- **k8s channels are kept out of Logs.** Alert channels post the same alert over and over. As log
  groups they would bury real application errors; as a status chip they answer "is anything firing
  now?" at a glance.

## Setup

### Requirements
- Python **3.11 or newer** (Jira timestamps like `+0000` need the 3.11 `datetime.fromisoformat`).
  Tested with 3.12.
- Linux or macOS. systemd (run at login) is Linux only and optional.
- A Jira Cloud account. Slack, Papertrail / SolarWinds and Tailscale are optional.
- For automatic PR reviews (optional): Bitbucket Cloud, the Claude Code CLI logged in, `curl`,
  `jq` and cron. See [Automatic PR reviews](#automatic-pr-reviews).

### Get the code and set it up
Clone the repository (the systemd unit and examples assume `~/tools/jira-inbox`). There is nothing
to install. Runtime data goes to `data/`, which git ignores.

```bash
git clone <repo-url> ~/tools/jira-inbox
cd ~/tools/jira-inbox
./start.sh            # creates ~/.config/jira-inbox/credentials and lists what to fill in
# fill in the credentials file, then:
./start.sh            # starts the inbox; prints OK or MISSING for every item
./start.sh --check    # any time: what is set up and what is missing, changes nothing
```

`start.sh` never overwrites a file you already have. Every line it prints is `ok`, `note` or
`MISSING` with the exact fix.

### Credentials file
The server reads `~/.config/jira-inbox/credentials` (override with `INBOX_CREDENTIALS`).
Format: one `KEY=value` per line. `#` comment lines are ignored; an `export ` prefix and quotes
around values are stripped. The file is re-read on every sweep, but restart the server after
adding a new token to be sure everything picks it up.

Start from [`credentials.example`](../credentials.example), which lists every key:

```bash
mkdir -p ~/.config/jira-inbox
cp ~/tools/jira-inbox/credentials.example ~/.config/jira-inbox/credentials
chmod 600 ~/.config/jira-inbox/credentials
# then edit the file and fill in the tokens
```

| Key | Required | Meaning |
|---|---|---|
| `JIRA_SITE` | yes | Your Jira Cloud site, e.g. `https://your-site.atlassian.net`. |
| `JIRA_EMAIL` | yes | Your Atlassian login email. |
| `JIRA_TOKEN` | yes | Jira API token (classic or scoped). |
| `SLACK_TOKEN` | no | Slack user (`xoxp-`) or bot (`xoxb-`) token. Turns on Logs (Slack) and Clusters. |
| `SLACK_CHANNELS` | no | Comma-separated channel names (with or without `#`) to read instead of the automatic choice. |
| `PAPERTRAIL_TOKEN` | no | Papertrail API token, or a SolarWinds Observability API Access token. |
| `PAPERTRAIL_QUERY` | no | Search used for Papertrail / SolarWinds. |
| `BITBUCKET_API_EMAIL` | for PR reviews | Your Atlassian account email, for the Bitbucket API. |
| `BITBUCKET_API_TOKEN` | for PR reviews | Bitbucket API token. See [Bitbucket token](#bitbucket-token). |

Any of these keys set as an environment variable overrides the file.

### Jira token
1. Go to https://id.atlassian.com/manage-profile/security/api-tokens.
2. Create either a classic token, or a scoped token with `read:jira-work`, `write:jira-work` and
   `read:jira-user`.
3. Put it in `JIRA_TOKEN`.

Classic tokens work against the site URL. If the site answers 401, the server looks up the site's
cloud id and retries through the `api.atlassian.com` gateway, which is where scoped tokens work.
This fallback is skipped when `JIRA_SITE` is exported as an environment variable; it still runs when the site comes from the credentials file.

A Bitbucket token is scoped to Bitbucket only. Jira rejects it.

### Slack token
Slack only issues API tokens through an app. The app stays private to your workspace.

1. https://api.slack.com/apps, **Create New App**, **From scratch**, name it "Jira Inbox", pick the workspace.
2. **OAuth & Permissions**, **User Token Scopes**: `channels:read`, `groups:read`,
   `channels:history`, `groups:history`, `chat:write`.
   These cover the methods the server calls: `users.conversations` (list your channels),
   `conversations.history` (read them), `chat.postMessage` (thread replies) and `auth.test`
   (workspace URL for links; needs no scope).
3. **Install to Workspace** (a Slack admin may need to approve it). Copy the
   **User OAuth Token** (`xoxp-...`) into `SLACK_TOKEN`.

A user token reads every channel you can read and posts as you. Treat it like a password.

A bot token (`xoxb-...`, the same names under **Bot Token Scopes**) also works. The bot only sees
channels it was invited to, it reads all of them unless `SLACK_CHANNELS` is set, and comments show
as the bot.

### Papertrail / SolarWinds token
- Classic Papertrail: papertrailapp.com, **Settings > Profile**, **API Token**.
- Accounts moved to **SolarWinds Observability** need a SolarWinds **API Access** token
  (Settings > API Tokens; only org owners and admins can create one). An **ingestion** token
  cannot read logs.

Both go in `PAPERTRAIL_TOKEN`. When papertrailapp.com answers 401, the server tries each SolarWinds
region (`na-01`, `na-02`, `eu-01`, `ap-01`) and keeps the first that accepts the token.
Set `SWO_API=https://api.<region>.cloud.solarwinds.com/v1` in the environment to pin the region.

### Environment variables
All optional. [`env.example`](../env.example) lists them; the systemd unit reads
`~/.config/jira-inbox/env` if it exists.

| Variable | Default | Meaning |
|---|---|---|
| `INBOX_PORT` | `8765` | Port on 127.0.0.1. |
| `INBOX_ALLOWED_HOSTS` | (empty) | Extra Host header names to accept, comma-separated (for `tailscale serve`). `127.0.0.1` and `localhost` are always allowed. |
| `INBOX_STATE` | `data/state.json` next to `inbox.py` | State file path. |
| `INBOX_CREDENTIALS` | `~/.config/jira-inbox/credentials` | Credentials file path. |
| `INBOX_SWEEP_SECONDS` | `600` | Jira sweep interval. |
| `INBOX_LOG_SECONDS` | `600` | Slack / Papertrail log sweep interval. Values below 600 are raised to 600. |
| `INBOX_K8S_SECONDS` | `600` | Kubernetes channel sweep interval. Values below 600 are raised to 600. |
| `JIRA_SITE` | (required) | Jira site, e.g. `https://your-site.atlassian.net`. Put it in the credentials file, or export it. Exported, it also turns off the scoped-token gateway fallback. |
| `SLACK_API` | `https://slack.com/api` | Slack API base (tests point it at a fake). |
| `PAPERTRAIL_API` | `https://papertrailapp.com/api/v1` | Papertrail API base. |
| `SWO_API` | (auto-detect) | Pin the SolarWinds region base URL. |
| `BB_API` | `https://api.bitbucket.org/2.0` | Bitbucket API base (Reviews chip). |
| `BITBUCKET_API_EMAIL`, `BITBUCKET_API_TOKEN` | the credentials file, else the `env` block of `~/.claude/settings.json` | Bitbucket login for the review loop and the Reviews chip. |
| `PR_REVIEW_DIR` | `<owner home>/.claude/pr-review` | Review loop config and `state.json`. The `/review-prs` command reads the default path, so change it only for tests. |
| `PR_RUNS_DIR` | `data/pr-runs` next to `prrun.py` | Session records, logs, `cron.log`, manual-review queue. |
| `CLAUDE_BIN` | `claude` on `PATH`, else `<owner home>/.local/bin/claude` | Claude Code CLI used for reviews. `start.sh` writes the path it found into the cron lines. |
| `PR_WORKDIR` | `review.workdir` in the config, else `<owner home>/Projects` if it exists, else `<owner home>` | Folder review sessions start in. |
| `PR_TIMEOUT` | `5400` | Seconds before a review session is stopped. |

`<owner home>` is the home of the user who owns the folder, not of the user running the server.

### Run it
```bash
./start.sh                          # set up, start (or restart) and check
python3 ~/tools/jira-inbox/inbox.py # or run the server in the foreground yourself
```
Then open http://127.0.0.1:8765 and pin the tab. The console prints
`Jira Inbox on http://127.0.0.1:8765  (resuming from <cursor>)`.

### Run it at login (systemd user service)
The folder includes `jira-inbox.service`. It runs `/usr/bin/python3 %h/tools/jira-inbox/inbox.py`
and reads optional settings from `~/.config/jira-inbox/env` (see `env.example`). Edit `ExecStart`
if your Python 3.11+ or the folder is elsewhere. Once the unit is installed, `./start.sh` restarts
it instead of starting its own background copy.

```bash
mkdir -p ~/.config/systemd/user
cp ~/tools/jira-inbox/jira-inbox.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now jira-inbox
systemctl --user restart jira-inbox       # after code or credential changes
journalctl --user -u jira-inbox -f        # server output and tracebacks
```

### From your other devices (Tailscale, optional)
1. Add your machine's Tailscale name to `INBOX_ALLOWED_HOSTS` (comma-separated for several) in
   `~/.config/jira-inbox/env`, for example `INBOX_ALLOWED_HOSTS=<your-machine>.<your-tailnet>.ts.net`,
   and restart the service.
2. Publish the port inside your tailnet only:
   ```bash
   sudo tailscale serve --bg --https=443 http://127.0.0.1:8765
   ```
3. Open `https://<your-machine>.<your-tailnet>.ts.net` on any device in your tailnet.

Anyone in the tailnet can read your inbox and post comments as you, so keep the tailnet to your own
devices. **Never use `tailscale funnel`**: it puts the page on the public internet.
Turn it off with `sudo tailscale serve --https=443 off`.

## Using it

### Daily workflow
1. Open the pinned tab. The oldest open item opens automatically: the ask, the reply box and the
   whole ticket thread are on one screen.
2. Reply, or press `A` if no action is needed. Move on with `J`.
3. Glance at FYI before items expire (24 h).
4. Check Logs for new or returning errors. Acknowledge, ignore or comment in Slack.
5. Watch the Clusters chip; turn on the bell if you want desktop alerts.

The page refreshes itself every 30 s. The server sweeps Jira, logs and cluster channels every
10 minutes. **↻ Refresh** runs the sweep for the tab you are on now (Jira, or logs on the Logs and
Ignored tabs). The tab title shows the open Inbox count, for
example `(3) Jira Inbox`.

### Keyboard shortcuts
Shortcuts are off while typing in a text box (except the ones listed for the boxes).

| Key | Action |
|---|---|
| `J` / `↓` | Next item |
| `K` / `↑` | Previous item |
| `A` | Acknowledge (Inbox / FYI item or log group) |
| `I` | Ignore log group (Logs tab) |
| `R` | Jump to the reply box |
| `/` | Focus search (FYI, Logs, Ignored) |
| `Esc` | Leave search, close a pop-up or the image preview |
| `Ctrl+Enter` / `Cmd+Enter` | Send reply or Slack comment |
| `←` / `→` | Previous / next image in the preview |

### Acknowledge, ignore, restore
- **Acknowledge** dims the item; it moves to History at the next sweep. **Undo** is available until then.
- **Reply** or **Comment in Slack** also acknowledges.
- **Ignore** (log groups only) moves the group to the Ignored tab. **Stop ignoring** undoes it.
- **Restore** in History puts an item back in Inbox, FYI or Logs.

### Change the fetch start time
The **Fetching from ...** chip shows the sweep cursor. Click it, pick a date and time (or
**Today 00:00**, **Last 24 hours**, **Last 7 days**) and **Fetch from here**. Comments and logs from
that point are fetched again, oldest first. Anything already cleared stays in History, and seen ids
stop log counts from doubling.

### Clusters chip and notifications
Icons: red memory chip = memory alert firing, amber gauge = CPU throttling firing, blue tag = new
image tag in the last 2 hours, green dot = healthy. Click the chip for per-cluster apps, the find
box, "Show N healthy apps" and each app's recent events.

New tags and new firing CPU or memory alerts show a message at the bottom of the page. Click the
bell in the drop-down to allow desktop notifications. They only work while the page is open in a
tab, and the setting is stored per browser. Events that were already there on your first visit are
not replayed.

## Automatic PR reviews

Optional. Cron starts a fresh headless Claude Code session, `claude -p "/review-prs"`, on a
schedule. The session finds the open Bitbucket PRs where you are a reviewer and have not approved,
reviews each one with a `pr-reviewer` agent, posts the review as a PR comment (plus one inline
comment per finding), approves the PR when there are no blocker or major findings, optionally DMs
each author on Slack, records what it did, and exits. No session stays open. The Reviews chip
shows the results.

### What you need
| Item | Why | How |
|---|---|---|
| Claude Code CLI, logged in | runs the reviews; usage is billed to your Claude plan or API key | Install from https://docs.claude.com/en/docs/claude-code, run `claude` once and log in (or set `ANTHROPIC_API_KEY`). |
| Bitbucket Cloud API token | read PRs, post comments, approve | See [Bitbucket token](#bitbucket-token). Put it in the credentials file. |
| `curl`, `jq` | used by `review/bb.sh` | `sudo apt install curl jq` / `brew install jq` |
| cron | the schedule | Present on most Linux and macOS systems. Linux: `systemctl is-active cron`. |
| Review list | which repos to watch | `~/.claude/pr-review/config.json`, created by `start.sh` from `review/config.example.json`. |
| Optional: `pr-review-toolkit` plugin | specialist review agents | In Claude Code: `/plugin`, install `pr-review-toolkit`. Without it, `pr-reviewer` reviews on its own. |
| Optional: Slack plugin | DMs to PR authors | Connect Slack in Claude Code, then set `slack_fallback.enabled` and the author ids in the config. |

### Bitbucket token
1. https://id.atlassian.com/manage-profile/security/api-tokens, **Create API token with scopes**,
   app **Bitbucket**.
2. Scopes: `read:user:bitbucket`, `read:repository:bitbucket`, `read:pullrequest:bitbucket`,
   `write:pullrequest:bitbucket`.
3. In `~/.config/jira-inbox/credentials`: `BITBUCKET_API_EMAIL=<your Atlassian email>` and
   `BITBUCKET_API_TOKEN=<the token>`.

The reviews act as the token's account: comments and approvals appear under your name, and a PR is
picked up when that account is a reviewer on it.

### Set up
Run as the user whose Claude login should do the reviews:

```bash
./start.sh
```

On the first run it installs the loop into that user's `~/.claude`:

| Installed at | From | How |
|---|---|---|
| `~/.claude/commands/review-prs.md` | `review/review-prs.md` | symlink |
| `~/.claude/agents/pr-reviewer.md` | `review/pr-reviewer.md` | symlink |
| `~/.claude/pr-review/bb.sh` | `review/bb.sh` | symlink |
| `~/.claude/pr-review/writing-rules.md` | `review/writing-rules.md` | symlink |
| `~/.claude/pr-review/state.sh` | `review/state.sh` | symlink |
| `~/.claude/pr-review/config.json` | `review/config.example.json` | copy, for you to edit |

Symlinks mean a `git pull` updates the loop. If one of those files already exists (your own
version), `start.sh` keeps it and says so. Edit `config.json`: set `bitbucket.workspace` and
`bitbucket.repos`, then run `./start.sh` again. When every item is `ok`, it registers the crons. Until
then it says which items are `MISSING`, and the inbox runs without reviews.

Every PR comment, inline comment and Slack DM follows `review/writing-rules.md`: plain English
without the usual AI tells (no em dashes, no "not X but Y", no praise, no filler). The rules are
adapted from the humanizer skill, but the loop reads the file itself and never calls a writing
plugin, so the text is the same whether or not one is installed. Edit that file to change how
reviews read.

Try one review by hand before waiting for cron:

```bash
python3 prrun.py manual <repo> <pr-id>    # then read data/pr-runs/cron.log and the newest <id>.log
```

Config keys (all in `config.json`):

| Key | Default | Meaning |
|---|---|---|
| `bitbucket.workspace` | | Bitbucket workspace slug. |
| `bitbucket.repos` | | Repo slugs to watch. |
| `review.lookback_hours` | `24` | Only PRs updated within this window. |
| `review.auto_post_comment` | `true` | Post the review on the PR. |
| `review.auto_approve` | `true` | Approve clean PRs. |
| `review.approve_only_when_clean`, `review.clean_means` | `true`, no blocker or major | The approval rule. |
| `review.comment_signature` | | Appended to every review comment. |
| `review.reviewer_agent` | `pr-review-toolkit:code-reviewer` | Agent for the review itself, if installed. |
| `review.workdir` | `~/Projects` if it exists, else home | Folder sessions start in. Keep local clones of the repos under it to let reviews read whole files and fetch PR branches. |
| `review.use_chrome` | `false` | Adds `--chrome` and the browser tools to each session, for a customised `/review-prs` that reads a web page in a browser. |
| `review.permission_mode` | `dontAsk` | Claude Code permission mode for review sessions. `dontAsk` runs only the allowed tools listed below. `auto` or `acceptEdits` let the session do more, which a crafted PR could abuse. |
| `slack_fallback.enabled` | `false` | DM each author their verdicts after a run. |
| `slack_fallback.dm_user_id` | | Your Slack member id, for authors who cannot be told. |
| `slack_fallback.author_slack_ids` | | Exact Bitbucket display name to Slack member id. |

To change how reviews work (sources of PRs, comment style, severity rules), edit
`review/review-prs.md` and `review/pr-reviewer.md`, or replace the symlinks with your own copies.

### Schedule
`start.sh` writes this block to the crontab of the user who runs it, between `# >>> jira-inbox`
and `# <<< jira-inbox` markers. Every run replaces the block, so edit the schedule in `start.sh`.
Each line carries the `PATH` and `CLAUDE_BIN` that `start.sh` found, because cron starts with a
bare `PATH`.

| When | Entry |
|---|---|
| Weekdays 07:00–19:40, every 20 min | `prrun.py cron` |
| Weekdays 20:12, 00:12, 04:12 | `prrun.py cron` |
| Weekends every 4 h at :06 | `prrun.py cron` |
| Every minute | `prrun.py queue` (cheap when the queue is empty) |
| At boot | `start.sh --boot` |

`./start.sh --no-reviews` removes the block. `start.sh --boot` runs at every boot: it registers the
crons again, waits 60 s for the network, starts the server if nothing answers on the port, then runs
one catch-up review, because cron does not replay ticks missed while the machine was off.

### How a run works
- **`prrun.py cron`**: one scheduled sweep. Starts `claude -p "/review-prs"` named
  `pr-review-<local date>T<time>` (find it with `claude --resume`) in `dontAsk` mode with a fixed
  tool allow-list, so it never stops on a prompt and anything else is refused, and the Bitbucket token from the credentials file in its
  environment. A lock file stops two reviews running at once; a tick that finds one running is
  skipped.
- **`prrun.py manual <repo> <pr>`** (the Review button): review one PR now, even if reviewed
  before. It waits for a running session to finish.
- **`prrun.py queue`**: starts manual reviews queued in `data/pr-runs/queue/`.
- Sessions running longer than `PR_TIMEOUT` (90 min) are stopped.
- Browser tabs: when a run uses a browser tool (Claude in Chrome, Playwright, Chrome DevTools or
  another), it closes every tab it opened before it ends, on every exit path, and leaves the
  user's own tabs and the browser running. After the session exits, `prrun.py` ends any process
  the session left behind (MCP servers, subagents) by stopping its process group. The user's
  browser is not in that group.
- The loop records each reviewed PR in `~/.claude/pr-review/state.json` (head commit, last comment
  id, verdict, counts, approved). A PR is reviewed again only when its head commit or its comments
  change.

Each session writes to `data/pr-runs/` (kept 5 days, pruned by `prrun.py`):
- `<id>.json`: the run record (PRs dispatched, PRs in review now, Slack DMs sent, cost, summary);
- `<id>.log`: a readable log (tool calls, review agents, full text of each DM);
- `cron.log`: one line per tick (started, skipped, finished with counts and cost);
- `boot.log`: output of `start.sh --boot`.

### Server and reviewer as different users
Config, state, settings and the Claude CLI are always read from the home of the user who owns this
folder, whichever user runs the server. A server running as another user cannot use the owner's
Claude login, so its **Review** button writes a request to `data/pr-runs/queue/`, and the owner's
every-minute `prrun.py queue` cron starts it. The owner's tick keeps that folder owned by the owner
with mode `1733` (anyone may add a request, only the owner can list or remove them), and checks each
request again before running it.

## Testing

```bash
cd ~/tools/jira-inbox
python3 test_inbox.py
```

46 tests, standard `unittest`, no network. They cover:
- the inbox rules (direct mentions, every FYI word, per-line scope, questions, own comments);
- the full HTTP flow against a fake Jira: sweep, JQL, ack / undo, reply, restore, reset, FYI expiry;
- attachments: inline types, forced download for HTML, refused `file://` redirects;
- page security headers;
- logs: Slack and Papertrail collection, grouping, titles from real message shapes, ack / ignore /
  come-back, rebuild on analyser upgrade, caps, IP host handling;
- hardening: the token is not sent to another host on redirect, linear-time Slack unescaping;
- Kubernetes message parsing and status flow;
- SolarWinds fallback: region detection, 400 request-shape fallback, `nextPage`, ingestion-token error;
- PR reviews: the run record and log written from a fake `claude` stream, the 24 h window and
  de-duplication, manual-start URL validation, the cross-user queue and its permissions, session
  log access, `--chrome` only when configured, the Bitbucket token lookup order, the example config,
  and `review/bb.sh` against the fake Bitbucket (PRs matched to you by account id; unconfigured
  repos, bad ids and paths outside `/tmp` refused), `review/state.sh` upserts, and the `dontAsk`
  allow-list review sessions start with.

`test_inbox.py` starts one fake server (`FakeJira`) on a random port that stands in for Jira REST,
the Slack API (`/slack/...`), classic Papertrail (`/pt/...`), SolarWinds (`/swo/v1/logs`) and
the Atlassian media host (`/media/...`). It points `JIRA_SITE`, `SLACK_API`, `PAPERTRAIL_API`,
`INBOX_STATE` and `INBOX_CREDENTIALS` at a temp directory and the fake before importing `inbox`,
so your real state and credentials are never touched.

To try the UI against the fake:
```bash
python3 test_inbox.py fake 9911     # terminal 1
JIRA_SITE=http://127.0.0.1:9911 INBOX_CREDENTIALS=/tmp/fake-creds INBOX_STATE=/tmp/fake-state.json \
  INBOX_PORT=8766 python3 inbox.py   # terminal 2, with JIRA_EMAIL/JIRA_TOKEN dummies in /tmp/fake-creds
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `./start.sh` prints `MISSING` | Each line names the fix. `./start.sh --check` lists everything without changing anything. |
| Banner `Connection: No credentials...` or `No Jira site` | The credentials file is missing `JIRA_EMAIL`, `JIRA_TOKEN` or `JIRA_SITE`. |
| Jira `HTTP 401` | Wrong token type. A Bitbucket token does not work for Jira; create a Jira API token. A scoped token needs `read:jira-work`, `write:jira-work`, `read:jira-user`. If `JIRA_SITE` is exported in the environment, the scoped-token gateway fallback is off; put it in the credentials file instead. |
| Papertrail `HTTP 401`, then "rejected by ... every SolarWinds Observability region" | The token is a SolarWinds **ingestion** token, or from the wrong account. Create an **API Access** token. |
| Logs banner "Partly fetched: ..." | SolarWinds failed on a later page. What was fetched is kept and the next sweep resumes. |
| "SolarWinds rejected every request shape" | SolarWinds answered 400 to every request shape the server tries. The server normally falls back from filtered `pageSize=1000` down to an unfiltered request and remembers the first that works; if all fail, check the query in `PAPERTRAIL_QUERY`. |
| Slack `not_in_channel`, or a channel is missing | The server only reads channels the token's user (or bot) is a member of. Join the channel, or invite the bot. Check the name matches the rules above or `SLACK_CHANNELS`. |
| Slack `missing_scope (needs ...)` | Add the named scope in the Slack app and reinstall it. |
| No Clusters chip | Nothing shows until the Slack token can see a channel with `k8s` or `kube` in its name, and the first log sweep has listed channels. |
| `OSError: [Errno 98] Address already in use` | Another copy is running (often the systemd service). Stop it with `systemctl --user stop jira-inbox`, or use another `INBOX_PORT`. |
| Splash says "Still waiting on the inbox server" | The page cannot reach the server. Check `systemctl --user status jira-inbox` and `journalctl --user -u jira-inbox -f`. |
| `{"error": "bad host"}` (403) | You opened it under a name not in `INBOX_ALLOWED_HOSTS`. |
| Reply or ack does nothing, 403 `forbidden` | The server restarted, so the per-run key changed. Reload the page. |
| Old FYI never comes back after a reset | By design: expired FYIs are remembered and never re-added. |
| No Reviews chip, or "<repo> is not in the review list" | No review list is configured, the server can't read the folder owner's `~/.claude/pr-review/config.json`, or the repo is missing from `bitbucket.repos`. |
| No new reviews in `cron.log` | Run `./start.sh --check`. It shows whether the `jira-inbox` block is in the crontab and what is missing. Then read the newest `data/pr-runs/<id>.log` for the error (for example `ENOTFOUND` when the network was down). |
| Session log says `claude: not found` or `env: node: No such file` | Cron could not find the CLI. Run `./start.sh` again from a shell where `claude` works; it rewrites the cron lines with that `PATH`. |
| Session fails with an authentication error | Run `claude` as the reviewing user and log in again (or set `ANTHROPIC_API_KEY`). |
| `bb.sh` says `HTTP 401` or `no Bitbucket token` | Check `BITBUCKET_API_EMAIL` and `BITBUCKET_API_TOKEN` in the credentials file and the token's scopes. |
| Reviews run but nothing is picked up | You are not a reviewer on the open PRs, the PRs are older than `review.lookback_hours`, or their repos are not in `bitbucket.repos`. Test with `~/.claude/pr-review/bb.sh open-for-me 48`. |
| Review button says "queued" but nothing starts | The owner's crontab lacks the `prrun.py queue` line. Run `./start.sh` as the owner. |

## Safety and security model
- **Loopback only.** The server binds to `127.0.0.1`. Remote access is only through
  `tailscale serve`, which you set up yourself.
- **Host allow-list.** Requests whose `Host` header is not `127.0.0.1`, `localhost` or a name in
  `INBOX_ALLOWED_HOSTS` get 403. This blocks DNS rebinding.
- **Per-run POST key.** Every POST needs a random key generated at start and embedded in the page,
  sent as `X-Inbox-Key`. Other websites cannot post comments as you.
- **Separate attachment key.** Attachment URLs carry a second, read-only key. Those URLs can end up
  in history and copied links, so they do not reveal the POST key.
- **Tokens stay on the server.** No token reaches the browser.
- **Who can open the page.** Anyone who can load the page gets the POST key, so access is decided
  by who can reach the port: loopback on this machine, plus whatever `tailscale serve` exposes to
  your tailnet. Do not expose the port any other way, and only allow tailnets you control.
- **PR text is untrusted.** Review sessions read code and comments written by others, so they run
  in `dontAsk` mode with an allow-list. They cannot run git or other shell commands. They can write
  files only under `/tmp`, save state only through `state.sh`, and call Bitbucket only through
  `bb.sh`, which acts only on repos in `bitbucket.repos` and rejects malformed ids and paths. They
  cannot read `~/.ssh`, `~/.config` (where the credentials file lives), `~/.claude` login and
  settings files, `.env` files or the inbox's `data/` folder, so a crafted PR cannot get a secret
  into a posted comment. Browser tools are added only when `review.use_chrome` is on, and Slack only
  when `slack_fallback.enabled` is. Queued manual reviews are only run for configured repos.
  `review.auto_approve` lets the loop approve PRs on its own; set it to `false` if a person should
  approve every PR.
- **Sanitised HTML.** Jira HTML is sanitised with the vendored DOMPurify 3.2.4.
- **Content Security Policy.** The page sends a CSP with a per-request script nonce,
  `connect-src 'self'`, `frame-ancestors 'none'`, `base-uri 'none'`, `form-action 'none'` and
  `object-src 'none'`, plus `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`. JSON
  responses carry `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`. Even injected
  markup cannot run script, post the key elsewhere or be framed for clickjacking.
- **Attachment sandboxing.** Attachments stream through `/api/attachment/<id>?k=<key>`. The server
  fetches Jira's signed media URL itself, and only follows a redirect to an
  `*.atlassian.com` / `*.atlassian.net` HTTPS host (no `file://`, no internal hosts), without
  sending your Jira auth to it. Only PNG, JPEG, GIF, WebP, BMP, MP4, WebM and PDF are served inline.
  Everything else (HTML, SVG, scripts...) is forced to download as `application/octet-stream`.
  All attachment responses carry `nosniff` and a `sandbox` CSP, so nothing can run on this origin.
- **No token on cross-host redirects.** The shared HTTP helper strips the `Authorization` header
  when a redirect goes to a different host. SolarWinds `nextPage` links are only followed on the
  same API host.
- **State file.** `data/state.json` is written atomically with mode `0600`.
- **Credentials file.** Keep it `chmod 600`.
- **Caps.** History 3000, expired FYI ids 5000, seen log ids 30000, 30000 live log groups,
  15-day group expiry, 24-hour hit window, 3 occurrences kept per quiet group. The state file
  cannot grow without limit.
- **PR review inputs.** Manual review links must match a Bitbucket PR URL in the configured workspace
  and repo list. Session log ids are matched against a fixed pattern, so no browser input becomes a
  file path.
- **Rate limits.** HTTP 429 answers are retried up to 3 times, honouring `Retry-After`.

## Project layout

```
jira-inbox/
  inbox.py              HTTP server, Jira client and rules, sweep threads, API handlers
  logs.py               Slack + Papertrail / SolarWinds collectors, log analysis, grouping, HTTP helper
  k8s.py                Kubernetes alert channel parsing and per-app status
  prs.py                Reviews chip data, manual review start
  prrun.py              one headless review session per cron tick or manual review
  start.sh              setup and start: checks, installs the review loop, crons, starts the server
  review/review-prs.md  the /review-prs command (orchestrates one review run)
  review/pr-reviewer.md the pr-reviewer agent (reviews one PR)
  review/bb.sh          Bitbucket REST helper used by both
  review/writing-rules.md  rules for every comment and DM the loop writes
  review/state.sh       saves and prints the loop state (sessions cannot write inside ~/.claude)
  review/config.example.json  template for ~/.claude/pr-review/config.json
  static/index.html     single-page app (all UI, CSS and JS)
  static/purify.min.js  vendored DOMPurify 3.2.4
  test_inbox.py         unittest suite and fake Jira / Slack / Papertrail / SolarWinds / Bitbucket server
  jira-inbox.service    systemd user unit
  credentials.example   template for ~/.config/jira-inbox/credentials
  env.example           optional settings (environment variables)
  docs/GUIDE.md         this guide
  docs/data-flow.svg    data-flow diagram
  data/state.json       runtime state (created on first run, mode 0600; git-ignored, never share it)
  data/pr-runs/         review session records and logs (git-ignored)
```
