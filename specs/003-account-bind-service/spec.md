# Feature Specification: Local Account-Bind Service (destructive)

**Feature Branch**: `feature/003-account-bind-service`
**Status**: Draft — design only, no implementation yet
**Depends on**: `feature/002-integration-runtime`; `aqara-ble==1.18.0` (published)
**Related**: `aqara_ble.account_bind.bind_and_persist_over_ble` (see Aqara repo, `specs/057-account-ltmk-library/contracts/account_bind_api.md`)

## Goal

Let an owner who already controls their U200 over BLE permanently replace the
lock's account LTMK with one derived and held locally, so the lock no longer
depends on the Aqara cloud/app for any BLE-authenticated operation. This is a
one-way, destructive action: it re-binds the lock, rotates its LTMK, and
unlinks it from the Aqara account/app. It only runs while the lock is in
pairing mode (immediately after a factory reset), because that is the only
state in which the lock accepts a new bind ceremony.

This feature is scoped to **design only**. No code is written against the
real lock in this phase; `/speckit-plan` and `/speckit-tasks` (or their
hand-authored equivalents, since this repo has no speckit tooling installed)
come after this spec is accepted.

## User Scenarios

### US1 — Deliberate, irreversible cutover to local-only control
An owner who has decided they no longer want any Aqara-cloud dependency
factory-resets their U200, puts it in pairing mode, and runs a single Home
Assistant service call against the lock entity to bind it locally. Afterward,
the lock no longer accepts the Aqara app/cloud, and every BLE operation this
integration already supports (lock/unlock, visitor passwords, credential
management) keeps working with the new, locally-held LTMK.

### US2 — Protected against accidental invocation
Because the action is irreversible and loses the cloud/app relationship, the
service call must fail loudly unless the caller supplies an explicit,
unambiguous confirmation value — not a boolean, not a default — proving they
read and accepted the consequences. A call without it, or with the wrong
value, does nothing to the lock.

### US3 — Honest failure reporting
If the lock is not in pairing mode, the ceremony is interrupted, or the
lock's own confirmation tag does not validate, the integration raises a
clear Home Assistant error and leaves the lock's bind state exactly where the
ceremony failed — it never reports success unless the lock's `0510` reply
confirmed persistence (status `0x00`).

### US4 — Discoverable but not casual
The service is listed in `services.yaml` with a description that states, up
front, in plain language: what is lost (Aqara app/cloud control, remote
access if the owner relied on it) and what is gained (control with zero
cloud dependency). It is never exposed as a button entity, to avoid a
one-tap accidental press.

## Functional Requirements

- **FR-001**: Expose the capability as a Home Assistant **entity service**
  (`target: entity`, domain `lock`), registered the same way as
  `add_visitor_password`/`delete_user` in `lock.py` — never as a `button`
  entity.
- **FR-002**: The service MUST require a `confirm` field: a required text
  field whose value must exactly match a fixed literal phrase (e.g.
  `"BIND LOCALLY AND UNLINK FROM AQARA"`). Any other value, or a missing
  field, MUST abort before any BLE write and raise a `HomeAssistantError`
  without contacting the lock.
- **FR-003**: The service MUST only proceed if the integration's current
  connection to the lock is healthy (reachable, not mid another operation);
  it reuses the same per-config-entry serialization lock as every other
  entity service (FR-007 of `002-integration-runtime`).
- **FR-004**: The underlying call MUST pass `allow_destructive=True`
  explicitly in the integration's own code (never user-controlled) only
  after FR-002's confirmation has already passed — the library's own
  safety gate is a second, independent check, not a substitute for FR-002.
- **FR-005**: On any ceremony error (`BindCeremonyError`, GATT/notify
  timeout, confirm-tag mismatch, non-`0x00` status at any phase), the
  integration MUST surface a sanitized `HomeAssistantError` — no raw frame
  bytes, shared secrets, or derived LTMK in logs or exception text.
- **FR-006**: On success, the integration MUST persist the new LTMK the same
  way `derive_ltmk_over_ble` results are already handled elsewhere in this
  codebase (i.e., through the existing local credential-storage path — this
  spec does not introduce a new storage mechanism) and MUST re-establish the
  coordinator's session using the new LTMK without requiring a Home Assistant
  restart.
- **FR-007**: The service description (`services.yaml`) MUST state, before
  any field documentation: (a) this permanently unlinks the lock from the
  Aqara app/cloud, (b) this only works immediately after a factory reset
  while the lock is in pairing mode, (c) this cannot be undone except by
  factory-resetting and re-binding again.
- **FR-008**: The service MUST NOT be callable from the UI's generic
  "Developer Tools → Services" quick-fill without the caller manually typing
  the confirm phrase — i.e., no default value for `confirm` anywhere.
- **FR-009**: A diagnostics dump taken after a successful bind MUST NOT
  reveal the derived LTMK, the shared secret, or the raw confirm tag.
- **FR-010**: Automated tests MUST cover: missing confirm field, wrong
  confirm value, lock not in pairing mode (ceremony error), confirm-tag
  mismatch, and the happy path against a simulated/mocked GATT ceremony —
  never against a real lock.

## Explicit Non-Goals / Guardrails

- Running this ceremony against the user's real, in-use lock as part of this
  design phase, or any later automated test. Live validation is a manual,
  user-triggered step outside of CI, performed only by the owner on their own
  hardware when they choose to.
- A button entity, a config-flow step, or any one-tap/one-click path to this
  action.
- A boolean `confirm: true` field, or any confirmation mechanism that a
  script or automation could trivially satisfy without a human reading the
  warning.
- Silent retries. If the ceremony fails partway, the integration does not
  automatically retry; the owner re-triggers manually after checking the
  lock is still in pairing mode.
- Changing what `derive_ltmk_over_ble` (non-destructive) already does
  elsewhere in the integration, if that path exists — this spec only adds
  the destructive persist path.

## Success Criteria

1. A caller who omits `confirm` or supplies any value other than the exact
   required phrase receives an immediate, clear error and the lock's BLE
   link sees no write from this service.
2. A caller who supplies the exact confirm phrase against a lock that is
   genuinely in pairing mode ends the call with the lock operating on a
   locally-derived LTMK, verified by a subsequent successful lock/unlock
   through the normal entity.
3. A caller who supplies the exact confirm phrase against a lock that is
   NOT in pairing mode (already bound) receives a clear failure and the
   lock's existing bind state is unchanged.
4. No log line, diagnostics payload, or exception message produced by this
   feature ever contains the derived LTMK, the ECDH shared secret, or the
   raw confirm tag, in any run (automated-test or manual).

## Assumptions

- The owner is the person physically resetting the lock; this feature does
  not attempt to defend against an adversary who already has physical access
  to a victim's lock — that threat model is out of scope, same as the rest
  of this integration.
- `aqara_ble.account_bind.bind_and_persist_over_ble`'s documented sequence
  and safety invariants (see the library's own contract doc) are trusted as
  specified; this spec does not re-derive or re-verify the cryptography,
  only how the integration surfaces and gates it.
- The existing per-config-entry serialization lock and error-sanitization
  helpers already in `coordinator.py`/`client.py` are reused, not
  reimplemented.
