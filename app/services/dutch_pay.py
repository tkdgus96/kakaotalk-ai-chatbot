"""Split a bill (receipt photo or a given total) and track who has paid back."""

from __future__ import annotations

import json
import math
import re

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import now_kst
from app.dependencies import logger

RECEIPT_PROMPT = (
    "이 사진이 영수증이면 결제 총액을 읽어라. 할인·봉사료가 있으면 최종 결제 금액 기준.\n"
    'JSON 한 줄로만 답해라: {"is_receipt": true/false, "store": "가게 이름", "total": 숫자(원)}'
)


def split_amount(total: int, people: int, unit: int = 10) -> int:
    """Per-person share rounded up to `unit` won, so the payer is never short."""
    if people <= 0:
        raise ValueError("people must be positive")
    return int(math.ceil(total / people / unit) * unit)


def parse_receipt(raw: str) -> dict | None:
    match = re.search(r"\{.*\}", raw or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    total = data.get("total")
    if isinstance(total, str):
        total = re.sub(r"[^\d]", "", total)
    try:
        total = int(float(total or 0))
    except (TypeError, ValueError):
        return None
    if not data.get("is_receipt") or total <= 0:
        return None
    return {"store": str(data.get("store") or "").strip()[:40], "total": total}


async def read_receipt(url: str) -> dict | None:
    from app.services.image_service import describe_image

    try:
        raw = await describe_image(url, RECEIPT_PROMPT)
    except Exception as e:
        logger.warning("receipt read failed: %s", e)
        return None
    return parse_receipt(raw or "")


def create_bill(room_id: int, created_by: str, title: str, total: int, payer: str, members: list[str]) -> dict:
    members = list(dict.fromkeys(m.strip() for m in members if m and m.strip()))
    if payer not in members:
        members.insert(0, payer)
    per = split_amount(total, len(members))
    now = now_kst().isoformat()
    init_schema()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO dutch_pay (room_id, title, total, payer, members, per_person, paid, status,
                                   created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
            """,
            (room_id, title, total, payer, json.dumps(members, ensure_ascii=False), per,
             json.dumps([payer], ensure_ascii=False), created_by, now, now),
        )
        bill_id = int(cur.lastrowid)
    return {"id": bill_id, "title": title, "total": total, "payer": payer, "members": members, "per_person": per,
            "paid": [payer]}


def _load(room_id: int, bill_id: int) -> dict | None:
    init_schema()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM dutch_pay WHERE id=? AND room_id=?", (bill_id, room_id)).fetchone()
    if not row:
        return None
    bill = {k: row[k] for k in row.keys()}
    bill["members"] = json.loads(bill["members"])
    bill["paid"] = json.loads(bill["paid"])
    return bill


def format_bill(bill: dict) -> str:
    unpaid = [m for m in bill["members"] if m not in bill["paid"]]
    lines = [
        f"[더치페이 #{bill['id']}] {bill['title']}",
        f"총 {bill['total']:,}원 / {len(bill['members'])}명 = 1인 {bill['per_person']:,}원",
        f"받을 사람: {bill['payer']}",
    ]
    if unpaid:
        lines.append(f"아직 안 보낸 사람: {', '.join(unpaid)}")
        lines.append(f"보냈으면: !더치완료 {bill['id']} 이름")
    else:
        lines.append("모두 정산 완료!")
    return "\n".join(lines)


def mark_paid(room_id: int, bill_id: int, names: list[str]) -> str:
    bill = _load(room_id, bill_id)
    if not bill:
        return "그 번호의 더치페이를 찾지 못했어요. !더치목록으로 확인해 주세요."
    unknown = [n for n in names if n not in bill["members"]]
    for n in names:
        if n in bill["members"] and n not in bill["paid"]:
            bill["paid"].append(n)
    done = all(m in bill["paid"] for m in bill["members"])
    with get_conn() as conn:
        conn.execute(
            "UPDATE dutch_pay SET paid=?, status=?, updated_at=? WHERE id=?",
            (json.dumps(bill["paid"], ensure_ascii=False), "DONE" if done else "OPEN", now_kst().isoformat(), bill_id),
        )
    text = format_bill(bill)
    if unknown:
        text += f"\n(참여자가 아닌 이름은 건너뛰었어요: {', '.join(unknown)})"
    return text


def list_open(room_id: int) -> str:
    init_schema()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM dutch_pay WHERE room_id=? AND status='OPEN' ORDER BY id DESC LIMIT 5", (room_id,)
        ).fetchall()
    if not rows:
        return "정산이 남은 더치페이가 없어요."
    return "\n\n".join(format_bill(_load(room_id, r["id"])) for r in rows)


DUTCH_COMMANDS = {"!더치목록", "!더치완료"}


def handle_dutch_command(room_id: int, sender: str, name: str, args: list[str]) -> str | None:
    if name == "!더치목록":
        return list_open(room_id)
    if name == "!더치완료":
        if not args or not args[0].lstrip("#").isdigit():
            return "사용법: !더치완료 [번호] [이름 ...] (이름을 빼면 본인)"
        return mark_paid(room_id, int(args[0].lstrip("#")), args[1:] or [sender])
    return None
