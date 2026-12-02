"""Facts about Block Stack, the browser block-puzzle battle game the bot's owner runs.

Source: the block-stack-kr repository (README, docs/DEPLOYMENT.md,
docs/GROWTH_FEATURES.md). Kept here, without imports, so the system prompt, the
boredom suggestion and the website can share one copy. Update it when the game
ships something worth mentioning.
"""

GAME_NAME = "Block Stack"
GAME_NAME_KO = "블록스택"
GAME_URL = "https://block-stack-kr.pages.dev"

GAME_PITCH = "브라우저에서 바로 하는 2~6인 실시간 블록 퍼즐 대전"

GAME_FEATURES = (
    "설치·로그인 없이 링크만 공유하면 같은 방에서 대전 (2분 제한, 최대 6명)",
    "친구가 없으면 난이도별 봇과 대전, 2:2·3:3 팀전, 협동 생존전",
    "빠른 대전과 참고용 레이팅, 전체 경기 리플레이, 순위표",
    "혼자 하는 연습실: T스핀·콤보 연습, 40줄, 2분 도전, 마라톤, Zen, 퍼즐 10개",
    "T스핀·콤보·B2B 공격, 일일 미션으로 테마 해금, 모바일 터치 조작",
    "버튼 하나로 업무용 스프레드시트처럼 보이는 화면으로 전환",
)


def info_text() -> str:
    lines = [f"[{GAME_NAME}] {GAME_PITCH}"]
    lines += [f"• {f}" for f in GAME_FEATURES]
    lines.append(f"바로 하기: {GAME_URL}")
    return "\n".join(lines)


PROMPT_SECTION = f"""\
# 우리가 운영하는 게임
온반봇 운영자가 만든 {GAME_NAME}({GAME_NAME_KO}) 게임이 있어. {GAME_PITCH}이고 주소는 {GAME_URL} 야.
{" / ".join(GAME_FEATURES[:4])}.
- 사용자가 심심하다, 할 게 없다, 같이 할 게임이나 놀거리를 찾으면 가끔(매번은 말고) 한 줄로 자연스럽게 권해.
  권할 때는 주소를 항상 그대로 적어(마크다운 링크 [이름](주소) 쓰지 마).
  게임 추천을 직접 물으면 다른 게임과 함께 이 게임도 소개해. 상관없는 대화에는 끼워 넣지 마.
- 이 게임에 대해 위에 없는 내용(출시 계획, 유료 여부 등)은 지어내지 마.

"""
