"""Tests for the push runtime coordinator."""

import asyncio
from unittest.mock import patch

import pytest
from aqara_ble import LockEvent, UserCredential
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.aqara_u200.bluetooth import AqaraU200BluetoothState
from custom_components.aqara_u200.client import BatteryLevels
from custom_components.aqara_u200.const import (
    CONF_KEYPAD_WAKE_SWITCH,
    DOMAIN,
    EVENT_ENROL_PROGRESS,
    EVENT_KEYPAD_PRESS_REQUIRED,
)
from custom_components.aqara_u200.coordinator import AqaraU200Coordinator
from custom_components.aqara_u200.exceptions import (
    AqaraU200AuthenticationError,
    AqaraU200OperationError,
    AqaraU200PresenceRequiredError,
)


class FakeBluetoothManager:
    """Small fake exposing only the coordinator contract."""

    def __init__(self, reachable: bool = True) -> None:
        self.state = AqaraU200BluetoothState(reachable=reachable)


class BlockingClient:
    """Enabled client used to prove HA-side serialization."""

    control_enabled = True

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def async_unlock(self) -> None:
        self.calls.append("unlock")
        self.first_started.set()
        await self.release_first.wait()

    async def async_lock(self) -> None:
        self.calls.append("lock")


class FailingClient:
    """Enabled client that raises an unexpected exception."""

    control_enabled = True

    async def async_lock(self) -> None:
        raise RuntimeError("unsafe-detail-must-not-be-copied")

    async def async_unlock(self) -> None:
        raise RuntimeError("unsafe-detail-must-not-be-copied")


class AuthFailingClient:
    """Enabled client that asks Home Assistant to start reauth."""

    control_enabled = True

    async def async_lock(self) -> None:
        raise AqaraU200AuthenticationError("sanitized")

    async def async_unlock(self) -> None:
        raise AqaraU200AuthenticationError("sanitized")


def _entry() -> MockConfigEntry:
    return MockConfigEntry(domain="aqara_u200", data={})


async def test_same_entry_operations_are_serialized(hass) -> None:
    """A second HA action waits until the first client call completes."""
    client = BlockingClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    first = asyncio.create_task(coordinator.async_unlock())
    await client.first_started.wait()

    second = asyncio.create_task(coordinator.async_lock())
    await asyncio.sleep(0)

    assert client.calls == ["unlock"]
    assert coordinator.operation_in_progress is True

    client.release_first.set()
    await asyncio.gather(first, second)

    assert client.calls == ["unlock", "lock"]
    assert coordinator.operation_in_progress is False
    assert coordinator.data.last_operation == "lock"


async def test_different_entries_can_operate_concurrently(hass) -> None:
    """Per-entry locks must not serialize different physical locks."""
    first_client = BlockingClient()
    second_client = BlockingClient()
    first_coordinator = AqaraU200Coordinator(
        hass, _entry(), FakeBluetoothManager(), first_client
    )
    second_coordinator = AqaraU200Coordinator(
        hass, _entry(), FakeBluetoothManager(), second_client
    )

    first_task = asyncio.create_task(first_coordinator.async_unlock())
    second_task = asyncio.create_task(second_coordinator.async_unlock())

    await asyncio.wait_for(
        asyncio.gather(
            first_client.first_started.wait(), second_client.first_started.wait()
        ),
        timeout=1,
    )

    assert first_coordinator.operation_in_progress is True
    assert second_coordinator.operation_in_progress is True

    first_client.release_first.set()
    second_client.release_first.set()
    await asyncio.gather(first_task, second_task)


async def test_operation_state_resets_after_error(hass) -> None:
    """An error must not leave HA-side operation state stuck busy."""
    coordinator = AqaraU200Coordinator(
        hass, _entry(), FakeBluetoothManager(), FailingClient()
    )

    with pytest.raises(AqaraU200OperationError) as error:
        await coordinator.async_lock()

    assert "unsafe-detail" not in str(error.value)
    assert coordinator.operation_in_progress is False
    assert coordinator.data.operation_in_progress is False
    assert coordinator.data.last_error_type == "RuntimeError"


async def test_auth_failure_starts_config_entry_reauth(hass) -> None:
    """A typed auth failure should launch one HA reauthentication flow."""
    entry = _entry()
    coordinator = AqaraU200Coordinator(
        hass, entry, FakeBluetoothManager(), AuthFailingClient()
    )

    with (
        patch.object(entry, "async_start_reauth") as start_reauth,
        pytest.raises(AqaraU200AuthenticationError),
    ):
        await coordinator.async_lock()

    start_reauth.assert_called_once_with(hass)
    assert coordinator.data.last_error_type == "AqaraU200AuthenticationError"


async def test_cancellation_releases_operation_state_and_lock(hass) -> None:
    """Cancellation must not leave this config entry permanently busy."""
    client = BlockingClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    task = asyncio.create_task(coordinator.async_unlock())
    await client.first_started.wait()
    assert coordinator.operation_in_progress is True

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert coordinator.operation_in_progress is False
    assert coordinator.data.operation_in_progress is False

    # Prove the asyncio.Lock itself was also released by executing another action.
    await coordinator.async_lock()
    assert client.calls == ["unlock", "lock"]


class FullReadClient:
    """Client answering every read the initial-sync rotation performs."""

    control_enabled = True

    async def async_read_lock_status(self) -> bool | None:
        return True

    async def async_read_battery(self) -> BatteryLevels | None:
        return BatteryLevels(lock=88, keypad=93)

    async def async_read_door_type(self) -> str | None:
        return "eu"

    async def async_read_assist_turn(self) -> bool | None:
        return False

    async def async_read_pull_spring(self) -> tuple[bool, int] | None:
        return (True, 2)

    async def async_read_auxiliary_locking(self) -> dict[str, bool] | None:
        return {
            "touch_to_lock": True,
            "close_to_lock": False,
            "resume_lock": True,
            "any_unlock_lock": False,
        }

    async def async_read_system_volume(self) -> int | None:
        return 5

    async def async_read_language(self) -> str | None:
        return "es"

    async def async_read_alert_volume(self) -> str | None:
        return "high"

    async def async_read_alarm_volume(self) -> str | None:
        return "10"

    async def async_read_user_table(self) -> list[UserCredential] | None:
        return [
            UserCredential(1, 2, "password", 1, 1_700_000_100, "aa"),
            UserCredential(2, 2, "password", 2, 1_700_000_200, "bb"),
            UserCredential(3, 1, "fingerprint", 1, 1_700_000_300, "cc"),
        ]

    async def async_read_auto_lockup_delay(self) -> int | None:
        return 30

    async def async_read_auto_lock_time(self) -> int | None:
        return 5

    async def async_read_verify_fail_time(self) -> int | None:
        # Best-effort (INFERRED decoder): stands in for "never decodes a value".
        return None

    async def async_read_alert_delay(self) -> int | None:
        # Front-panel gated: stands in for "the keypad alarm subsystem is asleep".
        return None


async def test_initial_sync_reads_everything_on_setup(hass) -> None:
    """async_start_initial_sync must populate every value without user action.

    This is the fix for 'nothing shows until I press Refresh' — it schedules
    the same rotation the Refresh button uses as a background task so a fresh
    install or an HA restart eventually reads everything on its own.
    """
    coordinator = AqaraU200Coordinator(
        hass, _entry(), FakeBluetoothManager(), FullReadClient()
    )

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        coordinator.async_start_initial_sync()
        await hass.async_block_till_done()

    assert coordinator.data.is_locked is True
    assert coordinator.data.battery_percent == 88
    assert coordinator.data.keypad_battery_percent == 93
    assert coordinator.data.door_type == "eu"
    assert coordinator.data.assist_turn is False
    assert coordinator.data.pull_spring_enabled is True
    assert coordinator.data.pull_spring_retraction_s == 2
    assert coordinator.data.auxiliary_locking == {
        "touch_to_lock": True,
        "close_to_lock": False,
        "resume_lock": True,
        "any_unlock_lock": False,
    }
    assert coordinator.data.system_volume == 5
    assert coordinator.data.language == "es"
    assert coordinator.data.alert_volume == "high"
    assert coordinator.data.alarm_volume == "10"
    assert coordinator.data.credential_count == 3
    assert dict(coordinator.data.credentials_by_type) == {"fingerprint": 1, "password": 2}
    # Proven timer read decoders populate; the best-effort verify_fail_time
    # (INFERRED) stays None here without blocking anything.
    assert coordinator.data.auto_lockup_relock_delay == 30
    assert coordinator.data.auto_lock_on_close_delay == 5
    assert coordinator.data.verify_fail_time is None
    # Front-panel gated like verify_fail_time: stays None when the keypad sleeps.
    assert coordinator.data.alert_delay is None


class AlertDelayReadClient(FullReadClient):
    """A client whose alert-delay read decoder returns a real value."""

    async def async_read_alert_delay(self) -> int | None:
        return 45


async def test_alert_delay_populates_when_the_read_returns_a_value(hass) -> None:
    """When the unlock-alarm struct is readable, the coordinator applies no_close_delay."""
    coordinator = AqaraU200Coordinator(
        hass, _entry(), FakeBluetoothManager(), AlertDelayReadClient()
    )

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_refresh_all()

    assert coordinator.data.alert_delay == 45


async def test_steady_poll_not_blocked_when_alert_delay_stays_none(hass) -> None:
    """The battery loop must reach its steady interval even if alert_delay never reads.

    alert_delay is front-panel gated and reads None whenever the keypad alarm
    subsystem sleeps. Like verify_fail_time it is deliberately kept OUT of the
    ``have_all`` completeness check, so once every PROVEN value is read the loop
    switches to the slow steady poll instead of hammering the fast fill interval.
    """
    from custom_components.aqara_u200.const import CONF_POLL_HOURS, ROTATION_FILL_SECONDS

    entry = MockConfigEntry(domain="aqara_u200", data={}, options={CONF_POLL_HOURS: 2})
    client = FullReadClient()  # every read answers except the gated ones -> None
    coordinator = AqaraU200Coordinator(hass, entry, FakeBluetoothManager(), client)

    intervals: list[float] = []
    calls = {"n": 0}

    async def fake_wait_for(awaitable, timeout):
        awaitable.close()  # avoid "coroutine was never awaited"
        intervals.append(timeout)
        calls["n"] += 1
        if calls["n"] >= 40:  # enough cycles to read every rotation task twice
            coordinator._battery_stop.set()
        raise TimeoutError

    with patch(
        "custom_components.aqara_u200.coordinator.asyncio.wait_for",
        new=fake_wait_for,
    ):
        await coordinator._async_battery_loop()

    expected_steady = coordinator._poll_seconds  # 2h -> 7200s, distinct from fill
    assert expected_steady != ROTATION_FILL_SECONDS
    # alert_delay never read, yet the loop still settled on the steady interval.
    assert coordinator.data.alert_delay is None
    assert intervals[-1] == expected_steady


class VerifyFailReadClient(FullReadClient):
    """A client whose keypad-lockout read decoder returns a real value."""

    async def async_read_verify_fail_time(self) -> int | None:
        return 120


async def test_verify_fail_time_populates_when_the_decoder_returns_a_value(hass) -> None:
    """When 0xb0 decodes, the coordinator applies it to verify_fail_time."""
    coordinator = AqaraU200Coordinator(
        hass, _entry(), FakeBluetoothManager(), VerifyFailReadClient()
    )

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_refresh_all()

    assert coordinator.data.verify_fail_time == 120


async def test_steady_poll_not_blocked_when_verify_fail_time_stays_none(hass) -> None:
    """The battery loop must reach its steady interval even if 0xb0 never decodes.

    verify_fail_time (INFERRED) may return None forever. It is deliberately kept
    OUT of the ``have_all`` completeness check, so once every PROVEN value is
    read the loop switches to the slow steady poll (``_poll_seconds``) instead of
    hammering the fast fill interval (``ROTATION_FILL_SECONDS``) indefinitely.
    """
    from custom_components.aqara_u200.const import CONF_POLL_HOURS, ROTATION_FILL_SECONDS

    entry = MockConfigEntry(domain="aqara_u200", data={}, options={CONF_POLL_HOURS: 2})
    client = FullReadClient()  # every read answers except verify_fail_time -> None
    coordinator = AqaraU200Coordinator(hass, entry, FakeBluetoothManager(), client)

    intervals: list[float] = []
    calls = {"n": 0}

    async def fake_wait_for(awaitable, timeout):
        # We never actually wait; record the requested interval and drive the loop.
        awaitable.close()  # avoid "coroutine was never awaited"
        intervals.append(timeout)
        calls["n"] += 1
        if calls["n"] >= 40:  # enough cycles to read every rotation task twice
            coordinator._battery_stop.set()
        raise TimeoutError

    with patch(
        "custom_components.aqara_u200.coordinator.asyncio.wait_for",
        new=fake_wait_for,
    ):
        await coordinator._async_battery_loop()

    expected_steady = coordinator._poll_seconds  # 2h -> 7200s, distinct from fill
    assert expected_steady != ROTATION_FILL_SECONDS
    # verify_fail_time never decoded, yet the loop still settled on the steady
    # interval: its last recorded cycle interval is the slow poll, not the fill.
    assert coordinator.data.verify_fail_time is None
    assert coordinator.data.auto_lockup_relock_delay == 30
    assert coordinator.data.auto_lock_on_close_delay == 5
    assert intervals[-1] == expected_steady
    assert expected_steady in intervals


class FlakyConfigReadClient(FullReadClient):
    """Fails the language config read exactly once, like the flaky proxy seen live."""

    def __init__(self) -> None:
        self.language_calls = 0

    async def async_read_language(self) -> str | None:
        self.language_calls += 1
        if self.language_calls == 1:
            raise TimeoutError("proxy dropped the connection")
        return await super().async_read_language()


async def test_refresh_all_retries_a_read_that_failed_once(hass) -> None:
    """A single failed read must not stay unpopulated for the whole rotation.

    Confirmed live 2026-08-31: a config read (volume/language) can fail once
    through a flaky Bluetooth-proxy connection while every other read in the
    same rotation succeeds. async_refresh_all must retry just that gap instead
    of leaving it 'unknown' until the next restart or a manual Refresh press.
    """
    client = FlakyConfigReadClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_refresh_all()

    assert client.language_calls == 2
    assert coordinator.data.language == "es"
    assert coordinator.data.system_volume == 5
    # Everything else read fine on the first pass — no wasted retries.
    assert coordinator.data.is_locked is True
    assert coordinator.data.battery_percent == 88


async def test_realtime_unknown_event_fires_on_the_bus(hass) -> None:
    """An unrecognized ff62 opcode must still reach HA as a real event.

    This is the notification feature's data path: today a wrong-code/keypad-
    failure push (if the lock sends one at all) decodes as kind='unknown' —
    ``decode_event`` doesn't recognize the opcode yet, so it keeps ``raw_hex``
    but no interpreted meaning. Firing it anyway (instead of dropping it like
    the 'status' heartbeat) means a live capture immediately shows up as a
    real aqara_u200_event, and the card's notification badge can already
    react to 'something happened' before the opcode is decoded.
    """
    entry = _entry()
    coordinator = AqaraU200Coordinator(hass, entry, FakeBluetoothManager(), FullReadClient())
    events = async_capture_events(hass, f"{DOMAIN}_event")

    coordinator._on_realtime_event(
        LockEvent(raw_hex="ab00112233445566", kind="unknown")
    )
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data == {
        "entry_id": entry.entry_id,
        "kind": "unknown",
        "locked": None,
        "source": None,
        "timestamp": None,
        "raw_hex": "ab00112233445566",
    }


async def test_realtime_status_heartbeat_does_not_fire_on_the_bus(hass) -> None:
    """The periodic 0x15 heartbeat is not a notable event — must stay quiet."""
    coordinator = AqaraU200Coordinator(
        hass, _entry(), FakeBluetoothManager(), FullReadClient()
    )
    events = async_capture_events(hass, f"{DOMAIN}_event")

    coordinator._on_realtime_event(LockEvent(raw_hex="1500000000000000", kind="status"))
    await hass.async_block_till_done()

    assert events == []


class SettableClient(FullReadClient):
    """A client whose settings SET calls actually change what the next read returns.

    Mirrors the real lock's behavior closely enough to prove the coordinator
    re-reads after a SET rather than optimistically guessing: the value shown
    afterward is whatever this fake's individual ``async_read_alert_volume`` /
    ``async_read_alarm_volume`` reports, which only changes because the SET call
    mutated it — not because the coordinator assumed the requested value stuck.
    """

    def __init__(self) -> None:
        self.alert_volume = "high"
        self.alarm_volume = "10"
        self.set_alert_volume_calls: list[int] = []
        self.set_alarm_volume_calls: list[bool] = []

    async def async_read_alert_volume(self) -> str | None:
        return self.alert_volume

    async def async_read_alarm_volume(self) -> str | None:
        return self.alarm_volume

    async def async_set_alert_volume(self, level: int) -> None:
        self.set_alert_volume_calls.append(level)
        self.alert_volume = {1: "high", 2: "medium", 3: "low", 4: "silent"}[level]

    async def async_set_alarm_volume(self, *, silent: bool) -> None:
        self.set_alarm_volume_calls.append(silent)
        self.alarm_volume = "00" if silent else "10"


async def test_set_alert_volume_calls_the_client_then_shows_the_reread_value(hass) -> None:
    """A SET flows to the client and the resulting state is a fresh re-read."""
    client = SettableClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_set_alert_volume(3)  # Bajo

    assert client.set_alert_volume_calls == [3]
    assert coordinator.data.alert_volume == "low"
    assert coordinator.operation_in_progress is False
    assert coordinator.data.last_operation == "set_alert_volume"


async def test_set_alarm_volume_calls_the_client_then_shows_the_reread_value(hass) -> None:
    """A SET flows to the client and the resulting state is a fresh re-read."""
    client = SettableClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_set_alarm_volume(silent=True)

    assert client.set_alarm_volume_calls == [True]
    assert coordinator.data.alarm_volume == "00"


class LanguageClient(FullReadClient):
    """A client whose language-change 'OTA' mutates what the next read returns.

    Stands in for the real ~10-minute voice-pack OTA: records the requested
    language and, like the lock, reports it on the following settings read, so
    the test can prove the coordinator re-reads instead of guessing.
    """

    def __init__(self) -> None:
        self.language = "es"
        self.change_language_calls: list[str] = []

    async def async_read_language(self) -> str | None:
        return self.language

    async def async_change_language(self, language: str) -> None:
        self.change_language_calls.append(language)
        self.language = language


async def test_change_language_fires_keypad_event_then_shows_reread_value(hass) -> None:
    """A language change announces the keypad press, calls the client, re-reads."""
    events = async_capture_events(hass, EVENT_KEYPAD_PRESS_REQUIRED)
    client = LanguageClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_change_language("en")

    # The external keypad press is announced on the bus BEFORE the transfer, so a
    # fingerbot automation can authorise it inside the lock's presence window.
    assert len(events) == 1
    assert events[0].data["language"] == "en"
    assert "window_seconds" in events[0].data
    # The change flows to the client and the shown value is a fresh re-read.
    assert client.change_language_calls == ["en"]
    assert coordinator.data.language == "en"
    assert coordinator.operation_in_progress is False
    assert coordinator.data.last_operation == "change_language:en"


class TimerActionClient(FullReadClient):
    """A client recording calls to the set-only timer/enable SET operations.

    These have no confirmed read-side decoder yet (see number.py/button.py),
    so unlike ``SettableClient`` there is nothing for a re-read to reveal —
    these tests only prove the coordinator calls through and propagates a
    failed write, matching what's actually observable for this group.
    """

    def __init__(self) -> None:
        self.alert_delay_calls: list[int] = []
        self.verify_fail_time_calls: list[int] = []
        self.auto_lockup_relock_calls: list[int] = []
        self.auto_lock_on_close_calls: list[int] = []
        self.enable_on_close_calls = 0
        self.enable_relock_calls = 0

    async def async_set_alert_delay(self, seconds: int) -> None:
        self.alert_delay_calls.append(seconds)

    async def async_set_verify_fail_time(self, seconds: int) -> None:
        self.verify_fail_time_calls.append(seconds)

    async def async_set_auto_lockup_relock_delay(self, seconds: int) -> None:
        self.auto_lockup_relock_calls.append(seconds)

    async def async_set_auto_lock_on_close_delay(self, seconds: int) -> None:
        self.auto_lock_on_close_calls.append(seconds)

    async def async_enable_auxiliary_locking_on_close(self) -> None:
        self.enable_on_close_calls += 1

    async def async_enable_auxiliary_locking_relock(self) -> None:
        self.enable_relock_calls += 1


async def test_set_alert_delay_calls_the_client(hass) -> None:
    """A SET flows through to the client with the requested seconds."""
    client = TimerActionClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_set_alert_delay(10)

    assert client.alert_delay_calls == [10]
    assert coordinator.data.last_operation == "set_alert_delay"


async def test_set_verify_fail_time_calls_the_client(hass) -> None:
    """A SET flows through to the client with the requested seconds."""
    client = TimerActionClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_set_verify_fail_time(120)

    assert client.verify_fail_time_calls == [120]


async def test_set_auto_lockup_relock_delay_calls_the_client(hass) -> None:
    """A SET flows through to the client with the requested seconds."""
    client = TimerActionClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_set_auto_lockup_relock_delay(10)

    assert client.auto_lockup_relock_calls == [10]


async def test_set_auto_lock_on_close_delay_calls_the_client(hass) -> None:
    """A SET flows through to the client with the requested seconds."""
    client = TimerActionClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_set_auto_lock_on_close_delay(5)

    assert client.auto_lock_on_close_calls == [5]


async def test_enable_auxiliary_locking_on_close_calls_the_client(hass) -> None:
    """The one-way enable action flows through to the client."""
    client = TimerActionClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_enable_auxiliary_locking_on_close()

    assert client.enable_on_close_calls == 1


async def test_enable_auxiliary_locking_relock_calls_the_client(hass) -> None:
    """The one-way enable action flows through to the client."""
    client = TimerActionClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_enable_auxiliary_locking_relock()

    assert client.enable_relock_calls == 1


class SwitchSettableClient(FullReadClient):
    """A client whose boolean-setting SETs mutate what the next read returns.

    Proves the coordinator re-reads after a SET (state shown = fresh read) and
    that the auxiliary write is the FULL 4-toggle mask (read-modify-write).
    """

    def __init__(self) -> None:
        self._assist_turn = False
        self._aux = {
            "touch_to_lock": True,
            "close_to_lock": False,
            "resume_lock": False,
            "any_unlock_lock": False,
        }
        self.assist_calls: list[bool] = []
        self.aux_calls: list[dict[str, bool]] = []

    async def async_read_assist_turn(self) -> bool | None:
        return self._assist_turn

    async def async_read_auxiliary_locking(self) -> dict[str, bool] | None:
        return dict(self._aux)

    async def async_set_assist_turn(self, *, enabled: bool) -> None:
        self.assist_calls.append(enabled)
        self._assist_turn = enabled

    async def async_set_auxiliary_locking(
        self,
        *,
        touch_to_lock: bool,
        close_to_lock: bool,
        resume_lock: bool,
        any_unlock_lock: bool,
    ) -> None:
        mask = {
            "touch_to_lock": touch_to_lock,
            "close_to_lock": close_to_lock,
            "resume_lock": resume_lock,
            "any_unlock_lock": any_unlock_lock,
        }
        self.aux_calls.append(mask)
        self._aux = mask


async def test_set_assist_turn_calls_the_client_then_shows_the_reread_value(hass) -> None:
    """A turn-assist SET flows to the client and the shown state is a fresh re-read."""
    client = SwitchSettableClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    await coordinator.async_set_assist_turn(True)

    assert client.assist_calls == [True]
    assert coordinator.data.assist_turn is True
    assert coordinator.data.last_operation == "set_assist_turn"
    assert coordinator.operation_in_progress is False


async def test_set_auxiliary_close_to_lock_writes_full_mask_and_rereads(hass) -> None:
    """Flipping auto-lock-on-close writes the FULL mask, preserving touch_to_lock."""
    client = SwitchSettableClient()  # touch_to_lock already ON in the cached mask
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)
    coordinator._apply_read("auxiliary_locking", dict(client._aux))

    await coordinator.async_set_auxiliary_close_to_lock(True)

    assert client.aux_calls == [
        {
            "touch_to_lock": True,
            "close_to_lock": True,
            "resume_lock": False,
            "any_unlock_lock": False,
        }
    ]
    assert coordinator.data.auxiliary_locking["close_to_lock"] is True
    assert coordinator.data.auxiliary_locking["touch_to_lock"] is True
    assert coordinator.data.last_operation == "set_auxiliary_close_to_lock"


async def test_set_auxiliary_resume_lock_writes_full_mask(hass) -> None:
    """Flipping security-re-lock writes the FULL mask, preserving the other bits."""
    client = SwitchSettableClient()
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)
    coordinator._apply_read("auxiliary_locking", dict(client._aux))

    await coordinator.async_set_auxiliary_resume_lock(True)

    assert client.aux_calls == [
        {
            "touch_to_lock": True,
            "close_to_lock": False,
            "resume_lock": True,
            "any_unlock_lock": False,
        }
    ]
    assert coordinator.data.last_operation == "set_auxiliary_resume_lock"


async def test_set_alert_delay_propagates_a_failed_write(hass) -> None:
    """A SET that the lock never acknowledges must surface as a real error."""

    class FailingClient(TimerActionClient):
        async def async_set_alert_delay(self, seconds: int) -> None:
            raise AqaraU200OperationError("Aqara U200 did not acknowledge set:0x18:...")

    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), FailingClient())

    with pytest.raises(AqaraU200OperationError):
        await coordinator.async_set_alert_delay(10)

    assert coordinator.operation_in_progress is False
    assert coordinator.data.last_error_type == "AqaraU200OperationError"


async def test_enable_auxiliary_locking_on_close_propagates_a_failed_write(hass) -> None:
    """A SET that the lock never acknowledges must surface as a real error."""

    class FailingClient(TimerActionClient):
        async def async_enable_auxiliary_locking_on_close(self) -> None:
            raise AqaraU200OperationError("Aqara U200 did not acknowledge set:0xc4:...")

    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), FailingClient())

    with pytest.raises(AqaraU200OperationError):
        await coordinator.async_enable_auxiliary_locking_on_close()

    assert coordinator.operation_in_progress is False
    assert coordinator.data.last_error_type == "AqaraU200OperationError"


async def test_set_alert_volume_propagates_a_failed_write(hass) -> None:
    """A SET that the lock never acknowledges must surface as a real error."""

    class FailingSetClient(SettableClient):
        async def async_set_alert_volume(self, level: int) -> None:
            raise AqaraU200OperationError("Aqara U200 did not acknowledge set:0x02:...")

    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), FailingSetClient())

    with pytest.raises(AqaraU200OperationError):
        await coordinator.async_set_alert_volume(1)

    assert coordinator.operation_in_progress is False
    assert coordinator.data.last_error_type == "AqaraU200OperationError"


class CredentialClient(FullReadClient):
    """A client for the presence-gated credential ops (add/delete).

    ``presence`` is the sequence ``async_read_front_connection`` returns per call
    (the last value repeats); the mutable table proves the coordinator re-reads.
    """

    def __init__(self, presence: list[bool | None]) -> None:
        self._presence = presence
        self.front_calls = 0
        self.deleted: list[int] = []
        self.added: list[tuple[str, int]] = []
        self._table = [
            UserCredential(2147614727, 2, "password", 7, 1_700_000_100, "aa"),
            UserCredential(2147614723, 2, "password", 3, 1_700_000_200, "bb"),
        ]

    async def async_read_front_connection(self) -> bool | None:
        self.front_calls += 1
        return self._presence[min(self.front_calls - 1, len(self._presence) - 1)]

    async def async_delete_user(self, user_id: int) -> str | None:
        self.deleted.append(user_id)
        self._table = [c for c in self._table if c.user_id != user_id]
        return None

    async def async_add_visitor_password(self, pin: str, group_id: int = 1) -> str | None:
        self.added.append((pin, group_id))
        self._table = [*self._table, UserCredential(999, 2, "password", 9, 1, "cc")]
        return "00"

    async def async_read_user_table(self) -> list[UserCredential] | None:
        return list(self._table)

    async def async_enrol_credential(
        self, user_group_id, kind, *, on_report=None, timeout=60.0
    ):
        # Simulate the interactive report loop: two progress presses then success
        # (or a failure if self.enrol_fail is set).
        from aqara_ble import EnrolReport

        self.enrolled = (user_group_id, kind)
        if on_report:
            on_report(EnrolReport(kind="progress", raw_hex="020720", status=0x20, press_count=1))
            on_report(EnrolReport(kind="progress", raw_hex="020720", status=0x20, press_count=2))
        if getattr(self, "enrol_fail", False):
            fail = EnrolReport(kind="failed", raw_hex="020601", status=0x01)
            if on_report:
                on_report(fail)
            return fail
        done = EnrolReport(
            kind="success", raw_hex="0206", status=0, user_group_id=user_group_id,
            credential_id=42, credential_type="fingerprint", timestamp=1, ordinal=1,
        )
        if on_report:
            on_report(done)
        self._table = [*self._table, UserCredential(42, 1, "fingerprint", 1, 1, "dd")]
        return done


async def test_delete_user_deletes_and_rereads_when_keypad_awake(hass) -> None:
    """Keypad already awake: no prompt, delete lands, credential count re-read."""
    client = CredentialClient([True])
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)
    events = async_capture_events(hass, EVENT_KEYPAD_PRESS_REQUIRED)

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_delete_user(2147614727)

    assert client.deleted == [2147614727]
    assert events == []  # already awake -> no keypad prompt (least imposition)
    assert coordinator.data.credential_count == 1
    assert coordinator.data.last_operation == "delete_user:2147614727"
    assert coordinator.operation_in_progress is False


async def test_delete_user_raises_when_keypad_stays_asleep(hass) -> None:
    """Keypad never wakes: ask once, then raise instead of a silent no-op."""
    client = CredentialClient([False])
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)
    events = async_capture_events(hass, EVENT_KEYPAD_PRESS_REQUIRED)

    with (
        patch("custom_components.aqara_u200.coordinator.asyncio.sleep"),
        pytest.raises(AqaraU200PresenceRequiredError),
    ):
        await coordinator.async_delete_user(2147614727)

    assert client.deleted == []  # never sent while asleep
    assert len(events) == 1  # asked for a keypad press
    assert events[0].data["reason"] == "borrar una credencial"
    assert coordinator.data.last_error_type == "AqaraU200PresenceRequiredError"
    assert coordinator.operation_in_progress is False


async def test_add_visitor_password_wakes_then_proceeds(hass) -> None:
    """Keypad asleep then woken: prompt fires, the write lands after the wake."""
    client = CredentialClient([False, True])  # asleep, awake after the prompt
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)
    events = async_capture_events(hass, EVENT_KEYPAD_PRESS_REQUIRED)

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_add_visitor_password("730492", 1)

    assert client.added == [("730492", 1)]
    assert len(events) == 1
    assert coordinator.data.credential_count == 3  # 2 existing + 1 added


async def test_presence_presses_configured_wake_switch(hass) -> None:
    """A configured keypad wake switch is turned on to wake the panel."""
    calls = async_mock_service(hass, "switch", "turn_on")
    client = CredentialClient([False, True])
    entry = MockConfigEntry(
        domain="aqara_u200",
        data={},
        options={CONF_KEYPAD_WAKE_SWITCH: "switch.pulsador"},
    )
    coordinator = AqaraU200Coordinator(hass, entry, FakeBluetoothManager(), client)

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_delete_user(2147614727)
        await hass.async_block_till_done()

    assert len(calls) == 1
    assert calls[0].data["entity_id"] == "switch.pulsador"
    assert client.deleted == [2147614727]


async def test_enrol_credential_success_fires_progress_and_rereads(hass) -> None:
    """A successful enrol wakes the keypad, streams progress, and re-reads creds."""
    client = CredentialClient([True])  # keypad already awake
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)
    events = async_capture_events(hass, EVENT_ENROL_PROGRESS)

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_enrol_credential(1, "finger")

    assert client.enrolled == (1, "finger")
    # two progress presses + one success report were fired on the bus
    kinds = [e.data["kind"] for e in events]
    assert kinds == ["progress", "progress", "success"]
    assert events[-1].data["credential_id"] == 42
    assert coordinator.data.credential_count == 3  # 2 existing + 1 enrolled
    assert coordinator.operation_in_progress is False


async def test_enrol_credential_failure_raises(hass) -> None:
    """A failed enrol raises and leaves operation state clean."""
    client = CredentialClient([True])
    client.enrol_fail = True
    coordinator = AqaraU200Coordinator(hass, _entry(), FakeBluetoothManager(), client)

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        with pytest.raises(AqaraU200OperationError):
            await coordinator.async_enrol_credential(1, "finger")

    assert coordinator.operation_in_progress is False
    assert coordinator.data.last_error_type == "AqaraU200OperationError"
