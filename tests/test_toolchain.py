"""Tests for locating the pinned external tools."""

from __future__ import annotations

import json

from t2pbi import toolchain


def test_pinned_copy_wins_over_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "some-tool.cmd").write_text("@echo off\n")
    monkeypatch.setenv("T2PBI_TOOLS_DIR", str(tmp_path))
    monkeypatch.setattr(toolchain.shutil, "which", lambda _name: r"C:\elsewhere\some-tool.cmd")

    assert toolchain.find_node_tool("some-tool") == str(bin_dir / "some-tool.cmd")


def test_falls_back_to_path_then_none(tmp_path, monkeypatch):
    monkeypatch.setenv("T2PBI_TOOLS_DIR", str(tmp_path))  # no node_modules here
    monkeypatch.setattr(toolchain.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert toolchain.find_node_tool("some-tool") == "/usr/bin/some-tool"

    monkeypatch.setattr(toolchain.shutil, "which", lambda _name: None)
    assert toolchain.find_node_tool("some-tool") is None


def test_dotnet_tool_prefers_launcher_then_dll(tmp_path, monkeypatch):
    publish = tmp_path / "my-tool" / "bin" / "publish"
    publish.mkdir(parents=True)
    monkeypatch.setenv("T2PBI_TOOLS_DIR", str(tmp_path))
    monkeypatch.setattr(toolchain.shutil, "which", lambda _name: "/usr/bin/dotnet")
    assert toolchain.find_dotnet_tool("my-tool") is None

    (publish / "my-tool.dll").write_bytes(b"")
    assert toolchain.find_dotnet_tool("my-tool") == ["/usr/bin/dotnet", str(publish / "my-tool.dll")]

    (publish / "my-tool.exe").write_bytes(b"")
    assert toolchain.find_dotnet_tool("my-tool") == [str(publish / "my-tool.exe")]


def test_windows_shims_run_through_cmd():
    assert toolchain.command("x.cmd", "a") == ["cmd", "/c", "x.cmd", "a"]
    assert toolchain.command("/usr/bin/x", "a") == ["/usr/bin/x", "a"]


def _pinned(tmp_path, bins):
    """A tools folder with one pinned npm package declaring ``bins``."""

    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"@ms/some-cli": "1.0.0"}}))
    package = tmp_path / "node_modules" / "@ms" / "some-cli"
    (package / "dist").mkdir(parents=True)
    (package / "dist" / "cli.js").write_text("")
    (package / "package.json").write_text(json.dumps({"name": "@ms/some-cli", "bin": bins}))
    shim = tmp_path / "node_modules" / ".bin" / "some-tool.cmd"
    shim.parent.mkdir(parents=True)
    shim.write_text("@echo off\n")
    return package / "dist" / "cli.js", shim


def test_a_pinned_cli_runs_with_node_so_its_arguments_reach_it_as_given(tmp_path, monkeypatch):
    # Through the .cmd shim, cmd.exe read "|" as a pipe: a lookup for "color|fill" ran "fill".
    entry, shim = _pinned(tmp_path, {"some-tool": "dist/cli.js"})
    monkeypatch.setenv("T2PBI_TOOLS_DIR", str(tmp_path))
    monkeypatch.setattr(toolchain.shutil, "which", lambda name: f"C:/node/{name}.exe" if name == "node" else None)

    assert toolchain.node_entry("some-tool") == entry.resolve()
    assert toolchain.node_entry("other-tool") is None
    assert toolchain.command(str(shim), "search", "color|fill") == ["C:/node/node.exe", str(entry.resolve()), "search", "color|fill"]


def test_a_package_naming_one_script_declares_its_own_name(tmp_path, monkeypatch):
    entry, _shim = _pinned(tmp_path, "dist/cli.js")
    monkeypatch.setenv("T2PBI_TOOLS_DIR", str(tmp_path))
    assert toolchain.node_entry("some-cli") == entry.resolve()


def test_without_node_or_its_script_a_pinned_cli_keeps_its_shim(tmp_path, monkeypatch):
    _entry, shim = _pinned(tmp_path, {"other-name": "dist/cli.js"})
    monkeypatch.setenv("T2PBI_TOOLS_DIR", str(tmp_path))
    monkeypatch.setattr(toolchain.shutil, "which", lambda name: "C:/node/node.exe")
    assert toolchain.command(str(shim), "a") == ["cmd", "/c", str(shim), "a"]
    monkeypatch.setattr(toolchain.shutil, "which", lambda name: None)
    assert toolchain.command(str(shim), "a") == ["cmd", "/c", str(shim), "a"]


def test_a_timeout_ends_the_whole_tool_and_returns(tmp_path):
    """A tool launched through a shim (cmd /c -> its own process) that never finishes: the call
    still returns at its timeout. Before, Python killed only the shim and then waited forever for
    output pipes the tool still held."""

    import subprocess
    import sys
    import time

    import pytest

    tool = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
    )
    argv = [sys.executable, "-c", tool]
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        toolchain.run_tool(argv, timeout=2)
    assert time.monotonic() - started < 30

    # The tools print UTF-8 whatever the console's code page.
    done = toolchain.run_tool([sys.executable, "-c", "import sys; sys.stdout.buffer.write('caf\u00e9'.encode())"], timeout=30)
    assert done.returncode == 0 and done.stdout.strip() == "café"
