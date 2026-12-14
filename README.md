# FIRO Paper Desk

A native, offline FIRO/USDT simulator for Windows and macOS. The first screen shows **PAPER**, three synthetic order books and the Observe template. Nothing is sent to an exchange. No keys, wallets, accounts or hosted services are needed.

## Run from source

Install [uv](https://docs.astral.sh/uv/) and run these commands from the repository root in PowerShell or a macOS terminal. The initial dependency sync requires internet access. The application runs offline.

```sh
uv sync --locked --python 3.11
uv run --locked --offline python -m firomm
```

To isolate a profile, append `--profile "$env:LOCALAPPDATA\FiroPractice"` in PowerShell or `--profile "$HOME/Library/Application Support/FiroPractice"` on macOS. Keep profiles on a local disk outside cloud-synced folders.

1. Leave Observe selected and choose **Set limits**, **Preview orders**, then **Start**. Observe never fills. The initial 1,000 USDT includes FIRO valued at the starting midpoint. Selling that FIRO into the simulated bids costs fees and consumes depth, so marked equity starts slightly lower.
2. Choose **Stop and cancel bot orders**, then **New simulation** and **Protected range** to see simulated partial fills. A new simulation starts a separate virtual portfolio and retains the old journal.
3. Press **F12** to stop all bot orders across the current profile. Check the Orders tab until reconciliation finishes. No stop sells your inventory.

The **API keys** button opens an optional [encrypted local vault](docs/operator.md#encrypted-api-keys). It uses a separate passphrase. The paper simulator cannot access, validate or send the stored entries. Leave the vault empty for practice.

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

```sh
uv run --locked pyinstaller --clean --windowed --onedir --name FiroPaper --add-data "firomm/presets.v1.json:firomm" --add-data "firomm/fixtures/spot.v1.json:firomm/fixtures" --exclude-module PySide6.QtNetwork firomm/__main__.py
```

Windows produces `dist/FiroPaper/FiroPaper.exe`. Keep the entire directory together. Start it with `.\dist\FiroPaper\FiroPaper.exe` in PowerShell. On macOS run `open dist/FiroPaper.app`. The command above builds a local development package. Before public distribution, review Qt and other dependency licenses, include the applicable notices, sign Windows builds and use Developer ID signing, notarization and stapling on macOS. No distributor identity or signing credentials are used here.
