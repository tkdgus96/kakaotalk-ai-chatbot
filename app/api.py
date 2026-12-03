from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from urllib.parse import parse_qs

from app.boss.render import render_settlement_html
from app.config import settings
from app.dependencies import boss_service, logger
from app.models import KakaoMsg, OutboxAckRequest
from app.services.audit_service import record_audit
from app.services.chat_service import handle_chat
from app.services.iris_service import handle_iris_webhook

router = APIRouter()


async def require_token(request: Request):
    """Opt-in shared-token auth. Disabled when BOT_SHARED_TOKEN is unset so the
    live setup keeps working; enable by setting it + adding ?token=/header."""
    expected = settings.bot_shared_token
    if not expected:
        return
    provided = request.headers.get("X-Bot-Token") or request.query_params.get("token")
    if provided != expected:
        raise HTTPException(status_code=401, detail="unauthorized")


@router.get("/healthz")
async def healthz():
    import asyncio

    import httpx

    from app.boss.db import get_conn

    checks = {}
    try:
        with get_conn() as conn:
            conn.execute("SELECT 1")
        checks["db"] = True
    except Exception:
        checks["db"] = False
    try:
        from app.dependencies import vectorstore

        await asyncio.to_thread(vectorstore._collection.count)
        checks["chroma"] = True
    except Exception:
        checks["chroma"] = False
    try:
        async with httpx.AsyncClient(timeout=4.0) as c:
            r = await c.get(f"{settings.iris_base_url.rstrip('/')}/config")
        checks["iris"] = r.status_code == 200
    except Exception:
        checks["iris"] = False
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) c FROM bot_outbox WHERE status='PENDING'"
            ).fetchone()
        checks["outbox_pending"] = int(row["c"]) if row else 0
    except Exception:
        checks["outbox_pending"] = -1
    ok = checks.get("db") and checks.get("iris")
    return {"ok": bool(ok), "checks": checks}


@router.get("/rooms", dependencies=[Depends(require_token)])
async def list_rooms():
    return {"allowed_rooms": sorted(settings.allowed_rooms)}


@router.post("/rooms/{room_id}", dependencies=[Depends(require_token)])
async def add_room(room_id: int):
    settings.allowed_rooms.add(room_id)
    logger.info("Room added: %s", room_id)
    record_audit("room_added", room_id=room_id)
    return {"allowed_rooms": sorted(settings.allowed_rooms)}


@router.delete("/rooms/{room_id}", dependencies=[Depends(require_token)])
async def remove_room(room_id: int):
    settings.allowed_rooms.discard(room_id)
    logger.info("Room removed: %s", room_id)
    record_audit("room_removed", room_id=room_id)
    return {"allowed_rooms": sorted(settings.allowed_rooms)}


@router.post("/debug", dependencies=[Depends(require_token)])
async def debug_request(request: Request):
    body = await request.json()
    logger.info("Raw request body: %s", body)
    return {"received": body}


@router.post("/chat")
async def chat(data: KakaoMsg):
    return await handle_chat(data)


@router.get("/s/{public_token}", response_class=HTMLResponse)
async def settlement_view(public_token: str):
    found = boss_service.settlement_view(public_token)
    if not found:
        return HTMLResponse("Not found", status_code=404)
    settlement, drops = found
    return HTMLResponse(render_settlement_html(settlement, drops))


_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"}
_SITE_HEADERS = {"Cache-Control": "public, max-age=60", "X-Frame-Options": "DENY"}


@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def site_home():
    from app.services import site

    avatar = None if site.has_image("hero.png") else await site.character_avatar()
    return HTMLResponse(site.render_home(avatar), headers=_SITE_HEADERS)


@router.get("/robots.txt")
async def site_robots():
    from app.services import site

    return PlainTextResponse(site.robots_txt(), headers={"Cache-Control": "public, max-age=3600"})


@router.get("/sitemap.xml")
async def site_sitemap():
    from app.services import site

    return Response(site.sitemap_xml(), media_type="application/xml",
                    headers={"Cache-Control": "public, max-age=3600"})


@router.get("/site/{name}")
async def site_image(name: str):
    from fastapi.responses import FileResponse

    from app.services import site

    path = site.image_path(name)
    if not path:
        raise HTTPException(status_code=404)
    media = "image/webp" if path.suffix == ".webp" else "image/png"
    return FileResponse(path, media_type=media, headers={"Cache-Control": "public, max-age=86400"})


@router.api_route("/commands", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def site_commands():
    from app.services import site

    return HTMLResponse(site.render_commands(), headers=_SITE_HEADERS)


@router.api_route("/privacy", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def site_privacy():
    from app.services import site

    return HTMLResponse(site.render_privacy(), headers=_SITE_HEADERS)


@router.api_route("/notices", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def site_notices(category: str | None = None):
    from app.services import site

    try:
        health = await healthz()
    except Exception:
        health = None
    return HTMLResponse(site.render_notices(category, health), headers={**_SITE_HEADERS, "Cache-Control": "no-cache"})


@router.get("/maple/key/{token}", response_class=HTMLResponse)
async def maple_key_form(token: str):
    from app.services import maple_keys

    link = maple_keys.load_link(token)
    if not link:
        return HTMLResponse(maple_keys.render_message(
            "링크가 만료됐거나 이미 사용됐어요. 카카오톡에서 !내보스 를 다시 입력해 주세요.", False),
            status_code=404, headers=_NO_STORE)
    return HTMLResponse(maple_keys.render_form(link), headers=_NO_STORE)


@router.post("/maple/key/{token}", response_class=HTMLResponse)
async def maple_key_submit(token: str, request: Request):
    from app.services import maple_keys

    if not maple_keys.https_ok() or not maple_keys.enabled():
        return HTMLResponse(maple_keys.render_message("등록이 꺼져 있어요.", False), status_code=403, headers=_NO_STORE)
    raw = (await request.body())[:2048].decode("utf-8", "ignore")
    api_key = (parse_qs(raw).get("api_key") or [""])[0]
    done, message = await maple_keys.register(token, api_key)
    if done:
        return HTMLResponse(maple_keys.render_message(message, True), headers=_NO_STORE)
    link = maple_keys.load_link(token)
    if not link:
        return HTMLResponse(maple_keys.render_message(message, False), status_code=410, headers=_NO_STORE)
    return HTMLResponse(maple_keys.render_form(link, message), status_code=400, headers=_NO_STORE)


@router.post("/iris", dependencies=[Depends(require_token)])
async def iris_webhook(request: Request):
    """Webhook target for the Iris bridge (set Iris web_server_endpoint to
    http://<backend>:8000/iris). Replies are pushed back via Iris /reply,
    not in this HTTP response."""
    try:
        payload = await request.json()
    except Exception:
        return {"ok": False, "message": "invalid json"}
    return await handle_iris_webhook(payload)


@router.get("/iris/rooms", dependencies=[Depends(require_token)])
async def iris_room_map():
    """Current chat_id -> room_id mapping (debugging / IRIS_ROOM_MAP 작성용)."""
    from app.boss.db import get_conn

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT chat_id, room_id, room_name, updated_at FROM iris_room_map ORDER BY updated_at DESC"
        ).fetchall()
    return {"rooms": [dict(r) for r in rows]}


@router.get("/bot/outbox", dependencies=[Depends(require_token)])
async def get_bot_outbox(bot_id: str = "main", limit: int = 10):
    # When the Iris sender owns delivery, the legacy phone-bridge poller must
    # not grab/ack items (it would race and, on failed delivery, drop them).
    # The in-process Iris sender reads the repo directly, so gating the HTTP
    # endpoint here retires the phone contract without affecting delivery.
    if settings.enable_iris_sender:
        return {"bot_id": bot_id, "items": []}
    rows = boss_service.get_pending_outbox(limit=limit)
    return {
        "bot_id": bot_id,
        "items": [
            {
                "id": r["id"],
                "room_id": r["room_id"],
                "room_name": r["room_name"],
                "message": r["message"],
            }
            for r in rows
        ],
    }


@router.post("/bot/outbox/{outbox_id}/ack", dependencies=[Depends(require_token)])
async def ack_bot_outbox(outbox_id: int, body: OutboxAckRequest):
    if settings.enable_iris_sender:
        return {"ok": False, "message": "outbox delivery handled by iris sender"}
    ok = boss_service.ack_outbox(outbox_id, body.status)
    if not ok:
        return {"ok": False, "message": "outbox not found or already acked"}
    return {"ok": True}
