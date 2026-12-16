"""Controlling a run from outside its process (t2pbi.control, the supervisor UI, 2026-12-15): its
heartbeat says it is alive, a stop request interrupts it as Ctrl+C does, a pause request waits for
the graph's next pause point."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta

from t2pbi import control


def test_the_heartbeat_says_a_run_is_alive_then_how_it_ended(tmp_path):
    with control.Heartbeat(tmp_path, "migrate", beat=0.05) as heartbeat:
        info = control.process_info(tmp_path)
        assert info["command"] == "migrate" and info["pid"] > 0 and control.is_running(info)
        heartbeat.exit_code = 3

    info = control.process_info(tmp_path)
    assert info["exit_code"] == 3 and info["ended"] and not control.is_running(info)
    assert json.loads((tmp_path / ".t2pbi" / "process.json").read_text(encoding="utf-8")) == info


def test_a_beat_that_stopped_means_the_process_has_gone():
    """A crash or a reboot ends no record: the beat going stale is what says so."""

    old = (datetime.now(UTC) - timedelta(seconds=control.FRESH + 5)).isoformat()
    assert not control.is_running({"pid": 1, "beat": old})
    assert control.is_running({"pid": 1, "beat": datetime.now(UTC).isoformat()})
    assert not control.is_running(None) and not control.is_running({"pid": 1})


def test_a_stop_request_interrupts_the_run_once(tmp_path):
    interrupted = threading.Event()
    calls = []

    def interrupt() -> None:
        calls.append(1)
        interrupted.set()

    with control.Heartbeat(tmp_path, "resume", beat=0.02, interrupt=interrupt) as heartbeat:
        control.request_stop(tmp_path)
        assert interrupted.wait(5)
        assert heartbeat.stopped_by_request
    assert calls == [1] and not (tmp_path / ".t2pbi" / control.STOP_REQUEST).exists()


def test_an_old_stop_request_is_not_for_a_new_process(tmp_path):
    control.request_stop(tmp_path)
    with control.Heartbeat(tmp_path, "migrate", beat=0.02, interrupt=lambda: (_ for _ in ()).throw(AssertionError)):
        pass
    assert not (tmp_path / ".t2pbi" / control.STOP_REQUEST).exists()


def test_pause_requests(tmp_path):
    assert not control.pause_requested(tmp_path)
    control.request_pause(tmp_path)
    assert control.pause_requested(tmp_path)
    control.request_stop(tmp_path)
    control.clear_requests(tmp_path)
    assert not control.pause_requested(tmp_path) and not (tmp_path / ".t2pbi" / control.STOP_REQUEST).exists()
