# Implementation Plan: Local Account-Bind Service (destructive)

## Technical Context

- `aqara-ble==1.18.0` (published) exposes `aqara_ble.account_bind.bind_and_persist_over_ble(gatt, *, allow_destructive, did=None, peer16=None, notify_timeout=10.0, settle_after_result=3.0) -> DerivationResult`. It raises `BindCeremonyError` on any failure and never persists unless `allow_destructive=True` and the lock's own `0510` reply confirms status `0x00`.
- The integration already has three LTMK-acquisition paths (`const.py`): `SETUP_MODE_CLOUD` (per-operation cloud auth, no LTMK stored), `SETUP_MODE_LOCAL` (user supplies an LTMK obtained elsewhere), `SETUP_MODE_CLOUD_CUTTER` (LTMK fetched from the cloud once, kept in memory, falls back to cloud on fetch failure). This feature adds a **fourth acquisition path that is also a rotation**: it does not just read the lock's existing cloud-held LTMK, it makes the lock accept a brand-new one over BLE and forget its Aqara-cloud binding.
- `AqaraU200Client` (`client.py`) already holds `self._ltmk: bytes | None` and threads it into every `ProtocolU200Client.from_gatt(..., ltmk=self._ltmk)` call. `CONF_LTMK` (`const.py`) is the config-entry-data key already used to persist an LTMK hex string across restarts (`__init__.py:75-76` reads it at setup).
- Entity services already follow one pattern end-to-end: `services.yaml` field schema → `platform.async_register_entity_service(...)` in `lock.py` → `coordinator.async_<name>(...)` → `client.async_<name>(...)` → `aqara_ble`. `add_visitor_password`/`delete_user` are the closest precedents (presence-gated, serialized, sanitized errors).
- The ceremony needs a raw, already-connected GATT client (`aqara_ble.account_bind` takes a `gatt` object, the same shape `ProtocolU200Client.from_gatt()` consumes) — the integration already knows how to resolve the HA-routed `BleakClientWithServiceCache` and establish it (`client.py`'s `_async_one_read`/`_async_operate`/`async_listen_realtime` all do this today). No new BLE-connection code path is needed, only a new one-shot operation that uses the same connection-establishment helper and hands the connected client to the library's ceremony function instead of to `ProtocolU200Client.from_gatt()`.

## Architecture

```text
services.yaml: bind_account_locally (lock domain, entity service)
   |
   `-- lock.py: AqaraU200Lock.async_bind_account_locally(confirm: str)
          |  -- confirm != REQUIRED_PHRASE -> raise HomeAssistantError (no BLE contact)
          `-- coordinator.async_bind_account_locally()
                 |-- reuses self._operation_lock (same serialization as every other op)
                 |-- resolves HA-routed BLE device (bluetooth_manager), same as other ops
                 `-- client.async_bind_account_locally()
                        |-- establishes one GATT connection (existing helper)
                        |-- aqara_ble.account_bind.bind_and_persist_over_ble(
                        |       gatt, allow_destructive=True)   # integration-controlled, not user input
                        |-- on success: self._ltmk = result.ltmk  (in-memory, immediate effect)
                        `-- returns the new LTMK hex to the coordinator
          `-- coordinator persists via hass.config_entries.async_update_entry(
                 entry, data={**entry.data, CONF_LTMK: new_ltmk_hex})
```

## Key Decisions

1. **Entity service, not a button** — matches FR-001; buttons are one-tap by
   design and this must never be one-tap.
2. **Confirm phrase is checked in `lock.py`, before the coordinator is even
   called** — the BLE ceremony must be unreachable from the service call
   unless the literal string matches. This keeps `allow_destructive=True`
   entirely out of user input (FR-004): the coordinator/client always pass
   `True` because by the time they're invoked, the entity-level gate already
   enforced consent.
3. **Reuse `_operation_lock`, not a new lock** — this is just another
   serialized operation on the same per-config-entry queue; no reason to
   special-case concurrency.
4. **Reuse the existing connection-establishment code**, not a parallel BLE
   stack — `client.py` already has a private helper that resolves the HA
   BLE device and calls `establish_connection(...)`; the new method follows
   the same shape as `async_listen_realtime` (holds one connection, calls
   into the library, returns/raises).
5. **Persist through `CONF_LTMK` via `async_update_entry`, not a new storage
   mechanism** (FR-006) — this is exactly the field `SETUP_MODE_LOCAL` already
   uses, so after a successful bind the entry is, for all practical
   purposes, equivalent to a local-mode entry. The plan does not change
   `CONF_ACCOUNT`/`CONF_REGION` — they become inert but harmless (the client
   never falls back to cloud fetch once `self._ltmk` is set — confirmed by
   reading `client.py:443`: cloud fetch is skipped whenever `_ltmk is not
   None`).
6. **No retries** — one ceremony attempt per service call, consistent with
   FR-015 of `002-integration-runtime` ("a lock/unlock operation MUST NOT be
   retried after actuation may have started"); the bind ceremony is strictly
   more irreversible than a lock/unlock, so the same rule applies at least
   as strongly.
7. **Sanitization**: wrap `BindCeremonyError` and any GATT/notify exception
   into `AqaraU200OperationError` with a message that never includes frame
   bytes, the shared secret, or the derived LTMK — mirrors the existing
   `except Exception as err: raise AqaraU200OperationError(...) from err`
   pattern already used throughout `client.py`.

## Phase Gates

### Phase 1 — Service surface + confirm gate (no BLE yet)
- `services.yaml` entry for `bind_account_locally` with the FR-007 warning
  text and the required `confirm` text field (no default).
- `lock.py`: `async_bind_account_locally(confirm: str)` validates the phrase
  and raises `HomeAssistantError` without calling the coordinator on mismatch.
- Unit tests: missing field, wrong value, exact value (mocked coordinator —
  assert it's called only on exact match).

### Phase 2 — Coordinator + client ceremony wiring
- `coordinator.async_bind_account_locally()`: acquire `_operation_lock`,
  check reachability (`AqaraU200BluetoothUnavailableError` if not), delegate
  to `client.async_bind_account_locally()`, persist the result via
  `async_update_entry`, update runtime snapshot (`last_operation`,
  sanitized `last_error_type` on failure).
- `client.py`: `async_bind_account_locally() -> str` establishes one GATT
  connection and calls `aqara_ble.account_bind.bind_and_persist_over_ble(
  gatt, allow_destructive=True)`; on success sets `self._ltmk` and returns
  the new LTMK hex; on any exception raises a sanitized
  `AqaraU200OperationError`.
- Unit tests against a mocked/fake GATT ceremony (never a real lock): happy
  path persists `CONF_LTMK` and updates `self._ltmk` without restart;
  `BindCeremonyError` (not in pairing mode) surfaces as
  `AqaraU200OperationError` and leaves `entry.data[CONF_LTMK]` untouched;
  confirm-tag mismatch inside the library is treated the same as any other
  `BindCeremonyError` (the integration does not re-implement that check).

### Phase 3 — Diagnostics + docs
- Confirm `diagnostics.py` redaction already covers `CONF_LTMK` (it must —
  this is the same field `SETUP_MODE_LOCAL` already stores); add a
  regression test asserting the new LTMK never appears in a diagnostics
  dump taken right after a successful bind.
- README section: what is lost/gained (mirrors `services.yaml` wording),
  and an explicit "this is not validated against a real lock by this
  project's automated tests — you are the one who runs it, once, on your
  own hardware" note.

### Phase 4 — Manual, owner-triggered hardware validation (outside CI, outside this repo's test suite)
- Not a task with a checkbox here by design (see Non-Goals). When the owner
  chooses to actually rotate their lock's LTMK, that is a live run they
  trigger themselves after reading the warning — tracked as a session note,
  not as an automated gate.

## Alternatives Rejected

- **Button entity**: rejected per spec FR-001/US4 — one-tap risk on an
  irreversible action.
- **Boolean `confirm: true` field**: rejected per spec FR-002/Non-Goals — an
  automation or a careless click satisfies a boolean trivially.
- **New dedicated BLE connection stack for this one operation**: rejected —
  `client.py` already has the exact connection-establishment shape needed
  (see `async_listen_realtime`); duplicating it would be the kind of
  unnecessary abstraction this project avoids.
- **Config-flow step ("reconfigure to go local")**: rejected — config flow
  steps are for setup/reauth, not for a single destructive runtime action
  the owner triggers on demand against an already-configured entry.
- **Automatic retry on ceremony failure**: rejected — same reasoning as
  lock/unlock actuation (FR-015 of `002-integration-runtime`); retrying a
  partially-run bind ceremony against a lock in an unknown intermediate
  state is unsafe.
