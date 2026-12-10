import email.message
import io
import itertools
import json
import os
import re
import subprocess
import sys
import textwrap
import time
import urllib.error
from importlib.metadata import version
from pathlib import Path

import pytest

from clobbercheck import cli
from clobbercheck.cli import MARKER, hunk_lines, main, spans

ROOT = Path(__file__).parent.parent
DAY = 86400
APP = """\
def greet(name):
    return f"Hello, {name}"


def farewell(name):
    return f"Bye, {name}"
"""
SHOUT = """

def shout(name):
    return greet(name).upper()
"""
# Commits a minute apart, starting a month ago, unless a test picks the time.
CLOCK = itertools.count(int(time.time()) - 30 * DAY, 60)


def git(repo, *args, when=None, author=None):
    env = dict(os.environ)
    if when is not None or args[0] in ("commit", "merge", "revert", "commit-tree"):
        stamp = f"@{when if when is not None else next(CLOCK)} +0000"
        env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    if author:
        env.update(GIT_AUTHOR_NAME=author.title(), GIT_AUTHOR_EMAIL=f"{author}@example.com")
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def commit(repo, files, message, when=None, author=None):
    """Write `files` (None deletes one) and commit everything, by Alice unless `author` is given;
    return the commit."""
    for name, content in files.items():
        path = repo / name
        if content is None:
            path.unlink()
        elif isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, when=when, author=author)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository with app.py on main, isolated from the user's git config. The current
    directory is its top."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Alice\n\temail = alice@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "CLOBBERCHECK_ALLOW", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(path))
    commit(path, {"app.py": APP}, "Add app")
    monkeypatch.chdir(path)
    return path


def diverge(repo, when=None):
    """Branch `pr` off main with a commit of its own, then land `shout` on main as a squash merge
    of pull request #12. Leaves `pr` checked out; returns main's new commit."""
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "def double(x):\n    return 2 * x\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    landed = commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)", when=when)
    git(repo, "switch", "-q", "pr")
    return landed


def check(capfd, *args):
    code = main(list(args))
    out, err = capfd.readouterr()
    return code, out, err


def result(capfd, *args):
    code, out, err = check(capfd, "--json", *args)
    assert not err, err
    return code, json.loads(out)


def clobbers(data):
    return [clobber for one in data["checks"] for clobber in one["clobbers"]]


def test_flags_lines_merged_after_the_branch_point(repo, capfd):
    landed = diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert data["result"] == "clobbered"
    assert data["lines"] == 2
    [clobber] = clobbers(data)
    assert clobber["commit"] == landed
    assert clobber["pull_request"] == 12
    assert clobber["files"] == [{"path": "app.py", "ranges": [[9, 10]]}]
    assert clobber["allowed"] is None
    assert data["checks"][0]["landed"] == 1


def test_deleting_code_from_before_the_branch_point_is_clean(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP.split("\n\n\n")[0] + "\n" + SHOUT}, "Drop farewell")
    code, data = result(capfd, "main", "pr")
    assert code == 0
    assert data["result"] == "clean"
    assert clobbers(data) == []


def test_branch_whose_only_commit_merges_main(repo, capfd):
    # The branch's one commit is a merge of main, with its own work in it.
    git(repo, "switch", "-q", "-c", "pr")
    git(repo, "switch", "-q", "main")
    landed = commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    commit(repo, {"app.py": APP + "\n\ndef mine():\n    return 2\n"}, "Add mine, merge main")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert clobbers(data)[0]["commit"] == landed
    tree = git(repo, "rev-parse", "pr^{tree}")
    merge = git(repo, "commit-tree", tree, "-p", "main", "-p", "pr", "-m", "Merge pr into main")
    assert result(capfd, f"{merge}^1", merge)[0] == 1


def test_branch_that_starts_with_main_merging_older_work(repo, capfd):
    # Made from main, the branch merges older work that drops shout, then goes on.
    git(repo, "switch", "-q", "-c", "feature")
    commit(repo, {"app.py": APP + "\n\ndef mine():\n    return 2\n"}, "Add mine")
    git(repo, "switch", "-q", "main")
    commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    git(repo, "switch", "-q", "-c", "pr")
    git(repo, "merge", "-q", "-X", "theirs", "feature", "-m", "Merge feature")
    assert "shout" not in (repo / "app.py").read_text()
    commit(repo, {"more.py": "x = 1\n"}, "More work")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert clobbers(data)[0]["pull_request"] == 12


def test_copied_lines_count_as_new(repo, capfd):
    # main's fix copies an existing guard into farewell; dropping it drops the fix.
    guard = "    if not name:\n        raise ValueError('name is required')\n"
    app = APP.replace("def greet(name):\n", "def greet(name):\n" + guard)
    commit(repo, {"app.py": app}, "Validate greet")
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    fixed = app.replace("def farewell(name):\n", "def farewell(name):\n" + guard)
    landed = commit(repo, {"app.py": fixed}, "fix: validate farewell (#12)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    [clobber] = clobbers(data)
    assert (clobber["commit"], clobber["files"][0]["ranges"]) == (landed, [[8, 9]])


def test_a_branch_that_never_merged_main_cannot_clobber(repo, capfd):
    diverge(repo)
    commit(repo, {"app.py": APP.split("\n\n\n")[0] + "\n"}, "Drop farewell")
    code, out, _ = check(capfd, "main", "pr")
    assert code == 0
    assert "nothing that landed on main after it can be deleted." in out
    assert "Deletes nothing that landed after the branch point." in out


def test_stale_merge_that_reverts_main_is_flagged(repo, capfd):
    landed = diverge(repo)
    # Resolving the merge by keeping the branch's side drops main's change.
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert [clobber["commit"] for clobber in clobbers(data)] == [landed]


def test_genuine_revert_is_allowed(repo, capfd):
    landed = diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    git(repo, "revert", "--no-edit", landed)
    revert = git(repo, "rev-parse", "HEAD")
    code, data = result(capfd, "main", "pr")
    assert code == 0
    assert data["result"] == "clean"
    [clobber] = clobbers(data)
    assert clobber["allowed"] == f"reverted in {revert[:12]}"


def test_squashed_revert_pull_request_is_allowed(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    message = 'Revert "feat: add shout (#12)" (#13)\n\nReverts example/app#12'
    commit(repo, {"app.py": APP}, message)
    assert result(capfd, "main", "pr")[0] == 0


def test_revert_subject_alone_is_allowed(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, 'Revert "feat: add shout (#12)" (#13)')
    code, data = result(capfd, "main", "pr")
    assert code == 0
    assert clobbers(data)[0]["allowed"].startswith("reverted in ")


def test_revert_naming_a_commit_does_not_allow_others_by_subject(repo, capfd):
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"README.md": "Hello\n"}, "Update README.md")
    git(repo, "revert", "--no-edit", "HEAD")
    git(repo, "switch", "-q", "-c", "web", "main")
    commit(repo, {"app.py": APP + SHOUT}, "Update README.md")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "web", "-m", "Merge pull request #45 from team/web")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert clobbers(data)[0]["allowed"] is None


def test_reverting_a_merge_allows_what_it_brought_in(repo, capfd):
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "-c", "web", "main")
    commit(repo, {"app.py": APP + SHOUT}, "Add shout")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "web", "-m", "Merge pull request #45 from team/web")
    merge = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    git(repo, "revert", "--no-edit", "-m", "1", merge)
    code, data = result(capfd, "main", "pr")
    assert code == 0
    assert clobbers(data)[0]["allowed"].startswith("reverted in ")


def test_reverted_pull_request_number_is_allowed(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Back out shout\n\nReverts example/app#12")
    code, data = result(capfd, "main", "pr")
    assert code == 0
    assert clobbers(data)[0]["allowed"].startswith("reverted in ")


def test_allow_trailer(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    removal = commit(repo, {"app.py": APP}, "Drop shout\n\nAllow-Clobber: #12")
    code, data = result(capfd, "main", "pr")
    assert code == 0
    assert clobbers(data)[0]["allowed"] == f"allowed in {removal[:12]}"


def test_allow_trailer_explanation_is_not_read_as_commits(repo, capfd):
    diverge(repo)
    git(repo, "switch", "-q", "main")
    commit(repo, {"n.py": "n = 1\n"}, "feat: add n (#13)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    commit(
        repo,
        {"x.py": "x = 1\n"},
        "Rework\n\nAllow-Clobber: #12 (moved to the new parser; all callers too)",
    )
    code, data = result(capfd, "main", "pr")
    assert code == 1
    allowed = {clobber["pull_request"]: clobber["allowed"] for clobber in clobbers(data)}
    assert allowed[12].startswith("allowed in ")
    assert allowed[13] is None


def test_allow_trailer_for_another_commit_does_not_allow(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Drop shout\n\nAllow-Clobber: #99, 1234567")
    assert result(capfd, "main", "pr")[0] == 1


def test_allow_environment(repo, capfd, monkeypatch):
    landed = diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Drop shout")
    for value in ("all", landed[:7], "#1, #12"):
        monkeypatch.setenv("CLOBBERCHECK_ALLOW", value)
        code, data = result(capfd, "main", "pr")
        assert code == 0, value
        assert clobbers(data)[0]["allowed"] == "allowed by CLOBBERCHECK_ALLOW"
    monkeypatch.setenv("CLOBBERCHECK_ALLOW", "yes please")
    code, _, err = check(capfd, "main", "pr")
    assert code == 2
    assert "CLOBBERCHECK_ALLOW: 'yes' is not a commit" in err


def test_moved_code_is_clean(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    util = (repo / "util.py").read_text()
    commit(repo, {"app.py": APP, "util.py": util + SHOUT}, "Move shout to util")
    assert result(capfd, "main", "pr")[0] == 0


def test_reindented_code_is_clean(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    nested = APP + "\n\nclass Loud:\n" + textwrap.indent(SHOUT.strip("\n"), "    ") + "\n"
    commit(repo, {"app.py": nested}, "Put shout in a class")
    assert result(capfd, "main", "pr")[0] == 0


def test_edited_line_is_flagged(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP + SHOUT.replace(".upper()", ".lower()")}, "Quieter")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert clobbers(data)[0]["files"] == [{"path": "app.py", "ranges": [[10, 10]]}]


def test_blank_and_punctuation_lines_are_not_counted(repo, capfd):
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    commit(repo, {"data.py": "SIZES = [\n    1,\n\n    2,\n]\n"}, "Add sizes")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"data.py": None}, "Drop sizes")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert clobbers(data)[0]["files"] == [{"path": "data.py", "ranges": [[1, 2], [4, 4]]}]
    # The file is gone from the change, so its annotation names no file.
    code, out, _ = check(capfd, "--github", "main", "pr")
    assert "::error title=clobbercheck::Deletes 3 lines from" in out


def test_pull_request_number_from_merge_commit(repo, capfd):
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "-c", "wave", "main")
    work = commit(repo, {"app.py": APP + "\n\ndef wave():\n    return 'o/'\n"}, "Add wave")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "wave", "-m", "Merge pull request #45 from team/wave")
    merge = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Drop wave")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    [clobber] = clobbers(data)
    assert (clobber["commit"], clobber["landed"], clobber["pull_request"]) == (work, merge, 45)


def test_text_report(repo, capfd):
    landed = diverge(repo, when=int(time.time()) - 2 * DAY - 60)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    code, out, _ = check(capfd, "main", "pr")
    assert code == 1
    assert "against main: branched off at" in out
    assert "checking 1 later commit of main." in out
    assert f'Deletes 2 lines from {landed[:12]} "feat: add shout (#12)", merged 2 days ago' in out
    assert "    app.py:9-10\n" in out
    assert out.endswith("Deletes 2 lines that landed after the branch point, from 1 commit.\n")


def test_markdown_report(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    code, out, _ = check(capfd, "--markdown", "main", "pr")
    assert code == 1
    assert out.startswith("## clobbercheck\n")
    row = r"\| [0-9a-f]{12} feat\\: add shout \\\(\\#12\\\) \| .+ \| 2 lines \| app\\\.py\\:9\\-10 \| no \|"
    assert re.search(row, out)


def test_renamed_file_keeps_its_history(repo, capfd):
    # main renames app.py after the branch point; deleting its older lines is not a clobber.
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    git(repo, "mv", "app.py", "hello.py")
    commit(repo, {}, "refactor: rename app (#13)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"hello.py": APP.split("\n\n\n")[0] + "\n"}, "Drop farewell")
    assert result(capfd, "main", "pr")[0] == 0


def test_renaming_a_file_and_deleting_new_lines_is_flagged(repo, capfd):
    landed = diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    git(repo, "mv", "app.py", "main.py")
    commit(repo, {}, "Rename app")
    assert result(capfd, "main", "pr")[0] == 0
    commit(repo, {"main.py": APP}, "Drop shout")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert clobbers(data)[0]["commit"] == landed


def test_code_main_only_reindented_or_moved_keeps_its_age(repo, capfd):
    # After the branch point, main re-indents greet and moves farewell to another file; the
    # code is older than the branch point, so deleting it is not a clobber.
    greet, farewell = APP.split("\n\n\n")
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    nested = "class Greeter:\n" + textwrap.indent(greet, "    ") + "\n"
    commit(repo, {"app.py": nested, "bye.py": farewell}, "refactor: split app (#13)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(
        repo, {"app.py": "class Greeter:\n    pass\n", "bye.py": None}, "Drop greet and farewell"
    )
    assert result(capfd, "main", "pr")[0] == 0


def test_submodules_are_skipped(repo, capfd):
    def gitlink(sha):
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},lib")
        git(repo, "commit", "-q", "-m", f"Point lib at {sha[:7]}")

    first = git(repo, "rev-parse", "HEAD")
    gitlink(first)
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    gitlink(git(repo, "rev-parse", "pr"))
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    assert result(capfd, "main", "pr")[0] == 0


def test_lines_moved_on_main_keep_their_commit(repo, capfd):
    # After the branch point, #12 adds shout, #13 moves it to util.py and #14 re-indents the
    # line #11 changed: deleting them deletes #12's and #11's code, not #13's or #14's.
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"pr.py": "x = 1\n"}, "Add pr")
    git(repo, "switch", "-q", "main")
    louder = APP.replace("Hello", "HELLO")
    first = commit(repo, {"app.py": louder}, "feat: louder greet (#11)")
    second = commit(repo, {"app.py": louder + SHOUT}, "feat: add shout (#12)")
    commit(repo, {"app.py": louder, "util.py": SHOUT.lstrip("\n")}, "refactor: move shout (#13)")
    indented = louder.replace('    return f"HELLO', '  return f"HELLO')
    commit(repo, {"app.py": indented}, "style: indent by two (#14)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert sorted(clobber["commit"] for clobber in clobbers(data)) == sorted([first, second])


def regenerated_lockfile(repo):
    """main bumps a dependency in uv.lock and adds shout; the branch merges main, then
    regenerates uv.lock without the bump and drops shout."""
    lock = "[[package]]\nname = 'a'\nversion = '1.0'\n"
    commit(repo, {"uv.lock": lock}, "Lock")
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    commit(repo, {"uv.lock": lock.replace("1.0", "1.1")}, "fix: bump a (#20)")
    commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"uv.lock": lock, "app.py": APP}, "Regenerate the lockfile, drop shout")


def pull_requests(data):
    return sorted(clobber["pull_request"] for clobber in clobbers(data))


def test_ignore_file_on_the_base_branch(repo, capfd):
    commit(repo, {".clobbercheckignore": "# generated\n\n**/*.lock\n"}, "Ignore lockfiles")
    regenerated_lockfile(repo)
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert pull_requests(data) == [12]


def test_ignore_file_in_the_change_itself_does_not_count(repo, capfd):
    regenerated_lockfile(repo)
    commit(repo, {".clobbercheckignore": "**/*.lock\napp.py\n"}, "Ignore everything")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    assert pull_requests(data) == [12, 20]


def test_ignore_file_added_earlier_in_the_same_push_does_not_count(repo, capfd):
    bob = "\n\ndef bob_feature():\n    return 'bob'\n"
    commit(repo, {"app.py": APP + bob}, "feat: bob (#12)", author="bob")
    before = git(repo, "rev-parse", "HEAD")
    # Carol's pull request, rebase-merged: the first commit ignores app.py, the second drops
    # Bob's lines.
    commit(repo, {".clobbercheckignore": "app.py\n"}, "Ignore app.py", author="carol")
    commit(repo, {"app.py": APP}, "Drop bob_feature", author="carol")
    code, data = result(capfd, "--push", before, "HEAD")
    assert code == 1
    assert pull_requests(data) == [12]


def test_ignored_paths_do_not_count_toward_max_lines(repo, capfd):
    vendored = "".join(f"v{n} = {n}\n" for n in range(300))
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP, "vendor/lib.py": vendored}, "Vendor lib, drop shout")
    code, _, err = check(capfd, "--max-lines", "100", "main", "pr")
    assert code == 2
    assert "more than --max-lines 100" in err
    assert result(capfd, "--max-lines", "100", "--ignore", "vendor", "main", "pr")[0] == 1


def test_ignore_option(repo, capfd):
    regenerated_lockfile(repo)
    assert pull_requests(result(capfd, "--ignore", "uv.lock", "main", "pr")[1]) == [12]
    assert result(capfd, "--ignore", "uv.lock\napp.py", "main", "pr")[0] == 0


def test_binary_file_overwritten(repo, capfd):
    commit(repo, {"logo.png": b"\x89PNG\0old"}, "Add logo")
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    landed = commit(repo, {"logo.png": b"\x89PNG\0new"}, "feat: new logo (#20)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    code, data = result(capfd, "main", "pr")
    assert code == 1
    [clobber] = clobbers(data)
    assert (clobber["commit"], clobber["binary"], clobber["lines"]) == (landed, ["logo.png"], 0)
    assert data["binary_files"] == 1
    code, out, _ = check(capfd, "--github", "main", "pr")
    assert "::error file=logo.png,title=clobbercheck::Overwrites 1 binary file from" in out


def test_github_test_merge_commit_as_head(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    git(repo, "switch", "-q", "main")
    commit(repo, {"other.py": "x = 1\n"}, "feat: other (#14)")
    # GitHub checks out the pull request merged into its base, with the base as first parent.
    tree = git(repo, "rev-parse", "pr^{tree}")
    merge = git(repo, "commit-tree", tree, "-p", "main", "-p", "pr", "-m", "Merge pr into main")
    assert result(capfd, "main", merge)[0] == 1


def test_push_flags_a_commit_that_deletes_recent_lines(repo, capfd):
    before = git(repo, "rev-parse", "HEAD")
    landed = commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    clobber = commit(repo, {"app.py": APP, "b.py": "b = 1\n"}, "feat: add b (#13)", author="bob")
    code, data = result(capfd, "--push", before, "HEAD")
    assert code == 1
    assert [one["head"] for one in data["checks"]] == [landed, clobber]
    assert data["checks"][1]["subject"] == "feat: add b (#13)"
    [found] = clobbers(data)
    assert (found["commit"], found["pull_request"]) == (landed, 12)


def test_push_respects_the_window(repo, capfd):
    commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    for number in range(3):
        commit(repo, {f"n{number}.py": f"n = {number}\n"}, f"feat: n{number}")
    commit(repo, {"app.py": APP}, "Drop shout", author="bob")
    assert result(capfd, "--push", "HEAD~1", "HEAD")[0] == 1
    assert result(capfd, "--push", "--window", "3", "HEAD~1", "HEAD")[0] == 0
    assert result(capfd, "--push", "--window", "4", "HEAD~1", "HEAD")[0] == 1


def test_push_defaults_to_the_last_commit(repo, capfd):
    commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    commit(repo, {"app.py": APP}, "Drop shout", author="bob")
    for args in ((), ("0" * 40, "HEAD")):
        code, data = result(capfd, "--push", *args)
        assert code == 1
        assert len(data["checks"]) == 1


def test_push_allows_a_revert(repo, capfd):
    landed = commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    git(repo, "revert", "--no-edit", landed, author="bob")
    code, data = result(capfd, "--push")
    assert code == 0
    assert clobbers(data)[0]["allowed"].startswith("reverted in ")


def test_push_leaves_out_the_authors_own_recent_lines(repo, capfd):
    before = git(repo, "rev-parse", "HEAD")
    # A pull request merged with "Rebase and merge": its commits land one by one.
    commit(repo, {"app.py": APP + SHOUT}, "Add shout", author="bob")
    commit(repo, {"app.py": APP + SHOUT.replace("upper", "title")}, "Fix shout", author="bob")
    assert result(capfd, "--push", before, "HEAD")[0] == 0
    commit(repo, {"app.py": APP}, "Drop shout", author="carol")
    assert result(capfd, "--push")[0] == 1


def queue_group(repo):
    """Three queued pull requests squashed on top of main, as a merge queue builds a group; the
    third deletes the first one's lines. Returns the group's base and head."""
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)", author="bob")
    commit(repo, {"n.py": "n = 1\n"}, "feat: add n (#13)", author="carol")
    head = commit(repo, {"app.py": APP}, "refactor: tidy app (#14)", author="dave")
    return base, head


def test_push_counts_every_earlier_new_commit_as_recent(repo, capfd):
    base, _ = queue_group(repo)
    # The first entry is two commits back, outside the window, but in the same group.
    code, data = result(capfd, "--push", "--window", "1", base, "HEAD")
    assert code == 1
    assert clobbers(data)[0]["pull_request"] == 12
    # Checking the last commit alone, the window decides.
    assert result(capfd, "--push", "--window", "1", "HEAD~1", "HEAD")[0] == 0


def test_push_merge_of_a_stale_branch(repo, capfd):
    landed = [diverge(repo)]
    git(repo, "switch", "-q", "main")
    # More commits, so that only the merge's own branch point, not the window, reaches #12.
    landed += [commit(repo, {f"n{n}.py": f"n = {n}\n"}, f"feat: n{n}") for n in range(2)]
    before = git(repo, "rev-parse", "HEAD")
    # A merge whose tree is the stale branch's, as a broken merge queue would write it.
    tree = git(repo, "rev-parse", "pr^{tree}")
    merge = git(repo, "commit-tree", tree, "-p", "main", "-p", "pr", "-m", "Merge pull request #7")
    git(repo, "reset", "-q", "--hard", merge)
    code, data = result(capfd, "--push", "--window", "1", before, "HEAD")
    assert code == 1
    assert sorted(clobber["commit"] for clobber in clobbers(data)) == sorted(landed)


def test_push_merge_of_an_up_to_date_branch_is_clean(repo, capfd):
    diverge(repo)
    git(repo, "switch", "-q", "main")
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "merge", "-q", "--no-ff", "pr", "-m", "Merge pull request #7")
    assert result(capfd, "--push", before, "HEAD")[0] == 0


def test_push_merge_of_a_rebased_branch_uses_the_window(repo, capfd):
    commit(
        repo,
        {"app.py": APP + "\n\ndef bob_feature():\n    return 'bob'\n"},
        "feat: bob (#12)",
        author="bob",
    )
    before = git(repo, "rev-parse", "HEAD")
    # Carol's branch, rebased onto main, drops Bob's lines; it is merged with a merge commit.
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"app.py": APP, "c.py": "c = 1\n"}, "Tidy app", author="carol")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "pr", "-m", "Merge pull request #13 from carol/pr")
    code, data = result(capfd, "--push", before, "HEAD")
    assert code == 1
    assert clobbers(data)[0]["pull_request"] == 12


def test_push_merge_of_unrelated_history_falls_back_to_the_window(repo, capfd):
    for number in range(2):
        commit(repo, {f"n{number}.py": f"n = {number}\n"}, f"feat: n{number}")
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "--orphan", "other")
    commit(repo, {"other.py": "x = 1\n"}, "Other")
    git(repo, "switch", "-q", "main")
    (repo / "app.py").write_text(APP.split("\n\n\n")[0] + "\n")
    git(repo, "add", "app.py")
    tree = git(repo, "write-tree")
    merge = git(repo, "commit-tree", tree, "-p", "main", "-p", "other", "-m", "Merge other")
    git(repo, "reset", "-q", "--hard", merge)
    # farewell is older than the window, so deleting it is not flagged.
    assert result(capfd, "--push", "--window", "1", before, "HEAD")[0] == 0


def test_push_with_a_subject_that_holds_line_separators(repo, capfd):
    commit(repo, {"app.py": APP + SHOUT}, "feat: add\u2028shout\x0b(#12)")
    commit(repo, {"app.py": APP}, "Drop shout", author="bob")
    code, out, err = check(capfd, "--push")
    assert (code, err) == (1, "")
    assert "add\\u2028shout\\x0b" in out


def test_push_after_a_force_push(repo, capfd):
    commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    old = git(repo, "rev-parse", "HEAD")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    commit(repo, {"n.py": "n = 1\n"}, "feat: n")
    code, _, err = check(capfd, "--push", old, "HEAD")
    assert code == 2
    assert "a force push rewrote the history" in err


def test_push_refuses_too_many_commits(repo, capfd):
    before = git(repo, "rev-parse", "HEAD")
    for number in range(3):
        commit(repo, {f"n{number}.py": f"n = {number}\n"}, f"n{number}")
    code, _, err = check(capfd, "--push", "--max-commits", "2", before, "HEAD")
    assert code == 2
    assert "3 new commits, more than --max-commits 2" in err


def test_max_lines(repo, capfd):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    code, _, err = check(capfd, "--max-lines", "2", "main", "pr")
    assert code == 2
    assert "more than --max-lines 2" in err


def test_pathspec_environment_and_ignore_revs_config_do_not_matter(repo, capfd, monkeypatch):
    diverge(repo)
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    git(repo, "config", "blame.ignoreRevsFile", ".git-blame-ignore-revs")
    assert result(capfd, "main", "pr")[0] == 1


def test_diff_settings_and_environment_do_not_join_hunks(repo, capfd, monkeypatch):
    # Two deleted lines with unchanged lines between: joined into one hunk, the context lines
    # would shift the second one.
    lines = [f"value_{n} = {n}\n" for n in range(8)]
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"pr.py": "x = 1\n"}, "Add pr")
    git(repo, "switch", "-q", "main")
    commit(repo, {"data.py": "".join(lines)}, "feat: add data (#12)")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"data.py": "".join(lines[1:6] + lines[7:])}, "Trim data")
    expected = [[1, 1], [7, 7]]
    git(repo, "config", "diff.interHunkContext", "10")
    assert clobbers(result(capfd, "main", "pr")[1])[0]["files"][0]["ranges"] == expected
    git(repo, "config", "--unset", "diff.interHunkContext")
    monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=3")
    assert clobbers(result(capfd, "main", "pr")[1])[0]["files"][0]["ranges"] == expected


@pytest.mark.parametrize(
    "setting",
    [("diff.external", "true"), ("diff.hide.textconv", "true")],
    ids=["external-diff", "textconv"],
)
def test_diff_programs_from_git_config_are_not_run(repo, capfd, setting):
    diverge(repo)
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    # `true` prints nothing: run as a diff or textconv program, it would hide every line.
    (repo / ".git" / "info" / "attributes").write_text("*.py diff=hide\n")
    git(repo, "config", *setting)
    assert result(capfd, "main", "pr")[0] == 1


def test_git_from_a_relative_path_entry_is_not_run(repo, capfd, monkeypatch):
    diverge(repo)
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    fake = repo / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\ntouch ran\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"bin{os.pathsep}{os.environ['PATH']}")
    assert result(capfd, "main", "pr")[0] == 1
    assert not (repo / "ran").exists()


def test_unknown_base(repo, capfd):
    code, _, err = check(capfd)
    assert code == 2
    assert "origin/main is not a commit here" in err


def test_refs_are_not_read_as_options(repo, capfd):
    for ref in ("--output=x", "-x"):
        code, _, err = check(capfd, "--", ref, "HEAD")
        assert code == 2
        assert f"{ref} is not a commit here" in err
    assert not (repo / "x").exists()


def test_unrelated_histories(repo, capfd):
    git(repo, "switch", "-q", "--orphan", "other")
    commit(repo, {"other.py": "x = 1\n"}, "Other")
    code, _, err = check(capfd, "main", "other")
    assert code == 2
    assert "they have no common history" in err


def test_shallow_clone(repo, tmp_path, capfd, monkeypatch):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    clone = tmp_path / "clone"
    url = repo.as_uri()
    git(tmp_path, "clone", "-q", "--depth", "1", "--no-single-branch", url, str(clone))
    monkeypatch.chdir(clone)
    code, _, err = check(capfd, "origin/main", "origin/pr")
    assert code == 2
    assert "the clone is shallow" in err
    git(clone, "fetch", "-q", "--depth", "4", "origin")
    assert result(capfd, "origin/main", "origin/pr")[0] == 1


def test_shallow_history_cut_after_the_branch_point(repo, capfd):
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "-c", "shout", "main")
    landed = commit(repo, {"app.py": APP + SHOUT}, "Add shout")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "shout", "-m", "Merge pull request #12 from team/shout")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    assert result(capfd, "main", "pr")[0] == 1
    # As if a shallow clone stopped at shout's commit, while main's first parents still reach
    # the branch point: blame would take that commit for a root and drop its lines.
    (repo / ".git" / "shallow").write_text(landed + "\n")
    code, _, err = check(capfd, "main", "pr")
    assert code == 2
    assert "the clone is shallow" in err


def test_github_mode(repo, capfd, tmp_path, monkeypatch):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    code, out, _ = check(capfd, "--github", "main", "pr")
    assert code == 1
    assert re.search(
        r"^::error file=app\.py,line=6,title=clobbercheck::Deletes 2 lines", out, re.MULTILINE
    )
    assert commands(out) == ["error"]
    assert (tmp_path / "output").read_text() == "result=clobbered\nlines=2\ncommits=1\n"
    assert "| 2 lines | app\\.py\\:9\\-10 |" in (tmp_path / "summary").read_text()


def test_names_from_the_repository_cannot_send_workflow_commands(repo, capfd, tmp_path):
    hostile = "::error::pwned ##[add-mask]x"
    names = ("a\n::warning::b.py", "c,line=9,title=x:y.py")
    commit(repo, dict.fromkeys(names, "keep = 0\n"), "Add files")
    git(repo, "switch", "-q", "-c", "pr")
    commit(repo, {"util.py": "x = 1\n"}, "Add util")
    git(repo, "switch", "-q", "main")
    commit(repo, dict.fromkeys(names, "keep = 0\nvalue = 1\n"), f"{hostile}\n\nbody")
    git(repo, "switch", "-q", "pr")
    git(repo, "merge", "-q", "-s", "ours", "main", "-m", "Merge main")
    for args in ((), ("--json",), ("--markdown",)):
        code, out, _ = check(capfd, "--github", *args, "main", "pr")
        assert code == 1
        assert commands(out) == ["error", "error"], args
        assert "\n::warning" not in out
    assert "::error file=c%2Cline=9%2Ctitle=x%3Ay.py,line=1,title=clobbercheck::" in out
    code, out, err = check(capfd, "--github", "--", hostile, "HEAD")
    assert code == 2
    assert commands(out + err) == []


def commands(out):
    """The workflow commands a GitHub runner would act on in `out`: a line that starts with
    `::name`, after spaces, or that holds `##[name` anywhere, unless commands are stopped."""
    found, token = [], ""
    for line in out.splitlines():
        line = line.lstrip()
        if token:
            token = "" if line == f"::{token}::" else token
        elif line.startswith("::stop-commands::"):
            token = line.removeprefix("::stop-commands::")
        elif line.startswith("::"):
            found.append(re.split(r"[ :]", line[2:], maxsplit=1)[0])
        elif "##[" in line:
            found.append(re.split(r"[ \]]", line.split("##[", 1)[1], maxsplit=1)[0])
    return found


class FakeGitHub:
    """Stands in for the GitHub API: records requests and serves the pull request's comments."""

    def __init__(self, comments=(), fail=None):
        self.comments, self.fail, self.requests = list(comments), fail, []

    def __call__(self, request, timeout):
        assert timeout == cli.API_TIMEOUT
        body = json.loads(request.data) if request.data else None
        self.requests.append((request.get_method(), request.full_url, body))
        assert request.unredirected_hdrs["Authorization"] == "Bearer secret-token"
        assert "Authorization" not in request.headers
        if self.fail:
            raise self.fail
        return io.BytesIO(
            json.dumps(self.comments if request.get_method() == "GET" else {}).encode()
        )


@pytest.fixture
def github_api(repo, tmp_path, monkeypatch):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/app")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.com")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-token")

    def serve(**kwargs):
        fake = FakeGitHub(**kwargs)
        monkeypatch.setattr(cli.urllib.request, "urlopen", fake)
        return fake

    return serve


def clobbered(repo):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")


COMMENTS = "https://api.example.com/repos/example/app/issues/7/comments"


def test_comment_posts_the_report(repo, capfd, github_api):
    clobbered(repo)
    fake = github_api()
    code, _, err = check(capfd, "--comment", "main", "pr")
    assert code == 1
    assert not err
    [listing, post] = fake.requests
    assert listing == ("GET", f"{COMMENTS}?per_page=100&page=1", None)
    assert post[:2] == ("POST", COMMENTS)
    assert post[2]["body"].startswith(f"{MARKER}\n## clobbercheck\n")
    assert "| 2 lines |" in post[2]["body"]


def test_comment_updates_the_earlier_one(repo, capfd, github_api):
    clobbered(repo)
    spoofed = {"id": 1, "body": MARKER, "user": {"type": "User"}}
    earlier = {"id": 2, "body": MARKER + "\nold", "user": {"type": "Bot"}}
    fake = github_api(comments=[spoofed, earlier])
    assert check(capfd, "--comment", "main", "pr")[0] == 1
    method, url, body = fake.requests[-1]
    assert (method, url) == ("PATCH", "https://api.example.com/repos/example/app/issues/comments/2")
    assert "| 2 lines |" in body["body"]


def test_clean_result_only_replaces_an_earlier_comment(repo, capfd, github_api):
    diverge(repo)
    fake = github_api()
    assert check(capfd, "--comment", "main", "pr")[0] == 0
    assert [method for method, _, _ in fake.requests] == ["GET"]
    fake = github_api(comments=[{"id": 2, "body": MARKER, "user": {"type": "Bot"}}])
    assert check(capfd, "--comment", "main", "pr")[0] == 0
    method, _, body = fake.requests[-1]
    assert method == "PATCH"
    assert "Deletes nothing that landed after the branch point" in body["body"]


def test_comment_failure_is_a_warning(repo, capfd, github_api):
    clobbered(repo)
    forbidden = urllib.error.HTTPError(COMMENTS, 403, "Forbidden", email.message.Message(), None)
    github_api(fail=forbidden)
    code, out, err = check(capfd, "--comment", "main", "pr")
    assert code == 1
    assert "clobbercheck: could not post the comment: HTTP 403 Forbidden" in err
    code, out, _ = check(capfd, "--github", "--comment", "main", "pr")
    assert code == 1
    assert "::warning title=clobbercheck::could not post the comment: HTTP 403 Forbidden" in out
    assert "secret-token" not in out + err


def test_comment_outside_a_pull_request(repo, capfd, github_api, monkeypatch):
    clobbered(repo)
    fake = github_api()
    monkeypatch.delenv("GITHUB_EVENT_PATH")
    code, _, err = check(capfd, "--comment", "main", "pr")
    assert code == 1
    assert "no comment posted: this is not a pull request event" in err
    assert fake.requests == []


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == version("isumitjha-clobbercheck")


def test_hunk_lines_counts_lines_instead_of_reading_headers():
    diff = "@@ -2,2 +1,0 @@\n--- a/x\n-+++ b/y\n@@ -9 +8 @@\n-old\n+new\n"
    assert list(hunk_lines(diff)) == [
        ("-", 2, 1, "-- a/x"),
        ("-", 3, 1, "+++ b/y"),
        ("-", 9, 8, "old"),
        ("+", 0, 8, "new"),
    ]


def test_spans():
    assert spans([5, 1, 2, 3, 9, 10]) == [(1, 3), (5, 5), (9, 10)]


def action_script(step):
    """The bash script of a step in action.yml, as the runner would run it."""
    lines = (ROOT / "action.yml").read_text().splitlines()
    start = lines.index(f"    - id: {step}")
    run = lines.index("      run: |", start)
    script = []
    for line in lines[run + 1 :]:
        if line and not line.startswith("        "):
            break
        script.append(line[8:])
    return "\n".join(script) + "\n"


def run_action(clone, tmp_path, event, **env):
    output, summary = tmp_path / "output", tmp_path / "summary"
    output.write_text("")
    base = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_GLOBAL": os.environ["GIT_CONFIG_GLOBAL"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GITHUB_ACTION_PATH": str(ROOT),
        "GITHUB_EVENT_NAME": event,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "CLOBBERCHECK_PYTHON": sys.executable,
        "CLOBBERCHECK_WINDOW": "10",
        "CLOBBERCHECK_MAX_LINES": "100000",
        "CLOBBERCHECK_MAX_COMMITS": "100",
        "CLOBBERCHECK_IGNORE": "",
    }
    done = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", action_script("check")],
        cwd=clone,
        env=base | env,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr, output.read_text()


def shallow_checkout(repo, tmp_path, sha):
    """A clone that has only `sha`, as actions/checkout leaves it by default."""
    clone = tmp_path / "checkout"
    git(tmp_path, "init", "-q", str(clone))
    git(clone, "remote", "add", "origin", repo.as_uri())
    git(clone, "fetch", "-q", "--depth", "1", "origin", sha)
    git(clone, "checkout", "-q", "--detach", sha)
    return clone


def test_action_on_pull_request(repo, tmp_path):
    diverge(repo)
    git(repo, "merge", "-q", "main", "-m", "Merge main")
    commit(repo, {"app.py": APP}, "Tidy app")
    git(repo, "switch", "-q", "main")
    commit(repo, {"other.py": "x = 1\n"}, "feat: other (#14)")
    # GitHub's merge of the pull request into the current base, which actions/checkout checks out.
    git(repo, "merge", "-q", "--no-ff", "pr", "-m", "Merge pr into main")
    merge = git(repo, "rev-parse", "HEAD")
    clone = shallow_checkout(repo, tmp_path, merge)
    code, log, output = run_action(clone, tmp_path, "pull_request", GITHUB_SHA=merge)
    assert code == 1, log
    assert "The clone is shallow: fetching the rest of the history" in log
    assert f"clobbercheck: {merge[:12]} against {merge[:12]}^1: branched off at " in log
    assert output == "result=clobbered\nlines=2\ncommits=1\n"
    code, log, output = run_action(
        clone, tmp_path, "pull_request", GITHUB_SHA=merge, CLOBBERCHECK_ALLOW="#12"
    )
    assert code == 0, log
    assert output == "result=clean\nlines=0\ncommits=0\n"
    # Without an event file there is no pull request to comment on: a warning, nothing sent.
    code, log, _ = run_action(
        clone, tmp_path, "pull_request", GITHUB_SHA=merge, CLOBBERCHECK_COMMENT="true"
    )
    assert code == 1, log
    assert (
        "::warning title=clobbercheck::no comment posted: this is not a pull request event" in log
    )


def test_action_on_push(repo, tmp_path):
    before = git(repo, "rev-parse", "HEAD")
    commit(repo, {"app.py": APP + SHOUT}, "feat: add shout (#12)")
    after = commit(repo, {"app.py": APP}, "feat: something else (#13)", author="bob")
    clone = shallow_checkout(repo, tmp_path, after)
    events = {"CLOBBERCHECK_BEFORE": before, "GITHUB_SHA": after}
    code, log, output = run_action(clone, tmp_path, "push", **events)
    assert code == 1, log
    assert output == "result=clobbered\nlines=2\ncommits=1\n"


def test_action_on_merge_group(repo, tmp_path):
    base, head = queue_group(repo)
    clone = shallow_checkout(repo, tmp_path, head)
    events = {"CLOBBERCHECK_GROUP_BASE": base, "GITHUB_SHA": head, "CLOBBERCHECK_WINDOW": "1"}
    code, log, output = run_action(clone, tmp_path, "merge_group", **events)
    assert code == 1, log
    assert output == "result=clobbered\nlines=2\ncommits=1\n"


def test_action_ignore_input(repo, tmp_path):
    regenerated_lockfile(repo)
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "pr", "-m", "Merge pr into main")
    merge = git(repo, "rev-parse", "HEAD")
    clone = shallow_checkout(repo, tmp_path, merge)
    events = {"GITHUB_SHA": merge, "CLOBBERCHECK_IGNORE": "uv.lock\napp.py"}
    code, log, output = run_action(clone, tmp_path, "pull_request", **events)
    assert code == 0, log
    assert output == "result=clean\nlines=0\ncommits=0\n"


def test_action_needs_base_and_head_on_other_events(repo, tmp_path):
    code, log, _ = run_action(repo, tmp_path, "workflow_dispatch")
    assert code == 2
    assert "set the base and head inputs" in log


def test_action_reports_a_failed_fetch(repo, tmp_path):
    head = git(repo, "rev-parse", "HEAD")
    clone = shallow_checkout(repo, tmp_path, head)
    git(clone, "remote", "set-url", "origin", (tmp_path / "missing").as_uri())
    code, log, _ = run_action(clone, tmp_path, "pull_request", GITHUB_SHA=head)
    assert code == 2
    assert "could not fetch the history; set fetch-depth: 0" in log
