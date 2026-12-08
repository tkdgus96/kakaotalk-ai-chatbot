"""Public website: landing page, command list, notices and bot status.

Served through the Cloudflare tunnel at /, /commands and /notices. Notices are
posted from KakaoTalk by admins (`!공지등록 업데이트 제목 | 본문`). The NEXON Open
API terms (제6조 ④) require stating that the API is used, and forbid implying an
official affiliation (제5조 ④), so every page carries both lines in the footer.
"""

from __future__ import annotations

import html
from datetime import datetime

import time
from pathlib import Path

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import now_kst
from app.config import settings

BOT_NAME = "온반봇"
SITE_URL = "https://onbanbot.com"
# Character shown on the site when no generated hero image is present.
SITE_CHARACTER = "온반"

# Optional generated images (app/assets/site/*.png), served at /site/<name>.
ASSET_DIR = Path(__file__).resolve().parent.parent / "assets" / "site"
SITE_IMAGES = ("hero.png", "logo.png", "og.png", "feature-chat.png", "feature-maple.png",
               "feature-alarm.png", "feature-life.png")
# Lighter copies used on the pages; the PNGs stay for the README and link previews.
_WEBP = ("hero.webp", "feature-chat.webp", "feature-maple.webp", "feature-alarm.webp", "feature-life.webp")
SITE_IMAGES = SITE_IMAGES + _WEBP
_FEATURE_IMAGES = ("feature-chat.png", "feature-maple.png", "feature-alarm.png", "feature-life.png")
_AVATAR_TTL = 3600
_avatar_cache: dict[str, tuple[float, dict]] = {}


def has_image(name: str) -> bool:
    return name in SITE_IMAGES and (ASSET_DIR / name).is_file()


def page_src(name: str) -> str:
    """URL for an image on the pages: the .webp copy when there is one."""
    webp = name.rsplit(".", 1)[0] + ".webp"
    return f"/site/{webp}" if has_image(webp) else f"/site/{name}"


def image_path(name: str) -> Path | None:
    return ASSET_DIR / name if has_image(name) else None


async def character_avatar(name: str = SITE_CHARACTER) -> dict | None:
    """{"name", "class", "level", "image"} from the Nexon API, cached for an hour."""
    cached = _avatar_cache.get(name)
    if cached and time.monotonic() - cached[0] < _AVATAR_TTL:
        return cached[1]
    if not settings.nexon_api_key:
        return None
    from app.tools.maplestory import nexon_get

    try:
        ocid = (await nexon_get("id", character_name=name)).get("ocid")
        basic = await nexon_get("character/basic", ocid=ocid) if ocid else {}
    except Exception:
        return cached[1] if cached else None
    if not basic.get("character_image"):
        return cached[1] if cached else None
    info = {"name": basic.get("character_name") or name, "class": basic.get("character_class"),
            "level": basic.get("character_level"), "image": basic["character_image"]}
    _avatar_cache[name] = (time.monotonic(), info)
    return info
CATEGORIES = ("공지", "업데이트")
SITE_COMMANDS = {"!공지등록", "!공지삭제", "!공지목록"}

# ------------------------------------------------------------------ notices


def add_notice(category: str, title: str, body: str) -> int:
    now = now_kst().isoformat()
    init_schema()
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO site_notice (category, title, body, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (category, title, body, now, now),
        )
        return int(cur.lastrowid)


def delete_notice(notice_id: int) -> bool:
    init_schema()
    with get_conn() as conn:
        return conn.execute("DELETE FROM site_notice WHERE id=?", (notice_id,)).rowcount > 0


def list_notices(category: str | None = None, limit: int = 100) -> list[dict]:
    init_schema()
    sql, args = "SELECT * FROM site_notice", []
    if category in CATEGORIES:
        sql, args = sql + " WHERE category=?", [category]
    with get_conn() as conn:
        rows = conn.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*args, limit)).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def count_notices() -> dict:
    init_schema()
    with get_conn() as conn:
        rows = conn.execute("SELECT category, COUNT(*) n FROM site_notice GROUP BY category").fetchall()
    counts = {r["category"]: r["n"] for r in rows}
    counts["전체"] = sum(counts.values())
    return counts


def parse_notice_command(raw: str) -> tuple[str, str, str] | None:
    """'!공지등록 업데이트 제목 | 본문 (여러 줄 가능)' -> (category, title, body)."""
    text = raw.strip()
    for prefix in ("!공지등록", "！공지등록"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    category = "공지"
    for c in CATEGORIES:
        if text.startswith(c):
            category, text = c, text[len(c):].strip()
            break
    title, _, body = text.partition("|")
    title, body = title.strip(), body.strip()
    if not title:
        return None
    return category, title[:80], body[:3000]


def handle_site_command(room_id: int, sender: str, name: str, raw: str) -> str | None:
    if name not in SITE_COMMANDS:
        return None
    from app.services.report_service import is_admin

    if not is_admin(room_id, sender):
        return "공지는 봇 관리자만 관리할 수 있어요."
    if name == "!공지목록":
        rows = list_notices(limit=10)
        if not rows:
            return "등록된 공지가 없어요."
        return "[최근 공지]\n" + "\n".join(f"#{r['id']} [{r['category']}] {r['title']}" for r in rows)
    if name == "!공지삭제":
        arg = raw.split()[1:2]
        if not arg or not arg[0].lstrip("#").isdigit():
            return "사용법: !공지삭제 [번호]"
        return "삭제했어요." if delete_notice(int(arg[0].lstrip("#"))) else "그 번호의 공지가 없어요."
    parsed = parse_notice_command(raw)
    if not parsed:
        return ("사용법: !공지등록 [공지|업데이트] 제목 | 본문\n"
                "예) !공지등록 업데이트 조건 알림 추가 | 주가와 비 예보 조건 알림을 쓸 수 있어요.")
    notice_id = add_notice(*parsed)
    return f"공지 #{notice_id}를 올렸어요. 홈페이지 공지 페이지에 바로 보여요."


# --------------------------------------------------------------- page data

FEATURES = (
    ("대화와 기억", "메시지 앞에 !를 붙이면 답해요. 방에서 오간 이야기와 사람마다 알려준 내용을 기억해서 이어서 대화해요."),
    ("메이플스토리", "프리셋 조합 중 가장 높은 전투력을 계산하고, 스펙업 비교와 환산표, 길드 순위, 보스 정산까지 도와줘요."),
    ("알림", "정한 시각, 매일 반복, 주가와 비 예보 조건에 맞춰 알려줘요. 대화 속 약속을 찾아 리마인더도 제안해요."),
    ("생활", "영수증 사진으로 더치페이를 나누고, 날씨와 주가, 맛집을 찾고, 오래 걸리는 조사는 정리해서 나중에 올려줘요."),
)

COMMAND_GROUPS = (
    ("대화·검색", (
        ("!질문", "메시지 앞에 !를 붙이면 봇이 답해요. 봇 메시지에 답장하거나 @멘션해도 돼요."),
        ("!요약", "내가 마지막으로 말한 뒤 놓친 대화를 요약해요."),
        ("!요약 [오늘|어제|N일]", "방 대화를 기간별로 요약해요."),
        ("!방통계 [이번주|30일|전체]", "대화량, 많이 말한 사람, 활발한 시간대·요일, 많이 나온 말, 사진·링크 수를 보여줘요."),
        ("!내통계 [기간]", "내 메시지 수와 방에서의 비율·순위, 주로 말하는 시간, 많이 쓴 말을 보여줘요."),
        ("!방리포트 켜기", "매주 월요일 오전 10시에 지난주 방 리포트를 올려요. !방리포트 미리보기로 먼저 볼 수 있어요."),
        ("!이번 주 대화 점유율 보여줘", "누가 얼마나 말했는지 메시지 수와 비율로 보여줘요."),
        ("!이미지 [검색어]", "웹에서 이미지를 찾아 올려요."),
        ("!그림 [설명]", "설명대로 그림을 그려요. \"!고양이 그려줘\"처럼 말해도 돼요."),
        ("!~ 자세히 조사해서 정리해줘", "여러 출처를 읽고 몇 분 뒤 보고서를 올려요."),
    )),
    ("기억", (
        ("!기억", "나에 대해 기억하는 내용을 보여줘요."),
        ("!기억삭제 [키워드]", "기억한 내용을 지워요. 키워드를 빼면 전부 지워요."),
        ("!기억끄기 / !기억켜기", "앞으로 나를 기억할지 정해요."),
    )),
    ("메이플스토리", (
        ("!○○ 스펙 알려줘", "캐릭터 정보와 프리셋 조합 중 가장 높은 전투력을 알려줘요."),
        ("!보공 40이랑 공12 중 뭐가 나아?", "옵션을 바꾸면 전투력이 얼마나 변하는지 비교해요."),
        ("!공1이 주스탯 몇이야?", "캐릭터 기준 환산표를 보여줘요."),
        ("!한 달 동안 얼마나 컸어?", "기간별 성장(전투력, 레벨, 포스)을 비교해요."),
        ("!○○ 길드 순위 (월드)", "길드원 전투력 순위를 집계해서 올려요."),
        ("!메이플이벤트", "진행 중인 이벤트와 종료일을 보여줘요."),
        ("!메소시세", "스카니아, 루나, 엘리시움 메소 시세를 캔들 차트로 보여줘요. 서버 이름을 붙이면 그 서버, '전체'면 모든 서버를 알려줘요. '시간'을 붙이면 1시간봉으로 보여줘요."),
        ("!메이플알림 켜기", "업데이트 안내(요약), 썬데이 메이플, 패치·임시 점검 같은 중요 공지와 마감 임박 이벤트를 알려줘요."),
        ("!메이플알림 전체", "중요 공지뿐 아니라 모든 공지와 이벤트를 알려줘요."),
        ("!내보스", "내 계정의 이번 주 남은 보스를 보여줘요. 처음엔 넥슨 API 키 등록 링크를 보내요."),
        ("!스타포스 250제 17 22", "목표 성까지 평균 비용, 파괴 횟수, 운 구간을 계산해요. 끝에 '돌려'를 붙이면 한 판을 직접 돌려요."),
        ("!큐브 장갑 200 크뎀2줄", "잠재(윗잠), 에디셔널(에디), 무기 소울 잠재(소울) 재설정 비용을 넥슨 공식 확률로 계산해요. '돌려'로 한 판 시뮬레이션."),
        ("!보스도움", "주간 보스 등록, 일정, 드랍, 정산 명령을 안내해요."),
    )),
    ("알림", (
        ("!내일 3시에 회의 알려줘", "정한 시각에 한 번 알려줘요."),
        ("!매일 8시에 날씨 알려줘", "매일 또는 요일마다 반복해서 알려줘요."),
        ("!삼성전자 20만원 넘으면 알려줘", "주가가 기준을 넘거나 내려가면 알려줘요."),
        ("!내일 비 오면 아침에 알려줘", "비 예보가 있으면 정한 시각에 알려줘요."),
        ("!약속감지 켜기", "대화에서 약속이 정해지면 리마인더를 걸지 물어봐요."),
        ("!패치노트 켜기", "봇이 업데이트되면 바뀐 점을 정리해서 방에 올려줘요."),
    )),
    ("생활·게임", (
        ("!저메추 / !점메추 / !뭐먹지 매운거", "끼니, 계절, 오늘 날씨, 내 취향과 못 먹는 음식을 보고 메뉴 하나를 골라 줘요. 최근 일주일 안에 추천한 메뉴는 빼요."),
        ("!골라 짜장, 짬뽕, 볶음밥", "준 후보 중 하나를 무작위로 골라요."),
        ("!로또 / !로또 5 / !로또 확률", "로또 번호를 무작위로 뽑고, 등수별 당첨 확률을 정확히 계산해요."),
        ("!4명이서 나눠줘", "영수증 사진이나 금액으로 더치페이를 나누고 정산 여부를 기록해요."),
        ("!더치목록 / !더치완료 [번호] [이름]", "남은 더치페이를 보고, 보낸 사람을 표시해요."),
        ("!기록 / !내기록 / !랭킹", "방 게임 기록과 랭킹을 보여줘요."),
        ("!블록스택", "운영자가 만든 블록 퍼즐 대전 게임을 소개해요. 심심하다는 말에 가끔 먼저 권하기도 해요 (끄기: !게임추천 끄기)."),
        ("!도움말", "명령어를 한눈에 보여줘요."),
    )),
)

# --------------------------------------------------------------------- pages

_CSS = """
:root{--bg:#fbf8fa;--card:#fff;--text:#1f1a22;--muted:#6f6672;--line:#efe6ec;--accent:#ec4f93;--accent-2:#ffb3d1;--accent-soft:#ffeef6;--ok:#16a34a}
@media (prefers-color-scheme:dark){:root{--bg:#110e13;--card:#1b161e;--text:#f1eaf0;--muted:#a49aa6;--line:#2d2531;--accent:#ff6fac;--accent-2:#ff9cc6;--accent-soft:#2c1724;--ok:#4ade80}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Pretendard","Segoe UI",sans-serif;line-height:1.6}
a{color:inherit;text-decoration:none}
.wrap{max-width:960px;margin:0 auto;padding:0 16px}
header{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}
header .wrap{display:flex;align-items:center;gap:20px;height:56px}
.logo{font-weight:800;font-size:18px;display:flex;align-items:center;gap:8px}
.logo i{width:26px;height:26px;border-radius:8px;background:linear-gradient(135deg,var(--accent-2),var(--accent));display:inline-block}
.logo img{width:28px;height:28px;border-radius:8px;object-fit:cover}
nav{display:flex;gap:16px;margin-left:auto;font-size:15px;color:var(--muted)}
nav a.on,nav a:hover{color:var(--text)}
.hero{padding:64px 0 40px;display:grid;grid-template-columns:1.25fr 1fr;gap:24px;align-items:center}
.hero-art{position:relative;aspect-ratio:1/1;border-radius:28px;display:grid;place-items:center;overflow:hidden;
background:radial-gradient(circle at 50% 40%,var(--accent-soft),transparent 70%),linear-gradient(160deg,var(--accent-soft),transparent)}
.hero-art img.avatar{width:62%;image-rendering:pixelated;filter:drop-shadow(0 12px 18px rgba(236,79,147,.25))}
.hero-art .tag{position:absolute;bottom:14px;left:50%;transform:translateX(-50%);font-size:12px;color:var(--muted);
background:var(--card);border:1px solid var(--line);padding:4px 10px;border-radius:999px;white-space:nowrap}
.banner{display:flex;align-items:center;position:relative;margin:28px 0 36px;padding:0;border-radius:28px;aspect-ratio:2/1;
background:linear-gradient(180deg,#221a45,#4a2457 70%,#8a3b78)}
.banner .hero-bg{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:right center;border-radius:inherit}
.banner .hero-text{position:relative;padding:34px 24px 34px 48px;max-width:54%;color:#fff}
.hero.banner h1{font-size:44px;margin-bottom:12px}.hero.banner p{font-size:17px;margin-bottom:24px;max-width:400px}
.hero.banner{padding:0}
.banner h1{color:#fff;text-shadow:0 2px 16px rgba(20,10,40,.45)}.banner h1 b{color:#ff8cc0}
.banner p{color:rgba(255,255,255,.82)}
.banner .btn:not(.main){background:rgba(255,255,255,.12);border-color:rgba(255,255,255,.28);color:#fff}
.hero h1{font-size:clamp(30px,6vw,48px);line-height:1.2;margin:0 0 14px;letter-spacing:-0.02em}
.hero h1 b{color:var(--accent)}
.hero p{color:var(--muted);font-size:clamp(16px,2.4vw,19px);margin:0 0 28px;max-width:640px}
.btns{display:flex;gap:10px;flex-wrap:wrap}
.btn{display:inline-block;padding:11px 18px;border-radius:10px;font-weight:600;border:1px solid var(--line);background:var(--card)}
.btn.main{background:var(--accent);border-color:var(--accent);color:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px;margin:8px 0 56px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px}
.card img{display:block;width:100%;aspect-ratio:4/3;object-fit:contain;margin:-4px 0 12px;filter:drop-shadow(0 8px 14px rgba(236,79,147,.18))}
.card h3{margin:0 0 6px;font-size:17px}.card p{margin:0;color:var(--muted);font-size:15px}
.invite{display:flex;gap:24px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:24px;margin-bottom:56px;scroll-margin-top:72px}
.invite h2{margin:0 0 12px;font-size:20px}.invite>div{flex:1}
.steps{margin:0;padding:0;list-style:none;counter-reset:s}
.steps li{counter-increment:s;display:grid;grid-template-columns:28px 1fr;column-gap:12px;padding:8px 0}
.steps li::before{content:counter(s);grid-row:span 2;width:28px;height:28px;border-radius:50%;background:var(--accent);color:#fff;font-weight:700;display:grid;place-items:center}
.steps b{font-size:16px}.steps span{color:var(--muted);font-size:15px}
.invite .note{margin:10px 0 0;color:var(--muted);font-size:14px}
.howto{background:var(--accent-soft);border-radius:14px;padding:22px;margin-bottom:56px}
.howto h2{margin:0 0 8px;font-size:20px}.howto p{margin:4px 0;color:var(--text)}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.92em;background:var(--accent-soft);color:var(--accent);padding:2px 6px;border-radius:6px}
h2.section{font-size:22px;margin:0 0 14px}
.page{padding:40px 0 56px}.page h1{font-size:28px;margin:0 0 6px}.page .sub{color:var(--muted);margin:0 0 28px}
.group{margin-bottom:30px}.group h2{font-size:18px;margin:0 0 10px}
.cmd{display:flex;gap:14px;align-items:baseline;padding:12px 0;border-bottom:1px solid var(--line);flex-wrap:wrap}
.cmd code{white-space:nowrap}.cmd span{color:var(--muted);font-size:15px;flex:1;min-width:220px}
.status{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:24px}
.pill{display:inline-flex;align-items:center;gap:8px;padding:8px 14px;border-radius:999px;background:var(--card);border:1px solid var(--line);font-weight:600;font-size:15px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--ok)}.dot.warn{background:#f59e0b}.dot.bad{background:#ef4444}
.tabs{display:flex;gap:8px;margin-bottom:16px}.tabs a{padding:6px 14px;border-radius:999px;border:1px solid var(--line);font-size:14px;color:var(--muted)}
.tabs a.on{background:var(--text);color:var(--bg);border-color:var(--text)}
.notice{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:12px}
.notice .meta{display:flex;gap:10px;align-items:center;font-size:13px;color:var(--muted);margin-bottom:6px}
.badge{font-size:12px;font-weight:700;padding:2px 8px;border-radius:6px;background:var(--accent-soft);color:var(--accent)}
.badge.n{background:color-mix(in srgb,var(--muted) 18%,transparent);color:var(--text)}
.notice h3{margin:0 0 6px;font-size:17px}.notice p{margin:0;color:var(--muted);white-space:pre-line;font-size:15px}
.empty{color:var(--muted);padding:24px 0}
.privacy p{margin:6px 0;color:var(--muted);font-size:15px}.privacy a,footer a{text-decoration:underline}
footer{border-top:1px solid var(--line);padding:28px 0 40px;color:var(--muted);font-size:13px}
footer p{margin:3px 0}
@media (max-width:760px){.hero{grid-template-columns:1fr}.hero-art{max-width:320px;width:100%;margin:0 auto;order:-1}}
@media (max-width:900px){.banner{display:block;aspect-ratio:auto;margin-top:16px}.hero.banner h1{font-size:clamp(28px,6vw,38px)}.banner .hero-bg{position:static;display:block;aspect-ratio:16/9;height:auto;border-radius:28px 28px 0 0}
.banner .hero-text{max-width:none;padding:22px 20px 28px}}
@media (max-width:600px){.banner .hero-bg{aspect-ratio:4/3;object-position:right center}}
@media (max-width:520px){nav{gap:12px;font-size:14px}.hero{padding:32px 0 24px}.cmd code{white-space:normal}
.cmd span{min-width:0;flex-basis:100%}.howto code{display:inline-block;margin-bottom:2px}}
"""


_FAVICON_SVG = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E"
                "%3Crect width='32' height='32' rx='8' fill='%23ec4f93'/%3E%3C/svg%3E")


# Pages search engines should index (the others are private links or forms).
SITEMAP_PATHS = ("/", "/commands", "/notices", "/privacy")


def _verification_tag() -> str:
    from app.config import settings

    code = settings.google_site_verification
    return f'<meta name="google-site-verification" content="{html.escape(code)}">' if code else ""


def robots_txt() -> str:
    return ("User-agent: *\n"
            "Allow: /\n"
            "Disallow: /s/\n"
            "Disallow: /maple/key/\n"
            f"\nSitemap: {SITE_URL}/sitemap.xml\n")


def sitemap_xml() -> str:
    urls = "".join(f"<url><loc>{SITE_URL}{p}</loc></url>" for p in SITEMAP_PATHS)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>')


def _layout(title: str, active: str, body: str, path: str = "/", og_image: str | None = None) -> str:
    def link(href, label, key):
        return f'<a href="{href}" class="{"on" if active == key else ""}">{label}</a>'

    desc = f"카카오톡 단톡방에서 쓰는 AI 봇, {BOT_NAME}. 대화, 알림, 메이플스토리 전투력 계산까지."
    icon = "/site/logo.png" if has_image("logo.png") else _FAVICON_SVG
    og = f"{SITE_URL}/site/og.png" if has_image("og.png") else og_image
    og_tags = (f'<meta property="og:type" content="website"><meta property="og:site_name" content="{BOT_NAME}">'
               f'<meta property="og:title" content="{html.escape(title)}"><meta property="og:description" content="{desc}">'
               f'<meta property="og:url" content="{SITE_URL}{path}">'
               + (f'<meta property="og:image" content="{html.escape(og)}">' if og else ""))
    logo = '<img src="/site/logo.png" alt="">' if has_image("logo.png") else "<i></i>"

    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(title)}</title>
<meta name="description" content="{desc}"><link rel="canonical" href="{SITE_URL}{path}">
<link rel="icon" href="{icon}">{og_tags}{_verification_tag()}
<style>{_CSS}</style></head><body>
<header><div class="wrap"><a class="logo" href="/">{logo}{BOT_NAME}</a>
<nav>{link("/commands", "명령어", "commands")}{link("/notices", "공지 및 상태", "notices")}{link("/#invite", "초대하기", "invite")}</nav></div></header>
<main class="wrap">{body}</main>
<footer><div class="wrap">
<p>© {now_kst().year} {BOT_NAME}</p>
<p>This service is not associated with NEXON Korea. 이 서비스는 넥슨코리아와 관련이 없습니다.</p>
<p>Data based on NEXON Open API. · <a href="/privacy">개인정보 처리 안내</a></p>
</div></footer></body></html>"""


def _fmt_date(iso: str) -> str:
    try:
        d = datetime.fromisoformat(iso)
    except ValueError:
        return iso[:10]
    return f"{d.year}년 {d.month}월 {d.day}일 {d:%H:%M}"


def _notice_html(n: dict) -> str:
    badge = "badge" if n["category"] == "업데이트" else "badge n"
    body = f"<p>{html.escape(n['body'])}</p>" if n.get("body") else ""
    return (f'<article class="notice"><div class="meta"><span class="{badge}">{html.escape(n["category"])}</span>'
            f'<time>{_fmt_date(n["created_at"])}</time></div><h3>{html.escape(n["title"])}</h3>{body}</article>')


def _hero_art(avatar: dict | None) -> str:
    if avatar:
        label = f"{html.escape(avatar['name'])} · {html.escape(str(avatar.get('class') or ''))} Lv.{avatar.get('level')}"
        return (f'<div class="hero-art"><img class="avatar" src="{html.escape(avatar["image"])}" alt="{html.escape(avatar["name"])}">'
                f'<span class="tag">{label}</span></div>')
    return '<div class="hero-art"></div>'


def _invite_section() -> str:
    url = settings.bot_open_chat_url
    if url:
        open_btn = (f'<a class="btn main" href="{html.escape(url)}" target="_blank" rel="noopener">'
                    f'{BOT_NAME}과 1:1 대화 열기</a>')
        step1 = "아래 버튼으로 카카오톡 오픈채팅을 열어요. 친구 추가는 필요 없어요."
    else:
        open_btn = ""
        step1 = f"{BOT_NAME}과 1:1로 대화할 수 있는 오픈채팅 링크가 곧 여기에 올라와요."
    return f"""<section class="invite" id="invite"><div>
<h2>우리 단톡방에서도 써 보기</h2>
<ol class="steps">
<li><b>{BOT_NAME}과 1:1 대화 열기</b><span>{step1}</span></li>
<li><b>사용 신청</b><span><code>!사용신청 우리 길드방</code> 처럼 쓰고 싶은 방을 적어 보내요. 오픈채팅방이면 링크를 적어 주세요. 신청은 관리자에게 바로 전달돼요.</span></li>
<li><b>승인 코드로 시작</b><span>승인되면 1:1 대화로 코드를 보내 드려요. 봇이 그 방에 들어간 뒤 그 방에서 <code>!사용시작 코드</code> 를 보내면 바로 쓸 수 있어요.</span></li>
</ol>
{f'<p class="btns" style="margin-top:14px">{open_btn}</p>' if open_btn else ""}
<p class="note">관리자가 승인한 방에서만 봇이 대답해요.</p></div></section>"""


def render_home(avatar: dict | None = None) -> str:
    def card(i, title, desc):
        img = (f'<img src="{page_src(_FEATURE_IMAGES[i])}" alt="" loading="lazy">'
               if has_image(_FEATURE_IMAGES[i]) else "")
        return f'<div class="card">{img}<h3>{title}</h3><p>{desc}</p></div>'

    intro = (f'<h1>단톡방에서 바로 쓰는<br><b>AI 비서, {BOT_NAME}</b></h1>\n'
             '<p>대화를 기억하고, 필요한 순간에 알려주고, 메이플스토리 전투력까지 계산해요. '
             '카카오톡 단톡방에서 메시지 앞에 !만 붙이면 돼요.</p>\n'
             '<div class="btns"><a class="btn main" href="/#invite">단톡방에 초대하기</a>'
             '<a class="btn" href="/commands">명령어 보기</a></div>')
    if has_image("hero.png"):
        # The generated hero leaves its left side empty for the headline.
        hero_src = page_src("hero.png")
        hero = (f'<section class="hero banner"><img class="hero-bg" src="{hero_src}" alt="{SITE_CHARACTER}" fetchpriority="high">'
                f'<div class="hero-text">{intro}</div></section>')
    else:
        hero = f'<section class="hero"><div>{intro}</div>{_hero_art(avatar)}</section>'
    cards = "".join(card(i, t, d) for i, (t, d) in enumerate(FEATURES))
    latest = list_notices(limit=3)
    latest_html = "".join(_notice_html(n) for n in latest) or '<p class="empty">아직 올라온 공지가 없어요.</p>'
    body = f"""
{hero}
<div class="grid">{cards}</div>
<section class="howto"><h2>이렇게 써요</h2>
<p><code>!오늘 서울 날씨 어때?</code> 메시지 앞에 !를 붙이면 봇이 답해요.</p>
<p><code>!내일 3시에 회의 알려줘</code> 알림은 말로 부탁하면 등록돼요.</p>
<p>봇 메시지에 답장하면 !없이도 이어서 물어볼 수 있어요.</p></section>
{_invite_section()}
<h2 class="section">최근 공지</h2>{latest_html}<p><a class="btn" href="/notices">공지 전체 보기</a></p>
"""
    return _layout(f"{BOT_NAME}: 단톡방 AI 비서", "home", body, "/", (avatar or {}).get("image"))


def render_commands() -> str:
    groups = []
    for title, rows in COMMAND_GROUPS:
        items = "".join(f'<div class="cmd"><code>{html.escape(c)}</code><span>{html.escape(d)}</span></div>'
                        for c, d in rows)
        groups.append(f'<section class="group"><h2>{title}</h2>{items}</section>')
    total = sum(len(rows) for _, rows in COMMAND_GROUPS)
    body = (f'<section class="page"><h1>명령어</h1><p class="sub">{total}개 기능. '
            f'예시처럼 자연스럽게 말해도 알아들어요.</p>{"".join(groups)}</section>')
    return _layout(f"{BOT_NAME}: 명령어", "commands", body, "/commands")


PRIVACY_UPDATED = "2026년 12월 2일"
GITHUB_ISSUES = "https://github.com/tkdgus96/kakaotalk-ai-chatbot/issues"

# (title, [paragraph or bullet lines]). Every statement must match the code:
# chat_log retention follows CHAT_LOG_RETENTION_DAYS (0 = no limit), Nexon keys
# follow maple_keys.KEY_RETENTION_DAYS, images are cached 30 minutes in memory.
_PRIVACY = (
    ("어떤 정보를 저장하나요", (
        "온반봇은 관리자가 승인한 카카오톡 방에서만 동작하고, 그 방에서 아래 정보를 저장해요.",
        "• 대화 내용: 방 메시지 원문(나중에 \"그때 누가 뭐라고 했지\"를 찾기 위한 키워드 검색용)과 일정 분량마다 만든 대화 요약",
        "• 사용자 구분 정보: 카카오톡이 주는 사용자 ID와 그동안 쓴 닉네임. 닉네임이 바뀌어도 같은 사람으로 알아보기 위해 써요",
        "• 사람별 기억: 봇에게 알려 주거나 대화에서 드러난 취향·조건(예: 알레르기)",
        "• 기능별 기록: 알림과 조건 알림, 보스 일정·드랍·정산, 더치페이, 게임 기록",
        "• 넥슨 API 키: !내보스를 위해 직접 등록한 사람만. 암호화해서 저장해요",
        "• 운영 기록: 요청 수, 처리 시간, 오류, 예상 비용. 서비스 점검과 비용 관리용이에요",
    )),
    ("얼마나 보관하나요", (
        "• 넥슨 API 키: 90일 동안 !내보스를 쓰지 않으면 자동으로 지워요. 등록 링크 기록은 만료 다음 날 지워요",
        "• 봇에게 보낸 사진: 그림 참고나 사진 설명을 위해 30분 동안 메모리에만 주소를 두고, 따로 저장하지 않아요",
        "• 대화 내용과 사람별 기억: 지금은 기간 제한 없이 보관해요. 아래 방법으로 지우거나 삭제를 요청할 수 있어요",
        "• 서버 백업: 매일 만들고 14일이 지나면 지워요. 백업에는 넥슨 키를 풀 수 있는 암호화 키를 넣지 않아요",
    )),
    ("직접 지우는 방법", (
        "• !내보스 키삭제: 등록한 넥슨 API 키를 바로 지워요. 넥슨 Open API 사이트에서 애플리케이션을 지우면 키 자체가 폐기돼요",
        "• !기억: 나에 대해 기억하는 내용을 보여줘요. !기억삭제 [키워드]로 지우고, !기억끄기로 새로 기억하지 않게 해요",
        "• 그 밖의 대화 기록 삭제는 아래 문의처로 요청해 주세요",
    )),
    ("밖으로 보내는 정보", (
        "답을 만들려고 필요한 만큼만 아래 서비스에 보내요. 넥슨 API 키는 넥슨 외에는 보내지 않아요.",
        "• OpenAI: 질문과 관련 대화·기억(답변 생성), 그림 요청 문장과 참고 이미지(이미지 생성), 문장 안전성 검사",
        "• 네이버 검색, 넥슨 Open API, 날씨·주가 등 정보 조회 서비스: 검색어와 조회할 대상",
        "• Pollinations: OpenAI 이미지가 실패하거나 하루 한도를 넘었을 때만 그림 요청 문장",
        "• Cloudflare: 이 홈페이지와 키 등록 페이지를 연결하는 터널. 전송 구간 암호화(HTTPS)를 Cloudflare가 처리해요",
    )),
    ("어떻게 보호하나요", (
        "• 넥슨 API 키는 단톡방이 아니라 10분 동안 한 번만 쓸 수 있는 HTTPS 페이지에서만 받고, 넥슨에서 확인된 키만 암호화해서 저장해요",
        "• 키는 카카오톡 사용자 ID에만 연결하고, 닉네임만으로는 등록하거나 꺼내 쓸 수 없어요",
        "• 키는 AI 모델에 전달하지 않고, 로그에도 남기지 않아요. 키를 보여 주는 관리자 기능도 없어요",
        "• 서버의 설정 파일, 데이터베이스, 백업은 서버 관리자 계정만 읽을 수 있어요",
    )),
)


def render_privacy() -> str:
    url = settings.bot_open_chat_url
    open_chat = (f'<a href="{html.escape(url)}" target="_blank" rel="noopener">온반봇 1:1 오픈채팅</a>'
                 if url else "온반봇 1:1 오픈채팅")
    sections = []
    for title, lines in _PRIVACY:
        paras = "".join(f"<p>{html.escape(line)}</p>" for line in lines)
        sections.append(f'<section class="group privacy"><h2>{title}</h2>{paras}</section>')
    contact = (f'<section class="group privacy"><h2>문의</h2><p>{open_chat} 또는 '
               f'<a href="{GITHUB_ISSUES}" target="_blank" rel="noopener">GitHub 이슈</a>로 알려 주세요.</p></section>')
    body = (f'<section class="page"><h1>개인정보 처리 안내</h1>'
            f'<p class="sub">{BOT_NAME}이 무엇을 저장하고 어떻게 지우는지 정리했어요. 최종 수정: {PRIVACY_UPDATED}</p>'
            f'{"".join(sections)}{contact}</section>')
    return _layout(f"{BOT_NAME}: 개인정보 처리 안내", "privacy", body, "/privacy")


def render_notices(category: str | None, health: dict | None) -> str:
    counts = count_notices()
    active = category if category in CATEGORIES else "전체"
    tabs = "".join(
        f'<a class="{"on" if active == c else ""}" href="/notices{"" if c == "전체" else "?category=" + c}">'
        f'{c} ({counts.get(c, 0)})</a>' for c in ("전체", *CATEGORIES)
    )
    checks = (health or {}).get("checks", {})
    if not health:
        status = '<span class="pill"><i class="dot warn"></i>상태 확인 중</span>'
    elif health.get("ok"):
        status = ('<span class="pill"><i class="dot"></i>정상 운영 중</span>'
                  '<span class="pill"><i class="dot"></i>모든 명령어 사용 가능</span>')
    elif checks.get("db") and not checks.get("iris"):
        status = '<span class="pill"><i class="dot warn"></i>카카오톡 연결 점검 중 (답장이 늦을 수 있어요)</span>'
    else:
        status = '<span class="pill"><i class="dot bad"></i>일시적인 장애가 있어요</span>'
    rows = list_notices(category if category in CATEGORIES else None)
    items = "".join(_notice_html(n) for n in rows) or '<p class="empty">아직 올라온 공지가 없어요.</p>'
    body = (f'<section class="page"><h1>공지 및 상태</h1><p class="sub">봇 운영 상태와 공지, 업데이트 소식이에요.</p>'
            f'<div class="status">{status}</div><div class="tabs">{tabs}</div>{items}</section>')
    return _layout(f"{BOT_NAME}: 공지 및 상태", "notices", body, "/notices")
