"""Tests for the MindClip coordinator."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry

from custom_components.mindclip.api import (
    DeviceStatus,
    MindClipAuthError,
    MindClipCommunicationError,
    MindClipRateLimitError,
    MindClipSchemaError,
    MindClipTodo,
    OpenTodoCount,
    Recording,
    RecordingCollection,
    RecordingSummary,
)
from custom_components.mindclip.const import (
    CONF_API_SECRET,
    CONF_API_TOKEN,
    CONF_DEVICE_ID,
    DOMAIN,
)
from custom_components.mindclip.coordinator import MindClipCoordinator
from custom_components.mindclip.todo_store import PendingTodo

DEVICE_ID = "MINDCLIP-TEST-001"


def _entry() -> MockConfigEntry:
    """Return a synthetic config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_API_TOKEN: "token",
            CONF_API_SECRET: "secret",
            CONF_DEVICE_ID: DEVICE_ID,
        },
        unique_id=DEVICE_ID,
    )


async def test_optional_failures_preserve_todo_and_recording_data(hass) -> None:
    """Optional endpoint failures degrade only related values."""
    api = MagicMock()
    api.async_get_open_todo_count = AsyncMock(
        return_value=OpenTodoCount(count=3, truncated=False)
    )
    api.async_get_device_status = AsyncMock(
        side_effect=MindClipCommunicationError("unavailable")
    )
    api.async_get_recordings = AsyncMock(
        return_value=RecordingCollection(
            total=2,
            latest=Recording("recording-one", "Planning", 1000, 2),
            latest_transcribed=Recording("recording-one", "Planning", 1000, 2),
            truncated=False,
        )
    )
    api.async_get_summary = AsyncMock(
        side_effect=MindClipSchemaError("invalid summary")
    )
    coordinator = MindClipCoordinator(hass, _entry(), api, DEVICE_ID)

    data = await coordinator._async_update_data()

    assert data.open_todo_count == 3
    assert data.device_status_healthy is False
    assert data.charging is None
    assert data.recordings_healthy is True
    assert data.recording_count == 2
    assert data.latest_recording_title == "Planning"
    assert data.summary_healthy is False
    assert data.latest_summary is None
    assert data.degraded is True


async def test_auth_failure_from_optional_endpoint_starts_reauth(hass) -> None:
    """Authentication failure from any endpoint aborts the refresh."""
    api = MagicMock()
    api.async_get_open_todo_count = AsyncMock(
        return_value=OpenTodoCount(count=0, truncated=False)
    )
    api.async_get_device_status = AsyncMock(
        side_effect=MindClipAuthError("authentication failed")
    )
    coordinator = MindClipCoordinator(hass, _entry(), api, DEVICE_ID)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_successful_refresh_collects_minimal_data(hass) -> None:
    """A successful refresh returns only entity-facing data."""
    api = MagicMock()
    api.async_get_open_todo_count = AsyncMock(
        return_value=OpenTodoCount(count=1, truncated=True)
    )
    api.async_get_device_status = AsyncMock(
        return_value=DeviceStatus(
            battery=75,
            charging=True,
            recording=False,
            uploading=False,
            has_untransferred_files=False,
        )
    )
    api.async_get_recordings = AsyncMock(
        return_value=RecordingCollection(
            total=0,
            latest=None,
            latest_transcribed=None,
            truncated=False,
        )
    )
    api.async_get_summary = AsyncMock()
    coordinator = MindClipCoordinator(hass, _entry(), api, DEVICE_ID)

    data = await coordinator._async_update_data()

    assert data.open_todo_count == 1
    assert data.todos_truncated is True
    assert data.battery == 75
    assert data.charging is True
    assert data.recording is False
    assert data.uploading is False
    assert data.has_untransferred_files is False
    assert data.recording_count == 0
    assert data.summary_healthy is True
    api.async_get_summary.assert_not_awaited()


async def test_summary_uses_latest_transcribed_recording(hass) -> None:
    """A recording still being transcribed does not hide the latest summary."""
    api = MagicMock()
    api.async_get_open_todo_count = AsyncMock(
        return_value=OpenTodoCount(count=0, truncated=False)
    )
    api.async_get_device_status = AsyncMock(
        return_value=DeviceStatus(
            battery=75,
            charging=False,
            recording=False,
            uploading=False,
            has_untransferred_files=False,
        )
    )
    api.async_get_recordings = AsyncMock(
        return_value=RecordingCollection(
            total=2,
            latest=Recording("recording-new", "New recording", 2000, 1),
            latest_transcribed=Recording("recording-ready", "Ready recording", 1000, 2),
            truncated=False,
        )
    )
    api.async_get_summary = AsyncMock(
        return_value=RecordingSummary("recording-ready", "Ready summary")
    )
    coordinator = MindClipCoordinator(hass, _entry(), api, DEVICE_ID)

    data = await coordinator._async_update_data()
    cached_data = await coordinator._async_update_data()

    assert data.latest_recording_title == "New recording"
    assert data.latest_recording_created_at is not None
    assert data.latest_transcription_status == "in_progress"
    assert cached_data.latest_summary == data.latest_summary
    api.async_get_summary.assert_awaited_once_with("recording-ready")


@pytest.mark.parametrize("primary_endpoint", [False, True])
async def test_rate_limit_defers_manual_refresh(
    hass, monkeypatch, primary_endpoint
) -> None:
    """A manual refresh honors Retry-After from primary and optional endpoints."""
    api = MagicMock()
    api.async_get_open_todo_count = AsyncMock(
        return_value=OpenTodoCount(count=0, truncated=False)
    )
    api.async_get_device_status = AsyncMock(
        return_value=DeviceStatus(
            battery=75,
            charging=False,
            recording=False,
            uploading=False,
            has_untransferred_files=False,
        )
    )
    api.async_get_recordings = AsyncMock(
        return_value=RecordingCollection(
            total=0,
            latest=None,
            latest_transcribed=None,
            truncated=False,
        )
    )
    coordinator = MindClipCoordinator(hass, _entry(), api, DEVICE_ID)
    limited_endpoint = (
        api.async_get_open_todo_count
        if primary_endpoint
        else api.async_get_device_status
    )
    limited_endpoint.side_effect = MindClipRateLimitError(7200)
    now = 100.0
    monkeypatch.setattr("custom_components.mindclip.coordinator.monotonic", lambda: now)

    if primary_endpoint:
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
    else:
        data = await coordinator._async_update_data()
        assert data.device_status_healthy is False

    assert coordinator.update_interval == timedelta(hours=2)
    limited_endpoint.side_effect = None

    now += 7199
    await coordinator.async_request_refresh()
    api.async_get_open_todo_count.assert_awaited_once_with(DEVICE_ID)

    now += 1
    await coordinator.async_refresh()
    assert api.async_get_open_todo_count.await_count == 2
    assert coordinator.data.device_status_healthy


async def test_refresh_identifies_only_newly_discovered_todos(hass) -> None:
    """The initial baseline and updates do not produce duplicate discoveries."""
    existing = MindClipTodo("a" * 64, "Existing", 1000, None)
    new = MindClipTodo("b" * 64, "Call office", 2000, 3000)
    updated = MindClipTodo("b" * 64, "Call office today", 2000, 4000)
    api = MagicMock()
    api.async_get_open_todo_count = AsyncMock(
        side_effect=(
            OpenTodoCount(count=1, truncated=False, items=(existing,)),
            OpenTodoCount(count=2, truncated=False, items=(existing, new)),
            OpenTodoCount(count=2, truncated=False, items=(existing, new)),
            OpenTodoCount(count=2, truncated=False, items=(existing, updated)),
        )
    )
    api.async_get_device_status = AsyncMock(
        return_value=DeviceStatus(
            battery=75,
            charging=False,
            recording=False,
            uploading=False,
            has_untransferred_files=False,
        )
    )
    api.async_get_recordings = AsyncMock(
        return_value=RecordingCollection(
            total=0,
            latest=None,
            latest_transcribed=None,
            truncated=False,
        )
    )
    coordinator = MindClipCoordinator(hass, _entry(), api, DEVICE_ID)

    baseline = await coordinator._async_update_data()
    discovered = await coordinator._async_update_data()
    unchanged = await coordinator._async_update_data()
    changed = await coordinator._async_update_data()

    assert baseline.new_todos == ()
    assert discovered.new_todos == (
        PendingTodo(new.uid, new.title, new.created_time, new.reminder_time),
    )
    assert discovered.new_todos[0].uid == new.uid
    assert unchanged.new_todos == ()
    assert changed.new_todos == ()
    assert changed.pending_todos[0].title == "Call office today"
