"""Download KMS potential option probabilities from Nexon's official probability page.

    .venv/bin/python scripts/fetch_cube_rates.py      # writes app/assets/maple_cube_rates.json

Source: the search box on https://maplestory.nexon.com/Guide/OtherProbability/cube/black
(and /addi), which posts to GetSearchProbList and returns an HTML table per line,
and /Soulpotential (GetSoulPotentialProbList) for the weapon soul potential.
Re-run it when Nexon changes the rates; the tier-up rates, pity counts and meso
costs live in app/services/maple_sim.py with their notice numbers.
"""

from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

URL = "https://maplestory.nexon.com/Guide/OtherProbability/cube/GetSearchProbList"
# Weapon soul potential (since 2026-09-17, Update/813): rates by tier and 증폭 단계 only.
SOUL_URL = "https://maplestory.nexon.com/Guide/OtherProbability/cube/GetSoulPotentialProbList"
METHODS = {"black": 5062010, "addi": 5062500}  # 잠재능력 재설정 = black rates, 에디셔널 재설정 = addi
PARTS = {1: "무기", 2: "엠블렘", 3: "보조무기", 4: "포스실드/소울링", 5: "방패", 6: "모자", 7: "상의",
         8: "한벌옷", 9: "하의", 10: "신발", 11: "장갑", 12: "망토", 13: "벨트", 14: "어깨장식",
         15: "얼굴장식", 16: "눈장식", 17: "귀고리", 18: "반지", 19: "펜던트", 20: "기계심장"}
LEVELS = {"120-200": 200, "201-250": 250}
OUT = Path(__file__).resolve().parent.parent / "app" / "assets" / "maple_cube_rates.json"


def fetch(cube: int, grade: int, part: int, lev: int) -> dict[str, list]:
    return _post(URL, dict(nCubeItemID=cube, nGrade=grade, nPartsType=part, nReqLev=lev))


def _post(url: str, form: dict) -> dict[str, list]:
    body = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": "Mozilla/5.0",
                                                          "X-Requested-With": "XMLHttpRequest"})
    text = urllib.request.urlopen(req, timeout=20).read().decode("utf-8")
    out = {}
    for i, table in re.findall(r'<table class="cube_data _(\d)">(.*?)</table>', text, re.S):
        rows = []
        for tr in re.findall(r"<tr>(.*?)</tr>", table, re.S):
            tds = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
                   for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(tds) == 2 and tds[1].endswith("%"):
                rows.append([tds[0], round(float(tds[1].rstrip("%")), 6)])
        out[f"l{i}"] = rows
    return out


def main() -> None:
    tables = {}
    for method, cube in METHODS.items():
        for grade in range(1, 5):
            for part in PARTS:
                for bracket, lev in LEVELS.items():
                    t = fetch(cube, grade, part, lev)
                    if all(t.get(k) for k in ("l1", "l2", "l3")):
                        tables[f"{method}|{grade}|{part}|{bracket}"] = t
                    time.sleep(0.25)
    for grade in range(1, 5):
        for stage in range(1, 5):
            t = _post(SOUL_URL, dict(nGrade=grade, nLevel=stage))
            if all(t.get(k) for k in ("l1", "l2", "l3")):
                tables[f"soul|{grade}|{stage}"] = t
            time.sleep(0.25)
    OUT.write_text(json.dumps({
        "source": "https://maplestory.nexon.com/Guide/OtherProbability/cube/black, /addi, /Soulpotential",
        "fetched": date.today().isoformat(),
        "parts": PARTS,
        "tables": tables,
    }, ensure_ascii=False, separators=(",", ":")))
    print(f"{len(tables)} tables -> {OUT} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
