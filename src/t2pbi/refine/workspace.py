"""The migrated project as a git repository: a baseline commit, then one commit per accepted fix.

Every change the refinement agent makes is reviewable (``git log``, ``git diff``) and reversible,
and a rejected change is undone by resetting to the last commit, so the project on disk is always
at the last good state. Only the project's own files are tracked (``<name>.pbip``, the
``.Report`` and ``.SemanticModel`` folders, ``.gitignore``) — never anything else that happens to
be in the output folder. Commits use a neutral ``t2pbi`` identity and fixed line endings, and
never touch the user's git configuration.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

_IDENTITY = ["-c", "user.name=t2pbi", "-c", "user.email=t2pbi@localhost", "-c", "core.autocrlf=false"]


class WorkspaceError(RuntimeError):
    """A git command failed."""


class Workspace:
    def __init__(self, pbip_path: str | Path) -> None:
        pbip = Path(pbip_path)
        self.root = pbip.parent
        name = pbip.stem
        self.tracked = [f"{name}.pbip", f"{name}.Report", f"{name}.SemanticModel", ".gitignore"]

    @property
    def exists(self) -> bool:
        return (self.root / ".git").is_dir()

    def init(self, message: str = "Baseline: deterministic migration") -> str:
        """Create the repository (if needed) and commit the project as it is; returns the commit."""

        if not self.exists:
            self._git("init", "--quiet")
        return self.commit(message) or self.head()

    def commit(self, message: str) -> str | None:
        """Commit the project's current files; returns the new commit, or None if nothing changed."""

        self._require()
        self._git("add", "--all", "--", *[p for p in self.tracked if (self.root / p).exists()])
        if not self._git("status", "--porcelain", "--", *self.tracked).strip():
            return None
        self._git("commit", "--quiet", "-m", message)
        return self.head()

    def revert(self) -> None:
        """Throw away every uncommitted change to the project (back to the last commit)."""

        self._require()
        self._git("reset", "--quiet", "--hard", "HEAD")
        self._git("clean", "--quiet", "-fd", "--", *self.tracked)

    def committed(self, path: str | Path) -> str | None:
        """A project file's text at the last commit, or None if it wasn't in it."""

        self._require()
        relative = Path(path).resolve().relative_to(self.root.resolve()).as_posix()
        try:
            return self._git("show", f"HEAD:{relative}")
        except WorkspaceError:
            return None

    def changed(self, path: str) -> bool:
        """Whether anything under ``path`` (relative to the project) differs from the last commit."""

        self._require()
        return bool(self._git("status", "--porcelain", "--", path).strip())

    @property
    def model_folder(self) -> str:
        return self.tracked[2]

    @property
    def report_folder(self) -> str:
        return self.tracked[1]

    def head(self) -> str:
        return self._git("rev-parse", "--short", "HEAD").strip()

    def restore(self, commit: str) -> None:
        """Make the project's files what they were at ``commit``, uncommitted changes and later
        commits' files included, keeping the history: commit the result to record the return."""

        self._require()
        self.revert()
        added = self._git("diff", "--name-only", "--diff-filter=A", commit, "HEAD", "--", *self.tracked)
        for path in added.splitlines():
            if not path.strip():
                continue
            file = self.root / path.strip()
            file.unlink(missing_ok=True)
            for folder in file.parents:  # and the folders it leaves empty (a new page's)
                if folder == self.root or any(folder.iterdir()):
                    break
                folder.rmdir()
        self._git("checkout", commit, "--", *[p for p in self.tracked if self._in(commit, p)])

    def snapshot(self) -> str:
        """The project's files as they are now, new ones included, as a commit object that no
        branch points to: HEAD and the branch don't move, so what changed since the last commit
        stays what it was. :meth:`restore` brings the files back to it. Kept under a ref so git
        doesn't prune it. Crash recovery restores the last one (t2pbi.graph.nodes.recover)."""

        import os
        import tempfile

        self._require()
        handle, index = tempfile.mkstemp(prefix="t2pbi-index-")
        os.close(handle)
        os.unlink(index)  # git creates it
        try:
            env = {"GIT_INDEX_FILE": index}
            self._git("read-tree", "HEAD", env=env)
            self._git("add", "--all", "--", *[p for p in self.tracked if (self.root / p).exists()], env=env)
            tree = self._git("write-tree", env=env).strip()
        finally:
            Path(index).unlink(missing_ok=True)
        commit = self._git("commit-tree", tree, "-p", "HEAD", "-m", "t2pbi snapshot").strip()
        self._git("update-ref", "refs/t2pbi/snapshot", commit)
        return commit[:12]

    def _in(self, commit: str, path: str) -> bool:
        return bool(self._git("ls-tree", "--name-only", commit, "--", path).strip())

    def diff(self) -> str:
        """Uncommitted changes, as a unified diff."""

        self._require()
        return self._git("diff", "HEAD", "--", *self.tracked)

    def log(self) -> list[tuple[str, str]]:
        """(commit, subject) pairs, newest first."""

        self._require()
        out = self._git("log", "--format=%h%x09%s")
        return [tuple(line.split("\t", 1)) for line in out.splitlines() if "\t" in line]

    def changed_files(self, before: str, after: str) -> list[str]:
        """The project's files that differ between two commits (paths relative to the project)."""

        self._require()
        out = self._git("diff", "--name-only", before, after, "--", *self.tracked)
        return [line.strip() for line in out.splitlines() if line.strip()]

    def export(self, commit: str, destination: str | Path) -> Path:
        """Write the project's files as they were at ``commit`` into ``destination`` (a folder that
        opens in Power BI Desktop on its own), leaving the workspace as it is."""

        self._require()
        dest = Path(destination)
        dest.mkdir(parents=True, exist_ok=True)
        archive = dest / ".export.tar"
        self._git("archive", "--format=tar", f"--output={archive.resolve()}", commit, "--",
                  *[p for p in self.tracked if self._in(commit, p)])
        import tarfile

        with tarfile.open(archive) as tar:
            tar.extractall(dest, filter="data")
        archive.unlink()
        return dest

    def _require(self) -> None:
        # Never run git here without our own repository: it would act on any enclosing one.
        if not self.exists:
            raise WorkspaceError(f"{self.root} is not a t2pbi workspace (call init first)")

    def _git(self, *args: str, env: dict[str, str] | None = None) -> str:
        import os

        proc = subprocess.run(
            ["git", "-C", str(self.root), *_IDENTITY, *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            env={**os.environ, **env} if env else None,
        )
        if proc.returncode != 0:
            raise WorkspaceError(f"git {args[0]} failed: {proc.stderr.strip()[:300]}")
        return proc.stdout
