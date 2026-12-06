"""Keep Home Assistant's external URL on QuicHarc's address while web access is on.

Webhook URLs (webhook.async_generate_url, used by IFTTT, mobile_app and
others) and every other external link come from get_url(), which reads
hass.config.external_url. Without it, Home Assistant hands out internal
addresses that only work at home, although the edge lets /api/webhook/*
through the Ezlo sign-in gate.

The integration only writes the external URL when it's empty, when it's
the value the integration wrote before, or when it's an older QuicHarc
address (a replaced home). An address the user chose themselves, such as
DuckDNS, their own domain or a reverse proxy, is kept and reported
instead, and so is Home Assistant Cloud's remote URL when Nabu Casa's
remote access is on. Taking the address back means clearing it: the
only earlier values QuicHarc replaces are empty or a QuicHarc address
that no longer works.
"""

from __future__ import annotations

import logging
import re
from typing import Final
from urllib.parse import urlsplit

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Store key: the external URL this integration wrote last.
MANAGED: Final = "external_url"

# <home id>.quicharc.ezlo.com and <home id>.quicharc-<env>.ezlo.com.
_QUICHARC_HOST: Final = re.compile(r"^[a-z0-9]+\.quicharc(-[a-z0-9]+)?\.ezlo\.com$")

# How the external URL relates to QuicHarc, for the sensor and diagnostics.
STATUS_QUICHARC: Final = "quicharc"
STATUS_OWN: Final = "own"
STATUS_NABU_CASA: Final = "nabu_casa"
STATUS_UNSET: Final = "unset"


def nabu_casa_url(hass: HomeAssistant) -> str | None:
    """Return Home Assistant Cloud's remote URL while it's on, else None.

    Reads the cloud object the way cloud.async_remote_ui_url does, without
    importing the cloud integration, which pulls in Alexa, Google Assistant
    and camera support.
    """
    cloud = hass.data.get("cloud")
    if cloud is None or not getattr(cloud, "is_logged_in", False):
        return None
    prefs = getattr(getattr(cloud, "client", None), "prefs", None)
    if not getattr(prefs, "remote_enabled", False):
        return None
    domain = getattr(prefs, "remote_domain", None)
    return f"https://{domain}" if domain else None


def is_quicharc_url(url: str | None) -> bool:
    """Return whether url is a QuicHarc web address."""
    if not url:
        return False
    host = (urlsplit(url).hostname or "").lower()
    return bool(_QUICHARC_HOST.match(host))


def external_url_status(hass: HomeAssistant, web_url: str | None) -> str:
    """Return quicharc, own (the user's address), nabu_casa or unset."""
    current = hass.config.external_url
    if not current:
        return STATUS_NABU_CASA if nabu_casa_url(hass) else STATUS_UNSET
    if web_url and current.rstrip("/") == web_url:
        return STATUS_QUICHARC
    return STATUS_OWN


async def async_sync_external_url(
    hass: HomeAssistant, data: dict, web_url: str | None
) -> bool:
    """Point the external URL at web_url, or take back what was written.

    data is the runtime's stored bookkeeping; returns whether it changed.
    """
    current = (hass.config.external_url or "").rstrip("/") or None
    managed = data.get(MANAGED)
    if web_url:
        if current == web_url:
            if managed == web_url:
                return False
            data[MANAGED] = web_url
            return True
        if current is None and nabu_casa_url(hass):
            # Webhooks already reach Home Assistant through Nabu Casa.
            if managed is not None:
                data.pop(MANAGED)
                return True
            return False
        if current is None or current == managed or is_quicharc_url(current):
            await hass.config.async_update(external_url=web_url)
            _LOGGER.info(
                "Home Assistant's external URL is now %s, so webhooks and links "
                "work away from home",
                web_url,
            )
            data[MANAGED] = web_url
            return True
        if managed is not None:
            data.pop(MANAGED)
            return True
        return False
    if managed is None:
        return False
    if current == managed:
        await hass.config.async_update(external_url=None)
        _LOGGER.info("Home Assistant's external URL is cleared; web access is off")
    data.pop(MANAGED)
    return True
