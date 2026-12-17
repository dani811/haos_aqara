# Contract: `lock.bind_account_locally`

## Service (`services.yaml`)

```yaml
bind_account_locally:
  name: Bind account locally (DESTRUCTIVE)
  description: >-
    PERMANENTLY unlinks this lock from the Aqara app/cloud and makes it trust
    a new key derived and held only by Home Assistant. Only works right after
    a factory reset, while the lock is in pairing mode. Cannot be undone
    except by factory-resetting and re-binding again. Type the exact phrase
    below to confirm you understand this.
  target:
    entity:
      integration: aqara_u200
      domain: lock
  fields:
    confirm:
      name: Confirmation
      description: >-
        Type exactly: BIND LOCALLY AND UNLINK FROM AQARA
      required: true
      selector:
        text:
```

## `lock.py`

```
async def async_bind_account_locally(self, confirm: str) -> None
```

- **Pre**: none (this is the entry point — no BLE contact before this runs).
- **Post (confirm mismatch)**: raises `HomeAssistantError`; coordinator/client
  are never called; zero BLE writes.
- **Post (confirm match)**: delegates to
  `self.coordinator.async_bind_account_locally()`; any
  `AqaraU200Error` raised there is wrapped in `HomeAssistantError`, mirroring
  `async_add_visitor_password`'s existing pattern.

## `coordinator.py`

```
async def async_bind_account_locally(self) -> None
```

- **Pre**: called only after the entity-level confirm check already passed.
- Acquires `self._operation_lock` (same serialization as every other
  operation on this config entry).
- Raises `AqaraU200BluetoothUnavailableError` if `bluetooth_manager.state`
  is not reachable — no client call in that case.
- On success, calls
  `hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_LTMK: new_ltmk_hex})`
  and updates the runtime snapshot (`last_operation="bind_account_locally"`).
- On failure, sets a sanitized `last_error_type` and re-raises.

## `client.py`

```
async def async_bind_account_locally(self) -> str
```

- **Pre**: a resolvable HA Bluetooth device for this config entry.
- Establishes exactly one fresh GATT connection via the same
  `establish_connection(BleakClientWithServiceCache, ...)` shape already used
  by `async_listen_realtime`.
- Calls `aqara_ble.account_bind.bind_and_persist_over_ble(gatt_client,
  allow_destructive=True)`. `allow_destructive` is always the literal `True`
  here — it is never derived from the service call's `confirm` string, to
  keep the two safety layers independent (spec FR-004).
- On `DerivationResult`, sets `self._ltmk = result.ltmk` and returns
  `result.ltmk.hex()`.
- On any exception (`BindCeremonyError`, GATT error, notify timeout), raises
  `AqaraU200OperationError("Aqara U200 account bind failed") from err` —
  the message is a fixed string; it never interpolates `err`'s own text,
  since the library's error text could (in principle) echo back frame
  bytes it just parsed.

## Invariants

- No code path here ever logs or includes in an exception message: the
  derived LTMK, the ECDH shared secret, the raw confirm tag, or any frame
  payload bytes.
- The confirm-phrase check in `lock.py` and the `allow_destructive=True`
  literal in `client.py` are two independent gates; neither is derived from
  the other at runtime.
- `CONF_LTMK` is the single source of truth for the active LTMK across
  restarts, same field `SETUP_MODE_LOCAL` already uses — this feature does
  not introduce a second storage location for the key.
