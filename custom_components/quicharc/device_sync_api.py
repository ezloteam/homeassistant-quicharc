"""What Ezlo device sync may do in Home Assistant beyond reading and control.

cloud/integrations/homeassistant renames devices and entities from the Ezlo
app, and delivers notify.quicharc's notifications. Home Assistant only lets
administrators update the registries or subscribe to a custom event, and
device sync's token is to move to a dedicated user that isn't one. So the
plugin offers both as services, narrowly:

- quicharc.rename sets a device's name_by_user or an entity's name, nothing
  else, on this Home Assistant's own registries.
- notify.quicharc keeps the notification in memory for a few minutes and
  triggers the event entity event.quicharc_notification with only its id;
  quicharc.get_notification returns the payload. The text never reaches the
  state machine, the recorder or history.

Only an administrator, or the user device sync's tokens are minted for, may
call them. Each call is logged by ids only: QuicHarc's log goes to Ezlo's
telemetry, which never carries names or notification text.
"""

from __future__ import annotations

from collections import OrderedDict
import logging
import secrets
import time
from typing import Any, Final

from homeassistant.components.event import EventEntity
from homeassistant.const import EntityCategory
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.util.hass_dict import HassKey

from .const import CONF_HA_USER_ID, DOMAIN
from .entity import QuicHarcEntity
from .otel import async_get_telemetry
from .schema import vol

_LOGGER = logging.getLogger(__name__)

SERVICE_RENAME: Final = "rename"
SERVICE_GET_NOTIFICATION: Final = "get_notification"
NOTIFICATION_EVENT_TYPE: Final = "notification"
ATTR_NOTIFICATION_ID: Final = "notification_id"
# How long a notification's payload can be fetched, and how many are kept.
NOTIFICATION_TTL: Final = 600.0
MAX_NOTIFICATIONS: Final = 100
MAX_NAME: Final = 255
# Store key: the Home Assistant user device sync's tokens are minted for,
# once it has its own (release B); until then the owner's user.
DEVICE_SYNC_USER: Final = "device_sync_user_id"

DATA_NOTIFICATIONS: HassKey[NotificationStore] = HassKey(f"{DOMAIN}_notifications")


class NotificationStore:
    """Notifications waiting to be fetched, by id, for NOTIFICATION_TTL."""

    def __init__(self) -> None:
        """Initialize."""
        self._items: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def add(self, payload: dict[str, Any]) -> str:
        """Keep a payload; return its id."""
        self._expire()
        notification_id = secrets.token_hex(12)
        self._items[notification_id] = (time.monotonic() + NOTIFICATION_TTL, payload)
        while len(self._items) > MAX_NOTIFICATIONS:
            self._items.popitem(last=False)
        return notification_id

    def get(self, notification_id: str) -> dict[str, Any] | None:
        """Return a payload still kept, or None."""
        self._expire()
        item = self._items.get(notification_id)
        return item[1] if item else None

    def _expire(self) -> None:
        now = time.monotonic()
        for key in [k for k, (expires, _) in self._items.items() if expires <= now]:
            del self._items[key]


@callback
def notification_store(hass: HomeAssistant) -> NotificationStore:
    """The notifications waiting to be fetched."""
    if (store := hass.data.get(DATA_NOTIFICATIONS)) is None:
        store = hass.data[DATA_NOTIFICATIONS] = NotificationStore()
    return store


def device_sync_user_id(runtime: Any) -> str | None:
    """The Home Assistant user device sync's tokens are minted for."""
    return runtime.data.get(DEVICE_SYNC_USER) or runtime.entry.data.get(CONF_HA_USER_ID)


async def _async_check_caller(hass: HomeAssistant, call: ServiceCall) -> str:
    """Return the caller's user id; refuse anyone but an admin or device sync."""
    user_id = call.context.user_id
    user = await hass.auth.async_get_user(user_id) if user_id else None
    allowed = set()
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if sync_user := device_sync_user_id(entry.runtime_data):
            allowed.add(sync_user)
    if user is None or not user.is_active or not (user.is_admin or user.id in allowed):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="device_sync_caller"
        )
    return user.id


RENAME_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Exclusive("device_id", "target"): cv.string,
            vol.Exclusive("entity_id", "target"): cv.entity_id,
            # None (null) goes back to the integration's own name.
            vol.Required("name"): vol.Any(
                None, vol.All(cv.string, vol.Length(min=1, max=MAX_NAME))
            ),
        }
    ),
    cv.has_at_least_one_key("device_id", "entity_id"),
)


async def _async_rename(hass: HomeAssistant, call: ServiceCall) -> None:
    caller = await _async_check_caller(hass, call)
    name = call.data["name"]
    telemetry = await async_get_telemetry(hass)
    if device_id := call.data.get("device_id"):
        registry = dr.async_get(hass)
        if registry.async_get(device_id) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="rename_unknown",
                translation_placeholders={"target": device_id},
            )
        with telemetry.span(
            "device_sync.rename",
            attributes={
                "quicharc.rename.kind": "device",
                "quicharc.ha_user_id": caller,
            },
        ):
            registry.async_update_device(device_id, name_by_user=name)
        _LOGGER.info("Device %s renamed for user %s", device_id, caller)
        return
    entity_id = call.data["entity_id"]
    registry = er.async_get(hass)
    if registry.async_get(entity_id) is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="rename_unknown",
            translation_placeholders={"target": entity_id},
        )
    with telemetry.span(
        "device_sync.rename",
        attributes={"quicharc.rename.kind": "entity", "quicharc.ha_user_id": caller},
    ):
        registry.async_update_entity(entity_id, name=name)
    _LOGGER.info("Entity %s renamed for user %s", entity_id, caller)


async def _async_get_notification(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    await _async_check_caller(hass, call)
    payload = notification_store(hass).get(call.data[ATTR_NOTIFICATION_ID])
    if payload is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="notification_gone"
        )
    return payload


@callback
def async_register_device_sync_services(hass: HomeAssistant) -> None:
    """Register quicharc.rename and quicharc.get_notification."""

    async def rename(call: ServiceCall) -> None:
        await _async_rename(hass, call)

    async def get_notification(call: ServiceCall) -> ServiceResponse:
        return await _async_get_notification(hass, call)

    hass.services.async_register(DOMAIN, SERVICE_RENAME, rename, schema=RENAME_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_NOTIFICATION,
        get_notification,
        schema=vol.Schema({vol.Required(ATTR_NOTIFICATION_ID): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )


class NotificationEventEntity(QuicHarcEntity, EventEntity):
    """event.quicharc_notification: one event per notify.quicharc call.

    It carries only the notification's id; the payload comes from
    quicharc.get_notification.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime: Any) -> None:
        """Initialize."""
        super().__init__(runtime, "notification")
        self._attr_event_types = [NOTIFICATION_EVENT_TYPE]

    async def async_added_to_hass(self) -> None:
        """Let notify.quicharc find this entity."""
        await super().async_added_to_hass()
        self.runtime.notification_entity = self
        self.async_on_remove(self._forget)

    @callback
    def _forget(self) -> None:
        if self.runtime.notification_entity is self:
            self.runtime.notification_entity = None

    @callback
    def async_announce(self, notification_id: str) -> None:
        """Trigger the event for a stored notification."""
        self._trigger_event(
            NOTIFICATION_EVENT_TYPE, {ATTR_NOTIFICATION_ID: notification_id}
        )
        self.async_write_ha_state()
