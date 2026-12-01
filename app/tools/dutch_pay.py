from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.config import settings
from app.services import dutch_pay as dp
from app.services.image_service import get_recent_room_image


@tool
async def split_bill(
    members: list[str] | None = None,
    people: int = 0,
    total: int = 0,
    payer: str = "",
    title: str = "",
    config: RunnableConfig = None,
) -> str:
    """더치페이(N빵)를 계산하고 누가 보냈는지 추적합니다. 방금 올라온 영수증 사진이 있으면 합계를 읽습니다.
    "이 영수증 4명이서 나눠줘", "12만원 철수 영희 민수랑 나눠", "N빵 해줘" 같은 요청에 사용하세요.
    members: 참여자 이름들 (알면 넣으세요. 결제한 사람도 포함)
    people: 이름을 모르면 인원 수만
    total: 총액(원). 사진에서 읽을 때는 0
    payer: 돈을 낸 사람 (모르면 비우면 요청한 사람)
    title: 무엇에 쓴 돈인지. 메시지에 나오면 꼭 넣으세요 (예: 치킨, 회식, 노래방). 모르면 비움"""
    cfg = (config or {}).get("configurable", {})
    room_id = int(cfg.get("room_id") or settings.playground_room_id)
    sender = str(cfg.get("sender") or "")
    store = ""
    if total <= 0:
        url = get_recent_room_image(room_id)
        if not url:
            return "총액을 알려주거나 영수증 사진을 먼저 올려주세요."
        receipt = await dp.read_receipt(url)
        if not receipt:
            return "사진에서 영수증 합계를 읽지 못했어요. 총액을 직접 알려주세요."
        total, store = receipt["total"], receipt["store"]
    names = [m for m in (members or []) if m and m.strip()]
    payer = payer.strip() or sender or "결제자"
    if not names:
        count = int(people or 0)
        if count < 2:
            return f"총 {total:,}원이에요. 몇 명이서 나눌지(또는 참여자 이름을) 알려주세요."
        names = [payer] + [f"참여자{i}" for i in range(2, count + 1)]
    if len(set(names) | {payer}) < 2:
        return "두 명 이상이어야 나눌 수 있어요."
    bill = dp.create_bill(room_id, sender, title.strip() or store or "더치페이", int(total), payer, names)
    return dp.format_bill(bill)
