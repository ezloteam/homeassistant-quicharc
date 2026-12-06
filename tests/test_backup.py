"""Ezlo cloud backups (HARC-6): the BackupAgent against the quicharc service."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.quicharc.backup import (
    AGENT_NAME,
    EzloCloudBackupAgent,
    async_get_backup_agents,
)
from custom_components.quicharc.const import DOMAIN
from custom_components.quicharc.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.components.backup import (
    AddonInfo,
    AgentBackup,
    BackupAgentError,
    BackupNotFound,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .harness import AiohttpClientMocker, AiohttpClientMockResponse
from .test_init import (  # noqa: F401  (fixtures)
    API,
    HOME_ID,
    OWNER,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

STORAGE = "https://objectstorage.example.com/p"
OLD_HOME = "0ldh0me0000000aa"
PART = 10
PAYLOAD = bytes(range(25))  # three parts: 10, 10, 5


def _agent_backup(backup_id: str = "abc123", protected: bool = True) -> AgentBackup:
    return AgentBackup(
        addons=[AddonInfo(name="Test", slug="test", version="1.0.0")],
        backup_id=backup_id,
        date="2026-12-06T17:00:00.000Z",
        database_included=True,
        extra_metadata={"instance_id": "x", "with_automatic_settings": True},
        folders=[],
        homeassistant_included=True,
        homeassistant_version="2026.10.3",
        name="Automatic backup 2026.10.3",
        protected=protected,
        size=len(PAYLOAD),
    )


def _stored(
    backup_id: str = "abc123",
    home_id: str = HOME_ID,
    state: str = "complete",
    stored_id: str | None = None,
) -> dict:
    return {
        "id": stored_id or f"s-{backup_id}-{home_id}",
        "backup_id": backup_id,
        "home_id": home_id,
        "home_name": "Home",
        "home_deleted": home_id != HOME_ID,
        "name": "Automatic backup 2026.10.3",
        "date": "2026-12-06T17:00:00.000Z",
        "size": len(PAYLOAD),
        "state": state,
        "protected": True,
        "ha_version": "2026.10.3",
        "metadata": _agent_backup(backup_id).as_dict(),
        "created_at": "2026-12-06T17:00:01Z",
        "completed_at": "2026-12-06T17:00:09Z",
    }


def _agent(hass: HomeAssistant, entry) -> EzloCloudBackupAgent:
    return EzloCloudBackupAgent(hass, entry)


def _open_stream_factory(payload: bytes = PAYLOAD):
    opened: list[int] = []

    async def open_stream():
        opened.append(1)

        async def gen():
            for i in range(0, len(payload), 7):
                yield payload[i : i + 7]

        return gen()

    return open_stream, opened


class _Storage:
    """Object storage: PUT parts (some may fail), GET a backup."""

    def __init__(self, mock: AiohttpClientMocker, fail: dict[int, int] | None = None):
        self.parts: dict[int, bytes] = {}
        self.lengths: dict[int, str] = {}
        self.fail = dict(fail or {})
        for number in (1, 2, 3):
            mock.put(f"{STORAGE}/part{number}", side_effect=self._put(number))

    def _put(self, number: int):
        async def put(method, url, data):
            body = b"".join([chunk async for chunk in data])
            if self.fail.get(number):
                self.fail[number] -= 1
                return AiohttpClientMockResponse(method, url, status=500)
            self.parts[number] = body
            return AiohttpClientMockResponse(
                method, url, status=200, headers={"ETag": f'"etag-{number}"'}
            )

        return put


def _mock_upload(mock: AiohttpClientMocker, stored_id: str = "s-new") -> None:
    mock.post(
        f"{API}/homes/{HOME_ID}/backups",
        status=201,
        json={
            "backup": _stored(state="uploading", stored_id=stored_id),
            "upload": {
                "part_size": PART,
                "parts": [
                    {"number": n, "url": f"{STORAGE}/part{n}"} for n in (1, 2, 3)
                ],
                "expires_at": "2099-01-01T00:00:00Z",
            },
        },
    )
    mock.post(
        f"{API}/homes/{HOME_ID}/backups/{stored_id}/complete",
        json=_stored(stored_id=stored_id),
    )
    mock.post(f"{API}/homes/{HOME_ID}/backups/{stored_id}/abort", status=204)


def _calls(mock: AiohttpClientMocker, method: str, suffix: str) -> list:
    return [
        c
        for c in mock.mock_calls
        if c[0].upper() == method and str(c[1]).split("?")[0].endswith(suffix)
    ]


async def test_one_agent_for_the_owner(hass: HomeAssistant, setup_entry) -> None:
    """Ezlo cloud, keyed by the owner so a fresh install keeps the location."""
    (agent,) = await async_get_backup_agents(hass)
    assert agent.name == AGENT_NAME == "Ezlo cloud"
    assert agent.agent_id == f"{DOMAIN}.{OWNER}"


async def test_list_includes_replaced_homes(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The owner's complete backups from every home, each id once."""
    mock_service.backups.extend(
        [
            _stored("abc123"),
            _stored("old456", home_id=OLD_HOME),
            _stored("abc123", home_id=OLD_HOME),  # the same backup, uploaded twice
            _stored("partial", state="uploading"),
        ]
    )
    agent = _agent(hass, setup_entry)
    backups = {b.backup_id: b for b in await agent.async_list_backups()}
    assert set(backups) == {"abc123", "old456"}
    assert backups["abc123"].protected is True
    assert backups["abc123"].size == len(PAYLOAD)
    assert backups["old456"].name == "Automatic backup 2026.10.3"
    assert (await agent.async_get_backup("old456")).backup_id == "old456"
    with pytest.raises(BackupNotFound):
        await agent.async_get_backup("partial")


async def test_unencrypted_backups_are_refused(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Nothing is sent; the error and a repair say how to turn encryption on."""
    open_stream, opened = _open_stream_factory()
    agent = _agent(hass, setup_entry)
    with pytest.raises(BackupAgentError) as err:
        await agent.async_upload_backup(
            open_stream=open_stream,
            backup=_agent_backup(protected=False),
            on_progress=lambda **kw: None,
        )
    assert err.value.translation_key == "backup_not_encrypted"
    assert not opened
    assert not _calls(mock_service, "POST", "/backups")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "backup_not_encrypted")
    assert issue is not None
    assert issue.translation_placeholders["name"] == "Automatic backup 2026.10.3"


async def test_upload_streams_each_part(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Parts go straight to storage with their length; the ETags complete it."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        "backup_not_encrypted",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="backup_not_encrypted",
        translation_placeholders={"name": "x"},
    )
    _mock_upload(mock_service)
    storage = _Storage(mock_service)
    progress: list[int] = []
    open_stream, opened = _open_stream_factory()

    await _agent(hass, setup_entry).async_upload_backup(
        open_stream=open_stream,
        backup=_agent_backup(),
        on_progress=lambda *, bytes_uploaded, **kw: progress.append(bytes_uploaded),
    )

    assert b"".join(storage.parts[n] for n in (1, 2, 3)) == PAYLOAD
    assert [len(storage.parts[n]) for n in (1, 2, 3)] == [10, 10, 5]
    puts = _calls(mock_service, "PUT", "/part3")
    assert puts[0][3]["Content-Length"] == "5"
    (start,) = _calls(mock_service, "POST", f"/homes/{HOME_ID}/backups")
    assert start[2]["backup_id"] == "abc123"
    assert start[2]["size"] == len(PAYLOAD)
    assert start[2]["metadata"]["protected"] is True
    (complete,) = _calls(mock_service, "POST", "/complete")
    assert complete[2] == {
        "parts": [{"number": n, "etag": f'"etag-{n}"'} for n in (1, 2, 3)]
    }
    assert progress == [10, 20, 25]
    assert len(opened) == 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, "backup_not_encrypted") is None


async def test_a_failed_part_is_retried_from_a_new_stream(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Storage refuses part 2 once: the stream reopens and skips to it."""
    _mock_upload(mock_service)
    storage = _Storage(mock_service, fail={2: 1})
    open_stream, opened = _open_stream_factory()
    with patch("custom_components.quicharc.backup.PART_RETRY_DELAY", 0):
        await _agent(hass, setup_entry).async_upload_backup(
            open_stream=open_stream,
            backup=_agent_backup(),
            on_progress=lambda **kw: None,
        )
    assert b"".join(storage.parts[n] for n in (1, 2, 3)) == PAYLOAD
    assert len(opened) == 2
    assert _calls(mock_service, "POST", "/complete")


async def test_an_upload_that_keeps_failing_is_aborted(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """After three tries the upload is aborted, so no half backup stays."""
    _mock_upload(mock_service)
    _Storage(mock_service, fail={1: 9})
    open_stream, _ = _open_stream_factory()
    with (
        patch("custom_components.quicharc.backup.PART_RETRY_DELAY", 0),
        pytest.raises(BackupAgentError),
    ):
        await _agent(hass, setup_entry).async_upload_backup(
            open_stream=open_stream,
            backup=_agent_backup(),
            on_progress=lambda **kw: None,
        )
    assert _calls(mock_service, "POST", "/abort")
    assert not _calls(mock_service, "POST", "/complete")


@pytest.mark.parametrize(
    ("status", "code", "key"),
    [
        (400, "unencrypted", "backup_not_encrypted"),
        (413, "too_large", "backup_too_large"),
        (403, "not_entitled", "backup_not_entitled"),
        (409, "limit_exceeded", "backup_busy"),
    ],
)
async def test_service_refusals_are_explained(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    status: int,
    code: str,
    key: str,
) -> None:
    """The service's reasons show in the backup UI in plain words."""
    mock_service.post(
        f"{API}/homes/{HOME_ID}/backups", status=status, json={"error": code}
    )
    open_stream, _ = _open_stream_factory()
    with pytest.raises(BackupAgentError) as err:
        await _agent(hass, setup_entry).async_upload_backup(
            open_stream=open_stream,
            backup=_agent_backup(),
            on_progress=lambda **kw: None,
        )
    assert err.value.translation_key == key


async def test_an_already_stored_backup_isnt_sent_again(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """409 conflict: that backup is already complete in Ezlo cloud."""
    mock_service.post(
        f"{API}/homes/{HOME_ID}/backups", status=409, json={"error": "conflict"}
    )
    open_stream, opened = _open_stream_factory()
    await _agent(hass, setup_entry).async_upload_backup(
        open_stream=open_stream, backup=_agent_backup(), on_progress=lambda **kw: None
    )
    assert not opened


async def test_download_and_delete(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """A replaced home's backup downloads from its URL and deletes by its id."""
    mock_service.backups.append(_stored("old456", home_id=OLD_HOME, stored_id="s-old"))
    mock_service.get(
        f"{API}/backups/s-old/download",
        json={"url": f"{STORAGE}/s-old", "expires_at": "2099-01-01T00:00:00Z"},
    )
    mock_service.get(f"{STORAGE}/s-old", content=PAYLOAD)
    mock_service.delete(f"{API}/backups/s-old", status=204)
    agent = _agent(hass, setup_entry)

    stream = await agent.async_download_backup("old456")
    data = b"".join([chunk async for chunk in stream])
    assert data == PAYLOAD

    await agent.async_delete_backup("old456")
    assert _calls(mock_service, "DELETE", "/backups/s-old")
    mock_service.backups.clear()
    with pytest.raises(BackupNotFound):
        await agent.async_delete_backup("old456")


async def test_diagnostics_show_usage_against_the_cap(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """How much of the 50 GB this home uses; kept for 90 days."""
    mock_service.backups.append(_stored("abc123"))
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    backups = diagnostics["backups"]
    assert backups["count"] == 1
    assert backups["max_age_days"] == 90
    assert backups["retention"] == (
        "Backups are kept for 90 days. Your most recent backup is always kept."
    )
    assert backups["max_bytes"] == 53687091200
    assert backups["used"] == "1 backup, 0.00 of 50 GB"


async def test_home_assistant_lists_ezlo_cloud(
    hass: HomeAssistant, setup_entry, hass_ws_client
) -> None:
    """The backup integration offers Ezlo cloud as a location."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "backup", {})
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "backup/agents/info"})
    response = await client.receive_json()
    assert response["success"]
    agents = {a["agent_id"]: a["name"] for a in response["result"]["agents"]}
    assert agents[f"{DOMAIN}.{OWNER}"] == "Ezlo cloud"


async def test_missing_parts_are_sent_again(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """409 upload_incomplete on complete: resend the listed parts, complete again."""
    answers = [
        AiohttpClientMockResponse(
            "post",
            None,
            status=409,
            json={"error": "upload_incomplete", "missing_parts": "[2]"},
        ),
        AiohttpClientMockResponse("post", None, json=_stored(stored_id="s-new")),
    ]

    async def complete(method, url, data):
        return answers.pop(0)

    storage = _Storage(mock_service)
    mock_service.post(
        f"{API}/homes/{HOME_ID}/backups",
        status=201,
        json={
            "backup": _stored(state="uploading", stored_id="s-new"),
            "upload": {
                "part_size": PART,
                "parts": [
                    {"number": n, "url": f"{STORAGE}/part{n}"} for n in (1, 2, 3)
                ],
                "expires_at": "2099-01-01T00:00:00Z",
            },
        },
    )
    mock_service.post(
        f"{API}/homes/{HOME_ID}/backups/s-new/complete", side_effect=complete
    )
    mock_service.post(
        f"{API}/homes/{HOME_ID}/backups/s-new/parts",
        json={
            "part_size": PART,
            "parts": [{"number": 2, "url": f"{STORAGE}/part2"}],
            "expires_at": "2099-01-01T00:00:00Z",
        },
    )
    open_stream, opened = _open_stream_factory()

    await _agent(hass, setup_entry).async_upload_backup(
        open_stream=open_stream, backup=_agent_backup(), on_progress=lambda **kw: None
    )

    assert len(_calls(mock_service, "PUT", "/part2")) == 2
    assert storage.parts[2] == PAYLOAD[10:20]
    assert len(_calls(mock_service, "POST", "/complete")) == 2
    (parts,) = _calls(mock_service, "POST", "/parts")
    assert parts[2] == {"numbers": [2]}
    assert len(opened) == 2


@pytest.mark.parametrize(
    ("status", "code", "key"),
    [
        (422, "size_mismatch", "backup_size_mismatch"),
    ],
)
async def test_a_dropped_upload_is_explained(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    status: int,
    code: str,
    key: str,
) -> None:
    """422 size_mismatch on complete: say so, and abort."""
    mock_service.post(
        f"{API}/homes/{HOME_ID}/backups/s-new/complete",
        status=status,
        json={"error": code},
    )
    _mock_upload(mock_service)
    _Storage(mock_service)
    open_stream, _ = _open_stream_factory()
    with pytest.raises(BackupAgentError) as err:
        await _agent(hass, setup_entry).async_upload_backup(
            open_stream=open_stream,
            backup=_agent_backup(),
            on_progress=lambda **kw: None,
        )
    assert err.value.translation_key == key
    assert _calls(mock_service, "POST", "/abort")


async def test_listed_before_the_home_is_registered(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """A fresh install lists the owner's backups before its own home exists.

    Field-tested 2026-12-06: the home registers in the background after the
    entry loads, so an agent that needed a home id never appeared until a
    restart, and a new install couldn't restore.
    """
    mock_service.backups.append(_stored("old456", home_id=OLD_HOME))
    data = {k: v for k, v in setup_entry.data.items() if k != "home_id"}
    hass.config_entries.async_update_entry(setup_entry, data=data)
    assert setup_entry.runtime_data.home_id is None

    (agent,) = await async_get_backup_agents(hass)
    assert [b.backup_id for b in await agent.async_list_backups()] == ["old456"]
    open_stream, _ = _open_stream_factory()
    with pytest.raises(BackupAgentError) as err:
        await agent.async_upload_backup(
            open_stream=open_stream,
            backup=_agent_backup(),
            on_progress=lambda **kw: None,
        )
    assert err.value.translation_key == "backup_no_home"
