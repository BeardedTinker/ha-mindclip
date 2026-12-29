"""Tests for the MindClip API client."""

from collections.abc import Mapping
from typing import Any

import aiohttp
import pytest

from custom_components.mindclip import api as api_module
from custom_components.mindclip.api import (
    FullRecordingSummary,
    MindClipApi,
    MindClipAuthError,
    MindClipCommunicationError,
    MindClipDevice,
    MindClipRateLimitError,
    MindClipResponseError,
    MindClipSchemaError,
    RecordingDetail,
    RecordingList,
    RecordingListItem,
    RecordingTranscript,
    Speaker,
    SummaryTodo,
)
from custom_components.mindclip.const import (
    ACTION_MAX_TEXT_LENGTH,
    API_BASE_URL,
    SUMMARY_ATTRIBUTE_LIMIT,
)

DEVICE_ID = "MINDCLIP-TEST-001"


class FakeResponse:
    """Small aiohttp response context-manager fake."""

    def __init__(
        self,
        payload: object,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Initialize a fake response."""
        self.payload = payload
        self.status = status
        self.headers = headers or {}

    async def __aenter__(self) -> FakeResponse:
        """Enter the response context."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Exit the response context."""

    async def json(self, *, content_type: None = None) -> object:
        """Return the configured JSON payload."""
        return self.payload


class FakeSession:
    """Small aiohttp client-session fake."""

    def __init__(self, *responses: FakeResponse) -> None:
        """Initialize the queued responses."""
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str | int] | None,
    ) -> FakeResponse:
        """Record the request and return the next response."""
        self.calls.append({"url": url, "headers": headers, "params": params})
        return self.responses.pop(0)


class InvalidJsonResponse(FakeResponse):
    """Response that cannot be decoded as JSON."""

    async def json(self, *, content_type: None = None) -> object:
        """Raise the same error as an invalid JSON response."""
        raise ValueError


class SlowResponse(FakeResponse):
    """Response that exceeds the configured request timeout."""

    async def __aenter__(self) -> SlowResponse:
        """Wait long enough for the request timeout to expire."""
        await api_module.asyncio.sleep(0.02)
        return self


class FailingSession:
    """Session that fails before receiving a response."""

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str | int] | None,
    ) -> FakeResponse:
        """Raise a representative aiohttp connection error."""
        raise aiohttp.ClientConnectionError


def _success(body: object) -> FakeResponse:
    """Return a successful SwitchBot response."""
    return FakeResponse({"statusCode": 100, "message": "success", "body": body})


@pytest.mark.asyncio
async def test_request_timeout_raises_communication_error() -> None:
    """A request timeout is exposed as a stable API communication error."""
    session = FakeSession(SlowResponse({}))
    client = MindClipApi(
        session,  # type: ignore[arg-type]
        "token",
        "secret",
        request_timeout=0.001,
    )

    with pytest.raises(MindClipCommunicationError, match="request timed out"):
        await client.async_get_devices()


@pytest.mark.asyncio
async def test_client_error_raises_communication_error() -> None:
    """An aiohttp failure is exposed as a stable API communication error."""
    client = MindClipApi(
        FailingSession(),  # type: ignore[arg-type]
        "token",
        "secret",
    )

    with pytest.raises(MindClipCommunicationError, match="communicate"):
        await client.async_get_devices()


@pytest.mark.asyncio
async def test_invalid_json_raises_schema_error() -> None:
    """An undecodable response is exposed as a schema error."""
    session = FakeSession(InvalidJsonResponse({}))
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipSchemaError, match="invalid JSON"):
        await client.async_get_devices()


@pytest.mark.asyncio
async def test_device_discovery_filters_mindclips() -> None:
    """Device discovery returns only normalized AI MindClip devices."""
    session = FakeSession(
        _success(
            {
                "deviceList": [
                    {
                        "deviceId": "hub-one",
                        "deviceName": "Hub",
                        "deviceType": "Hub 2",
                    },
                    {
                        "deviceId": "mindclip-test-001",
                        "deviceName": "Pocket notes",
                        "deviceType": "AI MindClip",
                    },
                ],
                "infraredRemoteList": [],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    devices = await client.async_get_devices()

    assert devices == [MindClipDevice(DEVICE_ID, "Pocket notes")]
    assert session.calls[0]["url"] == f"{API_BASE_URL}/devices"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("battery_fields", "expected_battery"),
    [
        ({}, None),
        ({"battery": None}, None),
        ({"battery": "50"}, None),
        ({"battery": 50.0}, None),
        ({"battery": True}, None),
        ({"battery": -1}, None),
        ({"battery": 101}, None),
        ({"battery": 0}, 0),
        ({"battery": 100}, 100),
    ],
)
async def test_device_status_preserves_flags_with_optional_battery(
    battery_fields: dict[str, object], expected_battery: int | None
) -> None:
    """Missing or invalid battery telemetry does not invalidate device status."""
    session = FakeSession(
        _success(
            {
                "deviceId": DEVICE_ID,
                "deviceType": "AI MindClip",
                "chargingStatus": 1,
                "recordingStatus": 0,
                "uploadStatus": 1,
                "hasUntransferredFiles": True,
                **battery_fields,
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    status = await client.async_get_device_status(DEVICE_ID)

    assert status.battery == expected_battery
    assert status.charging is True
    assert status.recording is False
    assert status.uploading is True
    assert status.has_untransferred_files is True


@pytest.mark.asyncio
async def test_deterministic_request_signing() -> None:
    """Every request contains a deterministic valid signature."""
    session = FakeSession(
        _success(
            {
                "deviceId": DEVICE_ID,
                "deviceType": "AI MindClip",
                "battery": 87,
                "chargingStatus": 1,
                "recordingStatus": 0,
                "uploadStatus": 1,
                "hasUntransferredFiles": True,
            }
        )
    )
    client = MindClipApi(
        session,  # type: ignore[arg-type]
        "token",
        "secret",
        clock=lambda: 1700000000.123,
        nonce_factory=lambda: "fixed-nonce",
    )

    status = await client.async_get_device_status(DEVICE_ID)

    assert status.charging is True
    assert status.battery == 87
    assert status.recording is False
    assert status.uploading is True
    assert status.has_untransferred_files is True
    assert session.calls == [
        {
            "url": f"{API_BASE_URL}/devices/{DEVICE_ID}/status",
            "headers": {
                "Authorization": "token",
                "sign": "bswPa97bfK+JqPT0ovgOfua8GxlBX2SbVU5fJE/x0pE=",
                "nonce": "fixed-nonce",
                "t": "1700000000123",
                "Content-Type": "application/json",
            },
            "params": None,
        }
    ]


@pytest.mark.asyncio
async def test_rate_limit_exposes_bounded_retry_after() -> None:
    """A 429 response exposes a safe bounded retry delay."""
    session = FakeSession(
        FakeResponse({}, status=429, headers={"Retry-After": "999999"})
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipRateLimitError) as error:
        await client.async_get_devices()

    assert error.value.retry_after == 86400


@pytest.mark.asyncio
async def test_todo_pagination_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """To-Do pagination stops at the configured safety bound."""
    monkeypatch.setattr(api_module, "API_MAX_PAGES", 2)
    page = {
        "pages": 3,
        "list": [
            {
                "deviceID": DEVICE_ID,
                "isCompleted": False,
                "fileID": "recording-one",
                "createdTime": 1000,
                "reminderTime": 2000,
                "title": "Call the office",
            }
        ],
    }
    session = FakeSession(_success(page), _success(page))
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    result = await client.async_get_open_todo_count(DEVICE_ID)

    assert result.count == 2
    assert result.truncated is True
    assert result.items[0].title == "Call the office"
    assert result.items[0].reminder_time == 2000
    assert len(result.items[0].uid) == 64
    assert len(session.calls) == 2
    assert session.calls[0]["params"] == {
        "completedNum": 0,
        "pageNum": 1,
        "pageSize": 100,
    }
    assert session.calls[1]["params"]["pageNum"] == 2


@pytest.mark.asyncio
async def test_api_errors_do_not_include_response_content() -> None:
    """API exceptions expose only a status code, never response content."""
    private_content = "private-token private-secret private-recording-title"
    session = FakeSession(
        FakeResponse(
            {"statusCode": 190, "message": private_content, "body": private_content}
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipResponseError) as error:
        await client.async_get_open_todo_count(DEVICE_ID)

    assert error.value.status_code == 190
    assert private_content not in str(error.value)


@pytest.mark.asyncio
async def test_arbitrary_status_content_is_not_echoed() -> None:
    """A non-numeric status is rejected without including its content."""
    private_content = "private-token-in-status"
    session = FakeSession(
        FakeResponse({"statusCode": private_content, "message": "failed", "body": {}})
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipSchemaError) as error:
        await client.async_get_open_todo_count(DEVICE_ID)

    assert private_content not in str(error.value)


@pytest.mark.asyncio
async def test_switchbot_auth_status_raises_auth_error() -> None:
    """Authentication failures in a successful HTTP response are explicit."""
    session = FakeSession(
        FakeResponse({"statusCode": "401", "message": "Unauthorized", "body": {}})
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipAuthError):
        await client.async_get_open_todo_count(DEVICE_ID)


@pytest.mark.asyncio
async def test_switchbot_forbidden_status_is_not_an_auth_error() -> None:
    """Permission and missing-resource errors do not trigger reauthentication."""
    session = FakeSession(
        FakeResponse({"statusCode": "403", "message": "Forbidden", "body": {}})
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipResponseError) as error:
        await client.async_get_open_todo_count(DEVICE_ID)

    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_summary_path_is_encoded_and_text_is_capped() -> None:
    """Recording IDs are path-encoded and summary attributes stay bounded."""
    recording_id = "recording/with spaces"
    session = FakeSession(
        _success(
            {
                "fileID": recording_id,
                "aiSummaryResult": "x" * (SUMMARY_ATTRIBUTE_LIMIT + 20),
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    summary = await client.async_get_summary(recording_id)

    assert len(summary.short_text or "") == SUMMARY_ATTRIBUTE_LIMIT
    assert session.calls[0]["url"].endswith("/recording%2Fwith%20spaces")


@pytest.mark.asyncio
async def test_recordings_track_latest_and_latest_transcribed() -> None:
    """A recording in progress does not replace the latest completed transcript."""
    session = FakeSession(
        _success(
            {
                "total": 2,
                "pages": 1,
                "list": [
                    {
                        "id": "recording-new",
                        "displayName": "New recording",
                        "createdTime": 2000,
                        "transcribeStatus": 1,
                    },
                    {
                        "id": "recording-ready",
                        "displayName": "Ready recording",
                        "createdTime": 1000,
                        "transcribeStatus": 2,
                    },
                ],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    recordings = await client.async_get_recordings(DEVICE_ID)

    assert recordings.latest is not None
    assert recordings.latest.recording_id == "recording-new"
    assert recordings.latest_transcribed is not None
    assert recordings.latest_transcribed.recording_id == "recording-ready"


@pytest.mark.asyncio
async def test_recent_recording_list_is_bounded_sorted_and_device_scoped() -> None:
    """The card list uses one bounded page with validated metadata."""
    session = FakeSession(
        _success(
            {
                "total": 7,
                "pages": 2,
                "list": [
                    {
                        "id": "recording-old",
                        "displayName": "Older recording",
                        "recordingLen": 65,
                        "fileSize": 1024,
                        "deviceID": DEVICE_ID.lower(),
                        "transcribeStatus": 2,
                        "createdTime": 1000,
                    },
                    {
                        "id": "recording-new",
                        "displayName": "New recording",
                        "recordingLen": 125,
                        "fileSize": 2048,
                        "deviceID": DEVICE_ID,
                        "transcribeStatus": 1,
                        "createdTime": 2000,
                    },
                ],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    result = await client.async_list_recordings(DEVICE_ID, 2)

    assert result == RecordingList(
        recordings=(
            RecordingListItem("recording-new", "New recording", 2000, 125, 2048, 1),
            RecordingListItem("recording-old", "Older recording", 1000, 65, 1024, 2),
        ),
        total=7,
        more=True,
    )
    assert session.calls[0]["params"] == {
        "deviceID": DEVICE_ID,
        "pageNum": 1,
        "pageSize": 2,
    }


@pytest.mark.asyncio
async def test_recent_recording_list_rejects_another_device() -> None:
    """List responses cannot cross the configured MindClip boundary."""
    session = FakeSession(
        _success(
            {
                "total": 1,
                "pages": 1,
                "list": [
                    {
                        "id": "recording-one",
                        "displayName": "Unexpected",
                        "recordingLen": 1,
                        "fileSize": 1,
                        "deviceID": "OTHER-DEVICE",
                        "transcribeStatus": 2,
                        "createdTime": 1,
                    }
                ],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipSchemaError, match="another device"):
        await client.async_list_recordings(DEVICE_ID, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("display_name", [None, "", "   "])
async def test_recordings_accept_missing_or_empty_title(display_name: object) -> None:
    """A recording without a usable title does not hide the full collection."""
    session = FakeSession(
        _success(
            {
                "total": 1,
                "pages": 1,
                "list": [
                    {
                        "id": "recording-untitled",
                        "displayName": display_name,
                        "createdTime": 2000,
                        "transcribeStatus": 2,
                    }
                ],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    recordings = await client.async_get_recordings(DEVICE_ID)

    assert recordings.total == 1
    assert recordings.latest is not None
    assert recordings.latest.title == "Untitled recording"
    assert recordings.latest_transcribed == recordings.latest


@pytest.mark.asyncio
async def test_recording_detail_is_validated_and_path_encoded() -> None:
    """Recording details are complete, scoped, and safely requested."""
    recording_id = "recording/with spaces"
    session = FakeSession(
        _success(
            {
                "id": recording_id,
                "displayName": "Team sync",
                "recordingLen": 1820,
                "fileSize": 2931456,
                "deviceID": DEVICE_ID.lower(),
                "transcribeStatus": 2,
                "createdTime": 1780060800000,
                "folderID": 3,
                "emoji": "note",
                "isSystem": False,
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    detail = await client.async_get_recording_detail(recording_id, DEVICE_ID)

    assert detail == RecordingDetail(
        recording_id=recording_id,
        display_name="Team sync",
        recording_length=1820,
        file_size=2931456,
        device_id=DEVICE_ID.lower(),
        transcription_status=2,
        created_time=1780060800000,
        folder_id=3,
        emoji="note",
        is_system=False,
    )
    assert session.calls[0]["url"].endswith("/recording%2Fwith%20spaces")


@pytest.mark.asyncio
async def test_recording_detail_rejects_another_device() -> None:
    """A recording from another device cannot cross a config-entry boundary."""
    session = FakeSession(
        _success(
            {
                "id": "recording-one",
                "displayName": "Team sync",
                "recordingLen": 1,
                "fileSize": 1,
                "deviceID": "OTHER-DEVICE",
                "transcribeStatus": 2,
                "createdTime": 1,
                "folderID": 1,
                "emoji": "",
                "isSystem": False,
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipSchemaError, match="another device"):
        await client.async_get_recording_detail("recording-one", DEVICE_ID)


@pytest.mark.asyncio
async def test_transcript_preserves_encoded_text() -> None:
    """Transcript content is returned unchanged rather than decoded or reshaped."""
    encoded_transcript = (
        '{"segments":[{"id":"s1","text":"Meetings Tomorrow",'
        '"speaker":"speaker_1","start":0,"end":1200}]}'
    )
    session = FakeSession(
        _success(
            {
                "transcribeStatus": 2,
                "transcribeResult": encoded_transcript,
                "speakers": [{"speaker": "speaker_1", "speakerName": "John"}],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    transcript = await client.async_get_transcript("recording-one")

    assert transcript == RecordingTranscript(
        recording_id="recording-one",
        transcription_status=2,
        transcription=encoded_transcript,
        speakers=(Speaker(speaker="speaker_1", speaker_name="John"),),
    )


@pytest.mark.asyncio
async def test_full_summary_returns_all_documented_content() -> None:
    """The response-only summary model retains all documented private content."""
    session = FakeSession(
        _success(
            {
                "fileID": "recording-one",
                "transcribeStatus": 2,
                "transcribeResult": "Alice: Release next week.",
                "aiSummaryResult": "Release next week.",
                "aiTemplateResult": "## Notes",
                "aiAtmoResult": "Focused",
                "aiTodoList": [
                    {
                        "title": "Send notes",
                        "reminderTime": 1780147200000,
                        "isCompleted": False,
                        "createdTime": 1780060800000,
                        "fileID": "recording-one",
                        "deviceID": DEVICE_ID,
                        "category": 1,
                    }
                ],
                "speakers": [
                    {
                        "speaker": "spk_1",
                        "speakerName": "Alice",
                        "lightColor": "#FFB300",
                        "darkColor": "#FFD54F",
                        "speakerConfidence": 0.92,
                    }
                ],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    summary = await client.async_get_full_summary("recording-one", DEVICE_ID)

    assert summary == FullRecordingSummary(
        recording_id="recording-one",
        transcription_status=2,
        transcription="Alice: Release next week.",
        summary="Release next week.",
        template="## Notes",
        atmosphere="Focused",
        todos=(
            SummaryTodo(
                title="Send notes",
                reminder_time=1780147200000,
                is_completed=False,
                created_time=1780060800000,
                recording_id="recording-one",
                device_id=DEVICE_ID,
                category=1,
            ),
        ),
        speakers=(
            Speaker(
                speaker="spk_1",
                speaker_name="Alice",
                light_color="#FFB300",
                dark_color="#FFD54F",
                confidence=0.92,
            ),
        ),
    )


@pytest.mark.asyncio
async def test_transcript_rejects_oversized_content() -> None:
    """Unexpectedly large private action responses are rejected, not truncated."""
    session = FakeSession(
        _success(
            {
                "transcribeStatus": 2,
                "transcribeResult": "x" * (ACTION_MAX_TEXT_LENGTH + 1),
                "speakers": [],
            }
        )
    )
    client = MindClipApi(session, "token", "secret")  # type: ignore[arg-type]

    with pytest.raises(MindClipSchemaError, match="invalid transcription"):
        await client.async_get_transcript("recording-one")
