"""Drain queue.txt by running one full-auto episode at a time.

The child is interview_helper_mux's blocking orchestrate command. This module
polls that child and never waits inside the bridge loop. Exit 0 removes the
entry. After a failure the same run is resumed with --run-id, up to
``resume_attempts`` times. A plain fallback episode ends the entry and is
recorded as ``fallback``, never as a success. A kill
or a portal restart resumes too, without using up a try. An entry whose videos
can not be used yet, or that needs more disk space, waits in the queue while
others go on.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from portal.config import Settings
from portal.queue_file import read_entries, remove_queue, split_urls, youtube_url

_EXIT_GRACE_SECONDS = 2.0
# Exit codes of the orchestrate command that keep the entry in the queue.
_EXIT_NO_ROOM = 74
_EXIT_TRY_LATER = 75
_EXIT_REJECTED = 2
# The full episode failed and only the plain fallback was made. It ends the entry, but not as a success.
_EXIT_PLAIN = 76
# A kill does not use up a try, but a run that is killed over and over must end.
_MAX_KILLS = 10
_RUN_ID = re.compile(rb"exec_\d+_[0-9a-f]+_\d{8}T\d{6}Z")
_AWS_ENV = {
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_PROFILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_DEFAULT_REGION",
    "AWS_REGION",
}

# The product command stays the orchestrate invocation. This parent records
# the product's exit code and then exits with it, so a later portal process
# can adopt the pid and still read the code after a hard kill.
_FORWARD = """
import subprocess
import sys
from pathlib import Path

exit_file = Path(sys.argv[1])
completed = subprocess.run(sys.argv[2:])
code = completed.returncode
exit_file.write_text(str(code) + "\\n", encoding="utf-8")
raise SystemExit(code if code >= 0 else 128 + (-code))
"""


class _Running:
    pass


RUNNING = _Running()


@dataclass
class _Active:
    url: str
    run_dir: Path
    exit_file: Path
    started_at: str
    process: subprocess.Popen[bytes] | None
    pid: int


@dataclass
class _Settle:
    url: str
    run_dir: Path
    code: int | None
    reason: str
    final: bool = False  # a fault that another try can not change


def child_env() -> dict[str, str]:
    """The product environment. Portal import path and cloud credentials stay here."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in _AWS_ENV and not key.startswith("MUX_")
    }
    env.pop("PYTHONPATH", None)
    return env


class QueueOrchestrator:
    """One child, the head of queue.txt, then a gap before the next head."""

    def __init__(self, settings: Settings, clock=time.monotonic) -> None:
        self.settings = settings
        self._clock = clock
        self._active: _Active | None = None
        self._settle: _Settle | None = None
        self._ready_at: float | None = None
        self._lost_since: float | None = None
        self._missing_logged = False
        self._restore()

    def poll(self) -> bool:
        """Advance one step. True when a URL left the queue."""
        if self._settle is not None:
            return self._finish_settle()
        if self._active is not None:
            observed = self._observe()
            if observed is RUNNING:
                return False
            return self._begin_settle(observed)
        if self._ready_at is not None and self._clock() < self._ready_at:
            return False
        self._ready_at = None
        return self._start_head()

    def stop(self) -> None:
        """End the child because the portal is stopping. The URL stays queued."""
        if self._settle is not None:
            self._finish_settle()
            return
        active = self._active
        if active is None:
            return
        observed = self._observe()
        if observed is not RUNNING:
            self._begin_settle(observed)
            return
        code = self._kill(active)
        self._remember(active.url, run_id=self._run_id(active.url, active.run_dir))
        self._write_result(
            active.run_dir,
            url=active.url,
            code=code,
            reason="portal stopped",
            outcome="interrupted",
            removed=False,
        )
        self._clear_current()
        self._active = None
        print(f"Full-auto interrupted: {active.url}", flush=True)

    def _start_head(self) -> bool:
        """Start the first entry that is not waiting for a later try."""
        now = time.time()
        entries = read_entries(self.settings.queue_text_file)
        held = self._drop_old_retries({entry[0] for entry in entries})
        for url, _title, _lookup, fraction in entries:
            state = held.get(url) or {}
            if float(state.get("not_before") or 0) > now:
                continue
            if not all(youtube_url(part) for part in split_urls(url)):
                run_dir = self._make_run_dir(url)
                self._write_request(run_dir, url, argv=[], started_at=_now(), fraction=fraction)
                _touch(run_dir / "stdout.log")
                _touch(run_dir / "stderr.log")
                self._settle = _Settle(url, run_dir, None, "not a YouTube URL", final=True)
                return self._finish_settle()
            python = self._python()
            if python is None:
                self._log_missing()
                return False
            return self._spawn(url, python, fraction, state)
        return False

    def _spawn(self, url: str, python: Path, fraction: float | None, state: dict) -> bool:
        run_dir = self._make_run_dir(url)
        exit_file = run_dir / "exit_code.txt"
        run_id = str(state.get("run_id") or "")
        if run_id and not (self.settings.product_dir / "ASSETS" / "executions" / run_id).is_dir():
            run_id = ""
        argv = [str(python), "-m", "interview_mux", "orchestrate", "--mode", "full-auto"]
        if run_id:
            argv += ["--run-id", run_id]
            if int(state.get("failures") or 0) >= self.settings.resume_attempts:
                argv.append("--finish-plain")
        else:
            for part in split_urls(url):
                argv += ["--url", youtube_url(part) or part]
        started_at = _now()
        self._write_request(run_dir, url, argv, started_at, fraction=fraction, hand_over=not run_id)
        stdout = (run_dir / "stdout.log").open("wb")
        stderr = (run_dir / "stderr.log").open("wb")
        try:
            process = subprocess.Popen(
                [sys.executable, "-c", _FORWARD, str(exit_file), *argv],
                cwd=self.settings.product_dir,
                env=child_env(),
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
        except OSError as exc:
            self._settle = _Settle(url, run_dir, None, f"failed to start: {exc}", final=True)
            return self._finish_settle()
        finally:
            stdout.close()
            stderr.close()
        active = _Active(url, run_dir, exit_file, started_at, process, process.pid)
        self._active = active
        self._lost_since = None
        self._write_current(active)
        print(f"Full-auto {'resumed ' + run_id if run_id else 'started'}: {url}", flush=True)
        return False

    def _begin_settle(self, code: int | None) -> bool:
        active = self._active
        if active is None:
            return False
        self._active = None
        self._settle = _Settle(active.url, active.run_dir, code, _reason(code))
        return self._finish_settle()

    def _finish_settle(self) -> bool:
        settle = self._settle
        if settle is None:
            return False
        if settle.code != 0 and not settle.final and self._keep_for_later(settle):
            return False
        outcome = remove_queue(self.settings.queue_text_file, settle.url)
        if outcome == "busy":
            return False
        self._write_result(
            settle.run_dir,
            url=settle.url,
            code=settle.code,
            reason=settle.reason,
            outcome={0: "success", _EXIT_PLAIN: "fallback"}.get(settle.code, "failed"),
            removed=outcome == "removed",
        )
        self._forget(settle.url)
        self._settle = None
        self._clear_current()
        self._ready_at = self._clock() + float(self.settings.orchestrate_gap_seconds)
        if settle.code == 0:
            print(f"Full-auto completed: {settle.url}", flush=True)
        else:
            print(f"Full-auto failed: {settle.url} ({settle.reason})", flush=True)
        return True

    def _keep_for_later(self, settle: _Settle) -> bool:
        """Leave a failed entry queued when another try is due. False ends it."""
        code = settle.code
        if code in {_EXIT_REJECTED, _EXIT_PLAIN}:
            return False
        state = self._read_retries().get(settle.url) or {}
        run_id = self._run_id(settle.url, settle.run_dir)
        # The forwarding parent reports a killed child as 128 plus the signal.
        killed = code is None or code < 0 or code in {130, 137, 143}
        failures, kills, hold = int(state.get("failures") or 0), int(state.get("kills") or 0), 0.0
        if code == _EXIT_NO_ROOM:
            hold, what = self.settings.retry_hold_seconds, "waits for disk space"
        elif killed:
            kills, what = kills + 1, "was killed and will continue"
            if kills > _MAX_KILLS:
                return False
        else:
            failures += 1
            what = f"failed ({settle.reason}), try {failures} of {self.settings.resume_attempts}"
            # A run that exists is resumed that many times. Without one, only the download failed.
            if failures > self.settings.resume_attempts - (0 if run_id else 1):
                return False
            # A resumed run waits too: a service that is down needs time to come back.
            hold = failures * self.settings.resume_wait_seconds if run_id else self.settings.retry_hold_seconds
        self._remember(
            settle.url, run_id=run_id, failures=failures, kills=kills, not_before=time.time() + hold if hold else 0
        )
        self._write_result(
            settle.run_dir,
            url=settle.url,
            code=code,
            reason=settle.reason,
            outcome="retry",
            removed=False,
        )
        self._settle = None
        self._clear_current()
        self._ready_at = self._clock() + float(self.settings.orchestrate_gap_seconds)
        print(f"Full-auto {what}: {settle.url}", flush=True)
        return True

    def _run_id(self, url: str, run_dir: Path) -> str:
        """The run this child worked on, from its own output or an earlier try."""
        for name in ("stdout.log", "stderr.log"):
            try:
                with (run_dir / name).open("rb") as handle:
                    found = _RUN_ID.search(handle.read())
            except OSError:
                continue
            if found:
                return found.group().decode()
        return str((self._read_retries().get(url) or {}).get("run_id") or "")

    def _retries_path(self) -> Path:
        return self._dir() / "retries.json"

    def _read_retries(self) -> dict[str, dict]:
        try:
            data = json.loads(self._retries_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}

    def _write_retries(self, data: dict[str, dict]) -> None:
        path = self._retries_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temporary.replace(path)

    def _remember(self, url: str, **fields: object) -> None:
        data = self._read_retries()
        data[url] = {**(data.get(url) or {}), **fields}
        self._write_retries(data)

    def _drop_old_retries(self, queued: set[str]) -> dict[str, dict]:
        """An entry that left the queue by hand must not continue its old run later."""
        data = self._read_retries()
        kept = {url: state for url, state in data.items() if url in queued}
        if kept != data and self.settings.queue_text_file.is_file():
            self._write_retries(kept)
        return kept

    def _forget(self, url: str) -> None:
        data = self._read_retries()
        if data.pop(url, None) is not None:
            self._write_retries(data)

    def _observe(self) -> int | None | _Running:
        active = self._active
        if active is None:
            return RUNNING
        if active.process is not None:
            status = active.process.poll()
            if status is None:
                self._lost_since = None
                return RUNNING
            return self._code_after_exit(status)
        try:
            waited, raw = os.waitpid(active.pid, os.WNOHANG)
        except ChildProcessError:
            if _alive(active.pid):
                self._lost_since = None
                return RUNNING
            return self._code_after_exit(None)
        if waited == 0:
            self._lost_since = None
            return RUNNING
        return self._code_after_exit(_decode_wait(raw))

    def _code_after_exit(self, status: int | None) -> int | None | _Running:
        active = self._active
        if active is None:
            return status
        file_code = _read_exit_file(active.exit_file)
        if file_code is not None:
            return file_code
        if status is not None and status < 0:
            return status
        if self._grace_waiting():
            return RUNNING
        return status

    def _grace_waiting(self) -> bool:
        now = self._clock()
        if self._lost_since is None:
            self._lost_since = now
            return True
        return now - self._lost_since < _EXIT_GRACE_SECONDS

    def _restore(self) -> None:
        path = self._current_path()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            active = _Active(
                url=str(data["url"]),
                run_dir=Path(str(data["run_dir"])),
                exit_file=Path(str(data["exit_file"])),
                started_at=str(data.get("started_at") or ""),
                process=None,
                pid=int(data["pid"]),
            )
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            path.unlink(missing_ok=True)
            return
        self._active = active
        observed = self._observe()
        if observed is RUNNING:
            print(f"Adopted full-auto: {active.url}", flush=True)
            return
        self._begin_settle(observed)

    def _kill(self, active: _Active) -> int | None:
        pid = active.process.pid if active.process is not None else active.pid
        _signal_tree(pid, signal.SIGTERM)
        if active.process is not None:
            try:
                return active.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _signal_tree(pid, signal.SIGKILL)
                return active.process.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.05)
        if _alive(pid):
            _signal_tree(pid, signal.SIGKILL)
        try:
            waited, raw = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return None
        if waited == 0:
            return None
        return _decode_wait(raw)

    def _python(self) -> Path | None:
        path = self._python_path()
        if path.is_file() and os.access(path, os.X_OK):
            return path
        return None

    def _python_path(self) -> Path:
        return self.settings.product_dir / ".venv" / "bin" / "python"

    def _log_missing(self) -> None:
        if self._missing_logged:
            return
        self._missing_logged = True
        print(
            f"Product python is missing: {self._python_path()}. The queue was left unchanged.",
            flush=True,
        )

    def _make_run_dir(self, url: str) -> Path:
        urls = split_urls(url)
        canonical = youtube_url(urls[0]) if urls else None
        ident = canonical.split("v=", 1)[1] if canonical and "v=" in canonical else "invalid"
        if len(urls) > 1:
            ident += f"-and-{len(urls) - 1}-more"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = self._dir() / f"{stamp}-{ident}-{uuid4().hex[:6]}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _dir(self) -> Path:
        path = self.settings.orchestrations_dir
        if not path.is_absolute():
            path = self.settings.root / path
        return path

    def _current_path(self) -> Path:
        return self._dir() / "current.json"

    def _write_current(self, active: _Active) -> None:
        payload = {
            "pid": active.pid,
            "url": active.url,
            "run_dir": str(active.run_dir),
            "exit_file": str(active.exit_file),
            "started_at": active.started_at,
        }
        path = self._current_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary.replace(path)

    def _clear_current(self) -> None:
        self._current_path().unlink(missing_ok=True)

    def _write_request(
        self,
        run_dir: Path,
        url: str,
        argv: list[str],
        started_at: str,
        fraction: float | None,
        hand_over: bool = True,
    ) -> None:
        from portal.fraction import read_product_default

        kept = fraction if fraction is not None else read_product_default(self.settings.product_dir)
        urls = split_urls(url)
        payload = {
            "url": url,
            "argv": argv,
            "cwd": str(self.settings.product_dir),
            "started_at": started_at,
            "ideal_fraction_of_source": kept,
        }
        (run_dir / "request.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if not hand_over:
            return  # a resumed run already has its share
        intake = {"url": urls[0] if urls else url, "ideal_fraction_of_source": kept}
        if len(urls) > 1:
            intake["urls"] = urls
        drop = self.settings.product_dir / "ASSETS" / "portal_intake.json"
        drop.parent.mkdir(parents=True, exist_ok=True)
        temporary = drop.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(intake, indent=2),
            encoding="utf-8",
        )
        temporary.replace(drop)

    def _write_result(
        self,
        run_dir: Path,
        *,
        url: str,
        code: int | None,
        reason: str,
        outcome: str,
        removed: bool,
    ) -> None:
        run_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "url": url,
            "outcome": outcome,
            "returncode": code,
            "signal": _signal_name(code),
            "reason": reason,
            "ended_at": _now(),
            "removed_from_queue": removed,
        }
        (run_dir / "result.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reason(code: int | None) -> str:
    if code is None:
        return "child ended without an exit code"
    if code == 0:
        return "completed"
    if code == 1:
        return "incomplete run or download failure"
    if code == _EXIT_REJECTED:
        return "command rejected"
    if code == _EXIT_PLAIN:
        return "full episode failed, only a plain fallback was made"
    if code == _EXIT_NO_ROOM:
        return "not enough disk space"
    if code == _EXIT_TRY_LATER:
        return "no usable video right now"
    if code < 0:
        return f"killed by signal {_signal_name(code)}"
    return f"exited with status {code}"


def _signal_name(code: int | None) -> str | None:
    if code is None or code >= 0:
        return None
    try:
        return signal.Signals(-code).name
    except ValueError:
        return f"SIG{-code}"


def _read_exit_file(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _decode_wait(status: int) -> int:
    if os.WIFEXITED(status):
        return int(os.WEXITSTATUS(status))
    if os.WIFSIGNALED(status):
        return -int(os.WTERMSIG(status))
    return 1


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_tree(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
