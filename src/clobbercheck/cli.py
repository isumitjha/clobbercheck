"""Flag changes that delete code which landed on the base branch after they branched off it.

For each line a change removes, `git blame` on the base side finds the commit that added it. Lines
from commits that reached the base branch after the change's branch point are reported, grouped by
commit, unless the change reverts or allows that commit, or adds the same line somewhere else.
"""

import argparse
import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from argparse import Namespace
from collections.abc import Generator, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TextIO

GIT_TIMEOUT = 300
DEFAULT_BASE = "origin/main"
NO_COMMIT = re.compile(r"0{40}|0{64}")  # GitHub's `before` for a push that creates a branch
REGULAR_FILE = ("100644", "100755")
# --inter-hunk-context=0: diff.interHunkContext would join hunks with unchanged lines between.
DIFF = (
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--find-renames",
    "--inter-hunk-context=0",
)
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BINARY = re.compile(r"^(?:Binary files |GIT binary patch)", re.MULTILINE)
BLAME = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64}) \d+ (\d+)(?: \d+)?")
STAT = re.compile(r"(\d+) (?:insertion|deletion)")
PR_IN_SUBJECT = re.compile(r"\(#(\d+)\)$")
PR_MERGE = re.compile(r"Merge pull request #(\d+) ")
REVERTED_COMMIT = re.compile(r"\bThis reverts commit ([0-9a-f]{7,64})\b")
REVERTED_SUBJECT = re.compile(r'Revert "(.+)"(?: \(#\d+\))?')
REVERTED_PR = re.compile(r"^Reverts (?:[\w.-]+/[\w.-]+)?#(\d+)\b", re.MULTILINE)
ALLOW_TRAILER = re.compile(r"^Allow-Clobber:[ \t]*(.*)$", re.MULTILINE | re.IGNORECASE)
ALLOW_ENV = "CLOBBERCHECK_ALLOW"
# Would change how git reads the pathspecs given to it, or the context of a diff, even with -U0.
GIT_ENV_LEFT_OUT = {
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
    "GIT_DIFF_OPTS",
}
IGNORE_FILE = ".clobbercheckignore"
MARKER = "<!-- clobbercheck -->"  # starts the comment, so that later runs find and update it
API_TIMEOUT = 30
COMMENT_LIMIT = 60_000  # GitHub takes up to 65,536 characters
SHALLOW = (
    "the clone is shallow and its history does not reach back to the branch point; fetch the "
    "rest (git fetch --unshallow, or fetch-depth: 0 on actions/checkout)"
)


class Failure(Exception):
    """Stops the check with exit status 2."""


@dataclass(frozen=True)
class Entry:
    """A file in `git diff --raw`."""

    status: str  # A, D, M, R or T
    old: str  # the path on the old side
    path: str  # the path on the new side
    old_mode: str


@dataclass(frozen=True)
class Line:
    path: str  # on the old side
    line: int  # on the old side
    new_path: str  # on the new side; empty when the change deletes the file
    new_line: int  # where the new side lost it, for annotations
    key: str = ""  # the text, as `key` gives it


@dataclass
class Origin:
    """A commit that landed on the base branch after the branch point, and what the change
    deletes of it."""

    commit: str
    subject: str = ""
    landed: str = ""  # the commit that brought it onto the base branch: itself, or a merge
    landed_subject: str = ""
    landed_at: int = 0
    pr: int | None = None
    lines: list[Line] = field(default_factory=list)
    binary: list[Line] = field(default_factory=list)  # binary files it changed
    allowed: str = ""  # why the deletion is allowed, if it is


@dataclass
class Check:
    """One change: a pull request, or a single new commit in push mode."""

    head: str
    base: str  # where lines are blamed: the merge base, or the commit's first parent
    branch_point: str | None  # None: the whole history counts as recent
    landed: int  # commits on the base side's first-parent line after the branch point
    subject: str = ""  # push mode: the commit's subject
    origins: list[Origin] = field(default_factory=list)


@dataclass
class Allowances:
    commits: dict[str, str] = field(default_factory=dict)  # commit or prefix -> reason
    subjects: dict[str, str] = field(default_factory=dict)  # reverted subject -> reason
    prs: dict[int, str] = field(default_factory=dict)
    everything: str = ""

    def add(self, token: str, reason: str) -> bool:
        if token.lower() == "all":
            self.everything = self.everything or reason
        elif re.fullmatch(r"#\d+", token):
            self.prs.setdefault(int(token[1:]), reason)
        elif re.fullmatch(r"[0-9a-fA-F]{7,64}", token):
            self.commits.setdefault(token.lower(), reason)
        else:
            return False
        return True

    def reason(self, origin: Origin) -> str:
        if self.everything:
            return self.everything
        for prefix, reason in self.commits.items():
            if origin.commit.startswith(prefix) or origin.landed.startswith(prefix):
                return reason
        for subject in (origin.subject, origin.landed_subject):
            if subject in self.subjects:
                return self.subjects[subject]
        return self.prs.get(origin.pr, "") if origin.pr else ""


def display(text: str) -> str:
    """`text` with control and other non-printable characters escaped, so a file name or a commit
    subject cannot start a new line in the log or send escape sequences."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def escape(text: str, prop: bool = False) -> str:
    """Escape a value for a GitHub workflow command (a property, if `prop`)."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def markdown(text: str) -> str:
    """`text` as plain text in Markdown, also in a table cell: every ASCII punctuation character
    is escaped, so a file name or subject cannot add links, HTML or table columns."""
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", display(text))


def annotate(level: str, message: str, path: str = "", line: int = 0) -> None:
    where = f"file={escape(display(path), True)}," if path else ""
    where += f"line={line}," if path and line else ""
    print(f"::{level} {where}title=clobbercheck::{escape(display(message))}")


@contextlib.contextmanager
def verbatim(github: bool, file: TextIO) -> Generator[None]:
    """In GitHub mode, stop the runner from reading lines printed in the block to `file` as
    workflow commands: `::cmd::` at the start of a line, or `##[cmd]` anywhere in it, could come
    from a file name or a commit subject."""
    if not github:
        yield
        return
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}", file=file, flush=True)
    try:
        yield
    finally:
        print(f"::{token}::", file=file, flush=True)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
    # Only absolute PATH entries: a relative one such as "." would run a `git` from the
    # repository being checked.
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    executable = shutil.which("git", path=os.pathsep.join(filter(os.path.isabs, entries)))
    if not executable:
        raise Failure("git was not found on PATH")
    try:
        result = subprocess.run(
            [executable, "-C", str(repo), *args],
            env={name: value for name, value in os.environ.items() if name not in GIT_ENV_LEFT_OUT},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failure(f"could not run git: {exc}") from exc
    if result.returncode not in ok:
        message = result.stderr.decode(errors="replace").strip()
        raise Failure(message or f"git exited with {result.returncode}")
    return result


def text(repo: Path, *args: str) -> str:
    return git(repo, *args).stdout.decode(errors="replace")


def resolve(repo: Path, ref: str) -> str:
    """The commit `ref` names, or "" if there is none."""
    found = git(
        repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", ok=(0, 1)
    )
    return found.stdout.decode().strip()


def commit(repo: Path, ref: str) -> str:
    if sha := resolve(repo, ref):
        return sha
    raise Failure(f"{ref} is not a commit here (in a shallow clone, fetch more history)")


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return not git(repo, "merge-base", "--is-ancestor", older, newer, ok=(0, 1)).returncode


def branch_point(repo: Path, base: str, tip: str) -> str | None:
    """Where `tip` branched off `base`'s history: the first commit on its first-parent line that
    is part of that history. When the oldest commit before it merges a branch that is not, as
    GitHub's test merge commit merges the pull request, where that branch did. None if the two
    histories never meet."""
    rows = [
        row.split()
        for row in text(
            repo, "rev-list", "--first-parent", "--parents", tip, f"^{base}"
        ).splitlines()
    ]
    if not rows:
        return tip
    _, *parents = rows[-1]
    if len(parents) > 1 and not is_ancestor(repo, parents[1], base):
        return branch_point(repo, base, parents[1])
    return parents[0] if parents else None


def window_start(repo: Path, parent: str, window: int) -> str | None:
    """The commit `window` steps down the first-parent line from `parent`; None if the history is
    shorter."""
    chain = text(repo, "rev-list", "--first-parent", f"--max-count={window + 1}", parent).split()
    return chain[window] if len(chain) > window else None


def require_history(repo: Path, shallow: list[str], fork: str | None, tips: Iterable[str]) -> None:
    """In a shallow clone, refuse unless the history of `tips` is complete down to `fork`: blame
    would give lines older than the cut to the commit at the cut."""
    if not shallow:
        return
    if fork is None:
        raise Failure(SHALLOW)
    for cut in shallow:
        if not is_ancestor(repo, cut, fork) and any(is_ancestor(repo, cut, tip) for tip in tips):
            raise Failure(SHALLOW)


def shallow_commits(repo: Path) -> list[str]:
    if text(repo, "rev-parse", "--is-shallow-repository").strip() != "true":
        return []
    path = repo / os.fsdecode(git(repo, "rev-parse", "--git-path", "shallow").stdout).strip()
    try:
        return path.read_text().split()
    except OSError as exc:
        raise Failure(f"cannot read the list of shallow commits: {exc}") from exc


def first_parents(repo: Path, tip: str, fork: str | None) -> list[str]:
    """Commits on `tip`'s first-parent line after `fork`, newest first."""
    return text(repo, "rev-list", "--first-parent", tip, *([f"^{fork}"] if fork else [])).split()


def changed(repo: Path, old: str, new: str, excludes: list[str]) -> list[Entry]:
    raw = git(repo, "diff", "--raw", "-z", "--no-abbrev", *DIFF, old, new, *excludes).stdout
    # Records are ":oldmode newmode oldblob newblob status", then one path, or two for a rename,
    # each ending with NUL. Names are bytes; fsdecode keeps them exact.
    fields = iter(os.fsdecode(raw).split("\0"))
    entries = []
    for meta in fields:
        if meta:
            old_mode, _, _, _, status = meta.removeprefix(":").split()
            before = next(fields)
            after = next(fields) if status[0] in "RC" else before
            entries.append(Entry(status[0], before, after, old_mode))
    return entries


def ignored(repo: Path, base: str, extra: list[str]) -> list[str]:
    """Pathspecs that leave out the paths to ignore: those in the ignore file as `base`, the
    commit before the change, has it, so that a change cannot exempt itself, then `extra`. Blank
    lines and lines starting with # are skipped."""
    listing = (
        os.fsdecode(git(repo, "ls-tree", "-z", base, "--", IGNORE_FILE).stdout) if base else ""
    )
    content = ""
    if listing:
        mode, _, blob = listing.partition("\t")[0].split()
        if mode in REGULAR_FILE:
            content = text(repo, "cat-file", "blob", blob)
    lines = [line.strip() for value in [content, *extra] for line in value.splitlines()]
    patterns = [f":(exclude,glob){line}" for line in lines if line and not line.startswith("#")]
    return ["--", *patterns] if patterns else []


def names(repo: Path, old: str, new: str) -> set[str]:
    raw = git(repo, "diff", "--name-only", "-z", "--no-renames", old, new).stdout
    return {name for name in os.fsdecode(raw).split("\0") if name}


def patch(repo: Path, old: str, new: str, *paths: str) -> str:
    specs = [f":(literal){path}" for path in dict.fromkeys(paths)]
    found = git(repo, "diff", "-U0", *DIFF, old, new, "--", *specs)
    return found.stdout.decode(errors="replace")


def hunk_lines(diff: str) -> Iterator[tuple[str, int, int, str]]:
    """("-" or "+", old line, new line, text) for each line a patch made with -U0 removes or adds.
    For a removed line, the new line is where the new version lost it."""
    old_left = new_left = old = new = 0
    for row in diff.split("\n"):
        if old_left or new_left:
            # Counting a hunk's lines, so that a removed "-- a/x" is never read as a header.
            if row.startswith("-") and old_left:
                old_left -= 1
                yield "-", old, max(new, 1), row[1:]
                old += 1
            elif row.startswith("+") and new_left:
                new_left -= 1
                yield "+", 0, new, row[1:]
                new += 1
        elif hunk := HUNK.match(row):
            old, old_left = int(hunk[1]), int(hunk[2] or "1")
            new, new_left = int(hunk[3]), int(hunk[4] or "1")


def key(line: str) -> str:
    return "".join(line.split())


def meaningful(line: str) -> bool:
    """Blank lines and lines of only punctuation, such as `}`, are not counted."""
    return any(char.isalnum() for char in line)


def spans(numbers: list[int]) -> list[tuple[int, int]]:
    found: list[tuple[int, int]] = []
    for number in sorted(numbers):
        if found and number == found[-1][1] + 1:
            found[-1] = (found[-1][0], number)
        else:
            found.append((number, number))
    return found


def blame(
    repo: Path, fork: str | None, base: str, path: str, lines: list[int], follow: bool = False
) -> dict[int, str]:
    """The commit that added each of `lines` of `path` at `base`, for the lines added after
    `fork`. Older lines are given to a boundary commit, and left out. Renames are followed and
    whitespace changes ignored. With `follow`, lines moved or copied within and between files are
    followed too; only for lines known to be moved, since a copy is new code."""
    ranges = [f"-L{start},{end}" for start, end in spans(lines)]
    revision = [f"{fork}..{base}"] if fork else ["--root", base]
    out = git(
        repo,
        "blame",
        "--porcelain",
        "--no-textconv",
        "--no-ignore-revs-file",
        "-w",
        # Any length: these lines are known to have been moved, so the source is wanted even
        # for a line too short for blame's defaults.
        *(["-M1", "-C1"] if follow else []),
        *ranges,
        *revision,
        "--",
        path,
    ).stdout
    commits, boundary, current = {}, set(), ""
    for row in out.split(b"\n"):
        if row.startswith(b"\t"):
            continue
        if header := BLAME.fullmatch(row.decode(errors="replace")):
            current = header[1]
            commits[int(header[2])] = current
        elif row == b"boundary":
            boundary.add(current)
    return {line: sha for line, sha in commits.items() if sha not in boundary}


def moved_away(repo: Path, shas: Iterable[str]) -> dict[str, set[str]]:
    """The lines each commit removed, as `key` gives them: a line it added with the same text was
    moved there, not written. A merge is compared with its first parent."""
    out = text(
        repo,
        "log",
        "--no-show-signature",
        "--no-walk=unsorted",
        "--format=%x00%H",
        "-p",
        "-U0",
        *DIFF,
        "--diff-merges=first-parent",
        *shas,
    )
    found = {}
    for record in out.split("\0")[1:]:
        sha, _, diff = record.partition("\n")
        found[sha] = {key(row) for sign, _, _, row in hunk_lines(diff) if sign == "-"}
    return found


def last_change(repo: Path, fork: str | None, base: str, path: str) -> str:
    """The newest commit after `fork` that changed `path`, if any."""
    exclude = [f"^{fork}"] if fork else []
    return text(
        repo, "rev-list", "--max-count=1", base, *exclude, "--", f":(literal){path}"
    ).strip()


def landing(repo: Path, sha: str, base: str, landed: set[str]) -> str:
    """The commit on `base`'s first-parent line that brought `sha` there: itself, or a merge."""
    if sha in landed:
        return sha
    path = text(repo, "rev-list", "--first-parent", "--ancestry-path", base, f"^{sha}").split()
    return path[-1] if path else sha


def details(repo: Path, shas: Iterable[str]) -> dict[str, tuple[int, str, str]]:
    """Committer time, author email and subject of each commit."""
    out = text(
        repo,
        "log",
        "--no-show-signature",
        "--no-walk=unsorted",
        "--format=%H%x00%ct%x00%ae%x00%s",
        *dict.fromkeys(shas),
    )
    found = {}
    for row in filter(None, out.split("\n")):  # splitlines would also split a subject
        sha, when, email, subject = row.split("\0", 3)
        found[sha] = (int(when), email.lower(), subject)
    return found


def pr_number(subject: str) -> int | None:
    found = PR_IN_SUBJECT.search(subject) or PR_MERGE.match(subject)
    return int(found[1]) if found else None


def allowances(repo: Path, tip: str, base: str) -> Allowances:
    """What the change's own commits revert or allow, and what CLOBBERCHECK_ALLOW allows."""
    allowed = Allowances()
    for token in re.split(r"[\s,]+", os.environ.get(ALLOW_ENV, "").strip()):
        if token and not allowed.add(token, f"allowed by {ALLOW_ENV}"):
            raise Failure(f"{ALLOW_ENV}: {token!r} is not a commit, a #number or all")
    out = text(
        repo,
        "log",
        "--no-show-signature",
        "-z",
        "--format=%H%n%B",
        "--max-count=1000",
        tip,
        f"^{base}",
    )
    for record in filter(None, out.split("\0")):
        sha, _, message = record.partition("\n")
        reverted = f"reverted in {sha[:12]}"
        commits = REVERTED_COMMIT.findall(message)
        for reverts in commits:
            allowed.commits.setdefault(reverts, reverted)
        # A subject is only a fallback, as for a squashed revert: subjects such as "Update
        # README.md" repeat, while the commit named by `git revert` does not.
        if not commits and (
            found := REVERTED_SUBJECT.fullmatch(message.partition("\n")[0].strip())
        ):
            allowed.subjects.setdefault(found[1], reverted)
        for found in REVERTED_PR.finditer(message):
            allowed.prs.setdefault(int(found[1]), reverted)
        for found in ALLOW_TRAILER.finditer(message):
            tokens = re.split(r"[\s,]+", found[1].strip())
            if [token.lower() for token in tokens] == ["all"]:
                allowed.add("all", f"allowed in {sha[:12]}")
                continue
            # Commits and numbers up to the first other word: the rest is an explanation.
            for token in tokens:
                if token.lower() == "all" or not allowed.add(token, f"allowed in {sha[:12]}"):
                    break
    return allowed


def examine(
    repo: Path,
    old: str,
    new: str,
    fork: str | None,
    own: str,
    args: Namespace,
    excludes: list[str],
    author: str = "",
) -> Check:
    """The lines that `new` removes from `old` and that landed on `old`'s side after `fork`,
    grouped by the commit that added them, leaving out commits by `author`. The change's own
    commits are those of `new` that `own` does not have."""
    landed = [] if fork == old else first_parents(repo, old, fork)
    check = Check(new, old, fork, len(landed))
    if not landed:
        return check
    # Only files that changed since the branch point can hold lines from after it.
    recent = names(repo, fork, old) if fork else None
    entries = [
        entry
        for entry in changed(repo, old, new, excludes)
        if entry.old_mode in REGULAR_FILE and (recent is None or entry.old in recent)
    ]
    if not entries:
        return check
    stat = text(repo, "diff", "--shortstat", *DIFF, old, new, *excludes)
    if (size := sum(map(int, STAT.findall(stat)))) > args.max_lines:
        raise Failure(
            f"{new[:12]} adds and removes {size} lines, more than --max-lines {args.max_lines}"
        )
    # A removed line that the change adds again, anywhere, was moved or reformatted.
    whole = text(repo, "diff", "-U0", *DIFF, old, new, *excludes)
    moved = {key(row) for sign, _, _, row in hunk_lines(whole) if sign == "+"}
    origins: dict[str, Origin] = {}
    for entry in entries:
        new_path = "" if entry.status == "D" else entry.path
        diff = patch(repo, old, new, entry.old, entry.path)
        if BINARY.search(diff):
            if sha := last_change(repo, fork, old, entry.old):
                origins.setdefault(sha, Origin(sha)).binary.append(Line(entry.old, 0, new_path, 0))
            continue
        removed = {
            line: (where, key(row))
            for sign, line, where, row in hunk_lines(diff)
            if sign == "-" and meaningful(row) and key(row) not in moved
        }
        if removed:
            for line, sha in blame(repo, fork, old, entry.old, list(removed)).items():
                where, keyed = removed[line]
                origin = origins.setdefault(sha, Origin(sha))
                origin.lines.append(Line(entry.old, line, new_path, where, keyed))
    blamed = [sha for sha, origin in origins.items() if origin.lines]
    away = moved_away(repo, blamed) if blamed else {}
    # A line its commit only moved is as old as the line it moved: blame those again, following
    # moves, and drop the ones that lead to the boundary.
    relocated: dict[str, list[Line]] = {}
    for sha, origin in list(origins.items()):
        for line in origin.lines:
            if line.key in away.get(sha, ()):
                relocated.setdefault(line.path, []).append(line)
        origin.lines = [line for line in origin.lines if line.key not in away.get(sha, ())]
        if not origin.lines and not origin.binary:
            del origins[sha]
    for path, lines in relocated.items():
        at = {line.line: line for line in lines}
        for number, sha in blame(repo, fork, old, path, list(at), follow=True).items():
            if at[number].key not in away.get(sha, ()):
                origins.setdefault(sha, Origin(sha)).lines.append(at[number])
    if not origins:
        return check
    on_line = set(landed)
    for origin in origins.values():
        origin.landed = landing(repo, origin.commit, old, on_line)
    info = details(
        repo, [sha for origin in origins.values() for sha in (origin.commit, origin.landed)]
    )
    if author:
        origins = {sha: origin for sha, origin in origins.items() if info[sha][1] != author}
        if not origins:
            return check
    allowed = allowances(repo, new, own)
    for origin in origins.values():
        origin.subject = info[origin.commit][2]
        origin.landed_at, _, origin.landed_subject = info[origin.landed]
        origin.pr = pr_number(origin.subject) or pr_number(origin.landed_subject)
        origin.allowed = allowed.reason(origin)
    check.origins = sorted(origins.values(), key=lambda origin: (-origin.landed_at, origin.commit))
    return check


def pull_request(repo: Path, args: Namespace, shallow: list[str]) -> Check:
    base = commit(repo, args.base or DEFAULT_BASE)
    head = commit(repo, args.head)
    merge_base = git(repo, "merge-base", base, head, ok=(0, 1)).stdout.decode().strip()
    fork = branch_point(repo, base, head) if merge_base else None
    if not merge_base or not fork:
        hint = SHALLOW if shallow else "they have no common history"
        raise Failure(f"cannot find where {args.head} branched off {args.base}: {hint}")
    require_history(repo, shallow, fork, (base, head))
    return examine(repo, merge_base, head, fork, base, args, ignored(repo, base, args.ignore))


def push(repo: Path, args: Namespace, shallow: list[str]) -> list[Check]:
    head = commit(repo, args.head)
    start = ""
    if args.base and not NO_COMMIT.fullmatch(args.base):
        start = resolve(repo, args.base)
        if not start or not is_ancestor(repo, start, head):
            raise Failure(
                f"{args.base} is not an earlier commit of {args.head}: a force push rewrote the "
                "history, which cannot be checked commit by commit (in a shallow clone, the "
                "commit may only be missing; fetch more history)"
            )
    since = [f"^{start}"] if start else ["--max-count=1"]
    out = text(repo, "rev-list", "--first-parent", "--parents", head, *since)
    rows = [row.split() for row in out.splitlines()]
    if len(rows) > args.max_commits:
        raise Failure(f"{len(rows)} new commits, more than --max-commits {args.max_commits}")
    info = details(repo, [row[0] for row in rows])
    # Read once, from the commit before the first new one: an earlier commit of the same push
    # must not exempt a later one.
    oldest = rows[-1] if rows else []
    excludes = ignored(repo, start or (oldest[1] if len(oldest) > 1 else ""), args.ignore)
    checks = []
    for sha, *parents in reversed(rows):
        if not parents:
            continue  # a root commit deletes nothing
        # A merge records where its branch started. For any other commit, and for a merge of a
        # branch that was rebased since, assume the window, and leave out the commit's own
        # author's lines: a rebase-merged pull request's commits, or a follow-up to one's own
        # recent change, are not someone else's code.
        fork = branch_point(repo, parents[0], sha) if len(parents) > 1 else None
        guess = window_start(repo, parents[0], args.window)
        # Every earlier commit of the same push or merge queue group counts as recent too.
        if start and guess and is_ancestor(repo, start, guess):
            guess = start
        if fork is None or guess is None or is_ancestor(repo, guess, fork):
            fork, author = guess, info[sha][1]
        else:
            author = ""
        require_history(repo, shallow, fork, (sha,))
        check = examine(repo, parents[0], sha, fork, parents[0], args, excludes, author)
        check.subject = info[sha][2]
        checks.append(check)
    return checks


def ago(then: int, now: float) -> str:
    seconds = max(0, int(now - then))
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            return f"{count(seconds // size, unit)} ago"
    return "just now"


def describe(origin: Origin, now: float) -> str:
    what = []
    if origin.lines:
        what.append(f"deletes {count(len(origin.lines), 'line')}")
    if origin.binary:
        what.append(f"overwrites {count(len(origin.binary), 'binary file')}")
    pr = f" (#{origin.pr})" if origin.pr and f"#{origin.pr}" not in origin.subject else ""
    source = f'{origin.commit[:12]} "{origin.subject}"{pr}'
    return f"{' and '.join(what).capitalize()} from {source}, merged {ago(origin.landed_at, now)}"


def group(lines: list[Line]) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for line in lines:
        found.setdefault(line.path, []).append(line.line)
    return found


def places(origin: Origin) -> list[str]:
    found = [
        f"{path}:{', '.join(str(a) if a == b else f'{a}-{b}' for a, b in spans(lines))}"
        for path, lines in group(origin.lines).items()
    ]
    return found + [f"{line.path} (binary)" for line in origin.binary]


def totals(checks: list[Check]) -> tuple[int, int, int]:
    """Deleted lines, overwritten binary files and the commits they came from, leaving out
    allowed ones."""
    flagged = [origin for check in checks for origin in check.origins if not origin.allowed]
    lines = sum(len(origin.lines) for origin in flagged)
    return lines, sum(len(origin.binary) for origin in flagged), len(flagged)


def conclusion(checks: list[Check]) -> str:
    lines, files, commits = totals(checks)
    if not lines and not files:
        return "Deletes nothing that landed after the branch point."
    what = [f"deletes {count(lines, 'line')}"] if lines else []
    what += [f"overwrites {count(files, 'binary file')}"] if files else []
    after = "that landed after the branch point"
    return f"{' and '.join(what).capitalize()} {after}, from {count(commits, 'commit')}."


def short(ref: str) -> str:
    """`ref` with full commit hashes cut to 12 characters, as the report shows commits."""
    return re.sub(r"\b([0-9a-f]{12})(?:[0-9a-f]{28}|[0-9a-f]{52})\b", r"\1", ref)


def heading(check: Check, args: Namespace) -> str:
    if args.push:
        return f'{check.head[:12]} "{check.subject}"'
    base, head = short(args.base or DEFAULT_BASE), short(args.head)
    if head != check.head[:12]:
        head = f"{head} ({check.head[:12]})"
    start = f"{head} against {base}: branched off at {(check.branch_point or '')[:12]}"
    if not check.landed:
        return f"{start}; nothing that landed on {base} after it can be deleted."
    return f"{start}; checking {count(check.landed, 'later commit')} of {base}."


def report(checks: list[Check], args: Namespace, now: float) -> None:
    if args.push:
        window = count(args.window, "commit")
        print(
            f"clobbercheck: {count(len(checks), 'new commit')}; each merge is checked against "
            f"its branch's branch point, every other commit against the {window} before it "
            "and the earlier new ones"
        )
    for check in checks:
        print(display(("" if args.push else "clobbercheck: ") + heading(check, args)))
        for origin in check.origins:
            allowed = f"Allowed, {origin.allowed}: " if origin.allowed else ""
            print(display(f"  {allowed}{describe(origin, now)}"))
            for place in places(origin):
                print(display(f"    {place}"))
    print()
    print(conclusion(checks))


def as_json(checks: list[Check], args: Namespace) -> str:
    lines, files, commits = totals(checks)
    return json.dumps(
        {
            "result": "clobbered" if lines or files else "clean",
            "lines": lines,
            "binary_files": files,
            "commits": commits,
            "checks": [
                {
                    "head": check.head,
                    "base": check.base,
                    "branch_point": check.branch_point,
                    "landed": check.landed,
                    **({"subject": check.subject} if args.push else {}),
                    "clobbers": [
                        {
                            "commit": origin.commit,
                            "subject": origin.subject,
                            "pull_request": origin.pr,
                            "landed": origin.landed,
                            "landed_at": datetime.fromtimestamp(origin.landed_at, UTC).isoformat(),
                            "lines": len(origin.lines),
                            "files": [
                                {"path": path, "ranges": [list(span) for span in spans(numbers)]}
                                for path, numbers in group(origin.lines).items()
                            ],
                            "binary": [line.path for line in origin.binary],
                            "allowed": origin.allowed or None,
                        }
                        for origin in check.origins
                    ],
                }
                for check in checks
            ],
        },
        indent=2,
    )


def as_markdown(checks: list[Check], args: Namespace, now: float) -> str:
    out = ["## clobbercheck", ""]
    for check in checks:
        if not check.origins and args.push:
            continue
        out += [markdown(heading(check, args)), ""]
        if check.origins:
            out += [
                "| Commit | Merged | Deleted | Where | Allowed |",
                "| --- | --- | --- | --- | --- |",
            ]
            for origin in check.origins:
                pr = (
                    f" (#{origin.pr})"
                    if origin.pr and f"#{origin.pr}" not in origin.subject
                    else ""
                )
                cells = [
                    f"{origin.commit[:12]} {markdown(origin.subject + pr)}",
                    ago(origin.landed_at, now),
                    count(len(origin.lines), "line")
                    + (f", {count(len(origin.binary), 'binary file')}" if origin.binary else ""),
                    "<br>".join(markdown(place) for place in places(origin)),
                    markdown(origin.allowed) or "no",
                ]
                out.append(f"| {' | '.join(cells)} |")
            out.append("")
    out += [markdown(conclusion(checks)), ""]
    return "\n".join(out)


def github(checks: list[Check], args: Namespace, now: float) -> None:
    for check in checks:
        for origin in check.origins:
            level = "notice" if origin.allowed else "error"
            message = describe(origin, now) + (f" ({origin.allowed})" if origin.allowed else "")
            first: dict[str, int] = {}
            for line in origin.lines + origin.binary:
                first.setdefault(line.new_path, line.new_line)
            for path, line in first.items():
                annotate(level, message, path, line)
    lines, files, commits = totals(checks)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as file:
            result = "clobbered" if lines or files else "clean"
            file.write(f"result={result}\nlines={lines}\ncommits={commits}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(as_markdown(checks, args, now))


def api(method: str, url: str, token: str, body: dict[str, str] | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Content-Type", "application/json")
    # Not sent on if GitHub redirects to another host.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=API_TIMEOUT) as response:
        return json.loads(response.read() or b"null")


def comment(checks: list[Check], args: Namespace, now: float) -> str:
    """Post the report on the pull request, or update the comment an earlier run posted; a clean
    result only replaces an earlier report. Returns what went wrong, if anything."""
    token, repository = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        number = int(event["pull_request"]["number"])
    except (KeyError, OSError, TypeError, ValueError):
        return "no comment posted: this is not a pull request event"
    if not token or not repository:
        return "no comment posted: GITHUB_TOKEN or GITHUB_REPOSITORY is not set"
    root = f"{os.environ.get('GITHUB_API_URL', 'https://api.github.com').rstrip('/')}/repos/{repository}"
    body = f"{MARKER}\n{as_markdown(checks, args, now)}"
    if len(body) > COMMENT_LIMIT:
        body = body[:COMMENT_LIMIT] + "\n\nThe rest of the report is in the job summary.\n"
    lines, files, _ = totals(checks)
    try:
        earlier = None
        for page in range(1, 11):
            found = api("GET", f"{root}/issues/{number}/comments?per_page=100&page={page}", token)
            if not isinstance(found, list):
                raise TypeError("unexpected response from GitHub")
            # Only one posted by an app such as GitHub Actions: anybody can write the marker.
            earlier = next(
                (
                    int(item["id"])
                    for item in found
                    if str(item.get("body", "")).startswith(MARKER)
                    and item.get("user", {}).get("type") == "Bot"
                ),
                None,
            )
            if earlier is not None or len(found) < 100:
                break
        if earlier is not None:
            api("PATCH", f"{root}/issues/comments/{earlier}", token, {"body": body})
        elif lines or files:
            api("POST", f"{root}/issues/{number}/comments", token, {"body": body})
    except urllib.error.HTTPError as exc:
        return f"could not post the comment: HTTP {exc.code} {exc.reason}"
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
        return f"could not post the comment: {exc}"
    return ""


def positive(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a whole number above 0, got {text!r}")
    return number


def package_version() -> str:
    try:
        return version("isumitjha-clobbercheck")
    except PackageNotFoundError:  # run straight from a checkout, as the action does
        return "unknown"


def run(args: Namespace) -> int:
    top = git(Path(), "rev-parse", "--show-toplevel").stdout
    repo = Path(os.fsdecode(top).removesuffix("\n"))
    shallow = shallow_commits(repo)
    checks = push(repo, args, shallow) if args.push else [pull_request(repo, args, shallow)]
    now = time.time()
    if args.github:
        github(checks, args, now)
    with verbatim(args.github, sys.stdout):
        if args.json:
            print(as_json(checks, args))
        elif args.markdown:
            print(as_markdown(checks, args, now), end="")
        else:
            report(checks, args, now)
    if args.comment and (problem := comment(checks, args, now)):
        if args.github:
            annotate("warning", problem)
        else:
            print(f"clobbercheck: {display(problem)}", file=sys.stderr)
    lines, files, _ = totals(checks)
    return 1 if lines or files else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="clobbercheck",
        description="Flag a change that deletes code which landed on the base branch after the "
        "change branched off it: for each removed line, git blame on the base side finds the "
        "commit that added it.",
        epilog="Exit status: 0 if no such line is deleted, or every deletion is allowed; 1 if "
        "some are; 2 on errors.",
    )
    parser.add_argument(
        "base",
        nargs="?",
        help=f"the branch or commit the change is for (default: {DEFAULT_BASE}). With --push, "
        "the commit before the push (default: HEAD's first parent)",
    )
    parser.add_argument("head", nargs="?", default="HEAD", help="the change (default: HEAD)")
    parser.add_argument(
        "--push",
        action="store_true",
        help="check each commit after BASE on HEAD's first-parent line against its first parent, "
        "as for a push to the main branch",
    )
    parser.add_argument(
        "--window",
        type=positive,
        default=10,
        metavar="N",
        help="with --push, for a commit that is not a merge, how many commits before it count as "
        "after its branch point (default: 10)",
    )
    parser.add_argument(
        "--max-lines",
        type=positive,
        default=100_000,
        metavar="N",
        help="refuse to check a change that adds and removes more lines (default: 100000)",
    )
    parser.add_argument(
        "--max-commits",
        type=positive,
        default=100,
        metavar="N",
        help="with --push, refuse to check more new commits (default: 100)",
    )
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="GLOB",
        help=f"leave out paths that match, such as '**/*.lock', besides those in {IGNORE_FILE} "
        "on the base side; several, one per line, or repeated",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print the result as JSON")
    output.add_argument("--markdown", action="store_true", help="print the result as Markdown")
    parser.add_argument(
        "--github",
        action="store_true",
        help="add GitHub annotations, step outputs and a job summary",
    )
    parser.add_argument(
        "--comment",
        action="store_true",
        help="in a pull_request workflow, post the report as a comment on the pull request, or "
        "update the one posted before; needs GITHUB_TOKEN with pull-requests: write",
    )
    parser.add_argument("--version", action="version", version=package_version())
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Failure as exc:
        with verbatim(args.github, sys.stderr):
            print(f"clobbercheck: {display(str(exc))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("clobbercheck: interrupted", file=sys.stderr)
        return 130
    except Exception:  # noqa: BLE001 - a crash must not exit 1, which means deletions were found
        with verbatim(args.github, sys.stderr):
            traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
