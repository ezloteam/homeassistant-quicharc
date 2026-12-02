"""Options flow steps for sharing the home with other people.

The owner creates an invite, named for the person ("Anna"), and passes its
code on; the person enters it in the QuicHarc app. Members connect like the
owner, and each of their devices still waits for approval here. The code is
shown once and never logged or stored: the service returns it only when
the invite is created.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.util import dt as dt_util

from .api import (
    Invite,
    Member,
    QuicHarcApiError,
    QuicHarcAuthError,
    QuicHarcConnectionError,
)
from .schema import vol

if TYPE_CHECKING:
    from .runtime import QuicHarcRuntime

LABEL: Final = "label"
REMOVE: Final = "remove"
MAX_LABEL: Final = 64
_MEMBER: Final = "member:"
_INVITE: Final = "invite:"


def _when(value) -> str:
    return dt_util.as_local(value).strftime("%Y-%m-%d %H:%M")


def _error(err: Exception) -> str:
    """The form error for a failed sharing call."""
    if isinstance(err, QuicHarcAuthError):
        return "auth_failed"
    if isinstance(err, QuicHarcConnectionError):
        return "cannot_connect"
    if isinstance(err, QuicHarcApiError):
        if err.code in ("limit_exceeded", "sharing_unavailable"):
            return err.code
        if err.status == 400:
            return "invalid_label"
    return "unknown"


class SharingStepsMixin:
    """The "Share this home" and "Members and invites" options steps."""

    _invite: Invite | None = None
    _members: list[Member] | None = None
    _invites: list[Invite] | None = None

    def _runtime(self) -> QuicHarcRuntime | None:
        entry = self.config_entry  # type: ignore[attr-defined]
        if entry.state is not ConfigEntryState.LOADED:
            return None
        runtime = entry.runtime_data
        return runtime if runtime.home_id else None

    def _done(self) -> ConfigFlowResult:
        """Close the flow without changing the options."""
        return self.async_create_entry(  # type: ignore[attr-defined]
            data=dict(self.config_entry.options)  # type: ignore[attr-defined]
        )

    async def async_step_share(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask who the invite is for, then create it."""
        if (runtime := self._runtime()) is None:
            return self.async_abort(reason="not_loaded")  # type: ignore[attr-defined]
        errors: dict[str, str] = {}
        if user_input is not None:
            label = " ".join(str(user_input.get(LABEL, "")).split())
            if not 1 <= len(label) <= MAX_LABEL:
                errors[LABEL] = "invalid_label"
            else:
                with runtime.telemetry.span("sharing.invite") as span:
                    try:
                        self._invite = await runtime.api.async_create_invite(
                            runtime.home_id, label
                        )
                    except (QuicHarcApiError, QuicHarcConnectionError) as err:
                        span.record_exception(err)
                        errors["base"] = _error(err)
                if not errors:
                    return await self.async_step_invite()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="share",
            data_schema=vol.Schema({vol.Required(LABEL): TextSelector()}),
            errors=errors,
        )

    async def async_step_invite(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the new invite's code, once."""
        invite = self._invite
        if invite is None or user_input is not None:
            self._invite = None
            return self._done()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="invite",
            data_schema=vol.Schema({}),
            description_placeholders={
                "code": invite.code or "?",
                "label": invite.label,
                "expires": _when(invite.expires_at),
            },
        )

    async def async_step_members(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """List members and open invites; remove or withdraw the chosen ones."""
        if (runtime := self._runtime()) is None:
            return self.async_abort(reason="not_loaded")  # type: ignore[attr-defined]
        errors: dict[str, str] = {}
        if user_input is not None and self._members is not None:
            chosen = list(user_input.get(REMOVE) or [])
            if not chosen:
                return self._done()
            with runtime.telemetry.span(
                "sharing.remove", attributes={"quicharc.sharing.count": len(chosen)}
            ) as span:
                try:
                    for choice in chosen:
                        if choice.startswith(_MEMBER):
                            await runtime.api.async_remove_member(
                                runtime.home_id, choice.removeprefix(_MEMBER)
                            )
                        elif choice.startswith(_INVITE):
                            await runtime.api.async_withdraw_invite(
                                runtime.home_id, choice.removeprefix(_INVITE)
                            )
                except (QuicHarcApiError, QuicHarcConnectionError) as err:
                    span.record_exception(err)
                    errors["base"] = _error(err)
            await runtime.async_refresh_members()
            if not errors:
                return self._done()

        try:
            self._members, self._invites = await runtime.api.async_members(
                runtime.home_id
            )
        except (QuicHarcApiError, QuicHarcConnectionError) as err:
            if _error(err) == "sharing_unavailable":
                return self.async_abort(reason="sharing_unavailable")  # type: ignore[attr-defined]
            return self.async_abort(reason="cannot_connect")  # type: ignore[attr-defined]
        if not self._members and not self._invites:
            return self.async_abort(reason="no_members")  # type: ignore[attr-defined]
        options = [
            SelectOptionDict(
                value=f"{_MEMBER}{m.user_uuid}",
                label=f"{m.label} (member)",
            )
            for m in self._members
        ] + [
            SelectOptionDict(
                value=f"{_INVITE}{i.id}",
                label=f"{i.label} (invite, open until {_when(i.expires_at)})",
            )
            for i in self._invites or []
        ]
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="members",
            data_schema=vol.Schema(
                {
                    vol.Optional(REMOVE, default=[]): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "members": str(len(self._members)),
                "invites": str(len(self._invites or [])),
            },
        )
