"""The private speakers page: hear each person on a recording and correct who they are.

It is served from this computer to this computer only. It listens on 127.0.0.1,
answers only requests addressed to it by that name, and refuses changes that do
not come from its own page. Nothing here is uploaded: the page file is outside
``site/``, and the voices and names stay in the product checkout.

The product owns the data. This module calls ``python -m interview_mux speakers``
there and only cuts the clips itself.
"""

from __future__ import annotations

import io
import json
import re
import secrets
import subprocess
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from portal.config import Settings

HOST = "127.0.0.1"
PORT = 8791
PAGE = Path(__file__).with_name("speakers.html")
MAX_CLIP_MS = 60_000
MAX_BODY = 200_000
COMMAND_TIMEOUT_SECONDS = 300
_RECORDING = re.compile(r"[0-9a-z]{4,64}")
_SPEAKER = re.compile(r"spk_\d{1,4}")
_VOICE = re.compile(r"[a-z0-9-]{1,120}")

Runner = Callable[[list[str], str], dict[str, Any]]


class SpeakersError(Exception):
    """A problem to show on the page."""


def product_runner(settings: Settings) -> Runner:
    """Calls the product's ``speakers`` command and returns its JSON answer."""

    def run(args: list[str], stdin: str = "") -> dict[str, Any]:
        python = settings.product_dir / ".venv" / "bin" / "python"
        if not python.is_file():
            raise SpeakersError(f"The product is not set up at {settings.product_dir}.")
        try:
            done = subprocess.run(
                [str(python), "-m", "interview_mux", "speakers", *args],
                cwd=settings.product_dir, input=stdin, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise SpeakersError("The product took too long to answer.") from exc
        lines = done.stdout.strip().splitlines()
        try:
            answer = json.loads(lines[-1]) if lines else {}
        except ValueError:
            answer = {}
        if not isinstance(answer, dict) or not answer.get("ok"):
            said = answer.get("error") if isinstance(answer, dict) else None
            raise SpeakersError(said or "The product could not answer. Is its checkout up to date?")
        return answer

    return run


def cut_clip(audio: Path, start_ms: int, end_ms: int) -> bytes:
    """A short WAV cut from the recording."""
    start_ms = max(0, start_ms)
    end_ms = min(end_ms, start_ms + MAX_CLIP_MS)
    if end_ms <= start_ms:
        raise SpeakersError("That clip is empty.")
    out = io.BytesIO()
    with wave.open(str(audio), "rb") as src, wave.open(out, "wb") as dst:
        rate = src.getframerate()
        first = min(src.getnframes(), start_ms * rate // 1000)
        src.setpos(first)
        dst.setnchannels(src.getnchannels())
        dst.setsampwidth(src.getsampwidth())
        dst.setframerate(rate)
        dst.writeframes(src.readframes((end_ms - start_ms) * rate // 1000))
    return out.getvalue()


class SpeakersServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, run: Runner, port: int = PORT) -> None:
        super().__init__((HOST, port), _Handler)
        self.run_product = run
        self.token = secrets.token_urlsafe(24)
        self.audio: dict[str, Path] = {}
        self.changing = threading.Lock()

    @property
    def names(self) -> set[str]:
        port = self.server_address[1]
        return {f"{HOST}:{port}", f"localhost:{port}"}


class _Handler(BaseHTTPRequestHandler):
    server: SpeakersServer
    server_version = "speakers"
    sys_version = ""

    def log_message(self, *_args: Any) -> None:
        pass  # names and recordings stay out of the terminal

    # ---- answers

    def _send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
            "media-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _json(self, doc: dict[str, Any], status: int = 200) -> None:
        self._send(status, "application/json; charset=utf-8", json.dumps(doc, ensure_ascii=False).encode())

    def _answer(self, make: Callable[[], None]) -> None:
        try:
            make()
        except SpeakersError as exc:
            self._json({"error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page stopped listening to a clip
        except Exception as exc:  # noqa: BLE001 - one bad request must not end the page
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def _ours(self) -> bool:
        """Asked by the name of this computer, and not by another website."""
        host_ok = (self.headers.get("Host") or "").lower() in self.server.names
        site = self.headers.get("Sec-Fetch-Site") or "none"
        origin = self.headers.get("Origin")
        origin_ok = origin is None or origin.lower() in {f"http://{n}" for n in self.server.names}
        if host_ok and origin_ok and site in {"none", "same-origin"}:
            return True
        self._json({"error": "This page only answers on this computer."}, 403)
        return False

    # ---- requests

    def do_GET(self) -> None:  # noqa: N802
        if self._ours():
            self._answer(self._get)

    def do_POST(self) -> None:  # noqa: N802
        if not self._ours():
            return
        if not secrets.compare_digest(self.headers.get("X-Speakers-Token") or "", self.server.token):
            self._json({"error": "This page is out of date. Reload it."}, 403)
            return
        self._answer(self._post)

    def _get(self) -> None:
        url = urlsplit(self.path)
        asked = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/":
            page = PAGE.read_text(encoding="utf-8").replace("__TOKEN__", self.server.token)
            self._send(200, "text/html; charset=utf-8", page.encode())
        elif url.path == "/api/recordings":
            self._json({"recordings": self.server.run_product(["list"], "")["recordings"]})
        elif url.path == "/api/registry":
            self._json({"registry": self.server.run_product(["show", _recording(asked)], "")["registry"]})
        elif url.path == "/clip":
            recording = _recording(asked)
            audio = self.server.audio.get(recording)
            if audio is None or not audio.is_file():
                audio = Path(self.server.run_product(["audio", recording], "")["path"])
                self.server.audio[recording] = audio
            try:
                start, end = int(asked["start"]), int(asked["end"])
            except (KeyError, ValueError) as exc:
                raise SpeakersError("That clip has no times.") from exc
            self._send(200, "audio/wav", cut_clip(audio, start, end))
        else:
            self._json({"error": "There is nothing here."}, 404)

    def _post(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_BODY:
            raise SpeakersError("That change is empty or too large.")
        try:
            asked = json.loads(self.rfile.read(size))
        except ValueError as exc:
            raise SpeakersError("That change could not be read.") from exc
        if not isinstance(asked, dict):
            raise SpeakersError("That change could not be read.")
        path = urlsplit(self.path).path
        with self.server.changing:
            if path == "/api/change":
                change = {k: asked[k] for k in ("op", "speaker_id", "name", "into", "turns") if k in asked}
                answer = self.server.run_product(["change", _recording(asked)], json.dumps(change))
            elif path == "/api/remember":
                answer = self.server.run_product(["remember", _recording(asked), _match(_SPEAKER, asked.get("speaker_id"))], "")
            elif path == "/api/forget":
                self.server.run_product(["forget", _match(_VOICE, asked.get("voice_id"))], "")
                answer = self.server.run_product(["show", _recording(asked)], "")
            else:
                self._json({"error": "There is nothing here."}, 404)
                return
        self._json({"registry": answer["registry"]})


def _match(shape: re.Pattern[str], value: Any) -> str:
    text = str(value or "")
    if not shape.fullmatch(text):
        raise SpeakersError("That is not a valid choice.")
    return text


def _recording(asked: dict[str, Any]) -> str:
    return _match(_RECORDING, asked.get("recording"))


def serve_speakers(settings: Settings, port: int = PORT) -> int:
    try:
        server = SpeakersServer(product_runner(settings), port)
    except OSError as exc:
        print(f"The speakers page could not start on port {port}: {exc.strerror or exc}", flush=True)
        return 1
    print(f"Speakers page: http://{HOST}:{server.server_address[1]}  (this computer only, Ctrl-C stops it)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
