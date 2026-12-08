"""Meso price history and candle charts.

Candles come from gamebit's own chart endpoint (app/tools/meso.chart_series,
`from_api`). The bot also keeps its own history as a fallback for when that
endpoint fails or changes: the feature watcher stores every server's price
every 10 minutes in `meso_price` (days before that were filled once with
scripts/backfill_meso_prices.py, `backfill_daily`).

Candles are built from those samples: hourly candles while there is less than
3 days of history, daily candles after that. Korean colours: up is red,
down is blue. Drawn with Pillow so the server needs no plotting package.
"""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

from app.boss.db import get_conn
from app.boss.utils.week import now_kst

MAIN_SERVERS = ("스카니아", "루나", "엘리시움")
KEEP_DAYS = 120
DAILY_AFTER = timedelta(days=3)
HOURLY_WINDOW = timedelta(hours=48)
DAILY_WINDOW = timedelta(days=30)
MIN_CANDLES = 3  # fewer than this is a flat line, not a chart


# ---------------------------------------------------------------- storage

def _kst(at: datetime | None = None) -> datetime:
    """Naive KST time (the table stores naive KST strings)."""
    at = at or now_kst()
    if at.tzinfo is not None:
        at = at.astimezone(now_kst().tzinfo).replace(tzinfo=None)
    return at


def record(servers: list[dict], at: datetime | None = None) -> None:
    """Store one sample per server ({"name_ko", "price_won_per_eok"})."""
    at = _kst(at)
    stamp = at.strftime("%Y-%m-%dT%H:%M:%S")
    rows = [(s["name_ko"], int(s["price_won_per_eok"]), stamp) for s in servers
            if s.get("name_ko") and s.get("price_won_per_eok")]
    if not rows:
        return
    cutoff = (at - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    with get_conn() as conn:
        conn.executemany("INSERT INTO meso_price(server, price, at) VALUES (?, ?, ?)", rows)
        conn.execute("DELETE FROM meso_price WHERE at < ?", (cutoff,))


def backfill_daily(server: str, rows: list[dict], today: datetime | None = None) -> int:
    """Store gamebit daily candles ({"time": KST midnight epoch, "open", "high", "low",
    "close"}) as four samples per day. Today and days that already have samples are
    skipped, so the watcher's own data always wins. Returns the number of days added."""
    today_s = _kst(today).strftime("%Y-%m-%d")
    with get_conn() as conn:
        have = {r[0] for r in conn.execute(
            "SELECT DISTINCT substr(at, 1, 10) FROM meso_price WHERE server = ?", (server,))}
    batch, added = [], 0
    for row in rows:
        try:
            day = _kst(datetime.fromtimestamp(int(row["time"]), now_kst().tzinfo))
            o, h, lo, c = (round(float(row[k])) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        key = day.strftime("%Y-%m-%d")
        if key >= today_s or key in have:
            continue
        # candles() keeps the first and last sample as open/close, max/min as high/low.
        for hour, price in ((0, o), (8, h), (16, lo), (23, c)):
            batch.append((server, price, f"{key}T{hour:02d}:00:00"))
        added += 1
    if batch:
        with get_conn() as conn:
            conn.executemany("INSERT INTO meso_price(server, price, at) VALUES (?, ?, ?)", batch)
    return added


def history(server: str, since: datetime) -> list[tuple[datetime, int]]:
    since = _kst(since)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT at, price FROM meso_price WHERE server = ? AND at >= ? ORDER BY at",
            (server, since.strftime("%Y-%m-%dT%H:%M:%S")),
        ).fetchall()
    return [(datetime.fromisoformat(r["at"]), int(r["price"])) for r in rows]


# ---------------------------------------------------------------- candles

@dataclass
class Candle:
    start: datetime
    open: int
    high: int
    low: int
    close: int


def candles(samples: list[tuple[datetime, int]], daily: bool) -> list[Candle]:
    out: list[Candle] = []
    for at, price in samples:
        start = (at.replace(hour=0, minute=0, second=0, microsecond=0) if daily
                 else at.replace(minute=0, second=0, microsecond=0))
        if out and out[-1].start == start:
            c = out[-1]
            c.high, c.low, c.close = max(c.high, price), min(c.low, price), price
        else:
            out.append(Candle(start, price, price, price, price))
    return out


HOURLY_COUNT, DAILY_COUNT = 48, 30


def server_candles(server: str, now: datetime | None = None,
                   daily: bool | None = None) -> tuple[list[Candle], bool]:
    """(candles, daily) for one server from the bot's own samples. With daily=None the
    period follows how much history exists (the fallback when gamebit's chart fails)."""
    now = _kst(now)
    samples = history(server, now - DAILY_WINDOW)
    if daily is None:
        daily = bool(samples) and now - samples[0][0] >= DAILY_AFTER
    if not daily:
        samples = [s for s in samples if s[0] >= now - HOURLY_WINDOW]
    return candles(samples, daily), daily


def from_api(rows: list[dict], daily: bool) -> list[Candle]:
    """Gamebit chart rows ({"time": epoch, "open", "high", "low", "close"}), newest last,
    trimmed to what one panel shows."""
    out = []
    for row in rows:
        try:
            start = _kst(datetime.fromtimestamp(int(row["time"]), now_kst().tzinfo))
            o, h, lo, c = (round(float(row[k])) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        out.append(Candle(start, o, h, lo, c))
    out.sort(key=lambda c: c.start)
    return out[-(DAILY_COUNT if daily else HOURLY_COUNT):]


# ---------------------------------------------------------------- drawing

_FONT_FILES = (
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
     "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    ("/System/Library/Fonts/AppleSDGothicNeo.ttc", "/System/Library/Fonts/AppleSDGothicNeo.ttc"),
)
_fonts: dict[tuple[int, bool], ImageFont.ImageFont] = {}


def _font(size: int, bold: bool = False):
    key = (size, bold)
    if key in _fonts:
        return _fonts[key]
    font = None
    for regular, heavy in _FONT_FILES:
        path = heavy if bold else regular
        for index in range(5):  # Noto CJK keeps KR at a non-zero index
            try:
                f = ImageFont.truetype(path, size, index=index)
            except OSError:
                break
            if font is None:
                font = f
            if "KR" in " ".join(f.getname()) or "Gothic" in " ".join(f.getname()):
                font = f
                break
        if font is not None:
            break
    _fonts[key] = font or ImageFont.load_default(size)
    return _fonts[key]


BG = (255, 255, 255)
INK = (34, 34, 34)
MUTED = (130, 130, 130)
GRID = (232, 232, 232)
UP = (226, 52, 52)
DOWN = (36, 104, 214)
FLAT = (120, 120, 120)

WIDTH = 900
PANEL_H = 300
PAD_L, PAD_R, PAD_T, PAD_B = 24, 84, 64, 36


def _won(v: float) -> str:
    return f"{round(v):,}"


def _draw_panel(d: ImageDraw.ImageDraw, top: int, server: str, info: dict | None,
                series: list[Candle], daily: bool) -> None:
    rate = (info or {}).get("change_percent")
    price = (info or {}).get("price_won_per_eok") or (series[-1].close if series else None)
    d.text((PAD_L, top + 14), server, font=_font(24, True), fill=INK)
    x = PAD_L + d.textlength(server, font=_font(24, True)) + 14
    if price:
        d.text((x, top + 18), f"{_won(price)}원", font=_font(20, True), fill=INK)
        x += d.textlength(f"{_won(price)}원", font=_font(20, True)) + 10
    if rate is not None:
        color = UP if rate > 0 else DOWN if rate < 0 else FLAT
        mark = "▲" if rate > 0 else "▼" if rate < 0 else "-"
        d.text((x, top + 21), f"{mark}{abs(rate):.2f}%", font=_font(16), fill=color)
    period = "일봉" if daily else "1시간봉"
    label = f"{period} · 1억 메소당 원"
    d.text((WIDTH - PAD_R + 70 - d.textlength(label, font=_font(14)), top + 22), label,
           font=_font(14), fill=MUTED)

    left, right = PAD_L, WIDTH - PAD_R
    y0, y1 = top + PAD_T, top + PANEL_H - PAD_B
    if len(series) < MIN_CANDLES:
        msg = "시세 기록을 모으는 중이야"
        d.text(((left + right - d.textlength(msg, font=_font(16))) / 2, (y0 + y1) / 2 - 10), msg,
               font=_font(16), fill=MUTED)
        return

    hi = max(c.high for c in series)
    lo = min(c.low for c in series)
    span = max(hi - lo, max(hi * 0.01, 1))
    hi, lo = hi + span * 0.1, lo - span * 0.1

    def y(v: float) -> float:
        return y1 - (v - lo) / (hi - lo) * (y1 - y0)

    for i in range(5):
        v = lo + (hi - lo) * i / 4
        gy = y(v)
        d.line([(left, gy), (right, gy)], fill=GRID, width=1)
        d.text((right + 8, gy - 9), _won(v), font=_font(13), fill=MUTED)

    slots = max(len(series), 12)
    step = (right - left) / slots
    body = max(3, min(step * 0.6, 28))
    offset = left + (slots - len(series)) * step  # newest candle on the right
    tick_every = max(1, len(series) // 6)
    for i, c in enumerate(series):
        cx = offset + step * (i + 0.5)
        color = UP if c.close > c.open else DOWN if c.close < c.open else FLAT
        d.line([(cx, y(c.high)), (cx, y(c.low))], fill=color, width=1)
        top_y, bot_y = sorted((y(c.open), y(c.close)))
        d.rectangle([cx - body / 2, top_y, cx + body / 2, max(bot_y, top_y + 1)], fill=color)
        if (len(series) - 1 - i) % tick_every == 0:
            t = c.start.strftime("%m/%d") if daily else c.start.strftime("%d일 %H시")
            d.text((cx - d.textlength(t, font=_font(12)) / 2, y1 + 8), t, font=_font(12), fill=MUTED)


def render(servers: list[str], infos: dict[str, dict], snapshot_label: str | None = None,
           now: datetime | None = None,
           series: dict[str, tuple[list[Candle], bool]] | None = None) -> str | None:
    """PNG (base64) with one candle panel per server, or None until some server has
    MIN_CANDLES candles. `series` (server -> (candles, daily)) comes from gamebit's chart;
    servers missing from it are drawn from the bot's own samples."""
    series = series or {}
    panels = [(s, *(series.get(s) or server_candles(s, now))) for s in servers]
    if not any(len(series) >= MIN_CANDLES for _, series, _ in panels):
        return None
    footer_h = 34
    img = Image.new("RGB", (WIDTH, PANEL_H * len(panels) + footer_h), BG)
    d = ImageDraw.Draw(img)
    for i, (server, series, daily) in enumerate(panels):
        top = i * PANEL_H
        if i:
            d.line([(PAD_L, top), (WIDTH - PAD_L, top)], fill=GRID, width=2)
        _draw_panel(d, top, server, infos.get(server), series, daily)
    stamp = _kst(now).strftime("%Y-%m-%d %H:%M")
    note = f"게임비트 기준 · {stamp}" + (f" (변동률 {snapshot_label})" if snapshot_label else "")
    d.text((PAD_L, PANEL_H * len(panels) + 8), note, font=_font(13), fill=MUTED)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode()


__all__ = ["MAIN_SERVERS", "Candle", "backfill_daily", "candles", "from_api", "history", "record",
           "render", "server_candles"]
