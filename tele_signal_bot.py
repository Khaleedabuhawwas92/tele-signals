# tele_signal_bot.py
# --------------------------------------------
# يلتقط فقط الرسائل المطابقة لشكل "التوصية"
# يحلّل الحقول ويحفظها منسّقة في CSV؛ يتجاهل أي شيء آخر.
# ويبثّ النتائج لإلكترون عبر stdout كسطور تبدأ بـ @SIG@ ...
# يدعم تسجيل دخول تفاعلي (كود/2FA) عبر stdin كسطور تبدأ بـ @CMD@ ...
# --------------------------------------------

import os, csv, re, asyncio, json, threading, sys
from datetime import datetime
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.tl.types import User, Channel, Chat
from telethon.utils import get_display_name
from telethon.errors import rpcerrorlist

# ========= تحميل الإعدادات =========
load_dotenv()

API_ID   = int(os.getenv("TG_API_ID"))
API_HASH = os.getenv("TG_API_HASH")
PHONE    = os.getenv("TG_PHONE", None)
SESSION  = os.getenv("TG_SESSION", "tg_signal_session")

ALLOWED  = [u.strip() for u in os.getenv("TG_ALLOWED_USERNAMES","").split(",") if u.strip()]

CSV_FILE = "signals_log.csv"


# ——— ديناميكية الأهداف + إدارة الهاندلرز ———
active_handlers = []  # [(callback, event_builder), ...]
current_raw_targets = []  # آخر قائمة أرسلها Electron، شكلها ['my_signals_channel', '@user1', ...]

async def _attach_handlers(user_ids, chat_ids):
    # فك كل الهاندلرز القديمة
    for (cb, builder) in list(active_handlers):
        try:
            client.remove_event_handler(cb, builder)
        except Exception:
            pass
    active_handlers.clear()

    # أعد التثبيت وفق القوائم الجديدة
    if user_ids:
        eb = events.NewMessage(from_users=user_ids)
        client.add_event_handler(on_event, eb)
        active_handlers.append((on_event, eb))
    if chat_ids:
        eb = events.NewMessage(chats=chat_ids)
        client.add_event_handler(on_event, eb)
        active_handlers.append((on_event, eb))
    if not user_ids and not chat_ids:
        # تحذير: يستمع للجميع
        eb = events.NewMessage()
        client.add_event_handler(on_event, eb)
        active_handlers.append((on_event, eb))

async def _resolve_from_list(raw_list):
    global resolved_users, resolved_chats
    resolved_users, resolved_chats = [], []
    results = []
    for raw in (raw_list or []):
        q = str(raw or '').strip()
        if not q:
            continue
        try:
            ent = await client.get_entity(q)
            nm = ent_name(ent)
            if isinstance(ent, User):
                resolved_users.append(ent)
            elif isinstance(ent, (Channel, Chat)):
                resolved_chats.append(ent)
            results.append({"query": q, "resolved": nm, "id": getattr(ent, 'id', None)})
        except Exception as e:
            emit_json("resolve_error", {"query": q, "error": str(e)})
    return results

async def _catch_up_for(users, chats, limit=10):
    # نسخة محدّثة للّحاق السريع Targets محددة
    for u in users:
        try:
            async for m in client.iter_messages(u, limit=limit):
                txt = msg_text(m); sig = parse_signal(txt)
                if not sig: continue
                ent = await resolve_message_peer(m, u); name = ent_name(ent)
                save_signal_row(m.date, name, m.id, sig, txt)
                emit_json("signal", {"date_iso": m.date.isoformat(), "peer": name, "message_id": m.id, **sig, "raw_text": txt})
        except Exception as e:
            emit_json("catchup_error", {"peer": ent_name(u), "error": str(e)})
        await asyncio.sleep(0.15)

    for ch in chats:
        try:
            async for m in client.iter_messages(ch, limit=limit):
                txt = msg_text(m); sig = parse_signal(txt)
                if not sig: continue
                ent = await resolve_message_peer(m, ch); name = ent_name(ent)
                save_signal_row(m.date, name, m.id, sig, txt)
                emit_json("signal", {"date_iso": m.date.isoformat(), "peer": name, "message_id": m.id, **sig, "raw_text": txt})
        except Exception as e:
            emit_json("catchup_error", {"peer": ent_name(ch), "error": str(e)})
        await asyncio.sleep(0.15)

async def _set_targets(raw_list):
    """استبدل قائمة الأهداف بالكامل (يُستدعى من Electron)."""
    global current_raw_targets
    current_raw_targets = list(dict.fromkeys([str(x).strip() for x in (raw_list or []) if str(x).strip()]))  # unique + clean
    resolved = await _resolve_from_list(current_raw_targets)
    user_ids = [u.id for u in resolved_users]
    chat_ids = [c.id for c in resolved_chats]
    await _attach_handlers(user_ids, chat_ids)
    targets = [ent_name(u) for u in resolved_users] + [ent_name(c) for c in resolved_chats] or ["ALL"]
    emit_json("listening", {"targets": targets, "csv": CSV_FILE})
    # لِحاق فوري بالأحدث
    await _catch_up_for(resolved_users, resolved_chats)
    emit_json("targets_updated", {"received": current_raw_targets, "resolved": resolved})


# ========= بث JSON لإلكترون =========
def emit_json(prefix_type, payload):
    # Electron يلتقط أي سطر يبدأ بـ "@SIG@ "
    print("@SIG@ " + json.dumps({"type": prefix_type, "data": payload}, ensure_ascii=False), flush=True)

# ========= CSV =========
def ensure_csv():
    if not os.path.exists(CSV_FILE):
        with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                "date_iso","peer","message_id",
                "side","symbol","pair","exchange",
                "entry_from","entry_to",
                "tp1","tp2","tp3","tp4","tp5","tp6",
                "sl","timeframe","volume","signal_date_raw","raw_text"
            ])

def save_signal_row(msg_date, peer_name, mid, sig, raw_text):
    ensure_csv()
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        row = [
            msg_date.isoformat(), peer_name, mid,
            sig.get("side"), sig.get("symbol"), sig.get("pair"), sig.get("exchange"),
            sig.get("entry_from"), sig.get("entry_to"),
            sig.get("tp1"), sig.get("tp2"), sig.get("tp3"), sig.get("tp4"), sig.get("tp5"), sig.get("tp6"),
            sig.get("sl"), sig.get("timeframe"), sig.get("volume"), sig.get("signal_date_raw"),
            (msg_text(raw_text) if isinstance(raw_text, (dict, list)) else str(raw_text or "")).replace("\r"," ").replace("\n"," \\n ")
        ]
        w.writerow(row)

# ========= Helpers =========
def ent_name(e) -> str:
    if not e:
        return "unknown"
    if getattr(e, "username", None):
        return f"@{e.username}"
    if getattr(e, "title", None):
        return e.title
    return get_display_name(e) or str(getattr(e, "id", "unknown"))

def msg_text(m) -> str:
    return (getattr(m, "message", None) or getattr(m, "raw_text", None) or "")

def to_ascii_digits(s: str) -> str:
    # حوّل الأرقام العربية/الفارسية لإنجليزية + نظّف المسافات الخاصة
    if not s: return s
    trans = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
    s = s.translate(trans)
    # استبدال الفراغات غير القابلة للكسر/رموز غريبة بفراغ عادي
    s = s.replace("\u00A0", " ").replace("\u200f"," ").replace("\u200e"," ")
    return s

# ========= Parser (يقبل الشكل اللي اتفقنا عليه) =========
TP_KEYS = ("tp1","tp2","tp3","tp4","tp5","tp6")

def parse_signal(text: str):
    """
    يرجّع dict فيه الحقول إذا كانت الرسالة توصية صحيحة، وإلا None.
    يقبل Buy/Sell , Entry x - y , TP1..TP6 , SL , Exchange/Vol/TF/Date (اختياري).
    """
    if not text: return None
    t = to_ascii_digits(text)
    t_low = t.lower()

    # لازم تحتوي على Buy/Sell + Entry + SL + TP1
    if not re.search(r'\b(buy|sell)\b', t_low): return None
    if not re.search(r'\bentry\b', t_low): return None
    if not re.search(r'\bsl\b', t_low): return None
    if not re.search(r'\btp\s*1\b', t_low) and not re.search(r'\btp1\b', t_low): return None

    # side
    m_side = re.search(r'\b(buy|sell)\b', t_low)
    side = m_side.group(1).upper() if m_side else None

    # Symbol/pair: $SYMBOL/USDT أو NAME/USDT
    m_pair = re.search(r'\b\$?([A-Z0-9]{2,15})\s*/\s*([A-Z]{3,6})', t, re.I)
    symbol, quote, pair = None, None, None
    if m_pair:
        symbol = m_pair.group(1).upper()
        quote  = m_pair.group(2).upper()
        pair   = f"{symbol}/{quote}"

    # Exchange
    m_ex = re.search(r'(?i)exchange\s*[:\-]?\s*([A-Za-z0-9_\-\. ]+)', t)
    exchange = m_ex.group(1).strip() if m_ex else None

    # Entry range: Entry : a - b
    m_entry = re.search(r'(?i)entry\s*[:\-]?\s*([0-9]*\.?[0-9]+)\s*[-–]\s*([0-9]*\.?[0-9]+)', t)
    entry_from = entry_to = None
    if m_entry:
        entry_from = float(m_entry.group(1))
        entry_to   = float(m_entry.group(2))

    # TP1..TP6
    tps = {}
    for i in range(1, 7):
        m_tp = re.search(rf'(?i)\btp\s*{i}\s*[:\-]?\s*([0-9]*\.?[0-9]+)', t)
        tps[f"tp{i}"] = float(m_tp.group(1)) if m_tp else None

    # SL
    m_sl = re.search(r'(?i)\bsl\s*[:\-]?\s*([0-9]*\.?[0-9]+)', t)
    sl = float(m_sl.group(1)) if m_sl else None

    # Timeframe (1H/4H/15m…)
    m_tf = re.search(r'(?i)\b(1m|3m|5m|15m|30m|45m|1h|2h|3h|4h|6h|8h|12h|1d|2d|3d|1w)\b', t_low)
    timeframe = (m_tf.group(1).upper() if m_tf else None)

    # Volume: رقم + M/K + $ (اختياري)
    m_vol = re.search(r'(?i)\bvol\s*[:\-]?\s*([0-9]*\.?[0-9]+)\s*([mk])?\s*\$?', t_low)
    volume = None
    if m_vol:
        val = float(m_vol.group(1))
        suf = m_vol.group(2)
        if suf == 'm': val *= 1_000_000
        elif suf == 'k': val *= 1_000
        volume = val

    # تاريخ خام لو وُجد
    m_date = re.search(r'(\d{4}[-/]\d{1,2}[-/]\d{1,2})', t)
    signal_date_raw = m_date.group(1) if m_date else None

    # تحقق أساسي
    if not side or not sl or not (tps.get("tp1")): return None
    if not (pair or symbol): return None
    if entry_from is None or entry_to is None: return None

    return {
        "side": side,
        "symbol": symbol,
        "pair": pair or (symbol and f"{symbol}/{quote}" if symbol and quote else None),
        "exchange": (exchange and exchange.strip()) or None,
        "entry_from": entry_from,
        "entry_to": entry_to,
        "tp1": tps["tp1"], "tp2": tps["tp2"], "tp3": tps["tp3"], "tp4": tps["tp4"], "tp5": tps["tp5"], "tp6": tps["tp6"],
        "sl": sl,
        "timeframe": timeframe,
        "volume": volume,
        "signal_date_raw": signal_date_raw
    }

# ========= Telethon =========
client = TelegramClient(SESSION, API_ID, API_HASH)
resolved_users, resolved_chats = [], []

# ========= قناة أوامر stdin من Electron =========
_cmd_queue = asyncio.Queue()

def _stdin_reader(loop):
    for line in sys.stdin:
        s = line.strip()
        if not s.startswith('@CMD@ '):
            continue
        try:
            obj = json.loads(s[6:])
        except Exception:
            continue
        loop.call_soon_threadsafe(_cmd_queue.put_nowait, obj)

async def wait_cmd(op, timeout=None):
    """ينتظر أمراً معيناً (code / password) من Electron."""
    while True:
        try:
            obj = await asyncio.wait_for(_cmd_queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        if obj.get('op') == op:
            return obj

# ========= تسجيل الدخول التفاعلي =========
async def interactive_login():
    """تسجيل دخول تفاعلي: يطلب كود وباسوورد (إن لزم) من Electron."""
    await client.connect()
    if await client.is_user_authorized():
        emit_json("status", {"stage": "already_authorized"})
        return

    if not PHONE:
        emit_json("login_error", {"kind": "no_phone", "msg": "TG_PHONE غير موجود في .env"})
        raise SystemExit(1)

    # أرسل كود لرقم الهاتف
    try:
        await client.send_code_request(PHONE)
        emit_json("login_code_required", {"phone": PHONE})
    except rpcerrorlist.PhoneNumberInvalidError:
        emit_json("login_error", {"kind": "invalid_phone"})
        raise
    except rpcerrorlist.PhoneNumberBannedError:
        emit_json("login_error", {"kind": "phone_banned"})
        raise

    # انتظر الكود من Electron
    while True:
        cmd = await wait_cmd("code", timeout=300)  # 5 دقائق
        if not cmd:
            emit_json("login_error", {"kind":"timeout_code"})
            raise SystemExit(1)
        code = str(cmd.get("code","")).strip()
        try:
            await client.sign_in(PHONE, code)
            break
        except rpcerrorlist.SessionPasswordNeededError:
            # الحساب عليه 2FA
            emit_json("login_password_required", {"phone": PHONE})
            while True:
                pwd_cmd = await wait_cmd("password", timeout=600)  # 10 دقائق
                if not pwd_cmd:
                    emit_json("login_error", {"kind": "timeout_password"})
                    raise SystemExit(1)
                try:
                    await client.sign_in(password=str(pwd_cmd.get("password","")))
                    break
                except Exception as e:
                    emit_json("login_error", {"kind":"bad_password", "msg": str(e)})
                    emit_json("login_password_required", {"phone": PHONE})
                    continue
            break
        except rpcerrorlist.PhoneCodeInvalidError:
            emit_json("login_code_invalid", {})
            emit_json("login_code_required", {"phone": PHONE})
            continue
        except rpcerrorlist.PhoneCodeExpiredError:
            emit_json("login_code_expired", {})
            await client.send_code_request(PHONE)
            emit_json("login_code_required", {"phone": PHONE})
            continue

# ========= Helpers لتحسين اسم الـ Peer =========
async def resolve_message_peer(m, fallback=None):
    ent = getattr(m, 'chat', None)
    if ent is not None:
        return ent
    try:
        return await m.get_chat()
    except Exception:
        pass
    try:
        pid = getattr(m, 'peer_id', None) or getattr(m, 'from_id', None)
        if pid:
            return await client.get_entity(pid)
    except Exception:
        pass
    return fallback

async def resolve_event_peer(ev, fallback=None):
    ent = getattr(ev, 'chat', None)
    if ent is not None:
        return ent
    try:
        return await ev.get_chat()
    except Exception:
        pass
    try:
        pid = getattr(ev.message, 'peer_id', None)
        if pid:
            return await client.get_entity(pid)
    except Exception:
        pass
    return fallback

# ========= Resolve targets =========
async def resolve_targets():
    if not ALLOWED:
        print("⚠️ TG_ALLOWED_USERNAMES فارغة — سيستمع لكل شيء (غير مفضل).")
        emit_json("warn", {"msg": "TG_ALLOWED_USERNAMES فارغة — سيستمع لكل شيء."})
        return
    for raw in ALLOWED:
        q = raw.strip()
        try:
            ent = await client.get_entity(q)
            if isinstance(ent, User):
                resolved_users.append(ent)
            elif isinstance(ent, (Channel, Chat)):
                resolved_chats.append(ent)
            print(f"🔗 Resolved {raw} -> {ent_name(ent)} (id={getattr(ent,'id',None)})")
            emit_json("resolved", {"query": raw, "resolved": ent_name(ent), "id": getattr(ent,'id',None)})
        except Exception as e:
            print(f"❌ تعذّر حل {raw}: {e}")
            emit_json("resolve_error", {"query": raw, "error": str(e)})

# ========= Catch-up =========
async def catch_up():
    # يجلب آخر 10 من كل هدف لكنه يسجل فقط إن كانت توصية صحيحة
    for u in resolved_users:
        try:
            async for m in client.iter_messages(u, limit=10):
                txt = msg_text(m)
                sig = parse_signal(txt)
                if not sig:
                    continue
                ent = await resolve_message_peer(m, u)
                name = ent_name(ent)
                print(f"📥 [catchup {name}] {m.id} :: {m.date}\n✅ SIGNAL: {sig}\n{'-'*60}")
                save_signal_row(m.date, name, m.id, sig, txt)
                row_out = {"date_iso": m.date.isoformat(), "peer": name, "message_id": m.id, **sig, "raw_text": txt}
                emit_json("signal", row_out)
        except Exception as e:
            print(f"⚠️ catch_up user {ent_name(u)}: {e}")
            emit_json("catchup_error", {"peer": ent_name(u), "error": str(e)})
        await asyncio.sleep(0.2)

    for ch in resolved_chats:
        try:
            async for m in client.iter_messages(ch, limit=10):
                txt = msg_text(m)
                sig = parse_signal(txt)
                if not sig:
                    continue
                ent = await resolve_message_peer(m, ch)
                name = ent_name(ent)
                print(f"📥 [catchup {name}] {m.id} :: {m.date}\n✅ SIGNAL: {sig}\n{'-'*60}")
                save_signal_row(m.date, name, m.id, sig, txt)
                row_out = {"date_iso": m.date.isoformat(), "peer": name, "message_id": m.id, **sig, "raw_text": txt}
                emit_json("signal", row_out)
        except Exception as e:
            print(f"⚠️ catch_up chat {ent_name(ch)}: {e}")
            emit_json("catchup_error", {"peer": ent_name(ch), "error": str(e)})
        await asyncio.sleep(0.2)

# ========= Event handler =========
async def on_event(event):
    # يلتقط الجديد فقط لو هو توصية صحيحة
    txt = msg_text(event.message)
    sig = parse_signal(txt)
    if not sig:
        return  # تجاهل غير التوصيات

    ent = await resolve_event_peer(event, None)
    name = ent_name(ent)
    print(f"✅ [new {name}] {event.message.id} :: {event.message.date}\nSIGNAL: {sig}\n{'-'*60}")
    save_signal_row(event.message.date, name, event.message.id, sig, txt)
    row_out = {"date_iso": event.message.date.isoformat(), "peer": name, "message_id": event.message.id, **sig, "raw_text": txt}
    emit_json("signal", row_out)
# داخل tele_signal_bot.py (حيث توجد _stdin_reader و _cmd_queue)
async def cmd_loop():
    while True:
        obj = await _cmd_queue.get()
        op = obj.get('op')

        if op == 'enter':
            sig = obj.get('signal', {})
            try:
                need = all(k in sig for k in ('side','pair','entry_from','entry_to','sl'))
                if not need:
                    emit_json('enter_error', {'reason':'missing_fields', 'message_id': sig.get('message_id')})
                    continue
                emit_json('enter_ack', {
                    'message_id': sig.get('message_id'),
                    'pair': sig.get('pair') or sig.get('symbol'),
                    'side': sig.get('side'),
                    'entry': [sig.get('entry_from'), sig.get('entry_to')],
                    'sl': sig.get('sl')
                })
            except Exception as e:
                emit_json('enter_error', {'reason': str(e), 'message_id': sig.get('message_id')})

        elif op == 'set_targets':
            # مثال payload: {"op":"set_targets", "usernames":["my_signals_channel","@SomeVIP"]}
            raw_list = obj.get('usernames') or obj.get('targets') or obj.get('list') or []
            try:
                await _set_targets(raw_list)
            except Exception as e:
                emit_json("targets_error", {"error": str(e), "payload": raw_list})

        elif op == 'list_targets':
            emit_json("targets", {"raw": current_raw_targets,
                                  "resolved": [ent_name(u) for u in resolved_users] + [ent_name(c) for c in resolved_chats]})
        # يمكنك لاحقًا إضافة: add_target/remove_target...


# ========= Main =========
async def main():
    emit_json("status", {"stage": "starting"})

    # شغّل قارئ stdin في ثريد منفصل (لاستقبال @CMD@ من Electron)
    loop = asyncio.get_running_loop()
    threading.Thread(target=_stdin_reader, args=(loop,), daemon=True).start()

    # تسجيل دخول تفاعلي
    await interactive_login()
    emit_json("status", {"stage": "started"})
    print("🟢 Started. Resolving targets…")

    # ======== المسار المُفضّل: أهداف ديناميكية عبر _set_targets ========
    try:
        # يركّب الهاندلرز + يعمل catch-up، ويرسل @SIG@ 'listening'
        await _set_targets(ALLOWED)
    except NameError:
        # ======== مسار احتياطي لو ما أضفت _set_targets بعد ========
        await resolve_targets()

        user_ids = [u.id for u in resolved_users]
        chat_ids = [c.id for c in resolved_chats]

        if user_ids:
            client.add_event_handler(on_event, events.NewMessage(from_users=user_ids))
        if chat_ids:
            client.add_event_handler(on_event, events.NewMessage(chats=chat_ids))
        if not user_ids and not chat_ids:
            # لو ALLOWED فاضي: استمع لكل شيء (تحذير: قد تكون رسائل كثيرة)
            client.add_event_handler(on_event, events.NewMessage())

        targets = [ent_name(u) for u in resolved_users] + [ent_name(c) for c in resolved_chats] or ["ALL"]
        print("👂 Listening to:", targets)
        print("📎 سيتم حفظ التوصيات فقط في:", CSV_FILE)
        emit_json("listening", {"targets": targets, "csv": CSV_FILE})

        # اختبار فوري (آخر 10/هدف)
        await catch_up()

    # صار جاهز للاستماع + استقبال أوامر Electron (set_targets/code/password/enter ...)
    emit_json("status", {"stage": "listening"})
    asyncio.create_task(cmd_loop())

    print("🟢 Listening for new messages… (signals only)")
    await client.run_until_disconnected()


if __name__ == "__main__":
    client.loop.run_until_complete(main())

