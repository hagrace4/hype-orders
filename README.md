# hype-orders

[![ci](https://github.com/hagrace4/hype-orders/actions/workflows/ci.yml/badge.svg)](https://github.com/hagrace4/hype-orders/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python: 3.11+](https://img.shields.io/badge/python-3.11%2B-informational.svg)](pyproject.toml)

A self-hosted, read-only panel for [Hyperliquid](https://hyperliquid.xyz) perpetuals. It shows where
large resting orders sit, whether they hold or get pulled, and where other traders' positions would
be liquidated. It never trades, holds no keys, and signs nothing.

![Walls panel](docs/screenshots/walls.png)

Two pages and one JSON API:

- **Walls** (`/`) — four panes, each with a market dropdown. A pane is a ladder that stitches three
  book zooms together, tight steps near the mark and wider further out. Walls are colored by size,
  tagged with how long they have been sitting there, and listed in a recent-events feed
  (appeared / pulled / eaten). The pane count and the market in each pane are your choice; the
  defaults fill four panes from the market list.
- **Liquidations** (`/liquidations.html`) — for each market, public positions that would be
  liquidated at each price, bucketed by distance from the mark, with ranges at ±2%, ±5% and ±20%.

Everything shown comes from public on-chain data and Hyperliquid's public API. No account, no API
key, nothing to sign up for.

I built this for my own trading: I keep it open next to a chart on a second monitor. The defaults
are the index and oil markets I follow. Change them for whatever you follow; that is one config
block per market.

## Run it

```bash
git clone https://github.com/hagrace4/hype-orders.git
cd hype-orders
docker compose up -d --build
```

Open **http://localhost:8095/**.

The first state file takes 15–30 seconds to appear, because the collector needs a book snapshot and
a few trades first. Until then `/api/healthz` answers `503` and the page shows an offline banner
with the reason. That is the intended behavior, not a broken install.

```bash
curl -s localhost:8095/api/healthz     # {"ok": true, "data_age_s": 0.8, "version": "1.0.0"}
docker compose logs -f                 # collector log
docker compose down                    # stop; data stays in the `data` volume
```

There is no authentication. If you do not want it on your LAN, bind the port to
`127.0.0.1:8095:8095` in `compose.yml`. If you expose it to the internet, put a proxy with auth in
front of it.

## Running without Docker

Python 3.11 or newer, because the config parser is stdlib `tomllib`. The only dependency is
`websockets`.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e .

# collector, API and page in one process
hype-orders-collector --config config.toml --serve 8095 --static web/html
```

Paths in `config.toml` are relative to the working directory, so run from the repo root and
everything lands in `./data/`. The processes can also run separately:

```bash
hype-orders-collector --config config.toml          # collector only, writes data/state.json
hype-orders-api --port 8095 --state data/state.json --static web/html
```

## Configuring markets

One file, `config.toml`. The defaults watch four [builder-deployed](https://hyperliquid.gitbook.io/hyperliquid-docs)
index and oil perps on the `xyz` dex (SP500, XYZ100, CL, BRENTOIL) plus BTC from the main exchange.
Each market is one `[[markets]]` block:

```toml
[[markets]]
coin = "ETH"              # coin name exactly as the Hyperliquid API spells it
dex = ""                  # "" = main exchange, otherwise the builder-deployed dex name
wall_floor_usd = 500000   # a level smaller than this is never a wall
liq_alert_usd = 1000000   # liquidation clusters below this never alert
liq_show_usd = 100000    # smaller clusters get folded into one line on the panel
tier_usd = { mid = [1600000, 2200000], wide = [5000000, 7500000] }   # [medium, big] colors
```

Two settings decide whether a market is cheap to watch:

- **`liq`** — wallet polling and the liquidation map cost request weight, roughly two units per
  tracked position per minute. A market with tens of thousands of traders costs more than the whole
  budget, so set `liq = false`. The market keeps its book, walls and events and has no liquidation
  page. BTC ships that way.
- **`tier_usd`** — the size colors should come from the market you actually watch. Record a day of
  history, take the p50 and p90 of qualifying level sizes at each zoom, and use those. Without an
  entry a zoom falls back to `mid`, then to `[1e6, 5e6]`.

Comments in `config.toml` cover the rest. Restart the container after editing it.

### Rate limits

Hyperliquid allows 1200 request weight per minute per IP, and market data needs no key, so a second
key buys nothing. The collector splits that budget between wallet polling and book fallbacks
(`[limits]`) and enforces it: `positions_weight_per_min + book_weight_per_min` may not exceed
`weight_cap_per_min`, and the config refuses to load otherwise. Books come from the websocket diff
feed and cost no weight. If another program uses the same IP, lower `weight_cap_per_min`.

### Telegram alerts (optional)

Alerts stay off until you give the collector a bot token and a chat id:

```bash
printf '%s' '123456:ABC...' > data/telegram-token     # from @BotFather
chmod 600 data/telegram-token
hype-orders-telegram --config config.toml --detect-chat   # message the bot first, then run this
hype-orders-telegram --config config.toml --test
```

`[alerts]` sets what fires: a wall within `wall_alert_bps` of the price, a liquidation cluster within
`liq_alert_bps`, a cooldown per event, and a quiet window in your timezone.

### Second venue price axis (optional)

`[vest]` relabels prices on another venue's axis. The collector samples that venue's mark price
together with Hyperliquid's every few seconds, and the pages multiply by the ratio, so distances and
percentages stay the same and only the labels change.

It is disabled by default. It talks to one venue's undocumented API, so I would not count on it
staying up. Set `enabled = true` and fill in `[vest.pairs]` if you want it; nothing else depends on
it.

## HTTP API

The API is read-only by construction: `GET` and `HEAD` only, everything else gets `405`, and the
server never writes.

| Endpoint | Returns |
|---|---|
| `GET /api/state` | Full panel state: markets, books, walls, recent events, metrics. `503` until the first one is written. |
| `GET /api/liq` | Liquidation positions bucketed by price, plus how much open interest they cover. `503` until written. |
| `GET /api/healthz` | `{"ok", "data_age_s", "version"}` — `200` only while the feed is fresh, otherwise `503`. |

Freshness uses the older of the last websocket message and the state file's timestamp. The state
writer ticks every second even when the feed is dead, so the newer of the two would report a stalled
collector as healthy. Responses are `no-store`; a cached snapshot looks fresh when it is not.

## What it writes to disk

Everything is under `data/`:

| File | Contents |
|---|---|
| `state.json` | Current panel state, rewritten about once a second via atomic rename. |
| `liq.json` | Liquidation positions every ~10 s, for the liquidations page. |
| `wallets.db` | SQLite: wallets discovered from public trades, used for position polling. |
| `raw/YYYY-MM-DD/*.jsonl.gz` | Append-only gzip JSONL of every book, trade and position message. |

The raw history is replayable, so any number on the panel can be recomputed later. Recording pauses
by itself once the volume passes `[disk] stop`.

## How it works

One websocket connection for trades and asset context, one per book zoom for the `l2` diff feed, a
weight-limited REST client for wallet positions and book spot-checks, and a single state file that
the page polls. `docs/architecture.md` has the reasoning: why the books come from the diff feed
instead of REST polling, how wallet polling is scheduled, and why folded rows are keyed by price
range.

## Limits

- **Read-only.** No order placement, no keys, no signing. If you want to trade from a panel, this is
  the wrong project.
- **Public data only.** The liquidation map sees the positions the exchange reports publicly, which
  is a fraction of open interest. The page states the coverage it has.
- **One IP, one budget.** Bigger configurations are possible, but the free tier is the ceiling.
  `[limits]` is where you trade breadth for freshness.
- **No backtester.** The recorder captures what one would need. Building it is a separate job.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e .
python -m unittest discover -s tests -t . -v     # 146 tests, no network
for f in web/tests/*.js; do node "$f"; done      # page function tests, no browser needed
```

The tests use captured real API responses from `tests/fixtures/`, including a replay of the live `l2`
feed that rebuilds the book exactly. Behavioral changes need a `VERSION` bump and a `CHANGELOG.md`
section; tests check that `VERSION`, the changelog and `pyproject.toml` agree.

## License

MIT, see [LICENSE](LICENSE). Not affiliated with Hyperliquid.
