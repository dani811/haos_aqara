# Tasks: Local Account-Bind Service (destructive)

Tests are gates: a behavior-changing task is not complete until its unit tests pass; a phase is not complete until phase regression tests pass. No task in this file touches a real lock — that is explicitly outside this list (see `plan.md` Phase 4 and `spec.md` Non-Goals).

## Phase 1 — Service surface + confirm gate

- [ ] T001 Add `bind_account_locally` to `services.yaml` with the FR-007 warning text (what's lost/gained/irreversible) and a required `confirm` text field with no default.
- [ ] T002 Register the entity service in `lock.py` (`platform.async_register_entity_service`), same pattern as `add_visitor_password`.
- [ ] T003 Implement `AqaraU200Lock.async_bind_account_locally(confirm: str)`: raise `HomeAssistantError` immediately (no coordinator call) unless `confirm` exactly matches the required literal phrase.
- [ ] T004 Unit tests: missing `confirm`, wrong `confirm`, exact `confirm` (assert the coordinator mock is invoked only in the last case).

## Phase 2 — Coordinator + client ceremony wiring

- [ ] T005 Add `AqaraU200OperationError`-safe `client.async_bind_account_locally() -> str` in `client.py`: establish one GATT connection via the existing helper, call `aqara_ble.account_bind.bind_and_persist_over_ble(gatt, allow_destructive=True)`, set `self._ltmk` on success, return the new LTMK hex.
- [ ] T006 Add `coordinator.async_bind_account_locally()`: acquire `_operation_lock`, verify reachability, delegate to the client, persist `CONF_LTMK` via `hass.config_entries.async_update_entry`, update the runtime snapshot (`last_operation`/sanitized `last_error_type`).
- [ ] T007 Unit tests against a fake/mocked ceremony (no real BLE, no real lock): happy path persists `CONF_LTMK` and updates `self._ltmk` without a restart; `BindCeremonyError` surfaces as a sanitized `AqaraU200OperationError` and leaves `entry.data[CONF_LTMK]` unchanged; unreachable Bluetooth raises `AqaraU200BluetoothUnavailableError` before any client call.
- [ ] T008 Unit test asserting no exception message or log record produced by this path contains the derived LTMK, the ECDH shared secret, or the raw confirm tag (grep-style assertion over captured log/exception text using a known fake secret value).

## Phase 3 — Diagnostics + docs

- [ ] T009 Add/confirm a diagnostics redaction test: a diagnostics dump taken immediately after a successful (mocked) bind does not contain the new `CONF_LTMK` value.
- [ ] T010 README: document the service, what is lost/gained, and that hardware validation is a manual, owner-triggered step not covered by this repo's automated tests.

**Phase 1–3 validation gate**: full `pytest` suite green, including the new tests above, with no network/BLE access and no real device involved.

## Phase 4 — Manual, owner-triggered hardware validation

- [ ] (owner-only, outside CI) Factory-reset the real U200, put it in pairing mode, call `lock.bind_account_locally` with the exact confirm phrase, and verify a subsequent lock/unlock still works. Record the outcome as a session note, not as a checked task here — this step is never run by an agent or by CI.
