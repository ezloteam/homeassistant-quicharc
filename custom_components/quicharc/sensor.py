"""Diagnostic sensors: remote access, edge connection, path, devices, round-trip, web URL."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import QuicHarcConfigEntry
from .entity import QuicHarcEntity
from .external_url import external_url_status
from .runtime import GRANT_STATUSES

EDGE_STATES = ["disconnected", "connecting", "connected"]
PATHS = ["none", "lan", "direct", "relay"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: QuicHarcConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors."""
    runtime = entry.runtime_data
    async_add_entities(
        [
            RemoteAccessSensor(runtime),
            EdgeConnectionSensor(runtime),
            ActivePathSensor(runtime),
            ConnectedDevicesSensor(runtime),
            EdgeRoundTripSensor(runtime),
            WebAccessUrlSensor(runtime),
        ]
    )


class RemoteAccessSensor(QuicHarcEntity, SensorEntity):
    """Whether the service grants this home remote access, and if not, why.

    Without a grant the agent runs but has no edge to connect to; this is
    what tells "no subscription" or "sign in again" apart from a network fault.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = GRANT_STATUSES
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime) -> None:
        """Initialize."""
        super().__init__(runtime, "remote_access")

    @property
    def native_value(self) -> str:
        """Return the grant status."""
        return self.runtime.grant_status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the last refresh and its error."""
        last = self.runtime.last_refresh
        config = self.runtime.home_config
        ends = config.trial_ends_at if config is not None and config.trial else None
        return {
            "last_refresh": last.isoformat() if last else None,
            "last_error": self.runtime.last_refresh_error,
            # "Free until <date>" while the account is in its free year.
            "free_until": dt_util.as_local(ends).date().isoformat() if ends else None,
        }


class EdgeConnectionSensor(QuicHarcEntity, SensorEntity):
    """State of the home's standing connection to the edge."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = EDGE_STATES
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime) -> None:
        """Initialize."""
        super().__init__(runtime, "edge_connection")

    @property
    def native_value(self) -> str:
        """Return the connection state."""
        if not self.runtime.supervisor.connected:
            return "disconnected"
        state = self.runtime.state.edge
        return state if state in EDGE_STATES else "disconnected"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return per-node details."""
        return {
            "home_id": self.runtime.home_id,
            "hostname": self.runtime.entry.data.get("hostname"),
            "nodes": self.runtime.state.edge_nodes,
        }


class ActivePathSensor(QuicHarcEntity, SensorEntity):
    """Best path any device is using: LAN, direct or relay."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PATHS
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime) -> None:
        """Initialize."""
        super().__init__(runtime, "active_path")

    @property
    def native_value(self) -> str:
        """Return the path."""
        return self.runtime.state.active_path


class ConnectedDevicesSensor(QuicHarcEntity, SensorEntity):
    """Number of native devices connected right now."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime) -> None:
        """Initialize."""
        super().__init__(runtime, "connected_devices")

    @property
    def native_value(self) -> int:
        """Return the count."""
        return len(self.runtime.state.device_peers)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the connected devices with their names."""
        devices = self.runtime.pairing.devices
        return {
            "devices": [
                {
                    "device_id": peer.get("peer_id"),
                    "name": devices.get(peer.get("peer_id"), {}).get("name"),
                    "path": peer.get("path"),
                    "rtt_ms": peer.get("rtt_ms"),
                }
                for peer in self.runtime.state.device_peers
            ],
            "paired": len(devices),
        }


class EdgeRoundTripSensor(QuicHarcEntity, SensorEntity):
    """Round-trip time to the nearest connected edge node."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0

    def __init__(self, runtime) -> None:
        """Initialize."""
        super().__init__(runtime, "edge_rtt")

    @property
    def native_value(self) -> float | None:
        """Return the round-trip time."""
        return self.runtime.state.edge_rtt_ms


class WebAccessUrlSensor(QuicHarcEntity, SensorEntity):
    """The browser address while web access is usable (switch on, web grant)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime) -> None:
        """Initialize."""
        super().__init__(runtime, "web_access_url")

    @property
    def native_value(self) -> str | None:
        """Return https://<hostname>, or None while web access isn't usable."""
        return self.runtime.web_url

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Say where webhooks reach and whether Home Assistant links use this URL.

        The Ezlo sign-in gate never stands in front of /api/webhook/*, so
        webhooks keep working with the gate on.
        """
        url = self.runtime.web_url
        return {
            "webhook_url": f"{url}/api/webhook/" if url else None,
            "webhooks_skip_sign_in": bool(url) and self.runtime.gate_required,
            "external_url": external_url_status(self.hass, url),
            "custom_domain": domain.domain
            if (domain := self.runtime.custom_domain)
            else None,
            "custom_domain_state": domain.state if domain else None,
        }
