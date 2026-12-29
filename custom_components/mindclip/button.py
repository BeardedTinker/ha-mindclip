"""Button platform for MindClip."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import MindClipConfigEntry
from .entity import MindClipEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MindClipConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the MindClip refresh button."""
    async_add_entities([MindClipRefreshButton(entry)])


class MindClipRefreshButton(MindClipEntity, ButtonEntity):
    """Request a refresh of MindClip data."""

    _attr_translation_key = "refresh_now"
    _attr_icon = "mdi:refresh"

    def __init__(self, entry: MindClipConfigEntry) -> None:
        """Initialize the refresh button."""
        super().__init__(entry, entry.runtime_data.coordinator, "refresh_now")

    @property
    def available(self) -> bool:
        """Allow retrying after an unsuccessful poll."""
        return True

    async def async_press(self) -> None:
        """Request a refresh through Home Assistant's coordinator."""
        await self.coordinator.async_request_refresh()
