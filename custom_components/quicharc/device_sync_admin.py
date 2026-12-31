"""Administrator-only Home Assistant changes, narrowly, for Ezlo device sync.

cloud/integrations/homeassistant forwards these for the Ezlo property
platform (HARC-21, an authorised passthrough on its connection). Home
Assistant lets only administrators make them, and device sync's own user is
not one (release B), so the plugin offers each as a service with a fixed
shape:

- quicharc.update_area: create, rename or delete an area, or assign a device
  or an entity to one.
- quicharc.automation_config: get, save (create or update) or delete an
  automation's config, through Home Assistant's own automation editor code
  (the same validation, file format, reload and entity cleanup as the
  admin-only /api/config/automation/config/{id}).

Only an administrator, or the user device sync's tokens are minted for, may
call them (device_sync_api.py). Each call is logged by ids only.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)

from .const import DOMAIN
from .device_sync_api import _async_check_caller
from .schema import vol

_LOGGER = logging.getLogger(__name__)

SERVICE_UPDATE_AREA: Final = "update_area"
SERVICE_AUTOMATION_CONFIG: Final = "automation_config"
MAX_NAME: Final = 255
_NAME = vol.All(cv.string, vol.Length(min=1, max=MAX_NAME))

UPDATE_AREA_SCHEMA = vol.Any(
    vol.Schema({vol.Required("action"): "create", vol.Required("name"): _NAME}),
    vol.Schema(
        {
            vol.Required("action"): "rename",
            vol.Required("area_id"): cv.string,
            vol.Required("name"): _NAME,
        }
    ),
    vol.Schema({vol.Required("action"): "delete", vol.Required("area_id"): cv.string}),
    vol.Schema(
        {
            vol.Required("action"): "assign",
            vol.Required("area_id"): vol.Any(None, cv.string),
            vol.Exclusive("device_id", "target"): cv.string,
            vol.Exclusive("entity_id", "target"): cv.entity_id,
        }
    ),
)

AUTOMATION_CONFIG_SCHEMA = vol.Any(
    vol.Schema(
        {
            vol.Required("action"): vol.In(["get", "delete"]),
            vol.Required("id"): cv.string,
        }
    ),
    vol.Schema(
        {
            vol.Required("action"): "save",
            vol.Required("id"): cv.string,
            vol.Required("config"): dict,
        }
    ),
)


def _unknown(target: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="rename_unknown",
        translation_placeholders={"target": target},
    )


def _refused(message: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="admin_change_refused",
        translation_placeholders={"message": message},
    )


async def _async_update_area(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    caller = await _async_check_caller(hass, call)
    action = call.data["action"]
    areas = ar.async_get(hass)
    if action == "create":
        try:
            area = areas.async_create(call.data["name"])
        except ValueError as err:
            raise _refused(str(err)) from err
        _LOGGER.info("Area %s created for user %s", area.id, caller)
        return {"area_id": area.id}
    area_id = call.data.get("area_id")
    if area_id is not None and areas.async_get_area(area_id) is None:
        raise _unknown(area_id)
    if action == "rename":
        try:
            areas.async_update(area_id, name=call.data["name"])
        except ValueError as err:
            raise _refused(str(err)) from err
    elif action == "delete":
        areas.async_delete(area_id)
    elif device_id := call.data.get("device_id"):
        devices = dr.async_get(hass)
        if devices.async_get(device_id) is None:
            raise _unknown(device_id)
        devices.async_update_device(device_id, area_id=area_id)
    elif entity_id := call.data.get("entity_id"):
        entities = er.async_get(hass)
        if entities.async_get(entity_id) is None:
            raise _unknown(entity_id)
        entities.async_update_entity(entity_id, area_id=area_id)
    else:
        raise _refused("assign needs a device_id or an entity_id")
    _LOGGER.info("Area %s: %s for user %s", area_id, action, caller)
    return {}


class _AutomationEditor:
    """Home Assistant's automation editor, used outside its admin-only view.

    Home Assistant 2027.1 has a config editor of its own
    (automation.async_get_config_editor, the one its view uses: the same
    validation, file, lock, reload after a save and entity removal after a
    delete). Older releases only have the view's internals, used as before.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        # Imported here: the config integration is loaded by the time a
        # service is called, and isn't needed before.
        from homeassistant.components import automation

        self.hass = hass
        self.core = None
        self.invalid: tuple[type[Exception], ...] = (vol.Invalid, HomeAssistantError)
        if (
            get_editor := getattr(automation, "async_get_config_editor", None)
        ) is not None:
            self.core = get_editor(hass)
            self.invalid += _validation_errors()
            return
        from homeassistant.components.automation.config import (
            async_validate_config_item,
        )
        from homeassistant.components.config import view
        from homeassistant.components.config.automation import (
            EditAutomationConfigView,
        )
        from homeassistant.config import AUTOMATION_CONFIG_PATH

        self.domain = automation.DOMAIN
        self.validate = async_validate_config_item
        self.write = view._write
        self.view = EditAutomationConfigView(
            automation.DOMAIN,
            "config",
            AUTOMATION_CONFIG_PATH,
            cv.string,
            data_validator=async_validate_config_item,
        )
        # Serialises this service's edits, as the view's own lock does its.
        self.lock = asyncio.Lock()

    async def async_get(self, key: str) -> dict[str, Any] | None:
        if self.core is not None:
            return await self.core.async_get(key)
        async with self.lock:
            current = await self.view.read_config(self.hass)
            return self.view._get_value(self.hass, current, key)

    async def async_save(self, key: str, config: dict[str, Any]) -> None:
        try:
            if self.core is not None:
                await self.core.async_save(key, config)
                return
            async with self.lock:
                current = await self.view.read_config(self.hass)
                await self.validate(self.hass, key, config)
                self.view._write_value(self.hass, current, key, config)
                await self.hass.async_add_executor_job(
                    self.write, self.hass.config.path(self.view.path), current
                )
        except self.invalid as err:
            raise _refused(f"Message malformed: {err}") from err
        await self.hass.services.async_call(self.domain, "reload", {"id": key})

    async def async_delete(self, key: str) -> bool:
        """Delete it; False when there's no such automation."""
        if self.core is not None:
            return await self.core.async_delete(key) is not None
        async with self.lock:
            current = await self.view.read_config(self.hass)
            if self.view._get_value(self.hass, current, key) is None:
                return False
            self.view._delete_value(self.hass, current, key)
            await self.hass.async_add_executor_job(
                self.write, self.hass.config.path(self.view.path), current
            )
        entities = er.async_get(self.hass)
        if entity_id := entities.async_get_entity_id(self.domain, self.domain, key):
            entities.async_remove(entity_id)
        return True


def _validation_errors() -> tuple[type[Exception], ...]:
    """The errors Home Assistant 2027.1's editor refuses a config with."""
    errors: list[type[Exception]] = []
    try:
        import probatio

        errors.append(probatio.Invalid)
    except ImportError:
        pass
    try:
        from homeassistant.helpers.validation_errors import ValidationErrors

        errors.append(ValidationErrors)
    except ImportError:
        pass
    return tuple(errors)


async def _async_automation_config(
    hass: HomeAssistant, call: ServiceCall, editor: _AutomationEditor
) -> ServiceResponse:
    caller = await _async_check_caller(hass, call)
    action = call.data["action"]
    key = call.data["id"]
    if action == "get":
        if (value := await editor.async_get(key)) is None:
            raise _unknown(f"automation {key}")
        return {"config": value}
    if action == "save":
        await editor.async_save(key, call.data["config"])
    elif not await editor.async_delete(key):
        raise _unknown(f"automation {key}")
    _LOGGER.info("Automation %s: %s for user %s", key, action, caller)
    return {"result": "ok"}


@callback
def async_register_admin_services(hass: HomeAssistant) -> None:
    """Register quicharc.update_area and quicharc.automation_config."""
    editor: list[_AutomationEditor] = []

    async def update_area(call: ServiceCall) -> ServiceResponse:
        return await _async_update_area(hass, call)

    async def automation_config(call: ServiceCall) -> ServiceResponse:
        if not editor:
            editor.append(_AutomationEditor(hass))
        return await _async_automation_config(hass, call, editor[0])

    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE_AREA,
        update_area,
        schema=UPDATE_AREA_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_AUTOMATION_CONFIG,
        automation_config,
        schema=AUTOMATION_CONFIG_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
