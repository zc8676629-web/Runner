"""管理独立于执行的限时截图与文字问题证据，缺图仍保留问题事实。"""

from __future__ import annotations

import copy
import hashlib
import html
import json
import queue
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

_CAPTURE_SLOT = threading.Lock()
_FORMATS = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}
_PROBLEM_KEYS = {"route_id", "case_ids", "scheme", "description", "expected", "actual", "outcome"}
_SCHEME_KEYS = {"name", "platform", "url", "id"}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _public_url(value: str) -> str:
    """Preserve direct routes while removing common credential parameters.

    Site-specific integrations should supply a known-safe scheme link. This filter
    handles conventional credential names, not arbitrary secrets in free text or
    business identifiers. Userinfo is always rejected. SPA hash routes are retained.
    """
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("Evidence URLs must be HTTP or HTTPS")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Evidence URLs must not contain credentials")

    def clean_query(query_: str) -> str:
        def safe_key(key: str) -> bool:
            normalized = "".join(character for character in key.casefold() if character.isalnum())
            forbidden = {"key", "auth", "code", "sid", "session", "sessionid", "pwd", "passwd"}
            return normalized not in forbidden and not any(
                term in normalized
                for term in (
                    "token",
                    "password",
                    "secret",
                    "credential",
                    "cookie",
                    "apikey",
                    "authorization",
                )
            )

        return urlencode(
            [
                (key, item)
                for key, item in parse_qsl(query_, keep_blank_values=True)
                if safe_key(key)
            ]
        )

    fragment = parts.fragment
    if "?" in fragment:
        route, fragment_query = fragment.split("?", 1)
        sanitized = clean_query(fragment_query)
        fragment = route + ("?" + sanitized if sanitized else "")
    elif "=" in fragment:
        # OAuth implicit callbacks often put credential parameters directly in the
        # fragment rather than following a SPA route plus question mark.
        fragment = clean_query(fragment)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, clean_query(parts.query), fragment))


def _text(value, name: str, *, required: bool = True) -> str:
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > 16000:
        raise ValueError(f"{name} must be a bounded string")
    return value


def _problem(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) - _PROBLEM_KEYS:
        raise ValueError("Evidence problem contains unsupported fields")
    scheme = value.get("scheme")
    if not isinstance(scheme, dict) or set(scheme) - _SCHEME_KEYS:
        raise ValueError("Evidence scheme contains unsupported fields")
    ids = value.get("case_ids")
    if (
        not isinstance(ids, list)
        or not ids
        or len(ids) > 100
        or any(not isinstance(item, str) for item in ids)
    ):
        raise ValueError("case_ids must contain unique case IDs")
    if len(set(ids)) != len(ids):
        raise ValueError("case_ids must contain unique case IDs")
    result = {
        "route_id": _text(value.get("route_id"), "route_id"),
        "case_ids": [_text(item, "case_id") for item in ids],
        "description": _text(value.get("description"), "description"),
        "expected": _text(value.get("expected", ""), "expected", required=False),
        "actual": _text(value.get("actual", ""), "actual", required=False),
        "outcome": _text(value.get("outcome", "failed"), "outcome"),
        "scheme": {
            "name": _text(scheme.get("name"), "scheme.name"),
            "platform": _text(scheme.get("platform"), "scheme.platform"),
            "url": _public_url(_text(scheme.get("url"), "scheme.url")),
        },
    }
    if "id" in scheme:
        result["scheme"]["id"] = _text(scheme["id"], "scheme.id")
    return result


@dataclass(frozen=True)
class CaptureIdentity:
    """Transport-only identity, including a stable document epoch and optional state key."""

    url: str
    document_key: str
    object_id: str = ""
    state_key: str = ""

    def __post_init__(self):
        _public_url(_text(self.url, "identity.url"))
        _text(self.document_key, "identity.document_key")
        _text(self.object_id, "identity.object_id", required=False)
        _text(self.state_key, "identity.state_key", required=False)


@dataclass(frozen=True)
class CaptureRequest:
    evidence_id: str
    identity: CaptureIdentity
    deadline: float
    cancel_event: threading.Event
    max_image_bytes: int

    @property
    def remaining_ms(self) -> float:
        return max(0.0, (self.deadline - time.monotonic()) * 1000)


@dataclass(frozen=True)
class CapturedImage:
    data: bytes
    format: str
    width: int
    height: int
    before: CaptureIdentity
    after: CaptureIdentity


class EvidenceRecord:
    """Small thread-safe metadata; it deliberately never owns image bytes."""

    def __init__(self, problem: dict):
        self._lock = threading.Lock()
        self._data = {
            **problem,
            "evidence_id": uuid.uuid4().hex,
            "created_at": _now(),
            "image_status": "pending",
            "persistence_status": "not_requested",
            "image_path": None,
            "metadata_path": None,
            "missing_reason": None,
        }

    @property
    def evidence_id(self) -> str:
        return self._data["evidence_id"]

    def to_dict(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def _update(self, **values):
        with self._lock:
            self._data.update(values)


@dataclass
class _Ticket:
    request: CaptureRequest
    record: EvidenceRecord
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    image: CapturedImage | None = None
    reason: str | None = None
    error_type: str | None = None
    finished_at: float | None = None


@dataclass
class _WriteJob:
    record: EvidenceRecord
    image: CapturedImage | None


def _dimensions(data: bytes, format_: str) -> tuple[int, int]:
    """Read bounded image headers without decoding pixels or changing the original."""
    if format_ == "png":
        if len(data) >= 33 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            return struct.unpack(">II", data[16:24])
    elif format_ == "jpeg" and data[:2] == b"\xff\xd8":
        offset = 2
        while offset + 4 <= len(data):
            if data[offset] != 255:
                break
            while offset < len(data) and data[offset] == 255:
                offset += 1
            if offset >= len(data):
                break
            marker = data[offset]
            offset += 1
            if marker in {0xD8, 0x01} or 0xD0 <= marker <= 0xD7:
                continue
            if marker in {0xD9, 0xDA} or offset + 2 > len(data):
                break
            size = int.from_bytes(data[offset : offset + 2], "big")
            if size < 2 or offset + size > len(data):
                break
            if marker in {
                0xC0,
                0xC1,
                0xC2,
                0xC3,
                0xC5,
                0xC6,
                0xC7,
                0xC9,
                0xCA,
                0xCB,
                0xCD,
                0xCE,
                0xCF,
            }:
                if size >= 8:
                    height, width = struct.unpack(">HH", data[offset + 3 : offset + 7])
                    return width, height
                break
            offset += size
    elif format_ == "webp" and len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        kind = data[12:16]
        if kind == b"VP8X":
            return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(
                data[27:30], "little"
            ) + 1
        if kind == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            width, height = struct.unpack("<HH", data[26:30])
            return width & 0x3FFF, height & 0x3FFF
    raise ValueError("Unsupported or invalid image header")


def _write_bytes(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
        if path.exists():
            raise FileExistsError("Refusing to replace evidence")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class EvidenceCollector:
    """Capture at most 500 ms, then continue; disk work is independent and bounded.

    ``capture`` executes on a daemon thread. Cancellation is cooperative: a stuck
    callback keeps the global slot until it really finishes. No replacement thread
    is launched and no waiting capture is queued. The callback must impose the
    request deadline on its underlying browser transport too.

    The collector accepts PNG/JPEG/WebP originals only, and retains at most one
    active write plus ``queue_capacity`` queued jobs (8 MiB each by default).
    ``close()`` and ``flush()`` are nonblocking by default. The caller should persist
    ``record.to_dict()`` in its normal journal regardless of picture availability.
    """

    def __init__(
        self,
        output_dir: str | Path,
        *,
        budget_ms: int = 500,
        queue_capacity: int = 2,
        max_image_bytes: int = 8 * 1024 * 1024,
        max_pixels: int = 16_000_000,
        writer: Callable[[Path, bytes], None] | None = None,
    ):
        for value, name, maximum in [
            (budget_ms, "budget_ms", 500),
            (queue_capacity, "queue_capacity", 16),
            (max_image_bytes, "max_image_bytes", 32 * 1024 * 1024),
            (max_pixels, "max_pixels", 64_000_000),
        ]:
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"Invalid {name}")
        self.output_dir = Path(output_dir)
        self.budget_ms = budget_ms
        self.max_image_bytes = max_image_bytes
        self.max_pixels = max_pixels
        self._jobs: queue.Queue[_WriteJob] = queue.Queue(maxsize=queue_capacity)
        self._writer = writer or _write_bytes
        self._closing = threading.Event()
        self._active_lock = threading.Lock()
        self._active: _Ticket | None = None
        self._thread = threading.Thread(
            target=self._write_loop, name="jev-evidence-writer", daemon=True
        )
        self._thread.start()

    def collect(
        self,
        problem: dict,
        capture: Callable[[CaptureRequest], CapturedImage],
        *,
        expected_identity: CaptureIdentity,
    ) -> EvidenceRecord:
        started = time.monotonic()
        deadline = started + self.budget_ms / 1000
        record = EvidenceRecord(_problem(problem))
        if not isinstance(expected_identity, CaptureIdentity):
            raise ValueError("expected_identity is required")
        if _public_url(expected_identity.url) != record.to_dict()["scheme"]["url"]:
            return self._missing(record, "wrong_object", started)
        scheme_id = record.to_dict()["scheme"].get("id")
        if scheme_id and expected_identity.object_id and scheme_id != expected_identity.object_id:
            return self._missing(record, "wrong_object", started)
        if self._closing.is_set():
            return self._missing(record, "collector_closed", started, persist=False)
        if self._jobs.full():
            return self._missing(record, "writer_queue_full", started, persist=False)
        if not _CAPTURE_SLOT.acquire(blocking=False):
            return self._missing(record, "capture_busy", started)
        request = CaptureRequest(
            record.evidence_id,
            expected_identity,
            deadline,
            threading.Event(),
            self.max_image_bytes,
        )
        ticket = _Ticket(request, record)
        with self._active_lock:
            if self._closing.is_set():
                _CAPTURE_SLOT.release()
                return self._missing(record, "collector_closed", started, persist=False)
            self._active = ticket
        try:
            worker = threading.Thread(
                target=self._capture,
                args=(ticket, capture),
                name="jev-evidence-capture",
                daemon=True,
            )
            worker.start()
        except Exception:
            with self._active_lock:
                self._active = None
            _CAPTURE_SLOT.release()
            return self._missing(record, "capture_start_failed", started)
        ticket.done.wait(max(0, deadline - time.monotonic()))
        with ticket.lock:
            reason = ticket.reason
            if self._closing.is_set():
                request.cancel_event.set()
                ticket.image = None
                return self._missing(record, "collector_closed", started, persist=False)
            if ticket.finished_at is None or time.monotonic() > deadline:
                request.cancel_event.set()
                ticket.image = None
                return self._missing(record, "capture_timeout", started)
            image, ticket.image = ticket.image, None
            if reason is not None:
                if ticket.error_type:
                    record._update(capture_error_type=ticket.error_type)
                return self._missing(record, reason, started)
            if image is None:
                return self._missing(record, "capture_failed", started)
            extension = "jpg" if image.format == "jpeg" else image.format
            record._update(
                image_status="pending",
                capture_elapsed_ms=(time.monotonic() - started) * 1000,
                captured_at=_now(),
                format=image.format,
                mime_type=_FORMATS[image.format],
                width=image.width,
                height=image.height,
                byte_length=len(image.data),
                image_path=f"{record.evidence_id}.{extension}",
                document_key_hash=hashlib.sha256(
                    expected_identity.document_key.encode()
                ).hexdigest(),
            )
        if not self._enqueue(record, image):
            reason = "collector_closed" if self._closing.is_set() else "writer_queue_full"
            return self._missing(record, reason, started, persist=False)
        return record

    def _capture(self, ticket: _Ticket, capture: Callable[[CaptureRequest], CapturedImage]):
        try:
            request = ticket.request
            if request.cancel_event.is_set() or time.monotonic() >= request.deadline:
                reason, image = "capture_timeout", None
            else:
                image = capture(request)
                reason = self._validate_image(image, request)
            with ticket.lock:
                ticket.finished_at = time.monotonic()
                if request.cancel_event.is_set() or ticket.finished_at >= request.deadline:
                    ticket.reason = "capture_timeout"
                    ticket.image = None
                else:
                    ticket.reason = reason
                    ticket.image = image if reason is None else None
        except Exception as error:
            with ticket.lock:
                ticket.finished_at = time.monotonic()
                ticket.reason = "capture_failed"
                ticket.error_type = type(error).__name__
        finally:
            # Signal only after releasing the real slot. A cancelled backend call
            # cannot make the collector think it is safe to launch another one.
            with self._active_lock:
                if self._active is ticket:
                    self._active = None
            _CAPTURE_SLOT.release()
            ticket.done.set()

    def _validate_image(self, image: CapturedImage, request: CaptureRequest) -> str | None:
        if not isinstance(image, CapturedImage):
            return "invalid_capture"
        if image.before != request.identity or image.after != request.identity:
            return "identity_changed"
        if not isinstance(image.data, bytes) or not 0 < len(image.data) <= self.max_image_bytes:
            return "image_size_limit"
        if (
            image.format not in _FORMATS
            or type(image.width) is not int
            or type(image.height) is not int
        ):
            return "invalid_image"
        if (
            not 0 < image.width * image.height <= self.max_pixels
            or image.width < 1
            or image.height < 1
        ):
            return "image_size_limit"
        try:
            if _dimensions(image.data, image.format) != (image.width, image.height):
                return "invalid_image"
        except ValueError:
            return "invalid_image"
        return None

    def _missing(
        self, record: EvidenceRecord, reason: str, started: float, *, persist: bool = True
    ) -> EvidenceRecord:
        record._update(
            image_status="missing",
            missing_reason=reason,
            image_path=None,
            capture_elapsed_ms=(time.monotonic() - started) * 1000,
        )
        if not persist or not self._enqueue(record, None):
            record._update(persistence_status="skipped")
        return record

    def _enqueue(self, record: EvidenceRecord, image: CapturedImage | None) -> bool:
        # Closing and enqueuing share a lock so the daemon cannot finish before a
        # late caller adds a job. Already accepted disk jobs are allowed to drain.
        with self._active_lock:
            if self._closing.is_set():
                return False
            record._update(persistence_status="queued")
            try:
                self._jobs.put_nowait(_WriteJob(record, image))
                return True
            except queue.Full:
                record._update(persistence_status="skipped")
                return False

    def _write_loop(self):
        while True:
            try:
                job = self._jobs.get(timeout=0.05)
            except queue.Empty:
                if self._closing.is_set():
                    return
                continue
            record = job.record
            try:
                record._update(persistence_status="saving")
                if job.image is not None:
                    self._writer(self.output_dir / record.to_dict()["image_path"], job.image.data)
                    record._update(image_status="saved")
                record._update(
                    persistence_status="saved",
                    metadata_path=f"{record.evidence_id}.json",
                    saved_at=_now(),
                )
                metadata = json.dumps(record.to_dict(), ensure_ascii=False, indent=2).encode(
                    "utf-8"
                )
                self._writer(self.output_dir / f"{record.evidence_id}.json", metadata)
            except Exception as error:
                values = {
                    "persistence_status": "failed",
                    "persistence_error_type": type(error).__name__,
                    "metadata_path": None,
                }
                if record.to_dict()["image_status"] != "saved":
                    values.update(
                        image_status="missing", image_path=None, missing_reason="write_failed"
                    )
                record._update(**values)
            finally:
                job.image = None
                self._jobs.task_done()

    def flush(self, wait_ms: int = 0) -> bool:
        """Explicit bounded finalization, never required to continue browser actions."""
        if type(wait_ms) is not int or not 0 <= wait_ms <= 5000:
            raise ValueError("wait_ms must be between 0 and 5000")
        deadline = time.monotonic() + wait_ms / 1000
        with self._jobs.all_tasks_done:
            while self._jobs.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._jobs.all_tasks_done.wait(remaining)
        return True

    def close(self, wait_ms: int = 0) -> dict:
        """Do not wait for a stuck capture; drain accepted disk jobs only if requested."""
        with self._active_lock:
            self._closing.set()
            active = self._active
            if active is not None:
                active.request.cancel_event.set()
                active.done.set()
        drained = self.flush(wait_ms)
        return {
            "closed": True,
            "writes_drained": drained,
            "capture_in_flight": active is not None,
            "queued_writes": self._jobs.qsize(),
        }


def _image_href(path: str, base: str) -> str | None:
    if not isinstance(path, str) or "\\" in path:
        return None
    relative, root = PurePosixPath(path), PurePosixPath(base)
    if relative.is_absolute() or ".." in relative.parts or root.is_absolute() or ".." in root.parts:
        return None
    if relative.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        return None
    return "/".join(quote(part, safe="") for part in (root / relative).parts)


def render_issue_list(data: dict | list[dict], *, image_base: str = ".") -> str:
    """Return a self-contained text HTML view referencing lazy local image files.

    It does not write or open a report. Call after collecting current record snapshots
    for the intended report; pending/failed/missing images remain explicit text facts.
    User content is escaped, links require HTTP(S), images cannot escape image_base.
    """
    if isinstance(data, list):
        issues, title = data, "测试问题清单"
    elif isinstance(data, dict) and isinstance(data.get("issues"), list):
        issues, title = data["issues"], data.get("title", "测试问题清单")
    else:
        raise ValueError("Expected an issues list or a dictionary containing issues")
    blocks = []
    for item in issues:
        if not isinstance(item, dict):
            raise ValueError("Each issue must be an object")
        scheme = item.get("scheme", {})
        escape = lambda value: html.escape(str(value), quote=True)  # noqa: E731
        try:
            url = _public_url(scheme.get("url", ""))
        except (TypeError, ValueError):
            url = ""
        link = (
            f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">打开方案</a>'
            if url
            else "无方案链接"
        )
        href = _image_href(item.get("image_path"), image_base)
        if item.get("image_status") == "saved" and href:
            evidence = (
                "<details><summary>图片证据</summary>"
                f'<img src="{escape(href)}" loading="lazy" decoding="async" alt="问题现场原始截图">'
                "</details>"
            )
        else:
            fallback = "保存尚未完成" if item.get("image_status") == "pending" else "未取得"
            reason = item.get("missing_reason") or fallback
            evidence = f'<p class="evidence-missing">图片证据缺失：{escape(reason)}</p>'
        case_ids = item.get("case_ids", [])
        blocks.append(
            "<article>"
            f"<h2>{escape(item.get('description', ''))}</h2>"
            f"<p>用例：{escape('、'.join(map(str, case_ids)))} · 路线：{escape(item.get('route_id', ''))}</p>"
            f"<p>方案：{escape(scheme.get('name', ''))} · 平台：{escape(scheme.get('platform', ''))} · {link}</p>"
            f"<dl><dt>预期</dt><dd>{escape(item.get('expected', ''))}</dd>"
            f"<dt>实际</dt><dd>{escape(item.get('actual', ''))}</dd>"
            f"<dt>结论</dt><dd>{escape(item.get('outcome', ''))}</dd>"
            f"<dt>时间</dt><dd>{escape(item.get('created_at', ''))}</dd></dl>"
            f"{evidence}</article>"
        )
    content = "\n".join(blocks) or "<p>暂无问题记录。</p>"
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(str(title))}</title>"
        "<style>body{max-width:1000px;margin:32px auto;padding:0 20px;font:16px/1.7 system-ui;color:#17212b}"
        "article{border:1px solid #d8dfe5;border-radius:12px;padding:20px;margin:20px 0}"
        "h2{font-size:18px;margin:0}dt{font-weight:600}dd{margin:0 0 8px;white-space:pre-wrap}"
        "img{max-width:100%;height:auto}summary{cursor:pointer}.evidence-missing{color:#5d6470}</style>"
        f"<body><h1>{html.escape(str(title))}</h1>{content}</body></html>"
    )
