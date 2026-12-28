"""
Telegram Paid Channel Subscription Bot  (MongoDB, Razorpay)  - Banking Titanss flow
Home -> Buy Plans -> Channel -> Plan -> Checkout (QR ya Razorpay link) -> Payment Done (screenshot) -> Admin approve -> one-time link
Admin panel (/admin): channels (rename/description), plans (name/days/price), coupons,
Razorpay link, brand, texts, banners (photo/GIF per screen)

ENV: BOT_TOKEN, ADMIN_IDS (comma), DATABASE_URL (MongoDB url), CONTACT_USERNAME, DB_NAME (optional)
"""
import os, re, time, html, logging, asyncio, threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from pymongo import MongoClient, ReturnDocument
from telegram import (InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup, Update,
                      InputMediaPhoto, InputMediaAnimation, InputMediaVideo)
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler, ChatJoinRequestHandler,
                          ChatMemberHandler, MessageHandler, TypeHandler, ContextTypes, filters)

BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip()}
MONGO_URL = (os.getenv("DATABASE_URL") or os.getenv("MONGO_URL") or "").strip()
DB_NAME = os.getenv("DB_NAME", "subbot")
CONTACT = os.getenv("CONTACT_USERNAME", "").strip().lstrip("@")
DEFAULT_RZP_LINK = "https://razorpay.me/@acharjee"
LIFETIME_DAYS = 3650
QR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qr.png")   # sirf QR wali image

logging.basicConfig(level=logging.INFO)
esc = html.escape

# ---------------------------------------------------------------- DB (MongoDB)
client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=20000)
M = client[DB_NAME]
NOID = {"_id": 0}

DEFAULTS = {
    "rzp_link": DEFAULT_RZP_LINK,
    "brand": "BANKING TITANSS",
    "welcome": "<i>Choose an option below.</i>",
    "rzp_note": "Screenshot me <b>amount, date aur Payment ID</b> saaf dikhna chahiye.\n"
                "<i>Amount, date and Payment ID must be clearly visible.</i>",
    "success": "🎉 Payment approve ho gaya! Neeche aapka one-time join link hai.",
}
BANNER_KEYS = [("all", "🌐 All screens (default)"), ("home", "🏠 Home / My Plans / History"),
               ("channels", "📺 Channel list"), ("plans", "💎 Channel plans"), ("plan", "🎫 Plan page")]
HTML_KEYS = ("welcome", "rzp_note", "success")


def next_id(name):
    r = M.counters.find_one_and_update({"_id": name}, {"$inc": {"n": 1}}, upsert=True,
                                       return_document=ReturnDocument.AFTER)
    return r["n"]


def get(key):
    d = M.settings.find_one({"_id": key})
    return d["value"] if d else DEFAULTS[key]


def put(key, val):
    M.settings.update_one({"_id": key}, {"$set": {"value": val}}, upsert=True)


def get_banner(key):
    d = M.settings.find_one({"_id": "banner_" + key})
    return d["value"] if d else None


def channels_all():
    return list(M.channels.find({}, NOID).sort("id", 1))


def channel(cid):
    return M.channels.find_one({"id": int(cid)}, NOID)


def plans_of(cid):
    return list(M.plans.find({"channel_id": int(cid)}, NOID).sort("days", 1))


def plan_info(pid):
    p = M.plans.find_one({"id": int(pid)}, NOID)
    if not p:
        return None
    c = channel(p["channel_id"]) or {}
    p["name"] = c.get("name", "?")
    p["desc"] = c.get("desc", "")
    p["chat_id"] = c.get("chat_id")
    return p


def fmt_duration(d, cap=True):
    """Lifetime / minutes (jab < 1 ghanta) / hours (jab days < 1) / days — sab ek jagah se."""
    if d >= LIFETIME_DAYS:
        return "Lifetime"
    total_min = d * 1440
    if total_min < 60:
        mins = max(1, round(total_min))
        unit = ("Minute" if cap else "minute") + ("s" if mins != 1 else "")
        return f"{mins} {unit}"
    if d < 1:
        hrs = max(1, round(d * 24))
        unit = ("Hour" if cap else "hour") + ("s" if hrs != 1 else "")
        return f"{hrs} {unit}"
    unit = "Days" if cap else "days"
    if float(d).is_integer():
        return f"{int(d)} {unit}"
    return f"{d:.1f} {unit}"


def parse_duration(tok):
    """'10m' -> 10 minute, '1h' -> 1 ghanta, '3d' ya sirf '3' -> 3 din. None = samajh nahi aaya."""
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|d|day|days)?$",
                tok.strip().lower())
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "d"
    if unit.startswith("m"):
        return num / 1440.0
    if unit.startswith("h"):
        return num / 24.0
    return num


def plan_title(p):
    return p.get("label") or ("Lifetime Validity" if p["days"] >= LIFETIME_DAYS else fmt_duration(p["days"]))


def plan_dur(p):
    return fmt_duration(p["days"], cap=False)


def contact_line():
    return f"\n\n📞 Koi problem ho to contact karo: @{CONTACT}" if CONTACT else ""


def is_admin(uid):
    return uid in ADMINS


def fmt_date(ts):
    return time.strftime("%d %b %Y", time.localtime(ts))


def fmt_datetime(ts):
    return time.strftime("%d %b %Y, %I:%M %p", time.localtime(ts))


def brand():
    return esc(get("brand"))


def track_user(uid):
    """Broadcast list ke liye: jisne bhi kabhi /start kiya, uski id save ho jati hai."""
    M.users.update_one({"id": uid}, {"$set": {"blocked": False}, "$setOnInsert": {"id": uid}}, upsert=True)


async def track_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bot ko jis user ka bhi koi update aaye (message/button/join request), wo broadcast list me save."""
    u = update.effective_user
    if u and not u.is_bot:
        try:
            M.users.update_one({"id": u.id}, {"$set": {"blocked": False, "name": u.full_name,
                                                        "username": u.username or ""},
                                              "$setOnInsert": {"id": u.id, "joined": int(time.time())}},
                               upsert=True)
        except Exception as e:
            logging.warning("track failed: %s", e)


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """User ne bot block/unblock kiya to flag update (private chat)."""
    cm = update.my_chat_member
    if not cm or cm.chat.type != "private":
        return
    blocked = cm.new_chat_member.status in ("kicked", "left")
    M.users.update_one({"id": cm.chat.id}, {"$set": {"blocked": blocked}, "$setOnInsert": {"id": cm.chat.id}},
                       upsert=True)


def _uid(d):
    """Purane/alag format ke records se bhi user id nikalo (id / user_id / _id)."""
    for k in ("id", "user_id", "_id"):
        v = d.get(k)
        try:
            if v is not None and int(v) > 0:
                return int(v)
        except (TypeError, ValueError):
            continue
    return None


def audience():
    """Broadcast ke liye sabhi known users (blocked ko chhodkar). Kharab record ho to skip."""
    ids = set()
    blocked = set()
    for d in M.users.find({}):
        u = _uid(d)
        if u is None:
            continue
        (blocked if d.get("blocked") else ids).add(u)
    for coll in (M.subs, M.payments, M.pending):
        for v in coll.distinct("user_id"):
            try:
                ids.add(int(v))
            except (TypeError, ValueError):
                pass
    return sorted(ids - blocked), len(blocked)


# ---------------------------------------------------------------- rendering helpers
async def show(update, text, kb=None):
    """plain text screen (admin panel)"""
    markup = Markup(kb) if kb else None
    qy = update.callback_query
    if qy:
        try:
            await qy.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            await qy.message.reply_text(text, reply_markup=markup, parse_mode="HTML")
    else:
        await update.effective_message.reply_text(text, reply_markup=markup, parse_mode="HTML")


def media_obj(kind, media, caption):
    cls = {"photo": InputMediaPhoto, "anim": InputMediaAnimation, "video": InputMediaVideo}[kind]
    return cls(media, caption=caption, parse_mode="HTML")


async def send_new(bot, chat_id, text, markup, bn):
    if bn:
        kind, m = bn
        try:
            if hasattr(m, "seek"):
                m.seek(0)
            fn = {"photo": bot.send_photo, "anim": bot.send_animation, "video": bot.send_video}[kind]
            await fn(chat_id, m, caption=text, parse_mode="HTML", reply_markup=markup)
            return
        except Exception as e:
            logging.warning("media send failed: %s", e)
    await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


async def render(update, context, text, kb, key=None, media=None):
    """User screen: banner (photo/GIF) + caption + buttons. Same message edit hota hai (KIYO jaisa)."""
    markup = Markup(kb) if kb else None
    bn = media
    if bn is None and key:
        b = get_banner(key) or get_banner("all")
        if b:
            bn = (b["type"], b["file_id"])
    if bn and len(text) > 1024:
        bn = None
    qy = update.callback_query
    chat_id = update.effective_chat.id
    if qy:
        msg = qy.message
        has_media = bool(msg.photo or msg.animation or msg.video)
        try:
            if bn and has_media:
                if hasattr(bn[1], "seek"):
                    bn[1].seek(0)
                await qy.edit_message_media(media_obj(bn[0], bn[1], text), reply_markup=markup)
                return
            if not bn and not has_media:
                await qy.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
                return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            logging.info("edit failed, resend: %s", e)
        try:
            await msg.delete()
        except Exception:
            pass
    await send_new(context.bot, chat_id, text, markup, bn)


def check_coupon(code, channel_id=None):
    c = M.coupons.find_one({"code": code.strip().upper()}, NOID)
    if not c:
        return None, "❌ Coupon galat hai."
    scope = c.get("channel_id") or 0
    if scope and channel_id is not None and scope != channel_id:
        return None, "❌ Ye coupon is channel ke liye valid nahi hai."
    if c["max_uses"] and c["used"] >= c["max_uses"]:
        return None, "❌ Is coupon ki limit khatam ho gayi."
    return c, None


def final_price(price, c):
    if not c:
        return price
    if c["kind"] == "percent":
        price = price - price * c["value"] / 100
    else:
        price = price - c["value"]
    return max(1, round(price))


def calc(context, pid):
    p = plan_info(pid)
    ud = context.user_data
    order = ud.get("order")
    if not order or order["plan"] != pid:
        order = ud["order"] = {"plan": pid, "coupon": None}
    coupon = None
    if order["coupon"] and p:
        coupon, _ = check_coupon(order["coupon"], p["channel_id"])
    return p, coupon, final_price(p["price"], coupon) if p else 0


# ---------------------------------------------------------------- user screens
def home_kb():
    kb = [[Btn("💎 Buy Plans", callback_data="buy"), Btn("🎫 My Plans", callback_data="my")],
          [Btn("🧾 Payment History", callback_data="hist")]]
    if CONTACT:
        kb.append([Btn("💬 Help & Support", url=f"https://t.me/{CONTACT}")])
    return kb


async def home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await", None)
    track_user(update.effective_user.id)
    text = f"✦ <b>{brand()}</b>\nMembership\n\n{get('welcome')}"
    await render(update, context, text, home_kb(), key="home")


async def buy_screen(update, context):
    chs = channels_all()
    if not chs:
        return await render(update, context, "Abhi koi channel available nahi hai.",
                            [[Btn("‹ Main menu", callback_data="home")]], key="channels")
    text = (f"<b>{brand()} COLLECTION</b>\n📺 <b>Choose a channel</b>\n\n"
            f"<i>Select a channel to see its plans.</i>")
    kb = [[Btn(c["name"], callback_data=f"ch:{c['id']}")] for c in chs]
    kb.append([Btn("‹ Main menu", callback_data="home")])
    await render(update, context, text, kb, key="channels")


async def channel_screen(update, context, cid):
    c = channel(cid)
    if not c:
        return await buy_screen(update, context)
    text = f"💎 <b>Channel plans</b>\n\n📺 <b>{esc(c['name'])}</b>\n"
    if c.get("desc"):
        text += f"\n{c['desc']}\n"
    text += "\n<i>Select a plan below.</i>"
    plans = plans_of(cid)
    kb = [[Btn(f"🎫 {plan_title(p)} · ₹{p['price']} · {plan_dur(p)}", callback_data=f"pl:{p['id']}")] for p in plans]
    kb.append([Btn("‹ Channels", callback_data="buy")])
    kb.append([Btn("‹ Main menu", callback_data="home")])
    await render(update, context, text, kb, key="plans")


async def plan_screen(update, context, pid):
    p, coupon, amount = calc(context, pid)
    if not p:
        return await buy_screen(update, context)
    text = (f"🎫 <b>MEMBERSHIP PASS</b>\n\n<b>{esc(plan_title(p))}</b>\n📺 {esc(p['name'])}\n"
            f"🏷 ₹{p['price']}  ·  ⏳ {plan_dur(p)}")
    if coupon:
        text += f"\n🎟 Discount applied ✅ → <b>₹{amount}</b> <s>₹{p['price']}</s>"
    if p.get("desc"):
        text += f"\n\n📺 <b>About this channel</b>\n{p['desc']}"
    kb = [[Btn(f"💳 Buy Now · ₹{amount}", callback_data=f"pay:{pid}")],
          [Btn("🎟 Coupon lagao", callback_data=f"cp:{pid}")],
          [Btn("‹ Channel Plans", callback_data=f"ch:{p['channel_id']}")]]
    await render(update, context, text, kb, key="plan")


async def checkout_screen(update, context, pid):
    """Step 1: user choose kare - QR se ya Link se."""
    p, coupon, amount = calc(context, pid)
    if not p:
        return await buy_screen(update, context)
    uid = update.effective_user.id
    M.pending.replace_one({"user_id": uid}, {
        "user_id": uid, "plan": pid, "amount": amount, "coupon": coupon["code"] if coupon else None,
        "title": f"{p['name']} · {plan_title(p)}", "created": int(time.time())}, upsert=True)
    text = (f"💳 <b>CHECKOUT</b>\n📺 {esc(p['name'])} · {esc(plan_title(p))}\n"
            f"💵 Amount: <b>₹{amount}</b>\n\n"
            f"🇮🇳 <b>Payment kaise karoge? Ek option chuno:</b>\n"
            f"🇬🇧 <b>How do you want to pay? Choose one:</b>\n\n"
            f"📷 <b>QR Code</b>: kisi bhi UPI app se scan karo / scan with any UPI app\n"
            f"🔗 <b>Payment Link</b>: UPI / Card / Net Banking")
    kb = [[Btn("📷 QR se Pay karo", callback_data=f"qr:{pid}")],
          [Btn("🔗 Link se Pay karo", callback_data=f"lnk:{pid}")],
          [Btn("‹ Back", callback_data=f"pl:{pid}")]]
    await render(update, context, text, kb, key="plan")


async def qr_screen(update, context, pid):
    if not os.path.exists(QR_FILE):
        logging.error("qr.png nahi mila: %s", QR_FILE)
        return await link_screen(update, context, pid)
    p, coupon, amount = calc(context, pid)
    if not p:
        return await buy_screen(update, context)
    # photo caption limit 1024 characters hai, isliye text chhota rakha hai
    text = (f"📷 <b>QR PAYMENT</b> · Amount: <code>{amount}</code> ₹\n\n"
            f"🇮🇳 <b>Kya karna hai:</b>\n"
            f"1️⃣ GPay / PhonePe / Paytm kholo aur ye QR scan karo\n"
            f"2️⃣ Same phone hai? QR ka screenshot lo, app me <b>Scan → Gallery</b> se chuno\n"
            f"3️⃣ Amount me <b>₹{amount}</b> khud likho aur pay karo\n"
            f"4️⃣ Success screen ka screenshot lo (UTR / Transaction ID dikhe)\n"
            f"5️⃣ Neeche <b>Upload Screenshot</b> dabake bhejo\n\n"
            f"🇬🇧 <b>Steps:</b>\n"
            f"1. Scan this QR with any UPI app\n"
            f"2. Same phone? Screenshot the QR, then <b>Scan → Gallery</b>\n"
            f"3. Type <b>₹{amount}</b> and pay\n"
            f"4. Screenshot the success screen (with UTR / Transaction ID)\n"
            f"5. Tap <b>Upload Screenshot</b> and send it")
    kb = [[Btn("📎 Payment Done · Upload Screenshot", callback_data="done")],
          [Btn("🔗 Link se Pay karo", callback_data=f"lnk:{pid}")],
          [Btn("‹ Back", callback_data=f"pay:{pid}")]]
    with open(QR_FILE, "rb") as f:
        qr = f.read()
    await render(update, context, text, kb, media=("photo", qr))


async def link_screen(update, context, pid):
    p, coupon, amount = calc(context, pid)
    if not p:
        return await buy_screen(update, context)
    text = (f"🔗 <b>LINK PAYMENT</b>\n📺 {esc(p['name'])} · {esc(plan_title(p))}\n"
            f"💵 Amount: <b>₹{amount}</b>\n\n"
            f"🇮🇳 <b>Kya karna hai:</b>\n"
            f"1️⃣ <b>Payment Link kholo</b> button dabao\n"
            f"2️⃣ Amount me exactly <b>₹{amount}</b> likho aur apni details bharo\n"
            f"3️⃣ UPI / Card / Net Banking se payment karo\n"
            f"4️⃣ Payment successful ka <b>screenshot</b> lo\n"
            f"5️⃣ Yahan wapas aake <b>Upload Screenshot</b> dabao aur photo bhejo\n"
            f"6️⃣ Admin approve karega, phir join link yahin milega\n\n"
            f"🇬🇧 <b>Steps:</b>\n"
            f"1. Tap <b>Open Payment Link</b>\n"
            f"2. Enter exactly <b>₹{amount}</b> and fill in your details\n"
            f"3. Pay by UPI / Card / Net Banking\n"
            f"4. Take a screenshot of the successful payment\n"
            f"5. Come back, tap <b>Upload Screenshot</b> and send it\n"
            f"6. After admin approval, your join link arrives here\n\n"
            f"{get('rzp_note')}{contact_line()}")
    kb = [[Btn(f"🔗 Payment Link kholo · ₹{amount}", url=get("rzp_link"))],
          [Btn("📎 Payment Done · Upload Screenshot", callback_data="done")],
          [Btn("📷 QR se Pay karo", callback_data=f"qr:{pid}")],
          [Btn("‹ Back", callback_data=f"pay:{pid}")]]
    await render(update, context, text, kb, key="plan")


async def my_screen(update, context):
    now = int(time.time())
    lines = []
    for r in M.subs.find({"user_id": update.effective_user.id}, NOID):
        c = channel(r["channel_id"])
        if c and r["expires"] > now:
            if r["expires"] - now > (LIFETIME_DAYS - 400) * 86400:
                until = "Lifetime"
            elif r["expires"] - now < 86400:
                until = f"{fmt_datetime(r['expires'])} tak"
            else:
                until = f"{fmt_date(r['expires'])} tak"
            lines.append(f"📺 <b>{esc(c['name'])}</b>\n     ⏳ {until}")
    text = "🎫 <b>My Plans</b>\n\n" + ("\n\n".join(lines) if lines else "Abhi koi active plan nahi hai.")
    await render(update, context, text, [[Btn("💎 Buy Plans", callback_data="buy")],
                                         [Btn("‹ Main menu", callback_data="home")]], key="home")


async def hist_screen(update, context):
    icon = {"pending": "⏳", "approved": "✅", "rejected": "❌"}
    rows = list(M.payments.find({"user_id": update.effective_user.id}, NOID).sort("id", -1).limit(10))
    lines = [f"{icon.get(r['status'], '•')} <b>#{r['id']}</b> · {esc(r.get('title', 'Plan'))} · ₹{r['amount']}\n"
             f"     {fmt_date(r['created'])} · {r['status']}" for r in rows]
    text = "🧾 <b>Payment History</b>\n\n" + ("\n\n".join(lines) if lines else "Abhi koi payment nahi hai.")
    await render(update, context, text, [[Btn("‹ Main menu", callback_data="home")]], key="home")


async def user_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    await qy.answer()
    d = qy.data.split(":")
    cmd = d[0]
    track_user(qy.from_user.id)
    if cmd != "cp":
        context.user_data.pop("await", None)      # coupon mode me atke user ka agla text galat plan pe na jaye
    if cmd == "home":
        return await home(update, context)
    if cmd == "buy":
        return await buy_screen(update, context)
    if cmd == "my":
        return await my_screen(update, context)
    if cmd == "hist":
        return await hist_screen(update, context)
    if cmd == "ch":
        return await channel_screen(update, context, int(d[1]))
    if cmd == "pl":
        return await plan_screen(update, context, int(d[1]))
    if cmd == "pay":
        return await checkout_screen(update, context, int(d[1]))
    if cmd in ("qr", "lnk"):
        if not M.pending.find_one({"user_id": qy.from_user.id, "plan": int(d[1])}):
            return await checkout_screen(update, context, int(d[1]))
        screen = qr_screen if cmd == "qr" else link_screen
        return await screen(update, context, int(d[1]))
    if cmd == "cp":
        context.user_data["order"] = {"plan": int(d[1]), "coupon": None}
        context.user_data["await"] = f"coupon:{int(d[1])}"
        return await qy.message.reply_text("🎟 Apna coupon code bhejo (message apne aap delete ho jayega):")
    if cmd == "done":
        if not M.pending.find_one({"user_id": qy.from_user.id}):
            return await qy.message.reply_text("Order nahi mila. /start karke dobara plan chuno.")
        return await qy.message.reply_text(
            "📎 Ab payment ka <b>screenshot</b> yahin bhejo.\nAmount, date aur UTR / Transaction ID / Payment ID saaf dikhna chahiye.\n\n"
            "Now send your payment screenshot here. Amount, date and UTR / Transaction ID / Payment ID must be visible.",
            parse_mode="HTML")


# ---------------------------------------------------------------- text input (user coupon + admin inputs)
async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    mode = ud.get("await")
    uid = update.effective_user.id
    txt = (update.message.text or "").strip()
    if not mode:
        return await home(update, context)

    if mode.startswith("coupon:"):
        ud.pop("await")
        pid = int(mode.split(":")[1])              # wahi plan jiske liye coupon maanga tha
        try:
            await update.message.delete()           # typed coupon chat me na dikhe
        except Exception:
            pass
        p = plan_info(pid)
        c, err = check_coupon(txt, p["channel_id"] if p else None)
        if err:
            return await context.bot.send_message(update.effective_chat.id, err)
        ud["order"] = {"plan": pid, "coupon": c["code"]}
        await context.bot.send_message(update.effective_chat.id, "✅ Coupon lag gaya!")
        return await plan_screen(update, context, pid)

    if mode == "broadcast":
        ud.pop("await")
        if not is_admin(uid):
            return
        return await start_broadcast(update, context)

    if not is_admin(uid):
        return
    ud.pop("await")
    back = Markup([[Btn("⬅️ Admin Panel", callback_data="a:home")]])
    try:
        if mode == "addch":
            m = update.message
            fo = getattr(m, "forward_origin", None)
            chat_id = fo.chat.id if fo is not None and getattr(fo, "chat", None) else int(txt)
            chat = await context.bot.get_chat(chat_id)
            cid = next_id("channels")
            M.channels.insert_one({"id": cid, "chat_id": chat_id, "name": chat.title, "desc": ""})
            return await m.reply_text(f"✅ Channel add: {chat.title}\nAb plan add karo.",
                                      reply_markup=Markup([[Btn("➕ Plan add", callback_data=f"a:addpl:{cid}")]]))
        if mode.startswith("addpl:"):
            cid = int(mode.split(":")[1])
            parts = txt.strip().split(maxsplit=2)
            days = parse_duration(parts[0])
            if days is None or len(parts) < 2:
                raise ValueError("Duration ya price samajh nahi aaya. Format: '1h 10' ya '30 99'")
            price = int(re.findall(r"\d+", parts[1])[0])
            label = parts[2].strip(" ()-·,.") if len(parts) > 2 else ""
            M.plans.insert_one({"id": next_id("plans"), "channel_id": cid, "days": days, "price": price,
                                "label": label})
            return await update.message.reply_text(f"✅ Plan add ho gaya · {fmt_duration(days)}.", reply_markup=Markup(
                [[Btn("➕ Ek aur plan", callback_data=f"a:addpl:{cid}")],
                 [Btn("⬅️ Admin Panel", callback_data="a:home")]]))
        if mode.startswith("pr:"):
            M.plans.update_one({"id": int(mode.split(":")[1])}, {"$set": {"price": int(re.findall(r"\d+", txt)[0])}})
            return await update.message.reply_text("✅ Price update ho gaya.", reply_markup=back)
        if mode.startswith("pn:"):
            M.plans.update_one({"id": int(mode.split(":")[1])}, {"$set": {"label": txt}})
            return await update.message.reply_text("✅ Plan ka naam update ho gaya.", reply_markup=back)
        if mode.startswith("chn:"):
            M.channels.update_one({"id": int(mode.split(":")[1])}, {"$set": {"name": txt}})
            return await update.message.reply_text("✅ Channel ka naam update ho gaya.", reply_markup=back)
        if mode.startswith("chd:"):
            M.channels.update_one({"id": int(mode.split(":")[1])}, {"$set": {"desc": update.message.text_html}})
            return await update.message.reply_text("✅ Description save ho gaya.", reply_markup=back)
        if mode.startswith("addcp:"):
            cid = int(mode.split(":")[1])          # 0 = sab channels, warna ek specific channel
            parts = txt.split()
            code, val = parts[0].upper(), parts[1]
            kind = "percent" if val.endswith("%") else "flat"
            max_uses = int(parts[2]) if len(parts) > 2 else 0
            M.coupons.replace_one({"code": code}, {"code": code, "kind": kind, "value": int(val.rstrip("%")),
                                                   "max_uses": max_uses, "used": 0, "channel_id": cid}, upsert=True)
            scope = "🌐 Sab channels" if not cid else esc((channel(cid) or {}).get("name", "?"))
            return await update.message.reply_text(f"✅ Coupon {code} ban gaya · {scope}", reply_markup=back)
        if mode.startswith("set:"):
            key = mode.split(":")[1]
            if key == "rzp_link" and not re.match(r"^https://(razorpay\.me|rzp\.io)/\S+$", txt):
                raise ValueError("Razorpay link https://razorpay.me/... ya https://rzp.io/... hona chahiye")
            put(key, update.message.text_html if key in HTML_KEYS else txt)
            return await update.message.reply_text("✅ Save ho gaya.", reply_markup=back)
    except Exception as e:
        await update.message.reply_text(f"❌ Format galat hai ya error: {e}", reply_markup=back)


# ---------------------------------------------------------------- broadcast
async def run_broadcast(bot, from_chat, message_id, status):
    """Background me chalta hai (baaki bot block nahi hota). copy_message = text/photo/video sab, formatting same."""
    ids, _ = audience()
    total = len(ids)
    sent = blocked = failed = 0
    errors = {}
    for i, uid in enumerate(ids, 1):
        done = False
        for _ in range(3):
            try:
                await bot.copy_message(uid, from_chat, message_id)
                sent += 1
                done = True
                break
            except RetryAfter as e:
                ra = e.retry_after
                await asyncio.sleep((ra.total_seconds() if hasattr(ra, "total_seconds") else ra) + 1)
            except Forbidden:
                blocked += 1
                done = True
                M.users.update_one({"id": uid}, {"$set": {"blocked": True}}, upsert=True)
                break
            except Exception as e:
                failed += 1
                done = True
                k = f"{type(e).__name__}: {str(e)[:80]}"
                cnt, sample = errors.get(k, (0, uid))
                errors[k] = (cnt + 1, sample)
                logging.warning("broadcast fail uid=%s %s", uid, k)
                break
        if not done:
            failed += 1
        if i % 25 == 0 or i == total:
            try:
                await status.edit_text(f"📣 Bhej raha hu... {i}/{total}")
            except Exception:
                pass
        await asyncio.sleep(0.05)
    summary = (f"✅ Broadcast complete.\n👥 Total targeted: {total}\n📨 Sent: {sent}\n🚫 Blocked/left: {blocked}\n❌ Failed: {failed}")
    if errors:
        summary += "\n\n🔎 Errors:\n" + "\n".join(f"• {esc(k)} ×{v[0]} (e.g. id {v[1]})" for k, v in list(errors.items())[:5])
    try:
        await status.edit_text(summary, parse_mode="HTML")
    except Exception:
        await bot.send_message(from_chat, summary, parse_mode="HTML")


async def safe_broadcast(bot, from_chat, message_id, status):
    try:
        await run_broadcast(bot, from_chat, message_id, status)
    except Exception as e:
        logging.exception("broadcast crashed")
        await bot.send_message(from_chat, f"❌ Broadcast crash hua:\n{esc(type(e).__name__)}: {esc(str(e))[:300]}",
                               parse_mode="HTML")


async def start_broadcast(update, context):
    m = update.message
    status = await m.reply_text("📣 Broadcast shuru ho gaya...")
    context.application.create_task(safe_broadcast(context.bot, m.chat_id, m.message_id, status), update=update)


# ---------------------------------------------------------------- media input (payment screenshot / admin banner)
async def media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    m = update.message
    u = update.effective_user
    mode = ud.get("await") or ""

    if is_admin(u.id) and mode == "addch":          # forwarded photo/video post se channel add
        return await text_handler(update, context)

    if is_admin(u.id) and mode == "broadcast":      # photo/video/GIF broadcast
        ud.pop("await", None)
        return await start_broadcast(update, context)

    if is_admin(u.id) and mode.startswith("banner:"):
        key = mode.split(":")[1]
        if m.animation:
            kind, fid = "anim", m.animation.file_id
        elif m.photo:
            kind, fid = "photo", m.photo[-1].file_id
        elif m.video:
            kind, fid = "video", m.video.file_id
        else:
            return await m.reply_text("Photo ya GIF bhejo.")
        M.settings.update_one({"_id": "banner_" + key}, {"$set": {"value": {"file_id": fid, "type": kind}}}, upsert=True)
        ud.pop("await", None)
        return await m.reply_text("✅ Banner set ho gaya.", reply_markup=Markup([[Btn("🖼 Banners", callback_data="a:bn")]]))

    # ---- payment screenshot
    pay = M.pending.find_one({"user_id": u.id}, NOID)
    if m.photo:
        file_id, ftype = m.photo[-1].file_id, "photo"
    elif m.document and (m.document.mime_type or "").startswith("image"):
        file_id, ftype = m.document.file_id, "doc"
    else:
        return
    if not pay:
        return await m.reply_text("Pehle /start karke plan select karo aur pay karo.")
    pid = next_id("payments")
    M.payments.insert_one({"id": pid, "user_id": u.id, "username": u.username or "", "plan_id": pay["plan"],
                           "amount": pay["amount"], "coupon": pay["coupon"], "title": pay["title"],
                           "file_id": file_id, "ftype": ftype, "status": "pending", "created": int(time.time())})
    M.pending.delete_one({"user_id": u.id})
    ud.pop("order", None)
    caption = (f"💰 <b>New Payment #{pid}</b>\n👤 {esc(u.full_name)} "
               f"{'(@' + u.username + ')' if u.username else ''} <code>{u.id}</code>\n"
               f"📺 {esc(pay['title'])}\n💵 ₹{pay['amount']}"
               + (f"\n🎟 {esc(pay['coupon'])}" if pay["coupon"] else "")
               + f"\n\n⚠️ Approve se pehle Razorpay dashboard me ₹{pay['amount']} check karo.")
    kb = Markup([[Btn("✅ Approve", callback_data=f"ok:{pid}"), Btn("❌ Reject", callback_data=f"no:{pid}")]])
    for a in ADMINS:
        try:
            if ftype == "photo":
                await context.bot.send_photo(a, file_id, caption=caption, parse_mode="HTML", reply_markup=kb)
            else:
                await context.bot.send_document(a, file_id, caption=caption, parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logging.warning("admin notify failed %s: %s", a, e)
    await m.reply_text("✅ Screenshot mil gaya! Admin check karke approve karega, aapko yahin notification aayega."
                       + contact_line())


# ---------------------------------------------------------------- approve / reject
async def decide(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not is_admin(qy.from_user.id):
        return await qy.answer("Only admin", show_alert=True)
    action, pid = qy.data.split(":")
    pid = int(pid)
    new_status = "approved" if action == "ok" else "rejected"
    p = M.payments.find_one_and_update({"id": pid, "status": "pending"}, {"$set": {"status": new_status}},
                                       projection=NOID, return_document=ReturnDocument.BEFORE)
    if not p:
        return await qy.answer("Already processed", show_alert=True)
    await qy.answer()

    if action == "no":
        await context.bot.send_message(
            p["user_id"], f"❌ Aapka payment #{pid} <b>approve nahi hua</b>.\n"
                          f"Agar payment ho chuka hai to sahi screenshot ke saath dobara try karo." + contact_line(),
            parse_mode="HTML")
        status = "❌ REJECTED"
    else:
        plan = plan_info(p["plan_id"])
        now = int(time.time())
        cur = M.subs.find_one({"user_id": p["user_id"], "channel_id": plan["channel_id"]})
        start = cur["expires"] if cur and cur["expires"] > now else now
        expires = start + plan["days"] * 86400
        M.subs.update_one({"user_id": p["user_id"], "channel_id": plan["channel_id"]},
                          {"$set": {"expires": expires}}, upsert=True)
        if p["coupon"]:
            M.coupons.update_one({"code": p["coupon"]}, {"$inc": {"used": 1}})
        try:
            await context.bot.unban_chat_member(plan["chat_id"], p["user_id"], only_if_banned=True)
            link = await context.bot.create_chat_invite_link(plan["chat_id"], expire_date=now + 86400,
                                                             creates_join_request=True, name=f"pay{pid}")
            M.links.insert_one({"link": link.invite_link, "user_id": p["user_id"], "chat_id": plan["chat_id"],
                                "channel_id": plan["channel_id"], "used": False, "created": now})
            if plan["days"] >= LIFETIME_DAYS:
                valid = "Lifetime"
            elif plan["days"] < 1:
                valid = fmt_datetime(expires)
            else:
                valid = fmt_date(expires)
            await context.bot.send_message(
                p["user_id"],
                f"{get('success')}\n\n📺 <b>{esc(plan['name'])}</b>\n🔗 {link.invite_link}\n\n"
                f"👆 Link kholo aur <b>Request to Join</b> dabao — bot turant approve kar dega.\n"
                f"⚠️ Ye link sirf <b>1 baar</b> aur 24 ghante tak chalega. Left karne ke baad ye dobara kaam nahi karega.\n"
                f"⏳ Valid till: {valid}" + contact_line(),
                parse_mode="HTML")
            status = "✅ APPROVED"
        except Exception as e:
            status = f"✅ Approved but link error: {e} (bot channel me admin hai?)"

    try:
        await qy.edit_message_caption(caption=(qy.message.caption_html or "") + f"\n\n<b>{status}</b>",
                                      parse_mode="HTML", reply_markup=None)
    except Exception:
        pass


# ---------------------------------------------------------------- join request (one-time link enforce)
async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    r = update.chat_join_request
    il = r.invite_link
    if not il:
        return
    doc = M.links.find_one({"link": il.invite_link})
    if not doc:
        return                                     # hamara link nahi (manual link) -> chhedo mat
    uid = r.from_user.id
    now = int(time.time())
    ok = doc["user_id"] == uid and not doc["used"] and bool(
        M.subs.find_one({"user_id": uid, "channel_id": doc["channel_id"], "expires": {"$gt": now}}))
    if ok:   # atomically claim: sirf ek hi baar
        ok = M.links.find_one_and_update({"link": il.invite_link, "used": False},
                                         {"$set": {"used": True, "joined": now}}) is not None
    try:
        if not ok:
            await context.bot.decline_chat_join_request(r.chat.id, uid)
            return
        await context.bot.approve_chat_join_request(r.chat.id, uid)
        try:
            await context.bot.revoke_chat_invite_link(r.chat.id, il.invite_link)
        except Exception as e:
            logging.warning("revoke failed: %s", e)
    except Exception as e:
        logging.warning("join request handling failed: %s", e)


# ---------------------------------------------------------------- expiry job
async def expire_job(context: ContextTypes.DEFAULT_TYPE):
    now = int(time.time())
    for r in list(M.subs.find({"expires": {"$lt": now}}, NOID)):
        c = channel(r["channel_id"])
        if c:
            try:
                await context.bot.ban_chat_member(c["chat_id"], r["user_id"])
                await context.bot.unban_chat_member(c["chat_id"], r["user_id"], only_if_banned=True)
            except Exception as e:
                logging.warning("remove failed: %s", e)
        M.subs.delete_one({"user_id": r["user_id"], "channel_id": r["channel_id"]})
        if c:
            try:
                await context.bot.send_message(
                    r["user_id"], f"⏰ <b>{esc(c['name'])}</b> ki subscription khatam ho gayi. "
                                  f"Renew ke liye /start dabao." + contact_line(), parse_mode="HTML")
            except Exception:
                pass


# ---------------------------------------------------------------- admin panel
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await admin_home(update, context)


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    context.user_data["await"] = "broadcast"
    n = len(audience()[0])
    await update.effective_message.reply_text(
        f"📣 Ab jo bhi message bhejoge, wahi <b>{n} users</b> ko bhej diya jayega.\n"
        f"Bold/italic formatting chalegi. Cancel karne ke liye /admin dabao.", parse_mode="HTML")


async def admin_home(update, context):
    context.user_data.pop("await", None)
    kb = [[Btn("📺 Channels & Plans", callback_data="a:chs")],
          [Btn("➕ Channel add", callback_data="a:addch")],
          [Btn("🎟 Coupons", callback_data="a:cps")],
          [Btn("📣 Broadcast", callback_data="a:bc")],
          [Btn("🖼 Banners (photo/GIF)", callback_data="a:bn")],
          [Btn("⚙️ Settings / Design", callback_data="a:set")],
          [Btn("📊 Stats", callback_data="a:stats")]]
    await show(update, "🛠 <b>Admin Panel</b>", kb)


async def admin_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not is_admin(qy.from_user.id):
        return await qy.answer("Only admin", show_alert=True)
    await qy.answer()
    d = qy.data.split(":")
    cmd = d[1]
    ud = context.user_data
    ud.pop("await", None)
    back = [Btn("⬅️ Admin Panel", callback_data="a:home")]

    if cmd == "home":
        return await admin_home(update, context)

    if cmd == "addch":
        ud["await"] = "addch"
        return await show(update, "Channel ka <b>chat id</b> bhejo (jaise <code>-1001234567890</code>) "
                                  "ya channel ka koi message <b>forward</b> karo.\n\n⚠️ Pehle bot ko us channel me "
                                  "<b>admin</b> banao (invite users + ban users permission ke saath).")

    if cmd == "chs":
        kb = [[Btn(f"📺 {c['name']}", callback_data=f"a:ch:{c['id']}")] for c in channels_all()]
        kb.append(back)
        return await show(update, "Channel chuno:", kb)

    if cmd == "ch":
        c = channel(d[2])
        kb = [[Btn("✏️ Naam", callback_data=f"a:chn:{d[2]}"), Btn("📝 Description", callback_data=f"a:chd:{d[2]}")]]
        for p in plans_of(d[2]):
            kb.append([Btn(f"🎫 {plan_title(p)} · ₹{p['price']} · {plan_dur(p)}", callback_data="a:noop")])
            kb.append([Btn("✏️ Price", callback_data=f"a:pr:{p['id']}"),
                       Btn("🏷 Naam", callback_data=f"a:pn:{p['id']}"),
                       Btn("🗑", callback_data=f"a:delpl:{p['id']}:{d[2]}")])
        kb.append([Btn("➕ Plan add", callback_data=f"a:addpl:{d[2]}")])
        kb.append([Btn("🗑 Channel delete", callback_data=f"a:delch:{d[2]}")])
        kb.append([Btn("⬅️ Back", callback_data="a:chs")])
        desc = c.get("desc") or "(description nahi hai)"
        return await show(update, f"📺 <b>{esc(c['name'])}</b>\n\n{desc}", kb)

    if cmd == "chn":
        ud["await"] = f"chn:{d[2]}"
        return await show(update, "Channel ka naya naam bhejo (emoji bhi laga sakte ho):")

    if cmd == "chd":
        ud["await"] = f"chd:{d[2]}"
        return await show(update, "Channel ka <b>description</b> bhejo (jo plan page par dikhega). "
                                  "Bold/italic/quote formatting chalegi.\nExample: Batch included 🔻🔻")

    if cmd == "addpl":
        ud["await"] = f"addpl:{d[2]}"
        return await show(update, "Plan bhejo: <code>duration price naam</code>\n\n"
                                  "• <code>10m 5 10 Min Trial</code> (10 minute)\n"
                                  "• <code>1h 10 1 Hour Trial</code> (1 ghanta)\n"
                                  "• <code>30 99 1 Month</code> (30 din)\n"
                                  "• <code>3650 150 Lifetime Validity</code> (lifetime)\n\n"
                                  "Duration me <b>m</b> = minute, <b>h</b> = ghanta (jaise <code>10m</code>, "
                                  "<code>2h</code>), kuch na lagao to din maana jayega. Naam optional hai.")

    if cmd == "pr":
        ud["await"] = f"pr:{d[2]}"
        return await show(update, "Naya price bhejo (sirf number):")

    if cmd == "pn":
        ud["await"] = f"pn:{d[2]}"
        return await show(update, "Plan ka naya naam bhejo (jaise <code>1 Month</code>):")

    if cmd == "delpl":
        M.plans.delete_one({"id": int(d[2])})
        return await show(update, "🗑 Plan delete ho gaya.", [[Btn("⬅️ Back", callback_data=f"a:ch:{d[3]}")]])

    if cmd == "delch":
        M.plans.delete_many({"channel_id": int(d[2])})
        M.channels.delete_one({"id": int(d[2])})
        return await show(update, "🗑 Channel delete ho gaya.", [back])

    if cmd == "bc":
        ud["await"] = "broadcast"
        n = len(audience()[0])
        return await show(update, f"📣 Ab jo bhi message bhejoge, wahi <b>{n} users</b> ko bhej diya jayega.\n"
                                  f"Text, photo, video ya GIF — sab chalega, formatting same rahegi.", [back])

    if cmd == "cps":
        rows = list(M.coupons.find({}, NOID))
        text = "🎟 <b>Coupons</b>\n\n"
        kb = []
        for c in rows:
            val = f"{c['value']}%" if c["kind"] == "percent" else f"₹{c['value']}"
            lim = c["max_uses"] or "∞"
            cid = c.get("channel_id") or 0
            scope = "🌐 All" if not cid else esc((channel(cid) or {}).get("name", "deleted"))
            text += f"• <code>{esc(c['code'])}</code> – {val} off ({c['used']}/{lim} used) · {scope}\n"
            kb.append([Btn(f"🗑 {c['code']}", callback_data=f"a:delcp:{c['code']}")])
        if not rows:
            text += "Koi coupon nahi.\n"
        kb.append([Btn("➕ Coupon add", callback_data="a:addcp")])
        kb.append(back)
        return await show(update, text, kb)

    if cmd == "addcp":
        kb = [[Btn("🌐 Sab channels (global)", callback_data="a:addcp2:0")]]
        for c in channels_all():
            kb.append([Btn(f"📺 {c['name']}", callback_data=f"a:addcp2:{c['id']}")])
        kb.append(back)
        return await show(update, "🎟 Coupon <b>kis par</b> lagana hai?", kb)

    if cmd == "addcp2":
        ud["await"] = f"addcp:{d[2]}"
        return await show(update, "Coupon format: <code>CODE VALUE [LIMIT]</code>\n"
                                  "• 20% off: <code>SAVE20 20%</code>\n• ₹50 off: <code>FLAT50 50</code>\n"
                                  "• 10 log ke liye: <code>SAVE20 20% 10</code>")

    if cmd == "delcp":
        M.coupons.delete_one({"code": d[2]})
        return await show(update, "🗑 Coupon delete ho gaya.", [[Btn("⬅️ Back", callback_data="a:cps")]])

    if cmd == "bn":
        if len(d) == 2:
            kb = [[Btn(f"{'✅' if get_banner(k) else '➖'} {label}", callback_data=f"a:bn:{k}")] for k, label in BANNER_KEYS]
            kb.append(back)
            return await show(update, "🖼 <b>Banners</b>\nKis screen ka banner set karna hai?\n"
                                      "(✅ = set hai). Har screen ka alag photo/GIF laga sakte ho; "
                                      "jo set nahi hoga uspe 'All screens' wala dikhega.", kb)
        key = d[2]
        ud["await"] = f"banner:{key}"
        return await show(update, "Ab <b>photo ya GIF</b> bhejo.",
                          [[Btn("🗑 Banner hatao", callback_data=f"a:bnx:{key}")], [Btn("⬅️ Back", callback_data="a:bn")]])

    if cmd == "bnx":
        M.settings.delete_one({"_id": "banner_" + d[2]})
        return await show(update, "🗑 Banner hata diya.", [[Btn("⬅️ Back", callback_data="a:bn")]])

    if cmd == "set":
        kb = [[Btn("💳 Razorpay link", callback_data="a:set:rzp_link")],
              [Btn("✦ Brand name", callback_data="a:set:brand")],
              [Btn("👋 Home text", callback_data="a:set:welcome")],
              [Btn("📝 Checkout note", callback_data="a:set:rzp_note")],
              [Btn("🎉 Success message", callback_data="a:set:success")], back]
        text = (f"⚙️ <b>Settings</b>\n\nRazorpay: <code>{esc(get('rzp_link'))}</code>\n"
                f"Brand: {esc(get('brand'))}")
        if len(d) == 2:
            return await show(update, text, kb)
        key = d[2]
        ud["await"] = f"set:{key}"
        return await show(update, f"Naya <b>{key}</b> bhejo:\n\nAbhi:\n{esc(str(get(key)))}")

    if cmd == "stats":
        users = len(M.subs.distinct("user_id"))
        agg = list(M.payments.aggregate([{"$match": {"status": "approved"}},
                                         {"$group": {"_id": None, "t": {"$sum": "$amount"}}}]))
        rev = agg[0]["t"] if agg else 0
        pend = M.payments.count_documents({"status": "pending"})
        aud, nblk = audience()
        return await show(update, f"📊 Active subscribers: {users}\n💰 Total revenue: ₹{rev}\n⏳ Pending: {pend}\n"
                                  f"👥 Reachable users: {len(aud)}\n🚫 Blocked bot: {nblk}", [back])


# ---------------------------------------------------------------- main
def start_health_server():
    port = os.getenv("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    threading.Thread(target=HTTPServer(("0.0.0.0", int(port)), H).serve_forever, daemon=True).start()


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    logging.error("Unhandled error", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_user and is_admin(update.effective_user.id):
            await context.bot.send_message(update.effective_user.id,
                                           f"⚠️ Error: {esc(type(context.error).__name__)}: {esc(str(context.error))[:300]}",
                                           parse_mode="HTML")
    except Exception:
        pass


def main():
    try:
        asyncio.get_event_loop()
    except RuntimeError:                      # Python 3.14 fix
        asyncio.set_event_loop(asyncio.new_event_loop())
    start_health_server()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_error_handler(on_error)
    app.add_handler(TypeHandler(Update, track_all), group=-1)
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CommandHandler("start", home))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(ChatJoinRequestHandler(on_join_request))
    app.add_handler(CallbackQueryHandler(admin_cb, pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(decide, pattern=r"^(ok|no):"))
    app.add_handler(CallbackQueryHandler(user_cb, pattern=r"^(home|buy|my|hist|ch|pl|cp|pay|qr|lnk|done)"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.ANIMATION | filters.VIDEO | filters.Document.IMAGE,
                                   media_handler))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.FORWARDED, text_handler))
    app.job_queue.run_repeating(expire_job, interval=60, first=15)   # 1 min check, minute/hour-trials ke liye
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
