# FIRO Paper Desk

A FIRO/USDT paper trading app for Windows and macOS. It opens offline with three synthetic books and the Observe template. Eligible users can opt into MEXC or NonKYC prices, inspect a read-only account snapshot or compare the two markets. All strategy orders, fills and funds are simulated.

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
uv run --locked ruff check firomm tests
uv run --locked ruff format --check firomm tests
uv run --locked python -m tests.simulation
git diff --check
git diff --cached --check
```

The Qt tests select the offscreen platform, run the actual single-writer worker in disposable profiles and deny Python sockets and DNS. The report command prints Markdown. Compare its output with `docs/simulation.md` or redirect to a separate file.

## Build locally

Run the sync command first. Run PyInstaller on each target OS with a native Python interpreter for the desired architecture. Use a fresh output directory for each build.

On macOS, build the app bundle with this command.

```sh
uv run --locked pyinstaller --clean --windowed --onedir --name FiroPaper --add-data "firomm/presets.v1.json:firomm" --add-data "firomm/fixtures/spot.v1.json:firomm/fixtures" --exclude-module PySide6.QtNetwork firomm/__main__.py
```

On Windows, excluding the QtNetwork Python binding still collects an unused TUIO touch plugin and its native networking library. These PowerShell commands generate a local build specification and filter out both native files before packaging. Run them from the repository root in a fresh checkout. They replace the generated `FiroPaper.spec`.

```powershell
uv run --locked --offline pyi-makespec --windowed --onedir --name FiroPaper --add-data "firomm/presets.v1.json:firomm" --add-data "firomm/fixtures/spot.v1.json:firomm/fixtures" --exclude-module PySide6.QtNetwork firomm/__main__.py
if ($LASTEXITCODE) {throw 'No Windows build specification'}
$spec = Get-Content -Raw -LiteralPath 'FiroPaper.spec'
$filter = "a.binaries = [row for row in a.binaries if not row[0].lower().endswith(('qtuiotouchplugin.dll', 'qt6network.dll'))]"
$spec.Replace('pyz = PYZ(a.pure)', "$filter`npyz = PYZ(a.pure)") | Set-Content -LiteralPath 'FiroPaper.spec' -Encoding utf8
uv run --locked --offline pyinstaller --log-level WARN --noconfirm FiroPaper.spec
```

Windows produces `dist/FiroPaper/FiroPaper.exe`. Keep the remaining directory together. Start it with `.\dist\FiroPaper\FiroPaper.exe` in PowerShell. On macOS run `open dist/FiroPaper.app`. The command above builds a local development package. Before public distribution, review Qt and other dependency licenses, include the applicable notices, sign Windows builds and use Developer ID signing, notarization and stapling on macOS. No distributor identity or signing credentials are used here.
