"""The long-running process. It owns the local queue and refreshes the site."""

from __future__ import annotations

import signal
import sys
import time
from uuid import uuid4

from portal.config import Settings, load_settings
from portal.jobs import run_one
from portal.orchestrate_queue import QueueOrchestrator
from portal.publish import QueuePublisher
from portal.store import acquire_bridge_lock, list_visible
from portal.title_lookup import TitleLookups


def serve(settings: Settings | None = None) -> int:
    settings = settings or load_settings()
    lock = acquire_bridge_lock(settings)
    stop = False

    def request_stop(_signum: int, _frame) -> None:
        nonlocal stop
        stop = True
        print("Stopping after the current step.", flush=True)

    for caught in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(caught, request_stop)

    from portal.fraction import read_product_default

    keep_fraction = read_product_default(settings.product_dir)
    publisher = QueuePublisher(settings, keep_fraction=keep_fraction)
    titles = TitleLookups(settings)
    episodes = QueueOrchestrator(settings)
    run_id = uuid4().hex
    print(
        "Bridge running. The website light stays on while this process is alive. "
        f"Product checkout: {settings.product_dir}",
        flush=True,
    )
    publisher.discard_uploads()
    publisher.publish_site_page()
    publisher.publish_presence(active=True, run_id=run_id)
    publisher.publish()
    last_publish = time.monotonic()
    last_status = time.monotonic()
    guard = _Guard()
    with _Spinner() as spinner:
        try:
            while not stop:
                changed = guard("Episode step", episodes.poll)
                if guard("Job step", lambda: run_one(settings)) is not None:
                    changed = True
                if guard("Website intake", lambda: publisher.accept_uploads(run_id)):
                    changed = True
                guard("Title lookup", titles.spawn_missing)
                now = time.monotonic()
                if changed or now - last_publish >= settings.publish_interval_seconds:
                    guard("Queue page", publisher.publish)
                    last_publish = now
                if guard("Title lookup", titles.poll) or now - last_status >= settings.status_interval_seconds:
                    guard("Status", lambda: publisher.publish_presence(active=True, run_id=run_id))
                    last_status = now
                if stop:
                    break
                for _ in range(4):
                    if stop:
                        break
                    spinner.tick()
                    time.sleep(0.1)
        finally:
            spinner.clear()
            episodes.stop()
            titles.stop()
            publisher.publish_presence(active=False, run_id=run_id)
            publisher.discard_uploads(run_id)
            publisher.publish()
            lock.close()
    print("Bridge stopped. The website light is off and new text is not accepted.", flush=True)
    return 0


class _Guard:
    """Runs one step of the loop. A fault is printed and the loop goes on."""

    def __init__(self) -> None:
        self._said: dict[str, str] = {}

    def __call__(self, label: str, step):
        try:
            result = step()
        except Exception as exc:  # one bad step must never end the bridge
            message = f"{type(exc).__name__}: {exc}"
            if self._said.get(label) != message:
                self._said[label] = message
                print(f"{label} failed and will be tried again: {message}", flush=True)
            return None
        self._said.pop(label, None)
        return result


class _SpinnerStream:
    """Clears the active spinner line before any normal print output."""

    def __init__(self, stream, spinner: _Spinner) -> None:
        self._stream = stream
        self._spinner = spinner

    def write(self, data: str) -> int:
        if data:
            self._spinner.clear()
        return self._stream.write(data)

    def flush(self) -> None:
        self._stream.flush()

    def isatty(self) -> bool:
        return bool(getattr(self._stream, "isatty", lambda: False)())

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


class _Spinner:
    """Single-line ASCII spinning wheel for interactive terminals."""

    _FRAMES = ("|", "/", "-", "\\")

    def __init__(self, stream=None, label: str = "Bridge running") -> None:
        self._stream = stream or sys.stdout
        self._label = label
        self._enabled = bool(getattr(self._stream, "isatty", lambda: False)())
        self._index = 0
        self._visible = False
        self._orig_stdout = None

    def __enter__(self) -> _Spinner:
        if self._enabled:
            self._orig_stdout = sys.stdout
            sys.stdout = _SpinnerStream(self._orig_stdout, self)
        return self

    def __exit__(self, *_args) -> None:
        self.clear()
        if self._orig_stdout is not None:
            sys.stdout = self._orig_stdout
            self._orig_stdout = None

    def tick(self) -> None:
        if not self._enabled:
            return
        frame = self._FRAMES[self._index % len(self._FRAMES)]
        self._index += 1
        self._stream.write(f"\r{frame} {self._label}")
        self._stream.flush()
        self._visible = True

    def clear(self) -> None:
        if not self._enabled or not self._visible:
            return
        self._stream.write("\r\x1b[2K")
        self._stream.flush()
        self._visible = False


def format_status(settings: Settings) -> str:
    jobs = list_visible(settings)
    if not jobs:
        return "Queue is empty."
    lines = ["id\tkind\tstatus\tdetail"]
    for job in sorted(jobs, key=lambda item: item.created_at, reverse=True):
        lines.append(f"{job.id}\t{job.kind}\t{job.status.value}\t{job.detail}")
    return "\n".join(lines)
