#!/usr/bin/env bash
# Records reviewed PRs in the loop's state file. Review sessions run with a tool allow-list that
# cannot write inside ~/.claude (Claude Code asks a person before any edit there), so they save
# state through this script instead.
#
#   state.sh upsert /tmp/pr-state.json      (or the JSON on stdin)
#   state.sh show                           print the state file ({"reviewed": []} if none yet)
#   state.sh config                         print the loop's config.json
#   state.sh now                            current UTC time, ISO 8601
#
# Reads one JSON object, or an array of them, and inserts or replaces each entry by repo + id.
# Prints the number of entries saved.
set -euo pipefail

STATE="${PR_REVIEW_STATE:-$HOME/.claude/pr-review/state.json}"
CFG="${PR_REVIEW_CONFIG:-$HOME/.claude/pr-review/config.json}"

case "${1:-}" in
  show) cat "$STATE" 2>/dev/null || echo '{"reviewed": []}'; exit 0 ;;
  config) cat "$CFG"; exit ;;
  now) date -u +%Y-%m-%dT%H:%M:%SZ; exit 0 ;;
  upsert) ;;
  *) echo "usage: state.sh upsert [/tmp/entries.json] | show | config" >&2; exit 64 ;;
esac
command -v jq >/dev/null || { echo "ERROR: jq is required" >&2; exit 69; }
src=/dev/stdin
if [[ -n "${2:-}" && "$2" != - ]]; then
  [[ "$2" =~ ^/tmp/[A-Za-z0-9._-]+$ && -f "$2" ]] || { echo "ERROR: entries file must be an existing file directly under /tmp" >&2; exit 64; }
  src="$2"
fi

# Entries are written by a session that read untrusted PR text, so keep only known fields, each checked.
repos="$(jq -c '.bitbucket.repos // []' "$CFG" 2>/dev/null || echo '[]')"
new="$(jq -ce --argjson repos "$repos" '
  def str($n): type == "string" and length <= $n;
  def int: type == "number" and . == floor and . >= 0;
  def check($ok; $what): if $ok then . else error($what) end;
  (if type == "array" then . else [.] end) | map(
    check(type == "object"; "entry is not an object")
    | check((.repo | str(100)) and (.repo as $r | $repos | index($r)); "repo not in .bitbucket.repos")
    | check(.id | int; "id must be a whole number")
    | check(.last_commit == null or (.last_commit | str(40) and test("^[0-9a-f]{7,40}$")); "bad last_commit")
    | check(.url == null or (.url | str(300) and startswith("https://bitbucket.org/")); "url must be a bitbucket.org link")
    | check(.reviewed_at == null or (.reviewed_at | str(40) and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T")); "reviewed_at must be ISO 8601")
    | check(all(.last_comment_id, .comment_id; . == null or int); "comment ids must be whole numbers")
    | check(.verdict == null or (.verdict | str(500)); "verdict must be text under 500 characters")
    | check(.approved == null or (.approved | type == "boolean"); "approved must be true or false")
    | check(.counts == null or (.counts | type == "object" and all(.[]; int)); "counts must be whole numbers")
    | {repo, id, url, last_commit, last_comment_id, comment_id, verdict, approved, reviewed_at,
       counts: (.counts // null | if . then {blocker, major, minor, nit} else null end)}
    | with_entries(select(.value != null)))' "$src" 2>&1)" \
  || { echo "ERROR: state not saved: ${new##*error*: }" >&2; exit 65; }

mkdir -p "$(dirname "$STATE")"
[[ -s "$STATE" ]] || echo '{"reviewed": []}' > "$STATE"
tmp="$(mktemp "$STATE.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
jq --argjson new "$new" '
  .reviewed = ([(.reviewed // [])[]
                | select(. as $e | $new | any(.repo == $e.repo and .id == $e.id) | not)] + $new)' \
  "$STATE" > "$tmp"
chmod --reference="$STATE" "$tmp" 2>/dev/null || chmod 644 "$tmp"
mv "$tmp" "$STATE"
trap - EXIT
jq -n --argjson new "$new" '$new | length'
