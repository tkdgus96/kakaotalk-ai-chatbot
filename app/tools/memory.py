from datetime import datetime

from langchain_core.documents import Document
from langchain_core.tools import tool

from app.config import settings
from app.dependencies import user_profile_store
from app.memory_policy import validate_memory_fact
from app.user_identity import fact_where, fact_where_for_delete, find_user_id


@tool
async def get_user_memory(sender: str, room_id: int | None = None) -> str:
    """특정 사용자의 저장된 장기 기억/선호/제약 정보를 조회합니다."""
    target_room_id = room_id or settings.playground_room_id
    # `sender` here is whatever nickname the model typed; map it back to a stable
    # user_id so facts stored under that member's earlier nicknames still show up.
    user_id = find_user_id(target_room_id, sender)
    try:
        res = user_profile_store._collection.get(
            where=fact_where(target_room_id, sender, user_id),
            limit=50,
        )
    except Exception as exc:
        return f"기억 조회 실패: {exc}"
    docs = res.get("documents", []) if isinstance(res, dict) else []
    if not docs:
        return f"{sender}에 대해 저장된 기억이 없습니다."
    return "\n".join(f"- {doc}" for doc in docs)


@tool
async def remember_user_fact(fact: str, sender: str, room_id: int | None = None, fact_type: str = "기타") -> str:
    """사용자에 대한 선호, 제약, 신상, 일정 등 장기 기억을 명시적으로 저장합니다."""
    target_room_id = room_id or settings.playground_room_id
    text = fact.strip()
    if not text:
        return "저장할 내용이 없습니다."
    policy = validate_memory_fact(text, sender, fact_type, source_text=text)
    if not policy.allowed:
        return f"기억 저장 거부: {policy.reason}"
    user_id = find_user_id(target_room_id, sender)
    doc = Document(
        page_content=f"[{fact_type}] {text}",
        metadata={
            "room_id": str(target_room_id),
            "sender": sender,
            "fact_type": fact_type,
            "timestamp": datetime.now().isoformat(),
            "source": "memory_tool",
            # Rename-proof identity when we can resolve one (see user_identity).
            **({"user_key": str(user_id)} if user_id is not None else {}),
        },
    )
    try:
        await user_profile_store.aadd_documents([doc])
    except Exception as exc:
        return f"기억 저장 실패: {exc}"
    return f"{sender}에 대한 기억을 저장했습니다: {text}"


@tool
async def forget_user_memory(sender: str, room_id: int | None = None) -> str:
    """특정 사용자에 대해 저장된 장기 기억을 모두 삭제합니다. 사용자가 명시적으로 삭제를 요청할 때만 사용하세요."""
    target_room_id = room_id or settings.playground_room_id
    user_id = find_user_id(target_room_id, sender)
    try:
        # user_key-only delete (never the nickname-OR'ing fact_where): a
        # shared/ambiguous nickname must not be able to delete someone else's
        # facts. See fact_where_for_delete's docstring for the trade-off.
        user_profile_store._collection.delete(
            where=fact_where_for_delete(target_room_id, sender, user_id)
        )
        # Best-effort UX hint: pre-user_key facts under an old nickname are
        # deliberately outside the delete above, so check whether any are
        # still reachable and say so instead of looking like a silent no-op.
        legacy_remaining = user_id is not None and bool(
            (
                user_profile_store._collection.get(
                    where=fact_where(target_room_id, sender, user_id), limit=1
                )
                or {}
            ).get("ids")
        )
    except Exception as exc:
        return f"기억 삭제 실패: {exc}"
    hint = (
        " (옛 닉네임으로 저장된 기억은 남아있을 수 있어 -- !기억 으로 확인해줘)"
        if legacy_remaining
        else ""
    )
    return f"{sender}에 대한 저장된 기억을 삭제했습니다." + hint
