"""Client for the quicharc service (/api/v4/quicharc/1), through jwt-router-3.

Follows the service's OpenAPI document.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
import json as json_lib
import logging
import re
from typing import Any

import aiohttp
from yarl import URL

from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.util import dt as dt_util

from .otel import KIND_CLIENT, child_span, trace_headers

_LOGGER = logging.getLogger(__name__)


class QuicHarcApiError(Exception):
    """The quicharc service returned an error."""

    def __init__(self, status: int, code: str) -> None:
        """Initialize."""
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        # The error answer's JSON, for errors that carry details.
        self.body: dict[str, Any] = {}


class QuicHarcAuthError(QuicHarcApiError):
    """The Ezlo session is no longer valid."""


class QuicHarcSessionExpired(QuicHarcAuthError):
    """cloud/login refused the refresh token: only signing in again helps."""


def is_session_expired(err: aiohttp.ClientResponseError) -> bool:
    """Whether a token endpoint error means the refresh token is dead.

    cloud/login answers 4xx (invalid_grant) for a refresh token it rotated,
    revoked or never issued; 429 is only "slow down".
    """
    return 400 <= err.status < 500 and err.status != 429


class SubscriptionRequired(QuicHarcApiError):
    """The account has no Home Assistant remote access entitlement.

    The service may say whether the account never had it ("none") or had it
    and lost it ("lapsed"), and where to subscribe or manage it.
    """

    def __init__(self, status: int, code: str, body: dict[str, Any]) -> None:
        """Initialize from the 403 body."""
        super().__init__(status, code)
        entitlement = body.get("entitlement")
        self.entitlement = entitlement if entitlement in ("none", "lapsed") else None
        self.subscribe_url = _https_url(body.get("subscribe_url"))
        self.manage_url = _https_url(body.get("manage_url"))

    @property
    def lapsed(self) -> bool:
        """Return whether the account had the entitlement and lost it."""
        return self.entitlement == "lapsed"


def _https_url(value: Any) -> str | None:
    """Return value if it's an https URL, the only links shown in a repair."""
    if isinstance(value, str) and value.startswith("https://") and len(value) < 2048:
        return value
    return None


_VERSION = re.compile(r"\d+(\.\d+){1,3}")


def _version(value: Any) -> str | None:
    """A dotted version from the service, or None for anything else."""
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


class HomeRemoved(QuicHarcApiError):
    """The service no longer has this home (404 on its grant).

    It was deleted, or replaced by a newer registration from the same Home
    Assistant instance and owner (a restored backup or a cloned machine).
    """


class UpdateRequired(QuicHarcApiError):
    """426 update_required: the service no longer accepts this version.

    Retrying doesn't help; only updating the integration (which pins the
    agent) does.
    """

    def __init__(self, status: int, code: str, body: dict[str, Any]) -> None:
        """Initialize."""
        super().__init__(status, code)
        component = body.get("component")
        self.component = component if component in ("agent", "app") else "agent"
        self.minimum_version = _version(body.get("minimum_version"))


class ClockSkewError(QuicHarcApiError):
    """A proof timestamp was outside the service's ±5 minute window."""


class SettingNotApplied(QuicHarcApiError):
    """The service answered but didn't apply a setting (it predates it)."""


class QuicHarcConnectionError(Exception):
    """The quicharc service can't be reached, or answered 5xx."""


@dataclass(slots=True)
class IceServer:
    """A STUN or TURN server, WebRTC RTCIceServer shape."""

    urls: list[str]
    username: str | None = None
    credential: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IceServer:
        """Build from the API shape."""
        urls = data.get("urls") or []
        return cls(
            urls=[urls] if isinstance(urls, str) else list(urls),
            username=data.get("username"),
            credential=data.get("credential"),
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the API shape."""
        out: dict[str, Any] = {"urls": self.urls}
        if self.username is not None:
            out["username"] = self.username
        if self.credential is not None:
            out["credential"] = self.credential
        return out


@dataclass(slots=True)
class HomeGrant:
    """POST /homes/{id}/grant: the home's grant and what the agent needs."""

    home_id: str
    hostname: str
    web_access: bool
    grant: str
    scopes: list[str]
    expires_at: datetime
    refresh_after: datetime
    grant_keys: dict[str, Any]
    edges: list[dict[str, Any]]
    ice_servers: list[IceServer]
    revocations: list[dict[str, Any]] = field(default_factory=list)
    gate_required: bool = False
    # The agent version the service recommends, when this one is older.
    recommended_agent_version: str | None = None
    # A raised minimum agent version the service has scheduled, and when it
    # starts refusing this one (426 update_required) for being below it.
    agent_minimum_version: str | None = None
    agent_minimum_enforced_at: datetime | None = None
    # The home's own domain, when it has one.
    domain: CustomDomain | None = None
    # The account's free first year of remote access, and when it ends.
    trial: bool = False
    trial_ends_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HomeGrant:
        """Build from the API shape."""
        home = data["home"]
        return cls(
            home_id=home["id"],
            hostname=home["hostname"],
            web_access=bool(home.get("web_access", False)),
            grant=data["grant"],
            scopes=list(data.get("scopes") or []),
            expires_at=_parse_time(data["expires_at"]),
            refresh_after=_parse_time(data["refresh_after"]),
            grant_keys=dict(data.get("grant_keys") or {}),
            edges=list(data.get("edges") or []),
            ice_servers=[IceServer.from_dict(s) for s in data.get("ice_servers") or []],
            revocations=list(data.get("revocations") or []),
            gate_required=bool(home.get("gate_required", False)),
            domain=_custom_domain(home.get("domain")),
            trial=bool(home.get("trial", False)),
            trial_ends_at=_parse_time(home["trial_ends_at"])
            if home.get("trial") and home.get("trial_ends_at")
            else None,
            recommended_agent_version=_version(
                (data.get("agent_update") or {}).get("recommended_version")
                if isinstance(data.get("agent_update"), dict)
                else None
            ),
            agent_minimum_version=_version(
                (data.get("agent_update") or {}).get("minimum_version")
                if isinstance(data.get("agent_update"), dict)
                else None
            ),
            agent_minimum_enforced_at=_enforced_at(data.get("agent_update")),
        )


@dataclass(slots=True)
class Registration:
    """POST /homes: the registered home."""

    home_id: str
    hostname: str
    owner_user_uuid: str


@dataclass(slots=True)
class Invite:
    """An invite to share the home; code only in the answer that created it."""

    id: str
    label: str
    expires_at: datetime
    code: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Invite:
        """Parse the service's Invite."""
        return cls(
            id=str(data["id"]),
            label=str(data.get("label") or ""),
            expires_at=_parse_time(data["expires_at"]),
            code=data.get("code") or None,
        )


@dataclass(slots=True)
class Member:
    """Someone the home is shared with, named by the invite they accepted."""

    user_uuid: str
    label: str
    created_at: datetime | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Member:
        """Parse the service's Member."""
        created = data.get("created_at")
        return cls(
            user_uuid=str(data["user_uuid"]),
            label=str(data.get("label") or ""),
            created_at=_parse_time(created) if created else None,
        )


DOMAIN_STATES = ("pending_dns", "verifying", "issuing", "active", "error")


@dataclass(slots=True)
class DnsRecord:
    """A DNS record the owner creates at their DNS provider."""

    type: str
    name: str
    value: str


@dataclass(slots=True)
class CustomDomain:
    """The home's own domain (HARC-8) and how far its setup got."""

    domain: str
    state: str
    records: list[DnsRecord]
    url: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    checked_at: datetime | None = None
    certificate_not_after: datetime | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CustomDomain:
        """Parse the service's Domain."""
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        certificate = (
            data.get("certificate") if isinstance(data.get("certificate"), dict) else {}
        )
        checked = data.get("checked_at")
        not_after = certificate.get("not_after")
        state = str(data.get("state") or "error")
        return cls(
            domain=str(data["domain"]),
            state=state if state in DOMAIN_STATES else "error",
            records=[
                DnsRecord(str(r["type"]), str(r["name"]), str(r["value"]))
                for r in data.get("records") or []
            ],
            url=data.get("url") or None,
            error_code=error.get("code") or None,
            error_message=error.get("message") or None,
            checked_at=_parse_time(checked) if checked else None,
            certificate_not_after=_parse_time(not_after) if not_after else None,
        )

    @property
    def active_url(self) -> str | None:
        """The domain's address while it's served, else None."""
        if self.state != "active":
            return None
        return (self.url or f"https://{self.domain}").rstrip("/")

    def as_dict(self) -> dict[str, Any]:
        """Return what diagnostics show."""
        return {
            "domain": self.domain,
            "state": self.state,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "records": [
                {"type": r.type, "name": r.name, "value": r.value} for r in self.records
            ],
            "checked_at": self.checked_at.isoformat() if self.checked_at else None,
            "certificate_not_after": self.certificate_not_after.isoformat()
            if self.certificate_not_after
            else None,
        }


def _enforced_at(agent_update: Any) -> datetime | None:
    """When a scheduled minimum agent version is enforced, if one is."""
    if not isinstance(agent_update, dict) or not agent_update.get("minimum_version"):
        return None
    try:
        return _parse_time(agent_update["enforced_at"])
    except KeyError, TypeError, ValueError:
        return None


def _custom_domain(value: Any) -> CustomDomain | None:
    if not isinstance(value, dict) or not value.get("domain"):
        return None
    try:
        return CustomDomain.from_dict(value)
    except KeyError, TypeError, ValueError:
        _LOGGER.debug("Ignoring a malformed domain: %s", value)
        return None


@dataclass(slots=True)
class StoredBackup:
    """A backup in Ezlo cloud (HARC-6); metadata is Home Assistant's AgentBackup."""

    id: str
    backup_id: str
    home_id: str
    state: str
    size: int
    metadata: dict[str, Any]
    home_deleted: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StoredBackup:
        """Parse the service's Backup."""
        metadata = data.get("metadata")
        return cls(
            id=str(data["id"]),
            backup_id=str(data["backup_id"]),
            home_id=str(data.get("home_id") or ""),
            state=str(data.get("state") or ""),
            size=int(data.get("size") or 0),
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
            home_deleted=bool(data.get("home_deleted", False)),
        )


@dataclass(slots=True)
class BackupUsage:
    """How much of the home's backup allowance is used."""

    count: int
    bytes: int
    max_age_days: int | None
    max_bytes: int | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackupUsage:
        """Parse usage and limits from a backup list."""
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        limits = data.get("limits") if isinstance(data.get("limits"), dict) else {}
        return cls(
            count=int(usage.get("count") or 0),
            bytes=int(usage.get("bytes") or 0),
            max_age_days=limits.get("max_age_days"),
            max_bytes=limits.get("max_bytes"),
        )


@dataclass(slots=True)
class BackupUpload:
    """Where to PUT a new backup's parts, and how big each one is."""

    backup: StoredBackup
    part_size: int
    urls: dict[int, str]
    expires_at: datetime | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackupUpload:
        """Parse the answer to POST /homes/{id}/backups."""
        upload = data["upload"]
        expires = upload.get("expires_at")
        return cls(
            backup=StoredBackup.from_dict(data["backup"]),
            part_size=int(upload["part_size"]),
            urls=_part_urls(upload),
            expires_at=_parse_time(expires) if expires else None,
        )


def _part_urls(data: dict[str, Any]) -> dict[int, str]:
    return {int(p["number"]): str(p["url"]) for p in data.get("parts") or []}


def _parse_time(value: str) -> datetime:
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        raise ValueError(f"bad timestamp {value!r}")
    return parsed


class QuicHarcApi:
    """Authenticated calls to the quicharc service."""

    def __init__(
        self,
        websession: aiohttp.ClientSession,
        oauth_session: config_entry_oauth2_flow.OAuth2Session,
        base_url: str,
    ) -> None:
        """Initialize."""
        self._websession = websession
        self._oauth = oauth_session
        self._base = base_url.rstrip("/")
        self.clock_skew: float | None = None
        self.session_expired = False

    async def async_access_token(self) -> dict[str, Any]:
        """Return a valid OAuth token, refreshing it if needed.

        Once cloud/login has refused the refresh token, every later call
        fails at once without presenting it again: a refused token never
        becomes valid, and retrying it only floods cloud/login. Signing in
        again reloads the entry, with a new client.
        """
        if self.session_expired:
            raise QuicHarcSessionExpired(400, "invalid_grant")
        try:
            await self._oauth.async_ensure_token_valid()
        except aiohttp.ClientResponseError as err:
            if is_session_expired(err):
                self.session_expired = True
                raise QuicHarcSessionExpired(err.status, "invalid_grant") from err
            raise QuicHarcConnectionError(str(err)) from err
        except aiohttp.ClientError as err:
            raise QuicHarcConnectionError(str(err)) from err
        return self._oauth.token

    async def _request(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
        *,
        route: str,
    ) -> dict[str, Any]:
        """Call the service; route is the path template, for telemetry."""
        with child_span(
            f"{method} {route}",
            kind=KIND_CLIENT,
            attributes={
                "http.request.method": method,
                "url.template": route,
                "server.address": URL(self._base).host,
            },
        ) as span:
            return await self._send(method, path, json, span)

    async def _send(
        self, method: str, path: str, json: dict[str, Any] | None, span: Any
    ) -> dict[str, Any]:
        token = (await self.async_access_token())["access_token"]
        try:
            async with self._websession.request(
                method,
                f"{self._base}{path}",
                json=json,
                headers={"Authorization": f"Bearer {token}", **trace_headers()},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                self._record_skew(resp.headers.get("Date"))
                text = await resp.text()
                status = resp.status
        except (aiohttp.ClientError, TimeoutError) as err:
            raise QuicHarcConnectionError(str(err)) from err
        span.set_attribute("http.response.status_code", status)

        try:
            parsed = json_lib.loads(text) if text else {}
        except ValueError:
            parsed = {}
        body: dict[str, Any] = parsed if isinstance(parsed, dict) else {}
        if status < 400:
            return body
        code = str(body.get("error") or "error")
        span.set_attribute("error.type", code)
        if status == 401:
            raise QuicHarcAuthError(status, code)
        if status == 426 or code == "update_required":
            raise UpdateRequired(status, code, body)
        if code == "not_entitled":
            raise SubscriptionRequired(status, code, body)
        if code == "clock_skew":
            raise ClockSkewError(status, code)
        if status >= 500:
            raise QuicHarcConnectionError(f"{status} {code}")
        error = QuicHarcApiError(status, code)
        error.body = body
        raise error

    def _record_skew(self, date_header: str | None) -> None:
        if not date_header:
            return
        try:
            server = parsedate_to_datetime(date_header)
        except TypeError, ValueError:
            return
        self.clock_skew = (dt_util.utcnow() - server).total_seconds()

    async def async_register_home(
        self,
        *,
        public_key: str,
        proof_ts: int,
        proof: str,
        name: str,
        agent_version: str,
        ha_version: str,
        ha_instance_id: str,
    ) -> Registration:
        """Register this Home Assistant as a home (idempotent per key and user)."""
        data = await self._request(
            "POST",
            "/homes",
            {
                "public_key": public_key,
                "proof_ts": proof_ts,
                "proof": proof,
                "name": name[:128],
                "agent_version": agent_version,
                "ha_version": ha_version,
                "ha_instance_id": ha_instance_id,
            },
            route="/homes",
        )
        return Registration(
            home_id=data["id"],
            hostname=data["hostname"],
            owner_user_uuid=data["owner_user_uuid"],
        )

    async def async_issue_home_grant(
        self,
        home_id: str,
        *,
        proof_ts: int,
        proof: str,
        agent_version: str | None,
        ha_version: str,
    ) -> HomeGrant:
        """Issue or refresh the home's own grant."""
        body: dict[str, Any] = {
            "proof_ts": proof_ts,
            "proof": proof,
            "ha_version": ha_version,
        }
        if agent_version:
            body["agent_version"] = agent_version
        try:
            data = await self._request(
                "POST", f"/homes/{home_id}/grant", body, route="/homes/{id}/grant"
            )
        except QuicHarcApiError as err:
            if type(err) is QuicHarcApiError and err.status == 404:
                raise HomeRemoved(err.status, err.code) from err
            raise
        return HomeGrant.from_dict(data)

    async def async_set_web_access(self, home_id: str, enabled: bool) -> None:
        """Turn web access on or off."""
        await self._request(
            "PATCH", f"/homes/{home_id}", {"web_access": enabled}, route="/homes/{id}"
        )

    async def async_set_gate_required(self, home_id: str, enabled: bool) -> None:
        """Require the Ezlo sign-in gate for web access, or not.

        A service older than the setting ignores the unknown field, so the
        home view it answers with is read back to confirm.
        """
        home = await self._request(
            "PATCH",
            f"/homes/{home_id}",
            {"gate_required": enabled},
            route="/homes/{id}",
        )
        if home.get("gate_required") is not enabled:
            raise SettingNotApplied(200, "gate_required_not_applied")

    async def async_set_pairing(
        self,
        home_id: str,
        device_id: str,
        *,
        approved: bool,
        ha_user_id: str | None = None,
        ha_user_name: str | None = None,
    ) -> None:
        """Record the administrator's pairing decision."""
        body: dict[str, Any] = {"state": "approved" if approved else "denied"}
        if approved:
            body["ha_user_id"] = ha_user_id
            if ha_user_name:
                body["ha_user_name"] = ha_user_name
        await self._request(
            "PUT",
            f"/homes/{home_id}/devices/{device_id}",
            body,
            route="/homes/{id}/devices/{device_id}",
        )

    async def async_pending_pairings(self, home_id: str) -> list[dict[str, Any]]:
        """Return pairing requests waiting for a decision."""
        data = await self._request(
            "GET",
            f"/homes/{home_id}/devices?state=pending",
            route="/homes/{id}/devices",
        )
        return list(data.get("pairings") or [])

    async def async_revoke_device(self, home_id: str, device_id: str) -> None:
        """Revoke a device's access to this home; already gone counts as done."""
        try:
            await self._request(
                "DELETE",
                f"/homes/{home_id}/devices/{device_id}",
                route="/homes/{id}/devices/{device_id}",
            )
        except QuicHarcApiError as err:
            if err.status != 404:
                raise

    async def async_enrollments(self, home_id: str) -> list[dict[str, Any]]:
        """Return the service peers this home is enrolled with."""
        data = await self._request(
            "GET", f"/homes/{home_id}/enrollments", route="/homes/{id}/enrollments"
        )
        return list(data.get("enrollments") or [])

    async def async_enroll(self, home_id: str, service_peer_id: str) -> None:
        """Enroll the home with a service peer (idempotent)."""
        await self._request(
            "POST",
            f"/homes/{home_id}/enrollments",
            {"service_peer_id": service_peer_id},
            route="/homes/{id}/enrollments",
        )

    async def async_withdraw_enrollment(
        self, home_id: str, service_peer_id: str
    ) -> None:
        """Withdraw an enrollment; already withdrawn counts as done."""
        try:
            await self._request(
                "DELETE",
                f"/homes/{home_id}/enrollments/{service_peer_id}",
                route="/homes/{id}/enrollments/{service_peer_id}",
            )
        except QuicHarcApiError as err:
            if err.status != 404:
                raise

    async def async_delete_home(self, home_id: str) -> None:
        """Unlink the home."""
        await self._request("DELETE", f"/homes/{home_id}", route="/homes/{id}")

    async def async_create_invite(self, home_id: str, label: str) -> Invite:
        """Invite a person to the home; the answer is the only time its code is seen."""
        return Invite.from_dict(
            await self._request(
                "POST",
                f"/homes/{home_id}/invites",
                {"label": label},
                route="/homes/{id}/invites",
            )
        )

    async def async_members(self, home_id: str) -> tuple[list[Member], list[Invite]]:
        """Return the home's members and its open invites (without codes)."""
        data = await self._request(
            "GET", f"/homes/{home_id}/members", route="/homes/{id}/members"
        )
        return (
            [Member.from_dict(m) for m in data.get("members") or []],
            [Invite.from_dict(i) for i in data.get("invites") or []],
        )

    async def async_remove_member(self, home_id: str, user_uuid: str) -> None:
        """Remove a member; already gone counts as done."""
        try:
            await self._request(
                "DELETE",
                f"/homes/{home_id}/members/{user_uuid}",
                route="/homes/{id}/members/{user_uuid}",
            )
        except QuicHarcApiError as err:
            if err.status != 404:
                raise

    async def async_withdraw_invite(self, home_id: str, invite_id: str) -> None:
        """Withdraw an open invite; already gone counts as done."""
        try:
            await self._request(
                "DELETE",
                f"/homes/{home_id}/invites/{invite_id}",
                route="/homes/{id}/invites/{invite_id}",
            )
        except QuicHarcApiError as err:
            if err.status != 404:
                raise

    async def async_domain(self, home_id: str) -> CustomDomain | None:
        """Return the home's own domain, or None when it has none."""
        try:
            data = await self._request(
                "GET", f"/homes/{home_id}/domain", route="/homes/{id}/domain"
            )
        except QuicHarcApiError as err:
            if err.status == 404:
                return None
            raise
        return CustomDomain.from_dict(data)

    async def async_set_domain(self, home_id: str, domain: str) -> CustomDomain:
        """Give the home its own domain; the answer says which records to create."""
        return CustomDomain.from_dict(
            await self._request(
                "PUT",
                f"/homes/{home_id}/domain",
                {"domain": domain},
                route="/homes/{id}/domain",
            )
        )

    async def async_check_domain(self, home_id: str) -> CustomDomain:
        """Ask the service to check the domain's DNS now."""
        return CustomDomain.from_dict(
            await self._request(
                "POST",
                f"/homes/{home_id}/domain/check",
                {},
                route="/homes/{id}/domain/check",
            )
        )

    async def async_delete_domain(self, home_id: str) -> None:
        """Stop using the home's own domain; already gone counts as done."""
        try:
            await self._request(
                "DELETE", f"/homes/{home_id}/domain", route="/homes/{id}/domain"
            )
        except QuicHarcApiError as err:
            if err.status != 404:
                raise

    async def async_owner_backups(self) -> list[StoredBackup]:
        """Every backup the owner has, across their homes, replaced ones included."""
        data = await self._request("GET", "/backups", route="/backups")
        return [StoredBackup.from_dict(b) for b in data.get("backups") or []]

    async def async_home_backups(
        self, home_id: str
    ) -> tuple[list[StoredBackup], BackupUsage]:
        """This home's backups and its usage against the limits."""
        data = await self._request(
            "GET", f"/homes/{home_id}/backups", route="/homes/{id}/backups"
        )
        return (
            [StoredBackup.from_dict(b) for b in data.get("backups") or []],
            BackupUsage.from_dict(data),
        )

    async def async_start_backup(
        self, home_id: str, backup: dict[str, Any]
    ) -> BackupUpload:
        """Announce a backup; the answer has pre-signed URLs for its parts."""
        return BackupUpload.from_dict(
            await self._request(
                "POST",
                f"/homes/{home_id}/backups",
                {
                    "backup_id": backup["backup_id"],
                    "name": backup.get("name") or backup["backup_id"],
                    "date": backup.get("date"),
                    "size": backup["size"],
                    "metadata": backup,
                },
                route="/homes/{id}/backups",
            )
        )

    async def async_backup_part_urls(
        self, home_id: str, stored_id: str, numbers: list[int]
    ) -> tuple[dict[int, str], datetime | None]:
        """Fresh URLs for parts whose URLs expired, and when the new ones do."""
        data = await self._request(
            "POST",
            f"/homes/{home_id}/backups/{stored_id}/parts",
            {"numbers": numbers},
            route="/homes/{id}/backups/{backup}/parts",
        )
        expires = data.get("expires_at")
        return _part_urls(data), _parse_time(expires) if expires else None

    async def async_complete_backup(
        self, home_id: str, stored_id: str, etags: dict[int, str]
    ) -> StoredBackup:
        """Tell the service every part is stored; it checks the size."""
        return StoredBackup.from_dict(
            await self._request(
                "POST",
                f"/homes/{home_id}/backups/{stored_id}/complete",
                {
                    "parts": [
                        {"number": number, "etag": etag}
                        for number, etag in sorted(etags.items())
                    ]
                },
                route="/homes/{id}/backups/{backup}/complete",
            )
        )

    async def async_abort_backup(self, home_id: str, stored_id: str) -> None:
        """Give up on an upload; the stored parts are deleted."""
        try:
            await self._request(
                "POST",
                f"/homes/{home_id}/backups/{stored_id}/abort",
                {},
                route="/homes/{id}/backups/{backup}/abort",
            )
        except QuicHarcApiError as err:
            if err.status != 404:
                raise

    async def async_backup_download_url(self, stored_id: str) -> str:
        """A pre-signed URL to download a backup."""
        data = await self._request(
            "GET", f"/backups/{stored_id}/download", route="/backups/{id}/download"
        )
        return str(data["url"])

    async def async_delete_backup(self, stored_id: str) -> None:
        """Delete a backup; already gone counts as done."""
        try:
            await self._request(
                "DELETE", f"/backups/{stored_id}", route="/backups/{id}"
            )
        except QuicHarcApiError as err:
            if err.status != 404:
                raise
