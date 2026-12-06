"""Ezlo cloud: encrypted off-site backups through the quicharc service (HARC-6).

Home Assistant's backup integration finds this platform and offers "Ezlo
cloud" as a backup location. The bytes go straight to object storage over
pre-signed URLs; the service only hands out the URLs and keeps the list.

- Only encrypted (password-protected) backups are stored. An unencrypted
  one is refused before anything is sent, with a repair that says how to
  turn encryption on for this location.
- The list is the owner's, across all their homes, so a fresh install that
  signs in with the same Ezlo account sees and restores backups made by a
  home it replaced.
- Uploads are multipart: each part is streamed straight from Home
  Assistant's backup stream into its PUT, so a Raspberry Pi never holds a
  whole part in memory. A failed part is retried by reopening the stream.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
import json as json_lib
import logging
import time
from typing import TYPE_CHECKING, Any, Final

import aiohttp

from homeassistant.components.backup import (
    AgentBackup,
    BackupAgent,
    BackupAgentError,
    BackupNotFound,
    OnProgressCallback,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .api import (
    BackupUpload,
    QuicHarcApiError,
    QuicHarcAuthError,
    QuicHarcConnectionError,
    StoredBackup,
    SubscriptionRequired,
)
from .const import DOMAIN, ISSUE_BACKUP_NOT_ENCRYPTED
from .issues import async_clear, async_raise

if TYPE_CHECKING:
    from . import QuicHarcConfigEntry
    from .runtime import QuicHarcRuntime

_LOGGER = logging.getLogger(__name__)

AGENT_NAME: Final = "Ezlo cloud"
DATA_BACKUP_AGENT_LISTENERS: HassKey[list[Callable[[], None]]] = HassKey(
    f"{DOMAIN}.backup_agent_listeners"
)
# The list is asked for often (every visit to the backup page, and before
# each operation); keep it this long.
LIST_TTL: Final = 60.0
# Tries per part, reopening the stream after a failure.
PART_TRIES: Final = 3
PART_RETRY_DELAY: Final = 5.0
# Refresh part URLs this long before they expire.
URL_MARGIN: Final = 600.0
READ_CHUNK: Final = 1024 * 1024


async def async_get_backup_agents(
    hass: HomeAssistant, **kwargs: Any
) -> list[BackupAgent]:
    """Return an Ezlo cloud agent for each loaded QuicHarc entry.

    Also before the home is registered: on a fresh install that happens in
    the background after the entry loads, and the owner's backups (from a
    home this one replaces) must be there to restore from.
    """
    return [
        EzloCloudBackupAgent(hass, entry)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    ]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant, *, listener: Callable[[], None], **kwargs: Any
) -> Callable[[], None]:
    """Call listener when QuicHarc entries load or unload."""
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove() -> None:
        listeners = hass.data.get(DATA_BACKUP_AGENT_LISTENERS, [])
        if listener in listeners:
            listeners.remove(listener)
        if not listeners:
            hass.data.pop(DATA_BACKUP_AGENT_LISTENERS, None)

    return remove


@callback
def async_notify_backup_listeners(hass: HomeAssistant) -> None:
    """Tell the backup integration the set of agents may have changed."""
    for listener in list(hass.data.get(DATA_BACKUP_AGENT_LISTENERS, [])):
        listener()


def _agent_error(err: Exception, action: str) -> BackupAgentError:
    """A backup error whose message the backup UI shows as is."""
    if isinstance(err, SubscriptionRequired):
        return BackupAgentError(
            translation_domain=DOMAIN, translation_key="backup_not_entitled"
        )
    if isinstance(err, QuicHarcAuthError):
        return BackupAgentError(
            translation_domain=DOMAIN, translation_key="backup_sign_in"
        )
    if isinstance(err, QuicHarcApiError):
        if err.code == "unencrypted":
            return BackupAgentError(
                translation_domain=DOMAIN, translation_key="backup_not_encrypted"
            )
        if err.code == "limit_exceeded":
            return BackupAgentError(
                translation_domain=DOMAIN, translation_key="backup_busy"
            )
        if err.code == "size_mismatch":
            return BackupAgentError(
                translation_domain=DOMAIN, translation_key="backup_size_mismatch"
            )
        if err.code == "too_large":
            return BackupAgentError(
                translation_domain=DOMAIN, translation_key="backup_too_large"
            )
    return BackupAgentError(f"Ezlo cloud couldn't {action} the backup: {err}")


def _missing_parts(err: QuicHarcApiError) -> set[int]:
    """The part numbers an upload_incomplete answer lists ("[2,3]" or [2, 3])."""
    value = err.body.get("missing_parts")
    if isinstance(value, str):
        try:
            value = json_lib.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, list) or not value:
        raise err
    return {int(n) for n in value}


class _StreamReader:
    """Reads exact byte counts from Home Assistant's backup stream."""

    def __init__(self, stream: AsyncIterator[bytes]) -> None:
        self._stream = stream
        self._buffer = b""

    async def skip(self, count: int) -> None:
        async for _ in self.take(count):
            pass

    async def take(self, count: int) -> AsyncIterator[bytes]:
        """Yield exactly count bytes; a stream that ends early is an error."""
        left = count
        while left:
            if not self._buffer:
                try:
                    self._buffer = await anext(self._stream)
                except StopAsyncIteration:
                    raise BackupAgentError(
                        f"The backup stream ended {left} bytes early"
                    ) from None
            chunk = self._buffer[: min(left, READ_CHUNK)]
            self._buffer = self._buffer[len(chunk) :]
            left -= len(chunk)
            yield chunk


class EzloCloudBackupAgent(BackupAgent):
    """Backups stored in Ezlo cloud, for the QuicHarc owner's account."""

    domain = DOMAIN
    name = AGENT_NAME

    def __init__(self, hass: HomeAssistant, entry: QuicHarcConfigEntry) -> None:
        """Initialize."""
        super().__init__()
        self._hass = hass
        self._entry = entry
        # The owner's Ezlo user: the same on a fresh install signed in with
        # the same account, so backups keep their location.
        self.unique_id = str(entry.unique_id or entry.entry_id)
        self._session = async_get_clientsession(hass)

    @property
    def _runtime(self) -> QuicHarcRuntime:
        return self._entry.runtime_data

    async def _async_backups(self, *, fresh: bool = False) -> dict[str, StoredBackup]:
        """Complete backups by Home Assistant backup id, this home's first."""
        runtime = self._runtime
        cache = runtime.backup_cache
        if not fresh and cache is not None and time.monotonic() - cache[0] < LIST_TTL:
            return cache[1]
        try:
            stored = await runtime.api.async_owner_backups()
        except (QuicHarcApiError, QuicHarcConnectionError) as err:
            raise _agent_error(err, "list") from err
        backups: dict[str, StoredBackup] = {}
        for backup in stored:
            if backup.state != "complete" or not backup.metadata:
                continue
            known = backups.get(backup.backup_id)
            if known is None or (
                known.home_id != runtime.home_id and backup.home_id == runtime.home_id
            ):
                backups[backup.backup_id] = backup
        runtime.backup_cache = (time.monotonic(), backups)
        return backups

    def _forget_list(self) -> None:
        self._runtime.backup_cache = None

    @staticmethod
    def _agent_backup(stored: StoredBackup) -> AgentBackup:
        return AgentBackup.from_dict(
            {
                **stored.metadata,
                "backup_id": stored.backup_id,
                "size": stored.size or stored.metadata.get("size", 0),
                "protected": True,
            }
        )

    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        """List the owner's backups."""
        backups = await self._async_backups()
        listed = []
        for stored in backups.values():
            try:
                listed.append(self._agent_backup(stored))
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.debug("Skipping backup %s: %s", stored.backup_id, err)
        return listed

    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        """Return one backup."""
        stored = (await self._async_backups()).get(backup_id)
        if stored is None:
            raise BackupNotFound(f"Backup {backup_id} not found")
        return self._agent_backup(stored)

    async def async_download_backup(
        self, backup_id: str, **kwargs: Any
    ) -> AsyncIterator[bytes]:
        """Stream a backup down from its pre-signed URL."""
        stored = (await self._async_backups()).get(backup_id) or (
            await self._async_backups(fresh=True)
        ).get(backup_id)
        if stored is None:
            raise BackupNotFound(f"Backup {backup_id} not found")
        try:
            url = await self._runtime.api.async_backup_download_url(stored.id)
            response = await self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=None, sock_read=300)
            )
        except (QuicHarcApiError, QuicHarcConnectionError) as err:
            raise _agent_error(err, "download") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BackupAgentError(
                f"Ezlo cloud couldn't download the backup: {err}"
            ) from err
        if response.status != 200:
            response.release()
            raise BackupAgentError(
                f"Ezlo cloud couldn't download the backup: storage answered "
                f"{response.status}"
            )
        return self._iterate(response)

    @staticmethod
    async def _iterate(response: aiohttp.ClientResponse) -> AsyncIterator[bytes]:
        try:
            async for chunk in response.content.iter_chunked(READ_CHUNK):
                yield chunk
        finally:
            response.release()

    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        """Delete a backup."""
        stored = (await self._async_backups(fresh=True)).get(backup_id)
        if stored is None:
            raise BackupNotFound(f"Backup {backup_id} not found")
        try:
            await self._runtime.api.async_delete_backup(stored.id)
        except (QuicHarcApiError, QuicHarcConnectionError) as err:
            raise _agent_error(err, "delete") from err
        finally:
            self._forget_list()

    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        on_progress: OnProgressCallback,
        **kwargs: Any,
    ) -> None:
        """Upload an encrypted backup, part by part."""
        runtime = self._runtime
        if not backup.protected:
            self._raise_not_encrypted(backup)
            raise BackupAgentError(
                translation_domain=DOMAIN, translation_key="backup_not_encrypted"
            )
        async_clear(self._hass, ISSUE_BACKUP_NOT_ENCRYPTED)
        home_id = runtime.home_id
        if home_id is None:
            raise BackupAgentError(
                translation_domain=DOMAIN, translation_key="backup_no_home"
            )
        with runtime.telemetry.span(
            "backup.upload",
            attributes={
                "quicharc.home_id": home_id,
                "quicharc.backup.size": backup.size,
            },
        ) as span:
            try:
                upload = await runtime.api.async_start_backup(home_id, backup.as_dict())
            except QuicHarcApiError as err:
                if err.code == "conflict":
                    # Already stored and complete: nothing to send.
                    span.set_attribute("quicharc.backup.outcome", "exists")
                    return
                span.record_exception(err)
                raise _agent_error(err, "upload") from err
            except QuicHarcConnectionError as err:
                span.record_exception(err)
                raise _agent_error(err, "upload") from err
            span.set_attribute("quicharc.backup.parts", len(upload.urls))
            try:
                etags = await self._async_send_parts(
                    upload, home_id, open_stream, backup.size, on_progress
                )
                try:
                    await runtime.api.async_complete_backup(
                        home_id, upload.backup.id, etags
                    )
                except QuicHarcApiError as err:
                    if err.code != "upload_incomplete":
                        raise
                    # Storage is missing parts it should have: send them again.
                    missing = _missing_parts(err)
                    span.set_attribute("quicharc.backup.resent", len(missing))
                    etags.update(
                        await self._async_send_parts(
                            upload,
                            home_id,
                            open_stream,
                            backup.size,
                            on_progress,
                            only=missing,
                        )
                    )
                    await runtime.api.async_complete_backup(
                        home_id, upload.backup.id, etags
                    )
            except (
                BackupAgentError,
                QuicHarcApiError,
                QuicHarcConnectionError,
                asyncio.CancelledError,
            ) as err:
                span.record_exception(err)
                await self._async_abort(home_id, upload.backup.id)
                if isinstance(err, BackupAgentError | asyncio.CancelledError):
                    raise
                raise _agent_error(err, "upload") from err
            finally:
                self._forget_list()
            span.set_attribute("quicharc.backup.outcome", "complete")

    def _raise_not_encrypted(self, backup: AgentBackup) -> None:
        _LOGGER.warning(
            "Ezlo cloud refused backup %s because it isn't encrypted. Turn on "
            "encryption for Ezlo cloud under Settings > System > Backups",
            backup.backup_id,
        )
        async_raise(
            self._hass,
            ISSUE_BACKUP_NOT_ENCRYPTED,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_BACKUP_NOT_ENCRYPTED,
            translation_placeholders={"name": backup.name},
        )

    async def _async_abort(self, home_id: str, stored_id: str) -> None:
        try:
            await self._runtime.api.async_abort_backup(home_id, stored_id)
        except (QuicHarcApiError, QuicHarcConnectionError) as err:
            _LOGGER.debug("Couldn't abort upload %s: %s", stored_id, err)

    async def _async_send_parts(
        self,
        upload: BackupUpload,
        home_id: str,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        size: int,
        on_progress: OnProgressCallback,
        only: set[int] | None = None,
    ) -> dict[int, str]:
        """PUT every part (or only those), streaming; returns each part's ETag."""
        urls = dict(upload.urls)
        expires_at = upload.expires_at
        numbers = sorted(n for n in urls if only is None or n in only)
        if only is not None:
            fresh, expires_at = await self._runtime.api.async_backup_part_urls(
                home_id, upload.backup.id, numbers
            )
            urls.update(fresh)
        etags: dict[int, str] = {}
        # The stream opens at the first part sent, and again after a failure;
        # -1 means it has to be (re)opened and skipped to the part.
        reader: _StreamReader | None = None
        position = -1
        for number in numbers:
            offset = (number - 1) * upload.part_size
            length = min(upload.part_size, size - offset)
            if length <= 0:
                break
            for attempt in range(1, PART_TRIES + 1):
                if expires_at is not None and (
                    (expires_at - dt_util.utcnow()).total_seconds() < URL_MARGIN
                ):
                    fresh, expires_at = await self._runtime.api.async_backup_part_urls(
                        home_id,
                        upload.backup.id,
                        [n for n in numbers if n not in etags],
                    )
                    urls.update(fresh)
                if reader is None or position != offset:
                    # First part, a retry or a resend: open the stream and
                    # skip to this part.
                    reader = _StreamReader(await open_stream())
                    await reader.skip(offset)
                    position = offset
                try:
                    etags[number] = await self._async_put_part(
                        urls[number], reader.take(length), length
                    )
                except (aiohttp.ClientError, TimeoutError, _PartRefused) as err:
                    position = -1
                    if attempt == PART_TRIES:
                        raise BackupAgentError(
                            f"Ezlo cloud couldn't store part {number} of the "
                            f"backup: {err}"
                        ) from err
                    if isinstance(err, _PartRefused) and err.status in (401, 403):
                        fresh, _ = await self._runtime.api.async_backup_part_urls(
                            home_id, upload.backup.id, [number]
                        )
                        urls.update(fresh)
                    _LOGGER.info(
                        "Retrying part %s of the backup (%s/%s): %s",
                        number,
                        attempt + 1,
                        PART_TRIES,
                        err,
                    )
                    await asyncio.sleep(PART_RETRY_DELAY)
                    continue
                position = offset + length
                on_progress(bytes_uploaded=position)
                break
        return etags

    async def _async_put_part(
        self, url: str, body: AsyncIterator[bytes], length: int
    ) -> str:
        async with self._session.put(
            url,
            data=body,
            headers={"Content-Length": str(length)},
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300),
        ) as response:
            await response.read()
            if response.status >= 300:
                raise _PartRefused(response.status)
            etag = response.headers.get("ETag") or response.headers.get("etag")
            if not etag:
                raise _PartRefused(response.status, "no ETag")
            return etag


class _PartRefused(Exception):
    """Object storage didn't accept a part."""

    def __init__(self, status: int, detail: str = "") -> None:
        super().__init__(f"storage answered {status} {detail}".strip())
        self.status = status
