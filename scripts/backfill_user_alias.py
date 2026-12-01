"""One-shot backfill: reclaim per-user facts stranded under older nicknames.

WHY: this room's members keep their body weight in their KakaoTalk nickname and
edit it daily, so one person shows up as many `sender` strings ("곧 유부남(79.76)"
… "곧 유부남(71.75)" — 20 of them). Facts in the Chroma `user_profile` collection
were keyed on that nickname, so everything learned before a rename became
unreachable. Going forward `app/user_identity.py` fixes this properly with the
stable Iris `user_id` + the `user_alias` table; this script is only for history
that predates it.

HEURISTIC — READ THIS: identity here is guessed by stripping a trailing weight
suffix — `(79.76)`, `(70)`, `[68.2]`, `-71.75kg` — and treating equal remainders
as the same person. That is a guess, not a fact:
  - two different people with the same base nickname would be merged (false
    positive → one person's dietary constraints leak onto another);
  - someone who changed the base part of their nickname too ("곧 유부남(79)" →
    "유부남됨(78)") will NOT be grouped (false negative).
Read the dry-run output and make sure every group is really one person before
using --apply.

WHAT --apply DOES: for each group it looks for a stable user_id already known
for any nickname in the group (from `user_alias`, i.e. the person has spoken at
least once since the Iris user_id rollout). If found, it
  1) inserts the group's other nicknames into `user_alias` for that user_id, so
     normal lookups start covering the legacy facts, and
  2) stamps `user_key` onto those legacy Chroma facts.
Groups with no known user_id are reported and skipped — there is no id to
attach them to yet, so re-run after those members have spoken once.

Usage:
    .venv/bin/python -m scripts.backfill_user_alias                 # dry-run
    .venv/bin/python -m scripts.backfill_user_alias --room-id 12345
    .venv/bin/python -m scripts.backfill_user_alias --apply
"""

from __future__ import annotations

import argparse
import re
from collections import defaultdict

from app.boss.db import get_conn
from app.boss.utils.week import now_kst

# Trailing weight-ish suffix: "(79.76)", " (70)", "[68.2]", "-71.75kg", " 79.8kg".
_WEIGHT_SUFFIX = re.compile(
    r"[\s_\-~]*(?:[(\[{]\s*\d{1,3}(?:[.,]\d+)?\s*(?:kg|KG|㎏)?\s*[)\]}]"
    r"|\d{1,3}(?:[.,]\d+)?\s*(?:kg|KG|㎏))\s*$"
)


def base_nickname(sender: str) -> str:
    """Nickname with a trailing weight suffix removed (repeatedly, e.g. "a(70)(69)")."""
    name = (sender or "").strip()
    while True:
        stripped = _WEIGHT_SUFFIX.sub("", name).strip()
        if stripped == name:
            return name
        name = stripped or name
        if not stripped:
            return name


def _senders_from_chat_log(room_id: int | None) -> dict[int, set[str]]:
    """Room senders seen in the FTS chat log (room_id is TEXT in that table)."""
    out: dict[int, set[str]] = defaultdict(set)
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT room_id, sender FROM chat_log_fts"
            ).fetchall()
    except Exception as e:
        print(f"[warn] chat_log_fts unavailable: {e}")
        return out
    for row in rows:
        try:
            rid = int(row["room_id"])
        except (TypeError, ValueError):
            continue
        if room_id is not None and rid != room_id:
            continue
        if row["sender"]:
            out[rid].add(str(row["sender"]))
    return out


def _senders_from_chroma(room_id: int | None) -> tuple[dict[int, set[str]], dict]:
    """Senders that actually own facts, plus the raw fact rows for --apply."""
    from app.dependencies import user_profile_store

    res = user_profile_store._collection.get(include=["metadatas"], limit=100000)
    out: dict[int, set[str]] = defaultdict(set)
    for meta in res.get("metadatas") or []:
        meta = meta or {}
        try:
            rid = int(meta.get("room_id"))
        except (TypeError, ValueError):
            continue
        if room_id is not None and rid != room_id:
            continue
        if meta.get("sender"):
            out[rid].add(str(meta["sender"]))
    return out, res


def _known_user_ids(room_id: int) -> dict[str, int]:
    """nickname -> user_id, from the alias history written by the live path."""
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT sender, user_id FROM user_alias WHERE room_id=?", (room_id,)
            ).fetchall()
        return {str(r["sender"]): int(r["user_id"]) for r in rows if r["sender"]}
    except Exception:
        return {}


def _group(senders: set[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = defaultdict(list)
    for sender in senders:
        groups[base_nickname(sender)].append(sender)
    return {base: sorted(names) for base, names in groups.items() if len(names) > 1}


def _apply_group(room_id: int, user_id: int, names: list[str], fact_rows: dict) -> int:
    """Add the group's nicknames to user_alias and stamp user_key on its facts."""
    from app.dependencies import user_profile_store

    now = now_kst().isoformat()
    with get_conn() as conn:
        for name in names:
            conn.execute(
                """
                INSERT INTO user_alias (room_id, user_id, sender, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(room_id, user_id, sender) DO NOTHING
                """,
                (room_id, user_id, name, now, now),
            )

    ids = fact_rows.get("ids") or []
    metas = fact_rows.get("metadatas") or []
    target_ids: list[str] = []
    target_metas: list[dict] = []
    for doc_id, meta in zip(ids, metas):
        meta = dict(meta or {})
        if str(meta.get("room_id")) != str(room_id) or meta.get("sender") not in names:
            continue
        if meta.get("user_key") == str(user_id):
            continue
        meta["user_key"] = str(user_id)  # merge, don't replace: `sender` stays
        target_ids.append(doc_id)
        target_metas.append(meta)
    if target_ids:
        user_profile_store._collection.update(ids=target_ids, metadatas=target_metas)
    return len(target_ids)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--room-id", type=int, default=None, help="limit to one room")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually write user_alias rows and Chroma user_key metadata",
    )
    args = parser.parse_args()

    log_senders = _senders_from_chat_log(args.room_id)
    fact_senders, fact_rows = _senders_from_chroma(args.room_id)

    rooms = sorted(set(log_senders) | set(fact_senders))
    if not rooms:
        print("no rooms found (empty chat_log_fts and user_profile)")
        return

    total_groups = 0
    total_facts = 0
    for room_id in rooms:
        groups = _group(log_senders.get(room_id, set()) | fact_senders.get(room_id, set()))
        if not groups:
            continue
        known = _known_user_ids(room_id)
        print(f"\n=== room_id={room_id} ({len(groups)} candidate group(s)) ===")
        for base, names in sorted(groups.items()):
            user_ids = {known[n] for n in names if n in known}
            with_facts = [n for n in names if n in fact_senders.get(room_id, set())]
            print(f"- base={base!r}")
            print(f"    nicknames({len(names)}): {names}")
            print(f"    facts stored under: {with_facts or '(none)'}")
            if len(user_ids) > 1:
                print(f"    SKIP: nicknames map to several user_ids {sorted(user_ids)}")
                continue
            if not user_ids:
                print("    SKIP: no user_id known yet (member hasn't spoken since Iris rollout)")
                continue
            user_id = user_ids.pop()
            total_groups += 1
            if not args.apply:
                print(f"    would attach to user_id={user_id} (dry-run)")
                continue
            updated = _apply_group(room_id, user_id, names, fact_rows)
            total_facts += updated
            print(f"    attached to user_id={user_id}, facts stamped={updated}")

    mode = "APPLIED" if args.apply else "DRY-RUN (no writes; pass --apply)"
    print(f"\n{mode}: groups={total_groups} facts_stamped={total_facts}")


if __name__ == "__main__":
    main()
