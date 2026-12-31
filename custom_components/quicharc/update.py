"""QuicHarc's own update entity, in Settings > Updates (see updater.py).

Not offered when HACS or a git checkout manages QuicHarc: two updaters
would fight. Checks the latest GitHub release at start and every 6 hours.
With the auto_update option (off by default) it installs a new release
and restarts Home Assistant itself.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
import logging
from pathlib import Path
import random
from typing import Any

import aiohttp
from awesomeversion import AwesomeVersion

from homeassistant.components import persistent_notification
from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from . import updater
from .const import CONF_AUTO_UPDATE, ISSUE_UPDATE_RESTART, VERSION
from .entity import QuicHarcEntity
from .issues import async_raise
from .runtime import QuicHarcRuntime

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(hours=6)
NOTIFICATION_ID = "quicharc_update"
# Automatic updates restart Home Assistant in this local window, at a random
# minute, so nobody's evening is interrupted and homes don't all reconnect
# to Ezlo at once.
QUIET_START = time(3, 0)
QUIET_MINUTES = 120
# A raised minimum agent version enforced within this is urgent: restart at
# once. Otherwise the restart is never later than ENFORCED_MARGIN before it.
URGENT_WITHIN = timedelta(hours=24)
ENFORCED_MARGIN = timedelta(hours=1)
PARALLEL_UPDATES = 1
_TIMEOUT = aiohttp.ClientTimeout(total=120)


def custom_components_dir(hass: HomeAssistant) -> Path:
    """The custom_components folder QuicHarc runs from."""
    return Path(__file__).resolve().parent.parent


async def async_setup_entry(
    hass: HomeAssistant,
    entry: Any,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the update entity, unless something else updates QuicHarc."""
    folder = custom_components_dir(hass)
    manager = await hass.async_add_executor_job(
        updater.managed_elsewhere, Path(hass.config.config_dir), folder / "quicharc"
    )
    if manager is not None:
        _LOGGER.debug("QuicHarc is updated by %s; no update entity", manager)
        return
    await hass.async_add_executor_job(updater.clean_staging, folder)
    # The first check runs once Home Assistant has started, not during setup.
    async_add_entities([QuicHarcUpdateEntity(entry.runtime_data, folder)])


def next_quiet_time(now: datetime, fraction: float) -> datetime:
    """The restart time: a point (fraction 0-1) in the next 03:00-05:00 window.

    Inside the window it's still tonight's window, from now on.
    """
    start = now.replace(
        hour=QUIET_START.hour, minute=QUIET_START.minute, second=0, microsecond=0
    )
    end = start + timedelta(minutes=QUIET_MINUTES)
    if now >= end:
        start += timedelta(days=1)
        end += timedelta(days=1)
    start = max(start, now)
    return start + (end - start) * fraction


async def async_download(hass: HomeAssistant, version: str) -> bytes:
    """Download a release's archive over HTTPS, refusing anything too large."""
    session = async_get_clientsession(hass)
    url = updater.TARBALL_URL.format(version=version)
    try:
        async with session.get(url, timeout=_TIMEOUT) as response:
            if response.status != 200:
                raise updater.UpdateError(f"download failed: HTTP {response.status}")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data += chunk
                if len(data) > updater.MAX_DOWNLOAD:
                    raise updater.UpdateError("the download is too large")
            return bytes(data)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise updater.UpdateError(f"download failed: {err}") from err


async def async_latest_version(hass: HomeAssistant) -> str | None:
    """The latest release's version (never a pre-release or a draft)."""
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            updater.LATEST_URL, allow_redirects=False, timeout=_TIMEOUT
        ) as response:
            return updater.version_from_location(response.headers.get("Location"))
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("Can't check for a QuicHarc update: %s", err)
        return None


class QuicHarcUpdateEntity(QuicHarcEntity, UpdateEntity):
    """QuicHarc itself, in Settings > Updates."""

    _attr_name = None
    _attr_should_poll = True
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )
    _attr_title = "QuicHarc"

    def __init__(self, runtime: QuicHarcRuntime, folder: Path) -> None:
        """Initialize."""
        super().__init__(runtime, "update")
        self._attr_translation_key = None
        self._folder = folder
        self._lock = asyncio.Lock()
        # A release this Home Assistant can't take (too old for it).
        self._refused: str | None = None
        self._attr_installed_version = VERSION
        self._attr_in_progress = False
        # An automatic update waiting for its restart.
        self._restart_version: str | None = None
        self._cancel_restart: CALLBACK_TYPE | None = None
        self._cancel_urgent: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Check for an update once Home Assistant has started."""
        await super().async_added_to_hass()

        @callback
        def _check(_hass: HomeAssistant) -> None:
            self.async_schedule_update_ha_state(force_refresh=True)

        self.async_on_remove(async_at_started(self.hass, _check))

    @property
    def release_url(self) -> str | None:
        """The release's page on GitHub."""
        if self.latest_version is None:
            return None
        return updater.RELEASE_URL.format(version=self.latest_version)

    async def async_update(self) -> None:
        """Check GitHub for a newer release; install it with auto_update."""
        latest = await async_latest_version(self.hass)
        if latest is not None:
            self._attr_latest_version = latest
        elif self._attr_latest_version is None:
            self._attr_latest_version = self.installed_version
        if (
            self.runtime.entry.options.get(CONF_AUTO_UPDATE, False)
            and latest is not None
            and latest != self._refused
            and updater.is_newer(latest, self.installed_version or VERSION)
            and not self._lock.locked()
        ):
            try:
                await self._async_install(latest)
            except HomeAssistantError as err:
                _LOGGER.warning("Couldn't update QuicHarc to %s: %s", latest, err)
                return
            self._async_schedule_restart(latest)

    @callback
    def _async_schedule_restart(self, version: str) -> None:
        """Restart for an automatic update: at once if this version is being
        refused, otherwise in the night's quiet window (03:00-05:00 local)."""
        if (reason := self._urgent()) is not None:
            self._async_restart_now(version, reason)
            return
        when = next_quiet_time(dt_util.now(), random.random())
        if (enforced_at := self._minimum_enforced_at()) is not None:
            # Never after the service starts refusing the running agent.
            when = min(when, enforced_at - ENFORCED_MARGIN)
        # Shown to the owner: in Home Assistant's own time zone.
        when = dt_util.as_local(when)
        self._restart_version = version
        if self._cancel_restart is not None:
            self._cancel_restart()
        self._cancel_restart = async_track_point_in_time(
            self.hass, self._async_quiet_restart, when
        )
        if self._cancel_urgent is None:
            # Refused before the window: don't wait for it.
            self._cancel_urgent = self.runtime.async_add_listener(
                self._async_check_urgent
            )
        _LOGGER.warning(
            "QuicHarc %s is installed (automatic updates); Home Assistant restarts "
            "at %s to run it",
            version,
            when.isoformat(timespec="minutes"),
        )
        persistent_notification.async_create(
            self.hass,
            f"QuicHarc {version} is installed. Home Assistant restarts at "
            f"{when.strftime('%H:%M')} to run it (automatic updates are on in "
            "QuicHarc's settings).",
            title="QuicHarc update",
            notification_id=NOTIFICATION_ID,
        )

    def _urgent(self) -> str | None:
        """Why the restart can't wait for the quiet window, if it can't."""
        if self.runtime.grant_status == "update_required":
            return "the running version is no longer accepted"
        enforced_at = self._minimum_enforced_at()
        if enforced_at is not None and enforced_at - dt_util.utcnow() <= URGENT_WITHIN:
            return (
                "the running version stops being accepted at "
                f"{dt_util.as_local(enforced_at).strftime('%Y-%m-%d %H:%M')}"
            )
        return None

    def _minimum_enforced_at(self) -> datetime | None:
        """When the service starts refusing the running agent, if scheduled."""
        grant = self.runtime.home_config
        if grant is None or grant.agent_minimum_version is None:
            return None
        return grant.agent_minimum_enforced_at

    @callback
    def _async_check_urgent(self) -> None:
        if self._restart_version is not None and (reason := self._urgent()):
            self._async_restart_now(self._restart_version, reason)

    async def _async_quiet_restart(self, _now: datetime) -> None:
        self._cancel_restart = None
        if self._restart_version is not None:
            self._async_restart_now(self._restart_version, "the night's quiet window")

    @callback
    def _async_restart_now(self, version: str, reason: str) -> None:
        self._restart_version = None
        for cancel in (self._cancel_restart, self._cancel_urgent):
            if cancel is not None:
                cancel()
        self._cancel_restart = self._cancel_urgent = None
        _LOGGER.warning(
            "Restarting Home Assistant to run QuicHarc %s (%s)", version, reason
        )
        persistent_notification.async_create(
            self.hass,
            f"QuicHarc {version} is installed. Home Assistant is restarting to run "
            f"it ({reason}).",
            title="QuicHarc update",
            notification_id=NOTIFICATION_ID,
        )
        self.hass.async_create_task(
            self.hass.services.async_call("homeassistant", "restart"),
            "quicharc update restart",
        )

    async def async_will_remove_from_hass(self) -> None:
        """Drop a pending restart with the entity."""
        for cancel in (self._cancel_restart, self._cancel_urgent):
            if cancel is not None:
                cancel()
        self._cancel_restart = self._cancel_urgent = None

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install the latest release, or the given version if newer."""
        await self._async_install(version or self.latest_version)

    async def _async_install(self, version: str | None) -> None:
        if version is None:
            raise HomeAssistantError("No QuicHarc release is known yet")
        if not updater.is_newer(version, self.installed_version or VERSION):
            raise HomeAssistantError(
                f"QuicHarc {version} isn't newer than the installed one"
            )
        async with self._lock:
            self._attr_in_progress = True
            self.async_write_ha_state()
            try:
                await self._async_download_and_swap(version)
            except updater.UpdateError as err:
                raise HomeAssistantError(
                    f"QuicHarc {version} wasn't installed: {err}"
                ) from err
            except OSError as err:
                raise HomeAssistantError(
                    f"QuicHarc {version} wasn't installed: {err}"
                ) from err
            finally:
                self._attr_in_progress = False
                self.async_write_ha_state()
        # On disk now; it runs after the restart.
        self._attr_installed_version = version
        self.async_write_ha_state()
        async_raise(
            self.hass,
            ISSUE_UPDATE_RESTART,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_UPDATE_RESTART,
            translation_placeholders={"version": version},
        )

    async def _async_download_and_swap(self, version: str) -> None:
        _LOGGER.info("Downloading QuicHarc %s", version)
        archive = await async_download(self.hass, version)
        release = await self.hass.async_add_executor_job(
            updater.stage, archive, version, self._folder
        )
        if release.min_homeassistant and AwesomeVersion(HA_VERSION) < AwesomeVersion(
            release.min_homeassistant
        ):
            await self.hass.async_add_executor_job(updater.clean_staging, self._folder)
            self._refused = version
            raise updater.UpdateError(
                f"it needs Home Assistant {release.min_homeassistant} or later"
            )
        await self.hass.async_add_executor_job(updater.swap_in, self._folder)
        _LOGGER.info(
            "QuicHarc %s is installed; it runs after Home Assistant restarts. "
            "The version it replaced is kept as %s",
            version,
            updater.PREVIOUS,
        )


async def async_roll_back(hass: HomeAssistant) -> str:
    """Put the previous QuicHarc back (quicharc.previous); it runs after a restart."""
    folder = custom_components_dir(hass)
    try:
        version = await hass.async_add_executor_job(updater.roll_back, folder)
    except (updater.UpdateError, OSError) as err:
        raise HomeAssistantError(
            f"Can't go back to the previous QuicHarc: {err}"
        ) from err
    _LOGGER.warning("QuicHarc %s is back in place; it runs after a restart", version)
    async_raise(
        hass,
        ISSUE_UPDATE_RESTART,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_UPDATE_RESTART,
        translation_placeholders={"version": version},
    )
    return version
