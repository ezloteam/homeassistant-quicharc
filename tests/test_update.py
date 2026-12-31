"""QuicHarc updates itself: the swap, rollback, partial failures, who else
updates it, and the update entity with automatic updates."""

from __future__ import annotations

from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tarfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.quicharc import update as update_platform, updater
from custom_components.quicharc.const import (
    CONF_AUTO_UPDATE,
    DOMAIN,
    ISSUE_UPDATE_RESTART,
    VERSION,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .harness import AiohttpClientMocker, async_fire_time_changed, async_mock_service
from .test_init import (  # noqa: F401  (fixtures)
    _data_dir,
    _wait_for,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

NEW = "9.9.9"
ENTITY = "update.quicharc"


def _archive(
    version: str = NEW,
    *,
    files: dict[str, bytes] | None = None,
    min_ha: str | None = "2026.4.0",
    extra: list[tarfile.TarInfo] | None = None,
) -> bytes:
    """A release archive shaped like GitHub's (one top folder)."""
    top = f"homeassistant-quicharc-{version}"
    content = {
        "custom_components/quicharc/__init__.py": b'"""QuicHarc."""\n',
        "custom_components/quicharc/manifest.json": json.dumps(
            {"domain": "quicharc", "version": version}
        ).encode(),
        "custom_components/quicharc/brand/icon.png": b"\x89PNG",
        "README.md": b"readme",
        **(
            {"hacs.json": json.dumps({"homeassistant": min_ha}).encode()}
            if min_ha
            else {}
        ),
        **(files or {}),
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in content.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info in extra or []:
            info.name = f"{top}/{info.name}"
            tar.addfile(info)
    return buffer.getvalue()


def _installed(folder: Path, version: str = "0.2.43") -> Path:
    live = folder / "quicharc"
    (live / "brand").mkdir(parents=True)
    (live / "__init__.py").write_text('"""old"""\n')
    (live / "manifest.json").write_text(
        json.dumps({"domain": "quicharc", "version": version})
    )
    (live / "brand" / "icon.png").write_bytes(b"old")
    return live


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


# The swap and rollback


def test_an_update_is_swapped_in_and_the_old_one_kept(tmp_path: Path) -> None:
    live = _installed(tmp_path)
    old = _snapshot(live)

    release = updater.stage(_archive(), NEW, tmp_path)
    assert release == updater.Release(version=NEW, min_homeassistant="2026.4.0")
    assert _snapshot(live) == old  # untouched until the swap
    updater.swap_in(tmp_path)

    assert updater.installed_on_disk(tmp_path) == NEW
    assert (live / "brand" / "icon.png").read_bytes() == b"\x89PNG"
    assert _snapshot(tmp_path / updater.PREVIOUS) == old
    assert not (tmp_path / updater.STAGING).exists()
    # Only the component: nothing else from the repository.
    assert not (live / "README.md").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "quicharc",
        "quicharc.previous",
    ]


def test_a_second_update_replaces_the_previous(tmp_path: Path) -> None:
    _installed(tmp_path)
    updater.stage(_archive("9.9.8"), "9.9.8", tmp_path)
    updater.swap_in(tmp_path)
    updater.stage(_archive(NEW), NEW, tmp_path)
    updater.swap_in(tmp_path)
    assert updater.installed_on_disk(tmp_path) == NEW
    assert (
        json.loads((tmp_path / updater.PREVIOUS / "manifest.json").read_text())[
            "version"
        ]
        == "9.9.8"
    )


def test_roll_back_puts_the_previous_version_back(tmp_path: Path) -> None:
    live = _installed(tmp_path)
    old = _snapshot(live)
    updater.stage(_archive(), NEW, tmp_path)
    updater.swap_in(tmp_path)
    new = _snapshot(live)

    assert updater.roll_back(tmp_path) == "0.2.43"
    assert _snapshot(live) == old
    # The update is kept in turn, so the rollback can be undone.
    assert _snapshot(tmp_path / updater.PREVIOUS) == new


def test_roll_back_without_a_previous_version_changes_nothing(tmp_path: Path) -> None:
    live = _installed(tmp_path)
    old = _snapshot(live)
    with pytest.raises(updater.UpdateError):
        updater.roll_back(tmp_path)
    assert _snapshot(live) == old


@pytest.mark.parametrize("exchange", [True, False], ids=["atomic", "two_renames"])
def test_the_swap_works_with_and_without_an_atomic_exchange(
    tmp_path: Path, exchange: bool
) -> None:
    live = _installed(tmp_path)
    old = _snapshot(live)
    updater.stage(_archive(), NEW, tmp_path)
    with patch.object(updater, "_exchange", wraps=updater._exchange) as spy:
        if not exchange:
            spy.side_effect = lambda a, b: False
        updater.swap_in(tmp_path)
    assert updater.installed_on_disk(tmp_path) == NEW
    assert _snapshot(tmp_path / updater.PREVIOUS) == old


def test_the_atomic_exchange_is_used_on_linux(tmp_path: Path) -> None:
    """In the test containers (Linux), the swap is one renameat2 exchange."""
    if os.uname().sysname != "Linux":
        pytest.skip("Linux only")
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "x").write_text("a")
    (b / "x").write_text("b")
    assert updater._exchange(a, b) is True
    assert (a / "x").read_text() == "b"
    assert (b / "x").read_text() == "a"


def test_a_failed_rename_puts_the_live_folder_back(tmp_path: Path) -> None:
    """Without an atomic exchange, a failure between the renames is undone."""
    live = _installed(tmp_path)
    old = _snapshot(live)
    updater.stage(_archive(), NEW, tmp_path)
    real_rename = os.rename
    calls = []

    def failing_rename(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        if Path(src).name == updater.STAGING and Path(dst).name == "quicharc":
            raise OSError("disk went away")
        return real_rename(src, dst)

    with (
        patch.object(updater, "_exchange", return_value=False),
        patch.object(updater.os, "rename", failing_rename),
        pytest.raises(OSError),
    ):
        updater.swap_in(tmp_path)
    assert _snapshot(live) == old
    assert updater.installed_on_disk(tmp_path) == "0.2.43"


# Partial or bad downloads never touch the live folder


def _bad(**kwargs) -> bytes:
    return _archive(**kwargs)


def _link(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = "/etc/passwd"
    return info


@pytest.mark.parametrize(
    ("archive", "message"),
    [
        (_archive()[:200], "complete release archive"),
        (b"not a tarball", "complete release archive"),
        (_archive(version="9.9.8"), "its tag 9.9.9"),
        (
            _archive(files={"custom_components/quicharc/broken.py": b"def (:\n"}),
            "doesn't compile",
        ),
        (
            _archive(extra=[_link("custom_components/quicharc/evil.py")]),
            "links aren't allowed",
        ),
        (
            _archive(files={"custom_components/quicharc/../../escape.py": b"x = 1\n"}),
            "unexpected path",
        ),
        (
            _archive(
                files={
                    "custom_components/quicharc/manifest.json": json.dumps(
                        {"domain": "other", "version": NEW}
                    ).encode()
                }
            ),
            "isn't QuicHarc",
        ),
    ],
    ids=[
        "cut_off",
        "garbage",
        "wrong_version",
        "syntax_error",
        "symlink",
        "traversal",
        "wrong_domain",
    ],
)
def test_a_bad_release_changes_nothing(
    tmp_path: Path, archive: bytes, message: str
) -> None:
    live = _installed(tmp_path)
    old = _snapshot(live)
    with pytest.raises(updater.UpdateError, match=message):
        updater.stage(archive, NEW, tmp_path)
    assert _snapshot(live) == old
    assert sorted(p.name for p in tmp_path.iterdir()) == ["quicharc"]
    assert not (tmp_path.parent / "escape.py").exists()


def test_an_interrupted_stage_leaves_no_half_written_update(tmp_path: Path) -> None:
    """A failure while files are written: the staging folder goes, live stays."""
    live = _installed(tmp_path)
    old = _snapshot(live)
    with (
        patch.object(updater, "_sync_tree", side_effect=OSError("no space left")),
        pytest.raises(OSError),
    ):
        updater.stage(_archive(), NEW, tmp_path)
    assert _snapshot(live) == old
    assert not (tmp_path / updater.STAGING).exists()
    with pytest.raises(updater.UpdateError, match="nothing staged"):
        updater.swap_in(tmp_path)


def test_a_leftover_staging_folder_is_cleaned(tmp_path: Path) -> None:
    _installed(tmp_path)
    (tmp_path / updater.STAGING).mkdir()
    (tmp_path / updater.STAGING / "half.py").write_text("x")
    updater.clean_staging(tmp_path)
    assert not (tmp_path / updater.STAGING).exists()


# Who else updates QuicHarc


def _storage(config: Path, name: str, full_name: str, installed: bool) -> None:
    (config / ".storage").mkdir(exist_ok=True)
    (config / ".storage" / name).write_text(
        json.dumps(
            {
                "version": 1,
                "data": {
                    "123": {"full_name": full_name, "installed": installed},
                    "456": {"full_name": "someone/else", "installed": True},
                },
            }
        )
    )


@pytest.mark.parametrize(
    ("name", "full_name", "installed", "expected"),
    [
        ("hacs.repositories", "ezloteam/homeassistant-quicharc", True, "hacs"),
        ("hacs.repositories", "EzloTeam/HomeAssistant-QuicHarc", True, "hacs"),
        ("hacs.repositories", "ezloteam/homeassistant-quicharc", False, None),
        (
            "marketplace.repositories",
            "ezloteam/homeassistant-quicharc",
            True,
            "marketplace",
        ),
        ("marketplace.repositories", "ezloteam/homeassistant-quicharc", False, None),
        ("hacs.repositories", "someone/homeassistant-quicharc", True, None),
    ],
)
def test_who_else_manages_quicharc(
    tmp_path: Path, name: str, full_name: str, installed: bool, expected: str | None
) -> None:
    _storage(tmp_path, name, full_name, installed)
    component = _installed(tmp_path / "custom_components")
    assert updater.managed_elsewhere(tmp_path, component) == expected


def test_a_git_checkout_manages_itself_but_a_config_in_git_doesnt(
    tmp_path: Path,
) -> None:
    component = _installed(tmp_path / "custom_components")
    (tmp_path / ".git").mkdir()  # the owner keeps their config in git
    assert updater.managed_elsewhere(tmp_path, component) is None
    (component / ".git").mkdir()  # a developer's checkout of QuicHarc
    assert updater.managed_elsewhere(tmp_path, component) == "git"


def test_unreadable_storage_means_nobody_else(tmp_path: Path) -> None:
    (tmp_path / ".storage").mkdir()
    (tmp_path / ".storage" / "hacs.repositories").write_text("{not json")
    component = _installed(tmp_path / "custom_components")
    assert updater.managed_elsewhere(tmp_path, component) is None


# Versions and the quiet window


def test_versions() -> None:
    assert (
        updater.version_from_location(
            "https://github.com/ezloteam/homeassistant-quicharc/releases/tag/v0.2.44"
        )
        == "0.2.44"
    )
    assert (
        updater.version_from_location(
            "https://github.com/ezloteam/homeassistant-quicharc/releases"
        )
        is None
    )
    assert updater.version_from_location(None) is None
    assert updater.is_newer("0.2.10", "0.2.9")
    assert not updater.is_newer("0.2.43", "0.2.43")
    assert not updater.is_newer("0.2.42", "0.2.43")


TZ = ZoneInfo("Europe/Bucharest")


@pytest.mark.parametrize(
    ("now", "earliest", "latest"),
    [
        (
            datetime(2027, 1, 5, 21, 0, tzinfo=TZ),
            datetime(2027, 1, 6, 3, 0, tzinfo=TZ),
            datetime(2027, 1, 6, 5, 0, tzinfo=TZ),
        ),
        (
            datetime(2027, 1, 6, 1, 0, tzinfo=TZ),
            datetime(2027, 1, 6, 3, 0, tzinfo=TZ),
            datetime(2027, 1, 6, 5, 0, tzinfo=TZ),
        ),
        (
            datetime(2027, 1, 6, 3, 30, tzinfo=TZ),
            datetime(2027, 1, 6, 3, 30, tzinfo=TZ),
            datetime(2027, 1, 6, 5, 0, tzinfo=TZ),
        ),
        (
            datetime(2027, 1, 6, 5, 0, tzinfo=TZ),
            datetime(2027, 1, 7, 3, 0, tzinfo=TZ),
            datetime(2027, 1, 7, 5, 0, tzinfo=TZ),
        ),
        (
            datetime(2027, 1, 6, 12, 0, tzinfo=TZ),
            datetime(2027, 1, 7, 3, 0, tzinfo=TZ),
            datetime(2027, 1, 7, 5, 0, tzinfo=TZ),
        ),
    ],
    ids=["evening", "after_midnight", "inside_window", "window_just_ended", "midday"],
)
def test_the_quiet_window(now: datetime, earliest: datetime, latest: datetime) -> None:
    for fraction in (0.0, 0.5, 0.999):
        when = update_platform.next_quiet_time(now, fraction)
        assert earliest <= when <= latest
        assert when >= now


# The update entity


def _components(hass: HomeAssistant) -> Path:
    return update_platform.custom_components_dir(hass)


def _latest(mock: AiohttpClientMocker, version: str) -> None:
    """Answer the latest-release check with version, replacing the default."""
    mock._mocks = [m for m in mock._mocks if str(m.url) != updater.LATEST_URL]
    mock.get(
        updater.LATEST_URL,
        status=302,
        headers={"Location": updater.RELEASE_URL.format(version=version)},
    )


def _tarball(mock: AiohttpClientMocker, version: str, archive: bytes) -> None:
    mock.get(updater.TARBALL_URL.format(version=version), content=archive)


async def _refresh(hass: HomeAssistant) -> None:
    """Run the entity's update check now (what its 6-hour poll does)."""
    entity = hass.data["entity_components"]["update"].get_entity(ENTITY)
    await entity.async_update_ha_state(force_refresh=True)
    await hass.async_block_till_done()


async def test_the_entity_offers_a_newer_release(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.attributes["installed_version"] == VERSION
    assert state.state == "off"

    _latest(mock_service, NEW)
    await _refresh(hass)
    state = hass.states.get(ENTITY)
    assert state.state == "on"
    assert state.attributes["latest_version"] == NEW
    assert state.attributes["release_url"].endswith(f"/releases/tag/v{NEW}")
    assert state.attributes["title"] == "QuicHarc"


async def test_installing_swaps_and_asks_for_a_restart(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    components = _components(hass)
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    await _refresh(hass)
    restarts = async_mock_service(hass, "homeassistant", "restart")

    await hass.services.async_call(
        "update", "install", {"entity_id": ENTITY}, blocking=True
    )
    assert updater.installed_on_disk(components) == NEW
    assert (components / updater.PREVIOUS / "manifest.json").exists()
    state = hass.states.get(ENTITY)
    assert state.attributes["installed_version"] == NEW
    assert state.state == "off"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UPDATE_RESTART)
    assert issue is not None
    assert issue.translation_placeholders == {"version": NEW}
    assert not restarts  # a manual install asks; it doesn't restart


async def test_a_failed_download_changes_nothing(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    components = _components(hass)
    old = _snapshot(components)
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive()[:300])
    await _refresh(hass)
    with pytest.raises(HomeAssistantError, match="wasn't installed"):
        await hass.services.async_call(
            "update", "install", {"entity_id": ENTITY}, blocking=True
        )
    assert _snapshot(components) == old
    assert hass.states.get(ENTITY).attributes["installed_version"] == VERSION
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_UPDATE_RESTART) is None


async def test_a_release_for_a_newer_home_assistant_is_refused(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    components = _components(hass)
    old = _snapshot(components)
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive(min_ha="2099.1.0"))
    await _refresh(hass)
    with pytest.raises(HomeAssistantError, match=r"needs Home Assistant 2099\.1\.0"):
        await hass.services.async_call(
            "update", "install", {"entity_id": ENTITY}, blocking=True
        )
    assert _snapshot(components) == old


async def test_never_a_downgrade(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    components = _components(hass)
    old = _snapshot(components)
    _latest(mock_service, "0.0.1")
    _tarball(mock_service, "0.0.1", _archive("0.0.1"))
    await _refresh(hass)
    assert hass.states.get(ENTITY).state == "off"
    # Not through the service (nothing newer, no specific versions) ...
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "update", "install", {"entity_id": ENTITY}, blocking=True
        )
    # ... nor the entity itself.
    entity = hass.data["entity_components"]["update"].get_entity(ENTITY)
    with pytest.raises(HomeAssistantError, match="isn't newer"):
        await entity.async_install("0.0.1", False)
    assert _snapshot(components) == old


@pytest.mark.parametrize("entry_options", [{CONF_AUTO_UPDATE: True}])
async def test_automatic_updates_restart_in_the_quiet_window(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    components = _components(hass)
    restarts = async_mock_service(hass, "homeassistant", "restart")
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    # 04:00 tomorrow in Home Assistant's own time zone.
    when = (dt_util.now() + timedelta(days=1)).replace(
        hour=4, minute=0, second=0, microsecond=0
    )
    with (
        patch.object(update_platform, "next_quiet_time", return_value=when) as quiet,
        patch.object(update_platform.persistent_notification, "async_create") as notify,
    ):
        await _refresh(hass)
        assert quiet.called
        assert updater.installed_on_disk(components) == NEW
        assert not restarts  # not now: in the window
        assert "restarts at 04:00" in notify.call_args.args[1]

        async_fire_time_changed(hass, when + timedelta(seconds=1))
        await hass.async_block_till_done()
        await _wait_for(lambda: restarts)
        assert "is restarting" in notify.call_args.args[1]


@pytest.mark.parametrize("entry_options", [{CONF_AUTO_UPDATE: True}])
async def test_automatic_updates_restart_at_once_when_refused(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    runtime = setup_entry.runtime_data
    restarts = async_mock_service(hass, "homeassistant", "restart")
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    runtime.grant_status = "update_required"
    with patch.object(
        update_platform.persistent_notification, "async_create"
    ) as notify:
        await _refresh(hass)
        await _wait_for(lambda: restarts)
    assert "no longer accepted" in notify.call_args.args[1]


@pytest.mark.parametrize("entry_options", [{CONF_AUTO_UPDATE: True}])
async def test_refused_while_waiting_for_the_window_restarts_at_once(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    runtime = setup_entry.runtime_data
    restarts = async_mock_service(hass, "homeassistant", "restart")
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    await _refresh(hass)
    assert not restarts
    runtime.grant_status = "update_required"
    runtime.async_notify()
    await _wait_for(lambda: restarts)


async def test_without_automatic_updates_nothing_is_installed(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    components = _components(hass)
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    await _refresh(hass)
    assert updater.installed_on_disk(components) == VERSION
    assert hass.states.get(ENTITY).state == "on"


async def test_the_roll_back_service(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    components = _components(hass)
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    await _refresh(hass)
    await hass.services.async_call(
        "update", "install", {"entity_id": ENTITY}, blocking=True
    )
    answer = await hass.services.async_call(
        DOMAIN, "roll_back_update", {}, blocking=True, return_response=True
    )
    assert answer == {"version": VERSION}
    assert updater.installed_on_disk(components) == VERSION


@pytest.fixture
def managed_by(tmp_path: Path, request) -> str:
    """Another updater's record of QuicHarc, written before setup."""
    _storage(tmp_path, f"{request.param}.repositories", updater.REPOSITORY, True)
    return request.param


@pytest.mark.parametrize("managed_by", ["hacs", "marketplace"], indirect=True)
async def test_no_update_entity_when_something_else_updates_quicharc(
    hass: HomeAssistant, managed_by: str, setup_entry
) -> None:
    assert setup_entry.runtime_data is not None
    assert hass.states.get(ENTITY) is None


def test_the_grant_carries_a_scheduled_minimum_agent() -> None:
    from custom_components.quicharc.api import HomeGrant

    from .test_init import _grant

    grant = _grant()
    assert HomeGrant.from_dict(grant).agent_minimum_version is None
    grant["agent_update"] = {
        "recommended_version": "0.4.7",
        "minimum_version": "0.4.7",
        "enforced_at": "2027-01-05T00:00:00Z",
    }
    parsed = HomeGrant.from_dict(grant)
    assert parsed.recommended_agent_version == "0.4.7"
    assert parsed.agent_minimum_version == "0.4.7"
    assert parsed.agent_minimum_enforced_at == datetime(
        2027, 1, 5, tzinfo=ZoneInfo("UTC")
    )
    # Only a recommendation: nothing scheduled.
    grant["agent_update"] = {"recommended_version": "0.4.7"}
    parsed = HomeGrant.from_dict(grant)
    assert parsed.agent_minimum_version is None
    assert parsed.agent_minimum_enforced_at is None


def _schedule_minimum(runtime, enforced_in: timedelta) -> datetime:
    from dataclasses import replace

    from homeassistant.util import dt as dt_util

    enforced_at = dt_util.utcnow() + enforced_in
    runtime.home_config = replace(
        runtime.home_config,
        agent_minimum_version="0.4.7",
        agent_minimum_enforced_at=enforced_at,
    )
    return enforced_at


@pytest.mark.parametrize("entry_options", [{CONF_AUTO_UPDATE: True}])
async def test_a_minimum_enforced_within_a_day_restarts_at_once(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    restarts = async_mock_service(hass, "homeassistant", "restart")
    _schedule_minimum(setup_entry.runtime_data, timedelta(hours=20))
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    with patch.object(
        update_platform.persistent_notification, "async_create"
    ) as notify:
        await _refresh(hass)
        await _wait_for(lambda: restarts)
    assert "stops being accepted at" in notify.call_args.args[1]


@pytest.mark.parametrize("entry_options", [{CONF_AUTO_UPDATE: True}])
async def test_the_restart_never_waits_past_a_scheduled_minimum(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    from homeassistant.util import dt as dt_util

    restarts = async_mock_service(hass, "homeassistant", "restart")
    enforced_at = _schedule_minimum(setup_entry.runtime_data, timedelta(hours=30))
    _latest(mock_service, NEW)
    _tarball(mock_service, NEW, _archive())
    window = enforced_at + timedelta(hours=2)  # the quiet window comes too late
    with (
        patch.object(update_platform, "next_quiet_time", return_value=window),
        patch.object(update_platform.persistent_notification, "async_create") as notify,
    ):
        await _refresh(hass)
        assert not restarts
        expected = dt_util.as_local(enforced_at - update_platform.ENFORCED_MARGIN)
        assert f"restarts at {expected.strftime('%H:%M')}" in notify.call_args.args[1]
        async_fire_time_changed(hass, enforced_at - timedelta(minutes=59))
        await hass.async_block_till_done()
        await _wait_for(lambda: restarts)
