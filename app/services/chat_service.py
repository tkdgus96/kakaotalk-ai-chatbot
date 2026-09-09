import asyncio
from datetime import datetime

from langchain_community.chat_message_histories import SQLChatMessageHistory
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.boss.services.command_parser import parse_command
from app.boss.utils.week import now_kst
from app.chat_log import add_chat_log
from app.config import settings
from app.dependencies import boss_service, llm, logger, message_buffers, vectorstore
from app.graph import graph
from app.models import KakaoMsg
from app.prompts import FILTER_SYSTEM_PROMPT, SUMMARIZE_SYSTEM_PROMPT
from app.user_identity import record_alias
from app.services.image_service import (
    IMAGE_COMMANDS,
    handle_image_command,
    start_image_collection,
    take_generated_images,
)
from app.services.usage_service import allow_chat, allow_image_gen
from app.services.memory_service import handle_memory_command
from app.services.game_stats import handle_game_command
from app.services.summary_service import handle_summary_command
from app.services.feedback_service import maybe_log_correction

# 침묵 대신 보내는 실패 폴백 문구들. 한 곳에 모아 방 톤(반말, 담백)을 일관되게 유지하고,
# 로그 없이 어느 경로에서 왔는지 문구만 보고 구분할 수 있게 한다(원인별로 문구를 다르게 유지).
#
# 배경: 실측 로그에서 커맨드 275건 중 31건(11.3%)이 30분 내 동일 커맨드 재시도였다 —
# 파이프라인이 죽거나 빈 답을 반환해도 방에 아무 말도 안 나가서 유저가 계속 두드린 것.
PIPELINE_ERROR_FALLBACK = "미안, 방금 요청 처리하다 문제가 생겼어. 잠시 뒤에 다시 시도해줄래?"
EMPTY_ANSWER_FALLBACK = "음... 방금 건 답을 못 만들었어. 다시 물어봐줄래?"
THROTTLE_NOTICE = "잠깐, 요청이 너무 많아. 1분 뒤에 다시 불러줘."

# allow_chat()이 방을 스로틀할 때마다 매번 "잠깐, 요청이 너무 많아"를 보내면 스팸 방지
# 취지가 무색해지지만, 완전 침묵은 재시도를 유발한다(위 통계 참고). 그래서 (방, 분) 창당
# 최초 1회만 안내한다. usage_service.allow_chat()과 같은 "분" 단위 윈도로 키를 맞춘다.
# 창이 바뀌면 지난 창의 항목을 통째로 지워서 dict가 무한히 자라지 않게 한다.
_throttle_notified_rooms: set[int] = set()
_throttle_notified_window: str | None = None


def _throttle_notice_once(room_id: int) -> str:
    global _throttle_notified_window
    window = now_kst().strftime("%Y-%m-%dT%H:%M")
    if window != _throttle_notified_window:
        _throttle_notified_rooms.clear()
        _throttle_notified_window = window
    if room_id in _throttle_notified_rooms:
        return ""
    _throttle_notified_rooms.add(room_id)
    return THROTTLE_NOTICE


async def flush_buffer(room_id: int):
    buffer = message_buffers.pop(room_id, [])
    if not buffer:
        return

    conversation = "\n".join(buffer)
    filter_prompt = [
        SystemMessage(content=FILTER_SYSTEM_PROMPT),
        HumanMessage(content=conversation),
    ]

    response = await llm.ainvoke(filter_prompt)
    summary = response.content.strip()
    if summary and summary != "없음":
        vectorstore.add_documents(
            [
                Document(
                    page_content=summary,
                    metadata={
                        "room_id": str(room_id),
                        "role": "context_summary",
                        "timestamp": datetime.now().isoformat(),
                    },
                )
            ]
        )


async def summarize_history(messages):
    old_messages = messages[: -settings.max_history_messages][-20:]
    conversation = "\n".join(
        f"{'[User]' if msg.type == 'human' else '[AI]'}: {msg.content}" for msg in old_messages
    )
    summary_prompt = [
        SystemMessage(content=SUMMARIZE_SYSTEM_PROMPT),
        HumanMessage(content=conversation),
    ]
    response = await llm.ainvoke(summary_prompt)
    return response.content


def _help_text() -> str:
    return (
        "[온반봇 명령어]\n"
        "• 대화/질문: 메시지 앞에 ! (예: !오늘 날씨, !삼성전자 주가)\n"
        "• 이미지 생성: !그림 [설명] 또는 !<설명> 그려줘\n"
        "• 이미지 검색: !이미지 [검색어]\n"
        "• 사진 이해: 사진 올린 뒤 !이 사진 뭐야\n"
        "• 기억: !기억 / !기억삭제 [키워드] / !기억끄기 / !기억켜기\n"
        "• 대화 요약: !요약 [오늘|어제|N일]\n"
        "• 게임 랭킹: !기록 / !단어기록 / !챌린지기록 / !내기록 (기간: 주/월/오늘)\n"
        "• 보스: !보스도움\n"
        "• 반복/예약 알림: 그냥 '매일 아침 8시에 날씨 알려줘', '매주 월요일 9시에 ~' 처럼 말하면 등록돼"
    )


async def handle_chat(data: KakaoMsg):
    boss_service.touch_room(data.room_id, data.room)
    logger.info("chat_in room_id=%s is_command=%s msg=%r", data.room_id, data.is_command, data.msg)

    # Record the nickname this stable user_id is currently wearing. Done before
    # the command/allowlist branches so `!기억…` (which short-circuits below)
    # already sees the current name in the alias history.
    await asyncio.to_thread(
        record_alias, data.room_id, data.user_id, data.sender, datetime.now().isoformat()
    )

    parsed = parse_command(data.msg)
    if parsed:
        logger.info("parsed_command room_id=%s name=%s args=%r", data.room_id, parsed.name, parsed.args)
        answer = handle_boss_command(data.room_id, data.sender, parsed.name, parsed.args)
        if answer is None:
            answer = handle_memory_command(
                data.room_id, data.sender, parsed.name, parsed.args, data.user_id
            )
        if answer is None:
            answer = handle_game_command(data.room_id, data.sender, parsed.name, parsed.args)
        if answer is None:
            answer = await handle_summary_command(data.room_id, parsed.name, parsed.args)
        if answer is None and parsed.name == "!도움말":
            answer = _help_text()
        if answer is not None:
            return {"answer": answer}
        if parsed.name in IMAGE_COMMANDS:
            if not allow_image_gen(data.sender, settings.image_gen_daily_limit):
                return {"answer": f"오늘 이미지는 여기까지야 (하루 {settings.image_gen_daily_limit}장). 내일 다시 해줘!"}
            img_result = await handle_image_command(parsed.name, parsed.args)
            if img_result is not None:
                text, images = img_result
                return {"answer": text, "images": images}
    elif data.msg.strip().startswith(("!", "！")):
        logger.info("Command-like message not parsed: room_id=%s raw=%r", data.room_id, data.msg)

    if data.room_id not in settings.allowed_rooms:
        logger.info("New chatroom detected: '%s' (sender: %s)", data.room_id, data.sender)
        return {"answer": ""}

    # Image generation ("그려줘") and image description ("이 사진 뭐야") intent is no
    # longer pattern-matched here — the LLM judges it in the graph and calls the
    # generate_image / analyze_image tools. Explicit !그림/!이미지/!짤 commands above
    # stay deterministic; natural-language requests flow through to the graph.

    await asyncio.to_thread(
        add_chat_log, data.room_id, data.sender, data.msg, datetime.now().isoformat()
    )

    # Feedback loop: capture corrections that directly follow a bot answer.
    await asyncio.to_thread(maybe_log_correction, data.room_id, data.sender, data.msg)

    if not data.is_command:
        message_buffers[data.room_id].append(f"[{data.sender}]: {data.msg}")
        if len(message_buffers[data.room_id]) >= settings.buffer_size:
            await flush_buffer(data.room_id)
        return {"answer": ""}

    # Per-room chat throttle: protect against spam-driven LLM cost.
    if not allow_chat(data.room_id, settings.chat_per_min_limit):
        logger.info("chat throttled room_id=%s", data.room_id)
        return {"answer": _throttle_notice_once(data.room_id)}

    history = SQLChatMessageHistory(
        session_id=str(data.room_id),
        connection_string=settings.db_connection_string,
    )

    # Everything from here down touches the DB and/or the LLM (history read,
    # optional summary LLM call, the LangGraph pipeline). Any of these throwing
    # used to bubble all the way up to the /iris route and produce a bare 500 —
    # no reply sent, room goes completely silent (see module-level note on the
    # 11.3% same-command retry rate this traced back to). Guard the whole block
    # so a crash anywhere here degrades to a fallback reply instead of silence.
    try:
        history_msgs = history.messages

        graph_messages: list = []
        if len(history_msgs) > settings.max_history_messages:
            summary = await summarize_history(history_msgs)
            graph_messages.append(SystemMessage(content=f"이전 대화 요약:\n{summary}"))
            graph_messages.extend(history_msgs[-settings.max_history_messages :])
        else:
            graph_messages.extend(history_msgs)
        graph_messages.append(HumanMessage(content=f"[{data.sender}]: {data.msg}"))

        recent_buffer = message_buffers.get(data.room_id, [])
        buffer_context = "\n".join(recent_buffer) if recent_buffer else ""

        start_image_collection(data.room_id)
        result = await graph.ainvoke(
            {
                "messages": graph_messages,
                "buffer_context": buffer_context,
            },
            config={
                "configurable": {
                    "room_id": data.room_id,
                    "sender": data.sender,
                    "user_id": data.user_id,
                }
            },
        )
    except Exception:
        # Log the full traceback for diagnosis, but keep the user-facing text
        # generic. Don't touch `history` — neither add_user_message nor
        # add_ai_message ran for this turn, so next turn's context isn't
        # polluted with a half-finished exchange.
        logger.exception(
            "chat pipeline failed room_id=%s sender=%s msg=%r", data.room_id, data.sender, data.msg
        )
        return {"answer": PIPELINE_ERROR_FALLBACK}

    answer = ""
    for m in reversed(result["messages"]):
        if isinstance(m, AIMessage) and m.content and not getattr(m, "tool_calls", None):
            answer = m.content if isinstance(m.content, str) else str(m.content)
            break

    history.add_user_message(f"[{data.sender}]: {data.msg}")
    history.add_ai_message(answer)

    images = take_generated_images(data.room_id)
    if images:
        return {"answer": answer, "images": images}
    if not answer:
        # The pipeline finished cleanly but produced nothing to say and no
        # image — that's a bug for a command turn (unlike the non-command
        # buffering path above, which is *supposed* to stay silent).
        return {"answer": EMPTY_ANSWER_FALLBACK}
    return {"answer": answer}


def handle_boss_command(room_id: int, sender: str, name: str, args: list[str]) -> str | None:
    if name in ("!보스도움", "!보스도움말", "!보스help", "!bosshelp"):
        return (
            "[보스 기능 사용법]\n\n"
            "1) 주간 보스 등록\n"
            "!보스매주 [bossName]\n"
            "예) !보스매주 검마\n\n"
            "2) 주간 보스 해제\n"
            "!보스해제 [bossName]\n"
            "예) !보스해제 검마\n\n"
            "3) 이번 주 보스 시간 등록/수정\n"
            "!보스시간 [bossName] [요일] [HH:mm]\n"
            "예) !보스시간 검마 토요일 22:00\n\n"
            "4) 이번 주 보스 일정 조회\n"
            "!이번주보스\n\n"
            "5) 드랍 등록\n"
            "!드랍 [itemName] [price]\n"
            "!드랍 [bossName] [itemName] [price]\n"
            "예) !드랍 루컨마 84억\n"
            "예) !드랍 검마 몽벨 220억\n\n"
            "6) 정산\n"
            "!정산 [bossName] [memberCount]\n"
            "예) !정산 검마 4\n\n"
            "7) 정산 완료 처리\n"
            "!정산완료 [settlementCode]\n"
            "예) !정산완료 B105\n\n"
            "8) 최근 정산 목록\n"
            "!정산목록"
        )

    if name == "!보스매주":
        if len(args) != 1:
            return "사용법: !보스매주 [bossName]"
        return boss_service.register_weekly_boss(room_id, args[0])

    if name == "!보스해제":
        if len(args) != 1:
            return "사용법: !보스해제 [bossName]"
        return boss_service.disable_weekly_boss(room_id, args[0])

    if name == "!보스시간":
        if len(args) != 3:
            return "사용법: !보스시간 [bossName] [dayOfWeek] [HH:mm]"
        return boss_service.set_boss_time(room_id, args[0], args[1], args[2])

    if name == "!이번주보스":
        return boss_service.list_week_bosses(room_id)

    if name == "!드랍":
        return boss_service.register_drop(room_id, sender, args)

    if name == "!정산":
        if len(args) != 2:
            return "사용법: !정산 [bossName] [memberCount]"
        return boss_service.create_settlement(room_id, sender, args[0], args[1])

    if name == "!정산완료":
        if len(args) != 1:
            return "사용법: !정산완료 [settlementCode]"
        return boss_service.complete_settlement(args[0])

    if name == "!정산목록":
        return boss_service.settlement_history(room_id)

    return None
