"""The visitor keep fraction rides the intake packet. It is not a command flag."""

from __future__ import annotations

import json

from portal.fraction import clamp_fraction, read_product_default
from portal.publish import _parse_intake_payload
from portal.queue_file import append_queue, parse_queue_line, set_title


def test_a_missing_product_default_publishes_the_fallback(tmp_path):
    assert read_product_default(tmp_path) == 0.65


def test_a_bad_fraction_uses_the_startup_snapshot():
    _url, _meta, fraction = _parse_intake_payload(
        b'{"url":"https://www.youtube.com/watch?v=dQw4w9WgXcQ","ideal_fraction_of_source":"nope"}',
        fallback=0.65,
    )
    assert fraction == 0.65
    _url, _meta, low = _parse_intake_payload(
        b'{"url":"https://www.youtube.com/watch?v=dQw4w9WgXcQ","ideal_fraction_of_source":0.02}',
        fallback=0.65,
    )
    assert low == 0.65
    assert clamp_fraction(0.4, 0.65) == 0.4


def test_the_queue_keeps_the_fraction_when_the_title_arrives(tmp_path):
    path = tmp_path / "queue.txt"
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert append_queue(path, watch, fraction=0.4)
    assert set_title(path, watch, "Rick Astley")
    parsed = parse_queue_line(path.read_text(encoding="utf-8"))
    assert parsed is not None
    url, title, lookup, fraction = parsed
    assert url == watch
    assert title == "Rick Astley"
    assert lookup == ""
    assert fraction == 0.4


def test_an_old_three_field_line_means_the_file_default():
    parsed = parse_queue_line("https://www.youtube.com/watch?v=dQw4w9WgXcQ\tRick\t")
    assert parsed is not None
    assert parsed[3] is None


def test_request_json_carries_the_fraction_and_the_command_does_not(tmp_path, monkeypatch):
    from portal.orchestrate_queue import QueueOrchestrator
    from tests.test_orchestrate_queue import WATCH, _cfg, _finish, _install_stub, _report, _runs

    cfg = _cfg(tmp_path)
    _install_stub(cfg)
    monkeypatch.setenv("STUB_REPORT", str(_report(tmp_path)))
    append_queue(cfg.queue_text_file, WATCH, fraction=0.42)
    orch = QueueOrchestrator(cfg)
    try:
        _finish(orch, cfg, WATCH)
    finally:
        orch.stop()
    request = json.loads((_runs(cfg)[0] / "request.json").read_text(encoding="utf-8"))
    assert request["ideal_fraction_of_source"] == 0.42
    assert "--ideal-fraction" not in request["argv"]
    assert request["argv"][-2:] == ["--url", WATCH]
    drop = json.loads((cfg.product_dir / "ASSETS" / "portal_intake.json").read_text(encoding="utf-8"))
    assert drop["ideal_fraction_of_source"] == 0.42
