import asyncio
import re
import time
from datetime import datetime

from langchain_community.chat_message_histories import SQLChatMessageHistory
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.llm_factory import text_of
from app.boss.services.command_parser import parse_command
from app.boss.utils.week import KST, now_kst
from app.chat_log import add_chat_log
from app.config import settings
from app.dependencies import boss_service, light_llm, llm, logger, message_buffers, vectorstore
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
from app.services.usage_service import allow_chat, allow_image_gen, set_requester
from app.services.memory_service import handle_memory_command
from app.services.game_stats import handle_game_command
from app.services.summary_service import handle_summary_command
from app.services.feedback_service import maybe_log_correction, note_bot_answer
from app.services.lotto import LOTTO_COMMANDS, handle_lotto_command
from app.services.menu_pick import PICK_COMMANDS, handle_pick_command
from app.services.ops_service import ToolUsageCallback, record_event
from app.services.report_service import handle_report_command, is_admin
from app.services import game_promo, patch_notes, plan_detect, room_access, room_stats
from app.services.dutch_pay import handle_dutch_command
from app.services.maple_watch import handle_maple_command
from app.services.site import handle_site_command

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

    response = await llm.ainvoke(filter_prompt, config={"metadata": {"usage_kind": "buffer_summary"}})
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


# room_id -> (key of the summarized window, summary). The window moves by two
# messages per turn, so the summary for the next turn is made in the background
# right after a reply (prepare_next_summary) instead of while the user waits.
_HISTORY_SUMMARY: dict[int, tuple[str, str]] = {}


def _summary_window(messages):
    return messages[: -settings.max_history_messages][-20:]


def _window_key(window) -> str:
    import hashlib

    joined = "\x1f".join(f"{m.type}:{m.content}" for m in window)
    return hashlib.sha1(joined.encode()).hexdigest()


async def summarize_history(messages, room_id: int | None = None):
    old_messages = _summary_window(messages)
    key = _window_key(old_messages)
    cached = _HISTORY_SUMMARY.get(room_id) if room_id is not None else None
    if cached and cached[0] == key:
        return cached[1]
    conversation = "\n".join(
        f"{'[User]' if msg.type == 'human' else '[AI]'}: {msg.content}" for msg in old_messages
    )
    summary_prompt = [
        SystemMessage(content=SUMMARIZE_SYSTEM_PROMPT),
        HumanMessage(content=conversation),
    ]
    # Runs before every turn once the history is long, so it uses the light model
    # (it was the chat model: about a tenth of each turn's cost, 2026-12-09).
    response = await light_llm.ainvoke(summary_prompt,
                                       config={"metadata": {"usage_kind": "history_summary"}})
    summary = text_of(response)
    if room_id is not None:
        _HISTORY_SUMMARY[room_id] = (key, summary)
    return summary


async def prepare_next_summary(room_id: int, history) -> None:
    """Summarize the window the next turn will need, after this turn's reply."""
    try:
        messages = await asyncio.to_thread(lambda: history.messages)
        if len(messages) > settings.max_history_messages:
            await summarize_history(messages, room_id)
    except Exception as e:
        logger.warning("history summary prefetch failed: %s", e)


_PREFETCH: set = set()


def _help_text() -> str:
    return (
        "[온반봇 명령어]\n"
        "• 대화/질문: 메시지 앞에 ! (예: !오늘 날씨, !삼성전자 주가)\n"
        "• 이미지 생성: !그림 [설명] 또는 !<설명> 그려줘\n"
        "• 이미지 검색: !이미지 [검색어]\n"
        "• 사진 이해: 사진 올린 뒤 !이 사진 뭐야\n"
        "• 답장: 봇 메시지에 답장하면 ! 없이도 이어서 질문 가능. 다른 사람 메시지에 답장하며 !질문하면 그 메시지 기준으로 답해\n"
        "• 기억: !기억 / !기억삭제 [키워드] / !기억끄기 / !기억켜기\n"
        "• 대화 요약: !요약 (내가 마지막으로 말한 뒤 놓친 대화) / !요약 [오늘|어제|N일]\n"
        "• 대화 통계: !방통계 [기간] (시간대·요일·많이 나온 말) / !내통계 [기간] / !방리포트 켜기 (매주 월요일 지난주 리포트) / \"이번 주 대화 점유율\"처럼 물어봐도 돼\n"
        "• 게임 랭킹: !기록 / !단어기록 / !챌린지기록 / !내기록 (기간: 주/월/오늘)\n"
        "• 보스: !보스도움\n"
        "• 운영 리포트(관리자): !리포트 [오늘|주간|N일]\n"
        "• 홈페이지 공지(관리자): !공지등록 [공지|업데이트] 제목 | 본문 / !공지목록 / !공지삭제 [번호]\n"
        "• 반복/예약 알림: 그냥 '매일 아침 8시에 날씨 알려줘', '매주 월요일 9시에 ~' 처럼 말하면 등록돼\n"
        "• 조건 알림: '!삼성전자 20만원 넘으면 알려줘', '!내일 비 오면 아침에 알려줘'\n"
        "• 약속 감지: !약속감지 켜기 (대화 속 약속에 리마인더를 제안)\n"
        "• 더치페이: 영수증 올리고 '!4명이서 나눠줘' / !더치목록 / !더치완료 [번호] [이름]\n"
        "• 심층 조사: '!~ 자세히 조사해서 정리해줘' (몇 분 뒤 결과를 올려줘)\n"
        "• 메이플: !메이플알림 켜기 (업데이트·썬데이·점검 같은 중요 공지, 전체는 !메이플알림 전체) / !메이플이벤트 / !메소시세 [서버|전체] [시간] (캔들 차트, 시간을 붙이면 1시간봉) / 스펙업 비교·환산표·성장·길드 순위는 그냥 물어봐\n"
        "• 메뉴·선택: !저메추 / !점메추 / !뭐먹지 매운거 / !골라 짜장, 짬뽕, 볶음밥\n"
        "• 로또: !로또 (번호 1게임) / !로또 5 / !로또 확률\n"
        "• 강화 계산: !스타포스 250제 17 22 / !큐브 장갑 200 크뎀2줄 / !큐브 에디 무기 200 공격력%21 / !큐브 소울 4단계 보공2줄 (끝에 '돌려'를 붙이면 한 판 시뮬레이션)\n"
        "• 내 보스 현황: !내보스 (처음엔 본인 넥슨 API 키 등록 링크를 보내줘) / !내보스 키삭제\n"
        "• 패치노트: !패치노트 켜기 (봇이 업데이트되면 바뀐 점을 이 방에 정리해줘)\n"
        "• 게임: !블록스택 (블록 퍼즐 대전 게임 소개) / !게임추천 끄기\n"
        "• 방 사용 신청: !사용신청 [쓰고 싶은 방] / 승인 코드를 받으면 그 방에서 !사용시작 [코드] (관리자: !방목록 / !방승인 N / !방거절 N / !방해제 방ID)"
    )


_QUOTE_MAX_CHARS = 300


def _format_quote(data: KakaoMsg) -> str:
    """Render the replied-to message (KakaoTalk 답장) as a compact context line."""
    text = (data.quoted_text or "").strip()
    if not text:
        return ""
    if len(text) > _QUOTE_MAX_CHARS:
        text = text[:_QUOTE_MAX_CHARS] + "…"
    who = (data.quoted_sender or "").strip()
    head = f"[{who}]" if who else "[알 수 없음]"
    return f"(답장 대상 {head}: {text})"


def _inbound_delay_ms(sent_at: str | None) -> int | None:
    """KakaoTalk send time -> now (KST). None when unknown or implausible."""
    if not sent_at:
        return None
    try:
        sent = datetime.fromisoformat(sent_at).replace(tzinfo=None)
        now = datetime.now(KST).replace(tzinfo=None)
        ms = int((now - sent).total_seconds() * 1000)
        return ms if -60_000 <= ms <= 3_600_000 else None
    except ValueError:
        return None


_MD_LINK = re.compile(r"\[([^\]\n]{1,80})\]\((https?://[^)\s]+)\)")
_MD_BOLD = re.compile(r"\*\*([^*\n]+)\*\*|__([^_\n]+)__")
_MD_HEADING = re.compile(r"^#{1,6}\s+", re.M)


def kakao_plain_text(text: str) -> str:
    """KakaoTalk shows markdown as raw symbols, and "[name](url)" breaks the link
    (the closing ")" sticks to the URL). The prompt forbids markdown, but the
    model still slips; turn the common cases into plain text."""
    if not text:
        return text
    text = _MD_LINK.sub(lambda m: m.group(2) if m.group(1).strip() == m.group(2) else f"{m.group(1)} {m.group(2)}", text)
    text = _MD_BOLD.sub(lambda m: m.group(1) or m.group(2), text)
    return _MD_HEADING.sub("", text)


async def handle_chat(data: KakaoMsg):
    boss_service.touch_room(data.room_id, data.room)
    logger.info("chat_in room_id=%s is_command=%s msg=%r", data.room_id, data.is_command, data.msg)
    set_requester(data.room_id, data.sender)

    # Record the nickname this stable user_id is currently wearing. Done before
    # the command/allowlist branches so `!기억…` (which short-circuits below)
    # already sees the current name in the alias history.
    await asyncio.to_thread(
        record_alias, data.room_id, data.user_id, data.sender, datetime.now().isoformat()
    )

    parsed = parse_command(data.msg)
    if parsed:
        logger.info("parsed_command room_id=%s name=%s args=%r", data.room_id, parsed.name, parsed.args)
        access = room_access.handle_access_command(
            data.room_id, data.room, data.sender, parsed.name, parsed.args
        )
        if access is not None:
            return {"answer": access}
        # Every other command needs an approved room (or the admin's own chat).
        if data.room_id not in settings.allowed_rooms and not is_admin(data.room_id, data.sender):
            logger.info("command in unapproved room room_id=%s name=%s", data.room_id, parsed.name)
            return {"answer": room_access.unapproved_hint(data.room_id)}
        answer = handle_boss_command(data.room_id, data.sender, parsed.name, parsed.args)
        if answer is None:
            answer = handle_memory_command(
                data.room_id, data.sender, parsed.name, parsed.args, data.user_id
            )
        if answer is None:
            answer = handle_game_command(data.room_id, data.sender, parsed.name, parsed.args, data.user_id)
        if answer is None:
            answer = await handle_summary_command(
                data.room_id, parsed.name, parsed.args, data.sender, data.user_id
            )
        if answer is None:
            answer = await handle_report_command(data.room_id, data.sender, parsed.name, parsed.args)
        if answer is None and data.room_id in settings.allowed_rooms:
            # Features that post on their own stay limited to allowed rooms.
            answer = await handle_maple_command(data.room_id, data.sender, parsed.name, parsed.args, data.sender_id)
            if answer is None:
                answer = plan_detect.handle_plan_command(data.room_id, parsed.name, parsed.args)
            if answer is None:
                answer = handle_dutch_command(data.room_id, data.sender, parsed.name, parsed.args)
            if answer is None:
                answer = handle_site_command(data.room_id, data.sender, parsed.name, data.msg)
            if answer is None:
                answer = patch_notes.handle_patch_command(data.room_id, parsed.name, parsed.args)
            if answer is None:
                answer = game_promo.handle_game_command(data.room_id, parsed.name, parsed.args)
            if answer is None and parsed.name in PICK_COMMANDS:
                answer = handle_pick_command(parsed.args)
            if answer is None and parsed.name in LOTTO_COMMANDS:
                answer = handle_lotto_command(parsed.args)
            if answer is None and parsed.name in ("!메소시세", "!메소"):
                from app.tools.meso import handle_meso_command

                text, images = await handle_meso_command(parsed.args)
                return {"answer": text, "images": images} if images else {"answer": text}
            if answer is None and parsed.name in ("!스타포스", "!큐브"):
                from app.services.maple_sim import handle_sim_command

                answer = await asyncio.to_thread(handle_sim_command, parsed.name, parsed.args)
            if answer is None and parsed.name in room_stats.STATS_COMMANDS:
                from app.services.iris_service import get_bot_user_id

                answer = await asyncio.to_thread(
                    room_stats.handle_stats_command, data.room_id, data.sender, data.user_id,
                    parsed.name, parsed.args, await get_bot_user_id(),
                )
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
        # A !message in a room the admin has not approved gets a once-a-day hint.
        return {"answer": room_access.unapproved_hint(data.room_id) if data.is_command else ""}

    # Image generation ("그려줘") and image description ("이 사진 뭐야") intent is no
    # longer pattern-matched here — the LLM judges it in the graph and calls the
    # generate_image / analyze_image tools. Explicit !그림/!이미지/!짤 commands above
    # stay deterministic; natural-language requests flow through to the graph.

    # Prefer KakaoTalk's own send time (Iris) over our receive time.
    await asyncio.to_thread(
        add_chat_log, data.room_id, data.sender, data.msg, data.sent_at or datetime.now().isoformat()
    )

    # Feedback loop: capture corrections that directly follow a bot answer.
    await asyncio.to_thread(maybe_log_correction, data.room_id, data.sender, data.msg,
                            data.is_command, data.quoted_sender)

    quoted_context = _format_quote(data)

    # "응" in reply to a "[약속 알림 #N]" suggestion registers it without the LLM.
    if data.quoted_text:
        accepted = await asyncio.to_thread(plan_detect.accept, data.room_id, data.quoted_text, data.msg)
        if accepted:
            return {"answer": accepted}

    if not data.is_command:
        entry = f"[{data.sender}]: {data.msg}"
        if quoted_context:
            entry += f" {quoted_context}"
        message_buffers[data.room_id].append(entry)
        if len(message_buffers[data.room_id]) >= settings.buffer_size:
            await flush_buffer(data.room_id)
        suggestion = await plan_detect.maybe_suggest(data.room_id, data.sender, data.msg)
        if not suggestion:
            suggestion = await asyncio.to_thread(game_promo.maybe_suggest, data.room_id, data.msg)
        return {"answer": suggestion or ""}

    # Per-room chat throttle: protect against spam-driven LLM cost.
    if not allow_chat(data.room_id, settings.chat_per_min_limit):
        logger.info("chat throttled room_id=%s", data.room_id)
        await asyncio.to_thread(record_event, "throttle", "chat", data.room_id, data.sender)
        return {"answer": _throttle_notice_once(data.room_id)}

    history = SQLChatMessageHistory(
        session_id=str(data.room_id),
        connection_string=settings.db_connection_string,
    )

    tool_cb = ToolUsageCallback(data.room_id, data.sender)
    inbound_ms = _inbound_delay_ms(data.sent_at)
    t0 = time.monotonic()
    turn_ok = True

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
            summary = await summarize_history(history_msgs, data.room_id)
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
                "quoted_context": quoted_context,
                "mentioned_names": list(data.mentioned_names or []),
            },
            config={
                "configurable": {
                    "room_id": data.room_id,
                    "sender": data.sender,
                    "sender_id": data.sender_id,
                    "user_id": data.user_id,
                },
                "callbacks": [tool_cb],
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
        await asyncio.to_thread(
            record_event, "turn", "chat", data.room_id, data.sender, False,
            int((time.monotonic() - t0) * 1000), f"tools={len(tool_cb.calls)} exception", inbound_ms,
        )
        return {"answer": PIPELINE_ERROR_FALLBACK}

    answer = ""
    for m in reversed(result["messages"]):
        if isinstance(m, AIMessage) and m.content and not getattr(m, "tool_calls", None):
            answer = text_of(m)
            break
    answer = kakao_plain_text(answer)
    await asyncio.to_thread(
        record_event, "turn", "chat", data.room_id, data.sender, bool(answer) and turn_ok,
        int((time.monotonic() - t0) * 1000), f"tools={len(tool_cb.calls)}", inbound_ms,
    )

    user_line = f"[{data.sender}]: {data.msg}"
    if quoted_context:
        user_line += f"\n{quoted_context}"
    history.add_user_message(user_line)
    history.add_ai_message(answer)
    task = asyncio.create_task(prepare_next_summary(data.room_id, history))
    _PREFETCH.add(task)
    task.add_done_callback(_PREFETCH.discard)
    if answer:
        note_bot_answer(data.room_id, user_line, answer)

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
