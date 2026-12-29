"""Cloud services that reach this Home Assistant as QuicHarc service peers.

Each peer has a switch in Home Assistant, an enrollment for the home with the
quicharc service, and Home Assistant tokens minted on its request through the
agent (pairing.py). One exists today: integrations-homeassistant, "Ezlo
device sync". A peer may have its own Home Assistant user (PeerSpec.user_name),
created at its first token request; device sync's is "Ezlo device sync", not
an administrator.

The same rules hold for every peer (plugin 0.2.39):
- On: the owner's consent is saved first, at once, then the home is enrolled.
- Off only after the owner confirms in a repair: consent and tokens go first,
  then the enrollment is withdrawn; a pending-withdrawal marker finishes a
  withdrawal whose call didn't get through. Nothing else ever withdraws.
- A restart, reload, update, backup restore or lost connection never
  withdraws. Enrolled without consent here (an older backup restored): the
  peer gets no token ("not_allowed") and a repair asks the owner to Allow or
  Turn off.
- Withdrawn elsewhere: the peer's tokens go and the switch shows off.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from .api import QuicHarcApiError, QuicHarcConnectionError
from .const import CONF_HA_USER_ID, DOMAIN
from .issues import async_clear, async_raise

if TYPE_CHECKING:
    from .runtime import QuicHarcRuntime

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PeerSpec:
    """What differs between service peers."""

    peer_id: str
    # Prefix for this peer's repair issues and translation keys.
    key: str
    # How logs and repairs name it.
    label: str
    # Store keys: the owner's consent, and a confirmed off not yet done.
    allowed_key: str
    pending_key: str
    # Its own Home Assistant user, or None for the owner's user.
    user_name: str | None = None
    user_admin: bool = False

    @property
    def user_key(self) -> str:
        """Store key of the peer's own Home Assistant user id."""
        return f"{self.key}_user_id"

    @property
    def issue_off(self) -> str:
        """The repair confirming off."""
        return f"{self.key}_off"

    @property
    def issue_unconfirmed(self) -> str:
        """The repair for an enrollment not allowed here."""
        return f"{self.key}_unconfirmed"

    @property
    def issue_user_inactive(self) -> str:
        """The repair for a peer user the owner deactivated."""
        return f"{self.key}_user_inactive"


class PeerAccess:
    """One service peer's consent, enrollment and Home Assistant user."""

    def __init__(self, runtime: QuicHarcRuntime, spec: PeerSpec) -> None:
        """Initialize."""
        self._runtime = runtime
        self._hass = runtime.hass
        self.spec = spec
        # Whether the home is enrolled; None until the first refresh.
        self.enrolled: bool | None = None

    @property
    def allowed(self) -> bool:
        """Whether the owner turned it on in this Home Assistant."""
        return bool(self._runtime.data.get(self.spec.allowed_key))

    @property
    def withdraw_pending(self) -> bool:
        """Whether a confirmed off still has to be withdrawn."""
        return bool(self._runtime.data.get(self.spec.pending_key))

    @callback
    def withdraw_consent(self) -> None:
        """Forget the owner's consent."""
        if self._runtime.data.get(self.spec.allowed_key):
            self._runtime.data[self.spec.allowed_key] = False
            self._runtime.async_save()

    @staticmethod
    def enrolled_in(enrollments: list[dict[str, Any]], peer_id: str) -> bool:
        """Whether a list of enrollments has a current one for peer_id."""
        return any(
            e.get("service_peer_id") == peer_id and not e.get("withdrawn_at")
            for e in enrollments
        )

    async def async_refresh(self, enrollments: list[dict[str, Any]]) -> None:
        """Take in the home's enrollments; never withdraws without a confirmed off."""
        runtime = self._runtime
        spec = self.spec
        self.enrolled = self.enrolled_in(enrollments, spec.peer_id)
        if self.enrolled and self.withdraw_pending:
            # The owner confirmed off, and the DELETE didn't get through then.
            try:
                await runtime.api.async_withdraw_enrollment(
                    runtime.home_id, spec.peer_id
                )
            except (QuicHarcApiError, QuicHarcConnectionError) as err:
                _LOGGER.debug("Can't finish turning %s off: %s", spec.label, err)
                return
            runtime.data.pop(spec.pending_key, None)
            runtime.async_save()
            self.enrolled = False
            async_clear(self._hass, spec.issue_unconfirmed)
            return
        if not self.enrolled and runtime.data.pop(spec.pending_key, None):
            runtime.async_save()
        if self.enrolled and not self.allowed:
            # Enrolled, but not allowed here: most likely a restored backup
            # from before it was turned on, or lost storage. Withdrawing
            # would undo what the owner set up in Ezlo, so a restart or reload
            # never does; tokens are refused until the owner decides.
            if (
                ir.async_get(self._hass).async_get_issue(DOMAIN, spec.issue_unconfirmed)
                is None
            ):
                _LOGGER.warning(
                    "%s is on in Ezlo but not allowed in this Home Assistant; "
                    "Ezlo gets no access until you decide under Settings > Repairs",
                    spec.label,
                )
            # Its existing token goes too (the enrollment stays).
            runtime.pairing.async_remove_service_token(spec.peer_id)
            async_raise(
                self._hass,
                spec.issue_unconfirmed,
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=spec.issue_unconfirmed,
            )
            return
        async_clear(self._hass, spec.issue_unconfirmed)
        if not self.enrolled and (self.allowed or self.own_user_id):
            # Withdrawn elsewhere (the owner in an Ezlo app, or support): its
            # token and user go, the consent is cleared and the switch shows
            # off. Nothing is re-enrolled and no repair asks; turning it on
            # again happens here, in Home Assistant.
            _LOGGER.info("%s is no longer enrolled; removing its access", spec.label)
            await self._async_withdrawn_elsewhere()
        if self.enrolled and self.allowed and spec.user_name:
            self._retire_token_of_another_user()

    @callback
    def _retire_token_of_another_user(self) -> None:
        """Retire a token the peer holds for any user but its own.

        After the update that gives a peer its own user, its token is still
        the owner's. Retired, it's rejected at once, and the peer asks for a
        new one, minted for its own user; it has the old one until then.
        """
        token_id = self._runtime.data.get("service_tokens", {}).get(self.spec.peer_id)
        token = self._hass.auth.async_get_refresh_token(token_id) if token_id else None
        if token is None or token.user.id == self.own_user_id:
            return
        _LOGGER.info(
            "%s's Home Assistant token is for another user; retiring it so it asks "
            "for one for its own user",
            self.spec.label,
        )
        self._runtime.pairing.async_remove_service_token(self.spec.peer_id)

    @callback
    def async_revoked(self) -> None:
        """The quicharc service revoked the enrollment (withdrawn elsewhere)."""
        self.enrolled = False
        # The token and consent go now; the user and the save follow.
        self._runtime.pairing.async_remove_service_token(self.spec.peer_id)
        self.withdraw_consent()
        self._runtime.entry.async_create_background_task(
            self._hass,
            self._async_withdrawn_elsewhere(),
            f"quicharc {self.spec.key} revoked",
        )

    async def _async_withdrawn_elsewhere(self) -> None:
        """Take the peer's access away after a withdrawal outside Home Assistant."""
        self._runtime.pairing.async_remove_service_token(self.spec.peer_id)
        self.withdraw_consent()
        self._runtime.data.pop(self.spec.pending_key, None)
        await self.async_remove_user()
        await self._runtime.store.async_save(self._runtime.data)
        # A pending "confirm turning off" is moot now.
        async_clear(self._hass, self.spec.issue_off)
        async_clear(self._hass, self.spec.issue_unconfirmed)
        self._runtime.async_notify()

    async def async_token_allowed(self) -> bool | None:
        """Whether the peer may get a token now; None when it can't be told.

        Only with the owner's consent here and a current enrollment, read
        fresh from the quicharc service.
        """
        runtime = self._runtime
        if not self.allowed:
            return False
        if runtime.home_id is None:
            return None
        try:
            enrollments = await runtime.api.async_enrollments(runtime.home_id)
        except (QuicHarcApiError, QuicHarcConnectionError) as err:
            _LOGGER.debug("Can't check the %s enrollment: %s", self.spec.label, err)
            return None
        return self.enrolled_in(enrollments, self.spec.peer_id)

    @callback
    def async_request_off(self) -> None:
        """Ask the owner to confirm turning it off."""
        async_raise(
            self._hass,
            self.spec.issue_off,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=self.spec.issue_off,
        )

    async def async_set(self, enabled: bool) -> None:
        """Enroll the home with the peer, or withdraw it (after confirmation)."""
        runtime = self._runtime
        spec = self.spec
        assert runtime.home_id is not None
        with runtime.telemetry.span(
            f"{spec.key}.set",
            attributes={
                "quicharc.service_peer": spec.peer_id,
                "quicharc.service_peer.enabled": enabled,
                "quicharc.home_id": runtime.home_id,
            },
        ):
            if enabled:
                # Allowed before enrolling: the peer may ask for its token as
                # soon as it sees the enrollment. Written at once: a reload a
                # moment later must still know the owner allowed it.
                runtime.data[spec.allowed_key] = True
                runtime.data.pop(spec.pending_key, None)
                await runtime.store.async_save(runtime.data)
                try:
                    await runtime.api.async_enroll(runtime.home_id, spec.peer_id)
                except BaseException:
                    # Not enrolled: the consent goes, written at once too.
                    self.withdraw_consent()
                    await runtime.store.async_save(runtime.data)
                    raise
            else:
                self.withdraw_consent()
                runtime.pairing.async_remove_service_token(spec.peer_id)
                await self.async_remove_user()
                # Written at once: if the DELETE doesn't get through, the next
                # refresh finishes what the owner confirmed.
                runtime.data[spec.pending_key] = True
                await runtime.store.async_save(runtime.data)
                await runtime.api.async_withdraw_enrollment(
                    runtime.home_id, spec.peer_id
                )
                runtime.data.pop(spec.pending_key, None)
                runtime.async_save()
            self.enrolled = enabled
            async_clear(self._hass, spec.issue_off)
            async_clear(self._hass, spec.issue_unconfirmed)
            runtime.async_notify()

    # -- the peer's Home Assistant user ------------------------------------

    @property
    def own_user_id(self) -> str | None:
        """The peer's own Home Assistant user, if it has one."""
        return self._runtime.data.get(self.spec.user_key)

    async def async_token_user_id(self) -> str | None:
        """The user the peer's next token is for; None if it can't have one.

        For a peer with its own user: created when missing (first token, or
        an older auth store restored); a user the owner deactivated is left
        alone and a repair says so.
        """
        spec = self.spec
        if spec.user_name is None:
            return self._runtime.entry.data.get(CONF_HA_USER_ID)
        user_id = self.own_user_id
        user = await self._hass.auth.async_get_user(user_id) if user_id else None
        if user is not None and not user.is_active:
            async_raise(
                self._hass,
                spec.issue_user_inactive,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=spec.issue_user_inactive,
            )
            return None
        async_clear(self._hass, spec.issue_user_inactive)
        if user is None:
            user = await self._hass.auth.async_create_user(
                spec.user_name,
                group_ids=[GROUP_ID_ADMIN if spec.user_admin else GROUP_ID_USER],
                local_only=False,
            )
            self._runtime.data[spec.user_key] = user.id
            await self._runtime.store.async_save(self._runtime.data)
            _LOGGER.info("Created the Home Assistant user for %s", spec.label)
        return user.id

    async def async_remove_user(self) -> None:
        """Delete the peer's own user, which ends all its tokens."""
        user_id = self._runtime.data.pop(self.spec.user_key, None)
        if user_id and (user := await self._hass.auth.async_get_user(user_id)):
            await self._hass.auth.async_remove_user(user)
        async_clear(self._hass, self.spec.issue_user_inactive)

    def diagnostics(self) -> dict[str, Any]:
        """Return what diagnostics show; never a token."""
        token_id = self._runtime.data.get("service_tokens", {}).get(self.spec.peer_id)
        token = self._hass.auth.async_get_refresh_token(token_id) if token_id else None
        return {
            "allowed": self.allowed,
            "enrolled": self.enrolled,
            "withdraw_pending": self.withdraw_pending,
            "own_user": bool(self.own_user_id),
            "last_token_at": token.created_at.isoformat() if token else None,
        }
