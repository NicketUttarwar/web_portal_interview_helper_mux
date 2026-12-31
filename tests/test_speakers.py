"""The private speakers page: this computer only, and only its own page may change things."""

from __future__ import annotations

import http.client
import io
import json
import sys
import threading
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from portal import speakers
from portal.config import REPO_ROOT, load_settings

KEY = "ec16b6e046621bcb6744767f"


@pytest.fixture
def page(tmp_path: Path):
    audio = tmp_path / "a.wav"
    with wave.open(str(audio), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16_000)
        out.writeframes(b"\1\0" * 16_000 * 5)
    calls: list[tuple[list[str], str]] = []

    def product(args: list[str], stdin: str) -> dict:
        calls.append((args, stdin))
        if args[0] == "list":
            return {"ok": True, "recordings": [{"recording": KEY}]}
        if args[0] == "audio":
            return {"ok": True, "path": str(audio)}
        if args[0] == "change" and json.loads(stdin).get("op") == "undo":
            raise speakers.SpeakersError("there is nothing to undo")
        return {"ok": True, "registry": {"recording": KEY, "people": []}}

    server = speakers.SpeakersServer(product, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, calls
    server.shutdown()
    server.server_close()


def ask(server, method: str, path: str, body: dict | None = None, **headers: str):
    port = server.server_address[1]
    link = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    head = {"Host": f"127.0.0.1:{port}", **{k.replace("_", "-"): v for k, v in headers.items()}}
    link.request(method, path, json.dumps(body) if body is not None else None, head)
    res = link.getresponse()
    return res.status, res.read(), res


def test_it_listens_on_this_computer_only(page) -> None:
    assert page[0].server_address[0] == "127.0.0.1"


def test_the_page_opens_and_lists_recordings(page) -> None:
    server, _ = page
    status, body, res = ask(server, "GET", "/")
    assert status == 200 and server.token in body.decode() and "__TOKEN__" not in body.decode()
    assert "frame-ancestors 'none'" in res.getheader("Content-Security-Policy")
    assert json.loads(ask(server, "GET", "/api/recordings")[1])["recordings"] == [{"recording": KEY}]


@pytest.mark.parametrize(
    "headers",
    [{"Host": "zeroshot.media"}, {"Origin": "https://evil.example"}, {"Sec_Fetch_Site": "cross-site"}],
)
def test_other_websites_get_nothing(page, headers: dict[str, str]) -> None:
    server, calls = page
    for path in ("/", "/api/recordings", f"/clip?recording={KEY}&start=0&end=1000"):
        assert ask(server, "GET", path, **headers)[0] == 403
    assert ask(server, "POST", "/api/change", {"recording": KEY, "op": "undo"}, X_Speakers_Token=server.token, **headers)[0] == 403
    assert calls == []


def test_a_change_needs_the_pages_own_token(page) -> None:
    server, calls = page
    change = {"recording": KEY, "op": "rename", "speaker_id": "spk_1", "name": "Ana Ruiz", "extra": 1}
    assert ask(server, "POST", "/api/change", change)[0] == 403
    assert calls == []
    assert ask(server, "POST", "/api/change", change, X_Speakers_Token=server.token)[0] == 200
    args, stdin = calls[0]
    assert args == ["change", KEY]
    assert json.loads(stdin) == {"op": "rename", "speaker_id": "spk_1", "name": "Ana Ruiz"}


def test_a_refused_change_is_explained(page) -> None:
    server, _ = page
    status, body, _ = ask(server, "POST", "/api/change", {"recording": KEY, "op": "undo"}, X_Speakers_Token=server.token)
    assert status == 400 and json.loads(body)["error"] == "there is nothing to undo"


def test_saving_and_forgetting_a_voice(page) -> None:
    server, calls = page
    token = {"X_Speakers_Token": server.token}
    assert ask(server, "POST", "/api/remember", {"recording": KEY, "speaker_id": "spk_12"}, **token)[0] == 200
    assert ask(server, "POST", "/api/forget", {"recording": KEY, "voice_id": "ana-ruiz-ec16b6"}, **token)[0] == 200
    assert [c[0] for c in calls] == [["remember", KEY, "spk_12"], ["forget", "ana-ruiz-ec16b6"], ["show", KEY]]


@pytest.mark.parametrize("bad", ["../../etc", "", "--help", "A B"])
def test_odd_choices_never_reach_the_product(page, bad: str) -> None:
    server, calls = page
    token = {"X_Speakers_Token": server.token}
    assert ask(server, "POST", "/api/change", {"recording": bad, "op": "undo"}, **token)[0] == 400
    assert ask(server, "POST", "/api/remember", {"recording": KEY, "speaker_id": bad}, **token)[0] == 400
    assert calls == []


def test_a_clip_is_cut_from_the_recording(page) -> None:
    server, calls = page
    for _ in range(2):
        status, body, res = ask(server, "GET", f"/clip?recording={KEY}&start=1000&end=3000")
        assert status == 200 and res.getheader("Content-Type") == "audio/wav"
        with wave.open(io.BytesIO(body)) as clip:
            assert clip.getnframes() == 32_000 and clip.getframerate() == 16_000
    assert [c[0] for c in calls] == [["audio", KEY]]  # where the audio is gets asked once
    assert ask(server, "GET", f"/clip?recording={KEY}&start=3000&end=1000")[0] == 400


def test_a_clip_has_a_longest_length(tmp_path: Path) -> None:
    audio = tmp_path / "long.wav"
    with wave.open(str(audio), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(1_000)
        out.writeframes(b"\0\0" * 1_000 * 100)
    with wave.open(io.BytesIO(speakers.cut_clip(audio, 0, 100_000))) as clip:
        assert clip.getnframes() == 60_000


def test_the_product_command(tmp_path: Path) -> None:
    settings = replace(load_settings(), product_dir=tmp_path)
    with pytest.raises(speakers.SpeakersError, match="not set up"):
        speakers.product_runner(settings)(["list"], "")
    fake = tmp_path / ".venv" / "bin" / "python"
    fake.parent.mkdir(parents=True)
    fake.write_text(
        f"#!{sys.executable}\nimport sys, json\nprint('a log line')\n"
        "print(json.dumps({'ok': sys.argv[4] != 'show', 'args': sys.argv[1:], 'stdin': sys.stdin.read(), 'error': 'no such recording'}))\n"
    )
    fake.chmod(0o755)
    run = speakers.product_runner(settings)
    answer = run(["change", KEY], '{"op": "undo"}')
    assert answer["args"] == ["-m", "interview_mux", "speakers", "change", KEY] and answer["stdin"] == '{"op": "undo"}'
    with pytest.raises(speakers.SpeakersError, match="no such recording"):
        run(["show", KEY], "")


def test_the_page_is_never_part_of_the_public_site() -> None:
    assert (REPO_ROOT / "site").resolve() not in speakers.PAGE.resolve().parents
    assert not list((REPO_ROOT / "site").rglob("*speaker*"))
