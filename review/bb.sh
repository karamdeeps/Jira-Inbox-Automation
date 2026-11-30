#!/usr/bin/env bash
# Bitbucket Cloud REST helper for the automated PR review loop (/review-prs and the pr-reviewer agent).
# start.sh links it to ~/.claude/pr-review/bb.sh, the path the command, the agent and prrun.py use.
#
# Usage:
#   bb.sh info      <repo> <pr_id>     PR metadata as JSON (id/title/state/author/head/...)
#   bb.sh approved  <repo> <pr_id>     "true"/"false": have I (the token's account) approved?
#   bb.sh diff      <repo> <pr_id>     unified diff (truncated to DIFF_MAX_BYTES, default 200000)
#   bb.sh diff-to   <repo> <pr_id> <file under /tmp>   whole diff saved to a file, for large PRs
#   bb.sh diffstat  <repo> <pr_id>     changed files, one per line
#   bb.sh comments  <repo> <pr_id>     TSV of comments, oldest first: id, created_on, author, first line
#   bb.sh last-comment-id <repo> <pr_id>
#   bb.sh comment   <repo> <pr_id> </tmp/file | ->   post a comment, body from the file or stdin
#   bb.sh inline-comment <repo> <pr_id> <path> <line> </tmp/file | ->
#                                      post an inline comment at <path>:<line> of the PR head
#   bb.sh approve   <repo> <pr_id>     approve the PR
#   bb.sh unapprove <repo> <pr_id>     withdraw my approval
#   bb.sh open-for-me [hours]          TSV of OPEN PRs across the configured repos where I am a
#                                      reviewer and have NOT approved, updated in the last <hours> (default 24)
#   bb.sh file <repo> <commit> <path>  one file's contents at a commit
#
# Settings:
#   config      ~/.claude/pr-review/config.json (PR_REVIEW_CONFIG): .bitbucket.workspace, .bitbucket.repos[]
#   workspace   BITBUCKET_WORKSPACE overrides the config value
#   credentials BITBUCKET_API_EMAIL / BITBUCKET_API_TOKEN from the environment, else from the inbox
#               credentials file (INBOX_CREDENTIALS, default ~/.config/jira-inbox/credentials)
#
# Every subcommand exits non-zero and prints the HTTP status and body on failure.

set -uo pipefail

CFG="${PR_REVIEW_CONFIG:-$HOME/.claude/pr-review/config.json}"
CRED="${INBOX_CREDENTIALS:-$HOME/.config/jira-inbox/credentials}"
DIFF_MAX_BYTES="${DIFF_MAX_BYTES:-200000}"

cred() {  # value of KEY from the credentials file (KEY=value lines, optional "export ", optional quotes)
  [[ -r "$CRED" ]] || return 0
  sed -n -E "s/^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=[[:space:]]*//p" "$CRED" | tail -1 | sed -E "s/^['\"]//; s/['\"][[:space:]]*\$//"
}
BITBUCKET_API_EMAIL="${BITBUCKET_API_EMAIL:-$(cred BITBUCKET_API_EMAIL)}"
BITBUCKET_API_TOKEN="${BITBUCKET_API_TOKEN:-$(cred BITBUCKET_API_TOKEN)}"
if [[ -z "$BITBUCKET_API_EMAIL" || -z "$BITBUCKET_API_TOKEN" ]]; then
  echo "ERROR: no Bitbucket token. Set BITBUCKET_API_EMAIL and BITBUCKET_API_TOKEN in $CRED or the environment" >&2
  exit 78
fi
WORKSPACE="${BITBUCKET_WORKSPACE:-$(jq -r '.bitbucket.workspace // empty' "$CFG" 2>/dev/null)}"
if [[ -z "$WORKSPACE" ]]; then
  echo "ERROR: no Bitbucket workspace. Set .bitbucket.workspace in $CFG" >&2
  exit 78
fi
ROOT="${BB_API:-https://api.bitbucket.org/2.0}"
API="$ROOT/repositories/${WORKSPACE}"

# call <method> <url> [data-file]  -> prints body, exits non-zero on HTTP >= 400
call() {
  local method="$1" url="$2" datafile="${3:-}"
  local tmp status
  tmp="$(mktemp)"
  # -L: /diff and /diffstat redirect to a signed URL. Not --location-trusted: credentials never follow to another host.
  if [[ -n "$datafile" ]]; then
    status="$(curl -sSL -o "$tmp" -w '%{http_code}' -X "$method" \
      -u "${BITBUCKET_API_EMAIL}:${BITBUCKET_API_TOKEN}" \
      -H 'Content-Type: application/json' \
      --data-binary "@${datafile}" "$url")"
  else
    status="$(curl -sSL -o "$tmp" -w '%{http_code}' -X "$method" \
      -u "${BITBUCKET_API_EMAIL}:${BITBUCKET_API_TOKEN}" "$url")"
  fi
  if [[ "$status" -ge 400 ]]; then
    echo "ERROR: HTTP $status from $method $url" >&2
    head -c 2000 "$tmp" >&2; echo >&2
    rm -f "$tmp"
    return 1
  fi
  cat "$tmp"; rm -f "$tmp"
}

me() { call GET "$ROOT/user" | jq -r '.uuid'; }  # the token's account; matched by uuid, never by display name

cmd="${1:?usage: bb.sh <info|approved|diff|diffstat|comments|last-comment-id|comment|inline-comment|approve|unapprove|file|open-for-me> [repo] [pr_id]}"

if [[ "$cmd" == "open-for-me" ]]; then
  hours="${2:-24}"
  me_uuid="$(me)" || exit 1
  since="$(date -u -d "${hours} hours ago" +%Y-%m-%dT%H:%M:%S 2>/dev/null || date -u -v-"${hours}"H +%Y-%m-%dT%H:%M:%S)-00:00"
  repos="$(jq -r '.bitbucket.repos[]?' "$CFG" 2>/dev/null)"
  if [[ -z "$repos" ]]; then
    echo "ERROR: no .bitbucket.repos[] configured in $CFG" >&2
    exit 78
  fi
  printf 'repo\tpr_id\thead_commit\tdest_branch\tupdated_on\ttitle\n'
  while IFS= read -r r; do
    [[ -z "$r" ]] && continue
    # The list endpoint omits participants[] unless asked for; without it the approved filter matches everything.
    body="$(curl -sSL -u "${BITBUCKET_API_EMAIL}:${BITBUCKET_API_TOKEN}" -G \
      --data-urlencode "q=state=\"OPEN\" AND reviewers.uuid=\"${me_uuid}\" AND updated_on>=${since}" \
      --data-urlencode "fields=+values.participants.approved,+values.participants.user.uuid" \
      --data-urlencode "pagelen=50" \
      "${API}/${r}/pullrequests")" || { echo "WARN: query failed for $r" >&2; continue; }
    # A reviewer who has not acted is absent from participants[], so "no entry" also means not approved.
    echo "$body" | jq -r --arg repo "$r" --arg me "$me_uuid" '
      (.values // [])[]
      | select((([.participants[]? | select(.user.uuid == $me) | .approved] | first) // false) == false)
      | [$repo, (.id|tostring), .source.commit.hash, .destination.branch.name, .updated_on, .title]
      | @tsv'
  done <<< "$repos"
  exit 0
fi

# Arguments can come from text in a PR, so only act on configured repos and well-formed ids.
if [[ -n "${2:-}" ]] && ! jq -e --arg r "$2" '(.bitbucket.repos // []) | index($r)' "$CFG" >/dev/null 2>&1; then
  echo "ERROR: repo '$2' is not in .bitbucket.repos of $CFG" >&2; exit 64
fi
if [[ "$cmd" == file ]]; then
  [[ "${3:-}" =~ ^[0-9a-f]{7,40}$ ]] || { echo "ERROR: file needs a commit hash" >&2; exit 64; }
  [[ -n "${4:-}" && "${4}" != *[%?#]* && "/${4}/" != */../* && "/${4}/" != */./* ]] \
    || { echo "ERROR: file needs a path inside the repo (no .., ., %, ? or #)" >&2; exit 64; }
elif [[ -n "${2:-}" ]]; then
  [[ "${3:-}" =~ ^[0-9]+$ ]] || { echo "ERROR: pr id must be a number" >&2; exit 64; }
fi
if [[ "$cmd" == diff-to && ! "${4:-}" =~ ^/tmp/[A-Za-z0-9._-]+$ ]]; then
  echo "ERROR: diff-to writes only to a plain file name under /tmp" >&2; exit 64
fi
if [[ "$cmd" == inline-comment && ( "${4:-}" == *%* || "/${4:-}/" == */../* ) ]]; then
  echo "ERROR: inline-comment path must be inside the repo" >&2; exit 64
fi

# Comment text comes from a file under /tmp (written with the Write tool) or from stdin with "-",
# so review markdown never has to survive shell quoting.
read_body() {
  if [[ -n "${1:-}" && "$1" != - ]]; then
    [[ "$1" =~ ^/tmp/[A-Za-z0-9._-]+$ && -f "$1" ]] || { echo "ERROR: body file must be an existing file directly under /tmp" >&2; exit 64; }
    cat "$1"
  else cat; fi
}

# Read a file at the PR head before claiming what it contains: a local checkout is on some other branch.
if [[ "$cmd" == "file" ]]; then
  repo="${2:?repo required}"; commit="${3:?commit required}"; path="${4:?path required}"
  call GET "${API}/${repo}/src/${commit}/${path}"
  exit $?
fi

repo="${2:?repo required}"
pr="${3:?pr id required}"

case "$cmd" in
  info)
    call GET "${API}/${repo}/pullrequests/${pr}" | jq '{
      id, title, state,
      author:        .author.display_name,
      source_branch: .source.branch.name,
      head_commit:   .source.commit.hash,
      dest_branch:   .destination.branch.name,
      url:           .links.html.href,
      task_count:    .task_count,
      participants:  [.participants[]? | {name: .user.display_name, role, approved}]
    }'
    ;;

  approved)
    # Server-side truth, covering approvals made by hand as well as by an earlier run.
    me_uuid="$(me)" || exit 1
    call GET "${API}/${repo}/pullrequests/${pr}" \
      | jq -r --arg me "$me_uuid" '[.participants[]? | select(.user.uuid == $me) | .approved] | first // false'
    ;;

  diff)
    call GET "${API}/${repo}/pullrequests/${pr}/diff" | head -c "$DIFF_MAX_BYTES"
    ;;

  diff-to)
    call GET "${API}/${repo}/pullrequests/${pr}/diff" > "$4" && wc -c < "$4"
    ;;

  comments)
    # A reply does not move the head commit, so the loop reads comments to notice it.
    call GET "${API}/${repo}/pullrequests/${pr}/comments?pagelen=50&sort=created_on" \
      | jq -r '.values[]? | select(.deleted != true)
               | [(.id|tostring), .created_on, .user.display_name,
                  (.content.raw | split("\n")[0] | .[0:160])] | @tsv'
    ;;

  last-comment-id)
    call GET "${API}/${repo}/pullrequests/${pr}/comments?pagelen=50&sort=created_on" \
      | jq -r '[.values[]? | select(.deleted != true) | .id] | max // 0'
    ;;

  diffstat)
    call GET "${API}/${repo}/pullrequests/${pr}/diffstat?pagelen=100" \
      | jq -r '.values[]? | "\(.status)\t\(.new.path // .old.path)\t+\(.lines_added)/-\(.lines_removed)"'
    ;;

  comment)
    body="$(mktemp)"; payload="$(mktemp)"
    read_body "${4:-}" > "$body"
    jq -Rs '{content: {raw: .}}' < "$body" > "$payload"
    call POST "${API}/${repo}/pullrequests/${pr}/comments" "$payload" \
      | jq -r '"posted comment id=\(.id) \(.links.html.href // "")"'
    rc=$?
    rm -f "$body" "$payload"
    exit $rc
    ;;

  inline-comment)
    # inline.to = a line on the post-change side, i.e. the line number in the file at the head commit.
    path="${4:?path required}"
    line="${5:?line required}"
    [[ "$line" =~ ^[0-9]+$ ]] || { echo "ERROR: line must be a number" >&2; exit 64; }
    body="$(mktemp)"; payload="$(mktemp)"
    read_body "${6:-}" > "$body"
    jq -Rs --arg path "$path" --arg line "$line" \
      '{content: {raw: .}, inline: {path: $path, to: ($line|tonumber)}}' \
      < "$body" > "$payload"
    call POST "${API}/${repo}/pullrequests/${pr}/comments" "$payload" \
      | jq -r '"posted inline comment id=\(.id) \(.links.html.href // "")"'
    rc=$?
    rm -f "$body" "$payload"
    exit $rc
    ;;

  approve)
    call POST "${API}/${repo}/pullrequests/${pr}/approve" \
      | jq -r '"approved by \(.user.display_name) at \(.participated_on)"'
    ;;

  unapprove)
    # Used when a later review finds a blocker on a PR already approved: "approved" must keep meaning "clean".
    call DELETE "${API}/${repo}/pullrequests/${pr}/approve" >/dev/null \
      && echo "approval withdrawn for ${repo}#${pr}"
    ;;

  *)
    echo "unknown subcommand: $cmd" >&2
    exit 64
    ;;
esac
