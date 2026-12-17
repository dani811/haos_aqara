# Quickstart Validation: Local Account-Bind Service (destructive)

## Prerequisites

- Python 3.14+, `pytest-homeassistant-custom-component`.
- `aqara-ble==1.18.0` installed (already the pinned manifest requirement).
- No real Aqara lock involved in any automated scenario below.

## Automated validation

```bash
python -m pytest tests -vv
```

Expected: all tests pass, including the new `bind_account_locally` suite,
with zero BLE/network access.

## Scenario A — Confirm-phrase gate

1. Call the `lock.bind_account_locally` service with no `confirm` field.
2. Call it again with `confirm: "yes"`.

Expected: both calls raise a `HomeAssistantError` before the coordinator or
client mock is ever invoked — assert the mock's call count is zero after
both.

## Scenario B — Happy path (mocked ceremony)

1. Call the service with the exact required confirm phrase, with
   `client.async_bind_account_locally` mocked to return a fake LTMK hex.
2. Inspect `entry.data[CONF_LTMK]` and the live client's `self._ltmk`.

Expected: both reflect the new fake LTMK immediately, with no Home Assistant
restart and no additional cloud call.

## Scenario C — Ceremony failure (mocked `BindCeremonyError`)

1. Call the service with the exact confirm phrase, with the client mock
   raising `BindCeremonyError("lock not in pairing mode")`.

Expected: the service call raises a sanitized `HomeAssistantError`;
`entry.data[CONF_LTMK]` is unchanged from before the call.

## Scenario D — No secret leakage

1. Run Scenario B and C with a distinctive, obviously-fake LTMK/shared-secret
   value (e.g. `b"\xAA" * 32`).
2. Grep the captured log output and the raised exception's `str()` for that
   value.

Expected: no match in either case.

## Manual-only Scenario E — Real hardware (never run by CI or an agent)

1. Factory-reset the real U200; confirm it is in pairing mode.
2. Call `lock.bind_account_locally` with the exact confirm phrase from the
   Home Assistant UI, by hand.
3. Attempt a normal lock/unlock through the existing entity.

Expected: the lock responds using the new, locally-derived LTMK, and no
longer appears bound to the Aqara account/app. This scenario is the owner's
to run, on their own schedule, and is intentionally excluded from the
Phase 1-3 validation gate.
