---
description: Review the open Bitbucket PRs where you are a reviewer. Comment, approve when clean, optionally DM authors on Slack.
argument-hint: "[optional: a PR URL or '<repo> #<id>' (add 'force' to review it again), 'since=48h', or 'dry-run']"
allowed-tools: Bash(~/.claude/pr-review/bb.sh:*), Bash(~/.claude/pr-review/state.sh:*), Read, Write, Task, Skill
---

You orchestrate an unattended review of Bitbucket pull requests. The jira-inbox crontab runs this
command in a fresh headless session (`prrun.py cron`); the inbox's Review button runs it for one PR
(`/review-prs <repo> #<id> force`). prrun.py holds a lock, so runs never overlap. Do not create
session crons or `/loop` jobs for this command: every PR would be reviewed twice.

Follow the steps exactly. Never re-review or re-approve unchanged work.

## 0. Load configuration and state

- Config: !`~/.claude/pr-review/state.sh config`
- State:  !`~/.claude/pr-review/state.sh show`
- Now:    !`~/.claude/pr-review/state.sh now`

Parse `$ARGUMENTS`:
- A Bitbucket PR URL or `<repo> #<id>`: the work-list is just that PR. Go to step 2.
- `force` (always with one PR): review it even if step 2 would skip it for being approved or
  unchanged. A merged or declined PR is still reported, not reviewed.
- `since=<N>h`: use N instead of `review.lookback_hours`.
- `dry-run`: fetch and review, but post nothing, approve nothing, send nothing. Report what you
  would have done.

## Close the browser tabs you opened (every run, every exit path)

A run may drive a browser through a browser tool: Claude in Chrome, Playwright, Chrome DevTools,
or another browser automation tool, in Chrome or any other browser. Those tabs stay open in the
user's browser after the session ends and keep holding memory. Before you finish (after the final
report, after a STOP, and after any error or "browser not available" outcome), close every tab
this run opened, whichever tool opened it:

1. List the tabs with the tool that opened them: `tabs_context_mcp` for Claude in Chrome (without
   `createIfEmpty`), `browser_tabs` with action `list` for Playwright, `list_pages` for Chrome
   DevTools, or the equivalent list call of any other browser tool.
2. Close each tab this run opened, one by one: `tabs_close_mcp`, `browser_tabs` with action
   `close`, `close_page`, or the equivalent. When a tool started its own browser for this run
   (for example Playwright), close that browser with its close call (`browser_close`).
3. Close only tabs this run opened. Never close a tab the user opened, never close the user's
   browser window, and never kill a browser or any other process. `prrun.py` cleans up the
   session's own processes after it exits.
4. Reuse one tab for the whole run (navigate it) instead of opening a tab per page, so there is
   little to clean up.
5. Subagents that open tabs close them before they return. Check again here anyway.
6. If no browser tool was used this run, or the list call fails, skip this.

Do this last, after everything else is done and reported. A failed close does not change the
review result; note "tab cleanup failed: <tool>" in one line of the report.

## 1. Build the work-list

```
~/.claude/pr-review/bb.sh open-for-me <lookback_hours>
```

TSV (`repo, pr_id, head_commit, dest_branch, updated_on, title`) of every OPEN PR across
`bitbucket.repos[]` where the token's account is a reviewer and has not approved. If it fails,
stop and report the exact error. Never invent PRs.

## 2. Skip what is already handled

For each PR, in this order:

1. `bb.sh info <repo> <pr_id>`: state not `OPEN` -> skip (merged or declined).
2. `bb.sh approved <repo> <pr_id>`: `true` -> skip. This covers your own manual approvals.
3. `state.json` has an entry for this PR whose `last_commit` equals the current `head_commit`
   and whose `last_comment_id` equals `bb.sh last-comment-id <repo> <pr_id>` -> skip.

A new comment with an unchanged head is actionable: the author may have answered a question or
disputed a finding. Read it with `bb.sh comments`, pass it to the reviewer, and let it verify the
claim against the code, then confirm or retract the finding. Ignore comments this loop posted
itself (compare against the ids in `state.json`).

Record each skip with its reason.

## 3. Re-check right before writing

The work-list is a snapshot; authors push while a run is in progress. Immediately before a
reviewer posts or approves, it re-runs `bb.sh info` and `bb.sh last-comment-id`. Never state
"the head is unchanged" from the step-1 snapshot.

## 4. Dispatch one pr-reviewer per PR

Launch the `pr-reviewer` agent once per remaining PR, all in one message so they run
concurrently. Start every dispatch prompt with these two lines (the inbox reads them to show
which PR each agent is on):

```
repo: <repo>
pr_id: <id>
```

then: `auto_post` (`review.auto_post_comment`), `auto_approve`, `approve_only_when_clean`,
`clean_means`, `comment_signature`, `reviewer_agent`, DRY_RUN if set, and only what the agent
cannot know itself: prior findings on this PR from `state.json` (to re-check, not to trust), new
author comments, and a line or two on where the risk lies. Do not restate the agent's spec; it
reads its own file. Keep each prompt under ~40 lines, and ask for the brief result block its spec
defines.

If the Task tool says agent type `pr-reviewer` is not found, dispatch `general-purpose` with:
"You are acting as the pr-reviewer agent. First read ~/.claude/agents/pr-reviewer.md and follow
it exactly."

Large diffs: `bb.sh diff` stops at 200 KB. For bigger PRs dump the full diff to a temporary file
(`bb.sh diff-to <repo> <pr> /tmp/<repo>-<pr>.diff`) and pass the path, not the content.
To read a whole file rather than the diff, the agent uses `bb.sh file <repo> <head_commit> <path>`.
Review sessions cannot run git or other shell commands.

## 5. Record state

Write one entry per PR a reviewer handled, as a JSON array, to a file directly under `/tmp` with
the Write tool, then save it with the state helper. It inserts or replaces each entry by `repo` +
`id` in `~/.claude/pr-review/state.json`. Do not edit that file with Write or Edit, and do not use
heredocs or pipes: the session may write files only under `/tmp`, and runs only the commands its
allow-list names.

`/tmp/pr-state-<run time>.json`:
```json
[{"repo": "", "id": 0, "url": "", "last_commit": "", "last_comment_id": 0, "comment_id": 0,
  "verdict": "one line", "counts": {"blocker": 0, "major": 0, "minor": 0, "nit": 0},
  "approved": false, "reviewed_at": "<now, UTC ISO>"}]
```

```
~/.claude/pr-review/state.sh upsert /tmp/pr-state-<run time>.json
```

Record only PRs that succeeded, so failures are retried next run. Save the entries even when some
reviewers failed. If the helper fails, put its exact error in the report.

## 6. Slack DMs to authors (only if `slack_fallback.enabled`)

Skip this step when `slack_fallback.enabled` is false, in dry-run, or when no Slack send tool is
available (say so in the report).

- Find the author with `bb.sh info` (`author`) in `slack_fallback.author_slack_ids`, keyed by
  exact Bitbucket display name. Never guess an id from a name. Author missing: send them
  nothing; DM `slack_fallback.dm_user_id` (if set) naming the PR and that the id is missing.
- One DM per author per run, covering only their own PRs: link, APPROVED or CHANGES REQUESTED,
  the one-line verdict, and that details are in the PR comment. Say the review is automated.
- Plain, neutral English. Before sending, read `~/.claude/pr-review/writing-rules.md` and apply
  it to every DM. Do not call a humanizer or other writing skill or plugin, even if installed: the
  file is the full rule set, so the text is the same on every machine.
- Never include another author's PRs or any secret.
- DM `dm_user_id` also when a send to an author fails, with the exact error.

## 7. Report

Short; it lands in a log every run. A counts line, then one line per PR:

```
reviewed 2 · approved 1 · changes 1 · skipped 3
api-server#812   main  APPROVED  clean                                    comment 4411
web-app#97       main  CHANGES   major src/cart.ts:88 total ignores tax   comment 4412
web-app#95       dev   skip      head and comments unchanged
```

Above the table, and only if they happened: a correction to an earlier claim, a defect already
merged or reaching beyond the PR, a security item needing action outside the PR (never the secret
itself), or an author claim that did not hold. A quiet run reads as just the table.
