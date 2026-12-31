# GitHub comment delivery

`magoo pr <number>` uses `--post draft` by default. Completed PR reviews prepare
local findings and draft comments for open P0 and P1 findings. P2 findings stay
visible in the report and require explicit opt-in (`--include-p2`, `--finding`,
or selecting them in the browser) before they enter a GitHub review batch or
body-note fallback. Use `--post never` for a review with no delivery step, or
`--json` to return structured results. JSON mode defaults to no delivery.
An explicit `--post auto` sends the review and records the result under
`delivery`. Without a terminal, `--post walk` returns a preview and confirmation
command. Use `--post walk`
to review the comments interactively, or explicitly pass `--post auto` for
unattended delivery.

Use `magoo post last --finding F3 --markdown` to preview a held finding by ID.
You can also select it in the browser. Held findings remain unchecked by default.

## Preview and post a completed review

In `magoo ui`, choose **Edit comments** from a completed run or its report.
Write a **Main review comment** in Markdown and use **Preview Markdown** to
see how each draft renders. If you leave the main comment blank and post only
inline drafts, Magoo uses “See the inline review comments.” You can also skip all
drafts and send a main comment by itself. If you reload the same browser tab
while the workspace is running, reopen **Edit comments** to recover your text,
selections and review action. Confirmation always requires a fresh preview.

Magoo checks GitHub for matching discussions as you open the editor. If the
check fails or covers only part of the discussion, use **Retry check**.
You can still edit while it runs. The footer keeps the selection count and
review preview in reach. After delivery, the receipt shows the recorded
action, time and item count when available. Use **View PR on GitHub** to
inspect the posted review or **Start follow-up review** to check the latest
commit. A fresh tab starts with no drafts selected for a previously posted run.

### Ask about a draft

Select **Ask Magoo** on a finding to check a claim, ask about callers or request
a rewrite. Pick a suggested question or type your own. Enter sends the question.
Shift+Enter adds a line. The review's challenger reads the pinned snapshot,
current draft, recent answers for this finding and available matching thread
excerpts. Questions run only when you send them. The sidebar's general Ask Magoo
session stays separate.

**Use this wording** updates the draft. **Undo rewrite** restores the previous
text until you edit it again. Open **Evidence and reasoning** for code references.
If Magoo suggests changing the finding, expand that proposal and select
**Recheck and update report** to run the final check before changing the saved
report. Neither action posts a comment.

### Confirm delivery

Choose **Preview review** to check the destination, anchors, and text.
When a completed run has no open findings, the action defaults to **Approve**
and **Preview approval** prepares an approval with no inline comments.
Approvals include Magoo's review summary unless you clear **Include Magoo's
review summary**. The summary covers the verdict, bottom line, reviewed commit,
and the review stages that ran. Use **Preview summary** to read it before you
post. Any main review comment you write goes above the summary. Clear the box
and leave the main comment blank to post a bare approval.
**Post review to GitHub** sends the batch after rechecking the reviewed refs and
existing comments. Explicit selections can cover any number of findings.
The configured maximum sets each batch size. The final batch carries the
verdict. Magoo saves acknowledgements and checks GitHub after a lost
response so a retry can skip accepted comments. After GitHub accepts the review, the comment editor shows
the delivery time and a link to the pull request.

For a single draft, use **Preview comment** in the report or **Preview this
comment** in the editor. The preview includes your main comment and chosen
review action. If you select **Reply on this thread**, use **Preview reply**.
Requesting changes with replies alone requires a main review comment. You can
also explicitly choose **Comment** to send a reply without a review verdict.
Other drafts remain available for individual or batch delivery.

```bash
magoo post last --markdown
magoo post last --walk
```

`--markdown` formats the saved comments offline. To approve the exact live PR
payload from a script, run `magoo post last` in a non-interactive shell. It
checks the current PR and prints the preview and confirmation command. Run that
command with `--confirm <digest>` to submit the matching payload. The live
preview can omit comments already on the PR. Keep the same `--finding`,
`--include-p2`, and `--max-comments` values for preview and confirmation.
`magoo post last --auto` skips confirmation and still runs the delivery checks.
With `--event approve`, the review includes Magoo's summary by default. Pass
`--no-summary` to approve without it, or `--summary` to add it to a comment or
request-changes review. Use the same option for preview and confirmation.

`--walk` lets you keep or skip each draft, edit its body in `$EDITOR`, see the
finding evidence, or ask a focused read-only follow-up. You see the final
payload before approving it on an interactive terminal.

## Checks before submission

- Magoo submits kept comments in one GitHub review. `COMMENT` is the default
  action and the only action permitted for unattended `--auto` delivery. Users
  can explicitly select `Approve` (`--event approve`) or `Request changes`
  (`--event request-changes`) in the terminal or browser final preview; the
  chosen action is bound to the confirmation digest and recorded in `posts.jsonl`.
  Complete clean runs can be explicitly approved with zero inline comments.
- Inline anchors are checked against the pinned PR diff. Out-of-hunk findings
  become notes in the review body.
- Live base and head SHAs must match the reviewed PR. If the PR moved, run a
  follow-up review: `magoo pr <number> --prior <run>`, or **Follow-up review** in
  `magoo ui`, where the posting page detects the move and pauses posting. The
  follow-up reviews the current head and marks each earlier open finding
  resolved, with quoted evidence checked against both snapshots, or still open.
  To comment on the earlier review, use `magoo post last --summary-only`
  or select **Preview earlier commit summary**. The preview names both
  commits and sends one summary comment without a verdict or inline anchors.
  A run using a different comparison base can
  preview comments offline and requires a fresh review against the PR's own
  base for delivery.
- Equivalent discussion and inline comments are skipped. Submitted items carry
  the reviewed commit and submissions are recorded in `posts.jsonl`. Check
  GitHub before retrying an `unconfirmed` submission.

Resolving a GitHub PR and submitting a review require an authenticated `gh` CLI.
[Artifacts and exit codes](artifacts-and-exit-codes.md)
