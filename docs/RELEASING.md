# Releasing & distribution

Everything needed to ship `aqara_u200` as an installable product. The code is
ready; the only remaining steps are **account-gated** (they need a PyPI login and
a GitHub identity) and are listed here as exact actions.

The two repos ship together and must stay version-locked:

| Repo | Artifact | Consumed by |
|---|---|---|
| `Aqara` | `aqara-ble` wheel on **PyPI** | the HA integration's `manifest.json` → `requirements` |
| `haos_aqara` | the `aqara_u200` integration | Home Assistant, via **HACS** |

The integration pins an exact library version (`aqara-ble==X.Y.Z`). Publish the
library to PyPI **first**, then release the integration that requires it.

---

## 1. Publish `aqara-ble` to PyPI

There are two routes. Route A (OIDC) is the long-term one and needs no stored
secret. Route B (token) is the one-command local fallback.

### Route A — GitHub Trusted Publisher (recommended, no stored token)

The CI half is already written (`.github/workflows/publish.yml` in the `Aqara`
repo, OIDC, triggers on a published GitHub Release). The missing half is a
one-time registration on PyPI that only the project owner can do:

1. Go to **https://pypi.org/manage/account/publishing/** (log in as the PyPI
   account that will own the project).
2. Add a **pending publisher** with these exact values:
   - PyPI Project Name: `aqara-ble`
   - Owner: `dani811`
   - Repository name: `Aqara`
   - Workflow name: `publish.yml`
   - Environment name: `pypi`
3. In the `Aqara` repo, create a GitHub Release on the version tag (e.g.
   `v1.17.6`). The workflow builds, `twine check`s and uploads automatically.
   (Or run it manually via **Actions → Publish to PyPI → Run workflow** once the
   pending publisher exists.)

After the first successful publish the pending publisher becomes a normal one.

### Route B — local token upload (fallback, runs from your machine)

Use when the pending publisher is not set up yet.

1. Mint a token at **https://pypi.org/manage/account/token/** (account-wide for
   the first upload; re-scope to the `aqara-ble` project afterwards).
2. Add it to the **git-ignored** `.env` in the `Aqara` repo:
   ```
   PYPI_TOKEN=pypi-AgEI...
   ```
3. From the `Aqara` repo:
   ```bash
   tools/release_local.sh --check     # build + twine check, no upload (verify)
   tools/release_local.sh             # build + check + upload to PyPI
   tools/release_local.sh --test      # upload to TestPyPI first (needs TESTPYPI_TOKEN)
   ```
   The token is read from the environment or `.env`, never printed or committed.

### Verify

- https://pypi.org/project/aqara-ble/ shows the new version.
- `pip install aqara-ble==<version>` works in a clean venv.

---

## 2. Release the `aqara_u200` integration

1. Confirm `custom_components/aqara_u200/manifest.json` → `requirements` pins the
   just-published `aqara-ble==<version>`, and `version` is bumped.
2. Tag and create a GitHub Release in `haos_aqara`. HACS surfaces releases to
   users; without a release HACS installs the default branch.

---

## 3. Get listed in the HACS default store (discoverability)

Today the integration is installable as a **custom repository**. To appear in the
HACS catalogue by search, two external PRs are needed.

### 3a. home-assistant/brands (icon — required by HACS default)

HACS default listing requires a brand entry.

1. Fork **https://github.com/home-assistant/brands**.
2. Add, for the domain `aqara_u200`:
   - `custom_integrations/aqara_u200/icon.png` — 256×256 PNG, transparent bg.
   - `custom_integrations/aqara_u200/icon@2x.png` — 512×512 PNG.
   - (optional) `logo.png` / `logo@2x.png` for a wordmark.
3. Open the PR. CI checks sizes/format automatically.

> The icon asset is the one thing not in either repo yet — it needs a 256/512 px
> PNG. Any clean U200 glyph works; it is cosmetic, not functional.

### 3b. hacs/default (the catalogue entry)

1. Fork **https://github.com/hacs/default**.
2. Add `dani811/haos_aqara` to the `integration` file (one repo per line,
   alphabetical).
3. Open the PR. A bot runs the HACS validation (repo must be public, have
   `hacs.json`, a valid `manifest.json`, a README, and at least one release).

### Pre-check before submitting

Run HACS's own validation locally (or rely on the repo's CI) so the PR passes
first time:

```bash
# from the haos_aqara repo root
docker run --rm -e INPUT_GITHUB_TOKEN=xxx -e INPUT_CATEGORY=integration \
  -v "$PWD":/github/workspace ghcr.io/hacs/action:main
```

Structural checklist (already satisfied as of this writing):

- [x] `hacs.json` present (`name`, `render_readme`, `homeassistant` min version)
- [x] single integration under `custom_components/aqara_u200/`
- [x] `manifest.json` has `domain`, `name`, `version`, `documentation`,
      `issue_tracker`, `codeowners`, `iot_class`
- [x] `README.md` present
- [ ] at least one GitHub **Release** published
- [ ] brand icon merged in home-assistant/brands

---

## Order of operations (summary)

1. PyPI pending publisher **or** `release_local.sh` → `aqara-ble` on PyPI.
2. Bump + tag + Release `haos_aqara` (manifest already pins the library).
3. home-assistant/brands PR (icon).
4. hacs/default PR (catalogue entry).

Steps 1, 3 and 4 need your PyPI login and GitHub identity; nothing else blocks.
