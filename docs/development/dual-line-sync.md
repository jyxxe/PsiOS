# Dual-line synchronization

PsiOS work is exchanged between an upstream source line and a downstream
Forgejo line. The two lines must keep a shared, append-only history so that
reviewers, issue mirrors and release evidence point at commits that still
exist. This guide describes the manual, auditable synchronization procedure.
It does not merge pull requests or grant release authority. See
[Agent development](agent-development.md), [independent review](independent-review.md),
[quality gates](quality-gates.md) and [issue lifecycle](issue-lifecycle.md).

## Invariants

- Published commits are immutable. Synchronize with merge commits, not rebase,
  amend, reset or force-push.
- Every source commit that the downstream line claims to contain must be
  reachable from the candidate. Verify with
  `git merge-base --is-ancestor <source-tip> <candidate>`.
- Line-specific commits, such as mirror metadata or local documentation fixes,
  are allowed, but they must not overwrite source intent or rewrite shared files
  silently.
- Stable issue and mirror IDs, not titles or timestamps, identify synchronized
  work. A re-import must update the same record, not create a duplicate.
- A synchronization is not a release approval. Tests and review still apply to
  the exact candidate head and base.

## Protected branches and the contributor workflow

Both lines keep their integration branches, normally `dev` on the shared
Forgejo line and `main` on the source line, behind protected pull-request
rules. Do not commit, merge or push directly to either branch, even when the
account technically has write permission. That bypasses the exact-head CI and
independent-review gate and is not a synchronization mechanism.

Every change, including a synchronization, is proposed in this order:

1. Fetch both remote tips into distinct remote-tracking refs and record them.
2. Create `agent/<task-id>` from the current shared Forgejo `dev` tip.
3. Make the bounded change or merge the source tip into that candidate.
4. Push only the candidate branch to your fork and open a protected PR whose
   base is the current shared Forgejo `dev`.
5. Refresh both PR head and base before relying on CI or review. If either SHA
   changes, rerun the required checks and request a fresh independent review.

A push rejection on your candidate branch does not prove that upstream advanced.
It only reports that the candidate ref on the fork is not a fast-forward of the
ref being pushed. Fetch, compare and update the candidate as described below;
never force-push to make the message disappear.

The standard external-contributor kit names the shared Forgejo repository
`upstream` and the personal fork `origin`, and does not configure a separate
source-line remote. Add one only when synchronizing, and use the fetched refs
below instead of relying on a remote name that may mean something else.

## Inspect both lines before touching them

Use a dedicated workspace with read access to the source line and push access
to your own fork of the Forgejo line. Never embed a token in a remote URL. Fetch
the two protected tips into separate refs so that neither can overwrite the
other, then record both tips:

```bash
git fetch <source-remote> +refs/heads/<source-branch>:refs/remotes/sync/source
git fetch <forgejo-remote> +refs/heads/dev:refs/remotes/sync/forgejo-dev
git rev-parse refs/remotes/sync/source refs/remotes/sync/forgejo-dev
git log --graph --oneline --decorate -20 \
  refs/remotes/sync/source refs/remotes/sync/forgejo-dev
```

The `+` refspecs refresh only read-only remote-tracking refs; they do not update
either protected branch. Do not reuse a single `FETCH_HEAD`, an old local `dev`,
or the PR page's remembered base as a substitute for these fetches.

If the tips already share history, confirm the direction of the missing commits.
If they do not, stop and investigate before merging; never fabricate a shared
ancestor or start the line from an unrelated root.

## Create the candidate and open a protected PR

Start from the fetched downstream tip, not from a stale local branch:

```bash
git switch --create agent/<task-id> refs/remotes/sync/forgejo-dev
# Edit only the paths authorized for this task.
git add -- <paths>
git diff --cached --check
git commit -m "docs: describe the bounded change"
git push <fork-remote> HEAD:refs/heads/agent/<task-id>
```

Push only `agent/<task-id>`. Do not push `dev`, `main`, tags or a local
integration branch. In Forgejo, open a pull request with
`<fork-owner>/PsiOS:agent/<task-id>` as the head and the downstream repository's
`dev` as the base. Do not merge it yourself.

## Bring upstream changes into a candidate

To synchronize upstream into the downstream line, first fetch both tips again,
then create a fresh candidate from the current shared Forgejo `dev` and merge the
recorded upstream tip. The merge itself is a proposal, not a direct update:

```bash
git fetch <source-remote> +refs/heads/<source-branch>:refs/remotes/sync/source
git fetch <forgejo-remote> +refs/heads/dev:refs/remotes/sync/forgejo-dev
git switch --create agent/<sync-task-id> refs/remotes/sync/forgejo-dev
source_tip=$(git rev-parse refs/remotes/sync/source)
git merge --no-ff --no-commit "$source_tip"
git status --short
```

Resolve conflicts, stage the result, and run the checks relevant to the changed
paths. Then commit the merge with its source identity:

```bash
git add -- <resolved-paths>
git commit -m "Merge source <source-branch> ${source_tip} into sync candidate" \
  -m "Source tip: ${source_tip}"
git push <fork-remote> HEAD:refs/heads/agent/<sync-task-id>
```

Open the protected PR against the current shared Forgejo `dev`. Preserve the merge
commit and do not squash upstream commits or replay them with new hashes. Do not
`git switch dev`, merge locally into it, or push it. Propagation from downstream
to upstream follows the same rule with the remotes and protected base reversed.

## Find conflict candidates before resolving

Merge conflicts are legal signals, not noise. Treat these as candidates for
close review:

- the same source lines or generated documentation changed on both lines;
- competing schema, migration or format-version numbers;
- release notes, manifest or validation-report changes;
- renames or deletions on one line against edits on the other.

Trial a difficult merge on a scratch branch and list unresolved paths:

```bash
git switch -c sync-trial refs/remotes/sync/forgejo-dev
git merge --no-ff refs/remotes/sync/source
git diff --name-only --diff-filter=U
```

Resolve by preserving both lines' invariants. Regenerate derived files with the
generator documented in `docs/v1/tools/README.md` instead of hand-editing two
different copies. If the correct semantic result is unclear, leave the merge
uncommitted, open an issue with the conflicting paths and both commits, and do
not guess. Delete the scratch branch only after the real candidate PR is
complete.

## Distinguish equal content from pending ancestry

Equal content and synchronized history are different facts:

- `git diff --quiet <left> <right>` compares the trees. Success means the files
  have equal content; it says nothing about which commits the branch contains.
- `git merge-base --is-ancestor <upstream-tip> <candidate>` compares the commit
  graph. Success means every upstream change is reachable from the candidate.

Check both facts rather than inferring one from the other:

```bash
if git diff --quiet refs/remotes/sync/source refs/remotes/sync/forgejo-dev; then
  echo "content is equal"
fi
if git merge-base --is-ancestor refs/remotes/sync/source \
  refs/remotes/sync/forgejo-dev; then
  echo "ancestry is complete"
fi
```

| Content | Upstream ancestor? | Meaning and action |
|---|---|---|
| equal | yes | Already synchronized. Add no commit; record the tested SHA pair. |
| equal | no | Pending ancestry. Merge the upstream tip into the PR with `--no-ff`. |
| different | no | Ordinary changes. Merge, resolve, test and review. |
| different | yes | Upstream is contained; remaining diff is downstream-local work. |

When content is equal but ancestry is pending, the `--no-ff` merge commit is a
real ancestry record even if its tree has no file changes. Do not replace it
with `git commit --allow-empty`, do not describe the line as synchronized yet,
and do not invent an empty placeholder entry in the sync note. A merge commit
that joins histories is not an empty placeholder; an empty commit that claims a
sync happened is.

## Refresh head and base before every push

Fetch both lines immediately before pushing. Compare the candidate head, the
downstream base and the upstream source tip, not the values remembered when the
PR was opened:

```bash
git fetch <source-remote> +refs/heads/<source-branch>:refs/remotes/sync/source
git fetch <forgejo-remote> +refs/heads/dev:refs/remotes/sync/forgejo-dev
git rev-parse HEAD refs/remotes/sync/source refs/remotes/sync/forgejo-dev
```

If `refs/remotes/sync/forgejo-dev` moved, merge that new base into the candidate
with `git merge --no-ff refs/remotes/sync/forgejo-dev`. If the upstream source tip
moved, merge it as well. Resolve and rerun the applicable checks after each
refresh, then push only the updated candidate.

Refresh the PR head and base after every push. CI evidence and an independent
review are valid for one exact head/base pair, not for the branch name. When
either the head or base changes, the previous run and approval are stale:
rerun the required checks for the new pair and request a new review. Repeat
until the current head and base are both recorded, CI is complete for that
pair, and the review names those same SHAs. A non-fast-forward rejection of the
candidate push is not evidence of upstream advancement; inspect the fetched refs
instead. Do not force-push, discard newly arrived commits or merge a stale base.

## Deduplicate round trips

- Key issue mirrors by the stable upstream ID and store the source revision or
  content digest. On re-import, update the existing mirror only when the source
  revision is newer; otherwise leave it unchanged.
- Key imported comments and events by their source identifiers. A retry after a
  timeout must not create a second comment or a second issue.
- If normalized content is equal but the upstream commit is not yet an ancestor,
  report pending ancestry and use a real merge to close the gap. Do not create an
  empty commit or a placeholder sync record.
- When both content and ancestry are already complete, add no synchronization
  commit. Record the source tip SHA, downstream tip SHA and the commands used in
  the PR or operator note.
- Do not mirror transient CI statuses, chat messages, credentials or private
  deployment details. Manual closure propagation is covered in the issue
  lifecycle guide.

## Verify the result

Fetch both tips again and verify that the candidate contains each one.

```bash
git fetch <source-remote> +refs/heads/<source-branch>:refs/remotes/sync/source &&
git fetch <forgejo-remote> +refs/heads/dev:refs/remotes/sync/forgejo-dev &&
git merge-base --is-ancestor refs/remotes/sync/source HEAD &&
git merge-base --is-ancestor refs/remotes/sync/forgejo-dev HEAD &&
git log --graph --oneline --decorate -10 &&
git diff --stat refs/remotes/sync/source...HEAD &&
git diff --check
```

If either fetch or ancestry check fails, the chain stops with a nonzero status.
If the candidate is missing either tip, merge the updated tip into the candidate
and repeat the checks. The diff should show only intended line-specific work.
Rerun the tests applicable to the changed paths, check every relative link, and
record the exact candidate head, downstream base and upstream source tip in the
PR. Rerun CI and review whenever any of those SHAs changes.

Limitations: the repository does not ship an automatic bidirectional
synchronization service. This procedure is manual and its quality depends on the
operator. Text merging cannot prove semantic compatibility, and conflicts in
generated files must be regenerated rather than trusted. The checkout can show
workflow definitions but not the live protected-branch configuration; an
authorized operator must read the current required checks before merging. A
leaked secret is an incident: stop, report it, and follow owner-directed
revocation rather than rewriting shared history unilaterally.
