"""Diagnostics download for support."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import QuicHarcConfigEntry
from .api import QuicHarcApiError, QuicHarcConnectionError
from .const import SERVICE_NAME
from .external_url import external_url_status

# What the integration sends to Ezlo's OpenTelemetry ingest when "Share
# diagnostics with Ezlo" is on (README: Privacy).
TELEMETRY_CONTENT = (
    "Traces of sign-in, home registration, agent download and start, pairing, "
    "service tokens, web access, device sync, HTTP settings changes, ICE "
    "server registration, notify.quicharc and repairs; the integration's log "
    "records at INFO and above; counters for agent restarts, pairing outcomes "
    "and open repairs. Identified by this install's id, the Ezlo home, device "
    "and user ids, the Home Assistant and integration versions. Never tokens, "
    "keys, cookies, passwords, grants, email addresses, notification text, or "
    "Home Assistant entities and states; IP addresses are cut to the network."
)

TO_REDACT = {
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "grant",
    "credential",
    "username",
    "ezlo_user_email",
    "ezlo_user_uuid",
    "refresh_token_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: QuicHarcConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = entry.runtime_data
    supervisor = runtime.supervisor
    config = runtime.home_config
    backups = await _backups(runtime)
    return async_redact_data(
        {
            "entry": {"data": dict(entry.data), "options": dict(entry.options)},
            "agent": {
                "pinned_version": runtime.binary.version,
                "reported_version": supervisor.agent_version,
                "connected": supervisor.connected,
                "pid": supervisor.pid,
                "failures": supervisor.failures,
                "last_error": supervisor.last_error,
                "home_key_fingerprint": runtime.home_key_fingerprint,
            },
            "state": {
                "edge": runtime.state.edge,
                "edge_nodes": runtime.state.edge_nodes,
                "peers": runtime.state.peers,
                "forwarded_headers_trusted": runtime.state.forwarded_headers_trusted,
                "identity_conflict": runtime.state.identity_conflict,
                "identity_conflict_node": runtime.state.identity_conflict_node,
                "identity_conflict_at": runtime.state.identity_conflict_at,
            },
            "service": {
                "clock_skew_seconds": runtime.api.clock_skew,
                "last_refresh": runtime.last_refresh.isoformat()
                if runtime.last_refresh
                else None,
                "grant_status": runtime.grant_status,
                "last_refresh_error": runtime.last_refresh_error,
                "web": {
                    "url": runtime.web_url,
                    "external_url": external_url_status(hass, runtime.web_url),
                    # The user's own address, shown so support can see why
                    # QuicHarc left it alone.
                    "own_external_url": hass.config.external_url
                    if external_url_status(hass, runtime.web_url) == "own"
                    else None,
                    "external_url_written": bool(runtime.data.get("external_url")),
                    "custom_domain": domain.as_dict()
                    if (domain := runtime.custom_domain)
                    else None,
                    "webhooks": "through the edge without Ezlo sign-in"
                    if runtime.web_url
                    else "off",
                },
                "config": None
                if config is None
                else {
                    "home_id": config.home_id,
                    "hostname": config.hostname,
                    "web_access": config.web_access,
                    "gate_required": config.gate_required,
                    "trial": config.trial,
                    "trial_ends_at": config.trial_ends_at.isoformat()
                    if config.trial_ends_at
                    else None,
                    "scopes": config.scopes,
                    "grant_expires_at": config.expires_at.isoformat(),
                    "refresh_after": config.refresh_after.isoformat(),
                    "edges": config.edges,
                    "ice_servers": [s.as_dict() for s in config.ice_servers],
                    "revocations": len(config.revocations),
                },
            },
            "service_peers": {
                peer_id: peer.diagnostics() for peer_id, peer in runtime.peers.items()
            },
            "backups": backups,
            "lan": None
            if runtime.lan.advertised is None
            else {
                "port": runtime.lan.advertised.port,
                "addresses": list(runtime.lan.advertised.addresses),
            },
            "devices": runtime.pairing.devices,
            "pending_pairings": list(runtime.pairing.pending.values()),
            "telemetry": _telemetry(runtime.telemetry),
        },
        TO_REDACT,
    )


async def _backups(runtime: Any) -> dict[str, Any]:
    """Ezlo cloud backups: this home's usage against the cap."""
    if not runtime.home_id:
        return {"error": "no home"}
    try:
        async with asyncio.timeout(10):
            stored, usage = await runtime.api.async_home_backups(runtime.home_id)
    except (QuicHarcApiError, QuicHarcConnectionError, TimeoutError) as err:
        return {"error": str(err) or type(err).__name__}
    except Exception as err:
        return {"error": f"{type(err).__name__}: {err}"}
    return {
        "count": usage.count,
        "bytes": usage.bytes,
        "max_bytes": usage.max_bytes,
        "max_age_days": usage.max_age_days,
        "retention": f"Backups are kept for {usage.max_age_days or 90} days. Your "
        "most recent backup is always kept.",
        "used": f"{usage.count} backup{'' if usage.count == 1 else 's'}, "
        f"{usage.bytes / 2**30:.2f} of "
        f"{(usage.max_bytes or 50 * 2**30) / 2**30:.0f} GB",
        "backups": [
            {"backup_id": b.backup_id, "state": b.state, "size": b.size} for b in stored
        ],
    }


def _telemetry(telemetry: Any) -> dict[str, Any]:
    """Return what telemetry sends, where, and how it's doing."""
    return {
        "endpoint": telemetry.endpoint,
        "service_name": SERVICE_NAME,
        "content": TELEMETRY_CONTENT,
        "resource": telemetry.resource(),
        "exported": dict(telemetry.exported),
        "queued": telemetry.queued,
        "dropped": telemetry.dropped,
        "last_export": telemetry.last_export.isoformat()
        if telemetry.last_export
        else None,
        "last_export_error": telemetry.last_export_error,
    }
