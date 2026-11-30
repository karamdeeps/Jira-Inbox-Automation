#!/usr/bin/env bash
# Set up and start the Jira Inbox, and schedule the automatic PR reviews when they are ready.
#
#   ./start.sh               set up what is missing, (re)start the inbox, schedule PR reviews if ready
#   ./start.sh --check       report what is set up and what is missing; change nothing
#   ./start.sh --no-reviews  (re)start the inbox only, and remove the PR-review crons
#   ./start.sh --boot        run by cron at boot: re-register crons, start the inbox if down, one catch-up review
#
# Run it as the user whose Claude Code login should do the reviews. Safe to run any number of times.
# It never overwrites a file you already have: credentials, config, or your own review command/agent.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="${1:-}"
case "$MODE" in ""|--check|--no-reviews|--boot) ;; *) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;; esac

PY="$(command -v python3 || true)"
PORT="${INBOX_PORT:-8765}"
CRED="${INBOX_CREDENTIALS:-$HOME/.config/jira-inbox/credentials}"
PR_DIR="$HOME/.claude/pr-review"
CFG="$PR_DIR/config.json"
RUNS="$DIR/data/pr-runs"
LOG="$RUNS/cron.log"
BEGIN="# >>> jira-inbox (managed by $DIR/start.sh, edit there) >>>"
END="# <<< jira-inbox <<<"
MISSING=0

ok()   { printf '  ok       %s\n' "$*"; }
miss() { printf '  MISSING  %s\n' "$*"; MISSING=$((MISSING + 1)); }
info() { printf '  note     %s\n' "$*"; }
has()  { command -v "$1" >/dev/null 2>&1; }
cred_set() {  # is KEY set to a real value in the credentials file (not the example placeholder)? never prints it
  local v; v="$(sed -n -E "s/^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=[[:space:]]*//p" "$CRED" 2>/dev/null | tail -1)"
  [[ -n "$v" && "$v" != *replace* && "$v" != *your-site* && "$v" != you@example.com ]]
}

# ---------- the inbox itself ----------
check_inbox() {
  echo "Inbox"
  if [[ -n "$PY" ]] && "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then ok "python3 $("$PY" -V 2>&1 | cut -d' ' -f2)"
  else miss "python3 3.11 or newer"; fi
  if [[ ! -f "$CRED" ]]; then
    if [[ "$MODE" != --check && "$MODE" != --boot ]]; then
      mkdir -p "$(dirname "$CRED")"; cp "$DIR/credentials.example" "$CRED"; chmod 600 "$CRED"
      miss "credentials: created $CRED from the example. Fill in JIRA_SITE, JIRA_EMAIL, JIRA_TOKEN, then run ./start.sh again"
    else miss "credentials file $CRED (cp credentials.example there, chmod 600)"; fi
  else
    local k bad=""
    for k in JIRA_SITE JIRA_EMAIL JIRA_TOKEN; do cred_set "$k" || bad="$bad $k"; done
    if [[ -n "$bad" ]]; then miss "credentials: set$bad in $CRED"; else ok "credentials $CRED"; fi
    [[ "$(stat -c %a "$CRED" 2>/dev/null || stat -f %Lp "$CRED")" == 600 ]] || info "chmod 600 $CRED (it holds tokens)"
  fi
}

serving() { has curl && curl -s -o /dev/null --max-time 5 "http://127.0.0.1:$PORT/api/state"; }

start_server() {  # $1 = restart|ifdown
  if has systemctl && systemctl --user cat jira-inbox >/dev/null 2>&1; then
    if [[ "$1" == restart ]]; then systemctl --user restart jira-inbox; else systemctl --user start jira-inbox; fi
    echo "server: systemd user service jira-inbox ($1)"
  elif serving; then
    local pid owner
    pid="$(pgrep -f "$DIR/inbox.py" | head -1 || true)"
    owner="$( [[ -n "$pid" ]] && ps -o user= -p "$pid" | tr -d ' ' || echo "another process")"
    if [[ "$1" == restart && "$owner" == "$(id -un)" && -n "$pid" ]]; then
      kill "$pid"; sleep 1; start_server ifdown; return
    fi
    echo "server: already running on port $PORT ($owner)."
    [[ "$1" == restart && "$owner" != "$(id -un)" ]] && echo "        To load code changes, as $owner run: systemctl --user restart jira-inbox"
    return 0
  else
    mkdir -p "$DIR/data"
    nohup "$PY" "$DIR/inbox.py" >> "$DIR/data/server.log" 2>&1 &
    echo "server: started inbox.py (pid $!), output in data/server.log"
  fi
}

# ---------- automatic PR reviews ----------
CLAUDE_BIN="${CLAUDE_BIN:-$(command -v claude || true)}"
[[ -z "$CLAUDE_BIN" && -x "$HOME/.local/bin/claude" ]] && CLAUDE_BIN="$HOME/.local/bin/claude"

link() {  # install a repo file into ~/.claude as a symlink, unless the user already has their own
  local src="$DIR/review/$1" dst="$2"
  if [[ -L "$dst" && "$(readlink "$dst")" == "$src" ]]; then ok "$dst"
  elif [[ -e "$dst" || -L "$dst" ]]; then ok "$dst (your own copy, kept; repo version: review/$1)"
  elif [[ "$MODE" == --check ]]; then miss "$dst (./start.sh links it to review/$1)"
  else mkdir -p "$(dirname "$dst")"; ln -s "$src" "$dst"; ok "$dst -> review/$1 (installed)"; fi
}

bb_token() {
  [[ -n "${BITBUCKET_API_EMAIL:-}" && -n "${BITBUCKET_API_TOKEN:-}" ]] && return 0
  cred_set BITBUCKET_API_EMAIL && cred_set BITBUCKET_API_TOKEN && return 0
  has jq && [[ "$(jq -r '(.env.BITBUCKET_API_EMAIL // "") != "" and (.env.BITBUCKET_API_TOKEN // "") != ""' "$HOME/.claude/settings.json" 2>/dev/null)" == true ]]
}

check_reviews() {  # sets MISSING; installs the review files unless --check
  echo "PR reviews (optional)"
  local before=$MISSING
  if [[ -n "$CLAUDE_BIN" && -x "$CLAUDE_BIN" ]]; then ok "Claude Code CLI $CLAUDE_BIN"
  else miss "Claude Code CLI (install it, then run claude once and log in): https://docs.claude.com/en/docs/claude-code"; fi
  if [[ -f "$HOME/.claude/.credentials.json" || -n "${ANTHROPIC_API_KEY:-}" ]]; then ok "Claude login"
  else info "Claude login not found in ~/.claude (fine on macOS, where it is in the keychain). If reviews fail with an auth error, run claude and log in"; fi
  local t; for t in curl jq crontab; do if has "$t"; then ok "$t"; else miss "$t"; fi; done
  link review-prs.md "$HOME/.claude/commands/review-prs.md"
  link pr-reviewer.md "$HOME/.claude/agents/pr-reviewer.md"
  link bb.sh "$PR_DIR/bb.sh"
  link writing-rules.md "$PR_DIR/writing-rules.md"
  link state.sh "$PR_DIR/state.sh"
  if [[ ! -f "$CFG" ]]; then
    if [[ "$MODE" == --check ]]; then miss "$CFG (./start.sh creates it from review/config.example.json)"
    else mkdir -p "$PR_DIR"; cp "$DIR/review/config.example.json" "$CFG"
      miss "config: created $CFG. Set bitbucket.workspace and bitbucket.repos, then run ./start.sh again"; fi
  elif has jq && [[ "$(jq -r '(.bitbucket.workspace // "") as $w | ($w != "" and $w != "your-workspace" and ((.bitbucket.repos // []) - ["your-repo","another-repo"] | length) > 0)' "$CFG" 2>/dev/null)" == true ]]; then
    ok "config $CFG ($(jq -r '.bitbucket.repos | length' "$CFG") repos)"
  else miss "config: set bitbucket.workspace and bitbucket.repos in $CFG"; fi
  if bb_token; then ok "Bitbucket token"; else miss "Bitbucket token: set BITBUCKET_API_EMAIL and BITBUCKET_API_TOKEN in $CRED"; fi
  [[ "$(ls -ld "$DIR" | awk '{print $3}')" == "$(id -un)" ]] || info "this folder is owned by $(ls -ld "$DIR" | awk '{print $3}'); reviews run under that user's Claude login, so run ./start.sh as that user"
  REVIEWS_READY=$([[ $MISSING -eq $before ]] && echo 1 || echo 0)
}

remove_crons() {
  has crontab || return 0
  { { crontab -l 2>/dev/null || true; } | awk -v b="$BEGIN" -v e="$END" '
      $0 == b {skip=1; next} $0 == e {skip=0; next} skip {next}
      /jira-inbox\/prrun\.py/ || /^# jira-inbox PR reviews:/ {next} {print}'; } | crontab -
}

register_crons() {
  mkdir -p "$RUNS"
  # cron starts with a bare PATH: give it claude's folder (and node's, for an npm install) and the exact binaries
  local path q
  path="$(dirname "$CLAUDE_BIN"):$(dirname "$(command -v node 2>/dev/null || echo /usr/bin/node)"):/usr/local/bin:/usr/bin:/bin"
  q="PATH='$path' CLAUDE_BIN='$CLAUDE_BIN'"
  [[ -n "${INBOX_CREDENTIALS:-}" ]] && q="$q INBOX_CREDENTIALS='$INBOX_CREDENTIALS'"
  local review="$q '$PY' '$DIR/prrun.py' cron >> '$LOG' 2>&1"
  local block="$BEGIN
# PR reviews: each tick is a fresh headless claude -p \"/review-prs\" that exits when done (prrun.py holds a lock).
*/20 7-19 * * 1-5 $review
12 20,0,4 * * 1-5 $review
6 */4 * * 0,6 $review
# Review button on an inbox server run by another user: start the reviews it queued
* * * * * $q '$PY' '$DIR/prrun.py' queue >> '$LOG' 2>&1
# at boot: re-register these lines, start the inbox if needed, one catch-up review
@reboot '$DIR/start.sh' --boot >> '$RUNS/boot.log' 2>&1
$END"
  remove_crons
  { crontab -l 2>/dev/null; printf '%s\n' "$block"; } | crontab -
}

# ---------- main ----------
if [[ "$MODE" == --boot ]]; then
  echo "$(date '+%F %T') boot"
  check_reviews >/dev/null
  [[ "$REVIEWS_READY" == 1 ]] && register_crons
  sleep 60                     # let the network and the owner's systemd service come up first
  serving || start_server ifdown
  if [[ "$REVIEWS_READY" == 1 ]]; then echo "$(date '+%F %T') boot: catch-up review"; exec "$PY" "$DIR/prrun.py" cron >> "$LOG" 2>&1; fi
  exit 0
fi

check_inbox
INBOX_MISSING=$MISSING
if [[ "$MODE" == --no-reviews ]]; then
  remove_crons; echo "PR reviews: crons removed"
else
  check_reviews
fi
echo

if [[ "$MODE" == --check ]]; then
  if serving; then echo "server: answering on http://127.0.0.1:$PORT"; else echo "server: not running"; fi
  if has crontab && crontab -l 2>/dev/null | grep -qF "$BEGIN"; then echo "PR reviews: scheduled in $(id -un)'s crontab"; else echo "PR reviews: not scheduled"; fi
  exit 0
fi

if [[ "$MODE" != --no-reviews ]]; then
  if [[ "$REVIEWS_READY" == 1 ]]; then
    register_crons
    echo "PR reviews: scheduled in $(id -un)'s crontab (weekdays every 20 min 07:00-19:40, nights and weekends every 4 h)"
    has systemctl && ! systemctl is-active --quiet cron 2>/dev/null && ! systemctl is-active --quiet crond 2>/dev/null \
      && echo "WARNING: the cron daemon does not look active (sudo systemctl enable --now cron)"
  else
    echo "PR reviews: not scheduled until the MISSING items above are fixed. The inbox works without them."
  fi
fi

if serving || [[ $INBOX_MISSING -eq 0 ]]; then
  start_server restart
else
  echo "server: not started. Fix the MISSING inbox items above, then run ./start.sh again."; exit 1
fi
for _ in 1 2 3 4 5 6 7 8 9 10; do serving && break; sleep 1; done
if serving; then echo "check: http://127.0.0.1:$PORT answers"
else echo "check: FAILED, nothing answers on port $PORT. See data/server.log (or journalctl --user -u jira-inbox)"; exit 1; fi
[[ -f "$LOG" ]] && { echo "last PR-review ticks:"; tail -n 3 "$LOG" | sed 's/^/  /'; }
exit 0
