# us-market-heatmap

A zero-dependency Python web server and AI market-briefing pipeline for tracking US equities, sector/ETF exposure, and automated daily/weekly post-close reports.

## Architecture

- **`server.py` (Python stdlib only — runnable with `python3 -I`):**
  - Serves an interactive dark-theme US market heatmap and portfolio tracker (`static/index.html`, `static/style.css`, `static/app.js`).
  - Splits authentication across two ports: a public password-protected port (`8787`, PBKDF2-SHA256 600k iterations, brute-force lockout, Tailscale Funnel compatible) and a localhost-only setup port (`8788`, `127.0.0.1` only) for setting or rotating the password.
  - Fetches live quotes, FX rates, ETF breakdowns, and recent headlines with bounded TTL caching and stale-data warnings.
- **`report_job.py` + `codex_automation.py`:**
  - Detects when the latest US regular trading session (New York time) has closed and settled.
  - Gathers market moves, watchlist/holding deltas, and English news headlines into structured inputs.
  - Runs an ephemeral Codex CLI session (`codex_automation.py`) inside a private temporary directory with strict JSON schema validation to generate daily close summaries, Friday weekly recaps, and Sunday week-ahead previews.
  - Strictly read-only with respect to brokerages (no order placement, transfer, or credential handling).

## Quick Start

```bash
# 1. Copy the sample holdings file
cp data/holdings.sample.json data/holdings.json

# 2. Start the server (standard library only, no pip install needed)
python3 -I server.py

# 3. Set your initial password on the localhost-only setup port
#    Open http://127.0.0.1:8788 in your browser, then log in at http://127.0.0.1:8787
```

### Running the AI Report Pipeline (Optional)

```bash
# Dry-run: gather quotes and headlines without invoking a model
python3 report_job.py --dry

# Generate a daily close report for the latest finished US session
python3 report_job.py --force
```

## Configuration (Environment Variables)

- `HEATMAP_DATA` — Data directory path (default: `./data`)
- `HEATMAP_PORT` — Public web port (default: `8787`)
- `HEATMAP_SETUP_PORT` — Localhost-only password setup port (default: `8788`)

## License

MIT
EOF