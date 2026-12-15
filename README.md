# FIRO Paper Desk

A FIRO/USDT paper trading app for Windows and macOS. It opens offline with three synthetic books and the Observe template. Eligible users can opt into MEXC or NonKYC prices, inspect a read-only account snapshot or compare the two markets. All strategy orders, fills and funds are simulated.

FIRO Paper Desk is licensed under the [GNU General Public License, version 3 only](LICENSE). Third-party components retain their own licenses.

## Run from source

Install [uv](https://docs.astral.sh/uv/) and run these commands from the repository root in PowerShell or a macOS terminal. The initial dependency sync requires internet access. The `--offline` option below applies to uv. The desktop starts disconnected.

```sh
uv sync --locked --python 3.11
uv run --locked --offline python -m firomm
```

To isolate a profile, append `--profile "$env:LOCALAPPDATA\FiroPractice"` in PowerShell or `--profile "$HOME/Library/Application Support/FiroPractice"` on macOS. Keep profiles on a local disk outside cloud-synced folders.

1. Leave Observe selected and choose **Set limits**, **Preview orders**, then **Start**. Observe never fills. The initial 1,000 USDT includes FIRO valued at the starting midpoint. Selling that FIRO into the simulated bids costs fees and consumes depth, so marked equity starts slightly lower.
2. Choose **Stop and cancel bot orders**, then **New simulation** and **Protected range** to see simulated partial fills. A new simulation starts a separate virtual portfolio and retains the old journal.
3. To simulate a gradual sale or purchase, choose [Liquidation or Buyback](docs/operator.md#liquidation-and-buyback). Set the amount, duration, price limit and maximum share of visible depth. These strategies can finish with some or all of the target unfilled.
4. Press **F12** to stop all bot orders across the current profile. Check the Orders tab until reconciliation finishes. No stop sells your inventory.

For [live paper trading](docs/operator.md#live-prices), choose **MEXC** or **NonKYC**, then **Connect**. Public prices need no key. Choose **Compare** to monitor both books in Scanner without starting a strategy. **Read account** uses a dedicated read-only key from the [encrypted vault](docs/operator.md#encrypted-api-keys) for the connected venue. NonKYC public data was checked on the exchange. Private account tests used synthetic responses.

Read the [operator guide](docs/operator.md) for replay, safeguards, accounting and recovery. The [capability matrix](docs/capabilities.md) distinguishes venue documentation from fixture assumptions. See the [synthetic comparison](docs/simulation.md) and [decision log](docs/decisions.md) for evidence and limits.

## Validation

```sh
uv run --locked python -m unittest discover -v
uv run --locked ruff check firomm tests tools
uv run --locked ruff format --check firomm tests tools
uv run --locked python -m tests.simulation
git diff --check
git diff --cached --check
```

The Qt tests select the offscreen platform, run the actual single-writer worker in disposable profiles and deny Python sockets and DNS. The report command prints Markdown. Compare its output with `docs/simulation.md` or redirect to a separate file.

## Desktop builds

[GitHub Actions](https://github.com/reubenyap/firomm/actions/workflows/desktop.yml) runs the offline suite on Windows x64 and Apple silicon for pull requests to `main`, pushes to `main`, and version tags. For a one-off build, choose **Actions > Desktop builds > Run workflow** and select a branch. Each runner builds a native ZIP, extracts it and launches the packaged application offscreen with a disposable profile.

Open a successful run and download `FiroPaper-Windows-x64.zip`, `FiroPaper-macOS-arm64.zip` and `SHA256SUMS` from **Artifacts**. Compare `Get-FileHash -Algorithm SHA256 .\FiroPaper-Windows-x64.zip` in PowerShell with the Windows entry. On macOS, run `shasum -a 256 FiroPaper-macOS-arm64.zip` and compare the Mac entry. Extract the entire Windows folder before launching `FiroPaper.exe`. The Mac archive contains `FiroPaper.app`.

To uninstall, quit the desk and delete the extracted Windows folder or Mac app. Your [local profile](docs/operator.md), encrypted vault, exports and recordings remain on disk. Back up anything you need before removing them separately. Deleting a local key does not revoke it on the exchange.

## Code signing policy

**Current status.** Windows builds are unsigned while the project prepares its SignPath Foundation application. A checksum alone does not establish publisher identity. After approval, the credit for Windows releases signed through this program will be “Free code signing provided by [SignPath.io](https://signpath.io/), certificate by [SignPath Foundation](https://signpath.org/)”.

[@reubenyap](https://github.com/reubenyap) is the author, reviewer of outside contributions and signing approver. Team members must use multi-factor authentication on GitHub and SignPath. The approver checks the source changes, release tag, build and signing request before manually approving each signature. Only `FiroPaper/FiroPaper.exe` is submitted for Authenticode signing within the ZIP. Third-party DLLs are excluded from signing. See the [release procedure](docs/signing.md).

**Privacy policy.** The desk starts offline and sends no telemetry. Choosing **Connect** requests public prices from the selected exchange, or both in Compare mode. A connection can retry until disconnected. **Read account** sends the selected API key and signed read requests to that exchange. The secret stays local. See the privacy policies of [MEXC](https://www.mexc.com/privacypolicy) and [NonKYC](https://nonkyc.io/legal/privacy). The build service receives release artifacts, never your profile or vault.

### Prepare a release

After the intended commit passes on `main`, push a version tag such as `v0.4.1` matching the version in `pyproject.toml`. A push of a `vX.Y.Z` tag creates a **draft** GitHub release with both tested ZIPs and their checksums. Branch, pull request and manual builds only produce workflow artifacts. The draft job checks that the tag still points to the tested commit. It cannot publish a release automatically.

With signing enabled, the draft waits for SignPath approval and signature verification. Before publishing, review the source and dependency notices, test the final packages and confirm the signing status in the notes. The Mac build still needs Developer ID signing, notarization and stapling. If any archive changes, regenerate `SHA256SUMS` and update the draft.

### Build locally

Use a native 64-bit Python on Windows x64 or an Apple silicon Mac. The locked Qt wheels require macOS 14 or later. The current [cryptography dependency](https://cryptography.io/en/latest/changelog/#v49-0-0) no longer supports Intel Macs.

```sh
uv sync --locked --no-build --managed-python --python 3.11.15
uv run --locked --offline python tools/build_release.py
```

The ZIP goes in `dist/`. Move any previous ZIP of the same name before rebuilding. The packaging script uses a temporary PyInstaller specification and preserves other builds. On Windows it also excludes the unused TUIO plugin and native Qt Network DLL.
