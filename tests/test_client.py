"""Tests for the protocol-independent client boundary and real BLE adapter."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aqara_ble import (
    CloudServiceError,
    FlowPhase,
    LockOperation,
    LockSettings,
    U200ClientError,
    UserCredential,
)
from aqara_ble.gatt_uuids import CONTROL_WRITE_UUID
from bleak.exc import BleakError
from bleak_retry_connector import BleakConnectionError

from custom_components.aqara_u200.client import AqaraU200BleClientAdapter
from custom_components.aqara_u200.exceptions import (
    AqaraU200AuthenticationError,
    AqaraU200BluetoothUnavailableError,
    AqaraU200OperationError,
)


def _adapter(manager: Mock) -> AqaraU200BleClientAdapter:
    return AqaraU200BleClientAdapter(Mock(), manager, Mock(), "device-secret", "EU")


async def test_adapter_uses_fresh_ha_routed_connection_per_operation() -> None:
    """Every action wraps a fresh connector client and disconnects it."""
    ble_device = object()
    manager = Mock()
    manager.async_get_ble_device.return_value = ble_device
    first_connection = SimpleNamespace(disconnect=AsyncMock())
    second_connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        operate=AsyncMock(return_value=SimpleNamespace(observed_locked=None))
    )

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(side_effect=[first_connection, second_connection]),
        ) as connect,
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ) as from_gatt,
    ):
        adapter = _adapter(manager)
        await adapter.async_lock()
        await adapter.async_unlock()

    assert adapter.control_enabled is True
    assert connect.await_count == 2
    assert from_gatt.call_count == 2
    assert protocol_client.operate.await_count == 2
    assert protocol_client.operate.await_args_list[0].args[0] is LockOperation.LOCK
    assert protocol_client.operate.await_args_list[1].args[0] is LockOperation.UNLOCK
    first_connection.disconnect.assert_awaited_once_with()
    second_connection.disconnect.assert_awaited_once_with()
    _, first_device, _ = connect.await_args_list[0].args
    assert first_device is ble_device
    assert connect.await_args_list[0].kwargs["ble_device_callback"]() is ble_device


async def test_adapter_fails_before_connect_when_ha_cannot_resolve_device() -> None:
    """No scanner or connection is attempted when HA has no connectable path."""
    manager = Mock()
    manager.async_get_ble_device.return_value = None

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection", new=AsyncMock()
        ) as connect,
        pytest.raises(AqaraU200BluetoothUnavailableError),
    ):
        await _adapter(manager).async_lock()

    connect.assert_not_awaited()


async def test_adapter_sanitizes_connection_failure() -> None:
    """Raw connector details must not cross the integration boundary."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(side_effect=BleakConnectionError("raw-secret")),
        ),
        pytest.raises(AqaraU200BluetoothUnavailableError) as error,
    ):
        await _adapter(manager).async_unlock()

    assert "raw-secret" not in str(error.value)


async def test_adapter_maps_invalid_auth_and_disconnects() -> None:
    """Aqara code 810 maps to a sanitized integration auth error."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    cloud_error = CloudServiceError(
        code=810,
        message="raw-password-detail",
        endpoint="raw-endpoint",
    )
    wrapped_error = RuntimeError("raw-wrapper")
    wrapped_error.__cause__ = cloud_error
    protocol_client = SimpleNamespace(operate=AsyncMock(side_effect=wrapped_error))

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
        pytest.raises(AqaraU200AuthenticationError) as error,
    ):
        await _adapter(manager).async_lock()

    assert "raw" not in str(error.value)
    protocol_client.operate.assert_awaited_once()
    connection.disconnect.assert_awaited_once_with()


async def test_adapter_never_retries_after_operation_starts() -> None:
    """An ambiguous post-actuation failure is returned after exactly one call."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        operate=AsyncMock(side_effect=RuntimeError("raw-crypto"))
    )

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ) as connect,
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
        pytest.raises(AqaraU200OperationError) as error,
    ):
        await _adapter(manager).async_unlock()

    assert "raw-crypto" not in str(error.value)
    connect.assert_awaited_once()
    protocol_client.operate.assert_awaited_once()
    connection.disconnect.assert_awaited_once_with()


async def test_async_read_settings_retries_a_completely_empty_burst() -> None:
    """A settings burst with every field None must be retried, not accepted.

    Confirmed live 2026-08-31: ``read_settings()`` never returns None itself —
    it always returns a LockSettings, so the generic 'retry on None' check
    silently treated an all-None burst as a successful read, on every attempt,
    across multiple restarts. This reproduces exactly that failure mode (two
    empty bursts, then a real one) and proves it's now retried through.
    """
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    empty = LockSettings()
    real = LockSettings(system_volume=5, language="es", alert_volume="high", alarm_volume="10")
    protocol_client = SimpleNamespace(
        read_settings=AsyncMock(side_effect=[empty, empty, real])
    )

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ) as connect,
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
        patch("custom_components.aqara_u200.client.asyncio.sleep", new=AsyncMock()),
    ):
        result = await _adapter(manager).async_read_settings()

    assert result is real
    assert connect.await_count == 3
    assert protocol_client.read_settings.await_count == 3


async def test_async_read_settings_gives_up_after_all_attempts_stay_empty() -> None:
    """If every attempt comes back empty, the last (empty) result is returned.

    No exception, no infinite loop — the coordinator's own None/empty checks
    (async_refresh_all's retry pass) decide what happens next.
    """
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    empty = LockSettings()
    protocol_client = SimpleNamespace(read_settings=AsyncMock(return_value=empty))

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ) as connect,
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
        patch("custom_components.aqara_u200.client.asyncio.sleep", new=AsyncMock()),
    ):
        result = await _adapter(manager).async_read_settings()

    assert result is empty
    assert connect.await_count == 3  # BLE_READ_ATTEMPTS, no more no less


async def test_async_set_alert_volume_sends_the_confirmed_frame() -> None:
    """async_set_alert_volume() sends the byte-confirmed 0x02 SET frame via read_burst."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("020202040e", "020000000203")])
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
    ):
        await _adapter(manager).async_set_alert_volume(2)  # 2 = Medio

    protocol_client.read_burst.assert_awaited_once_with(["01:020202040e"])


async def test_async_set_alarm_volume_sends_the_confirmed_frame() -> None:
    """async_set_alarm_volume() sends the byte-confirmed 0x83 SET frame via read_burst."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("83020007", "830000")])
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
    ):
        await _adapter(manager).async_set_alarm_volume(silent=True)

    protocol_client.read_burst.assert_awaited_once_with(["01:83020007"])


async def test_async_set_alert_delay_calls_the_rmw_client_method() -> None:
    """async_set_alert_delay() delegates to the library's read-modify-write setter.

    aqara-ble 1.17.5 dropped the buggy build_set_alert_delay builder (0x18 is a
    4-field alarm struct); the adapter now calls U200Client.set_alert_delay, which
    reads the struct, changes only no_close_delay, and rewrites it.
    """
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(set_alert_delay=AsyncMock(return_value="18000c"))

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
    ):
        await _adapter(manager).async_set_alert_delay(10)

    protocol_client.set_alert_delay.assert_awaited_once_with(10)


async def test_async_set_alert_delay_raises_when_the_struct_cannot_be_read() -> None:
    """When set_alert_delay raises U200ClientError (front panel asleep), the adapter
    raises AqaraU200OperationError instead of clobbering the sibling alarm fields."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        set_alert_delay=AsyncMock(
            side_effect=U200ClientError(
                FlowPhase.OPERATION, "unlock-alarm struct unreadable"
            )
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
        pytest.raises(AqaraU200OperationError) as error,
    ):
        await _adapter(manager).async_set_alert_delay(10)

    assert "keypad" in str(error.value)


async def test_async_set_alert_delay_raises_when_the_write_does_not_land() -> None:
    """A None reply from the session helper is a real failure, not a silent no-op."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(set_alert_delay=AsyncMock(return_value=None))

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
        pytest.raises(AqaraU200OperationError),
    ):
        await _adapter(manager).async_set_alert_delay(10)


async def test_async_set_verify_fail_time_sends_the_confirmed_frame() -> None:
    """async_set_verify_fail_time() sends the byte-confirmed 0xaf SET frame via read_burst."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("af780000000c4a", "af000c")])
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
    ):
        await _adapter(manager).async_set_verify_fail_time(120)

    protocol_client.read_burst.assert_awaited_once_with(["01:af780000000c4a"])


async def test_async_set_auto_lockup_relock_delay_sends_the_confirmed_frame() -> None:
    """async_set_auto_lockup_relock_delay() sends the byte-confirmed 0xd5 SET frame."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("d50a000efe", "d5000c")])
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
    ):
        await _adapter(manager).async_set_auto_lockup_relock_delay(10)

    protocol_client.read_burst.assert_awaited_once_with(["01:d50a000efe"])


async def test_async_set_auto_lock_on_close_delay_sends_the_confirmed_frame() -> None:
    """async_set_auto_lock_on_close_delay() sends the 0xAD SET frame.

    Corrected: the on-close/auto-lock timer is opcode 0xAD (automatic_locking),
    proven live distinct from 0xD5 delay_to_lock (aqara-ble E56/E57). 5s ->
    ad050000ee (computed Mijia CRC). Needs aqara-ble with that fix (>1.16.0).
    """
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("ad050000ee", "ad000c")])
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
    ):
        await _adapter(manager).async_set_auto_lock_on_close_delay(5)

    protocol_client.read_burst.assert_awaited_once_with(["01:ad050000ee"])


async def test_async_enable_auxiliary_locking_on_close_sends_the_confirmed_frame() -> None:
    """async_enable_auxiliary_locking_on_close() sends the byte-confirmed 0xc4 SET frame."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("c402000698", "c4000c")])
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
    ):
        await _adapter(manager).async_enable_auxiliary_locking_on_close()

    protocol_client.read_burst.assert_awaited_once_with(["01:c402000698"])


async def test_async_enable_auxiliary_locking_relock_sends_the_confirmed_frame() -> None:
    """async_enable_auxiliary_locking_relock() sends the byte-confirmed 0xc4 SET frame."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("c404000098", "c4000c")])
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
    ):
        await _adapter(manager).async_enable_auxiliary_locking_relock()

    protocol_client.read_burst.assert_awaited_once_with(["01:c404000098"])


async def test_async_set_assist_turn_on_sends_the_confirmed_frame() -> None:
    """async_set_assist_turn(enabled=True) sends the byte-confirmed 0xe8 ON frame."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("e8016804", "e8000c")])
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
    ):
        await _adapter(manager).async_set_assist_turn(enabled=True)

    protocol_client.read_burst.assert_awaited_once_with(["01:e8016804"])


async def test_async_set_assist_turn_off_sends_the_confirmed_frame() -> None:
    """async_set_assist_turn(enabled=False) sends the byte-confirmed 0xe8 OFF frame."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("e8006805", "e8000c")])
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
    ):
        await _adapter(manager).async_set_assist_turn(enabled=False)

    protocol_client.read_burst.assert_awaited_once_with(["01:e8006805"])


async def test_async_set_auxiliary_locking_sends_the_full_mask_frame() -> None:
    """async_set_auxiliary_locking() writes the byte-confirmed 0xc4 full-mask frame."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("c403000798", "c4000c")])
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
    ):
        await _adapter(manager).async_set_auxiliary_locking(
            touch_to_lock=True,
            close_to_lock=True,
            resume_lock=False,
            any_unlock_lock=False,
        )

    # touch_to_lock + close_to_lock set -> mask 0x03 (see aqara_ble.build_set_auxiliary_locking)
    protocol_client.read_burst.assert_awaited_once_with(["01:c403000798"])


async def test_async_read_auxiliary_locking_returns_the_mask() -> None:
    """async_read_auxiliary_locking() returns the library's decoded toggle mask."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    mask = {
        "touch_to_lock": False,
        "close_to_lock": True,
        "resume_lock": False,
        "any_unlock_lock": False,
    }
    protocol_client = SimpleNamespace(
        read_auxiliary_locking=AsyncMock(return_value=mask)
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
    ):
        result = await _adapter(manager).async_read_auxiliary_locking()

    assert result == mask
    protocol_client.read_auxiliary_locking.assert_awaited_once_with()


async def test_async_read_auto_lockup_delay_dispatches_to_the_library() -> None:
    """async_read_auto_lockup_delay() calls the library's read_auto_lockup_delay (0xd6)."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(read_auto_lockup_delay=AsyncMock(return_value=30))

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
        result = await _adapter(manager).async_read_auto_lockup_delay()

    assert result == 30
    protocol_client.read_auto_lockup_delay.assert_awaited_once_with()


async def test_async_read_auto_lock_time_dispatches_to_the_library() -> None:
    """async_read_auto_lock_time() calls the library's read_auto_lock_time (0xae)."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(read_auto_lock_time=AsyncMock(return_value=5))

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
        result = await _adapter(manager).async_read_auto_lock_time()

    assert result == 5
    protocol_client.read_auto_lock_time.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("adapter_method", "library_method", "value"),
    [
        ("async_read_system_volume", "read_system_volume", 5),
        ("async_read_language", "read_language", "es"),
        ("async_read_alarm_volume", "read_alarm_volume", "10"),
        ("async_read_alert_volume", "read_alert_volume", "high"),
    ],
)
async def test_each_config_read_dispatches_to_its_own_library_burst(
    adapter_method: str, library_method: str, value: object
) -> None:
    """Each config setting reads in its OWN burst via the matching library method.

    The batched ``read_settings`` dropped all but the last opcode (the lock serves
    only one reliable read per burst), so volume/language/alarm/alert are now each
    read one-per-connection through their own ``read_*`` library call.
    """
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(**{library_method: AsyncMock(return_value=value)})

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
        result = await getattr(_adapter(manager), adapter_method)()

    assert result == value
    getattr(protocol_client, library_method).assert_awaited_once_with()


@pytest.mark.parametrize(
    ("adapter_method", "library_method"),
    [
        ("async_read_system_volume", "read_system_volume"),
        ("async_read_language", "read_language"),
        ("async_read_alarm_volume", "read_alarm_volume"),
        ("async_read_alert_volume", "read_alert_volume"),
    ],
)
async def test_each_config_read_returns_none_when_the_burst_is_empty(
    adapter_method: str, library_method: str
) -> None:
    """A dropped/empty burst surfaces as None so the coordinator leaves it unknown."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(**{library_method: AsyncMock(return_value=None)})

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
        result = await getattr(_adapter(manager), adapter_method)()

    assert result is None


async def test_async_read_verify_fail_time_dispatches_to_the_library() -> None:
    """async_read_verify_fail_time() calls the library's read_verify_fail_time (0xb0)."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(read_verify_fail_time=AsyncMock(return_value=120))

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
        result = await _adapter(manager).async_read_verify_fail_time()

    assert result == 120
    protocol_client.read_verify_fail_time.assert_awaited_once_with()


async def test_async_read_verify_fail_time_returns_none_when_undecoded() -> None:
    """The best-effort 0xb0 read returns None (unknown) when nothing decodes.

    The INFERRED decoder can come back empty on every attempt; the adapter must
    surface that as None so the coordinator leaves the value unknown rather than
    inventing one.
    """
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_verify_fail_time=AsyncMock(return_value=None)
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
        result = await _adapter(manager).async_read_verify_fail_time()

    assert result is None


async def test_async_read_alert_delay_returns_no_close_delay() -> None:
    """async_read_alert_delay() returns no_close_delay from the unlock-alarm struct."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_unlock_alarm_info=AsyncMock(
            return_value={
                "alarm_duration": 30,
                "no_close_delay": 45,
                "door_fake_close_delay": 10,
                "unlock_alarm_delay": 5,
            }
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
        result = await _adapter(manager).async_read_alert_delay()

    assert result == 45
    protocol_client.read_unlock_alarm_info.assert_awaited_with()


async def test_async_read_alert_delay_returns_none_when_front_panel_asleep() -> None:
    """When the alarm subsystem sleeps, read_unlock_alarm_info returns None and the
    adapter surfaces None (unknown) rather than inventing a value."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        read_unlock_alarm_info=AsyncMock(return_value=None)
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
        result = await _adapter(manager).async_read_alert_delay()

    assert result is None


async def test_async_set_alert_volume_raises_when_the_lock_never_answers() -> None:
    """A SET write with no ACK is a real failure, not a silent no-op."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(read_burst=AsyncMock(return_value=[("020201040d", None)]))

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
        pytest.raises(AqaraU200OperationError),
    ):
        await _adapter(manager).async_set_alert_volume(1)


def _offline_adapter(manager: Mock, *, ltmk_result: object) -> AqaraU200BleClientAdapter:
    """Adapter whose hass executor returns (or raises) the given LTMK result."""
    hass = Mock()
    if isinstance(ltmk_result, Exception):
        hass.async_add_executor_job = AsyncMock(side_effect=ltmk_result)
    else:
        hass.async_add_executor_job = AsyncMock(return_value=ltmk_result)
    return AqaraU200BleClientAdapter(hass, manager, Mock(), "did", "EU")


async def test_enable_offline_success_sets_ltmk() -> None:
    """A successful cloud LTMK fetch switches the adapter to offline sessions."""
    adapter = _offline_adapter(Mock(), ltmk_result=bytes(32))
    assert await adapter.async_enable_offline() is True
    assert adapter.offline_enabled is True


async def test_enable_offline_failure_stays_on_cloud() -> None:
    """A failed LTMK fetch keeps the cloud path (never breaks control)."""
    adapter = _offline_adapter(Mock(), ltmk_result=RuntimeError("cloud down"))
    assert await adapter.async_enable_offline() is False
    assert adapter.offline_enabled is False


async def test_offline_ltmk_is_passed_to_from_gatt() -> None:
    """Once offline is enabled, the LTMK rides into every from_gatt session."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    creds = [UserCredential(1, 2, "password", 1, 1_700_000_000, "aa")]
    protocol_client = SimpleNamespace(read_user_table=AsyncMock(return_value=creds))
    adapter = _offline_adapter(manager, ltmk_result=bytes(range(32)))
    await adapter.async_enable_offline()

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ) as from_gatt,
        patch("custom_components.aqara_u200.client.asyncio.sleep", new=AsyncMock()),
    ):
        result = await adapter.async_read_user_table()

    assert result == creds
    assert from_gatt.call_args.kwargs["ltmk"] == bytes(range(32))


async def test_async_read_user_table_empty_returns_none() -> None:
    """An empty (asleep-panel) table reads back as None, not an empty list."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(read_user_table=AsyncMock(return_value=[]))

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
        result = await _adapter(manager).async_read_user_table()

    assert result is None


async def test_add_visitor_password_sends_frame() -> None:
    """The adapter enrols a visitor PIN via the library over one BLE session."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(
        add_visitor_password=AsyncMock(return_value="1300100c")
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
    ):
        reply = await _adapter(manager).async_add_visitor_password("730492", 1)

    assert reply == "1300100c"
    protocol_client.add_visitor_password.assert_awaited_once_with("730492", 1)


async def test_delete_user_sends_frame() -> None:
    """The adapter deletes a credential via the library over one BLE session."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(delete_user=AsyncMock(return_value=None))
    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
    ):
        reply = await _adapter(manager).async_delete_user(2147614727)

    assert reply is None
    protocol_client.delete_user.assert_awaited_once_with(2147614727)


async def test_read_front_connection_returns_presence() -> None:
    """The adapter reports keypad presence via the library (0xdd)."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = SimpleNamespace(disconnect=AsyncMock())
    protocol_client = SimpleNamespace(read_front_connection=AsyncMock(return_value=True))
    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
    ):
        present = await _adapter(manager).async_read_front_connection()

    assert present is True
    protocol_client.read_front_connection.assert_awaited_once_with()


def _services(*characteristics: str) -> MagicMock:
    services = MagicMock()
    services.get_characteristic.side_effect = lambda uuid: (
        object() if uuid in characteristics else None
    )
    services.__iter__.return_value = iter([SimpleNamespace(uuid="fcb9")])
    return services


async def _read_status_over(*connections: SimpleNamespace) -> tuple[object, AsyncMock]:
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    protocol_client = SimpleNamespace(
        read_lock_status=AsyncMock(return_value=SimpleNamespace(locked=True))
    )
    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(side_effect=connections),
        ) as connect,
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ) as from_gatt,
    ):
        assert await _adapter(manager).async_read_lock_status() is True
    return from_gatt.call_args.kwargs["gatt_client"], connect


async def test_stale_gatt_cache_is_dropped_and_rediscovered() -> None:
    """A cached service list without the control channel must not be reused."""
    stale = SimpleNamespace(
        services=_services(), clear_cache=AsyncMock(), disconnect=AsyncMock()
    )
    fresh = SimpleNamespace(
        services=_services(CONTROL_WRITE_UUID), disconnect=AsyncMock()
    )
    used, connect = await _read_status_over(stale, fresh)
    assert used is fresh
    stale.clear_cache.assert_awaited_once_with()
    stale.disconnect.assert_awaited_once_with()
    fresh.disconnect.assert_awaited_once_with()
    assert [c.kwargs["use_services_cache"] for c in connect.await_args_list] == [
        True,
        False,
    ]


@pytest.mark.parametrize("failing", ["lookup", "disconnect"])
async def test_rediscovery_survives_a_failing_stale_connection(failing: str) -> None:
    """Neither an ambiguous lookup nor a dropped link may stop the recovery."""
    stale = SimpleNamespace(
        services=_services(), clear_cache=AsyncMock(), disconnect=AsyncMock()
    )
    if failing == "lookup":
        stale.services.get_characteristic.side_effect = BleakError("multiple")
    else:
        stale.disconnect.side_effect = BleakError("already gone")
    fresh = SimpleNamespace(
        services=_services(CONTROL_WRITE_UUID), disconnect=AsyncMock()
    )
    used, _connect = await _read_status_over(stale, fresh)
    assert used is fresh
    stale.disconnect.assert_awaited_once_with()


async def test_complete_gatt_cache_is_kept() -> None:
    """The usual connection is used as is."""
    good = SimpleNamespace(
        services=_services(CONTROL_WRITE_UUID), disconnect=AsyncMock()
    )
    used, connect = await _read_status_over(good)
    assert used is good
    assert connect.await_count == 1
