"""One queue entry made from several videos."""

from __future__ import annotations

import json
from dataclasses import replace

from portal.publish import QueuePublisher
from portal.queue_file import append_queue, entry_key, read_entries, record_lookup, remove_queue
from tests.test_bridge import _publisher

IDS = ("dQw4w9WgXcQ", "jNQXAC9IVRw", "9bZkp7q19f0", "kJQP7kiw5Fk", "OPf0YbXqDm0", "fJ9rUzIMcZQ")
URLS = [f"https://www.youtube.com/watch?v={ident}" for ident in IDS]


def _send(publisher: QueuePublisher, body: dict, name: str = "a.txt") -> int:
    publisher._client.objects[f"intake/run/{name}"] = json.dumps(body).encode()
    return publisher.accept_uploads("run")


def test_entry_key_keeps_order_drops_repeats_and_limits_the_count():
    assert entry_key(f"https://youtu.be/{IDS[1]} {URLS[0]} {URLS[1]}") == f"{URLS[1]} {URLS[0]}"
    assert entry_key(" ".join(URLS[:5])) == " ".join(URLS[:5])
    assert entry_key(" ".join(URLS)) is None
    assert entry_key(f"{URLS[0]} https://example.com/x") is None
    assert entry_key(f"{URLS[0]} {URLS[1]}", max_videos=1) is None


def test_old_lines_load_and_are_written_back_unchanged(tmp_path):
    path = tmp_path / "queue.txt"
    old = [URLS[0], URLS[1] + "\tSong", URLS[2] + "\t\tfailed", URLS[3] + "\tSong\t\t0.65"]
    path.write_text("\n".join(old) + "\n", encoding="utf-8")
    assert append_queue(path, f"{URLS[4]} {URLS[0]}", fraction=0.5)
    assert path.read_text(encoding="utf-8").splitlines() == [*old, f"{URLS[4]} {URLS[0]}\t\t\t0.5"]


def test_a_group_is_a_duplicate_only_as_a_whole(tmp_path):
    path = tmp_path / "queue.txt"
    pair = f"{URLS[0]} {URLS[1]}"
    assert append_queue(path, pair)
    assert not append_queue(path, pair)
    assert append_queue(path, URLS[0])
    assert append_queue(path, f"{URLS[0]} {URLS[2]}")
    assert remove_queue(path, pair) == "removed"
    assert [entry[0] for entry in read_entries(path)] == [URLS[0], f"{URLS[0]} {URLS[2]}"]


def test_each_video_gets_its_own_title_and_state(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    assert _send(publisher, {"urls": URLS[:3], "ideal_fraction_of_source": 0.4}) == 1
    assert record_lookup(cfg.queue_text_file, URLS[1], title='A "quoted" | title') == "written"
    assert record_lookup(cfg.queue_text_file, URLS[2], failed=True) == "written"
    assert record_lookup(cfg.queue_text_file, URLS[2], failed=True) == "ready"
    publisher.publish_presence(active=True, run_id="run")
    document = json.loads(publisher._client.objects["status.json"])
    assert document["max_videos"] == 5
    (entry,) = document["entries"]
    assert entry["url"] == URLS[0]
    assert entry["ideal_fraction_of_source"] == 0.4
    assert entry["videos"] == [
        {"url": URLS[0], "title": "", "lookup": ""},
        {"url": URLS[1], "title": 'A "quoted" | title', "lookup": ""},
        {"url": URLS[2], "title": "", "lookup": "failed"},
    ]


def test_the_same_group_twice_is_one_entry_and_a_bad_link_refuses_the_group(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    assert _send(publisher, {"urls": URLS[:5]}) == 1
    assert _send(publisher, {"urls": URLS[:5]}, "b.txt") == 0
    assert _send(publisher, {"urls": URLS}, "c.txt") == 0
    assert _send(publisher, {"urls": [URLS[0], 7]}, "d.txt") == 0
    assert _send(publisher, {"urls": [URLS[0], ""]}, "e.txt") == 0
    assert _send(publisher, {"url": URLS[0]}, "f.txt") == 1
    assert [entry[0] for entry in read_entries(cfg.queue_text_file)] == [" ".join(URLS[:5]), URLS[0]]


def test_groups_can_be_turned_off(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    publisher.settings = replace(cfg, groups_enabled=False)
    assert _send(publisher, {"urls": URLS[:2]}) == 0
    assert _send(publisher, {"urls": URLS[:1]}, "b.txt") == 1
    publisher.publish_presence(active=True, run_id="run")
    assert json.loads(publisher._client.objects["status.json"])["max_videos"] == 1


def test_a_busy_queue_file_keeps_the_submission_for_the_next_poll(tmp_path, monkeypatch):
    cfg, publisher = _publisher(tmp_path)

    def busy(*_args, **_kwargs):
        raise TimeoutError("busy")

    with monkeypatch.context() as patch:
        patch.setattr("portal.publish.append_queue", busy)
        assert _send(publisher, {"urls": URLS[:2]}) == 0
    assert publisher.accept_uploads("run") == 1
    assert publisher.accept_uploads("run") == 0
    assert [entry[0] for entry in read_entries(cfg.queue_text_file)] == [" ".join(URLS[:2])]


def test_a_failing_step_never_ends_the_bridge(capsys):
    from portal.bridge import _Guard

    guard = _Guard()
    for _ in range(3):
        assert guard("Step", lambda: 1 / 0) is None
    assert capsys.readouterr().out.count("Step failed") == 1
    assert guard("Step", lambda: 7) == 7
