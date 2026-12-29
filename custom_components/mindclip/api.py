"""Async client for the SwitchBot AI MindClip API."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import aiohttp

from .const import (
    ACTION_MAX_COLOR_LENGTH,
    ACTION_MAX_LIST_ITEMS,
    ACTION_MAX_TEXT_LENGTH,
    API_BASE_URL,
    API_MAX_PAGES,
    API_PAGE_SIZE,
    API_REQUEST_TIMEOUT,
    MAX_STATE_LENGTH,
    SUMMARY_ATTRIBUTE_LIMIT,
)

_SUCCESS_STATUS = 100
_UNTITLED_RECORDING = "Untitled recording"
_AUTH_STATUS_CODES = {401}
_MAX_RETRY_AFTER_SECONDS = 24 * 60 * 60
_AUTH_MESSAGE_PARTS = (
    "authentication failed",
    "invalid signature",
    "invalid token",
    "unauthorized",
)


class MindClipApiError(Exception):
    """Base exception for MindClip API failures."""


class MindClipAuthError(MindClipApiError):
    """Raised when SwitchBot rejects authentication."""


class MindClipCommunicationError(MindClipApiError):
    """Raised when the SwitchBot service cannot be reached."""


class MindClipRateLimitError(MindClipCommunicationError):
    """Raised when SwitchBot rate-limits a request."""

    def __init__(self, retry_after: int | None) -> None:
        """Initialize a bounded rate-limit error."""
        self.retry_after = retry_after
        super().__init__("SwitchBot API rate limit exceeded")


class MindClipResponseError(MindClipApiError):
    """Raised when SwitchBot returns an unsuccessful API status."""

    def __init__(self, status_code: int) -> None:
        """Initialize a response error without retaining response content."""
        self.status_code = status_code
        super().__init__(f"SwitchBot API request failed with status {status_code}")


class MindClipSchemaError(MindClipApiError):
    """Raised when a SwitchBot response has an unexpected schema."""


@dataclass(frozen=True, slots=True)
class MindClipDevice:
    """A discovered AI MindClip available to the account."""

    device_id: str
    name: str


@dataclass(frozen=True, slots=True)
class DeviceStatus:
    """MindClip device status."""

    battery: int | None
    charging: bool
    recording: bool
    uploading: bool
    has_untransferred_files: bool


@dataclass(frozen=True, slots=True)
class Recording:
    """Minimal recording metadata required by entities."""

    recording_id: str
    title: str
    created_time: int
    transcription_status: int


@dataclass(frozen=True, slots=True)
class RecordingCollection:
    """Bounded recording result."""

    total: int
    latest: Recording | None
    latest_transcribed: Recording | None
    truncated: bool


@dataclass(frozen=True, slots=True)
class RecordingListItem:
    """Validated recording metadata for an on-demand list."""

    recording_id: str
    title: str
    created_time: int
    recording_length: int
    file_size: int
    transcription_status: int


@dataclass(frozen=True, slots=True)
class RecordingList:
    """Bounded recent recording list for action and card clients."""

    recordings: tuple[RecordingListItem, ...]
    total: int
    more: bool


@dataclass(frozen=True, slots=True)
class MindClipTodo:
    """Minimal To-Do data required for local pending tracking."""

    uid: str
    title: str
    created_time: int
    reminder_time: int | None


@dataclass(frozen=True, slots=True)
class OpenTodoCount:
    """Bounded device-specific open To-Do count."""

    count: int
    truncated: bool
    items: tuple[MindClipTodo, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordingSummary:
    """Privacy-minimized summary for one recording."""

    recording_id: str
    short_text: str | None


@dataclass(frozen=True, slots=True)
class RecordingDetail:
    """Validated details for one recording."""

    recording_id: str
    display_name: str
    recording_length: int
    file_size: int
    device_id: str
    transcription_status: int
    created_time: int
    folder_id: int
    emoji: str
    is_system: bool


@dataclass(frozen=True, slots=True)
class Speaker:
    """Validated speaker information."""

    speaker: str
    speaker_name: str
    light_color: str | None = None
    dark_color: str | None = None
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class RecordingTranscript:
    """Validated transcript response for one recording."""

    recording_id: str
    transcription_status: int
    transcription: str
    speakers: tuple[Speaker, ...]


@dataclass(frozen=True, slots=True)
class SummaryTodo:
    """Validated To-Do extracted from one recording summary."""

    title: str
    reminder_time: int
    is_completed: bool
    created_time: int
    recording_id: str
    device_id: str
    category: int


@dataclass(frozen=True, slots=True)
class FullRecordingSummary:
    """Validated complete summary response for one recording."""

    recording_id: str
    transcription_status: int
    transcription: str
    summary: str
    template: str
    atmosphere: str
    todos: tuple[SummaryTodo, ...]
    speakers: tuple[Speaker, ...]


class MindClipApi:
    """Minimal async client for ingestion-only MindClip API access."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token: str,
        secret: str,
        *,
        clock: Callable[[], float] = time.time,
        nonce_factory: Callable[[], object] = uuid4,
        request_timeout: float = API_REQUEST_TIMEOUT,
    ) -> None:
        """Initialize the API client."""
        self._session = session
        self._token = token
        self._secret = secret
        self._clock = clock
        self._nonce_factory = nonce_factory
        self._request_timeout = request_timeout

    def _request_headers(self) -> dict[str, str]:
        """Return fresh SwitchBot v1.1 authentication headers."""
        timestamp = str(int(self._clock() * 1000))
        nonce = str(self._nonce_factory())
        message = f"{self._token}{timestamp}{nonce}".encode()
        signature = base64.b64encode(
            hmac.new(self._secret.encode(), message, hashlib.sha256).digest()
        ).decode()
        return {
            "Authorization": self._token,
            "sign": signature,
            "nonce": nonce,
            "t": timestamp,
            "Content-Type": "application/json",
        }

    async def _async_request(
        self, path: str, *, params: Mapping[str, str | int] | None = None
    ) -> Mapping[str, Any]:
        """Make one request and return a validated successful response body."""
        try:
            async with asyncio.timeout(self._request_timeout):
                async with self._session.get(
                    f"{API_BASE_URL}{path}",
                    headers=self._request_headers(),
                    params=params,
                ) as response:
                    if response.status in _AUTH_STATUS_CODES:
                        raise MindClipAuthError("SwitchBot authentication failed")
                    if response.status == 429:
                        raise MindClipRateLimitError(
                            _parse_retry_after(response.headers.get("Retry-After"))
                        )
                    if not 200 <= response.status < 300:
                        raise MindClipCommunicationError(
                            f"SwitchBot HTTP request failed with status {response.status}"
                        )
                    try:
                        payload = await response.json(content_type=None)
                    except (aiohttp.ClientError, ValueError) as err:
                        raise MindClipSchemaError(
                            "SwitchBot returned invalid JSON"
                        ) from err
        except MindClipApiError:
            raise
        except TimeoutError as err:
            raise MindClipCommunicationError("SwitchBot request timed out") from err
        except aiohttp.ClientError as err:
            raise MindClipCommunicationError(
                "Unable to communicate with SwitchBot"
            ) from err

        if not isinstance(payload, Mapping):
            raise MindClipSchemaError("SwitchBot response is not an object")

        message = payload.get("message")
        message_text = message.lower() if isinstance(message, str) else ""
        if any(part in message_text for part in _AUTH_MESSAGE_PARTS):
            raise MindClipAuthError("SwitchBot authentication failed")
        status_code = _parse_status_code(payload.get("statusCode"))
        if status_code in _AUTH_STATUS_CODES:
            raise MindClipAuthError("SwitchBot authentication failed")
        if status_code != _SUCCESS_STATUS:
            raise MindClipResponseError(status_code)

        return _require_mapping(payload.get("body"), "response body")

    async def async_get_devices(self) -> list[MindClipDevice]:
        """Discover AI MindClip devices available to the account."""
        body = await self._async_request("/devices")
        items = body.get("deviceList")
        if not isinstance(items, list):
            raise MindClipSchemaError("SwitchBot returned an invalid device list")

        devices: dict[str, MindClipDevice] = {}
        for raw_item in items:
            item = _require_mapping(raw_item, "device list item")
            if item.get("deviceType") != "AI MindClip":
                continue
            device_id = normalize_device_id(
                _require_string(item.get("deviceId"), "device ID")
            )
            name = item.get("deviceName")
            if not isinstance(name, str) or not (name := name.strip()):
                name = _entry_device_name(device_id)
            devices[device_id] = MindClipDevice(device_id=device_id, name=name)

        return sorted(devices.values(), key=lambda device: device.name.casefold())

    async def async_get_device_status(self, device_id: str) -> DeviceStatus:
        """Get and minimize device status."""
        body = await self._async_request(f"/devices/{quote(device_id, safe='')}/status")
        response_device_id = _require_string(body.get("deviceId"), "device ID")
        if normalize_device_id(response_device_id) != normalize_device_id(device_id):
            raise MindClipSchemaError("SwitchBot returned a different device")
        if body.get("deviceType") != "AI MindClip":
            raise MindClipSchemaError("Configured device is not an AI MindClip")
        # Battery telemetry is optional; it must not invalidate the other flags.
        battery = body.get("battery")
        if (
            not isinstance(battery, int)
            or isinstance(battery, bool)
            or not 0 <= battery <= 100
        ):
            battery = None
        charging = _parse_binary_status(body.get("chargingStatus"), "charge state")
        recording = _parse_binary_status(body.get("recordingStatus"), "recording state")
        uploading = _parse_binary_status(body.get("uploadStatus"), "upload state")
        has_untransferred_files = body.get("hasUntransferredFiles")
        if not isinstance(has_untransferred_files, bool):
            raise MindClipSchemaError(
                "SwitchBot returned an invalid untransferred-files state"
            )
        return DeviceStatus(
            battery=battery,
            charging=charging,
            recording=recording,
            uploading=uploading,
            has_untransferred_files=has_untransferred_files,
        )

    async def async_get_open_todo_count(self, device_id: str) -> OpenTodoCount:
        """Get bounded open To-Dos for this device."""
        todos: list[MindClipTodo] = []
        normalized_device_id = normalize_device_id(device_id)
        pages = 1
        for page_number in range(1, API_MAX_PAGES + 1):
            body = await self._async_request(
                "/mindclip/todos",
                params={
                    "completedNum": 0,
                    "pageNum": page_number,
                    "pageSize": API_PAGE_SIZE,
                },
            )
            pages, items = _parse_page(body)
            for item in items:
                item_device_id = _require_string(item.get("deviceID"), "device ID")
                is_completed = item.get("isCompleted")
                if not isinstance(is_completed, bool):
                    raise MindClipSchemaError(
                        "SwitchBot returned an invalid To-Do completion state"
                    )
                if (
                    not is_completed
                    and normalize_device_id(item_device_id) == normalized_device_id
                ):
                    todos.append(_parse_todo(item))
            if page_number >= pages:
                return OpenTodoCount(
                    count=len(todos), truncated=False, items=tuple(todos)
                )
        return OpenTodoCount(
            count=len(todos),
            truncated=pages > API_MAX_PAGES,
            items=tuple(todos),
        )

    async def async_get_recordings(self, device_id: str) -> RecordingCollection:
        """Get a bounded recording count and latest recording metadata."""
        recordings: list[Recording] = []
        pages = 1
        total = 0
        for page_number in range(1, API_MAX_PAGES + 1):
            body = await self._async_request(
                "/mindclip/recordings",
                params={
                    "deviceID": device_id,
                    "pageNum": page_number,
                    "pageSize": API_PAGE_SIZE,
                },
            )
            pages, items = _parse_page(body)
            if page_number == 1:
                total = _require_non_negative_integer(body.get("total"), "total")
            recordings.extend(_parse_recording(item) for item in items)
            if page_number >= pages:
                break

        latest = max(recordings, key=lambda item: item.created_time, default=None)
        latest_transcribed = max(
            (
                recording
                for recording in recordings
                if recording.transcription_status == 2
            ),
            key=lambda item: item.created_time,
            default=None,
        )
        return RecordingCollection(
            total=total,
            latest=latest,
            latest_transcribed=latest_transcribed,
            truncated=pages > API_MAX_PAGES,
        )

    async def async_list_recordings(self, device_id: str, limit: int) -> RecordingList:
        """Get one bounded page of recent recording metadata."""
        body = await self._async_request(
            "/mindclip/recordings",
            params={
                "deviceID": device_id,
                "pageNum": 1,
                "pageSize": limit,
            },
        )
        pages, items = _parse_page(body)
        total = _require_non_negative_integer(body.get("total"), "total")
        recordings = tuple(
            sorted(
                (_parse_recording_list_item(item, device_id) for item in items),
                key=lambda item: item.created_time,
                reverse=True,
            )[:limit]
        )
        return RecordingList(
            recordings=recordings,
            total=total,
            more=pages > 1 or total > len(recordings),
        )

    async def async_get_summary(self, recording_id: str) -> RecordingSummary:
        """Get only the short AI summary required by the summary entity."""
        body = await self._async_request(
            f"/mindclip/summaries/{quote(recording_id, safe='')}"
        )
        response_recording_id = _require_string(body.get("fileID"), "recording ID")
        if response_recording_id != recording_id:
            raise MindClipSchemaError("SwitchBot returned a different recording")
        summary = body.get("aiSummaryResult")
        if not isinstance(summary, str):
            raise MindClipSchemaError("SwitchBot returned an invalid summary")
        short_text = summary.strip()[:SUMMARY_ATTRIBUTE_LIMIT] or None
        return RecordingSummary(recording_id=recording_id, short_text=short_text)

    async def async_get_recording_detail(
        self, recording_id: str, expected_device_id: str
    ) -> RecordingDetail:
        """Get validated recording details scoped to one configured MindClip."""
        body = await self._async_request(
            f"/mindclip/recordings/{quote(recording_id, safe='')}"
        )
        response_recording_id = _require_bounded_string(
            body.get("id"), "recording ID", MAX_STATE_LENGTH
        )
        if response_recording_id != recording_id:
            raise MindClipSchemaError("SwitchBot returned a different recording")
        device_id = _require_bounded_string(
            body.get("deviceID"), "device ID", MAX_STATE_LENGTH
        )
        if normalize_device_id(device_id) != normalize_device_id(expected_device_id):
            raise MindClipSchemaError(
                "SwitchBot returned a recording from another device"
            )
        return RecordingDetail(
            recording_id=response_recording_id,
            display_name=_require_bounded_string(
                body.get("displayName"),
                "recording display name",
                MAX_STATE_LENGTH,
                allow_empty=True,
            ),
            recording_length=_require_non_negative_integer(
                body.get("recordingLen"), "recording length"
            ),
            file_size=_require_non_negative_integer(body.get("fileSize"), "file size"),
            device_id=device_id,
            transcription_status=_parse_transcription_status(
                body.get("transcribeStatus")
            ),
            created_time=_require_non_negative_integer(
                body.get("createdTime"), "recording creation time"
            ),
            folder_id=_require_non_negative_integer(body.get("folderID"), "folder ID"),
            emoji=_require_bounded_string(
                body.get("emoji"), "recording emoji", MAX_STATE_LENGTH, allow_empty=True
            ),
            is_system=_require_boolean(body.get("isSystem"), "system-folder state"),
        )

    async def async_get_transcript(self, recording_id: str) -> RecordingTranscript:
        """Get a validated transcript without interpreting its text."""
        body = await self._async_request(
            f"/mindclip/recordings/{quote(recording_id, safe='')}/transcript"
        )
        return RecordingTranscript(
            recording_id=recording_id,
            transcription_status=_parse_transcription_status(
                body.get("transcribeStatus")
            ),
            transcription=_require_bounded_string(
                body.get("transcribeResult"),
                "transcription",
                ACTION_MAX_TEXT_LENGTH,
                allow_empty=True,
            ),
            speakers=_parse_speakers(body.get("speakers"), full=False),
        )

    async def async_get_full_summary(
        self, recording_id: str, expected_device_id: str
    ) -> FullRecordingSummary:
        """Get a validated complete summary without storing private content."""
        body = await self._async_request(
            f"/mindclip/summaries/{quote(recording_id, safe='')}"
        )
        response_recording_id = _require_bounded_string(
            body.get("fileID"), "recording ID", MAX_STATE_LENGTH
        )
        if response_recording_id != recording_id:
            raise MindClipSchemaError("SwitchBot returned a different recording")
        return FullRecordingSummary(
            recording_id=response_recording_id,
            transcription_status=_parse_transcription_status(
                body.get("transcribeStatus")
            ),
            transcription=_require_bounded_string(
                body.get("transcribeResult"),
                "transcription",
                ACTION_MAX_TEXT_LENGTH,
                allow_empty=True,
            ),
            summary=_require_bounded_string(
                body.get("aiSummaryResult"),
                "AI summary",
                ACTION_MAX_TEXT_LENGTH,
                allow_empty=True,
            ),
            template=_require_bounded_string(
                body.get("aiTemplateResult"),
                "AI template",
                ACTION_MAX_TEXT_LENGTH,
                allow_empty=True,
            ),
            atmosphere=_require_bounded_string(
                body.get("aiAtmoResult"),
                "AI atmosphere",
                ACTION_MAX_TEXT_LENGTH,
                allow_empty=True,
            ),
            todos=_parse_summary_todos(
                body.get("aiTodoList"), recording_id, expected_device_id
            ),
            speakers=_parse_speakers(body.get("speakers"), full=True),
        )


def normalize_device_id(device_id: str) -> str:
    """Normalize a stable SwitchBot device identifier."""
    return device_id.strip().upper()


def _entry_device_name(device_id: str) -> str:
    """Return a fallback name for a discovered device."""
    return f"MindClip {device_id[-6:]}"


def _parse_page(body: Mapping[str, Any]) -> tuple[int, list[Mapping[str, Any]]]:
    """Validate the common paginated response fields."""
    pages = _require_non_negative_integer(body.get("pages"), "page count")
    items = body.get("list")
    if not isinstance(items, list):
        raise MindClipSchemaError("SwitchBot response has no valid item list")
    parsed_items: list[Mapping[str, Any]] = []
    for item in items:
        parsed_items.append(_require_mapping(item, "list item"))
    return pages, parsed_items


def _parse_recording(item: Mapping[str, Any]) -> Recording:
    """Return only safe recording fields needed for entity state."""
    recording_id = _require_string(item.get("id"), "recording ID")
    if len(recording_id) > MAX_STATE_LENGTH:
        raise MindClipSchemaError("SwitchBot returned an invalid recording ID")
    raw_title = item.get("displayName")
    title = (
        raw_title.strip()[:MAX_STATE_LENGTH]
        if isinstance(raw_title, str) and raw_title.strip()
        else _UNTITLED_RECORDING
    )
    created_time = _require_non_negative_integer(
        item.get("createdTime"), "recording creation time"
    )
    transcription_status = _require_non_negative_integer(
        item.get("transcribeStatus"), "transcription status"
    )
    if transcription_status > 5:
        raise MindClipSchemaError("SwitchBot returned an invalid transcription status")
    return Recording(
        recording_id=recording_id,
        title=title,
        created_time=created_time,
        transcription_status=transcription_status,
    )


def _parse_recording_list_item(
    item: Mapping[str, Any], expected_device_id: str
) -> RecordingListItem:
    """Return validated metadata for a recent-recordings response."""
    device_id = _require_bounded_string(
        item.get("deviceID"), "device ID", MAX_STATE_LENGTH
    )
    if normalize_device_id(device_id) != normalize_device_id(expected_device_id):
        raise MindClipSchemaError("SwitchBot returned a recording from another device")
    raw_title = item.get("displayName")
    title = (
        raw_title.strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else _UNTITLED_RECORDING
    )
    if len(title) > MAX_STATE_LENGTH:
        raise MindClipSchemaError("SwitchBot returned an invalid recording title")
    return RecordingListItem(
        recording_id=_require_bounded_string(
            item.get("id"), "recording ID", MAX_STATE_LENGTH
        ),
        title=title,
        created_time=_require_non_negative_integer(
            item.get("createdTime"), "recording creation time"
        ),
        recording_length=_require_non_negative_integer(
            item.get("recordingLen"), "recording length"
        ),
        file_size=_require_non_negative_integer(item.get("fileSize"), "file size"),
        transcription_status=_parse_transcription_status(item.get("transcribeStatus")),
    )


def _parse_todo(item: Mapping[str, Any]) -> MindClipTodo:
    """Return bounded fields needed for pending tracking."""
    recording_id = _require_string(item.get("fileID"), "recording ID")
    created_time = _require_non_negative_integer(
        item.get("createdTime"), "To-Do creation time"
    )
    title = _require_string(item.get("title"), "To-Do title")[:MAX_STATE_LENGTH]
    reminder_time = _require_non_negative_integer(
        item.get("reminderTime", 0), "To-Do reminder time"
    )
    uid = hashlib.sha256(f"{recording_id}|{created_time}".encode()).hexdigest()
    return MindClipTodo(
        uid=uid,
        title=title,
        created_time=created_time,
        reminder_time=reminder_time or None,
    )


def _parse_speakers(value: object, *, full: bool) -> tuple[Speaker, ...]:
    """Parse a bounded speaker collection."""
    items = _require_bounded_list(value, "speaker list")
    speakers: list[Speaker] = []
    for raw_item in items:
        item = _require_mapping(raw_item, "speaker")
        light_color = None
        dark_color = None
        confidence = None
        if full:
            light_color = _require_bounded_string(
                item.get("lightColor"),
                "speaker light color",
                ACTION_MAX_COLOR_LENGTH,
                allow_empty=True,
            )
            dark_color = _require_bounded_string(
                item.get("darkColor"),
                "speaker dark color",
                ACTION_MAX_COLOR_LENGTH,
                allow_empty=True,
            )
            confidence = _require_confidence(item.get("speakerConfidence"))
        speakers.append(
            Speaker(
                speaker=_require_bounded_string(
                    item.get("speaker"), "speaker ID", MAX_STATE_LENGTH
                ),
                speaker_name=_require_bounded_string(
                    item.get("speakerName"),
                    "speaker name",
                    MAX_STATE_LENGTH,
                    allow_empty=True,
                ),
                light_color=light_color,
                dark_color=dark_color,
                confidence=confidence,
            )
        )
    return tuple(speakers)


def _parse_summary_todos(
    value: object, expected_recording_id: str, expected_device_id: str
) -> tuple[SummaryTodo, ...]:
    """Parse a bounded collection of summary To-Dos."""
    items = _require_bounded_list(value, "summary To-Do list")
    todos: list[SummaryTodo] = []
    for raw_item in items:
        item = _require_mapping(raw_item, "summary To-Do")
        todo = SummaryTodo(
            title=_require_bounded_string(
                item.get("title"), "To-Do title", MAX_STATE_LENGTH
            ),
            reminder_time=_require_non_negative_integer(
                item.get("reminderTime"), "To-Do reminder time"
            ),
            is_completed=_require_boolean(
                item.get("isCompleted"), "To-Do completion state"
            ),
            created_time=_require_non_negative_integer(
                item.get("createdTime"), "To-Do creation time"
            ),
            recording_id=_require_bounded_string(
                item.get("fileID"), "recording ID", MAX_STATE_LENGTH
            ),
            device_id=_require_bounded_string(
                item.get("deviceID"), "device ID", MAX_STATE_LENGTH
            ),
            category=_require_non_negative_integer(
                item.get("category"), "To-Do category"
            ),
        )
        if todo.recording_id != expected_recording_id or normalize_device_id(
            todo.device_id
        ) != normalize_device_id(expected_device_id):
            raise MindClipSchemaError(
                "SwitchBot returned summary data from another recording or device"
            )
        todos.append(todo)
    return tuple(todos)


def _require_bounded_list(value: object, field: str) -> list[object]:
    """Return a bounded list or raise a sanitized schema error."""
    if not isinstance(value, list) or len(value) > ACTION_MAX_LIST_ITEMS:
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return value


def _require_bounded_string(
    value: object, field: str, maximum: int, *, allow_empty: bool = False
) -> str:
    """Return a bounded string or raise a sanitized schema error."""
    if (
        not isinstance(value, str)
        or (not allow_empty and not value)
        or len(value) > maximum
    ):
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return value


def _require_mapping(value: object, field: str) -> Mapping[str, Any]:
    """Return a mapping or raise a sanitized schema error."""
    if not isinstance(value, Mapping):
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return value


def _require_string(value: object, field: str) -> str:
    """Return a non-empty string or raise a sanitized schema error."""
    if not isinstance(value, str) or not value:
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return value


def _require_integer(value: object, field: str) -> int:
    """Return an integer or raise a sanitized schema error."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return value


def _require_non_negative_integer(value: object, field: str) -> int:
    """Return a non-negative integer or raise a sanitized schema error."""
    result = _require_integer(value, field)
    if result < 0:
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return result


def _require_boolean(value: object, field: str) -> bool:
    """Return a boolean or raise a sanitized schema error."""
    if not isinstance(value, bool):
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return value


def _require_confidence(value: object) -> float:
    """Return a finite confidence value from zero through one."""
    if (
        not isinstance(value, int | float)
        or isinstance(value, bool)
        or not math.isfinite(value)
        or not 0 <= value <= 1
    ):
        raise MindClipSchemaError("SwitchBot returned an invalid speaker confidence")
    return float(value)


def _parse_transcription_status(value: object) -> int:
    """Parse a documented transcription status."""
    status = _require_non_negative_integer(value, "transcription status")
    if status > 5:
        raise MindClipSchemaError("SwitchBot returned an invalid transcription status")
    return status


def _parse_binary_status(value: object, field: str) -> bool:
    """Parse a documented zero-or-one status."""
    result = _require_integer(value, field)
    if result not in (0, 1):
        raise MindClipSchemaError(f"SwitchBot returned an invalid {field}")
    return bool(result)


def _parse_retry_after(value: str | None) -> int | None:
    """Parse a bounded Retry-After delta in seconds."""
    if value is None or not value.isascii() or not value.isdigit():
        return None
    retry_after = int(value)
    if retry_after > _MAX_RETRY_AFTER_SECONDS:
        return _MAX_RETRY_AFTER_SECONDS
    return retry_after


def _parse_status_code(value: object) -> int:
    """Return a bounded numeric status without retaining arbitrary content."""
    if isinstance(value, str):
        if not (value.isascii() and value.isdigit() and len(value) <= 4):
            raise MindClipSchemaError("SwitchBot response has no valid status")
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 9999:
        raise MindClipSchemaError("SwitchBot response has no valid status")
    return value
