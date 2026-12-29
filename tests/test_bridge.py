from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from portal.allowlist import job_env
from portal.config import REPO_ROOT, Settings, read_secrets, read_tf_assignment
from portal.jobs import run_one
from portal.models import Job, JobStatus
from portal.publish import QueuePublisher, render_queue_html
from portal.store import acquire_bridge_lock, enqueue, list_visible


def settings(tmp_path) -> Settings:
    return Settings(
        root=REPO_ROOT,
        assets_dir=tmp_path / "ASSETS",
        job_dir_pattern=str(tmp_path / "jobs" / "{job_id}"),
        product_dir=tmp_path / "interview_helper_mux",
        secrets_file=tmp_path / "secrets.env",
        terraform_var_file=tmp_path / "terraform.tfvars",
        publish_interval_seconds=15,
        queue_object_key="queue.html",
        queue_state_file=tmp_path / "ASSETS" / "queue.json",
        inbox_dir=tmp_path / "ASSETS" / "inbox",
        job_timeout_seconds=10,
        queue_text_file=tmp_path / "queue.txt",
    )


def test_echo_writes_the_payload_and_finishes(tmp_path):
    cfg = settings(tmp_path)
    enqueue(cfg, "echo", "hello tape")
    job = run_one(cfg)
    assert job is not None
    assert job.status is JobStatus.finished
    written = (cfg.job_dir(job.id) / "payload.txt").read_text(encoding="utf-8")
    assert written == "hello tape"


def test_unknown_kind_is_rejected_and_not_started(tmp_path):
    cfg = settings(tmp_path)
    enqueue(cfg, "shell", "echo hello")
    job = run_one(cfg)
    assert job is not None
    assert job.status is JobStatus.rejected
    assert not cfg.job_dir(job.id).exists()


def test_public_page_shows_entries_and_escapes_titles():
    entry = {
        "ideal_fraction_of_source": 0.65,
        "videos": [
            {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "title": "<script>alert(1)</script>", "lookup": ""},
            {"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "title": "", "lookup": ""},
        ],
    }
    page = render_queue_html([entry], published_at=datetime(2026, 11, 3, 2, tzinfo=timezone.utc))
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
    assert page.count("<li>") == 3
    assert "Looking up title…" in page
    assert page.count("Target: 65% of the combined length") == 1
    alone = render_queue_html([{**entry, "videos": entry["videos"][:1]}])
    assert "Target: 65%<" in alone
    # A single video uses the group layout, and the number counts entries.
    assert alone.count("<ul><li>") == 1 and "<p>1 episode</p>" in alone
    both = render_queue_html([entry, {**entry, "videos": entry["videos"][:1]}])
    assert "<p>2 episodes</p>" in both
    assert both.count("<ol") == 1 and both.count("<li><ul>") == 2


def test_publish_puts_the_queue_page(tmp_path):
    cfg = settings(tmp_path)
    cfg.terraform_var_file.write_text(
        's3_bucket_name = "zero-shot-media-website-bucket"\n',
        encoding="utf-8",
    )

    class FakeS3:
        def __init__(self) -> None:
            self.calls = []

        def put_object(self, **kwargs):
            self.calls.append(kwargs)

    client = FakeS3()
    published = QueuePublisher(cfg, client=client).publish()
    assert published is None
    call = client.calls[0]
    assert call["Bucket"] == "zero-shot-media-website-bucket"
    assert call["Key"] == "queue.html"
    assert call["ContentType"] == "text/html; charset=utf-8"
    assert b"No videos yet." in call["Body"]


def test_job_env_drops_aws_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "super-secret")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA-test")
    env = job_env(settings(tmp_path))
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "AWS_ACCESS_KEY_ID" not in env
    assert env["PYTHONPATH"].endswith("/src")


def test_a_second_bridge_refuses_the_lock(tmp_path):
    cfg = settings(tmp_path)
    held = acquire_bridge_lock(cfg)
    try:
        with pytest.raises(SystemExit):
            acquire_bridge_lock(cfg)
    finally:
        held.close()


class _Body:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self, _n: int = -1) -> bytes:
        return self.data


class _FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, **kwargs):
        self.objects[kwargs["Key"]] = kwargs["Body"]

    def generate_presigned_post(self, _bucket, key, Fields=None, Conditions=None, ExpiresIn=None):
        return {"url": "https://bucket.s3.amazonaws.com/", "fields": {"key": key, "policy": "p"}}

    def list_objects_v2(self, **kwargs):
        prefix = kwargs["Prefix"]
        contents = [{"Key": key} for key in sorted(self.objects) if key.startswith(prefix)]
        return {"Contents": contents, "IsTruncated": False}

    def get_object(self, **kwargs):
        return {"Body": _Body(self.objects[kwargs["Key"]])}

    def delete_object(self, **kwargs):
        self.objects.pop(kwargs["Key"], None)


def _publisher(tmp_path):
    cfg = settings(tmp_path)
    cfg.terraform_var_file.write_text(
        's3_bucket_name = "zero-shot-media-website-bucket"\n',
        encoding="utf-8",
    )
    return cfg, QueuePublisher(cfg, client=_FakeS3())


def test_light_is_off_when_the_helper_is_down(tmp_path):
    _cfg, publisher = _publisher(tmp_path)
    assert publisher.publish_presence(active=False, run_id="run-1") is None
    document = json.loads(publisher._client.objects["status.json"])
    assert document["active"] is False
    assert document["queue_live"] is False
    assert document["accepts_input"] is False
    assert document["upload"] is None


def test_light_is_on_only_with_a_fresh_intake_link(tmp_path):
    _cfg, publisher = _publisher(tmp_path)
    assert publisher.publish_presence(active=True, run_id="abc") is None
    document = json.loads(publisher._client.objects["status.json"])
    assert document["active"] is True
    assert document["queue_live"] is True
    assert document["accepts_input"] is True
    assert document["upload"]["fields"]["key"].startswith("intake/abc/")


def test_site_text_is_accepted_only_for_the_live_run(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    publisher._client.objects["intake/abc/note.txt"] = url.encode()
    publisher._client.objects["intake/abc/nope.txt"] = b"not a youtube url"
    publisher._client.objects["intake/old/note.txt"] = b"left after shutdown"
    publisher.discard_uploads("old")
    assert publisher.accept_uploads("abc") == 1
    assert cfg.queue_text_file.read_text(encoding="utf-8").splitlines() == [url + "\t\t\t0.65"]
    jobs = list_visible(cfg)
    assert jobs[0].payload == url
    assert "intake/abc/note.txt" not in publisher._client.objects
    assert "intake/abc/nope.txt" not in publisher._client.objects
    assert "intake/old/note.txt" not in publisher._client.objects
    publisher.publish()
    page = publisher._client.objects["queue.html"]
    page = page.decode() if isinstance(page, bytes) else page
    assert page.count(f'href="{url}"') == 1
    assert "echo" not in page


def test_the_same_video_is_not_added_twice(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    publisher._client.objects["intake/abc/a.txt"] = watch.encode()
    publisher._client.objects["intake/abc/b.txt"] = b"https://youtu.be/dQw4w9WgXcQ?si=tracking"
    assert publisher.accept_uploads("abc") == 1
    assert cfg.queue_text_file.read_text(encoding="utf-8").splitlines() == [watch + "\t\t\t0.65"]


def test_a_title_is_stored_on_the_same_line_and_still_dedupes(tmp_path):
    from portal.queue_file import append_queue, set_title

    path = tmp_path / "queue.txt"
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert append_queue(path, watch)
    assert set_title(path, "https://youtu.be/dQw4w9WgXcQ", "Never\tGonna")
    assert path.read_text(encoding="utf-8") == watch + "\tNever Gonna\n"
    assert append_queue(path, watch) is False
    assert set_title(path, watch, "Never Gonna") is False


def test_status_lists_each_url_with_its_title(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    cfg.queue_text_file.write_text(watch + "\tRick Astley\nfromlocal\n", encoding="utf-8")
    assert publisher.publish_presence(active=False, run_id="run-1") is None
    document = json.loads(publisher._client.objects["status.json"])
    assert document["queue"] == ["fromlocal", watch]
    assert document["ideal_fraction_of_source"] == 0.65
    assert document["entries"] == [
        {
            "url": "fromlocal",
            "title": "",
            "lookup": "",
            "ideal_fraction_of_source": 0.65,
            "videos": [{"url": "fromlocal", "title": "", "lookup": ""}],
        },
        {
            "url": watch,
            "title": "Rick Astley",
            "lookup": "",
            "ideal_fraction_of_source": 0.65,
            "videos": [{"url": watch, "title": "Rick Astley", "lookup": ""}],
        },
    ]


def test_lookup_child_prints_the_title_and_leaves_the_queue_alone(tmp_path, monkeypatch, capsys):
    from portal.title_lookup import main

    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    path = tmp_path / "queue.txt"
    path.write_text(watch + "\n", encoding="utf-8")
    monkeypatch.setattr(
        "portal.title_lookup.fetch_title",
        lambda _url, timeout=30: "Song",
    )
    assert main([watch, "30"]) == 0
    assert path.read_text(encoding="utf-8") == watch + "\n"
    assert capsys.readouterr().out.strip() == "Song"


def test_fetch_title_uses_the_oembed_title(monkeypatch):
    from portal.title_lookup import fetch_title

    class _Response:
        def read(self):
            return b'{"title": "Hello\\tWorld"}'

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(
        "portal.title_lookup.urllib.request.urlopen",
        lambda *_args, **_kwargs: _Response(),
    )
    assert fetch_title("https://youtu.be/dQw4w9WgXcQ") == "Hello World"
    assert fetch_title("not a url") == ""


def test_a_running_bridge_starts_one_lookup_child(tmp_path, monkeypatch):
    from portal.title_lookup import TitleLookups

    cfg = settings(tmp_path)
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    cfg.queue_text_file.write_text(watch + "\nfromlocal\n", encoding="utf-8")
    started = []

    class _Process:
        def poll(self):
            return None

    def fake_popen(cmd, **_kwargs):
        started.append(cmd)
        return _Process()

    monkeypatch.setattr("portal.title_lookup.subprocess.Popen", fake_popen)
    lookups = TitleLookups(cfg)
    lookups.spawn_missing()
    lookups.spawn_missing()
    assert len(started) == 1
    assert started[0][2] == "portal.title_lookup"
    assert watch in started[0]
    assert str(cfg.queue_text_file) not in started[0]


def test_a_finished_lookup_records_the_title(tmp_path):
    import io

    from portal.title_lookup import TitleLookups, _Running

    cfg = settings(tmp_path)
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    cfg.queue_text_file.write_text(watch + "\n", encoding="utf-8")

    class _Done:
        pid = 0
        stdout = io.StringIO("Song\n")

        def poll(self):
            return 0

    lookups = TitleLookups(cfg)
    lookups._kids[watch] = _Running(_Done(), time.monotonic())
    assert lookups.poll() is True
    assert cfg.queue_text_file.read_text(encoding="utf-8") == watch + "\tSong\n"


def test_a_lookup_past_the_deadline_is_recorded_unsuccessful(tmp_path, monkeypatch):
    from portal.title_lookup import TitleLookups, _Running

    cfg = settings(tmp_path)
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    cfg.queue_text_file.write_text(watch + "\nother\n", encoding="utf-8")
    killed = []
    monkeypatch.setattr("portal.title_lookup._end_process", lambda process: killed.append(process))

    class _Hung:
        pid = 123
        stdout = None

        def poll(self):
            return None

    lookups = TitleLookups(cfg)
    lookups.timeout = 30
    hung = _Hung()
    lookups._kids[watch] = _Running(hung, time.monotonic() - 31)
    assert lookups.poll() is True
    assert killed == [hung]
    assert cfg.queue_text_file.read_text(encoding="utf-8") == watch + "\t\tfailed\nother\n"
    lookups._started.clear()
    lookups.spawn_missing()
    assert watch not in lookups._kids


def test_a_busy_queue_lock_does_not_block_the_lookup_result(tmp_path):
    import fcntl

    from portal.queue_file import _lock_path, record_lookup

    path = tmp_path / "queue.txt"
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    path.write_text(watch + "\n", encoding="utf-8")
    handle = _lock_path(path).open("a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        started = time.monotonic()
        assert record_lookup(path, watch, failed=True) == "busy"
        assert time.monotonic() - started < 0.5
        assert path.read_text(encoding="utf-8") == watch + "\n"
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
    assert record_lookup(path, watch, failed=True) == "written"
    assert path.read_text(encoding="utf-8") == watch + "\t\tfailed\n"


def test_site_page_upload_includes_the_title_column(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    page = REPO_ROOT / "site" / "index.html"
    cfg = cfg.__class__(**{**cfg.__dict__, "root": REPO_ROOT})
    publisher.settings = cfg
    assert publisher.publish_site_page() is None
    body = publisher._client.objects["index.html"]
    assert b"Lookup unsuccessful" in body
    assert b"data.entries" in body
    for name in ("hero.jpg", "podcast.jpg"):
        assert name.encode() in body
        assert publisher._client.objects[name] == (REPO_ROOT / "site" / name).read_bytes()
    assert publisher.publish_site_page() is None
    assert list(publisher._client.objects).count("index.html") == 1 or body == publisher._client.objects["index.html"]


def test_a_real_youtube_title_is_recorded(tmp_path):
    from portal.title_lookup import TitleLookups

    cfg = settings(tmp_path)
    watch = "https://www.youtube.com/watch?v=isdLel273rQ"
    cfg.queue_text_file.write_text(watch + "\n", encoding="utf-8")
    lookups = TitleLookups(cfg)
    try:
        lookups.spawn_missing()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and "Paradox of an Infinite Universe" not in cfg.queue_text_file.read_text(encoding="utf-8"):
            lookups.poll()
            time.sleep(0.2)
    finally:
        lookups.stop()
    text = cfg.queue_text_file.read_text(encoding="utf-8")
    assert text == watch + "\tThe Paradox of an Infinite Universe\n"


def test_reads_assignments_without_exporting_them(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(
        "AWS_ACCESS_KEY_ID=abc\nAWS_SECRET_ACCESS_KEY=def\n# comment\n\n",
        encoding="utf-8",
    )
    tfvars = tmp_path / "terraform.tfvars"
    tfvars.write_text(
        'aws_region = "us-east-1"\ns3_bucket_name = "bucket-a"\n',
        encoding="utf-8",
    )
    assert read_secrets(secrets)["AWS_SECRET_ACCESS_KEY"] == "def"
    assert read_tf_assignment(tfvars, "s3_bucket_name") == "bucket-a"
    assert read_tf_assignment(tfvars, "aws_region") == "us-east-1"


def test_publish_and_presence_only_print_when_state_changes(tmp_path, capsys):
    _cfg, publisher = _publisher(tmp_path)
    publisher.publish()
    publisher._last_body = None
    publisher.publish()
    assert capsys.readouterr().out.splitlines() == [
        "Published s3 queue page queue.html (0 entries).",
    ]

    publisher.publish_presence(active=True, run_id="run-1")
    publisher.publish_presence(active=True, run_id="run-1")
    publisher.publish_presence(active=False, run_id="run-1")
    publisher.publish_presence(active=False, run_id="run-1")
    assert capsys.readouterr().out.splitlines() == [
        "Published helper status: active.",
        "Published helper status: down.",
    ]


def test_spinner_ticks_ascii_wheel_and_clears_before_log_output():
    import io
    import sys

    from portal.bridge import _Spinner

    class _TTYBuffer(io.StringIO):
        def isatty(self) -> bool:
            return True

    buf = _TTYBuffer()
    orig_stdout = sys.stdout
    sys.stdout = buf
    try:
        with _Spinner(stream=buf, label="Bridge running") as spinner:
            spinner.tick()
            spinner.tick()
            print("Accepted 1 note(s) from the website.", flush=True)
            spinner.tick()
    finally:
        sys.stdout = orig_stdout

    output = buf.getvalue()
    assert "\r| Bridge running" in output
    assert "\r/ Bridge running" in output
    assert "\r\x1b[2KAccepted 1 note(s) from the website.\n" in output
    assert "\r- Bridge running" in output
    assert output.endswith("\r\x1b[2K")


def test_web_requests_are_logged_once_to_queue_history(tmp_path):
    cfg, publisher = _publisher(tmp_path)
    watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    publisher._client.objects["intake/abc/1.txt"] = json.dumps(
        {
            "url": watch,
            "ip": "203.0.113.42",
            "timezone": "America/Los_Angeles",
            "language": "en-US",
            "user_agent": "Mozilla/5.0 TestBrowser",
            "referrer": "https://example.com/",
        }
    ).encode("utf-8")
    publisher._client.objects["intake/abc/2.txt"] = json.dumps(
        {
            "url": "https://youtu.be/dQw4w9WgXcQ",
            "ip": "198.51.100.7",
        }
    ).encode("utf-8")
    publisher._client.objects["intake/abc/3.txt"] = b"not a youtube url"

    assert publisher.accept_uploads("abc") == 1
    assert publisher.accept_uploads("abc") == 0

    lines = cfg.history_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert "\taccepted\t" + watch in lines[0]
    assert "ip=203.0.113.42" in lines[0]
    assert "timezone=America/Los_Angeles" in lines[0]
    assert "user_agent=Mozilla/5.0 TestBrowser" in lines[0]
    assert "s3_key=intake/abc/1.txt" in lines[0]
    assert "\tduplicate\t" + watch in lines[1]
    assert "ip=198.51.100.7" in lines[1]
    assert "\tinvalid\tnot a youtube url" in lines[2]
