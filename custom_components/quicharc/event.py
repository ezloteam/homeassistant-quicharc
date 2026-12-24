"""Event entity: notify.quicharc's notifications, by id (device_sync_api.py)."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import QuicHarcConfigEntry
from .device_sync_api import NotificationEventEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: QuicHarcConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the notification event entity."""
    async_add_entities([NotificationEventEntity(entry.runtime_data)])
