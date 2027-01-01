"""Tests for the lock and keypad battery levels (GET_BATTERY_INFO, 0xde)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aqara_ble import LockEvent
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)
from homeassistant.core import State

from custom_components.aqara_u200.bluetooth import AqaraU200BluetoothState
from custom_components.aqara_u200.client import (
    AqaraU200BleClientAdapter,
    BatteryLevels,
    decode_battery_levels,
)
from custom_components.aqara_u200.config_flow import AqaraU200OptionsFlow
from custom_components.aqara_u200.const import (
    CONF_UNLOCK_ENTITY,
    KEYPAD_BATTERY_MIN_INTERVAL_SECONDS,
)
from custom_components.aqara_u200.coordinator import AqaraU200Coordinator
from custom_components.aqara_u200.sensor import AqaraU200KeypadBattery

# Replies captured live from one U200 on 2027-01-01.
ASLEEP = "de000700010164000046f1"
AWAKE_OLD_CELLS = "de000d0001016400000101001a0000ae72"
AWAKE_NEW_CELLS = "de000d0001016400000101005d0000afe0"
# The same frame as a push: no 00 status byte after the opcode.
PUSH_AWAKE = "de0d0001016400000101005d0000afe0"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (ASLEEP, BatteryLevels(lock=100)),
        (AWAKE_OLD_CELLS, BatteryLevels(lock=100, keypad=26)),
        (AWAKE_NEW_CELLS, BatteryLevels(lock=100, keypad=93)),
        (PUSH_AWAKE, BatteryLevels(lock=100, keypad=93)),
        ("", None),
        ("de", None),
        ("dd000104c5", None),
        # Length field does not match the frame.
        ("de000e0001016400000101005d0000afe0", None),
        # Keypad byte out of range: keep the lock level only.
        ("de000d000101640000010100ff0000afe0", BatteryLevels(lock=100)),
        # Lock byte out of range: keep the keypad level only.
        ("de000d000101ff00000101005d0000afe0", BatteryLevels(lock=None, keypad=93)),
        # No usable level at all: worth another attempt.
        ("de0007000101ff000046f1", None),
        # Unknown first block: left to the library's own decoding.
        ("de000700020132000046f1", None),
        # Unknown second block: keep the lock level only.
        ("de000d0001016400000201005d0000afe0", BatteryLevels(lock=100)),
    ],
)
def test_decode_battery_levels(raw: str, expected: BatteryLevels | None) -> None:
    """Only the confirmed frame layouts yield a level."""
    assert decode_battery_levels(bytes.fromhex(raw)) == expected


async def _read(raw_hex: str | None, percent: int | None) -> BatteryLevels | None:
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        battery=AsyncMock(
            return_value=SimpleNamespace(battery_percent=percent, raw_hex=raw_hex)
        )
    )
    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
        patch("custom_components.aqara_u200.client.asyncio.sleep", new=AsyncMock()),
    ):
        adapter = AqaraU200BleClientAdapter(Mock(), manager, Mock(), "device", "EU")
        return await adapter.async_read_battery()


async def test_read_battery_returns_both_levels() -> None:
    """One read carries the lock and the keypad level."""
    assert await _read(AWAKE_OLD_CELLS, 100) == BatteryLevels(lock=100, keypad=26)


async def test_read_battery_falls_back_to_the_library_value() -> None:
    """An unknown frame layout must not lose the lock level."""
    assert await _read("de00ffff", 77) == BatteryLevels(lock=77)


async def test_read_battery_without_an_answer_is_none() -> None:
    """No reply leaves both levels untouched."""
    assert await _read(None, None) is None


def _coordinator(hass, client=None) -> AqaraU200Coordinator:
    return AqaraU200Coordinator(
        hass,
        MockConfigEntry(domain="aqara_u200", data={}),
        SimpleNamespace(state=AqaraU200BluetoothState(reachable=True)),
        client or SimpleNamespace(control_enabled=True),
    )


async def test_sleeping_keypad_keeps_the_last_level(hass) -> None:
    """A read while the keypad sleeps updates the lock level only."""
    client = SimpleNamespace(
        control_enabled=True,
        async_read_battery=AsyncMock(
            side_effect=[BatteryLevels(100, 93), BatteryLevels(99), None]
        ),
    )
    coordinator = _coordinator(hass, client)
    for lock in (100, 99, 99):
        await coordinator.async_refresh_battery()
        assert coordinator.data.battery_percent == lock
        assert coordinator.data.keypad_battery_percent == 93


@pytest.mark.parametrize(
    ("raw", "decoded", "lock", "keypad"),
    [
        (PUSH_AWAKE, 93, 100, 93),
        ("de1234", 55, 55, None),
        # Invalid keypad level: the library decodes nothing, the lock level is valid.
        ("de0d000101640000010100ff0000afe0", None, 100, None),
        # Invalid lock level: the library's value is the keypad's, never the lock's.
        ("de0d000101ff00000101005d0000afe0", 93, None, 93),
    ],
)
async def test_pushed_levels_go_to_the_right_sensor(
    hass, raw: str, decoded: int | None, lock: int | None, keypad: int | None
) -> None:
    """A push with a keypad block must not overwrite the lock level with it."""
    coordinator = _coordinator(hass)
    coordinator._on_realtime_event(
        LockEvent(
            kind="battery" if decoded is not None else "unknown",
            locked=None,
            source=None,
            timestamp=None,
            battery_percent=decoded,
            raw_hex=raw,
        )
    )
    assert coordinator.data.battery_percent == lock
    assert coordinator.data.keypad_battery_percent == keypad


async def test_keypad_level_is_restored_after_a_restart(hass) -> None:
    """The sensor shows the stored level until the first read with the keypad awake."""
    entity_id = "sensor.u200_keypad_battery"
    mock_restore_cache_with_extra_data(
        hass,
        [(State(entity_id, "93"), {"native_value": 93, "native_unit_of_measurement": "%"})],
    )
    coordinator = _coordinator(hass)
    entry = SimpleNamespace(
        title="U200", runtime_data=SimpleNamespace(address="AA:BB:CC:DD:EE:FF")
    )
    sensor = AqaraU200KeypadBattery(entry, coordinator)
    sensor.hass = hass
    sensor.entity_id = entity_id
    await sensor.async_added_to_hass()
    assert sensor.native_value == 93
    coordinator._apply_battery(BatteryLevels(100, 90))
    coordinator.async_set_updated_data(
        coordinator._build_snapshot(coordinator.bluetooth_manager.state)
    )
    assert sensor.native_value == 90


def _unlock_client(*levels: BatteryLevels) -> SimpleNamespace:
    return SimpleNamespace(
        control_enabled=True, async_read_battery=AsyncMock(side_effect=levels)
    )


async def _set_states(hass, *states: str) -> None:
    for state in states:
        hass.states.async_set("lock.matter", state)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_unlock_entity_reads_until_the_keypad_answered(hass) -> None:
    """Each unlock reads once; a delivered keypad level pauses further reads."""
    client = _unlock_client(
        BatteryLevels(100), BatteryLevels(100, 93), BatteryLevels(99, 92)
    )
    coordinator = _coordinator(hass, client)
    stop = coordinator.async_track_unlock_entity("lock.matter")

    # Startup, reconnects and locking are not unlocks.
    await _set_states(hass, "unlocked", "unavailable", "unlocked", "locking", "locked")
    await _set_states(hass, "unavailable", "unlocked", "locked")
    await _set_states(hass, "unlocking", "jammed", "locked")  # failed attempt
    await _set_states(hass, "unavailable", "unlocked", "locking", "unlocked", "locking", "locked")
    assert client.async_read_battery.await_count == 0

    await _set_states(hass, "unlocked", "locked")  # from the inside: keypad asleep
    assert coordinator.data.keypad_battery_percent is None
    await _set_states(hass, "unlocking", "unlocked", "locked")
    assert client.async_read_battery.await_count == 2
    assert coordinator.data.keypad_battery_percent == 93

    await _set_states(hass, "unlocked", "locked")  # still recent
    assert client.async_read_battery.await_count == 2
    coordinator._keypad_battery_read_at -= KEYPAD_BATTERY_MIN_INTERVAL_SECONDS
    await _set_states(hass, "unlocked", "locked")
    assert coordinator.data.keypad_battery_percent == 92

    stop()
    coordinator._keypad_battery_read_at = None
    await _set_states(hass, "unlocked")
    assert client.async_read_battery.await_count == 3


async def test_realtime_unlock_alone_does_not_interrupt_the_stream(hass) -> None:
    """Without the unlock entity no automatic read cuts off the live events."""
    client = _unlock_client()
    coordinator = _coordinator(hass, client)
    coordinator._on_realtime_event(LockEvent("05", "unlocked", locked=False))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.async_read_battery.await_count == 0


async def test_door_contact_can_trigger_the_read(hass) -> None:
    """A door contact works as well as a lock entity."""
    client = _unlock_client(BatteryLevels(100, 93))
    coordinator = _coordinator(hass, client)
    coordinator.async_track_unlock_entity("binary_sensor.door")
    for state in ("on", "unavailable", "on", "off"):
        hass.states.async_set("binary_sensor.door", state)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert client.async_read_battery.await_count == 0
    hass.states.async_set("binary_sensor.door", "on")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data.keypad_battery_percent == 93


@pytest.mark.parametrize("operation", ["async_refresh_battery", "async_lock"])
async def test_queued_operation_is_not_stuck_behind_the_realtime_session(
    hass, operation: str
) -> None:
    """A read or actuation queued behind the listener runs before the next session."""

    async def _listen(on_event, seconds) -> None:
        await asyncio.Event().wait()

    client = _unlock_client(BatteryLevels(100, 93))
    client.async_listen_realtime = _listen
    client.async_lock = AsyncMock(return_value=True)
    coordinator = _coordinator(hass, client)
    await coordinator._operation_lock.acquire()  # another BLE operation
    loop_task = asyncio.create_task(coordinator._async_realtime_loop())
    await asyncio.sleep(0)  # the listener now waits for the lock
    queued = asyncio.create_task(getattr(coordinator, operation)())
    await asyncio.sleep(0)
    coordinator._operation_lock.release()
    try:
        await asyncio.wait_for(queued, timeout=1)
    finally:
        coordinator._realtime_stop.set()
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
    assert coordinator._foreground_operations == 0


async def test_unlock_read_reconciles_the_bolt_after_interrupting_realtime(hass) -> None:
    """An auto-relock missed while the stream was interrupted is picked up."""
    client = _unlock_client(BatteryLevels(100, 93))
    client.async_read_lock_status = AsyncMock(return_value=True)
    coordinator = _coordinator(hass, client)
    coordinator._realtime_task = Mock()
    with patch("custom_components.aqara_u200.coordinator.REFRESH_GAP_SECONDS", 0):
        coordinator._on_realtime_event(LockEvent("05", "unlocked", locked=False))
        coordinator._async_read_battery_after_unlock()
        assert coordinator.data.is_locked is False
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data.is_locked is True


async def test_unlock_entity_lets_the_realtime_push_arrive_first(hass) -> None:
    """With real-time on, the other entity must not cut off the lock's own push."""
    client = _unlock_client(BatteryLevels(100, 93))
    client.async_read_lock_status = AsyncMock(return_value=False)
    coordinator = _coordinator(hass, client)
    coordinator._realtime_task = Mock()
    coordinator.async_track_unlock_entity("lock.matter")
    with (
        patch("custom_components.aqara_u200.coordinator.REFRESH_GAP_SECONDS", 0),
        patch("custom_components.aqara_u200.coordinator.UNLOCK_PUSH_GRACE_SECONDS", 0.05),
    ):
        hass.states.async_set("lock.matter", "locked")
        hass.states.async_set("lock.matter", "unlocked")
        await asyncio.sleep(0.01)
        assert client.async_read_battery.await_count == 0
        coordinator._on_realtime_event(LockEvent("05", "unlocked", locked=False))
        assert coordinator.data.is_locked is False
        await hass.async_block_till_done(wait_background_tasks=True)
    assert client.async_read_battery.await_count == 1


async def test_keypad_unlock_during_the_reconciliation_pause_is_read(hass) -> None:
    """The pause after an inside unlock must not swallow a keypad unlock."""
    client = _unlock_client(BatteryLevels(100), BatteryLevels(100, 93))
    client.async_read_lock_status = AsyncMock(return_value=False)
    coordinator = _coordinator(hass, client)
    coordinator._realtime_task = Mock()
    with patch("custom_components.aqara_u200.coordinator.REFRESH_GAP_SECONDS", 0.05):
        coordinator._async_read_battery_after_unlock()
        await asyncio.sleep(0.01)
        coordinator._async_read_battery_after_unlock()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data.keypad_battery_percent == 93


async def test_pushed_keypad_level_during_the_grace_period_saves_the_read(hass) -> None:
    """A level the lock pushed by itself makes the pending read unnecessary."""
    client = _unlock_client()
    coordinator = _coordinator(hass, client)
    coordinator._realtime_task = Mock()
    coordinator.async_track_unlock_entity("lock.matter")
    with patch("custom_components.aqara_u200.coordinator.UNLOCK_PUSH_GRACE_SECONDS", 0.05):
        hass.states.async_set("lock.matter", "locked")
        hass.states.async_set("lock.matter", "unlocked")
        coordinator._on_realtime_event(
            LockEvent(PUSH_AWAKE, "battery", battery_percent=93)
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    assert client.async_read_battery.await_count == 0
    assert coordinator.data.keypad_battery_percent == 93


async def test_options_form_offers_the_unlock_entity(hass) -> None:
    """The option is optional and accepts a lock entity."""
    entry = MockConfigEntry(domain="aqara_u200", data={})
    entry.add_to_hass(hass)
    flow = AqaraU200OptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    form = await flow.async_step_init()
    data = {"realtime_state": False, "poll_hours": 0}
    assert form["data_schema"](dict(data)) == data
    data[CONF_UNLOCK_ENTITY] = "lock.matter"
    assert form["data_schema"](dict(data)) == data
