"""Fill past meso prices from gamebit's daily candles, once.

The watcher only records from the day it was deployed, so the candle chart
would start empty. This asks gamebit's chart endpoint once per server (14
requests, one second apart) and stores each past day as four samples
(app/services/meso_chart.backfill_daily). Days that already have samples and
today are skipped, so running it again adds nothing.

    .venv/bin/python scripts/backfill_meso_prices.py            # dry run
    .venv/bin/python scripts/backfill_meso_prices.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.boss.db import init_schema  # noqa: E402
from app.services import meso_chart  # noqa: E402
from app.tools import meso  # noqa: E402


async def main(apply: bool) -> None:
    init_schema()
    snap = await meso._fetch_gamebit()
    for server in snap["servers"]:
        rows = await meso.fetch_daily_candles(server["server_id"])
        days = [datetime.fromtimestamp(int(r["time"])).strftime("%m-%d") for r in rows if "time" in r]
        span = f"{days[0]}~{days[-1]}" if days else "-"
        if apply:
            added = await asyncio.to_thread(meso_chart.backfill_daily, server["name_ko"], rows)
            print(f"{server['name_ko']}: candles {len(rows)} ({span}), added {added} days")
        else:
            print(f"{server['name_ko']}: candles {len(rows)} ({span})")
        await asyncio.sleep(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    asyncio.run(main(ap.parse_args().apply))
