import asyncio
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from telethon import TelegramClient, utils
from telethon.sessions import StringSession
from telethon.tl.types import InputMessagesFilterDocument
from vercel import blob

app = FastAPI()
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("qatra")
PREFIX = "qatra-v21/"
REQUIRED = ("BOT_TOKEN", "OWNER_ID", "WEBHOOK_SECRET", "API_ID", "API_HASH", "TELEGRAM_SESSION")
FORMATS = ("epub", "azw3", "mobi", "kfx")
PAGE = 8

def normalize(value):
    value = value.strip().removeprefix("https://t.me/").removeprefix("@").rstrip("/").lower()
    return value if re.fullmatch(r"[a-z0-9_]{5,32}|-100[0-9]{5,16}", value) else None

def defaults():
    return {c for x in os.getenv("BOOK_CHANNELS", "").split(",") if (c := normalize(x))}

def button(text, data):
    return {"text": text, "callback_data": data}

def keyboard(rows):
    return {"inline_keyboard": rows}

def menu():
    return keyboard([[button("📚 قنواتي", "scan:0"), button("✅ القنوات المضافة", "manage:0")],
                     [button("⚙️ الصيغة", "formats"), button("📊 الحالة", "status")],
                     [button("❔ مساعدة", "help")]])

async def telegram(h, method, payload):
    r = await h.post("https://api.telegram.org/bot" + os.environ["BOT_TOKEN"] + "/" + method, json=payload)
    # Avoid logging URLs with the bot token, even on failed requests.
    if r.status_code != 200 or not r.json().get("ok"):
        raise RuntimeError("Telegram API request failed")
    return r.json().get("result")

async def send(h, chat, text, markup=None, message_id=None):
    payload = {"chat_id": chat, "text": text[:4000]}
    if markup is not None:
        payload["reply_markup"] = markup
    if message_id is not None:
        try:
            await telegram(h, "editMessageText", {**payload, "message_id": message_id})
            return
        except RuntimeError:
            pass
    await telegram(h, "sendMessage", payload)

async def state():
    # Store immutable, per-setting events. Listing the object names avoids stale
    # CDN reads and prevents concurrent changes to separate channels being lost.
    latest = {}
    async for item in blob.query_blobs(prefix=PREFIX):
        p = item.pathname[len(PREFIX):].split("/")
        if len(p) != 3 or p[0] not in ("channels", "format"):
            continue
        m = re.fullmatch(r"(\d+)-([a-z0-9]+)\.json", p[2])
        if not m:
            continue
        key = (p[0], p[1])
        revision = int(m.group(1))
        if key not in latest or revision > latest[key][0]:
            latest[key] = (revision, m.group(2))
    chosen = defaults()
    fmt = "all"
    for (kind, key), (_, value) in latest.items():
        if kind == "channels" and normalize(key):
            if value == "on":
                chosen.add(key)
            elif value == "off":
                chosen.discard(key)
        elif kind == "format" and key == "preferred" and value in ("all", *FORMATS):
            fmt = value
    return chosen, fmt

async def record(kind, key, value, revision):
    # Unique update ID makes a Telegram retry idempotent.
    await blob.put_blob(
        f"{PREFIX}{kind}/{key}/{revision:020d}-{value}.json",
        b"{}", access="private", content_type="application/json",
        allow_overwrite=True, add_random_suffix=False,
    )

@asynccontextmanager
async def account():
    client = TelegramClient(StringSession(os.environ["TELEGRAM_SESSION"]),
                            int(os.environ["API_ID"]), os.environ["API_HASH"],
                            connection_retries=0, request_retries=0, timeout=8)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram session authorization required")
        yield client
    finally:
        await client.disconnect()

async def dialogs(client):
    result = {}
    async for d in client.iter_dialogs(limit=300):
        if d.is_channel and getattr(d.entity, "broadcast", False):
            key = (getattr(d.entity, "username", None) or str(utils.get_peer_id(d.entity))).lower()
            result[key] = (d.name or key, d.entity)
    return result

def page_rows(items, chosen, mode, page):
    page = max(0, min(page, max(0, (len(items) - 1) // PAGE)))
    rows = []
    for key, name in items[page * PAGE:(page + 1) * PAGE]:
        active = key in chosen
        action = "off" if active else "on"
        rows.append([button(("✅ " if active else "⬜ ") + name[:55], f"set:{action}:{key}:{mode}:{page}")])
    nav = []
    if page > 0:
        nav.append(button("السابق", f"{mode}:{page-1}"))
    if (page + 1) * PAGE < len(items):
        nav.append(button("التالي", f"{mode}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([button("تم / الرئيسية", "home")])
    return rows, page

async def show_channels(h, chat, mode, page, chosen, message_id=None):
    async with account() as c:
        found = await dialogs(c)
    if mode == "scan":
        items = sorted([(k, v[0]) for k, v in found.items()], key=lambda a: a[1].casefold())
    else:
        items = sorted([(k, found.get(k, (k, None))[0]) for k in chosen], key=lambda a: a[1].casefold())
    rows, page = page_rows(items, chosen, mode, page)
    title = "اختر قنوات الكتب التي تملك إذن استخدام محتواها:" if mode == "scan" else "اضغط القناة لإزالتها:"
    await send(h, chat, f"{title}\nالمضافة: {len(chosen)} | الصفحة: {page+1}\nكل اختيار يُحفظ مباشرة.", keyboard(rows), message_id)

HELP = """Qatra Kindle V2.1
أرسل اسم كتاب للبحث داخل القنوات المختارة والمصرح بها.
/scan — اختر قنواتك بالأزرار
/channels — إدارة القنوات
/add @channel — إضافة بالاسم
/remove @channel — حذف
/search اسم الكتاب — البحث
/author اسم المؤلف — البحث بالنص
/format — اختيار الصيغة
/test — اختبار الاتصال
/status — حالة التخزين والبوت
/settings — الإعدادات
/stats — عدد القنوات
/help — المساعدة"""

@app.get("/")
async def health():
    return {"service": "Qatra Kindle", "version": "2.1", "configured": all(os.getenv(k) for k in REQUIRED),
            "storage_configured": bool(os.getenv("BLOB_READ_WRITE_TOKEN") or os.getenv("BLOB_STORE_ID"))}

async def search(query, chosen, fmt):
    hits = []
    async with account() as c:
        found = await dialogs(c)
        async def channel_search(key):
            try:
                target = found[key][1] if key in found else (int(key) if key.startswith("-100") else key)
                async for m in c.iter_messages(target, search=query[:150], filter=InputMessagesFilterDocument, limit=8):
                    name = m.file.name if m.file else None
                    if not name or "." not in name:
                        continue
                    ext = name.rsplit(".", 1)[1].lower()
                    if ext not in FORMATS or (fmt != "all" and ext != fmt):
                        continue
                    if key.startswith("-100"):
                        link = f"https://t.me/c/{key[4:]}/{m.id}"
                    else:
                        link = f"https://t.me/{key}/{m.id}"
                    hits.append((name, ext, link))
            except Exception:
                log.warning("A configured channel could not be searched")
        for key in sorted(chosen)[:30]:
            await channel_search(key)
    return hits

@app.post("/webhook")
async def webhook(req: Request):
    if not all(os.getenv(k) for k in REQUIRED):
        raise HTTPException(503)
    if not hmac.compare_digest(req.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), os.environ["WEBHOOK_SECRET"]):
        raise HTTPException(403)
    update = await req.json()
    callback = update.get("callback_query")
    msg = callback.get("message", {}) if callback else update.get("message", {})
    sender = callback.get("from", {}) if callback else msg.get("from", {})
    chat = msg.get("chat", {})
    if chat.get("type") != "private" or str(sender.get("id")) != os.environ["OWNER_ID"]:
        return {"ok": True}
    cid = chat["id"]
    revision = int(update.get("update_id", 0))
    text = msg.get("text", "").strip()
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@", 1)[0] if cmd.startswith("/") else cmd
    async with httpx.AsyncClient(timeout=10) as h:
        try:
            if callback:
                await telegram(h, "answerCallbackQuery", {"callback_query_id": callback["id"]})
            data = callback.get("data", "") if callback else ""
            mid = msg.get("message_id") if callback else None
            if cmd == "/start" and not callback or data == "home":
                await send(h, cid, "Qatra Kindle V2.1\nاختر من القائمة أو أرسل اسم كتاب.", menu(), mid)
                return {"ok": True}
            if cmd == "/help" and not callback or data == "help":
                await send(h, cid, HELP, menu(), mid)
                return {"ok": True}
            chosen, fmt = await state()
            if data.startswith("set:"):
                _, value, key, mode, page = data.split(":")
                if normalize(key) != key or value not in ("on", "off") or mode not in ("scan", "manage"):
                    raise ValueError("invalid selection")
                if value == "on" and key not in chosen:
                    if len(chosen) >= 30:
                        await send(h, cid, "الحد الحالي 30 قناة.")
                        return {"ok": True}
                    async with account() as c:
                        if key not in await dialogs(c):
                            raise ValueError("channel no longer subscribed")
                await record("channels", key, value, revision)
                (chosen.add if value == "on" else chosen.discard)(key)
                await show_channels(h, cid, mode, int(page), chosen, mid)
            elif data.startswith(("scan:", "manage:")):
                mode, page = data.split(":")
                await show_channels(h, cid, mode, int(page), chosen, mid)
            elif data.startswith("format:"):
                value = data.split(":")[1]
                if value not in ("all", *FORMATS):
                    raise ValueError("format")
                await record("format", "preferred", value, revision)
                await send(h, cid, "تم حفظ الصيغة: " + value.upper(), menu(), mid)
            elif data == "formats" or cmd == "/format" and not callback:
                await send(h, cid, "الصيغة الحالية: " + fmt.upper(), keyboard([
                    [button(v.upper(), "format:" + v) for v in ("all", *FORMATS)[:3]],
                    [button(v.upper(), "format:" + v) for v in FORMATS[2:]],
                    [button("رجوع", "home")]]), mid)
            elif data == "status" or cmd in ("/status", "/stats", "/settings") and not callback:
                await send(h, cid, f"V2.1\nالتخزين: متصل\nالقنوات: {len(chosen)}\nالصيغة: {fmt.upper()}", menu(), mid)
            elif cmd == "/scan" and not callback:
                await show_channels(h, cid, "scan", 0, chosen)
            elif cmd == "/channels" and not callback:
                await show_channels(h, cid, "manage", 0, chosen)
            elif cmd in ("/add", "/remove") and not callback:
                key = normalize(arg)
                if not key:
                    await send(h, cid, "استخدم /scan للاختيار أو " + cmd + " @channel")
                elif cmd == "/add" and key not in chosen and len(chosen) >= 30:
                    await send(h, cid, "الحد الحالي 30 قناة.")
                else:
                    if cmd == "/add":
                        async with account() as c:
                            entity = await c.get_entity(int(key) if key.startswith("-100") else key)
                            if not getattr(entity, "broadcast", False):
                                raise ValueError("not a channel")
                    await record("channels", key, "on" if cmd == "/add" else "off", revision)
                    await send(h, cid, "تم حفظ التغيير ✅", menu())
            elif cmd == "/test" and not callback:
                async with account() as c:
                    found = await dialogs(c)
                await send(h, cid, f"اتصال تيلقرام: ناجح\nالتخزين: ناجح\nاشتراكات القنوات المتاحة: {len(found)}", menu())
            elif not callback and text:
                query = arg.strip() if cmd in ("/search", "/author") else text
                if cmd.startswith("/") and cmd not in ("/search", "/author") or not query:
                    await send(h, cid, HELP, menu())
                elif not chosen:
                    await send(h, cid, "اختر قناة أولاً باستخدام /scan.", menu())
                else:
                    await send(h, cid, "جاري البحث…")
                    try:
                        hits = await asyncio.wait_for(search(query, chosen, fmt), 35)
                    except asyncio.TimeoutError:
                        await send(h, cid, "انتهت مهلة البحث. قلل عدد القنوات وحاول مجدداً.")
                        return {"ok": True}
                    hits.sort(key=lambda a: a[1] != "epub")
                    seen = set()
                    lines = []
                    for name, ext, link in hits:
                        key = name.casefold()
                        if key not in seen:
                            seen.add(key)
                            lines.append(name[:200] + "\n" + link)
                    await send(h, cid, "\n\n".join(lines[:8]) or "لا توجد نتائج مطابقة.")
        except Exception as e:
            # Record type only, never credentials, message content or channel names.
            log.warning("Request failed: %s", type(e).__name__)
            await send(h, cid, "تعذر إكمال الطلب. جرّب /test أو /start.")
    return {"ok": True}
