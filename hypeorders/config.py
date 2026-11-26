"""Load and validate the tracker's single config file (TOML, stdlib tomllib)."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import time
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Market:
    coin: str
    dex: str
    wall_floor_usd: float
    liq_alert_usd: float
    tier_usd: dict = None   # panel size colour per zoom: {"fine"|"mid"|"wide": (medium, big)}
    liq_show_usd: float = 100_000                             # panel: hide smaller clusters
    liq: bool = True        # wallet polling + liquidation map (False: book and walls only, e.g. BTC)
    alerts: bool = True     # Telegram alerts for this market


@dataclass(frozen=True)
class Vest:
    enabled: bool = False
    url: str = ""
    timeout_s: float = 8.0
    refresh_s: float = 15.0
    max_basis_bps: float = 100.0
    pairs: dict = field(default_factory=dict)   # HL coin -> Vest symbol


@dataclass(frozen=True)
class Config:
    markets: list[Market]
    zooms: dict[str, int | None]
    wall_mult: float
    wall_min_age_s: int
    wall_alert_bps: float
    liq_bucket_bps: float
    liq_range_bps: float
    liq_alert_bps: float
    cooldown_s: int
    quiet_start: time
    quiet_end: time
    tz: ZoneInfo
    weight_cap_per_min: int
    positions_weight_per_min: int
    book_weight_per_min: int
    book_poll_s: float       # fallback REST poll cadence
    book_resnap_s: float
    book_check_s: float
    book_stale_s: float
    book_record_s: float
    data_dir: str
    state_path: str
    state_db: str
    token_file: str
    chat_file: str
    panel_url: str
    api_url: str
    ws_url: str
    disk_warn: float
    disk_stop: float
    alert_zooms: list[str]
    vest: Vest = Vest()
    require_sentinel: bool = True   # refuse to record into data_dir unless the sentinel exists

    def market(self, coin: str) -> Market:
        for m in self.markets:
            if m.coin == coin:
                return m
        raise KeyError(coin)


def _hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def _tiers(raw: dict, zooms: dict, coin: str) -> dict:
    """Per-zoom (medium, big) wall sizes; a zoom without its own entry uses mid's, then a default."""
    out = {}
    for z in zooms:
        pair = raw.get(z) or raw.get("mid") or (1_000_000, 5_000_000)
        t = tuple(float(x) for x in pair)
        if len(t) != 2 or not 0 < t[0] < t[1]:
            raise ValueError(f"config: {coin} tier_usd.{z} must be [medium, big] with 0 < medium < big")
        out[z] = t
    return out


def _vest(raw: dict | None) -> Vest:
    if not raw:
        return Vest()
    return Vest(enabled=bool(raw.get("enabled", False)), url=str(raw.get("url", "")),
                timeout_s=float(raw.get("timeout_s", 8)), refresh_s=float(raw.get("refresh_s", 15)),
                max_basis_bps=float(raw.get("max_basis_bps", 100)), pairs=dict(raw.get("pairs", {})))


def load_config(path: str) -> Config:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)

    zooms_raw = raw["zooms"]
    # TOML has no null: 0 means "full precision" (no nSigFigs on the request).
    zooms = {name: (None if int(v) == 0 else int(v)) for name, v in zooms_raw.items()}

    markets = [Market(coin=m["coin"], dex=m["dex"], wall_floor_usd=float(m["wall_floor_usd"]),
                      liq_alert_usd=float(m["liq_alert_usd"]),
                      tier_usd=_tiers(m.get("tier_usd", {}), zooms, m["coin"]),
                      liq_show_usd=float(m.get("liq_show_usd", 100_000)),
                      liq=bool(m.get("liq", True)), alerts=bool(m.get("alerts", True))) for m in raw["markets"]]
    if not markets:
        raise ValueError("config: no markets")

    walls, liq, alerts, limits, paths, disk = (raw["walls"], raw["liq"], raw["alerts"],
                                               raw["limits"], raw["paths"], raw["disk"])
    cfg = Config(
        markets=markets,
        zooms=zooms,
        wall_mult=float(walls["mult"]),
        wall_min_age_s=int(walls["min_age_s"]),
        wall_alert_bps=float(alerts["wall_alert_bps"]),
        liq_bucket_bps=float(liq["bucket_bps"]),
        liq_range_bps=float(liq["range_bps"]),
        liq_alert_bps=float(alerts["liq_alert_bps"]),
        cooldown_s=int(alerts["cooldown_s"]),
        quiet_start=_hhmm(alerts["quiet_start"]),
        quiet_end=_hhmm(alerts["quiet_end"]),
        tz=ZoneInfo(alerts["tz"]),
        weight_cap_per_min=int(limits["weight_cap_per_min"]),
        positions_weight_per_min=int(limits["positions_weight_per_min"]),
        book_weight_per_min=int(limits["book_weight_per_min"]),
        book_poll_s=float(raw["book_feed"]["fallback_poll_s"]),
        book_resnap_s=float(raw["book_feed"]["resnap_s"]),
        book_check_s=float(raw["book_feed"]["check_s"]),
        book_stale_s=float(raw["book_feed"]["stale_s"]),
        book_record_s=float(raw["book_feed"]["record_s"]),
        data_dir=paths["data_dir"],
        state_path=paths["state_path"],
        state_db=paths["state_db"],
        token_file=paths["token_file"],
        chat_file=paths["chat_file"],
        panel_url=raw["panel_url"],
        api_url=raw["api_url"],
        ws_url=raw["ws_url"],
        disk_warn=float(disk["warn"]),
        disk_stop=float(disk["stop"]),
        alert_zooms=list(alerts["alert_zooms"]),
        vest=_vest(raw.get("vest")),
        require_sentinel=bool(paths.get("require_sentinel", True)),
    )

    if cfg.positions_weight_per_min + cfg.book_weight_per_min > cfg.weight_cap_per_min:
        raise ValueError(f"config: positions_weight_per_min {cfg.positions_weight_per_min} + book_weight_per_min "
                         f"{cfg.book_weight_per_min} exceeds weight_cap_per_min {cfg.weight_cap_per_min}")
    if cfg.book_poll_s < 1 or cfg.book_check_s < 1 or cfg.book_resnap_s < 5:
        raise ValueError("config: book_feed fallback_poll_s/check_s must be >= 1 s and resnap_s >= 5 s")
    if cfg.book_stale_s <= cfg.book_resnap_s:
        raise ValueError(f"config: book_feed.stale_s {cfg.book_stale_s} must exceed resnap_s {cfg.book_resnap_s}: "
                         "a quiet book only refreshes at each resnap")
    unknown = [z for z in cfg.alert_zooms if z not in cfg.zooms]
    if unknown:
        raise ValueError(f"config: alert_zooms {unknown} not in zooms {sorted(cfg.zooms)}")
    if not 0 < cfg.disk_warn < cfg.disk_stop <= 1:
        raise ValueError("config: need 0 < disk.warn < disk.stop <= 1")
    unknown = [c for c in cfg.vest.pairs if c not in {m.coin for m in cfg.markets}]
    if unknown:
        raise ValueError(f"config: vest.pairs {unknown} are not markets")
    if cfg.vest.enabled and (not cfg.vest.url or cfg.vest.refresh_s < 5):
        raise ValueError("config: vest needs a url and refresh_s >= 5 s")
    return cfg
