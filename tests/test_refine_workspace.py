"""The refinement workspace (git): a baseline, one commit per round, and the return to a round."""

from __future__ import annotations

import subprocess

import pytest

from t2pbi.refine.workspace import Workspace, WorkspaceError


@pytest.fixture
def project_dir(tmp_path):
    (tmp_path / "Book.pbip").write_text("{}", encoding="utf-8")
    page = tmp_path / "Book.Report" / "definition" / "pages" / "p1"
    page.mkdir(parents=True)
    (page / "page.json").write_text('{"name": "p1"}\n', encoding="utf-8")
    (tmp_path / "Book.SemanticModel").mkdir()
    (tmp_path / "unrelated.txt").write_text("not ours", encoding="utf-8")
    return tmp_path


def _tracked(root):
    out = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=True)
    return set(out.stdout.split())


def test_baseline_commits_only_the_project(project_dir):
    ws = Workspace(project_dir / "Book.pbip")
    baseline = ws.init()

    assert baseline and ws.log() == [(baseline, "Baseline: deterministic migration")]
    assert _tracked(project_dir) == {"Book.pbip", "Book.Report/definition/pages/p1/page.json"}
    assert ws.init() == baseline  # idempotent: nothing new to commit


def test_commit_and_revert(project_dir):
    ws = Workspace(project_dir / "Book.pbip")
    ws.init()
    page = project_dir / "Book.Report" / "definition" / "pages" / "p1" / "page.json"

    page.write_text('{"name": "p1", "type": "Tooltip"}\n', encoding="utf-8")
    assert "Tooltip" in ws.diff()
    commit = ws.commit("Make p1 a tooltip page")
    assert commit and ws.log()[0] == (commit, "Make p1 a tooltip page")
    assert ws.commit("nothing changed") is None

    page.write_text("broken", encoding="utf-8")
    new_visual = project_dir / "Book.Report" / "definition" / "pages" / "p1" / "visuals" / "v9" / "visual.json"
    new_visual.parent.mkdir(parents=True)
    new_visual.write_text("{}", encoding="utf-8")
    ws.revert()
    assert "Tooltip" in page.read_text(encoding="utf-8")
    assert not new_visual.exists()
    assert (project_dir / "unrelated.txt").exists()  # never touches what isn't ours


def test_git_commands_refuse_to_run_without_our_repository(project_dir):
    with pytest.raises(WorkspaceError, match="not a t2pbi workspace"):
        Workspace(project_dir / "Book.pbip").commit("x")


def test_the_project_returns_to_a_rounds_files_keeping_the_history(project_dir):
    """The run ends on an earlier round (the latest that opens and validates, or the latest
    assessed): later rounds' files go, uncommitted ones too, and the return is a commit of its own."""

    ws = Workspace(project_dir / "Book.pbip")
    ws.init()
    pages = project_dir / "Book.Report" / "definition" / "pages"
    (pages / "p1" / "page.json").write_text('{"name": "p1", "type": "Tooltip"}', encoding="utf-8")
    best = ws.commit("Round 1: tooltip page")
    (pages / "p1" / "page.json").write_text('{"name": "p1", "type": "Worse"}', encoding="utf-8")
    (pages / "p2").mkdir()
    (pages / "p2" / "page.json").write_text('{"name": "p2"}', encoding="utf-8")
    ws.commit("Round 2: worse")
    (pages / "p1" / "page.json").write_text("uncommitted", encoding="utf-8")
    (pages / "p3").mkdir()
    (pages / "p3" / "page.json").write_text("{}", encoding="utf-8")

    ws.restore(best)
    final = ws.commit("Final: round 1")

    assert "Tooltip" in (pages / "p1" / "page.json").read_text(encoding="utf-8")
    assert not (pages / "p2").exists() and not (pages / "p3").exists()
    assert [subject for _sha, subject in ws.log()][:3] == ["Final: round 1", "Round 2: worse", "Round 1: tooltip page"]
    assert final and ws.diff() == ""


def test_a_commits_build_is_exported_and_its_changes_listed(project_dir, tmp_path_factory):
    """A run's builds (the first pass, the last round) are folders of their own, and each round
    says which files it changed."""

    ws = Workspace(project_dir / "Book.pbip")
    baseline = ws.init()
    page = project_dir / "Book.Report" / "definition" / "pages" / "p1" / "page.json"
    page.write_text('{"name": "p1", "type": "Tooltip"}\n', encoding="utf-8")
    round_1 = ws.commit("Round 1: tooltip page")

    first = ws.export(baseline, tmp_path_factory.mktemp("builds") / "first-pass")

    assert (first / "Book.pbip").is_file() and not (first / "unrelated.txt").exists()
    assert "Tooltip" not in (first / "Book.Report" / "definition" / "pages" / "p1" / "page.json").read_text(encoding="utf-8")
    assert not list(first.glob(".export*"))  # no archive left behind
    assert ws.changed_files(baseline, round_1) == ["Book.Report/definition/pages/p1/page.json"]
    assert "Tooltip" in page.read_text(encoding="utf-8")  # the workspace is as it was


def test_a_snapshot_keeps_uncommitted_work_without_moving_the_branch(project_dir):
    """Crash recovery puts the files back as the last finished step left them: changed, new and
    deleted files alike, its uncommitted work kept, the branch where it was (DEVLOG 2026-12-14)."""

    ws = Workspace(project_dir / "Book.pbip")
    ws.init()
    head = ws.head()
    pages = project_dir / "Book.Report" / "definition" / "pages"
    (pages / "p1" / "page.json").write_text('{"name": "p1", "type": "Tooltip"}', encoding="utf-8")
    (pages / "p2").mkdir()
    (pages / "p2" / "page.json").write_text('{"name": "p2"}', encoding="utf-8")  # a new, untracked file

    snapshot = ws.snapshot()

    assert ws.head() == head and ws.changed("Book.Report")  # the round's work is still uncommitted
    # Then a step half-writes and dies: p1 broken, p2 deleted, a stray p3.
    (pages / "p1" / "page.json").write_text("broken", encoding="utf-8")
    (pages / "p2" / "page.json").unlink()
    (pages / "p3").mkdir()
    (pages / "p3" / "page.json").write_text("{}", encoding="utf-8")

    ws.restore(snapshot)

    assert "Tooltip" in (pages / "p1" / "page.json").read_text(encoding="utf-8")
    assert (pages / "p2" / "page.json").read_text(encoding="utf-8") == '{"name": "p2"}'
    assert not (pages / "p3").exists()
    assert ws.head() == head and ws.changed("Book.Report")
    assert ws.log()[0][1] == "Baseline: deterministic migration"  # no commit made
