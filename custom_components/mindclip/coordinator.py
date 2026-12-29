"""Data coordinator for the MindClip integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    MindClipApi,
    MindClipApiError,
    MindClipAuthError,
    MindClipRateLimitError,
    MindClipSchemaError,
    RecordingSummary,
)
from .const import UPDATE_INTERVAL
from .todo_store import MindClipTodoStore, PendingTodo

_LOGGER = logging.getLogger(__name__)

_TRANSCRIPTION_STATES = {
    0: "not_transcribed",
    1: "in_progress",
    2: "successful",
    3: "failed",
    4: "timed_out",
    5: "speech_to_text_failed",
}


@dataclass(frozen=True, slots=True)
class MindClipData:
    """Privacy-minimized coordinator output."""

    open_todo_count: int
    pending_todos: tuple[PendingTodo, ...]
    recording_count: int | None
    latest_recording_title: str | None
    latest_recording_created_at: datetime | None
    latest_transcription_status: str | None
    latest_summary: RecordingSummary | None
    battery: int | None
    charging: bool | None
    recording: bool | None
    uploading: bool | None
    has_untransferred_files: bool | None
    todos_truncated: bool
    recordings_truncated: bool
    device_status_healthy: bool
    recordings_healthy: bool
    summary_healthy: bool
    updated_at: datetime
    new_todos: tuple[PendingTodo, ...] = ()

    @property
    def degraded(self) -> bool:
        """Return whether any optional endpoint is degraded."""
        return (
            not (
                self.device_status_healthy
                and self.recordings_healthy
                and self.summary_healthy
            )
            or self.todos_truncated
            or self.recordings_truncated
        )


class MindClipCoordinator(DataUpdateCoordinator[MindClipData]):
    """Coordinate cloud polling for one physical MindClip."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: MindClipApi,
        device_id: str,
        todo_store: MindClipTodoStore | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="MindClip",
            update_interval=UPDATE_INTERVAL,
        )
        self.api = api
        self.device_id = device_id
        self.todo_store = todo_store or MindClipTodoStore(hass, config_entry.entry_id)
        self._cached_summary: RecordingSummary | None = None
        self._manual_refresh_not_before = 0.0

    async def async_initialize(self) -> None:
        """Load persistent state before the first refresh."""
        await self.todo_store.async_load()

    async def async_acknowledge_todo(self, uid: str) -> None:
        """Acknowledge one locally pending To-Do."""
        pending = await self.todo_store.async_acknowledge(uid)
        if self.data is not None:
            self.async_set_updated_data(
                replace(self.data, pending_todos=pending, new_todos=())
            )

    async def _async_refresh(
        self,
        log_failures: bool = True,
        raise_on_auth_failed: bool = False,
        scheduled: bool = False,
        raise_on_entry_error: bool = False,
    ) -> None:
        """Check backoff when a queued manual refresh is about to run."""
        if not scheduled and monotonic() < self._manual_refresh_not_before:
            return
        await super()._async_refresh(
            log_failures=log_failures,
            raise_on_auth_failed=raise_on_auth_failed,
            scheduled=scheduled,
            raise_on_entry_error=raise_on_entry_error,
        )

    async def _async_update_data(self) -> MindClipData:
        """Fetch primary To-Dos and independently degradable optional data."""
        next_update_interval = UPDATE_INTERVAL
        try:
            todos = await self.api.async_get_open_todo_count(self.device_id)
        except MindClipAuthError as err:
            raise ConfigEntryAuthFailed("SwitchBot authentication failed") from err
        except MindClipRateLimitError as err:
            self.update_interval = self._rate_limit_interval(err)
            raise UpdateFailed(
                "SwitchBot rate-limited the MindClip update",
                retry_after=err.retry_after,
            ) from err
        except MindClipApiError as err:
            raise UpdateFailed("Unable to update MindClip To-Do data") from err

        known_pending_uids = {item.uid for item in self.todo_store.pending}
        pending_todos = await self.todo_store.async_process(
            todos.items, truncated=todos.truncated
        )
        new_todos = tuple(
            item for item in pending_todos if item.uid not in known_pending_uids
        )

        battery: int | None = None
        charging: bool | None = None
        recording: bool | None = None
        uploading: bool | None = None
        has_untransferred_files: bool | None = None
        device_status_healthy = False
        try:
            status = await self.api.async_get_device_status(self.device_id)
            battery = status.battery
            charging = status.charging
            recording = status.recording
            uploading = status.uploading
            has_untransferred_files = status.has_untransferred_files
            device_status_healthy = True
        except MindClipAuthError as err:
            raise ConfigEntryAuthFailed("SwitchBot authentication failed") from err
        except MindClipRateLimitError as err:
            next_update_interval = self._rate_limit_interval(err)
        except MindClipApiError:
            pass

        recording_count: int | None = None
        latest_recording_title: str | None = None
        latest_recording_created_at: datetime | None = None
        latest_transcription_status: str | None = None
        latest_summary: RecordingSummary | None = None
        recordings_truncated = False
        recordings_healthy = False
        summary_healthy = False
        try:
            recordings = await self.api.async_get_recordings(self.device_id)
            recording_count = recordings.total
            recordings_truncated = recordings.truncated
            recordings_healthy = True
            if recordings.latest is not None:
                latest_recording_title = recordings.latest.title
                latest_recording_created_at = _timestamp_to_datetime(
                    recordings.latest.created_time
                )
                latest_transcription_status = _TRANSCRIPTION_STATES[
                    recordings.latest.transcription_status
                ]
            if recordings.latest_transcribed is None:
                self._cached_summary = None
                summary_healthy = True
            elif (
                self._cached_summary is not None
                and self._cached_summary.recording_id
                == recordings.latest_transcribed.recording_id
            ):
                latest_summary = self._cached_summary
                summary_healthy = True
            else:
                try:
                    latest_summary = await self.api.async_get_summary(
                        recordings.latest_transcribed.recording_id
                    )
                    self._cached_summary = latest_summary
                    summary_healthy = True
                except MindClipAuthError as err:
                    raise ConfigEntryAuthFailed(
                        "SwitchBot authentication failed"
                    ) from err
                except MindClipRateLimitError as err:
                    next_update_interval = max(
                        next_update_interval, self._rate_limit_interval(err)
                    )
                except MindClipApiError:
                    pass
        except MindClipAuthError as err:
            raise ConfigEntryAuthFailed("SwitchBot authentication failed") from err
        except MindClipRateLimitError as err:
            next_update_interval = max(
                next_update_interval, self._rate_limit_interval(err)
            )
        except MindClipApiError as err:
            _LOGGER.warning(
                "MindClip recordings endpoint degraded: %s: %s",
                type(err).__name__,
                err,
            )

        self.update_interval = next_update_interval
        return MindClipData(
            open_todo_count=todos.count,
            pending_todos=pending_todos,
            recording_count=recording_count,
            latest_recording_title=latest_recording_title,
            latest_recording_created_at=latest_recording_created_at,
            latest_transcription_status=latest_transcription_status,
            latest_summary=latest_summary,
            battery=battery,
            charging=charging,
            recording=recording,
            uploading=uploading,
            has_untransferred_files=has_untransferred_files,
            todos_truncated=todos.truncated,
            recordings_truncated=recordings_truncated,
            device_status_healthy=device_status_healthy,
            recordings_healthy=recordings_healthy,
            summary_healthy=summary_healthy,
            updated_at=datetime.now(UTC),
            new_todos=new_todos,
        )

    def _rate_limit_interval(self, error: MindClipRateLimitError) -> timedelta:
        """Track the manual backoff and return the scheduled polling interval."""
        delay = (
            error.retry_after
            if error.retry_after is not None
            else (UPDATE_INTERVAL.total_seconds())
        )
        self._manual_refresh_not_before = max(
            self._manual_refresh_not_before, monotonic() + delay
        )
        return max(UPDATE_INTERVAL, timedelta(seconds=delay))


def _timestamp_to_datetime(timestamp: int) -> datetime:
    """Convert a SwitchBot millisecond timestamp to a UTC datetime."""
    try:
        return datetime.fromtimestamp(timestamp / 1000, UTC)
    except (OverflowError, OSError, ValueError) as err:
        raise MindClipSchemaError(
            "SwitchBot returned an invalid recording creation time"
        ) from err
