# clobbercheck

[![CI](https://github.com/isumitjha/clobbercheck/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/clobbercheck/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A pull request can delete code that someone else merged after the pull request branched off, without anyone noticing. It usually happens when the branch merges main and a conflict is resolved by keeping the branch's side, which coding agents do readily: in an [October 2026 write-up](https://yage.ai/share/git-worktree-agent-merge-flush-en-20261029.md), an agent deleted a teammate's newly merged method while all 39 tests still passed. The tests pass, the deletion hides in a large diff, and "Require branches to be up to date" does not help, because a branch that has merged main is up to date. On [23 April 2026](https://www.githubstatus.com/incidents/zsg1lk7w13cf), GitHub's merge queue itself wrote squash commits that reverted earlier pull requests, on 2,092 pull requests over 4 hours 38 minutes.

`clobbercheck` is a command and a GitHub Action that asks `git blame`, for every line a change removes, which commit added it. Lines that landed on the base branch after the change branched off are reported, grouped by the commit and pull request they came from:

```console
$ clobbercheck origin/main feature
clobbercheck: feature (cc0b2e8fce97) against origin/main: branched off at 1a2b3c4d5e6f; checking 3 later commits of origin/main.
  Deletes 14 lines from 9f8e7d6c5b4a "feat: retry uploads (#123)", merged 2 days ago
    src/upload.py:40-51, 88-89

Deletes 14 lines that landed after the branch point, from 1 commit.
```

Reverts, moved code and deletions you mark as intended are not flagged. A push mode checks new commits on main the same way, which is how the merge queue's squash commits would have been caught.

## Usage

```yaml
name: clobbercheck

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read

jobs:
  clobbercheck:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: isumitjha/clobbercheck@<commit-sha> # v0.1.0
```

Replace `<commit-sha>` with the full commit SHA of the release you reviewed, as for any third-party action: a tag can be moved to other code, a commit cannot.

- On `pull_request`, it checks the merge commit GitHub makes for the pull request, which `actions/checkout` checks out, against its first parent: exactly what merging would do to the base branch.
- On `push`, it checks each new commit, as [push mode](#push-mode) describes. It cannot stop the push, but it fails right away instead of hours later.
- On `merge_group`, it checks the commits a merge queue built on top of the group's base the same way, before main moves; see [Merge queues](#merge-queues).
- For other events, set `base` and `head`.

`git blame` needs the history back to the branch point. `fetch-depth: 0` fetches all of it. With a shallow checkout, the action fetches the rest of the checked-out commit's history itself; for a private repository that needs the checkout's credentials, so either keep `fetch-depth: 0` or leave `persist-credentials` at its default.

The action runs its script with Python 3.13 or later from `PATH` or from the runner's tool cache, which has it on GitHub-hosted runners; it installs nothing and leaves the job's Python and `PATH` as they are. On a self-hosted runner without one, put it in the tool cache first, for example with `actions/setup-python` and `update-environment: false`.

To let maintainers wave a deletion through with a label, pass `allow`, and run the workflow again when labels change:

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, labeled, unlabeled]
...
      - uses: isumitjha/clobbercheck@<commit-sha> # v0.1.0
        with:
          allow: ${{ contains(github.event.pull_request.labels.*.name, 'clobber-ok') && 'all' || '' }}
```

### Inputs

| Input | Default | Meaning |
| ----- | ------- | ------- |
| `base` | see above | Branch or commit to compare with |
| `head` | see above | The change |
| `window` | `10` | On push and merge_group, for a new commit that is not a merge, how many commits before it count as after its branch point, besides the earlier new ones |
| `allow` | none | Commits (`abc1234`), pull requests (`#123`) or `all` whose deleted lines are allowed, separated by spaces or commas |
| `ignore` | none | Glob patterns of paths to leave out, one per line, besides those in [`.clobbercheckignore`](#leaving-out-generated-files) |
| `max-lines` | `100000` | A change that adds and removes more lines is not checked, and the step fails |
| `max-commits` | `100` | On push and merge_group, more new commits are not checked, and the step fails |
| `comment` | `false` | On `pull_request`, `true` posts the report as a comment on the pull request, as [below](#pull-request-comment) |
| `token` | `github.token` | Token for the comment; only used when `comment` is `true` |

### Outputs

| Output | Meaning |
| ------ | ------- |
| `result` | `clean` or `clobbered` |
| `lines` | Number of deleted lines that landed after the branch point, leaving out allowed ones |
| `commits` | Number of commits those lines came from |

The report is also added to the job summary, and the deletions from each commit appear as an annotation on each file they touch, where the first one happens in the change.

### Merge queues

A merge queue builds the queued pull requests on a temporary branch and runs the required checks there before it moves main. Add `merge_group` to the triggers and make the job a required check, so that a group whose commits delete earlier work is held back instead of landing:

```yaml
on:
  pull_request:
  merge_group:
  push:
    branches: [main]
```

### Pull request comment

With `comment: true`, a run that finds deletions also posts the report as a comment on the pull request, where reviewers see it. Later runs update that comment instead of adding another, and a clean run replaces an earlier report but posts nothing new. The job needs permission to comment:

```yaml
permissions:
  contents: read
  pull-requests: write
...
      - uses: isumitjha/clobbercheck@<commit-sha> # v0.1.0
        with:
          comment: true
```

On `pull_request`, a pull request from a fork gets a read-only token, so no comment can be posted there. That, and any other failure to comment, is a warning; the check's result stays the same. The comment is found again by a marker at its start, and only among comments posted by an app such as GitHub Actions, so a comment that copies the marker is left alone.

## How it works

1. **Branch point.** `clobbercheck` follows the head's first parents until it reaches a commit of the base branch: that is where the change branched off. If the oldest commit on the way merges a branch that is not on the base branch, as GitHub's test merge commit merges the pull request, it follows that branch instead. The commits of the base branch between the branch point and the merge base are the ones whose lines the change could delete: for a pull request's own head, those it has merged in since it branched off; for GitHub's merge commit, all of them. If there are none, nothing else runs.
2. **Removed lines.** From the diff between the merge base and the head, with renames followed, it takes the lines removed from files that changed on the base branch since the branch point. It leaves out blank lines, lines of only punctuation such as `}`, and lines the change adds again anywhere, ignoring whitespace: code that was moved or re-indented is not deleted. Submodules and symlinks are skipped.
3. **Blame.** `git blame -w <branch point>..<merge base>` gives each of those lines the commit that added it, following renames and ignoring whitespace changes. Lines older than the branch point stop at the boundary and are dropped. A line that commit moved rather than wrote, because it removed the same line somewhere else, is blamed again following the move, and counts for the commit that wrote it, if that is after the branch point. A line it copied from older code counts as its own, since deleting the copy undoes its change. For a binary file the change modifies or deletes, the newest commit after the branch point that changed it counts.
4. **Grouping.** Lines are grouped by commit. The pull request number comes from `(#123)` at the end of the commit's subject, as squash and rebase merges write it, or from the `Merge pull request #123` commit that brought it to the base branch; the time is when it got there.

Changing a line that landed after the branch point counts as deleting it: the base branch loses that version.

### Push mode

`clobbercheck --push BEFORE AFTER` checks each commit on `AFTER`'s first-parent line after `BEFORE` against its first parent:

- A merge commit records where its branch started, so it is checked like a pull request: lines from the base branch's commits after that branch point that the merge drops are flagged. This catches a stale branch merged with the wrong resolution. A branch rebased onto main before the merge starts at the merge's first parent, so for it the window below applies instead.
- A squash or rebase commit keeps no record of where its pull request branched off. The `window` commits before it (default 10), and every earlier commit of the same push or merge queue group, count as after its branch point, so a commit that deletes lines one of them added is flagged. That is what the merge queue incident looked like. Lines by the commit's own author are left out here, so the commits of a pull request merged with "Rebase and merge", or a follow-up to one's own recent change, are not flagged; a follow-up that edits someone else's line from a very recent commit is.

Without `BEFORE`, or with the 40 zeros GitHub sends for a new branch, only `AFTER` is checked. If `BEFORE` is not an earlier commit of `AFTER`, a force push rewrote the history, and the check stops with exit code 2.

### Allowing a deletion

A deletion is allowed, still listed but not failing the check, when:

- one of the change's own commits reverts the commit, or the merge that brought it in: `This reverts commit <sha>` in its message, as `git revert` writes it; `Reverts owner/repo#123`, as GitHub's revert button writes it; or, only in a message that names no commit, such as a squashed revert, a subject `Revert "<subject of that commit>"`, also with ` (#130)` after it;
- one of the change's own commits has an `Allow-Clobber:` trailer with commits or pull requests, separated by spaces or commas, for example `Allow-Clobber: #123 abc1234`. Words after them are an explanation, as in `Allow-Clobber: #123 (replaced by the new parser)`. `Allow-Clobber: all` allows everything, but only on its own;
- the environment variable `CLOBBERCHECK_ALLOW` (the action's `allow` input) lists it the same way.

The change's own commits are those of the head that the base does not have.

### Leaving out generated files

Paths listed in `.clobbercheckignore` at the top of the repository are not checked. Each line is a glob pattern relative to the top, as git matches pathspecs: `*` stays within a folder and `**/` matches any number of folders. A plain folder name such as `vendor` covers everything in it; a pattern with wildcards needs `/**` at the end for that. Blank lines and lines starting with `#` are skipped.

```gitignore
# regenerated after every merge
**/*.lock
**/__snapshots__/**
vendor
```

The file is read from the base side, never from the change itself: from the base branch for a pull request, and in push mode and on `merge_group` from the commit before the first new one. So neither a pull request nor an earlier commit of the same push or group can exempt deletions by editing it. Left-out paths do not count toward `max-lines` either. `--ignore` and the action's `ignore` input add patterns for one run.

A lockfile is worth keeping in the check where you can: a pull request that regenerates it after merging main can quietly undo a dependency update, such as a security fix, merged in the meantime.

### Exit codes

| Exit code | Meaning |
| --------- | ------- |
| 0 | No line that landed after the branch point is deleted, or every such deletion is allowed |
| 1 | Some are deleted |
| 2 | Invalid options, a git error, a shallow clone that does not reach the branch point, a change larger than `--max-lines`, or in push mode a force push or more than `--max-commits` new commits |

The action's step fails for anything but 0.

## Limits

- After a rebase, git keeps no record of where a branch started, so lines dropped while resolving conflicts look like the change's own edits. Push mode still sees the squash or rebase commit once it lands, within `window`.
- It looks at lines a change removes. A change that only brings back lines another commit deleted is not flagged, unless it also removes lines that commit added.
- Moved lines are matched by their text, anywhere in the change. A deleted line that the change happens to add elsewhere, such as `return None`, is not counted.
- Generated files count like any other file unless they are [left out](#leaving-out-generated-files).
- In push mode, `window` is a guess at how far back a squash commit's pull request branched off.
- The change's own commit messages can allow its deletions. A maintainer sees them in review, and allowed deletions are still listed and annotated, but the check cannot stop a change that sets out to fool it.

## Security

- `clobbercheck` only reads the repository: it runs git's read commands and never runs code from the repository. It needs `contents: read` and no secrets. The action's only network access is the fetch of a shallow clone's history and, with `comment: true`, the GitHub API.
- The token reaches the script only when `comment` is `true`, is sent only to `GITHUB_API_URL` and not on through a redirect, and is never printed. Comments escape file names and subjects like the job summary, so they cannot add links, mentions or HTML.
- Inputs reach the action's script only through environment variables. `BASE` and `HEAD` are passed after `--` and resolved with `--end-of-options`, so a ref such as `--output=x` cannot be read as an option.
- git is run only from absolute `PATH` entries, with a timeout, without external diff or textconv programs, and without the environment variables and settings that would change how it reads paths, shapes diffs or dates lines.
- File names and commit subjects are printed with control characters escaped, and escaped again inside GitHub annotations and Markdown. In the action, the report is printed with workflow commands stopped, so a subject such as `::error::…` or `##[add-mask]…` cannot add annotations, masks or other commands.

## Running locally

```sh
uv tool install git+https://github.com/isumitjha/clobbercheck
git fetch origin
clobbercheck                         # HEAD against origin/main
clobbercheck origin/main feature     # another branch
clobbercheck --push HEAD~5           # the last 5 commits of the current branch, as push mode
```

`--json` prints the result as JSON and `--markdown` as Markdown. `--comment` posts the report on the pull request in a `pull_request` workflow, using `GITHUB_TOKEN`. `clobbercheck --help` lists the other options.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

Tests build throwaway repositories with the real `git`, isolated from your git config, and run the action's script against shallow clones of them, so they run offline. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
