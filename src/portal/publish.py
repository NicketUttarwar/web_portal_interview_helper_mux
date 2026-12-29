"""Upload the website files and the status the homepage draws the queue from."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from portal.queue_file import append_history, append_queue, entry_key, entry_videos, read_entries
from portal.store import enqueue

from portal.config import MAX_PAYLOAD_CHARS, Settings, read_secrets, read_tf_assignment

# Every file in site/ that visitors load. queue.html only forwards old links
# to the queue on the homepage.
SITE_FILES = (
    ("index.html", "text/html; charset=utf-8"),
    ("queue.html", "text/html; charset=utf-8"),
    ("hero.jpg", "image/jpeg"),
    ("podcast.jpg", "image/jpeg"),
)
MAX_INTAKE_BYTES = min(MAX_PAYLOAD_CHARS, 100_000)
_S3_CONFIG = Config(signature_version="s3v4", s3={"addressing_style": "virtual"})


def _intake_prefix(run_id: str) -> str:
    return f"intake/{run_id}/"


def public_entries(settings: Settings, keep_fraction: float) -> list[dict[str, object]]:
    """The queue as the homepage shows it, newest first."""
    entries: list[dict[str, object]] = []
    for url, title, lookup, fraction in reversed(read_entries(settings.queue_text_file)):
        videos = entry_videos(url, title, lookup)
        entries.append(
            {
                # A page opened before groups existed reads these single fields.
                "url": videos[0]["url"],
                "title": " | ".join(v["title"] for v in videos if v["title"]),
                "lookup": videos[0]["lookup"],
                "ideal_fraction_of_source": keep_fraction if fraction is None else fraction,
                "videos": videos,
            }
        )
    return entries


class QueuePublisher:
    """Uploads the site files and the heartbeat that carries the light and the queue."""

    def __init__(self, settings: Settings, client=None, keep_fraction: float = 0.25) -> None:
        self.settings = settings
        self._client = client
        self.keep_fraction = keep_fraction
        self._last_live: bool | None = None
        self._last_error: str | None = None
        self._site_digests: dict[str, str] = {}

    def publish_site_page(self) -> str | None:
        """Upload the homepage, the forward from the old queue page, and pictures.

        status.json carries the queue itself. The homepage draws it, so a queue
        change needs no new HTML.
        """
        for name, content_type in SITE_FILES:
            error = self._publish_file(name, content_type)
            if error is not None:
                return error
        return None

    def _publish_file(self, name: str, content_type: str) -> str | None:
        path = self.settings.root / "site" / name
        if not path.is_file():
            return None
        body = path.read_bytes()
        digest = hashlib.md5(body).hexdigest()
        if digest == self._site_digests.get(name):
            return None
        try:
            self._put(name, body, content_type)
        except (BotoCoreError, ClientError, RuntimeError, OSError) as exc:
            return self._note_error(exc, f"Site file {name} upload failed")
        self._site_digests[name] = digest
        self._last_error = None
        print(f"Published site file {name}.", flush=True)
        return None

    def publish_presence(self, *, active: bool, run_id: str) -> str | None:
        """Tell the site whether this process is up and can take text."""
        try:
            upload = self._intake_post(run_id) if active else None
        except (BotoCoreError, ClientError, RuntimeError, OSError) as exc:
            upload = None
            active = False
            self._note_error(exc, "Intake link failed")
        live = bool(active and upload)
        entries = public_entries(self.settings, self.keep_fraction)
        document = {
            "active": live,
            "queue_live": live,
            "accepts_input": live,
            "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ttl_seconds": int(self.settings.status_ttl_seconds),
            "run_id": run_id if live else "",
            "ideal_fraction_of_source": self.keep_fraction,
            "max_videos": self.settings.max_videos,
            "upload": upload,
            "queue": [item["url"] for item in entries],
            "entries": entries,
        }
        try:
            self._put(
                self.settings.status_object_key,
                json.dumps(document).encode("utf-8"),
                "application/json",
            )
        except (BotoCoreError, ClientError, RuntimeError, OSError) as exc:
            return self._note_error(exc, "Status upload failed")
        self._last_error = None
        if live != self._last_live:
            self._last_live = live
            print(
                "Published helper status: " + ("active" if live else "down") + ".",
                flush=True,
            )
        return None

    def accept_uploads(self, run_id: str) -> int:
        """Pull text uploaded while this run is active into the local queue."""
        try:
            return self._accept_uploads(run_id)
        except (BotoCoreError, ClientError, RuntimeError, OSError) as exc:
            self._note_error(exc, "Intake read failed")
            return 0

    def _accept_uploads(self, run_id: str) -> int:
        prefix = _intake_prefix(run_id)
        client = self._s3()
        bucket = self._bucket()
        accepted = 0
        token = None
        while True:
            kwargs: dict = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = client.list_objects_v2(**kwargs)
            for item in page.get("Contents") or []:
                key = item["Key"]
                if not key.startswith(prefix) or key.endswith("/"):
                    continue
                raw = client.get_object(Bucket=bucket, Key=key)["Body"].read(
                    MAX_INTAKE_BYTES + 1
                )
                if len(raw) > MAX_INTAKE_BYTES:
                    client.delete_object(Bucket=bucket, Key=key)
                    continue
                text, web_meta, fraction = _parse_intake_payload(
                    raw, fallback=self.keep_fraction
                )
                web_meta["s3_key"] = key
                last_modified = item.get("LastModified")
                if last_modified is not None:
                    web_meta["s3_last_modified"] = (
                        last_modified.isoformat()
                        if hasattr(last_modified, "isoformat")
                        else str(last_modified)
                    )
                received_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                url = entry_key(text, max_videos=self.settings.max_videos)
                # Queued first, deleted second: a busy queue file or a stop in
                # between must not lose what a visitor sent.
                added = url is not None and append_queue(
                    self.settings.queue_text_file, url, fraction=fraction
                )
                client.delete_object(Bucket=bucket, Key=key)
                if url is None:
                    append_history(
                        self.settings.history_file,
                        timestamp=received_at,
                        status="invalid",
                        url=text,
                        meta=web_meta,
                    )
                    continue
                if not added:
                    append_history(
                        self.settings.history_file,
                        timestamp=received_at,
                        status="duplicate",
                        url=url,
                        meta=web_meta,
                    )
                    print(f"Already in the queue: {url}", flush=True)
                    continue
                append_history(
                    self.settings.history_file,
                    timestamp=received_at,
                    status="accepted",
                    url=url,
                    meta=web_meta,
                )
                enqueue(self.settings, "echo", url)
                accepted += 1
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
        if accepted:
            print(f"Accepted {accepted} note(s) from the website.", flush=True)
        return accepted

    def discard_uploads(self, run_id: str | None = None) -> None:
        """Drop site uploads. A stopped run does not accept them later."""
        try:
            self._discard_uploads(run_id)
        except (BotoCoreError, ClientError, RuntimeError, OSError) as exc:
            self._note_error(exc, "Intake cleanup failed")

    def _discard_uploads(self, run_id: str | None) -> None:
        prefix = _intake_prefix(run_id) if run_id else "intake/"
        client = self._s3()
        bucket = self._bucket()
        token = None
        while True:
            kwargs: dict = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = client.list_objects_v2(**kwargs)
            for item in page.get("Contents") or []:
                client.delete_object(Bucket=bucket, Key=item["Key"])
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")

    def _intake_post(self, run_id: str) -> dict[str, object]:
        prefix = _intake_prefix(run_id)
        signed = self._s3().generate_presigned_post(
            self._bucket(),
            prefix + "${filename}",
            Fields={"success_action_status": "204"},
            Conditions=[
                ["starts-with", "$key", prefix],
                ["content-length-range", 1, MAX_INTAKE_BYTES],
                {"success_action_status": "204"},
            ],
            ExpiresIn=60,
        )
        return {"url": signed["url"], "fields": signed["fields"]}

    def _put(self, key: str, body: bytes, content_type: str) -> None:
        self._s3().put_object(
            Bucket=self._bucket(),
            Key=key,
            Body=body,
            ContentType=content_type,
            CacheControl="no-cache, no-store, must-revalidate",
        )

    def _s3(self):
        if self._client is None:
            self._client = self._client_from_file()
        return self._client

    def _bucket(self) -> str:
        bucket = read_tf_assignment(self.settings.terraform_var_file, "s3_bucket_name")
        if not bucket:
            raise RuntimeError("s3_bucket_name is missing from the terraform var file.")
        return bucket

    def _note_error(self, exc: BaseException, label: str) -> str:
        message = _public_error(exc)
        if message != self._last_error:
            self._last_error = message
            print(f"{label}: {message}", flush=True)
        return message

    def _client_from_file(self):
        secrets = read_secrets(self.settings.secrets_file)
        region = (
            secrets.get("AWS_DEFAULT_REGION")
            or read_tf_assignment(self.settings.terraform_var_file, "aws_region")
            or "us-east-1"
        )
        access = secrets.get("AWS_ACCESS_KEY_ID", "")
        secret = secrets.get("AWS_SECRET_ACCESS_KEY", "")
        token = secrets.get("AWS_SESSION_TOKEN", "")
        profile = secrets.get("AWS_PROFILE", "")
        if access and secret:
            return boto3.client(
                "s3",
                region_name=region,
                aws_access_key_id=access,
                aws_secret_access_key=secret,
                aws_session_token=token or None,
                config=_S3_CONFIG,
            )
        if profile:
            session = boto3.Session(profile_name=profile, region_name=region)
            return session.client("s3", config=_S3_CONFIG)
        raise RuntimeError(
            "AWS credentials are missing from config/secrets/secrets.env."
        )


def _parse_intake_payload(
    raw: bytes, *, fallback: float = 0.25
) -> tuple[str, dict[str, str], float]:
    """Support both JSON intake payloads (with web metadata) and plain-text URLs.

    An ordered ``urls`` list is one episode from several videos. It comes back
    as one text with the links separated by spaces, as the queue stores it.

    The keep fraction is clamped to 0.10–1.00. A bad or missing value uses ``fallback``.
    """
    from portal.fraction import clamp_fraction

    text = raw.decode("utf-8", errors="replace").strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        listed = parsed.get("urls") if isinstance(parsed, dict) else None
        if isinstance(listed, list) and listed:
            text = " ".join(item.strip() if isinstance(item, str) and item.strip() else "?" for item in listed)
        elif isinstance(parsed, dict) and isinstance(parsed.get("url"), str):
            text = parsed["url"].strip()
        else:
            parsed = None
        if parsed is not None:
            meta: dict[str, str] = {}
            for field in (
                "ip",
                "submitted_at",
                "timezone",
                "language",
                "user_agent",
                "referrer",
                "page_url",
            ):
                val = parsed.get(field)
                if isinstance(val, str) and val.strip():
                    meta[field] = val.strip()
            fraction = clamp_fraction(parsed.get("ideal_fraction_of_source"), fallback)
            return text, meta, fraction
    return text, {}, fallback


def _public_error(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        return f"S3 {code}"
    return str(exc).splitlines()[0][:240]
