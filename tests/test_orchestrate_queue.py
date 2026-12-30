from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from portal.orchestrate_queue import QueueOrchestrator
from portal.queue_file import append_queue, remove_queue
from tests.test_bridge import settings

WATCH = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
OTHER = "https://www.youtube.com/watch?v=jNQXAC9IVRw"

_STUB = """#!/bin/sh
echo stub-stdout
if [ -n "${STUB_RUN-}" ]; then
  mkdir -p "ASSETS/executions/$STUB_RUN"
  echo "Created $STUB_RUN"
fi
echo stub-stderr >&2
{
  echo "ARGV:$*"
  echo "PYTHONPATH=${PYTHONPATH-}"
  echo "AWS_ACCESS_KEY_ID=${AWS_ACCESS_KEY_ID-}"
  echo "MUX_FRESH=${MUX_FRESH-}"
  echo "PWD:$(pwd)"
} >> "$STUB_REPORT"
if [ -n "${STUB_SLEEP-}" ]; then
  sleep "$STUB_SLEEP"
fi
exit "${STUB_EXIT:-0}"
"""


def _cfg(tmp_path, *, gap: float = 0):
    cfg = settings(tmp_path)
    return replace(
        cfg,
        orchestrations_dir=tmp_path / "orchestrations",
        orchestrate_gap_seconds=gap,
        resume_wait_seconds=0,
    )


def _install_stub(cfg) -> Path:
    python = cfg.product_dir / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text(_STUB, encoding="utf-8")
    python.chmod(0o755)
    return python


def _report(tmp_path) -> Path:
    return tmp_path / "stub-report.txt"


def _runs(cfg) -> list[Path]:
    root = cfg.orchestrations_dir
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir())


def _result(cfg) -> dict:
    runs = _runs(cfg)
    assert len(runs) == 1
    return json.loads((runs[0] / "result.json").read_text(encoding="utf-8"))


def _wait_until(predicate, timeout: float = 5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _finish(orch: QueueOrchestrator, cfg, url: str) -> None:
    assert _wait_until(
        lambda: orch.poll() and url not in cfg.queue_text_file.read_text(encoding="utf-8")
    )


def test_remove_queue_drops_one_video_and_keeps_the_rest(tmp_path):
    path = tmp_path / "queue.txt"
    assert append_queue(path, WATCH)
    assert append_queue(path, OTHER)
    from portal.queue_file import set_title

    assert set_title(path, OTHER, "Me at the zoo")
    assert remove_queue(path, "https://youtu.be/dQw4w9WgXcQ") == "removed"
    assert path.read_text(encoding="utf-8") == OTHER + "\tMe at the zoo\n"
    assert remove_queue(path, WATCH) == "absent"


def test_success_removes_the_url_and_records_the_command(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("PYTHONPATH", "/portal/src")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA-PORTAL")
    monkeypatch.setenv("MUX_FRESH", "1")
    cfg.queue_text_file.write_text(WATCH + "\tRick\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        _finish(orch, cfg, WATCH)
    finally:
        orch.stop()
    assert cfg.queue_text_file.read_text(encoding="utf-8") == ""
    run = _runs(cfg)[0]
    request = json.loads((run / "request.json").read_text(encoding="utf-8"))
    assert request["argv"] == [
        str(cfg.product_dir / ".venv" / "bin" / "python"),
        "-m",
        "interview_mux",
        "orchestrate",
        "--mode",
        "full-auto",
        "--url",
        WATCH,
    ]
    assert request["cwd"] == str(cfg.product_dir)
    assert (run / "stdout.log").read_text(encoding="utf-8").strip() == "stub-stdout"
    assert (run / "stderr.log").read_text(encoding="utf-8").strip() == "stub-stderr"
    result = _result(cfg)
    assert result["outcome"] == "success"
    assert result["returncode"] == 0
    assert result["reason"] == "completed"
    assert result["removed_from_queue"] is True
    report = _report(tmp_path).read_text(encoding="utf-8")
    assert "PYTHONPATH=\n" in report
    assert "AWS_ACCESS_KEY_ID=\n" in report
    assert "MUX_FRESH=\n" in report
    assert f"PWD:{cfg.product_dir}" in report
    assert not (cfg.orchestrations_dir / "current.json").exists()


RUN = "exec_7_0f2ada2f_20261103T020000Z"


def _commands(tmp_path) -> list[str]:
    lines = _report(tmp_path).read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.startswith("ARGV:")]


def _outcomes(cfg) -> list[str]:
    results = [json.loads((run / "result.json").read_text(encoding="utf-8")) for run in _runs(cfg)]
    return [item["outcome"] for item in sorted(results, key=lambda item: item["ended_at"])]


def test_a_failed_run_is_resumed_and_the_last_try_may_be_plain(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("STUB_EXIT", "1")
    monkeypatch.setenv("STUB_RUN", RUN)
    cfg.queue_text_file.write_text(WATCH + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        _finish(orch, cfg, WATCH)
        for _ in range(5):
            assert orch.poll() is False
    finally:
        orch.stop()
    assert cfg.queue_text_file.read_text(encoding="utf-8") == ""
    commands = _commands(tmp_path)
    assert len(commands) == 4
    assert commands[0].endswith(f"--url {WATCH}")
    assert commands[1].endswith(f"--run-id {RUN}") and commands[2] == commands[1]
    assert commands[3].endswith(f"--run-id {RUN} --finish-plain")
    assert _outcomes(cfg) == ["retry", "retry", "retry", "failed"]
    assert not json.loads((cfg.orchestrations_dir / "retries.json").read_text(encoding="utf-8"))


def test_a_plain_fallback_ends_the_entry_but_is_not_a_success(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("STUB_EXIT", "76")
    monkeypatch.setenv("STUB_RUN", RUN)
    cfg.queue_text_file.write_text(WATCH + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        _finish(orch, cfg, WATCH)
    finally:
        orch.stop()
    assert cfg.queue_text_file.read_text(encoding="utf-8") == ""
    assert len(_commands(tmp_path)) == 1
    result = _result(cfg)
    assert (result["outcome"], result["returncode"], result["removed_from_queue"]) == ("fallback", 76, True)
    assert "Full-auto failed" in capsys.readouterr().out


def test_a_killed_run_continues_without_using_a_try(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("STUB_SLEEP", "30")
    monkeypatch.setenv("STUB_RUN", RUN)
    cfg.queue_text_file.write_text(WATCH + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        assert orch.poll() is False
        assert _wait_until(lambda: _report(tmp_path).is_file() and _commands(tmp_path))
        current = json.loads((cfg.orchestrations_dir / "current.json").read_text(encoding="utf-8"))
        monkeypatch.setenv("STUB_SLEEP", "")
        os.killpg(int(current["pid"]), signal.SIGKILL)
        assert _wait_until(lambda: orch.poll() is False and "retries.json" in os.listdir(cfg.orchestrations_dir))
        state = json.loads((cfg.orchestrations_dir / "retries.json").read_text(encoding="utf-8"))
        assert (state[WATCH]["failures"], state[WATCH]["run_id"]) == (0, RUN)
        _finish(orch, cfg, WATCH)
    finally:
        orch.stop()
    assert _commands(tmp_path)[1].endswith(f"--run-id {RUN}")
    assert _outcomes(cfg) == ["retry", "success"]


def test_a_video_that_is_not_ready_waits_while_the_next_runs(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("STUB_EXIT", "75")
    cfg.queue_text_file.write_text(WATCH + "\n" + OTHER + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        assert orch.poll() is False
        monkeypatch.setenv("STUB_EXIT", "0")
        _finish(orch, cfg, OTHER)
        assert orch.poll() is False
        assert cfg.queue_text_file.read_text(encoding="utf-8") == WATCH + "\n"
        assert len(_commands(tmp_path)) == 2
    finally:
        orch.stop()


def test_a_full_disk_never_uses_up_the_entry(tmp_path, monkeypatch):
    cfg = replace(_cfg(tmp_path), retry_hold_seconds=0)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("STUB_EXIT", "74")
    cfg.queue_text_file.write_text(WATCH + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        assert _wait_until(lambda: orch.poll() or len(_runs(cfg)) > 5)
        assert cfg.queue_text_file.read_text(encoding="utf-8") == WATCH + "\n"
    finally:
        orch.stop()


def test_a_group_is_one_command_with_every_link_in_order(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    group = f"{OTHER} {WATCH}"
    append_queue(cfg.queue_text_file, group, fraction=0.5)
    orch = QueueOrchestrator(cfg)
    try:
        _finish(orch, cfg, group)
    finally:
        orch.stop()
    assert _commands(tmp_path)[0].endswith(f"--url {OTHER} --url {WATCH}")
    intake = json.loads((cfg.product_dir / "ASSETS" / "portal_intake.json").read_text(encoding="utf-8"))
    assert intake == {"url": OTHER, "urls": [OTHER, WATCH], "ideal_fraction_of_source": 0.5}


def test_the_next_url_waits_through_the_gap(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, gap=5)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    cfg.queue_text_file.write_text(WATCH + "\n" + OTHER + "\n", encoding="utf-8")
    clock = {"now": 0.0}
    orch = QueueOrchestrator(cfg, clock=lambda: clock["now"])
    try:
        assert orch.poll() is False
        assert _wait_until(lambda: orch._active is not None and orch._active.process.poll() is not None)
        assert orch.poll() is True
        assert cfg.queue_text_file.read_text(encoding="utf-8").splitlines() == [OTHER]
        assert orch.poll() is False
        assert _report(tmp_path).read_text(encoding="utf-8").count("ARGV:") == 1
        clock["now"] = 5
        assert orch.poll() is False
        assert _wait_until(lambda: _report(tmp_path).read_text(encoding="utf-8").count("ARGV:") == 2)
    finally:
        orch.stop()


def test_a_missing_product_python_leaves_the_queue(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    cfg.product_dir.mkdir(parents=True)
    cfg.queue_text_file.write_text(WATCH + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    assert orch.poll() is False
    assert orch.poll() is False
    assert cfg.queue_text_file.read_text(encoding="utf-8") == WATCH + "\n"
    assert not cfg.orchestrations_dir.exists() or _runs(cfg) == []
    text = capsys.readouterr().out
    assert text.count("Product python is missing") == 1


def test_stopping_the_portal_leaves_the_url(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("STUB_SLEEP", "30")
    cfg.queue_text_file.write_text(WATCH + "\tRick\n" + OTHER + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    assert orch.poll() is False
    assert _wait_until(lambda: orch._active is not None)
    pid = orch._active.pid
    orch.stop()
    assert cfg.queue_text_file.read_text(encoding="utf-8") == WATCH + "\tRick\n" + OTHER + "\n"
    result = _result(cfg)
    assert result["outcome"] == "interrupted"
    assert result["reason"] == "portal stopped"
    assert result["removed_from_queue"] is False
    assert not (cfg.orchestrations_dir / "current.json").exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_living_pid_is_adopted(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    report = _report(tmp_path)
    monkeypatch.setenv("STUB_REPORT", str(report))
    cfg.queue_text_file.write_text(WATCH + "\n" + OTHER + "\n", encoding="utf-8")
    run_dir = cfg.orchestrations_dir / "adopted"
    run_dir.mkdir(parents=True)
    exit_file = run_dir / "exit_code.txt"
    sleeper = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 30"],
        start_new_session=True,
    )
    current = {
        "pid": sleeper.pid,
        "url": WATCH,
        "run_dir": str(run_dir),
        "exit_file": str(exit_file),
        "started_at": "2026-11-03T00:00:00+00:00",
    }
    cfg.orchestrations_dir.mkdir(parents=True, exist_ok=True)
    (cfg.orchestrations_dir / "current.json").write_text(json.dumps(current), encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        assert orch.poll() is False
        assert cfg.queue_text_file.read_text(encoding="utf-8").startswith(WATCH)
        assert not report.exists()
        exit_file.write_text("0\n", encoding="utf-8")
        os.kill(sleeper.pid, signal.SIGKILL)
        sleeper.wait(timeout=5)
        assert orch.poll() is True
    finally:
        orch.stop()
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)
    assert cfg.queue_text_file.read_text(encoding="utf-8") == OTHER + "\n"
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert result["outcome"] == "success"
    assert result["returncode"] == 0
    assert result["removed_from_queue"] is True
    assert not report.exists()


def test_a_line_that_is_not_youtube_is_removed_without_the_product(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    cfg.queue_text_file.write_text("not-a-video\n" + WATCH + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    try:
        assert orch.poll() is True
        assert cfg.queue_text_file.read_text(encoding="utf-8") == WATCH + "\n"
        assert not _report(tmp_path).exists()
        failed = _result(cfg)
        assert failed["outcome"] == "failed"
        assert failed["reason"] == "not a YouTube URL"
        assert failed["removed_from_queue"] is True
    finally:
        orch.stop()


def test_a_failed_run_waits_before_it_is_resumed(tmp_path, monkeypatch):
    cfg = replace(_cfg(tmp_path), resume_wait_seconds=300)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    monkeypatch.setenv("STUB_EXIT", "1")
    monkeypatch.setenv("STUB_RUN", RUN)
    cfg.queue_text_file.write_text(WATCH + "\n", encoding="utf-8")
    orch = QueueOrchestrator(cfg)
    retries = cfg.orchestrations_dir / "retries.json"
    try:
        assert _wait_until(lambda: orch.poll() or retries.is_file())
        state = json.loads(retries.read_text(encoding="utf-8"))[WATCH]
        assert 290 < state["not_before"] - time.time() <= 300
        for _ in range(3):
            orch.poll()
        assert len(_commands(tmp_path)) == 1
        cfg.queue_text_file.write_text("", encoding="utf-8")  # taken out by hand
        orch.poll()
        assert json.loads(retries.read_text(encoding="utf-8")) == {}
    finally:
        orch.stop()


def test_the_run_id_is_found_after_a_long_download_log(tmp_path):
    cfg = _cfg(tmp_path)
    run_dir = tmp_path / "attempt"
    run_dir.mkdir()
    (run_dir / "stdout.log").write_bytes(b"[download] 1%\r" * 200_000 + RUN.encode())
    assert QueueOrchestrator(cfg)._run_id(WATCH, run_dir) == RUN
