# Changelog

All notable changes to this project. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
versions follow [SemVer](https://semver.org/). The version in `VERSION` is the single source.

## [1.0.0] - 2026-11-26

First public release. It is the combination of two privately developed pieces — a
collector (`v0.8.0`) and the panel page (`v0.9.1`) — packaged to run as one container.

### Added

- Collector: Hyperliquid websocket books (`l2` diff feed, ~0.5 s), trades, asset context,
  wallet position polling, wall detection, liquidation map, raw history recording.
- Read-only HTTP API: `/api/state`, `/api/liq`, `/api/healthz`. GET/HEAD only.
- Panel: four configurable market panes with a stitched fine/mid/wide ladder, walls coloured
  by size with "held for" tags, foldable small levels, and a liquidation page showing
  clusters by distance from mark with ±2 / ±5 / ±20 % ranges.
- `--serve PORT --static DIR`: the API and the static page in one process, so one container
  is enough.
- `[paths] require_sentinel` in the config, and `--require-sentinel` / `--no-require-sentinel`
  on the collector, so the data-disk safety check is a choice rather than a hardcoded rule.
- Optional Telegram alerts (wall approached, liquidation cluster near), off until a bot token
  and chat id are provided.
- Optional price-axis conversion for a second venue; disabled by default.
- 158 unit tests (Python) and 6 page-function tests (Node), plus a GitHub Actions workflow
  that runs both and builds the image.
