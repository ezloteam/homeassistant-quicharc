"""The home's own domain (HARC-8): options flow steps and plain-words status.

The owner enters a name such as ha.example.com, creates the CNAME and TXT
records the service asks for at their DNS provider, and the service checks
them, gets a certificate and has the edges serve the name. Once it's
active, the Web access URL and Home Assistant's external URL move to it;
if it breaks, they fall back to <home>.quicharc.ezlo.com and a repair says
why.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import re
from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult
from homeassistant.helpers.selector import TextSelector
from homeassistant.util import dt as dt_util

from .api import (
    CustomDomain,
    DnsRecord,
    QuicHarcApiError,
    QuicHarcAuthError,
    QuicHarcConnectionError,
    SubscriptionRequired,
)
from .schema import vol

if TYPE_CHECKING:
    from .runtime import QuicHarcRuntime

CONF_DOMAIN: Final = "domain"
# How long "Check now" waits for the service to finish a check.
CHECK_WAIT: Final = 60.0
CHECK_POLL: Final = 5.0

_HOSTNAME: Final = re.compile(
    r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$"
)

STATE_TEXT: Final = {
    "pending_dns": "Waiting for the DNS records",
    "verifying": "Checking the DNS records",
    "issuing": "Getting a certificate",
    "active": "Active",
    "error": "Not working",
}

_REASONS: Final = {
    "cname_missing": "There's no CNAME record for {domain} yet. New DNS records "
    "can take a while to appear.",
    "cname_wrong": "The CNAME record for {domain} points somewhere else. It "
    "should point to {target}.",
    "txt_missing": "There's no TXT record at {txt} yet. New DNS records can take "
    "a while to appear.",
    "txt_wrong": "The TXT record at {txt} has a different value from the one "
    "shown here.",
    "caa_forbids": "A CAA record for {domain} doesn't allow Let's Encrypt to "
    "issue its certificate. Add letsencrypt.org to it, or remove it.",
    "issue_failed": "The certificate for {domain} couldn't be issued. QuicHarc "
    "tries again by itself.",
    "cname_lost": "The CNAME record for {domain} has disappeared, so QuicHarc "
    "stopped serving it. Put it back, pointing to {target}.",
    "not_entitled": "This Ezlo account has no Home Assistant remote access "
    "subscription.",
}


def normalize_domain(value: str) -> str | None:
    """Return the hostname the owner meant, or None if it isn't one.

    Accepts a pasted URL ("https://ha.example.com/") as well as a bare name.
    """
    text = value.strip().lower()
    text = re.sub(r"^[a-z]+://", "", text).split("/")[0].split(":")[0].rstrip(".")
    return text if _HOSTNAME.match(text) else None


def _record(domain: CustomDomain, kind: str) -> DnsRecord | None:
    return next((r for r in domain.records if r.type == kind), None)


def reason(domain: CustomDomain) -> str | None:
    """Why the domain isn't working, in plain words, or None."""
    if domain.error_code is None and domain.error_message is None:
        return None
    cname = _record(domain, "CNAME")
    txt = _record(domain, "TXT")
    template = _REASONS.get(domain.error_code or "")
    if template is None:
        return domain.error_message or f"Something is wrong with {domain.domain}."
    return template.format(
        domain=domain.domain,
        target=cname.value if cname else "the address shown in QuicHarc",
        txt=txt.name if txt else f"_quicharc.{domain.domain}",
    )


def records_text(domain: CustomDomain) -> str:
    """The records to create, as Markdown."""
    lines = []
    for record in domain.records:
        lines.append(
            f"**{record.type}** record\n- Name: `{record.name}`\n"
            f"- Value: `{record.value}`"
        )
    return "\n\n".join(lines) or "-"


def placeholders(domain: CustomDomain) -> dict[str, str]:
    """The options flow's and the repair's placeholders for a domain."""
    return {
        "domain": domain.domain,
        "state": STATE_TEXT.get(domain.state, domain.state),
        "reason": reason(domain) or "-",
        "records": records_text(domain),
        "url": domain.active_url or f"https://{domain.domain}",
    }


def _checked_since(domain: CustomDomain, moment: datetime) -> bool:
    """Whether the service checked the domain at or after moment."""
    return domain.checked_at is not None and domain.checked_at >= moment


def _error(err: Exception) -> str:
    """The form error for a failed domain call."""
    if isinstance(err, SubscriptionRequired):
        return "not_entitled"
    if isinstance(err, QuicHarcAuthError):
        return "auth_failed"
    if isinstance(err, QuicHarcConnectionError):
        return "cannot_connect"
    if isinstance(err, QuicHarcApiError) and err.code in (
        "invalid_domain",
        "domain_taken",
        "limit_exceeded",
    ):
        return f"domain_{err.code}" if err.code == "limit_exceeded" else err.code
    return "unknown"


class DomainStepsMixin:
    """The "Use your own domain" options steps."""

    _domain: CustomDomain | None = None
    _check_task: asyncio.Task | None = None

    def _domain_runtime(self) -> QuicHarcRuntime | None:
        entry = self.config_entry  # type: ignore[attr-defined]
        if entry.state is not ConfigEntryState.LOADED:
            return None
        runtime = entry.runtime_data
        return runtime if runtime.home_id else None

    def _domain_done(self) -> ConfigFlowResult:
        return self.async_create_entry(  # type: ignore[attr-defined]
            data=dict(self.config_entry.options)  # type: ignore[attr-defined]
        )

    async def async_step_domain(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the home's domain, or ask for one."""
        if (runtime := self._domain_runtime()) is None:
            return self.async_abort(reason="not_loaded")  # type: ignore[attr-defined]
        errors: dict[str, str] = {}
        if user_input is None:
            try:
                self._domain = await runtime.api.async_domain(runtime.home_id)
            except QuicHarcApiError, QuicHarcConnectionError:
                return self.async_abort(reason="cannot_connect")  # type: ignore[attr-defined]
            if self._domain is not None:
                await runtime.async_domain_changed(self._domain)
                return await self.async_step_domain_status()
        else:
            name = normalize_domain(str(user_input.get(CONF_DOMAIN, "")))
            if name is None:
                errors[CONF_DOMAIN] = "invalid_domain"
            else:
                with runtime.telemetry.span("domain.set") as span:
                    try:
                        self._domain = await runtime.api.async_set_domain(
                            runtime.home_id, name
                        )
                    except (QuicHarcApiError, QuicHarcConnectionError) as err:
                        span.record_exception(err)
                        errors["base"] = _error(err)
                if not errors:
                    await runtime.async_domain_changed(self._domain)
                    return await self.async_step_domain_status()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="domain",
            data_schema=vol.Schema({vol.Required(CONF_DOMAIN): TextSelector()}),
            errors=errors,
            description_placeholders={
                "hostname": runtime.home_config.hostname
                if runtime.home_config
                else "your QuicHarc address"
            },
        )

    async def async_step_domain_status(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the records to create and how far the setup got."""
        assert self._domain is not None
        step = "domain_active" if self._domain.state == "active" else "domain_status"
        return self.async_show_menu(  # type: ignore[attr-defined]
            step_id=step,
            menu_options=["domain_check", "domain_finish", "domain_remove"],
            description_placeholders=placeholders(self._domain),
        )

    async def async_step_domain_active(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The menu step for an active domain (its own description)."""
        return await self.async_step_domain_status(user_input)

    async def async_step_domain_check(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the service to check now, and wait a little for the answer."""
        if (runtime := self._domain_runtime()) is None:
            return self.async_abort(reason="not_loaded")  # type: ignore[attr-defined]
        if self._check_task is None:
            self._check_task = runtime.hass.async_create_task(
                self._async_check(runtime), "quicharc domain check"
            )
        if not self._check_task.done():
            return self.async_show_progress(  # type: ignore[attr-defined]
                step_id="domain_check",
                progress_action="domain_check",
                progress_task=self._check_task,
                description_placeholders={"domain": self._domain.domain}
                if self._domain
                else None,
            )
        task, self._check_task = self._check_task, None
        try:
            self._domain = task.result()
        except QuicHarcApiError, QuicHarcConnectionError:
            return self.async_show_progress_done(next_step_id="domain_check_failed")  # type: ignore[attr-defined]
        await runtime.async_domain_changed(self._domain)
        return self.async_show_progress_done(next_step_id="domain_status")  # type: ignore[attr-defined]

    async def _async_check(self, runtime: QuicHarcRuntime) -> CustomDomain | None:
        """Start a check, then poll until its result is in or CHECK_WAIT passes.

        The service checks in the background (202), so the first answer can
        still be the previous check's. Its result is in once checked_at is
        newer than the press (in the service's clock), or the state moved.
        """
        with runtime.telemetry.span("domain.check") as span:
            pressed = dt_util.utcnow() - timedelta(seconds=runtime.api.clock_skew or 0)
            try:
                domain = await runtime.api.async_check_domain(runtime.home_id)
                if domain is None:
                    return None
                before = (domain.state, domain.error_code)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + CHECK_WAIT
                while not _checked_since(domain, pressed) and loop.time() < deadline:
                    await asyncio.sleep(CHECK_POLL)
                    domain = await runtime.api.async_domain(runtime.home_id) or domain
                    if (domain.state, domain.error_code) != before:
                        break
            except (QuicHarcApiError, QuicHarcConnectionError) as err:
                span.record_exception(err)
                raise
            span.set_attribute("quicharc.domain.state", domain.state)
            return domain

    async def async_step_domain_check_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The check couldn't reach the service."""
        return self.async_abort(reason="cannot_connect")  # type: ignore[attr-defined]

    async def async_step_domain_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Close; the service keeps checking by itself."""
        return self._domain_done()

    async def async_step_domain_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm, then stop using the domain."""
        if (runtime := self._domain_runtime()) is None:
            return self.async_abort(reason="not_loaded")  # type: ignore[attr-defined]
        assert self._domain is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            with runtime.telemetry.span("domain.remove") as span:
                try:
                    await runtime.api.async_delete_domain(runtime.home_id)
                except (QuicHarcApiError, QuicHarcConnectionError) as err:
                    span.record_exception(err)
                    errors["base"] = _error(err)
            if not errors:
                await runtime.async_domain_changed(None)
                return self._domain_done()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="domain_remove",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={
                "domain": self._domain.domain,
                "hostname": runtime.home_config.hostname
                if runtime.home_config
                else "your QuicHarc address",
            },
        )
