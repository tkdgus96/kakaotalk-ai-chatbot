"""LLM tools for the star force and potential simulators (app/services/maple_sim.py).

The model only extracts the conditions; every number comes from the simulator,
so star force and cube odds are never answered from the model's memory.
"""

import asyncio

from langchain_core.tools import tool

from app.services import maple_sim as ms


@tool
async def starforce_simulate(
    item_level: int,
    start_star: int,
    target_star: int,
    one_run: bool = False,
    destroy_prevention: str = "자동",
    shining_event: bool = False,
    destroy_reduction_event: bool = False,
    mvp: str = "",
    recovery: str = "자동",
    spare_price_meso: int = 0,
) -> str:
    """메이플스토리(KMS) 스타포스 강화 비용·파괴 횟수를 넥슨 확률로 계산한다.
    "250제 22성까지 얼마 들어?", "17성에서 22성 한 번 돌려봐" 같은 질문에 쓴다.
    스타포스 확률·비용은 기억으로 답하지 말고 반드시 이 도구를 쓴다.

    item_level: 장비 착용 레벨 (예: 200, 250. "에테르넬"=250, "아케인"=200, "앱솔"=160)
    start_star / target_star: 현재 성, 목표 성 (0~30)
    one_run: "돌려봐", "시뮬 해봐"처럼 한 판을 실제로 돌려 보길 원하면 true.
             기본(false)은 평균 비용과 운 구간(상위 10%/중간/하위 10%).
    기본은 기대 비용이 가장 싼 방법으로 계산한다(15~17성 파괴방지 사용 여부, 파괴 후 복구 방식을
    성마다 자동으로 고름). 사용자가 직접 정한 경우에만 아래 값을 바꾼다.
    destroy_prevention: "자동"(기본), 사용자가 꼭 쓴다면 "항상", 안 쓴다면 "안함"
    shining_event: 샤이닝 스타포스(샤타포스) 이벤트(비용 30% 할인, 21성 이하 파괴 30% 감소).
                   사용자가 이벤트를 말했을 때만 true.
    destroy_reduction_event: 할인 없이 21성 이하 파괴 30% 감소만 있는 썬데이
    mvp: MVP 등급 (실버/골드/다이아/레드/블랙), 16성 이하 비용 할인
    recovery: 파괴 후 복구 방식. "흔적"(파괴 직전 성까지 메소+노작으로 복구),
              "12성"(노작 1개로 12성 복구), "자동"(기본).
    spare_price_meso: 복구에 쓰는 같은 장비(노작) 1개 가격, 메소 단위 (예: "노작 3억"이면 300000000).
                      말하지 않았으면 0.

    결과를 그대로 전하되, 숫자를 바꾸거나 새로 계산하지 않는다."""
    prevent = {"항상": True, "안함": False}.get(destroy_prevention.replace(" ", ""))
    opts = ms.SFOptions(prevent=prevent, shining=shining_event,
                        destroy_down=destroy_reduction_event, mvp=mvp.strip(),
                        recovery=recovery if recovery in ms.RECOVERY_MODES else "자동",
                        spare_price=max(0, spare_price_meso))
    return await asyncio.to_thread(ms.starforce_report, item_level, start_star, target_star,
                                   opts, one_run)


@tool
async def cube_simulate(
    goals: str = "",
    potential: str = "윗잠",
    part: str = "장갑",
    item_level: int = 200,
    tier: str = "레전드리",
    start_tier: str = "",
    soul_stage: int = 4,
    one_run: bool = False,
) -> str:
    """메이플스토리(KMS) 잠재능력·에디셔널·무기 소울 잠재능력 재설정(큐브) 기대 비용을
    넥슨 공식 확률표로 계산한다. "장갑 크뎀 두 줄 띄우려면 얼마?", "모자 쿨감 4초 몇 번?",
    "유니크에서 레전 가려면?", "소울 잠재 보공 2줄 돌려봐" 같은 질문에 쓴다.
    큐브·잠재 확률은 기억으로 답하지 말고 반드시 이 도구를 쓴다.

    goals: 목표 옵션, 쉼표로 구분. 형식은 [옵션][숫자][줄]:
        "크뎀2줄" (크리티컬 데미지 2줄 이상), "STR30" (STR% 합계 30 이상, 올스탯% 포함),
        "보공30, 방무" (보공 합계 30 이상 그리고 방무 1줄 이상), "쿨감4" (재사용 대기시간 합계 4초),
        "공격력%21", "마력%21", "드롭2줄", "메획", "HP30".
        옵션 이름: STR/DEX/INT/LUK, 올스탯, HP, 공격력%, 마력%, 데미지, 크뎀, 크확, 보공, 방무,
        쿨감, 메획, 드롭, 공격력(고정), 마력(고정).
        비우면 등급업(start_tier→tier) 비용만 계산한다.
    potential: "윗잠"(잠재능력), "에디"(에디셔널), "소울"(무기 소울 잠재능력)
    part: 부위 (무기, 엠블렘, 보조무기, 모자, 상의, 하의, 한벌옷, 신발, 장갑, 망토, 벨트,
          어깨장식, 얼굴장식, 눈장식, 귀고리, 반지, 펜던트, 기계심장, 방패, 포스실드). 소울이면 무시.
    item_level: 장비 레벨 (예: 160, 200, 250). 소울이면 무시.
    tier: 목표 옵션을 띄울 등급 (레어/에픽/유니크/레전드리)
    start_tier: 지금 등급이 더 낮으면 그 등급 (예: "유니크"). 천장 포함 등급업 비용을 더한다.
    soul_stage: 소울 증폭 단계 1~4 (소울일 때만)
    one_run: "돌려봐"처럼 한 판을 실제로 돌려 보길 원하면 true.

    결과를 그대로 전하되, 숫자를 바꾸거나 새로 계산하지 않는다."""
    kind = ms.KIND_ALIASES.get(potential.strip(), "")
    if not kind:
        return f"'{potential}'는 모르는 잠재 종류예요. 윗잠, 에디, 소울 중 하나로 다시 불러 줘."
    q = ms.CubeQuery(kind=kind, level=item_level, stage=max(1, min(4, soul_stage)))
    if kind != "소울":
        key = part.replace(" ", "")
        if key not in ms.PART_ALIASES:
            return f"'{part}'는 모르는 부위예요."
        q.part = ms.PART_ALIASES[key]
    if tier.strip() not in ms.TIER_BY_NAME:
        return f"'{tier}'는 모르는 등급이에요."
    q.tier = ms.TIER_BY_NAME[tier.strip()]
    if start_tier.strip():
        if start_tier.strip() not in ms.TIER_BY_NAME:
            return f"'{start_tier}'는 모르는 등급이에요."
        q.start_tier = ms.TIER_BY_NAME[start_tier.strip()]
    for token in [t.strip().replace(" ", "") for t in goals.split(",") if t.strip()]:
        g = ms.parse_goal(token)
        if g is None:
            return f"목표 옵션 '{token}'을 못 알아들었어. 예: 크뎀2줄, STR30, 쿨감4"
        q.goals.append(g)
    return await asyncio.to_thread(ms.cube_report, q, one_run)
