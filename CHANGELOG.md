# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `comment: true` (`--comment`) posts the report as a comment on the pull request and updates it on later runs; a clean run only replaces an earlier report. Failing to comment, as on pull requests from forks, is a warning.
- On `merge_group` events, the action checks the commits a merge queue built on top of the group's base, before they land on main.
- In push mode, every earlier commit of the same push or group counts as recent, besides the `--window` commits before each one.
- Paths listed in `.clobbercheckignore`, read from the base side so a change cannot exempt itself (in push mode, from the commit before the first new one), and in `--ignore` (the action's `ignore` input) are left out, also from `--max-lines`.

## [0.1.0]

### Added

- A `clobbercheck` command and a composite GitHub Action that flag a change deleting lines which landed on the base branch after the change branched off it. For each removed line, `git blame -w` from the branch point to the merge base finds the commit that added it; lines are grouped by commit, with the pull request number from the commit's subject or the merge that brought it in, and when it landed.
- The branch point is found on the head's first-parent line, so a branch that merged main and dropped some of it is caught; when the oldest commit there merges a branch that is not on the base branch, as GitHub's test merge commit does, on that branch's.
- Reverts (`This reverts commit`, `Reverts owner/repo#123`, and `Revert "…"` subjects in messages that name no commit), an `Allow-Clobber:` trailer and the `CLOBBERCHECK_ALLOW` variable allow a deletion; allowed ones are still listed.
- Moved or re-indented lines, blank lines and lines of only punctuation are not counted. A line that a commit after the branch point only moved counts for the commit that wrote it; a line it copied counts as its own. Renames are followed; binary files count by the last commit that changed them; submodules and symlinks are skipped.
- Push mode (`--push`) checks each new commit on a branch against its first parent: merges against their branch's branch point, other commits and merges of rebased branches against the `--window` commits before them, leaving out lines by the commit's own author.
- Text, `--json` and `--markdown` output; with `--github`, annotations, step outputs (`result`, `lines`, `commits`) and a job summary, printed with workflow commands stopped.
- On `pull_request`, the action checks GitHub's merge commit against its first parent; on `push`, the pushed commits. It fetches the rest of a shallow clone's history, and the command refuses a shallow clone that does not reach the branch point.
- git only from absolute `PATH` entries, with argument lists and timeouts, unaffected by pathspec environment variables and blame's ignore-revs setting; refs are resolved with `--end-of-options`; `--max-lines` and `--max-commits` bound the work. Push mode stops at a force push. Exit codes: 0 clean, 1 deletions found, 2 errors, also for an unexpected crash.
