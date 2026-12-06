# Push safety for contributor PR branches

This checklist covers what `scripts/push_pr_fix.py` cannot check mechanically.
The wrapper is the only way to push to a contributor's PR branch; the items
below are the rules around it.

1. Push only through `scripts/push_pr_fix.py`. Run it first without `--go`, read
   the dry run (destination, lease, commit classes, guard result), then re-run
   the same command with `--go`.
2. Confirm `maintainerCanModify` is true for the PR:
   `gh pr view N --repo Skretzo/shortest-path --json maintainerCanModify`.
   With `--pr`, the wrapper refuses when it is false.
3. The push is pre-authorized by the maintainer for this PR in the current
   work. Never push on inference.
4. The maintainer merges. The assistant never merges, approves or closes a PR.
5. If upstream master or the PR's base moved since the PR was verified (the
   base moved), rebase, run `scripts/pr_gate.py` on the new tip and re-verify
   before reporting the PR again. Report every PR as final at a full SHA.
6. Inherited contributor commits that carry attribution trailers are listed,
   not blocked. Rewording them is the maintainer's call; `--allow-inherited SHA`
   is the per-commit override for an inherited or reworded commit, and is
   refused for a new commit.
7. No pushes from a local branch named master. Name the destination with an
   explicit `github.com` SSH URL, never https or a remote name. Never push
   to Skretzo/shortest-path with this tool, and never include a Gradle file
   or `version=` change in the diff.

There is no git hook; the wrapper is the guard.
