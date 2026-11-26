# Architecture and the decisions behind it

```
                 ┌──────────────────────────────┐
  Hyperliquid ──▶│ collector                    │──▶ data/state.json ──┐
   ws (l2,       │  books, trades, ctx          │──▶ data/liq.json  ──┤
   trades, ctx)  │  walls, liq map, alerts      │──▶ data/raw/...    │
                 └──────────────┬───────────────┘──▶ data/wallets.db  │
                                │ REST (weight-limited)              │
                 ┌──────────────▼───────────────┐                     │
                 │ read-only HTTP API (thread)  │◀────────────────────┘
                 │  /api/state /api/liq         │
                 │  /api/healthz  + static page │──▶ browser (polls 2 s)
                 └──────────────────────────────┘
```

One process, one port, one writer. The collector owns the network and the files; the HTTP layer only
reads them. That is why `--serve` can put the API and the page inside the collector with no
coordination: the API opens the same files the collector atomically renames.

## Books come from the websocket diff feed, not REST

The first version polled `l2Book` per market per zoom every three seconds. At three zooms and a few
markets that was about 480 weight per minute, and it still only sampled the book every three
seconds, which is too slow to see a wall appear.

Hyperliquid's `l2` websocket channel pushes a snapshot and then diffs about twice a second, at no
request weight. The cost is that a diff feed drifts if a message is missed, and it carries no order
counts. Three things handle that:

- each book is re-subscribed every 30 s, and a fresh snapshot is exact;
- one book at a time is spot-checked over REST and compared with the rebuilt one at the same block
  time; the result is in `state.collector.book_feed.checks_*`;
- a book that stops updating falls back to REST polling until its socket is back.

The socket is also the identity of the zoom. Book messages do not say which significant-figures
setting they were subscribed with, so each zoom gets its own connection.

## Wallet polling is a priority queue

The liquidation map needs each wallet's positions, and `clearinghouseState` costs two weight per
call. Demand always exceeds the budget: thousands of wallets appear in public trades and every one of
them costs weight to poll. First in, first out starves the wallets that matter.

So polling is scheduled by size and distance to liquidation. The biggest positions close to the mark
are checked most often, flat wallets once a day, and a wallet seen trading again is re-armed
immediately. `collector.wallet_schedule.near_oldest_s` is the health metric: the age of the oldest
near-liquidation check, healthy around two minutes. After a restart every known wallet is re-queued,
so the first hour looks slower than steady state.

## Walls are a threshold plus an age

A wall is a level worth at least `walls.mult` × the median level at that zoom, present continuously
for `walls.min_age_s`. Without the age rule every newly posted size flashes as a wall. Without the
median rule the threshold would have to be a fixed dollar number that means different things in
different markets. `wall_floor_usd` per market stops the ratio rule from calling a few cents a wall
in a thin book.

Deep, evenly priced books defeat a 5×-median rule, so BTC's size colors come from percentiles of the
level-size distribution instead.

## UI state is keyed by price, not by row

The ladder is rebuilt every two seconds. Anything remembered across refreshes has to be keyed by
something stable: which folds are open, scroll position, follow-price. Row indices are not stable
(the top levels reshuffle constantly) and coin names are not unique (two panes can show the same
market). So:

- opened folds are remembered as **price ranges**, shared by both sides of the book, plus a per-side
  "near price" switch;
- per-card state is keyed by **pane** (`p0..p3`), not by market.

The same refresh cycle is why the page never replaces a scroll container or a `<select>` element.
Swapping the element out leaves a wheel gesture attached to a detached node, and closes an open
dropdown. Cards update in place.

## Freshness is the producer's clock

Every timestamp on the page comes from the collector, not the browser, so a skewed local clock cannot
hide a dead feed. Dots go amber past 10 s and red past 30 s. `/api/healthz` uses the older of the
last websocket message and the state file's `generated_at`, because the state writer ticks every
second even when the feed is dead and would otherwise always look fresh.

## Conversion happens at render time

When a second venue's axis is enabled, the displayed price is Hyperliquid's price × factor. Factor,
fold keys, ladder steps and alert distances all stay in Hyperliquid prices; only the label changes.
That keeps every internal comparison in one coordinate system, and it is why the factor is sampled
from both mark prices at the same instant. It has to represent the same distance from price, not two
independent snapshots.

## What is deliberately not there

- **Alerts that fire by default.** Telegram is implemented but sends nothing without a token and a
  chat id, so a default install is silent.
- **The second-venue overlay.** It ships disabled: it depends on an undocumented API, and nothing
  core needs it.
- **A backtester.** The raw recorder captures what one needs. Building it is a separate project.
