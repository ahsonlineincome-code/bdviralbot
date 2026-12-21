import os
import asyncio
import datetime
import uvicorn
import time
import aiohttp
import hmac
import hashlib
import urllib.parse
import secrets
import json
import math
import random
import re

# ==========================================
# 🛑 FIX FOR EVENT LOOP ERROR
# ==========================================
try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())
# ==========================================

from fastapi import FastAPI, Body, Request, Depends, HTTPException, status, Response
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware  # 💰 ব্যান্ডউইথ-সেভ
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import StorageKey
from aiogram.exceptions import TelegramRetryAfter, TelegramAPIError, TelegramForbiddenError

from motor.motor_asyncio import AsyncIOMotorClient
from bson import ObjectId
from pydantic import BaseModel

# ==========================================
# 1. Configuration & Global Variables
# ==========================================
TOKEN = os.getenv("BOT_TOKEN")
MONGO_URL = os.getenv("MONGO_URI")
OWNER_ID = int(os.getenv("ADMIN_ID", "0"))
APP_URL = os.getenv("APP_URL")
BOT_USER = os.getenv("BOT_USERNAME", "bdviralboxx_bot")
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1003904328439") 
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123") 
BOT_USERNAME = "@bdviralboxx_bot" 

LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID", "-1003497700295")

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())
app = FastAPI()
security = HTTPBasic()

app.add_middleware(
    CORSMiddleware, 
    allow_origins=["*"], 
    allow_credentials=True, 
    allow_methods=["*"], 
    allow_headers=["*"]
)
# 💰 ব্যান্ডউইথ-সেভ: HTML/JSON রেসপন্স gzip দিয়ে ৭৫-৮৫% ছোট হয়ে যায় — Render-এর ৫GB কম কাটে
app.add_middleware(GZipMiddleware, minimum_size=1024)

client = AsyncIOMotorClient(MONGO_URL)
db = client['movie_database']

admin_cache = set([OWNER_ID]) 
banned_cache = set() 

# কিউ সিস্টেম যোগ করা হলো (একসাথে একাধিক ব্রডকাস্ট রান করে বট যেন হ্যাং না করে)
broadcast_queue = asyncio.Queue()

# ==========================================
# 🛡️ S1: MongoDB-ব্যাকড আপলোড-সেশন (Movie Box-এর সেম সিস্টেম — রিস্টার্ট-প্রুফ FSM)
# আগে: আপলোডের সব অবস্থা শুধু মেমরিতে (MemoryStorage) থাকত — Render-এ রিডিপ্লয়/রিস্টার্ট
# হলেই স্টেট মুছে যেত → অ্যাডমিনের পরের মেসেজ (যেমন কোয়ালিটির "480p") কোনো হ্যান্ডলারই ধরত
# না, আর চলমান আপলোডের বাটনগুলো মৃত হয়ে যেত ("উল্টাপাল্টা কাজ করে" রিপোর্টের মূল কারণ)।
# এখন: প্রতিটি ধাপে সেশন MongoDB-তে (এই বটের নিজের vb_upload_sessions) সেভ হয় —
# রিস্টার্টের পরেও আপলোড হুবহু সেই ধাপ থেকে চলে।
# ==========================================
UPLOAD_SESSION_TTL_MIN = 120  # ২ ঘণ্টার বেশি পুরনো সেশন = মেয়াদোত্তীর্ণ

async def _sess_save(uid: int, step: str, data: dict):
    try:
        _safe = {k: v for k, v in (data or {}).items()
                 if v is None or isinstance(v, (str, int, float, bool, list, dict))}
        await db.vb_upload_sessions.update_one(
            {"uid": uid},
            {"$set": {"uid": uid, "step": step, "data": _safe, "updated_at": datetime.datetime.utcnow()}},
            upsert=True)
    except Exception as _e:
        print(f"⚠️ upload_session save failed (বট তবুও চলবে): {_e}")

async def _sess_get(uid: int):
    """বেঁচে থাকা (ফ্রেশ) সেশন থাকলে (step, data) ফেরত; নাহলে None"""
    try:
        doc = await db.vb_upload_sessions.find_one({"uid": uid})
        if not doc or not doc.get("step"): return None
        if doc.get("updated_at") and doc["updated_at"] < datetime.datetime.utcnow() - datetime.timedelta(minutes=UPLOAD_SESSION_TTL_MIN):
            return None
        return doc["step"], dict(doc.get("data") or {})
    except Exception:
        return None

async def _sess_delete(uid: int):
    try:
        await db.vb_upload_sessions.delete_one({"uid": uid})
    except Exception:
        pass

_STEP_NAMES = {
    "waiting_for_photo": "পোস্টার",
    "waiting_for_title": "মুভির নাম",
    "waiting_for_part": "পার্ট-নম্বর",
    "waiting_for_more_file": "আরও ফাইল (অটো-পার্ট)",
    "waiting_for_action": "অ্যাকশন-বাটন",
}

# 🛡️ রিস্টার্ট-রিজিউম রাউটার: FSM-স্টেট খালি কিন্তু Mongo-সেশন বেঁচে থাকলে অ্যাডমিনের
# মেসেজ সঠিক ধাপেই রুট হয় — আপলোড মাঝপথে রিস্টার্ট হলেও আর কোনোদিন ভুল হ্যান্ডলারে
# গিয়ে উল্টাখালি উত্তর আসবে না।
async def _try_resume_flow(m: types.Message, state: FSMContext) -> bool:
    if m.from_user.id not in admin_cache: return False
    if await state.get_state() is not None: return False
    sess = await _sess_get(m.from_user.id)
    if not sess: return False
    step, data = sess
    q = (m.text or "").strip()
    if step == "waiting_for_photo":
        if m.photo:
            await state.set_state(AdminStates.waiting_for_photo)
            await state.update_data(**data)
            await receive_movie_photo(m, state)
            return True
        if q.lower() == "/skip":
            await state.set_state(AdminStates.waiting_for_photo)
            await state.update_data(**data)
            await skip_movie_photo(m, state)
            return True
        await m.answer("⚠️ আপলোড এখনো চলছে — এই ধাপে <b>পোস্টার ছবি</b> পাঠান, ছাড়া এগোতে চাইলে <b>/skip</b> লিখুন (বাতিল: /cancel)।", parse_mode="HTML")
        return True
    if step == "waiting_for_more_file":
        if m.video or m.document:
            return False  # ভিডিও/ডকুমেন্ট receive_movie_file-এর রিজিউম-হুকেই সামলানো হয়
        await m.answer("⚠️ আপলোড এখনো চলছে — এই ধাপে <b>পরবর্তী ভিডিও/ডকুমেন্ট ফাইল</b> পাঠান (বাতিল: /cancel)।", parse_mode="HTML")
        return True
    if step == "action_menu":
        await m.answer("⚠️ আপলোড প্রায় শেষ — উপরের <b>অ্যাকশন-বাটন</b> (Log Only / Broadcast / Add File) ক্লিক করুন (বাতিল: /cancel)।", parse_mode="HTML")
        return True
    _text_handlers = {
        "waiting_for_title": receive_movie_title,
        "waiting_for_part": receive_part_number,
    }
    h = _text_handlers.get(step)
    if h and q:
        await state.set_state(getattr(AdminStates, step))
        await state.update_data(**data)
        await h(m, state)
        return True
    return False

# ==========================================
# 🛡️ S2: পোলিং-লিজ (Movie Box-এর সেম সিস্টেম — এই বটের নিজের vb_poll_lock)
# একই টোকেনে একসাথে দুইটা ইনস্ট্যান্স (ডিপ্লয়-ওভারল্যাপ) getUpdates-এর জন্য লড়াই করলে
# আপডেট এলোমেলো ভাগ হয় → "মাঝে মাঝে উল্টাপাল্টা", ডাবল-প্রম্পট, বাটন মৃত্যু, /start মৃত্যু।
# লিজ মানে: যে ইনস্ট্যান্স ২৫ সেকেন্ডের ভেতরে নিজেকে রিফ্রেশ করছে শুধু সে-ই পোল করবে;
# পুরনো ইনস্ট্যান্স মরে গেলে (রিডিপ্লয়ে) লিজ স্টেল হয়ে ১০ সেকেন্ডের মধ্যে নতুন ইনস্ট্যান্স নেয়।
# ==========================================
_INSTANCE_ID = secrets.token_hex(6)
_LEASE_SEC = 25

async def _lease_try_acquire() -> bool:
    try:
        now = datetime.datetime.utcnow()
        doc = await db.vb_poll_lock.find_one({"_id": "poll"})
        if doc and doc.get("holder") != _INSTANCE_ID and doc.get("at") and doc.get("at") > now - datetime.timedelta(seconds=_LEASE_SEC):
            return False
        await db.vb_poll_lock.update_one({"_id": "poll"}, {"$set": {"holder": _INSTANCE_ID, "at": now}}, upsert=True)
        return True
    except Exception:
        return True  # Mongo-সমস্যা → আগের আচরণই (পোলিং কখনো বন্ধ হবে না)

async def _lease_refresh_loop(stop_evt: asyncio.Event):
    while not stop_evt.is_set():
        try:
            r = await db.vb_poll_lock.update_one({"_id": "poll", "holder": _INSTANCE_ID}, {"$set": {"at": datetime.datetime.utcnow()}})
            if r.modified_count == 0:
                stop_evt.set()  # লিজ অন্য ইনস্ট্যান্স নিয়ে ফেলেছে → আমার পোলিং থামা উচিত
                try: await dp.stop_polling()
                except Exception: pass
                return
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_evt.wait(), timeout=8)
        except asyncio.TimeoutError:
            pass

async def _lease_release():
    try:
        await db.vb_poll_lock.delete_one({"_id": "poll", "holder": _INSTANCE_ID})
    except Exception:
        pass

# ==========================================
# 2. FSM States
# ==========================================
class AdminStates(StatesGroup):
    waiting_for_bcast = State()
    waiting_for_reply = State()
    waiting_for_photo = State()
    waiting_for_title = State()
    waiting_for_part = State()           # 🆕 পার্ট-নম্বর: প্রথম ভিডিওটা কোন পার্ট (Movie Box-এর সেম স্টাইল)
    waiting_for_more_file = State()      # 🆕 আনলিমিটেড অটো-পার্ট কালেক্ট: বাকি ভিডিওগুলো নিজে নিজে Part N+1, N+2…
    waiting_for_action = State()         # 🆕 অ্যাকশন-বাটন (Log/Broadcast/Add File) অপেক্ষা
    waiting_for_upc_photo = State()
    waiting_for_upc_title = State()
    waiting_for_upc_date = State()

# ==========================================
# 3. Database Initialization & Caching
# ==========================================
async def load_admins():
    admin_cache.clear()
    admin_cache.add(OWNER_ID)
    async for admin in db.admins.find():
        admin_cache.add(admin["user_id"])

async def load_banned_users():
    banned_cache.clear()
    async for b_user in db.banned.find():
        banned_cache.add(b_user["user_id"])

# ==========================================
# প্রি-সেট অ্যাড কনফিগ (মালিকের লিংক/ব্যানার — ডিপ্লয়ের সাথে সাথেই চালু, কমান্ড লাগবে না)
# ==========================================
# 🎲 অ্যাডাল্ট (18+) অ্যাড লিংক পুল — এই ৫টা লিংক মিনি অ্যাপ গেট/সাকসেস অফার/ব্রডকাস্টে র‍্যান্ডমলি চলবে
# (মালিক /addadultlink দিয়ে যত খুশি নতুন লিংক যোগ করতে পারবেন — সবগুলোর উপর থেকেই র‍্যান্ডম আসবে)
DEFAULT_ADULT_LINKS = [
    "https://auctionr.org/4/1b6df569ebc094e3e8e592d2fd017b4f",
    "https://auctionr.org/4/ae2d07d4c0488d06e6aec709d40d437f",
    "https://auctionr.org/4/ef5b10414fe8fdd3f602e74bcdd4225c",
    "https://auctionr.org/4/9a420739bd309e36f6535c4bcad2d3c9",
    "https://auctionr.org/4/b51d4b4d19155b12b384cdd6f2b31daa",
]
DEFAULT_BANNER_CODE = """<script>
  atOptions = {
    'key' : 'f1ac37c4ab0a5dab60781b14dd5696bb',
    'format' : 'iframe',
    'height' : 250,
    'width' : 300,
    'params' : {}
  };
</script>
<script src="https://brijmohan.org/22/f1ac37c4ab0a5dab60781b14dd5696bb"></script>"""
DEFAULT_AD_COUNT = 2
DEFAULT_AD_WAIT = 10  # 🛡️ গেটে অ্যাড পেজে কাটাতে হবে এমন সেকেন্ড (/setadwait বা প্যানেল থেকে বদলানো যায়)
DEFAULT_WATCH_WAIT = 5  # 🎬 Watch Now গেটের আলাদা সেকেন্ড (/setwatchwait বা প্যানেল থেকে বদলানো যায়)
# 🔒 আনলক কাউন্টডাউন (Gopon Ghor-স্টাইল নতুন ফিচার): আনলক হওয়া ভিডিও কত ঘণ্টা পর আবার অটো-লক হবে
# (প্যানেল/কমান্ড থেকে বদলানো যায় — ০.২৫ ঘণ্টা = ১৫ মিনিট থেকে ১৬৮ ঘণ্টা = ৭ দিন; ডিফল্ট ২৪ ঘণ্টা)
DEFAULT_UNLOCK_HOURS = 24.0
# 🔥 ডিটেইলস পপ-আপের নিচে "আরো ভিডিও দেখুন" সাজেশন কতগুলো দেখানো হবে (১০–১০০; ডিফল্ট ৬০)
DEFAULT_SUGGEST_COUNT = 60
# ⏱️ অ্যাড-চেইন গ্যাপ: একটি অ্যাড শেষ হয়ে পরের অ্যাড খোলার আগে কত সেকেন্ড অপেক্ষা।
async def init_db():
    await db.movies.create_index([("title", "text")])
    await db.movies.create_index("title")
    await db.movies.create_index("created_at")
    await db.movies.create_index("categories")
    await db.auto_delete.create_index("delete_at")
    await db.users.create_index("joined_at")
    await db.users.create_index("last_active")
    await db.payments.create_index("trx_id", unique=True)
    # 🗳️ রেটিং পোল (Movie Box-এর সেম সিস্টেম — এই বটের নিজের vb_votes): ইউনিক ইনডেক্স = এক ইউজার এক ভোট
    await db.vb_votes.create_index([("title", 1), ("uid", 1)], unique=True)
    await db.vb_votes.create_index("title")
    # 🏷️ সিরিজ ট্যাগ (NEW/END — Movie Box-এর সেম সিস্টেম, এই বটের নিজের series_tags): এক টাইটেল = এক ট্যাগ
    await db.series_tags.create_index("title", unique=True)
    # ❤️ লাইক (Movie Box-এর সেম সিস্টেম — এই বটের নিজের movie_likes): এক টাইটেল = এক ডক (users অ্যারে)
    await db.movie_likes.create_index("key", unique=True)
    # 👁 ভিউ (Gopon Ghor-স্টাইল নতুন ফিচার — এই বটের নিজের movie_views): এক টাইটেল = এক ডক (count + per-user ডিডুপ)
    await db.movie_views.create_index("key", unique=True)
    # 🛡️ রিস্টার্ট-প্রুফ আপলোড-সেশন (এই বটের নিজের vb_upload_sessions — ৩ ঘণ্টা পর মঙ্গো নিজেই পুরনো সেশন মুছে ফেলে)
    await db.vb_upload_sessions.create_index("uid", unique=True)
    await db.vb_upload_sessions.create_index("updated_at", expireAfterSeconds=60 * 60 * 3)
    # অ্যাড ক্লিক ট্র্যাকিং (কোন স্লটে/লিংকে ক্লিক হচ্ছে তার হিসাব)
    await db.ad_clicks.create_index([("user_id", 1), ("clicked_at", -1)])
    await db.ad_clicks.create_index("clicked_at")
    # 🛡️ সার্ভার-সাইড অ্যাড গেট (Movie Box BD-এর সেম সিস্টেম): গেট রেকর্ড + ৭-দিনের স্ট্যাটস
    # 🛡️ ক্র্যাশ-প্রুফ: পুরনো ডাটাবেজে ইনডেক্স কনফ্লিক্ট হলেও বট বন্ধ হবে না — /start সবসময় বেঁচে থাকবে
    try:
        await db.ad_gates.create_index([("uid", 1), ("started_at", -1)])
        await db.ad_gates.create_index([("movie_id", 1), ("status", 1), ("verified_at", -1)])
        try: await db.ad_gates.drop_index("started_at_1")
        except Exception: pass
        # ৭ দিন পর মঙ্গো-নিজেও অটো-ক্লিন (ব্যাকআপ; প্যানেল খুললে অ্যাপ-লেভেল ক্লিনাপও চলে)
        await db.ad_gates.create_index("started_at", expireAfterSeconds=60*60*24*7)
    except Exception as e:
        print(f"⚠️ ad_gates index warning — বট তবুও চলবে: {e}")
    if not await db.settings.find_one({"id": "ad_wait"}):
        await db.settings.update_one({"id": "ad_wait"}, {"$set": {"value": DEFAULT_AD_WAIT}}, upsert=True)
    if not await db.settings.find_one({"id": "watch_wait"}):
        await db.settings.update_one({"id": "watch_wait"}, {"$set": {"value": DEFAULT_WATCH_WAIT}}, upsert=True)
    # প্রি-সেট সিড: ডাটাবেজে সেটিং না থাকলে মালিকের লিংক/ব্যানার/গেট সংখ্যা বসিয়ে দাও
    # (পরে কমান্ড দিয়ে চেঞ্জ করলে ডাটাবেজের মানই চলে — প্রি-সেটের উপরে লেখে)
    # প্রি-সেট সিড + এক-বারের মাইগ্রেশন: ডাটাবেজে যা আছে তার সাথে ডিফল্ট ৫টা লিংক মার্জ হবে (ডুপ্লিকেট বাদ)
    # এরপর মালিক /addadultlink দিয়ে যত খুশি লিংক যোগ / /deladultlink দিয়ে বাদ করলে সেটাই চলবে —
    # রিস্টার্টে আর কখনো অটো-বদল হবে না (একবারই মার্জ, তারপর মালিকের লিস্টই ফাইনাল)
    _adl_cfg = await db.settings.find_one({"id": "adult_direct_links"})
    _seed_cfg = await db.settings.find_one({"id": "adult_links_seed_v2"})
    if not _adl_cfg:
        await db.settings.update_one({"id": "adult_direct_links"}, {"$set": {"links": DEFAULT_ADULT_LINKS}}, upsert=True)
    elif not _seed_cfg:
        _cur_links = [u for u in (_adl_cfg.get("links", []) or []) if u]
        _merged = list(_cur_links)
        for _u in DEFAULT_ADULT_LINKS:
            if _u not in _merged:
                _merged.append(_u)
        await db.settings.update_one({"id": "adult_direct_links"}, {"$set": {"links": _merged}})
    if not _seed_cfg:
        await db.settings.update_one({"id": "adult_links_seed_v2"}, {"$set": {"status": True}}, upsert=True)
    if not await db.settings.find_one({"id": "ad_count"}):
        await db.settings.update_one({"id": "ad_count"}, {"$set": {"count": DEFAULT_AD_COUNT}}, upsert=True)
    for _zid in ("banner_home", "banner_detail", "banner_detail_bottom", "banner_success", "banner_profile"):
        if not await db.settings.find_one({"id": _zid}):
            await db.settings.update_one({"id": _zid}, {"$set": {"code": DEFAULT_BANNER_CODE}}, upsert=True)

# ==========================================
# 4. Security & Authentication Methods
# ==========================================
def validate_tg_data(init_data: str) -> bool:
    try:
        parsed_data = dict(urllib.parse.parse_qsl(init_data))
        hash_val = parsed_data.pop('hash', None)
        auth_date = int(parsed_data.get('auth_date', 0))
        if not hash_val or time.time() - auth_date > 86400:
            return False
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        return calculated_hash == hash_val
    except:
        return False

def tg_user_from_init(init_data: str):
    """🪪 initData থেকে (user_id, first_name) বের করা — ভুয়া uid দিয়ে স্প্যাম আটকাতে"""
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data or ""))
        u = json.loads(parsed.get("user", "{}"))
        return int(u.get("id") or 0), (u.get("first_name") or "User")
    except Exception:
        return 0, "User"

async def get_setting(key, default=None):
    doc = await db.settings.find_one({"id": key})
    if not doc: return default
    for k in ("value", "count", "minutes", "status", "code", "url"):
        if k in doc: return doc[k]
    return default

# ═══ 📺 নেটিভ অ্যাড-নেটওয়ার্ক ইন্টিগ্রেশন (টেলিগ্রাম মিনি-অ্যাপ অ্যাড নেটওয়ার্ক — Monetag / TADS ইত্যাদি) ═══
# ফ্লো (মালিকের নির্দেশ): ডাউনলোড গেটের ডাইরেক্ট-লিংক অ্যাড থেকে ইউজার অ্যাপে ফিরে এলেই এই লিস্টের
# চালু স্ক্রিপ্টগুলোর মধ্যে থেকে র‍্যান্ডম রোটেশনে একটা ফুলস্ক্রিন লেয়ারে চলবে (পরপর দুইবার একই
# নেটওয়ার্ক আসে না — একবার Monetag, পরের বার TAds এভাবে ঘুরে)। ইউজার ✕ (ক্রস) চেপে বন্ধ করলেই
# পরের ধাপের অ্যাড বা ফাইল ডেলিভারি। অ্যাডমিন প্যানেলের "স্ক্রিপ্ট অ্যাড" ট্যাব থেকে যত খুশি নতুন
# নেটওয়ার্কের <script> ট্যাগ যোগ/বাদ/চালু-বন্ধ করা যায়।
DEFAULT_SCRIPT_ADS = [
    {"name": "Monetag", "on": True,
     "code": "<script src='//libtl.com/sdk.js' data-zone='12538104' data-sdk='show_12538104'></script>"},
    {"name": "TAds", "on": True,
     "code": "<script src=\"https://w.tads.me/widget.js\" data-app=\"app_FIqGUjGnTbpoBIEi\" data-widget=\"14017\"></script>"},
]

async def script_ads_get() -> list:
    try:
        v = await get_setting("script_ads", None)
        if isinstance(v, list) and v:
            out = []
            for a in v:
                if isinstance(a, dict) and str(a.get("code") or "").strip():
                    out.append({"name": str(a.get("name") or "অ্যাড")[:40], "code": str(a.get("code"))[:4000], "on": bool(a.get("on", True))})
            if out:
                # 🧬 মাইগ্রেশন: পুরনো TAds কোডে রিওয়ার্ডেড উইজেট-ID (data-widget) ছিল না — সেই কোডে অ্যাড
                # ট্রিগার হতো না (শুধু analytics চলত)। নতুন কোডে data-widget="14017" (BD Viral Box Rewarded)
                # আছে — রানার এখন tads.ads.init({placement}) → showAd() চালায়। টগল (on) অপরিবর্তিত থাকে।
                _tads_new = next((d["code"] for d in DEFAULT_SCRIPT_ADS if d["name"] == "TAds"), "")
                for a in out:
                    _c = str(a.get("code") or "")
                    if _tads_new and "w.tads.me/widget.js" in _c and "data-widget" not in _c:
                        a["code"] = _tads_new
                return out
    except Exception:
        pass
    return [dict(a) for a in DEFAULT_SCRIPT_ADS]

# 🎯 TADS Placement ID (movieboxx-বটের সেম ফ্লো — মালিকের হুকুম: "আইডি ছাড়া তো হবে না"):
#    প্যানেলে আলাদা ইনপুট — TADS ক্যাবিনেট → Monetization → Widgets থেকে পাওয়া উইজেট-আইডি এখানে বসে।
#    পেস্ট করা TAds স্ক্রিপ্টে data-widget অ্যাট্রিবিউট না থাকলেও এই আইডিতেই tads.ads.init({placement})
#    চলবে — আইডি-ছাড়া অ্যাড-না-চলার সমস্যার স্থায়ী সমাধান। ডিফল্ট: BD Viral Box Rewarded (14017)।
DEFAULT_TADS_PLACEMENT = "14017"

async def tads_placement_get() -> str:
    try:
        doc = await db.settings.find_one({"id": "script_ads_cfg"})
        if doc is None:
            # প্রথমবার: মালিকের বর্তমান TADS উইজেট-আইডি ডিফল্ট হিসেবে বসিয়ে দাও (প্যানেলে দেখা যাবে)
            await db.settings.update_one({"id": "script_ads_cfg"}, {"$set": {"tads_placement": DEFAULT_TADS_PLACEMENT}}, upsert=True)
            return DEFAULT_TADS_PLACEMENT
        return str(doc.get("tads_placement") or "").strip()
    except Exception:
        return DEFAULT_TADS_PLACEMENT

def verify_admin(credentials: HTTPBasicCredentials = Depends(security)):
    correct_username = secrets.compare_digest(credentials.username, "admin")
    correct_password = secrets.compare_digest(credentials.password, ADMIN_PASS)
    if not (correct_username and correct_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect", headers={"WWW-Authenticate": "Basic"})
    return True

# ==========================================
# 4.5 🛡️ সার্ভার-সাইড অ্যাড গেট (Movie Box BD-এর সেম সিস্টেম — 🔞 adult-only)
# ==========================================
# ❌ আগের সমস্যা: পুরো গেট ছিল শুধু ক্লায়েন্ট-সাইড JS। সার্ভার (/api/send) কখনো চেকই করত না
#    ইউজার সত্যিই অ্যাড দেখেছে কি না — তাই PC/DevTools (কনসোলে এক লাইনের fetch) দিয়ে যেকোনো
#    ডিভাইস থেকে অ্যাড না দেখেই ফাইল নেওয়া যেত → ইম্প্রেশন হারাত, ইনকাম পড়ে যেত।
# ✅ এখন: প্রতিটি গেট সার্ভারে রেকর্ড হয় — লিংক সার্ভারই র‍্যান্ডম বেছে দেয় (no-repeat),
#    আসল সময় (away-time) সার্ভারে জমা হয় (beacon), verify-এ সার্ভারই সিদ্ধান্ত নেয়,
#    আর /api/send ভেরিফাইড গেট ছাড়া ফাইল দেয় না। VIP গেট-ফ্রি।
# ফ্লো: /api/ad/start (লিংক+gate_id) → ইউজার অ্যাডে যায় → beacon(away/back) → /api/ad/verify
#      → সব রাউন্ড শেষে /api/send (ভেরিফাইড গেট গুনে দেখে)

class GateStartModel(BaseModel):
    initData: str; movieId: str; adult: bool = True
    flow: str = "download"  # 'download' = ডাউনলোড গেট (ad_wait) | 'watch' = Watch Now গেট (watch_wait, ডিফল্ট ৫)

class GateBeatModel(BaseModel):
    gateId: str; initData: str; phase: str  # 'away' | 'back'

class GateVerifyModel(BaseModel):
    gateId: str; initData: str

def gate_settings():
    """⚙️ গেট সেটিংস (প্যানেল/কমান্ড থেকে বদলানো যায়): অপেক্ষা-সেকেন্ড, রাউন্ড
    (TTL বাদ — ইউজার-ফ্রেন্ডলি: সেকেন্ড পার করলেই গেট ভেরিফাইড, আর কোনো এক্সপায়ার নেই)"""
    async def _inner():
        aw = await get_setting("ad_wait", 10)
        ac = await get_setting("ad_count", 1)
        try: aw = max(5, min(120, int(aw or 10)))
        except Exception: aw = 10
        try: ac = max(1, min(5, int(ac or 1)))
        except Exception: ac = 1
        return aw, ac
    return _inner

async def gate_get_settings():
    return await gate_settings()()

async def watch_wait_get() -> int:
    """⏱️ Watch Now গেটের আলাদা অপেক্ষা-সেকেন্ড (ডিফল্ট ৫) — ডাউনলোড গেটের ad_wait থেকে
    সম্পূর্ণ আলাদা। মালিকের নির্দেশ: Watch Now গেট ৫ সেকেন্ড, ডাউনলোড গেট আগের মতোই ১০ —
    দুটোই প্যানেল/কমান্ড থেকে আলাদাভাবে বদলানো যাবে।"""
    try: ww = await get_setting("watch_wait", 5)
    except Exception: ww = 5
    try: ww = max(5, min(120, int(ww or 5)))
    except Exception: ww = 5
    return ww

async def ad_open_mode_get() -> str:
    """🧭 অ্যাড খোলার ধরন (অ্যাডমিন-নিয়ন্ত্রিত, মালিকের নির্দেশ):
    • 'inapp'    = মিনি-অ্যাপের ভিতরেই অ্যাড-ব্রাউজার (ডিফল্ট — Movie Box-এর সেম সিস্টেম)
    • 'external' = ইউজারের ডিফল্ট ব্রাউজারে অ্যাড (পুরনো ফ্লো)
    অ্যাডমিন প্যানেলের গেট-সেটিংসে টগল দিয়ে যেকোনো মুহূর্তে বদলানো যায় — সাথে সাথেই সব ইউজারে চালু।"""
    try: mode = str(await get_setting("ad_open_mode", "inapp") or "inapp").lower()
    except Exception: mode = "inapp"
    return mode if mode in ("inapp", "external") else "inapp"

async def pick_link_for_user(uid: int, adult: bool):
    """🎲 সার্ভার-সাইড র‍্যান্ডম লিংক পিক — পুল থেকে র‍্যান্ডম, কিন্তু এই ইউজারের সর্বশেষ
    সার্ভ করা লিংকটা পরপর দুইবার যাবে না। 🔞 এই বট ১৮+ অনলি — সবসময় অ্যাডাল্ট পুল।
    রিটার্ন: (লিংক, পুল-সাইজ)"""
    key = "adult_direct_links"  # 🔞 adult-only বট: নরমাল পুল নেই, সব গেট অ্যাডাল্ট পুল থেকে
    cfg = await db.settings.find_one({"id": key})
    links = (cfg or {}).get("links", []) or []
    if not links: return None, 0
    last = None
    try:
        prev = await db.ad_gates.find_one({"uid": uid, "link": {"$exists": True}},
                                          sort=[("started_at", -1)])
        if prev: last = prev.get("link")
    except Exception:
        pass
    pool = [u for u in links if u != last] or list(links)
    return random.choice(pool), len(links)

async def _gate_uid_guard(init_data: str):
    """🪪 initData যাচাই — আসল টেলিগ্রাম ইউজার আইডি বের করে দেয়; ভুয়া হলে 0"""
    if not validate_tg_data(init_data): return 0
    uid, _name = tg_user_from_init(init_data)
    return uid or 0

# 📳 ভাইব্রেশন-সিস্টেম (মালিকের নতুন নির্দেশ): সার্ভার থেকে "🔔" মেসেজ পাঠানো পুরোপুরি বাদ —
# অ্যাড টেলিগ্রামের ভেতরের ব্রাউজারে খোলে, তখন বট-চ্যাটই খোলা থাকে → নতুন মেসেজে ফোন ভাইব্রেটই করে না।
# এখন ভাইব্রেট হয় মিনি অ্যাপের ভেতরেই (মিনি অ্যাপ JS): ১) টাইমার শেষ হলে, ২) ইউজার অ্যাড থেকে ফিরে এলে
# (সময় পুরো হলে শক্ত ভাইব্রেশন, আগে ফিরলে ছোট ভাইব্রেশন), ৩) "বটে যান" ক্লিক করলে — সব ফোনে কাজ করে।

@app.post("/api/ad/start")
async def ad_gate_start(d: GateStartModel):
    """🎬 গেট শুরু: সার্ভার র‍্যান্ডম লিংক ঠিক করে gate_id দেয় — ক্লায়েন্ট শুধু খুলবে,
    লিংক বদলানো/টাইমার চালানোর সুযোগ নেই। রিটার্ন: {gate_id, link, wait, count, pool}"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0 or uid in banned_cache: return {"ok": False, "msg": "auth"}
        # 🚦 রেট-লিমিট: ঘণ্টায় সর্বোচ্চ ৬০টা গেট শুরু (স্প্যাম/ফার্মিং আটকাতে)
        hour_ago = datetime.datetime.utcnow() - datetime.timedelta(hours=1)
        started_cnt = await db.ad_gates.count_documents({"uid": uid, "started_at": {"$gte": hour_ago}})
        if started_cnt >= 60: return {"ok": False, "msg": "rate"}
        aw, ac = await gate_get_settings()
        # ⏱️ দুই গেটের আলাদা টাইমার: Watch Now গেট (flow=watch) → watch_wait (ডিফল্ট ৫),
        # ডাউনলোড গেট → ad_wait (আগের মতোই ১০)। গেট-ডকুমেন্টেই wait সেভ হয় — পরে সেটিং বদলালেও
        # চলমান গেটের যাচাই ভাঙবে না।
        wait_used = await watch_wait_get() if d.flow == "watch" else aw
        link, pool_size = await pick_link_for_user(uid, True)
        if not link: return {"ok": False, "msg": "no_link"}
        now = datetime.datetime.utcnow()
        res = await db.ad_gates.insert_one({
            "uid": uid, "movie_id": d.movieId, "adult": True, "link": link,
            "flow": d.flow if d.flow in ("watch", "download") else "download", "wait": int(wait_used),
            "started_at": now, "away_ms": 0, "away_start": None, "beats": 0,
            "status": "running", "verified_at": None, "consumed_at": None})
        # 📳 ভাইব্রেশন এখন মিনি অ্যাপের ভেতরেই হয় (টাইমার শেষ/ফিরে এলে) — সার্ভার থেকে কোনো মেসেজ যায় না
        # 🧭 অ্যাড খোলার ধরনও সার্ভার-সাইডেই ঠিক (অ্যাডমিন প্যানেলের টগল): 'inapp' = মিনি-অ্যাপের ভিতরে,
        #    'external' = ইউজারের ডিফল্ট ব্রাউজার — ক্লায়েন্ট শুধু মানবে, ফাঁকির সুযোগ নেই
        return {"ok": True, "gate_id": str(res.inserted_id), "link": link,
                "wait": wait_used, "count": ac, "pool": pool_size, "open_mode": await ad_open_mode_get()}
    except Exception as e:
        print(f"ad_gate_start error: {e}")
        return {"ok": False, "msg": "error"}

@app.post("/api/ad/beat")
async def ad_gate_beat(d: GateBeatModel):
    """📡 অ্যাওয়ে-বিকন: মিনি অ্যাপ লুকালে (অ্যাড খুলল) 'away', ফিরলে 'back' — সার্ভার আসল
    অ্যাড-দেখার সময় হিসাব করে। ক্লায়েন্ট টাইমার বদলেও এই হিসাব বদলানো যায় না।"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False}
        try: gid = ObjectId(d.gateId)
        except Exception: return {"ok": False}
        gate = await db.ad_gates.find_one({"_id": gid, "uid": uid, "status": "running"})
        if not gate: return {"ok": False}
        now = datetime.datetime.utcnow()
        if d.phase == "away":
            if gate.get("away_start") is None:
                await db.ad_gates.update_one({"_id": gid}, {"$set": {"away_start": now}, "$inc": {"beats": 1}})
        elif d.phase == "back":
            a_start = gate.get("away_start")
            if a_start is not None:
                away_add = int((now - a_start).total_seconds() * 1000)
                await db.ad_gates.update_one({"_id": gid}, {"$inc": {"away_ms": max(0, away_add), "beats": 1},
                                                           "$set": {"away_start": None}})
        return {"ok": True}
    except Exception as e:
        print(f"ad_gate_beat error: {e}")
        return {"ok": False}

@app.post("/api/ad/verify")
async def ad_gate_verify(d: GateVerifyModel):
    """✅ গেট যাচাই — সার্ভারের হিসাবই চূড়ান্ত (TTL এক্সপায়ার নেই — ইউজার-ফ্রেন্ডলি):
    • সার্ভারের আসল সময় (start→verify) ≥ wait হবে — বিকন মোবাইলে দেরিতে/অসম্পূর্ণ এলেও ভুল হবে না
    • away_ms (বিকন-হিসাব) বড় হলে সেটাই গোনা হয় — দুই হিসাবের মধ্যে বড়টাই কাউন্ট
    → কনসোল দিয়ে চেষ্টা করলেও অন্তত wait সেকেন্ড আসল সময় না গেলে ভেরিফাই হবে না।"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False, "msg": "auth"}
        try: gid = ObjectId(d.gateId)
        except Exception: return {"ok": False, "msg": "bad_gate"}
        gate = await db.ad_gates.find_one({"_id": gid, "uid": uid})
        if not gate: return {"ok": False, "msg": "bad_gate"}
        # ⏱️ গেটের নিজের সেভ করা wait-ই সত্যি (Watch Now গেট ৫, ডাউনলোড গেট ১০ — আলাদা)।
        # পুরনো গেটে wait না থাকলে বর্তমান ad_wait সেটিং — আগের আচরণ অক্ষত।
        try: aw = int(gate.get("wait") or 0) or (await gate_get_settings())[0]
        except Exception: aw = (await gate_get_settings())[0]
        now = datetime.datetime.utcnow()
        if gate["status"] == "verified": return {"ok": True, "done": True, "remain": 0}
        if gate["status"] != "running": return {"ok": False, "msg": "expired"}
        started = gate["started_at"]
        elapsed_ms = int((now - started).total_seconds() * 1000)
        away_start = gate.get("away_start")
        away_ms = int(gate.get("away_ms") or 0) + (int((now - away_start).total_seconds() * 1000) if away_start else 0)
        beats = int(gate.get("beats") or 0)
        # 🛡️ নির্ভুল হিসাব: সার্ভারের আসল সময় (started_at → এখন) সবসময় গোনা হয়; away_ms বড়
        # হলে শুধু সেটা নেওয়া হয়। আগে বিকন এলে away_ms-ই প্রাধান্য পেত — কিন্তু অনেক মোবাইলে
        # অ্যাড খোলার সময় Android ব্যাকগ্রাউন্ড-ফ্রিজে বিকন দেরিতে/অসম্পূর্ণ আসে → ইউজার ১০ সেকেন্ড
        # দেখার পরও "৮ সেকেন্ড বাকি" ভুয়া উত্তর পেত। এখন আসল সময়ই প্রাধান্য পাবে — ভুয়া মেসেজ শূন্য।
        effective_ms = max(away_ms, elapsed_ms)
        remain_ms = max(0, aw * 1000 - effective_ms)
        if remain_ms <= 1200:  # ১.২ সেকেন্ড নেটওয়ার্ক-গ্রেস
            await db.ad_gates.update_one({"_id": gid}, {"$set": {"status": "verified", "verified_at": now, "suspect": beats == 0}})
            return {"ok": True, "done": True, "remain": 0}
        return {"ok": True, "done": False, "remain": int(remain_ms / 1000) + 1}
    except Exception as e:
        print(f"ad_gate_verify error: {e}")
        return {"ok": False, "msg": "error"}

@app.post("/api/ad/abort")
async def ad_gate_abort(d: GateVerifyModel):
    """🚪 ইউজার গেট বন্ধ করে দিলে (TRY AGAIN/মোডাল ক্লোজ) — চলমান গেট বাতিল"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False}
        try: gid = ObjectId(d.gateId)
        except Exception: return {"ok": False}
        await db.ad_gates.update_one({"_id": gid, "uid": uid, "status": "running"}, {"$set": {"status": "aborted"}})
        return {"ok": True}
    except Exception:
        return {"ok": False}

async def gate_check_and_consume(uid: int, movie_id: str, is_vip: bool):
    """🔐 /api/send-এর গেট-প্রহরী: VIP ছাড়া ভেরিফাইড গেট সংখ্যা < ad_count হলে ফাইল না।
    লিংক-পুল খালি হলে গেট বাইপাস (ইউজার আটকে থাকবে না)। রিটার্ন: (চলবে কি না, ভেরিফাইড গেট, দরকার)"""
    if is_vip: return True, 0, 0
    adl_cfg = await db.settings.find_one({"id": "adult_direct_links"})
    if not ((adl_cfg or {}).get("links", []) or []): return True, 0, 0  # পুল খালি → গেট নেই
    _, ac = await gate_get_settings()
    since = datetime.datetime.utcnow() - datetime.timedelta(minutes=15)
    # ⚠️ Watch Now গেট (flow=watch) এখানে গোনা হয় না — ওটা শুধু মুভির পেজ খোলার গেট;
    # ফাইল পেতে ডাউনলোড গেট (ad_wait সেকেন্ড) আগের মতোই লাগবে — ডাউনলোড গেটের ১০ সেকেন্ড অক্ষত।
    cnt = await db.ad_gates.count_documents({"uid": uid, "movie_id": movie_id,
                                            "flow": {"$ne": "watch"},
                                            "status": "verified", "verified_at": {"$gte": since}})
    return cnt >= ac, cnt, ac

async def gate_consume(uid: int, movie_id: str):
    """🧾 ডেলিভারি হয়ে গেলে ভেরিফাইড গেটগুলো consumed মার্ক — একবারের গেট = একবারের ফাইল (রিপ্লে আটকায)"""
    _, ac = await gate_get_settings()
    since = datetime.datetime.utcnow() - datetime.timedelta(minutes=15)
    # ⚠️ Watch Now গেট (flow=watch) এখানেও বাদ — ওটা ফাইল-ডেলিভারির গেট নয়
    gates = await db.ad_gates.find({"uid": uid, "movie_id": movie_id, "flow": {"$ne": "watch"},
                                    "status": "verified",
                                    "verified_at": {"$gte": since}}).sort("verified_at", -1).to_list(ac)
    for g in gates:
        await db.ad_gates.update_one({"_id": g["_id"]}, {"$set": {"status": "consumed", "consumed_at": datetime.datetime.utcnow()}})

# 🧹 ৭-দিনের স্ট্যাটস সিস্টেম (মালিকের নির্দেশ): শুধু এই বটের গেট-কাউন্টই এখানে জমা হয়,
# ৭ দিনের ডাটা দেখানো হয়, আর ৭ দিন পার হলে পুরনো রেকর্ড নিজে নিজে মুছে ফ্রেশ শুরু হয়।
_last_gate_cleanup = 0.0  # ঘণ্টায় একবারই ক্লিন-আপ চালানোর থ্রটল
async def cleanup_old_gates():
    """🧹 ৭ দিনের পুরনো গেট-স্ট্যাট ডিলিট (মঙ্গো-TTL-এর সাথে ডাবল-নিরাপত্তা; TTL ব্যাকগ্রাউন্ডে
    একটু দেরি করলেও প্যানেল খুললেই এই ফাংশন ফ্রেশ করে দেয়)"""
    global _last_gate_cleanup
    now_ts = datetime.datetime.utcnow().timestamp()
    if now_ts - _last_gate_cleanup < 3600: return  # ঘণ্টায় একবারই যথেষ্ট
    _last_gate_cleanup = now_ts
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(days=7)
    try: await db.ad_gates.delete_many({"started_at": {"$lt": cutoff}})
    except Exception as e: print(f"cleanup_old_gates error: {e}")

@app.get("/api/admin/funnel")
async def admin_funnel(auth: bool = Depends(verify_admin)):
    try:
        await cleanup_old_gates()  # 🧹 ৭ দিন পার হলে পুরনো রেকর্ড নিজেই মুছে ফেলো
        now = datetime.datetime.utcnow()
        d7 = now - datetime.timedelta(days=7)
        out = {}
        for name, since in (("d7", d7), ("all", None)):
            # 🛡️ গেট consume হলেও verified_at থেকে যায় — তাই ভেরিফাই/ডেলিভারি গোনা হয়
            # টাইমস্ট্যাম্প দিয়ে (স্ট্যাটাস দিয়ে নয়), ফানেলে কেউ হারায় না
            starts = await db.ad_gates.count_documents({"started_at": {"$gte": since}} if since else {})
            verified = await db.ad_gates.count_documents({"verified_at": {"$gte": since}} if since else {"verified_at": {"$exists": True}})
            delivered = await db.ad_gates.count_documents({"consumed_at": {"$gte": since}} if since else {"status": "consumed"})
            suspect = await db.ad_gates.count_documents({"suspect": True, "verified_at": {"$gte": since}} if since else {"suspect": True})
            out[name] = {"starts": starts, "verified": verified, "delivered": delivered,
                         "suspect": suspect,
                         "complete_pct": round(delivered * 100.0 / starts, 1) if starts else 0.0}
        # 🔗 লিংক-ভিত্তিক পারফরম্যান্স (৭ দিন): কোন লিংক কতবার খুলেছে, কতটায় পুরো দেখা হয়েছে —
        # শুধু এই বটের মিনি-অ্যাপ থেকে খোলা গেটই এখানে আসে (অন্য-জায়গার কাউন্ট মেশে না)
        per_link = await db.ad_gates.aggregate([
            {"$match": {"started_at": {"$gte": d7}}},
            {"$group": {"_id": {"link": "$link"}, "starts": {"$sum": 1},
                        "verified": {"$sum": {"$cond": [{"$in": ["$status", ["verified", "consumed"]]}, 1, 0]}}}},
            {"$sort": {"starts": -1}}, {"$limit": 25}]).to_list(25)
        links_out = [{"link": r["_id"]["link"], "adult": True,
                      "starts": r["starts"], "verified": r["verified"]} for r in per_link]
        # 👥 ইউজার-স্প্লিট: ৭ দিনে কত ইউনিক ইউজার গেটে ডাকা খেয়েছে
        uniq_users = len(await db.ad_gates.distinct("uid", {"started_at": {"$gte": d7}}))
        return {"ok": True, "d7": out.get("d7"), "h24": out.get("d7"), "all": out.get("all"),
                "links": links_out, "unique_users_7d": uniq_users, "unique_users_24h": uniq_users}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

# ⚙️ অ্যাডমিন কনফিগ API — প্যানেল থেকে নিয়ন্ত্রণ (টাইমিং, ব্যানার, 🔞 অ্যাডাল্ট লিংক পুল)
@app.get("/api/admin/config")
async def admin_get_config(auth: bool = Depends(verify_admin)):
    adl = await db.settings.find_one({"id": "adult_direct_links"}); alinks = (adl or {}).get("links", []) or []
    aw, ac = await gate_get_settings()
    ww = await watch_wait_get()
    banners = await get_setting("banners_enabled", False)
    # 🧭 অ্যাড খোলার ধরন (inapp/external) — প্যানেলের টগলে দেখানোর জন্য
    open_mode = await ad_open_mode_get()
    # 🔒🔥 নতুন সেটিংস (Gopon Ghor-স্টাইল): আনলক টাইমার, সাজেশন সংখ্যা
    uh = await unlock_window_hours()
    sc = await get_setting("suggest_count", DEFAULT_SUGGEST_COUNT)
    try: sc = max(10, min(100, int(sc or DEFAULT_SUGGEST_COUNT)))
    except Exception: sc = DEFAULT_SUGGEST_COUNT
    return {"ok": True, "adult_links": alinks, "links": [],
            "ad_wait": aw, "watch_wait": ww, "ad_count": ac, "banners_enabled": bool(banners),
            "ad_open_mode": open_mode, "unlock_hours": uh, "suggest_count": sc}

class AdminConfigModel(BaseModel):
    ad_wait: int | None = None
    watch_wait: int | None = None
    ad_count: int | None = None
    banners_enabled: bool | None = None
    ad_open_mode: str | None = None  # 🧭 'inapp' | 'external' — অ্যাড কোথায় খুলবে
    unlock_hours: float | None = None  # 🔒 আনলক কাউন্টডাউন — কত ঘণ্টা পরে আবার লক (০.২৫–১৬৮)
    suggest_count: int | None = None   # 🔥 ডিটেইলসে "আরো ভিডিও দেখুন" সাজেশন সংখ্যা (১০–১০০)

@app.post("/api/admin/config")
async def admin_set_config(d: AdminConfigModel, auth: bool = Depends(verify_admin)):
    try:
        if d.ad_wait is not None:
            v = max(5, min(120, int(d.ad_wait)))
            await db.settings.update_one({"id": "ad_wait"}, {"$set": {"value": v}}, upsert=True)
        if d.watch_wait is not None:
            # ⏱️ Watch Now গেটের আলাদা টাইমার (ডিফল্ট ৫) — ডাউনলোড গেটের ad_wait থেকে সম্পূর্ণ আলাদা
            v = max(5, min(120, int(d.watch_wait)))
            await db.settings.update_one({"id": "watch_wait"}, {"$set": {"value": v}}, upsert=True)
        if d.ad_count is not None:
            v = max(1, min(5, int(d.ad_count)))
            await db.settings.update_one({"id": "ad_count"}, {"$set": {"count": v}}, upsert=True)
        if d.banners_enabled is not None:
            await db.settings.update_one({"id": "banners_enabled"}, {"$set": {"status": bool(d.banners_enabled)}}, upsert=True)
        if d.ad_open_mode is not None:
            # 🧭 অ্যাড খোলার ধরন — শুধু বৈধ মান নেওয়া হয় (অন্য কিছু এলে চুপচাপ বাদ)
            mode = str(d.ad_open_mode).lower()
            if mode in ("inapp", "external"):
                await db.settings.update_one({"id": "ad_open_mode"}, {"$set": {"value": mode}}, upsert=True)
        if d.unlock_hours is not None:
            # 🔒 আনলক কাউন্টডাউন: এই সময় শেষ হলে আনলক করা ভিডিও আবার অটো-লক (০.২৫ ঘণ্টা = ১৫ মিনিট)
            try: uhv = max(0.25, min(168.0, float(d.unlock_hours)))
            except Exception: uhv = DEFAULT_UNLOCK_HOURS
            await db.settings.update_one({"id": "unlock_hours"}, {"$set": {"value": uhv}}, upsert=True)
        if d.suggest_count is not None:
            # 🔥 ডিটেইলসের "আরো ভিডিও দেখুন" সাজেশন কতগুলো (১০–১০০)
            v = max(10, min(100, int(d.suggest_count)))
            await db.settings.update_one({"id": "suggest_count"}, {"$set": {"value": v}}, upsert=True)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

class AdminLinkModel(BaseModel):
    pool: str = "adult"  # 🔞 adult-only: শুধু অ্যাডাল্ট পুল
    action: str  # 'add' | 'del'
    url: str

@app.post("/api/admin/links")
async def admin_links(d: AdminLinkModel, auth: bool = Depends(verify_admin)):
    try:
        if d.pool != "adult": return {"ok": False, "msg": "adult_only"}  # 🔞 নরমাল পুল এই বটে নেই
        url = (d.url or "").strip()
        if not url.startswith(("http://", "https://")): return {"ok": False, "msg": "bad_url"}
        if d.action == "add":
            await db.settings.update_one({"id": "adult_direct_links"}, {"$addToSet": {"links": url}}, upsert=True)
        elif d.action == "del":
            await db.settings.update_one({"id": "adult_direct_links"}, {"$pull": {"links": url}})
        else: return {"ok": False, "msg": "bad_action"}
        cfg = await db.settings.find_one({"id": "adult_direct_links"})
        return {"ok": True, "links": (cfg or {}).get("links", []) or []}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

class ScriptAdsSaveModel(BaseModel):
    # 🛠 ক্রিটিক্যাল ফিক্স (মালিকের "একটাও অ্যাড চলতেছে না" বাগ): আগে ads: list = [] ডিফল্ট ছিল —
    #    প্যানেলের Placement-সেভ বাটন ads-সহ POST করত, লিস্ট লোড না হয়ে থাকলে (scriptAds=[]) পুরো
    #    অ্যাড-লিস্ট খালি হয়ে সেভ হয়ে যেত → সব রাউন্ডে net_pool_empty → কোনো অ্যাডই চলত না।
    #    এখন ads না এলে (None) লিস্ট স্পর্শই হবে না — Placement-only সেভ নিরাপদ।
    ads: list[dict] | None = None  # 📺 [{name, code, on}, ...] — প্যানেল থেকে পুরো লিস্ট একবারে সেভ; None = অবিকল
    tads_placement: str | None = None  # 🎯 TADS Placement ID (movieboxx-ফ্লো) — প্যানেল থেকে এলেই সেভ

@app.get("/api/admin/script-ads")
async def admin_script_ads_get(auth: bool = Depends(verify_admin)):
    return {"ok": True, "ads": await script_ads_get(), "tads_placement": await tads_placement_get()}

@app.post("/api/admin/script-ads")
async def admin_script_ads_set(d: ScriptAdsSaveModel, auth: bool = Depends(verify_admin)):
    try:
        # 🎯 TADS Placement ID (movieboxx-ফ্লো): আগে যাচাই → তারপর সেভ — খালি দিলে খালিই থাকবে
        #    (টগল OFF-এর মতোই ইচ্ছাকৃত অবস্থা); ভুল ফরম্যাটে বাধা — শুধু অক্ষর/সংখ্যা/-/_ (সর্বোচ্চ ৪০)
        tp_saved = await tads_placement_get()
        if d.tads_placement is not None:
            tp = str(d.tads_placement or "").strip()[:40]
            if tp and not re.match(r"^[A-Za-z0-9_-]+$", tp):
                return {"ok": False, "msg": "bad_placement"}
            await db.settings.update_one({"id": "script_ads_cfg"}, {"$set": {"tads_placement": tp}}, upsert=True)
            tp_saved = tp
        if d.ads is None:
            # 🛠 Placement-only সেভ — অ্যাড-লিস্ট অবিকল ফেরত (আগে এখানেই লিস্ট মুছে যেত)
            return {"ok": True, "ads": await script_ads_get(), "tads_placement": tp_saved}
        clean = []
        for a in (d.ads or [])[:20]:  # 📺 সর্বোচ্চ ২০টা — রোটেশন যেন অর্থবহ থাকে
            name = str(a.get("name") or "").strip()[:40] or f"অ্যাড {len(clean) + 1}"
            code = str(a.get("code") or "").strip()[:4000]
            if not code:
                continue
            clean.append({"name": name, "code": code, "on": bool(a.get("on", True))})
        await db.settings.update_one({"id": "script_ads"}, {"$set": {"value": clean}}, upsert=True)
        return {"ok": True, "ads": clean, "tads_placement": tp_saved}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

# ==========================================
# 🩺 নেটওয়ার্ক-অ্যাড ডায়াগনস্টিক (movieboxx-বটের সেম সিস্টেম — মালিকের "অ্যাড চলতেছে না" সমস্যার
#    স্থায়ী-সমাধান): মিনি-অ্যাপ থেকে প্রতিটা সাফল্য/ফেল-কারণ রিপোর্ট হয় → প্যানেলে গোনা দেখা যায়।
# ==========================================
class NetDiagModel(BaseModel):
    tag: str = ""

@app.post("/api/ad/net-diag")
async def ad_net_diag(d: NetDiagModel):
    try:
        tag = str(d.tag or "").strip()[:40]
        if not tag or not re.match(r"^[a-z0-9_]+$", tag): return {"ok": False}
        day = datetime.datetime.utcnow().strftime("%Y-%m-%d")
        await db.net_ad_diag.update_one({"day": day}, {"$inc": {tag: 1}}, upsert=True)
        if random.random() < 0.02:  # ~২% কলে ৭+ দিনের পুরনো ডক অটো-ঝাড়াই (কালেকশন ছোট থাকে)
            await db.net_ad_diag.delete_many({"day": {"$lt": (datetime.datetime.utcnow() - datetime.timedelta(days=7)).strftime("%Y-%m-%d")}})
        return {"ok": True}
    except Exception:
        return {"ok": False}

NET_DIAG_LABELS = {
    "net_round_start": "📡 অ্যাড-রাউন্ড শুরু (ডাউনলোড-গেট থেকে ফিরতেই)",
    "net_pool_empty": "🚫 চালু ট্রিগার-যোগ্য অ্যাড নেই — সব টগল-অফ, বা কোডে data-sdk/data-widget কিছুই নেই",
    "tads_ok": "✅ TADS অ্যাড চলেছে (ইমপ্রেশন গোনা হয়েছে)",
    "tads_not_found": "⏳ TADS-এ ওই মুহূর্তে অ্যাড (fill) নেই — পরের রাউন্ডে আবার চেষ্টা হবে",
    "tads_no_placement": "🎯 TADS Placement ID নেই/ভুল ফরম্যাট — উপরের কার্ডে উইজেট-আইডি বসিয়ে সেভ করুন",
    "tads_sdk_missing": "⚠️ TADS widget.js লোড হয়নি (~৬ সে-তেও) — নেটওয়ার্ক সমস্যা/স্ক্রিপ্ট-ব্লকার",
    "tads_err": "⚠️ TADS init/showAd এরর বা অ্যাড খুব তাড়াতাড়ি বন্ধ",
    "monetag_ok": "✅ Monetag অ্যাড চলেছে",
    "monetag_sdk_missing": "⚠️ Monetag SDK (show_ ফাংশন) লোড হয়নি — SDK-স্ক্রিপ্ট চালু আছে কি না দেখুন",
    "monetag_err": "⚠️ Monetag show() এরর বা ফিল নেই",
}

@app.get("/api/admin/net-diag")
async def admin_net_diag(auth: bool = Depends(verify_admin)):
    try:
        days = [datetime.datetime.utcnow().strftime("%Y-%m-%d"),
                (datetime.datetime.utcnow() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")]
        out = {}
        async for ddoc in db.net_ad_diag.find({"day": {"$in": days}}):
            for k, v in (ddoc or {}).items():
                if k not in ("_id", "day"):
                    try: out[k] = out.get(k, 0) + int(v or 0)
                    except Exception: pass
        return {"ok": True, "diag": out, "labels": NET_DIAG_LABELS}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

# ==========================================
# 5. Background Tasks
# ==========================================
async def auto_delete_worker():
    while True:
        try:
            now = datetime.datetime.utcnow()
            async for msg in db.auto_delete.find({"delete_at": {"$lte": now}}):
                try:
                    await bot.delete_message(chat_id=msg["chat_id"], message_id=msg["message_id"])
                except:
                    pass
                await db.auto_delete.delete_one({"_id": msg["_id"]})
                await asyncio.sleep(0.5)
        except:
            pass
        await asyncio.sleep(60)

async def unlock_window_hours() -> float:
    """🔒 আনলক-উইন্ডো (ঘণ্টা): আনলক হওয়া ভিডিও কত ঘণ্টা পর আবার অটো-লক হবে।
    প্যানেল স্লাইডার/কমান্ড (/setunlockhours) থেকে বদলানো যায় — ০.২৫ (১৫ মিনিট) থেকে ১৬৮ (৭ দিন)।
    Gopon Ghor-এর মতো: আনলকের পর ইউজার কাউন্টডাউন টাইমার দেখবে, সময় শেষ হলে ভিডিও আবার লক।"""
    try: uh = float(await get_setting("unlock_hours", DEFAULT_UNLOCK_HOURS))
    except Exception: uh = DEFAULT_UNLOCK_HOURS
    try: uh = max(0.25, min(168.0, uh))
    except Exception: uh = DEFAULT_UNLOCK_HOURS
    return uh

async def unlock_left_seconds(unlocked_at) -> int:
    """⏳ একটি আনলকের বাকি সেকেন্ড (unlocked_at + unlock_window − এখন); মেয়াদ শেষ হলে ০"""
    try:
        uh = await unlock_window_hours()
        end = unlocked_at + datetime.timedelta(hours=uh)
        return max(0, int((end - datetime.datetime.utcnow()).total_seconds()))
    except Exception:
        return 0

async def auto_lock_worker():
    while True:
        try:
            # 🔒 আনলক-উইন্ডো (প্যানেল/কমান্ড-নিয়ন্ত্রিত, ডিফল্ট ২৪ ঘণ্টা) — ওইটুকু আগের সময় বের করা হচ্ছে
            expire_time = datetime.datetime.utcnow() - datetime.timedelta(hours=await unlock_window_hours())

            # ডেটাবেস থেকে মেয়াদোত্তীর্ণ (আবার লক হওয়া) আনলকগুলো ডিলিট করা হচ্ছে
            result = await db.user_unlocks.delete_many({"unlocked_at": {"$lte": expire_time}})

            # কনসোলে লগ দেখানোর জন্য (প্রয়োজন না হলে রাখতে পারেন)
            if result.deleted_count > 0:
                print(f"🔒 Auto-locked {result.deleted_count} movies (unlock window expired).")
        except Exception as e:
            print(f"Auto-lock worker error: {e}")

        # 🔒 টাইমার ছোট হলেও সাথে সাথে লক হওয়ার নিশ্চয়তায় প্রতি ১০ মিনিটে চেক (আগে ১ ঘণ্টা ছিল)
        await asyncio.sleep(600)

# নতুন কিউ ওয়ার্কার (ব্রডকাস্ট একটি একটি করে পাঠাবে)
async def broadcast_queue_worker():
    while True:
        try:
            # কিউ থেকে ডেটা নিবে (আগের ব্রডকাস্ট শেষ না হলে এখানে অপেক্ষা করবে)
            task_data = await broadcast_queue.get()
            await run_movie_broadcast(task_data['data'], task_data['admin_id'], task_data.get('movie_id'))
            broadcast_queue.task_done()
        except Exception as e:
            print(f"Queue Worker Error: {e}")
            await asyncio.sleep(5)

# স্টার্টআপ ইভেন্ট
@app.on_event("startup")
async def on_startup():
    global BOT_USER
    # 🛡️ ক্র্যাশ-প্রুফ স্টার্টআপ: যেকোনো ধাপ ফেল করলেও বট + anti-sleep pinger চালু থাকবে
    for _name, _coro in (("db-init", init_db()), ("admins", load_admins()), ("banned", load_banned_users())):
        try: await _coro
        except Exception as e: print(f"⚠️ Startup step '{_name}' failed — বট তবুও চলবে: {e}")
    # বটের আসল username নিয়ে নিই (শেয়ার ডিপ-লিংকের জন্য)
    try:
        me = await bot.get_me()
        if me and me.username: BOT_USER = me.username
    except Exception as e: print(f"Bot username fetch failed: {e}")
    asyncio.create_task(auto_delete_worker())
    asyncio.create_task(broadcast_queue_worker())
    asyncio.create_task(auto_lock_worker())
    asyncio.create_task(self_pinger())  # ✅ অ্যান্টি-স্লিপ: রেন্ডার যেন ১৫ মিনিটে ঘুমাতে না পারে
    # 🖼️ বট-প্রোফাইলের খালি "Description" লাইনে পরিষ্কার বর্ণনা (১ বার, স্টার্টআপে)
    # 📌 নোট: "X monthly users" ব্যাজটা টেলিগ্রাম নিজেই অটো দেখায় — কোড দিয়ে সেট/সরানোর API নেই;
    #     আসল অ্যাক্টিভ ইউজার বাড়লে টেলিগ্রাম নিজেই নম্বর বাড়াবে (বড় বটগুলোতেও একই সিস্টেম)।
    try:
        await bot.set_my_description("🔥 BD Viral Box — সব কনটেন্ট এক জায়গায়! নিচের Open App চাপুন অথবা START দিন।")
        await bot.set_my_short_description("🔥 সব কনটেন্ট এক জায়গায় — Open App / START চাপুন!")
    except Exception as e:
        print(f"Description set failed: {e}")

# ==========================================
# 6. Telegram Bot Commands
# ==========================================
@dp.message(Command("start"))
async def start_cmd(message: types.Message, state: FSMContext):
    # 🛡️ /start বুলেট-প্রুফ: ভেতরের যেকোনো ধাপে ভুল হলেও ইউজার সবসময় উত্তর পাবে —
    # (ভেতরের কোনো ডাটাবেজ-এররে /start কখনো চুপ হয়ে যাবে না — Movie Box-এর সেম সিস্টেম)
    try:
        await _start_flow(message, state)
    except Exception as _se:
        print(f"⚠️ Start flow error → fallback welcome যাচ্ছে: {_se}")
        try:
            _fb_kb = []
            if APP_URL: _fb_kb.append([types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=APP_URL))])
            # 🛡️ চ্যানেল-বাটন হার্ডকোডেড (DB ছাড়াই কাজ করে) — fallback হলেও বাটন সবসময় আসবে
            _fb_kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url="https://t.me/addlist/MwbWNafSFK4yZjhl"),
                           types.InlineKeyboardButton(text="🔴 18+ Channel", url="https://t.me/+W5V9-mn08jMyYTE1")])
            await message.answer(
                f"👋 <b>স্বাগতম {message.from_user.first_name}!</b>\n\n🔥 BD Viral Box জগতে আপনাকে স্বাগতম। নিচের বাটনে ক্লিক করে মুভি উপভোগ করুন।",
                parse_mode="HTML",
                reply_markup=types.InlineKeyboardMarkup(inline_keyboard=_fb_kb) if _fb_kb else None)
        except Exception:
            pass

async def _start_flow(message: types.Message, state: FSMContext):
    uid = message.from_user.id
    if uid in banned_cache:
        return await message.answer("🚫 আপনাকে ব্যান করা হয়েছে।", parse_mode="HTML")
        
    await state.clear()
    now = datetime.datetime.utcnow()
    user = await db.users.find_one({"user_id": uid})
    
    if not user:
        args = message.text.split(" ")
        if len(args) > 1 and args[1].startswith("ref_"):
            try:
                referrer_id = int(args[1].split("_")[1])
                if referrer_id != uid:
                    await db.users.update_one({"user_id": referrer_id}, {"$inc": {"refer_count": 1}})
                    ref_user = await db.users.find_one({"user_id": referrer_id})
                    if ref_user and ref_user.get("refer_count", 0) % 5 == 0:
                        current_vip = ref_user.get("vip_until", now)
                        if current_vip < now: current_vip = now
                        await db.users.update_one({"user_id": referrer_id}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=1)}})
                        try: await bot.send_message(referrer_id, "🎉 ৫ জন রেফারের জন্য ২৪ ঘণ্টা VIP!", parse_mode="HTML")
                        except: pass
            except: pass
        await db.users.insert_one({"user_id": uid, "first_name": message.from_user.first_name, "joined_at": now, "refer_count": 0, "coins": 0, "last_checkin": now - datetime.timedelta(days=2), "vip_until": now - datetime.timedelta(days=1)})
    else:
        await db.users.update_one({"user_id": uid}, {"$set": {"first_name": message.from_user.first_name}})

    # 🔥 শেয়ার ডিপ-লিংক ব্রিজ: t.me/<bot>?start=<movieId>
    # এই লিংক শুধু অ্যাপের গেট-পাস করা নতুন ইউজারের জন্য (অ্যাপ /api/send থেকে 403 পেলে ইউজারকে এখানে পাঠায়)।
    # গেট আগেই পাস, তাই START চাপতেই ফাইল সাথে সাথে ডেলিভারি — ইউজার হাতে ফাইল, আর সে রেজিস্টার্ড+কাউন্টেড।
    # শেয়ার বাটনগুলো startapp লিংক বহন করে — পরের মানুষও অ্যাপ+গেট দিয়ে যাবে, অ্যাড-বাইপাস লিক নেই।
    args_s = message.text.split(" ")
    payload_s = args_s[1].strip() if len(args_s) > 1 else ""
    # 🔔 "বটে যান" ডিপ-লিংক (?start=f_<movieId>): বাটনে ক্লিক করলেই ইউজার বট চ্যাটে চলে আসে,
    # ফাইল ওপরেই থাকে — বাড়তা কোনো পয়েন্টার-মেসেজ পাঠানো হয় না (মালিকের নির্দেশ)
    if payload_s.startswith("f_") and ObjectId.is_valid(payload_s[2:]):
        _mid_f = payload_s[2:]
        mv_f = None
        try: mv_f = await db.movies.find_one({"_id": ObjectId(_mid_f)})
        except Exception: mv_f = None
        if not mv_f:
            payload_s = ""  # মুভি আর নেই → সাধারণ স্টার্ট
        else:
            u_row_f = await db.users.find_one({"user_id": uid})
            if u_row_f:
                # 🚫 মালিকের নির্দেশ: "এই তো আপনার ফাইল!" পয়েন্টার-মেসেজটা আর যাবেই না —
                # বারবার START চাপলে একই লেখা দুইবার এসে ইউজার বিরক্ত হত। ফাইল বট-চ্যাটেই
                # থাকে (ওপরে স্ক্রল করলেই মিলবে), তাই আলাদা কোনো লেখা পাঠানোর দরকারই নেই।
                recent_f = await db.user_unlocks.find_one({
                    "user_id": uid, "movie_id": _mid_f,
                    "unlocked_at": {"$gte": now - datetime.timedelta(minutes=10)}})
                if not recent_f:
                    # ডেলিভারি হয়নি → f_ সরিয়ে নিচের mv_s ব্লকই ফাইল ডেলিভারি করবে
                    payload_s = _mid_f
                else:
                    payload_s = ""  # সদ্য ডেলিভারি হয়ে আছে → আর কিছু পাঠানো হবে না, স্বাগতম-মেসেজই যাবে
    mv_s = None
    if payload_s and len(payload_s) == 24:
        try:
            mv_s = await db.movies.find_one({"_id": ObjectId(payload_s)})
        except Exception:
            mv_s = None
    if mv_s:
        try:
            parts_s = await db.movies.find({"title": mv_s.get("title")}).sort("created_at", 1).to_list(10)
            total_s = len(parts_s) or 1
            protect_cfg_s = await db.settings.find_one({"id": "protect_content"})
            is_protected_s = protect_cfg_s.get("status", False) if protect_cfg_s else False
            time_cfg_s = await db.settings.find_one({"id": "del_time"})
            del_minutes_s = time_cfg_s['minutes'] if time_cfg_s else 60
            u_doc_s = await db.users.find_one({"user_id": uid})
            is_vip_s = bool(u_doc_s and u_doc_s.get("vip_until", now - datetime.timedelta(days=1)) > now)
            f_rows_s = [[types.InlineKeyboardButton(text="🔗 শেয়ার লিংক — যে কেউ ক্লিক করলে মুভির পেজ খুলবে", url=f"https://t.me/{BOT_USER}?startapp={str(mv_s['_id'])}")]]
            if APP_URL:
                f_rows_s.append([types.InlineKeyboardButton(text="🎬 আরো মুভি দেখুন", web_app=types.WebAppInfo(url=APP_URL))])
            f_kb_s = types.InlineKeyboardMarkup(inline_keyboard=f_rows_s)
            for idx_s, p_s in enumerate(parts_s, 1):
                cap_s = f"🎥 <b>{p_s.get('title')} [{p_s.get('quality', '')}]</b>"
                if total_s > 1: cap_s += f"\n📦 Part {idx_s}/{total_s}"
                cap_s += "\n\n✅ ডাউনলোড সফল! ফাইল চলে এসেছে — উপভোগ করো! 🔥"
                if is_vip_s:
                    cap_s += "\n\n💎 VIP সুবিধা: এই ফাইলটি কখনো ডিলিট হবে না!"
                else:
                    cap_s += f"\n\n⏳ সতর্কতা: সিকিউরিটির জন্য এই ভিডিওটি {del_minutes_s} মিনিট পর অটোমেটিক ডিলিট হয়ে যাবে!"
                try:
                    if p_s.get("file_type") == "video":
                        sent_s = await bot.send_video(uid, p_s["file_id"], caption=cap_s, parse_mode="HTML", protect_content=is_protected_s, reply_markup=f_kb_s)
                    else:
                        sent_s = await bot.send_document(uid, p_s["file_id"], caption=cap_s, parse_mode="HTML", protect_content=is_protected_s, reply_markup=f_kb_s)
                    await db.movies.update_one({"_id": p_s["_id"]}, {"$inc": {"clicks": 1}})
                    await db.user_unlocks.update_one({"user_id": uid, "movie_id": str(p_s["_id"])}, {"$set": {"unlocked_at": now}}, upsert=True)
                    if not is_vip_s and sent_s:
                        await db.auto_delete.insert_one({"chat_id": uid, "message_id": sent_s.message_id, "delete_at": now + datetime.timedelta(minutes=del_minutes_s)})
                except TelegramRetryAfter as e_s:
                    await asyncio.sleep(e_s.retry_after + 1)
                except Exception as send_err_s:
                    print(f"Start-delivery error: {send_err_s}")
            # 🛡️ গেট-ফানেল: ওয়েব অ্যাপে ভেরিফাই হওয়া গেটগুলো এই ডেলিভারিতেই খরচ হিসেবে ধরা হলো
            # (মিনি অ্যাপের /api/send থেকে start_first পেয়ে ইউজার ?start=<movieId> লিংকে এসেছিল)
            try: await gate_consume(uid, payload_s)
            except Exception: pass
            return  # ফাইলই মূল ডেলিভারি — ওয়েলকাম স্কিপ
        except Exception as e_s:
            print(f"Start payload error: {e_s}")

    tg_cfg = await db.settings.find_one({"id": "tg_link"})
    tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"
    link_18 = "https://t.me/+W5V9-mn08jMyYTE1"

    # 🛡️ /start বাটন বুলেট-প্রুফ: APP_URL (Render এনভ) মিস হলেও চ্যানেল-বাটনগুলো সবসময় আসবে —
    # (আগে Watch Now আনকন্ডিশনাল ছিল → APP_URL মিস থাকলে পুরো বাটন-বিল্ড ক্র্যাশ করত → বাটনহীন মেসেজ যেত)
    kb = []
    if APP_URL:
        kb.append([types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=APP_URL))])
    kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url=tg_link), types.InlineKeyboardButton(text="🔴 18+ Channel", url=link_18)])
    markup = types.InlineKeyboardMarkup(inline_keyboard=kb)
    
    text = f"👋 <b>স্বাগতম {message.from_user.first_name}!</b>\n\n🎬 BD Viral Box জগতে আপনাকে স্বাগতম। নিচের বাটনে ক্লিক করে মুভি উপভোগ করুন।"
    if uid in admin_cache: text += "\n\n⚙️ <b>অ্যাডমিন মোড অন.</b>"
    await message.answer(text, reply_markup=markup, parse_mode="HTML")

@dp.message(Command("stats"))
async def bot_stats(m: types.Message):
    if m.from_user.id not in admin_cache: return
    total_users = await db.users.count_documents({})
    total_movies = await db.movies.count_documents({})
    vip_users = await db.users.count_documents({"vip_until": {"$gt": datetime.datetime.utcnow()}})
    text = f"📊 <b>Bot Statistics</b>\n\n👥 Total Users: <b>{total_users}</b>\n💎 VIP Users: <b>{vip_users}</b>\n🎬 Total Movies: <b>{total_movies}</b>"
    await m.answer(text, parse_mode="HTML")

@dp.message(Command("ban"))
async def ban_user(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        uid = int(m.text.split()[1])
        await db.banned.update_one({"user_id": uid}, {"$set": {"user_id": uid}}, upsert=True)
        banned_cache.add(uid)
        await m.answer(f"🚫 User <code>{uid}</code> ব্যান করা হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /ban USER_ID", parse_mode="HTML")

@dp.message(Command("unban"))
async def unban_user(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        uid = int(m.text.split()[1])
        await db.banned.delete_one({"user_id": uid})
        banned_cache.discard(uid)
        await m.answer(f"✅ User <code>{uid}</code> আনব্যান করা হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /unban USER_ID", parse_mode="HTML")

@dp.message(lambda m: m.chat.type == "private" and m.from_user.id not in admin_cache)
async def handle_user_messages(m: types.Message):
    if m.content_type not in ['text']:
        await m.answer("⚠️ দুঃখিত! আমি শুধুমাত্র টেক্সট মেসেজ গ্রহণ করি।\n\n🎬 মুভি দেখতে নিচের 'Watch Now' বাটনে ক্লিক করুন।", parse_mode="HTML")
        return
    try:
        builder = InlineKeyboardBuilder()
        builder.button(text="✍️ রিপ্লাই", callback_data=f"reply_{m.from_user.id}")
        await bot.send_message(OWNER_ID, f"📩 <a href='tg://user?id={m.from_user.id}'>{m.from_user.first_name}</a>:\n\n{m.text}", parse_mode="HTML", reply_markup=builder.as_markup())
    except: pass

@dp.callback_query(F.data.startswith("reply_"))
async def reply_to_user_callback(c: types.CallbackQuery, state: FSMContext):
    if c.from_user.id not in admin_cache: return
    user_id = int(c.data.split("_")[1])
    await state.set_state(AdminStates.waiting_for_reply)
    await state.update_data(reply_user_id=user_id)
    await c.message.answer("✍️ আপনার মেসেজ লিখুন (রিপ্লাই দেওয়ার জন্য):")
    await c.answer()

@dp.message(AdminStates.waiting_for_reply)
async def send_reply_to_user(m: types.Message, state: FSMContext):
    data = await state.get_data()
    user_id = data.get("reply_user_id")
    await state.clear()
    if user_id:
        try:
            await m.copy_to(chat_id=user_id)
            await m.answer("✅ রিপ্লাই পাঠানো হয়েছে!")
        except:
            await m.answer("❌ রিপ্লাই পাঠাতে ব্যর্থ হয়েছে।")

# ==========================================
# 7. Admin Commands & Movie Upload
# ==========================================
@dp.message(Command("cancel"))
async def cancel_cmd(m: types.Message, state: FSMContext):
    if m.from_user.id not in admin_cache: return
    await state.clear()
    await _sess_delete(m.from_user.id)   # 🛡️ রিস্টার্ট-প্রুফ সেশনও বাতিল — পুরনো ধাপে আর কোনোদিন আটকে থাকবে না
    await m.answer("❌ বর্তমান প্রসেস বাতিল করা হয়েছে! এখন নতুন ফাইল পাঠিয়ে আবার আপলোড শুরু করতে পারেন।", parse_mode="HTML")

@dp.message(Command("protect"))
async def toggle_protect(m: types.Message):
    if m.from_user.id not in admin_cache: return
    cfg = await db.settings.find_one({"id": "protect_content"})
    current = cfg.get("status", False) if cfg else False
    new_status = not current
    await db.settings.update_one({"id": "protect_content"}, {"$set": {"status": new_status}}, upsert=True)
    status_text = "অন 🔒" if new_status else "অফ 🔓"
    await m.answer(f"✅ ফরোয়ার্ড প্রোটেকশন এখন <b>{status_text}</b>", parse_mode="HTML")

@dp.message(Command("setadcount"))
async def set_ad_count(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        count = int(m.text.split()[1])
        await db.settings.update_one({"id": "ad_count"}, {"$set": {"count": count}}, upsert=True)
        if count <= 0:
            await m.answer("✅ অ্যাড গেট অফ করা হয়েছে। এখন ডাউনলোডের আগে কোনো বিজ্ঞাপন দেখা লাগবে না।", parse_mode="HTML")
        else:
            await m.answer(f"✅ অ্যাড গেট <b>{count}</b> এ সেট হয়েছে। এখন প্রতি ডাউনলোডের আগে ইউজারকে <b>{count} টি</b> বিজ্ঞাপন দেখতে হবে (২-৩ সুপারিশকৃত)।", parse_mode="HTML")
    except: await m.answer("⚠️ /setadcount 2", parse_mode="HTML")

@dp.message(Command("setadwait"))
async def set_ad_wait(m: types.Message):
    """⏱️ গেটে অ্যাড পেজে কাটাতে হবে এমন সেকেন্ড (Movie Box BD-এর সেম কমান্ড)।
    সার্ভার-সাইড যাচাই — ইউজার কম সময়ে ফিরে এলে ফাইল পাবে না।"""
    if m.from_user.id not in admin_cache: return
    try:
        sec = int(m.text.split()[1])
        if not (5 <= sec <= 120):
            await m.answer("⚠️ ৫ থেকে ১২০ সেকেন্ডের মধ্যে দাও।", parse_mode="HTML"); return
        await db.settings.update_one({"id": "ad_wait"}, {"$set": {"value": sec}}, upsert=True)
        await m.answer(f"✅ ডাউনলোড গেটের অপেক্ষা <b>{sec} সেকেন্ড</b> সেট হয়েছে। এখন ইউজারকে অ্যাড পেজে অন্তত <b>{sec} সেকেন্ড</b> থাকতে হবে — সময়ের আগে ফিরলে <b>আবার চেষ্টা করো</b> মেসেজ দেখাবে আর ফাইল পাবে না।", parse_mode="HTML")
    except: await m.answer("⚠️ /setadwait 10", parse_mode="HTML")

@dp.message(Command("setwatchwait"))
async def set_watch_wait(m: types.Message):
    """🎬 Watch Now গেটের আলাদা টাইমার (ডিফল্ট ৫ সেকেন্ড) — ব্রডকাস্ট/লগ-চ্যানেল/শেয়ার লিংকের
    Watch Now গেটে ইউজার কত সেকেন্ড অ্যাড পেজে থাকবে। ডাউনলোড গেটের /setadwait থেকে সম্পূর্ণ আলাদা।"""
    if m.from_user.id not in admin_cache: return
    try:
        sec = int(m.text.split()[1])
        if not (5 <= sec <= 120):
            await m.answer("⚠️ ৫ থেকে ১২০ সেকেন্ডের মধ্যে দাও।", parse_mode="HTML"); return
        await db.settings.update_one({"id": "watch_wait"}, {"$set": {"value": sec}}, upsert=True)
        await m.answer(f"✅ Watch Now গেটের অপেক্ষা <b>{sec} সেকেন্ড</b> সেট হয়েছে। এখন Watch Now গেটে ইউজারকে অ্যাড পেজে অন্তত <b>{sec} সেকেন্ড</b> থাকতে হবে — টাইমার শেষ হলে ফিরে এসেই ফোন ভাইব্রেট করবে। (ডাউনলোড গেট আগের মতোই — /setadwait)", parse_mode="HTML")
    except: await m.answer("⚠️ /setwatchwait 5", parse_mode="HTML")

# ==========================================
# 🔒🔥⏱️ Gopon Ghor-স্টাইল নতুন অ্যাডমিন কমান্ড: আনলক টাইমার, সাজেশন সংখ্যা, অ্যাড-চেইন গ্যাপ
# (প্যানেলের স্লাইডারের সাথে সিঙ্ক করা — যেকোনো জায়গা থেকে বদলানো যায়)
# ==========================================
@dp.message(Command("setunlockhours"))
async def set_unlock_hours_cmd(m: types.Message):
    """🔒 আনলক কাউন্টডাউন: আনলক করা ভিডিও কত ঘণ্টা পরে আবার অটো-লক হবে।
    ০.২৫ = ১৫ মিনিট, ০.৫ = ৩০ মিনিট, ১ = ১ ঘণ্টা … সর্বোচ্চ ১৬৮ (৭ দিন)। ডিফল্ট ২৪।"""
    if m.from_user.id not in admin_cache: return
    try:
        h = float(m.text.split()[1])
        if not (0.25 <= h <= 168):
            await m.answer("⚠️ ০.২৫ (১৫ মিনিট) থেকে ১৬৮ ঘণ্টার (৭ দিন) মধ্যে দাও।", parse_mode="HTML"); return
        await db.settings.update_one({"id": "unlock_hours"}, {"$set": {"value": h}}, upsert=True)
        _hum = "১৫ মিনিট" if h == 0.25 else (f"{h:g} ঘণ্টা" if h >= 1 else f"{int(h*60)} মিনিট")
        await m.answer(f"✅ আনলক টাইমার <b>{_hum}</b> সেট হয়েছে। এখন থেকে ইউজার ভিডিও আনলক করলে কাউন্টডাউন টাইমার দেখবে — এই সময় শেষ হলে ভিডিওটি <b>আবার অটোমেটিক লক</b> হয়ে যাবে 🔒 (প্যানেলের স্লাইডারেও দেখা যাবে)", parse_mode="HTML")
    except: await m.answer("⚠️ /setunlockhours 1  —  (১ = ১ ঘণ্টা, ০.৫ = ৩০ মিনিট, ০.২৫ = ১৫ মিনিট)", parse_mode="HTML")

@dp.message(Command("setsuggestcount"))
async def set_suggest_count_cmd(m: types.Message):
    """🔥 ডিটেইলস পপ-আপের নিচে "আরো ভিডিও দেখুন" সাজেশনে কতগুলো ভিডিও দেখানো হবে (১০–১০০, ডিফল্ট ৬০)"""
    if m.from_user.id not in admin_cache: return
    try:
        v = int(m.text.split()[1])
        if not (10 <= v <= 100):
            await m.answer("⚠️ ১০ থেকে ১০০-এর মধ্যে দাও।", parse_mode="HTML"); return
        await db.settings.update_one({"id": "suggest_count"}, {"$set": {"value": v}}, upsert=True)
        await m.answer(f"✅ সাজেশন সংখ্যা <b>{v}টি</b> সেট হয়েছে — এখন প্রতি মুভির পেজের নিচে \"🔥 আরো ভিডিও দেখুন\" সেকশনে <b>{v}টি</b> ভিডিও দেখাবে। ইউজার যত ভিডিও খুলবে তত অ্যাড-ইম্প্রেশন বাড়বে।", parse_mode="HTML")
    except: await m.answer("⚠️ /setsuggestcount 60  —  (১০–১০০)", parse_mode="HTML")

# ==========================================
# 🎬 সিরিজ পেজিনেশন + 🏷️ সিরিজ ট্যাগ (নতুন ফিচার — Movie Box-এর সেম সিস্টেম; আগের সব কমান্ড অক্ষত)
# ==========================================
@dp.message(Command("setseriespage"))
async def set_series_page_cmd(m: types.Message):
    # ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড দেখাবে — শুধু অ্যাডমিন বদলাতে পারে
    if m.from_user.id not in admin_cache: return
    try: v = int(m.text.split(maxsplit=1)[1].strip())
    except: return await m.answer("⚙️ লিখুন: <code>/setseriespage 10</code> (১-৫০ এর মধ্যে যেকোনো সংখ্যা)\n\nএটা ঠিক করে দিলে সিরিজের এপিসোড পেজে পেজে ভাগ হয়ে দেখাবে — ইউজাররা চিপ বা তীর বাটন চেপে পেজ সুইচ করবে, ⇅ Latest/Oldest দিয়ে ক্রম বদলাবে।", parse_mode="HTML")
    v = min(50, max(1, v))
    await db.settings.update_one({"id": "series_per_page"}, {"$set": {"value": v}}, upsert=True)
    await m.answer(f"✅ সেভ হয়েছে! এখন থেকে সিরিজে প্রতি পেজে <b>{v}</b> গোটা এপিসোড দেখাবে — ইউজাররা পেজ সুইচ করে বাকিগুলো দেখবে।", parse_mode="HTML")

# 🏷️ সিরিজ ট্যাগ (NEW/END) — শুধু অ্যাডমিন: /settag দিয়ে সিরিজ খুঁজে ইনলাইন বাটনে ট্যাগ সেট
TAG_PENDING = {}  # {admin_id: [সার্চে পাওয়া টাইটেল লিস্ট]} — callback_data 64 বাইট লিমিট এড়াতে টাইটেল মেমোরিতে রাখা

@dp.message(Command("settag"))
async def set_tag_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    parts = (m.text or "").split(maxsplit=1)
    q = parts[1].strip() if len(parts) > 1 else ""
    if not q:
        return await m.answer(
            "🏷️ <b>সিরিজ ট্যাগ সেটিং</b>\n\n✍️ লিখুন: <code>/settag সিরিজের নাম</code>\nযেমন: <code>/settag Bachelor Point</code>\n\n"
            "🆕 <b>NEW</b> = নতুন যোগ হয়েছে — ডাউনলোড পপ-আপে সবুজ ব্যাজ\n"
            "🏁 <b>END</b> = সিরিজ শেষ — ডাউনলোড পপ-আপে হলুদ ব্যাজ\n"
            "(ব্যাজ শুধু সর্বশেষ এপিসোডের ডাউনলোড বাটনেই দেখাবে)\n\n"
            "🌐 অ্যাডমিন প্যানেলের Edit মোডাল থেকেও সেট করা যায়।",
            parse_mode="HTML")
    docs = await db.movies.find({"title": {"$regex": re.escape(q), "$options": "i"}}).to_list(200)
    titles = list(dict.fromkeys(d["title"] for d in docs if d.get("title")))[:6]
    if not titles:
        return await m.answer("⚠️ এই নামে কোনো সিরিজ/মুভি পাওয়া যায়নি। নামের অংশ দিয়ে আবার চেষ্টা করুন।", parse_mode="HTML")
    TAG_PENDING[m.from_user.id] = titles
    rows = [[types.InlineKeyboardButton(text=f"🎬 {t[:38]}", callback_data=f"tagpick_{i}")] for i, t in enumerate(titles)]
    await m.answer(f"🎯 <b>{len(titles)} টা ম্যাচ পাওয়া গেছে</b> — কোনটার ট্যাগ বদলাবেন?",
                   reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")

@dp.callback_query(F.data.startswith("tagpick_"))
async def tag_pick_callback(c: types.CallbackQuery):
    if c.from_user.id not in admin_cache: return
    try: idx = int(c.data.split("_", 1)[1]); titles = TAG_PENDING.get(c.from_user.id, []); title = titles[idx]
    except Exception: return await c.answer("⚠️ আবার /settag দিন", show_alert=True)
    cur = await db.series_tags.find_one({"title": title}); cur_tag = cur.get("tag", "") if cur else ""
    TAG_PENDING[c.from_user.id] = [title]
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🆕 NEW (নতুন যোগ হয়েছে)", callback_data="tagset_0_NEW")],
        [types.InlineKeyboardButton(text="🏁 END (সিরিজ শেষ)", callback_data="tagset_0_END")],
        [types.InlineKeyboardButton(text="❌ ট্যাগ সরিয়ে ফেলো", callback_data="tagset_0_OFF")],
    ])
    cur_text = f"বর্তমান ট্যাগ: <b>{cur_tag}</b>" if cur_tag else "বর্তমানে কোনো ট্যাগ নেই"
    await c.message.edit_text(f"🎬 <b>{title}</b>\n\n{cur_text}\n\n👇 কোন ট্যাগ বসাবেন সিলেক্ট করুন:", reply_markup=kb, parse_mode="HTML")
    await c.answer()

@dp.callback_query(F.data.startswith("tagset_"))
async def tag_set_callback(c: types.CallbackQuery):
    if c.from_user.id not in admin_cache: return
    try:
        _, idx, tag = c.data.split("_", 2); title = TAG_PENDING[c.from_user.id][int(idx)]
    except Exception: return await c.answer("⚠️ আবার /settag দিন", show_alert=True)
    tag = tag.upper()
    if tag in ("NEW", "END"): await db.series_tags.update_one({"title": title}, {"$set": {"tag": tag}}, upsert=True)
    else:
        tag = ""; await db.series_tags.delete_one({"title": title})
    icon = "🆕" if tag == "NEW" else ("🏁" if tag == "END" else "🗑️")
    await c.message.edit_text(f"{icon} <b>{title}</b>\n\n✅ ট্যাগ সেভ হয়েছে: <b>{tag or 'কোনো ট্যাগ নেই'}</b>\n\nওয়েব অ্যাপে সাথে সাথেই সব ইউজার দেখতে পাবে।", parse_mode="HTML")
    await c.answer("✅ সেভ হয়েছে!")

@dp.message(Command("settime"))
async def set_delete_time(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        minutes = int(m.text.split()[1])
        await db.settings.update_one({"id": "del_time"}, {"$set": {"minutes": minutes}}, upsert=True)
        await m.answer(f"✅ অটো-ডিলিট টাইম <b>{minutes} মিনিট</b> এ সেট করা হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /settime 60 (মিনিট লিখুন)", parse_mode="HTML")

@dp.message(Command("addadultlink"))
async def add_adult_link_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        url = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "adult_direct_links"}, {"$addToSet": {"links": url}}, upsert=True)
        await m.answer("✅ ১৮+ অ্যাড লিংক অ্যাড হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /addadultlink url", parse_mode="HTML")

# ==========================================
# 6.5 Ad Management Commands (নতুন অ্যাড সিস্টেম)
# ==========================================
BANNER_ZONES = {"home": "banner_home", "detail": "banner_detail", "detail_bottom": "banner_detail_bottom", "success": "banner_success", "profile": "banner_profile"}

@dp.message(Command("deladultlink"))
async def del_adult_link_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        url = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "adult_direct_links"}, {"$pull": {"links": url}})
        await m.answer("✅ ১৮+ অ্যাড লিংক ডিলিট হয়েছে।")
    except: await m.answer("⚠️ /deladultlink url", parse_mode="HTML")

@dp.message(Command("listlinks"))
async def list_links_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    adl_cfg = await db.settings.find_one({"id": "adult_direct_links"}); adls = adl_cfg.get("links", []) if adl_cfg else []
    sp_cfg = await db.settings.find_one({"id": "sponsor_buttons"}); sps = sp_cfg.get("buttons", []) if sp_cfg else []
    ac_cfg = await db.settings.find_one({"id": "ad_count"}); ac = ac_cfg.get("count", 1) if ac_cfg else 1
    lines = [f"📢 বর্তমান অ্যাড সেটআপ (সব অ্যাড ১৮+)", f"🔢 ডাউনলোড গেট (ad_count): {ac}", "", f"🔴 অ্যাড লিংক ({len(adls)} টি):"]
    lines += [f"  {i+1}. {u}" for i, u in enumerate(adls)] or ["  (খালি)"]
    lines += ["", f"🔥 প্রোফাইল স্পনসর বাটন ({len(sps)} টি):"]
    lines += [f"  {i+1}. {b.get('label')} → {b.get('url')}" for i, b in enumerate(sps)] or ["  (খালি)"]
    # ব্যানার জোন স্ট্যাটাস — /setbanner দিয়ে বসানো HTML/স্ক্রিপ্ট কোন জায়গায় আছে তা এখানেই দেখা যাবে
    lines += ["", "🖼 ব্যানার জোন (অ্যাপের ৫টা জায়গা):"]
    for zname, zid in BANNER_ZONES.items():
        zdoc = await db.settings.find_one({"id": zid})
        zcode = (zdoc.get("code", "") if zdoc else "").strip()
        lines.append(f"  {zname}: {'✅ বসানো আছে (' + str(len(zcode)) + ' অক্ষর)' if zcode else '❌ খালি → /setbanner ' + zname + ' <কোড>'}")
    lines += ["", "💡 এক কমান্ডে সব জায়গায় বসাতে: /setbanner all <কোড>"]
    await m.answer("\n".join(lines))

@dp.message(Command("setbanner"))
async def set_banner_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        parts = m.text.split(" ", 2)
        zone = parts[1].strip().lower()
        code = parts[2].strip()
        if zone == "all":
            for zid in BANNER_ZONES.values():
                await db.settings.update_one({"id": zid}, {"$set": {"code": code}}, upsert=True)
            return await m.answer("✅ সব ৫টা জায়গায় ব্যানার বসানো হয়েছে!\n\n🖼 হোম উপরে + ডিটেইল বক্স + ডাউনলোড বাটনের নিচে + সাকসেস স্ক্রিন + প্রোফাইল\n\nওয়েব অ্যাপ বন্ধ করে আবার খুলে দেখুন।")
        if zone not in BANNER_ZONES:
            return await m.answer("⚠️ ভুল জোন! জোন হতে হবে: all / home / detail / detail_bottom / success / profile")
        await db.settings.update_one({"id": BANNER_ZONES[zone]}, {"$set": {"code": code}}, upsert=True)
        await m.answer(f"✅ '{zone}' জোনে ব্যানার/স্ক্রিপ্ট বসানো হয়েছে! ওয়েব অ্যাপ বন্ধ করে আবার খুলে দেখুন।")
    except: await m.answer("⚠️ ফরম্যাট: /setbanner all <HTML বা JS কোড>\n\n'all' = এক কমান্ডে সব ৫টা জায়গায় বসবে (সবচেয়ে সহজ!)। আলাদা বসাতে: home / detail / detail_bottom / success / profile")

@dp.message(Command("delbanner"))
async def del_banner_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        zone = m.text.split(" ", 1)[1].strip().lower()
        if zone == "all":
            for zid in BANNER_ZONES.values():
                await db.settings.update_one({"id": zid}, {"$set": {"code": ""}}, upsert=True)
            return await m.answer("✅ সব ৫টা জায়গার ব্যানার মুছে ফেলা হয়েছে।")
        if zone not in BANNER_ZONES:
            return await m.answer("⚠️ ভুল জোন! জোন: all / home / detail / detail_bottom / success / profile")
        await db.settings.update_one({"id": BANNER_ZONES[zone]}, {"$set": {"code": ""}}, upsert=True)
        await m.answer(f"✅ '{zone}' জোনের ব্যানার মুছে ফেলা হয়েছে।")
    except: await m.answer("⚠️ /delbanner home", parse_mode="HTML")

@dp.message(Command("addspbtn"))
async def add_sp_btn_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        parts = m.text.split(" ", 2)
        label = parts[1].strip()
        url = parts[2].strip()
        await db.settings.update_one({"id": "sponsor_buttons"}, {"$pull": {"buttons": {"label": label}}})
        await db.settings.update_one({"id": "sponsor_buttons"}, {"$push": {"buttons": {"label": label, "url": url}}}, upsert=True)
        await m.answer(f"✅ প্রোফাইলে স্পনসর বাটন '{label}' যোগ হয়েছে।")
    except: await m.answer('⚠️ ফরম্যাট: /addspbtn বাটনের_নাম url\nউদাহরণ: /addspbtn Hot Videos https://your-ad-link.com', parse_mode="HTML")

@dp.message(Command("delspbtn"))
async def del_sp_btn_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        label = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "sponsor_buttons"}, {"$pull": {"buttons": {"label": label}}})
        await m.answer(f"✅ স্পনসর বাটন '{label}' মুছে ফেলা হয়েছে।")
    except: await m.answer("⚠️ /delspbtn বাটনের_নাম", parse_mode="HTML")

@dp.message(Command("adstats"))
async def ad_stats_cmd(m: types.Message):
    """📊 অ্যাড গেট ফানেল — শেষ ৭ দিন (শুধু এই বটের মিনি-অ্যাপ থেকে খোলা গেটই গোনা হয়)।
    ৭ দিন পার হলে পুরনো রেকর্ড নিজে নিজে মুছে ফ্রেশ শুরু হয়। লিংক শেষ ৮ ডিজিট দেখানো হয়।"""
    if m.from_user.id not in admin_cache: return
    await cleanup_old_gates()  # 🧹 ৭ দিন পার হলে পুরনো রেকর্ড মুছে ফেলো
    now = datetime.datetime.utcnow()
    d7 = now - datetime.timedelta(days=7)
    starts = await db.ad_gates.count_documents({"started_at": {"$gte": d7}})
    verified = await db.ad_gates.count_documents({"verified_at": {"$gte": d7}})
    delivered = await db.ad_gates.count_documents({"consumed_at": {"$gte": d7}})
    uniq_users = len(await db.ad_gates.distinct("uid", {"started_at": {"$gte": d7}}))
    lines = [
        "📊 <b>অ্যাড গেট ফানেল — শেষ ৭ দিন</b> (শুধু এই বটের কাউন্ট)", "",
        f"🎯 গেট খুলেছে (অ্যাড লিংক গেছে): <b>{starts}</b>",
        f"✅ পুরো সময় দেখে ভেরিফাই: <b>{verified}</b>",
        f"📥 ফাইল ডেলিভারি: <b>{delivered}</b>",
        f"👥 ইউনিক ইউজার: <b>{uniq_users}</b>",
        f"📈 কমপ্লিট রেট: <b>{round(delivered * 100.0 / starts, 1) if starts else 0}%</b>", "",
        "🔗 <b>লিংক পারফরম্যান্স (শেষ ৮ ডিজিট):</b>"
    ]
    per_link = await db.ad_gates.aggregate([
        {"$match": {"started_at": {"$gte": d7}}},
        {"$group": {"_id": "$link", "starts": {"$sum": 1},
                    "verified": {"$sum": {"$cond": [{"$in": ["$status", ["verified", "consumed"]]}, 1, 0]}}}},
        {"$sort": {"starts": -1}}, {"$limit": 10}]).to_list(10)
    if not per_link:
        lines.append("· এখনো কোনো গেট খোলা হয়নি")
    else:
        for r in per_link:
            rate = round(r["verified"] * 100.0 / r["starts"]) if r["starts"] else 0
            lines.append(f"· <code>#{(r['_id'] or '')[-8:]}</code> — খুলা {r['starts']} | ভেরিফাই {r['verified']} | {rate}%")
    lines += ["", "💡 খুলেছে অনেক কিন্তু ভেরিফাই কম = ইউজার সময়ের আগেই ফিরে আসছে (লিংক লোড ধীর বা কনটেন্ট দুর্বল)।",
              "🧹 ডাটা ৭ দিনের — প্রতি ৭ দিনে নিজে নিজে মুছে ফ্রেশ শুরু হয়।"]
    await m.answer("\n".join(lines), parse_mode="HTML")

@dp.message(Command("settg"))
async def set_tg_link(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        link = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "tg_link"}, {"$set": {"url": link}}, upsert=True)
        await m.answer("✅ টেলিগ্রাম চ্যানেল লিংক আপডেট হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /settg https://t.me/...", parse_mode="HTML")

@dp.message(Command("delmovie"))
async def del_movie_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        title = m.text.split(" ", 1)[1].strip()
        result = await db.movies.delete_many({"title": title})
        if result.deleted_count > 0: await m.answer(f"✅ '<b>{title}</b>' ডিলিট হয়েছে!", parse_mode="HTML")
        else: await m.answer("⚠️ পাওয়া যায়নি")
    except: await m.answer("⚠️ /delmovie মুভির নাম", parse_mode="HTML")

@dp.message(Command("addvip"))
async def add_vip_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        args = m.text.split()
        target_uid = int(args[1])
        days = int(args[2]) if len(args) > 2 else 30 
        now = datetime.datetime.utcnow()
        user = await db.users.find_one({"user_id": target_uid})
        if not user: return await m.answer("⚠️ ইউজার নেই।")
        current_vip = user.get("vip_until", now)
        if current_vip < now: current_vip = now
        await db.users.update_one({"user_id": target_uid}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=days)}})
        await m.answer(f"✅ <code>{target_uid}</code> কে {days} দিনের VIP দেওয়া হয়েছে!", parse_mode="HTML")
    except: await m.answer("⚠️ /addvip ID দিন", parse_mode="HTML")

@dp.message(Command("addupcoming"))
async def add_upcoming_start(m: types.Message, state: FSMContext):
    if m.from_user.id not in admin_cache: return
    await state.set_state(AdminStates.waiting_for_upc_photo)
    await m.answer("🌟 আপকামিং মুভির <b>পোস্টার</b> পাঠান।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_upc_photo, F.photo)
async def receive_upc_photo(m: types.Message, state: FSMContext):
    await state.update_data(photo_id=m.photo[-1].file_id)
    await state.set_state(AdminStates.waiting_for_upc_title)
    await m.answer("✅ এবার <b>মুভির নাম</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_upc_title, F.text)
async def receive_upc_title(m: types.Message, state: FSMContext):
    await state.update_data(title=m.text.strip())
    await state.set_state(AdminStates.waiting_for_upc_date)
    await m.answer("✅ এবার <b>রিলিজ তারিখ</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_upc_date, F.text)
async def receive_upc_date(m: types.Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    await db.upcoming.insert_one({"title": data["title"], "photo_id": data["photo_id"], "release_date": m.text.strip()})
    await m.answer(f"🌟 <b>{data['title']}</b> আপকামিং লিস্টে যুক্ত হয়েছে!", parse_mode="HTML")

# 🛡️ রিস্টার্ট-রিজিউম রাউটার (Movie Box-এর সেম সিস্টেম): FSM খালি কিন্তু Mongo-সেশন বেঁচে
# থাকলে অ্যাডমিনের টেক্সট সঠিক ধাপেই রুট হয় — কোয়ালিটির "480p" কোনোদিন ভুল জায়গায় গিয়ে
# উল্টাখালি উত্তর পাবে না। সেশন না থাকলে চুপচাপ পাস (আগের আচরণ হুবহু)।
@dp.message(StateFilter(None), F.text, lambda m: m.chat.type == "private" and m.from_user.id in admin_cache and not (m.text or "").startswith("/"))
async def admin_resume_router(m: types.Message, state: FSMContext):
    await _try_resume_flow(m, state)

# ==========================================
# 7.5 🆕 অটো-পার্ট মুভি আপলোড (Movie Box-এর কালেক্ট-সিস্টেম কপি — মালিকের নতুন নির্দেশ)
#   ভিডিও#1 → পোস্টার → টাইটেল → "এই ভিডিওটা কোন পার্ট?" (যেমন: 1 বা Part 1) →
#   তারপর বাকি ভিডিওগুলো একসাথে ছুড়ে দিলে বট নিজে নিজে Part 2, Part 3, Part 4… হিসেবে
#   আনলিমিটেড ফাইল জমা রাখে (প্রতি ব্যাচ শেষে একটাই সামারি — "আমি এ পর্যন্ত Nটি ফাইল পেয়েছি")।
#   ⚠️ এই বটে সাল / ক্যাটাগরি / কোয়ালিটি ধাপ নেই (সবগুলোতে অ্যাডাল্ট কনটেন্ট — পার্ট-নম্বরই লেবেল);
#   ওয়েব অ্যাপে ডাউনলোড-বাটন দেখাবে "Download Part 1", "Download Part 2"…
#   "পরবর্তীতে যান" চাপলে: সরাসরি অ্যাকশন-মেনু (Log Only / Broadcast & Log / Add File Only)।
#   সব ফাইল একই টাইটেলে আলাদা আলাদা ডক হিসেবে জমে — ওয়েব অ্যাপ টাইটেল-গ্রুপ করে
#   সব পার্টের ডাউনলোড বাটন একসাথে দেখায় (আগে থেকেই সাপোর্টেড)।
# ⚠️ receive_more_file_auto অবশ্যই receive_movie_file-এর আগে রেজিস্টার হতে হবে —
#   নাহলে কালেক্ট-লুপের নতুন ফাইল "অন্য প্রসেসে আটকে আছেন" ওয়ার্নিং খেয়ে যাবে।
# ==========================================
async def safe_edit(c: types.CallbackQuery, text: str, reply_markup=None, alert: str = "✅ হয়ে গেছে!"):
    """🛡️ বুলেট-প্রুফ বাটন-এডিট (Movie Box-এর সেম ফিক্স): edit ব্যর্থ হলে (পুরনো মেসেজ/নেটওয়ার্ক-ঝামেলা)
    নতুন মেসেজ পাঠায় — বাটন কখনো সাইলেন্ট-ফেইল করে না, স্পিনারও আর আটকে থাকে না ("বাটন কাজ করছে না" ফিক্স)"""
    try:
        await c.message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
    except Exception:
        try:
            await bot.send_message(c.from_user.id, text, reply_markup=reply_markup, parse_mode="HTML")
        except Exception: pass
    try: await c.answer(alert)
    except Exception: pass

def _post_quals(data):
    """🆕 আপলোডের সব ফাইলের কোয়ালিটি/পার্ট লিস্ট (পুরনো এক-ফাইল ডেটার সাথেও সামঞ্জস্য)"""
    files = data.get("files") or []
    quals = [f.get("quality") for f in files if f.get("quality")]
    if not quals and data.get("quality"): quals = [data["quality"]]
    # 🆕 ছোট→বড় ক্রমে দেখানো (Part 1 → Part 2 → Part 10) — লগ/ব্রডকাস্ট/কনফার্মেশন সব জায়গায়
    quals = [str(d.get("quality")) for d in _sorted_upload_files([{"quality": q} for q in quals])]
    return quals or ["HD"]

# 🎬 এপিসোড ন্যাচারাল সর্ট (Movie Box-এর সেম সিস্টেম): আগে "EP 10" টেক্সট-সর্টে "EP 2"-এর আগে
# এসে ভুল ক্রমে দেখাত — এখন সংখ্যা ধরে EP 1, 2, ... 10। শুধু দেখানোর সময় সাজানো হয়;
# DB/ফাইল-ডেলিভারি/ব্যান্ডউইথ সিস্টেমে কোনো প্রভাব নেই।
def _episode_sort_key(f):
    q = str(f.get("quality", ""))
    nums = re.findall(r"\d+", q)
    return (int(nums[0]) if nums else 10**9, q)

def sort_series_files(files):
    try:
        return sorted(files, key=_episode_sort_key)
    except Exception:
        return files

# 🏷️ সিরিজ ট্যাগ (NEW/END): টাইটেল-ভিত্তিক ট্যাগ মুভি-লিস্ট রেসপন্সের সাথেই এমবেড হয় —
# ইউজারের ব্রাউজার থেকে অতিরিক্ত কোনো রিকোয়েস্ট লাগে না (ব্যান্ডউইথ-জিরো সিস্টেম অক্ষত)
async def attach_series_tags(movies):
    try:
        titles = []
        for m in movies:
            t = m.get("title") or m.get("_id")
            if t and t not in titles: titles.append(t)
        if not titles: return
        tag_map = {}
        async for t in db.series_tags.find({"title": {"$in": titles}}):
            tag_map[t["title"]] = t.get("tag", "")
        for m in movies:
            t = m.get("title") or m.get("_id")
            m["tag"] = tag_map.get(t, "")
    except Exception:
        pass

def _is_series_quals(quals):
    """কোয়ালিটি টোকেনগুলো পর্ব-ধাঁচের (EP/AP) কিনা — হলে ক্যাপশনে 'Episodes', নাহলে 'Quality'"""
    return any(re.search(r"(?i)(?:\bep|\bap|episode)", t or "") for t in (quals or []))

def _is_part_quals(quals):
    """🆕 কোয়ালিটি টোকেনগুলো পার্ট-ধাঁচের (Part 1, Part 2…) কিনা — হলে ক্যাপশনে 'Parts' লেবেল"""
    qs = [t for t in (quals or []) if str(t).strip()]
    return bool(qs) and all(re.search(r"(?i)\bpart\s*\d+", t or "") for t in qs)

# ==========================================
# 🆕 ফাইল-কালেক্ট সিস্টেম (Movie Box-এর হুবহু সেম সিস্টেম — মালিকের নির্দেশ):
#   ১) প্রতিটা ফাইলের পরে আর কোনো প্রম্পট যায় না — ব্যাচ (একসাথে আসা ফাইলগুলো) শেষ হলে
#      ৬ সেকেন্ড শান্তির পর ফাইলগুলোর নিচে একটাই সামারি-মেসেজ যায় ("আমি এ পর্যন্ত Nটি
#      ফাইল পেয়েছি — আরও শেয়ার করুন নাহলে পরবর্তীতে যান") — বাটনও এই এক মেসেজেই।
#   ২) ছোট→বড় অটো-সর্ট: Part 1 → Part 2 → Part 10 — উল্টা-পাল্টা শেয়ার করলেও বট নিজে
#      পার্ট-নম্বর ধরে ক্রমে সাজিয়ে নেয় (DB-তেও সাজানো ক্রমেই জমে)।
#   ৩) আনলিমিটেড: একসাথে ৯-১০টা বা যত খুশি ফাইল অ্যালবামে ছুড়ে দিলেও ঠিকঠাক নেয় —
#      asyncio.Lock দিয়ে কনকারেন্ট আপডেটের রেস আটকানো (aiogram প্রতিটা আপডেট আলাদা টাস্কে চালায়)।
#   ৪) প্রতিটা নতুন ফাইলের পার্ট-নম্বর অটো: শেষ পার্টের পরেরটা (Part 1 → Part 2 → Part 3…)।
# ==========================================
_collect_locks = {}  # (chat_id, user_id) -> asyncio.Lock — একই অ্যাডমিনের অ্যালবাম-আপডেটগুলো সিরিয়াল করতে

def _part_num_of(tok):
    """'Part 5' / 'পার্ট 5' / '5' থেকে পার্ট-নম্বর (int), না পেলে None।"""
    mm = re.search(r"(\d+)", str(tok or ""))
    try: return int(mm.group(1)) if mm else None
    except Exception: return None

def _sorted_upload_files(files):
    """🆕 ছোট→বড় ক্রমে সাজানো: Part 1 → Part 2 → Part 10; নম্বর-ছাড়া লেবেল (HD ইত্যাদি)
    সবার শেষে, ঢোকার ক্রমেই। শুধু দেখার ক্রম নয় — state-এর files-লিস্টই সাজানো রাখা হয়,
    তাই DB-ইনসার্ট ও সব লিস্টে ক্রম ঠিক থাকে।"""
    def _key(f):
        s = str(f.get("quality") or "")
        nums = re.findall(r"\d+", s)
        return (0, int(nums[0]), s) if nums else (1, 0, s)
    try: return sorted(list(files or []), key=_key)
    except Exception: return list(files or [])

def _collect_key(m: types.Message):
    return (m.chat.id, m.from_user.id)

def _collect_lock(key):
    if key not in _collect_locks: _collect_locks[key] = asyncio.Lock()
    return _collect_locks[key]

def _collect_text(files):
    """🆕 ব্যাচ-শেষের সামারি — ফাইলগুলোর নিচে নতুন মেসেজ হিসেবে যায় (মালিকের নির্দেশ:
    "আমি এ পর্যন্ত Nটি ফাইল পেয়েছি — আরো শেয়ার করতে চাইলে করুন, নাহলে পরবর্তীতে ক্লিক করুন")।"""
    files = _sorted_upload_files(files)
    labels_list = [str(f.get("quality") or "?") for f in files]
    # খুব বড় লিস্টে টেলিগ্রাম-লিমিট ঠেকাতে প্রথম ২০টা দেখানো হয়, বাকিটা কাউন্টসহ
    if len(labels_list) > 20:
        labels_list = labels_list[:20] + [f"… (+{len(labels_list) - 20}টি আরও)"]
    t = (f"📥 <b>আমি এ পর্যন্ত মোট {len(files)}টি ফাইল পেয়েছি</b> ✅\n"
         f"📋 ক্রম (ছোট→বড়): <b>{' • '.join(labels_list)}</b>\n\n"
         "🤔 <b>আপনি কি আরও ফাইল শেয়ার করতে চান?</b> চাইলে একসাথে যত খুশি পাঠাতে পারেন —\n"
         "প্রতিটা ফাইল আমি নিজে নিজে পরের পার্ট হিসেবে জমা রাখব (Part "
         f"{len(files) + 1}, {len(files) + 2}, {len(files) + 3}…)\n"
         "আর সব ফাইল শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে ক্লিক করুন 👇")
    return t

def _collect_kb():
    """কালেক্ট-প্রম্পটের কিবোর্ড: '➡️ পরবর্তীতে যান' — সব ফাইল দেওয়া শেষ হলে এটাই অ্যাকশন-মেনুতে নেয়।"""
    builder = InlineKeyboardBuilder()
    builder.button(text="➡️ পরবর্তীতে যান", callback_data="more_files_done")
    builder.adjust(1)
    return builder.as_markup()

# 🆕 ব্যাচ-ডিবাউন্স: একসাথে (অ্যালবাম/ড্র্যাগ-ড্রপ) আসা ফাইলগুলোর শেষটার পর এই সেকেন্ড
# কোনো নতুন ফাইল না এলে ঠিক একটাই সামারি-মেসেজ যায় — এবং সেটা যায় ফাইলগুলোর
# নিচে (নতুন মেসেজ), উপরের পুরনো মেসেজ এডিট হয় না (মালিকের নির্দেশ)।
_UPLOAD_BATCH_QUIET_SEC = 6
_batch_timers = {}  # (chat_id, user_id) -> asyncio.Task

def _cancel_batch_timer(key):
    t = _batch_timers.pop(key, None)
    if t: t.cancel()

def _schedule_batch_summary(chat_id, user_id, expect_count):
    _cancel_batch_timer((chat_id, user_id))
    _batch_timers[(chat_id, user_id)] = asyncio.create_task(
        _batch_summary_task(chat_id, user_id, expect_count))

async def _batch_summary_task(chat_id, user_id, expect_count):
    try:
        await asyncio.sleep(_UPLOAD_BATCH_QUIET_SEC)
    except asyncio.CancelledError:
        return
    async with _collect_lock((chat_id, user_id)):
        _batch_timers.pop((chat_id, user_id), None)
        # বট-রিস্টার্ট-সেফ: FSM-কনটেক্সট স্টোরেজ থেকেই নতুন করে বানানো হয়
        ctx = FSMContext(storage=dp.storage, key=StorageKey(chat_id=chat_id, user_id=user_id, bot_id=bot.id))
        st = await ctx.get_state()
        if st not in ("AdminStates:waiting_for_more_file",):
            return  # সেশন শেষ/বাতিল — আর কিছু করার নেই
        data = await ctx.get_data()
        files = data.get("files") or []
        if not files or len(files) != expect_count:
            return  # মাঝে আরও ফাইল এসেছে — নতুন টাইমারই সামারি দেবে
        if any(not f.get("quality") for f in files):
            return  # পার্ট-নম্বর পেন্ডিং — আগে সেটা শেষ হোক
        files = _sorted_upload_files(files)
        await ctx.update_data(files=files, next_part=_part_num_of(files[-1].get("quality")) + 1 if _part_num_of(files[-1].get("quality")) else data.get("next_part") or (len(files) + 1))
        # 🆕 সামারি ফাইলগুলোর নিচে নতুন মেসেজ হিসেবে যায় — 'পরবর্তীতে যান' বাটন এই এক মেসেজেই
        await bot.send_message(chat_id, _collect_text(files), reply_markup=_collect_kb(), parse_mode="HTML")

# 🆕 অটো-পার্ট ফাইল-লুপ: প্রথম পার্ট-নম্বর দেওয়ার পর যত ফাইল শেয়ার করা হোক না কেন —
# প্রতিটা নিজে নিজে পরের পার্ট হিসেবে জমে (Part 2, Part 3, Part 4… আনলিমিটেড)।
# প্রতিটা ফাইলের পরে কোনো মেসেজ যায় না — ব্যাচ শেষ হলে (৬ সেকেন্ড শান্তি) একটাই সামারি যায়।
@dp.message(AdminStates.waiting_for_more_file, F.content_type.in_({'video', 'document'}))
async def receive_more_file_auto(m: types.Message, state: FSMContext):
    key = _collect_key(m)
    async with _collect_lock(key):
        data = await state.get_data()
        files = data.get("files") or []
        nxt = int(data.get("next_part") or (( _part_num_of((files or [{}])[-1].get("quality")) or len(files)) + 1))
        fid = m.video.file_id if m.video else m.document.file_id
        ftype = "video" if m.video else "document"
        files.append({"file_id": fid, "file_type": ftype, "quality": f"Part {nxt}"})
        files = _sorted_upload_files(files)
        await state.update_data(files=files, next_part=nxt + 1)
        await state.set_state(AdminStates.waiting_for_more_file)
        await _sess_save(m.from_user.id, "waiting_for_more_file", await state.get_data())
        # 🆕 কোনো মেসেজ পাঠানো হয় না — ব্যাচ শেষ হলে (৬ সেকেন্ড শান্তি) ফাইলের নিচে একটাই সামারি যাবে
        _schedule_batch_summary(m.chat.id, m.from_user.id, len(files))

@dp.message(AdminStates.waiting_for_more_file)
async def fallback_more_file(m: types.Message):
    await m.answer("⚠️ শুধুমাত্র <b>ভিডিও/ডকুমেন্ট ফাইল</b> পাঠান (একসাথে যত খুশি ছুড়ে দিতে পারেন — প্রতিটাই আগের পার্টের পরের পার্ট হবে)। বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

# 🛡️ StateFilter(None) আবশ্যক (Movie Box-এর সেম ফিক্স): এই হ্যান্ডলার শুধু ফ্রেশ-আপলোড শুরু করবে
# (কোনো প্রসেসে না থাকা অবস্থায়)। আগে state-ফিল্টার ছিল না — অ্যাডমিন যেকোনো ধাপে/ব্রডকাস্টে
# (এমনকি /cast-এর পোস্ট হিসেবে!) ভিডিও পাঠালে এই হ্যান্ডলারই আগে ধরে নিয়ে "অন্য প্রসেসে আটকে
# আছেন" ওয়ার্নিং দিত → "ফাইল দিলেই ভুল মেসেজ" রিপোর্টের মূল কারণ ছিল এটাই।
@dp.message(StateFilter(None), F.content_type.in_({'video', 'document'}), lambda m: m.from_user.id in admin_cache)
async def receive_movie_file(m: types.Message, state: FSMContext):
    # 🛡️ রিস্টার্ট-রিজিউম: FSM খালি হলেও Mongo-সেশন বেঁচে থাকলে ফ্লো সেখান থেকেই চলবে
    if m.from_user.id in admin_cache:
        sess = await _sess_get(m.from_user.id)
        if sess:
            step, sdata = sess
            if step == "waiting_for_more_file":
                # 🆕 অটো-পার্ট কালেক্ট-লুপ চলছিল → নতুন আপলোড নয়, এই ফাইলটাও পরের পার্ট হিসেবেই জমবে
                await state.set_state(AdminStates.waiting_for_more_file)
                await state.update_data(**sdata)
                await receive_more_file_auto(m, state)
                return
            await m.answer(
                f"⚠️ একটা আপলোড/প্রসেস এখনো চলছে — এখন <b>{_STEP_NAMES.get(step, step)}</b> ধাপে আছেন।\n\n"
                f"আগে সেটা শেষ করুন, অথবা নতুন করে শুরু করতে <b>/cancel</b> দিয়ে বাতিল করে আবার ফাইল পাঠান।", parse_mode="HTML")
            return
    fid = m.video.file_id if m.video else m.document.file_id
    ftype = "video" if m.video else "document"
    await state.set_state(AdminStates.waiting_for_photo)
    await state.update_data(file_id=fid, file_type=ftype, files=[{"file_id": fid, "file_type": ftype, "quality": None}], categories=[], next_part=None)
    await _sess_save(m.from_user.id, "waiting_for_photo", await state.get_data())
    await m.answer("✅ ফাইল পেয়েছি! এবার মুভির <b>পোস্টার/ছবি</b> পাঠান (পোস্টার ছাড়া আপলোড করতে চাইলে <b>/skip</b> লিখুন)।", parse_mode="HTML")

# 🆕 অ্যালবাম-বাফার (Movie Box-এর সেম ডিজাইন): প্রথম ভিডিও দেওয়ার সাথে সাথে আরও ভিডিও একসাথে
# (অ্যালবামে) ছুড়ে দিলে বাকিগুলো হারিয়ে যায় না — পোস্টার/নাম/পার্ট-ধাপ চলাকালীন বাফার হয়ে থাকে,
# পার্ট-নম্বর দেওয়া মাত্র প্রথম ফাইল Part N, বাফারের বাকিগুলো ক্রমে Part N+1, N+2… হয়ে যাবে।
async def _buffer_extra_file(m: types.Message, state: FSMContext):
    async with _collect_lock(_collect_key(m)):
        data = await state.get_data()
        pend = data.get("pending_extra") or []
        fid = m.video.file_id if m.video else m.document.file_id
        pend.append({"file_id": fid, "file_type": "video" if m.video else "document"})
        await state.update_data(pending_extra=pend)
        # 🛡️ সেশন-স্টেপ = বর্তমান FSM-স্টেটই (পোস্টার/নাম/পার্ট — যে ধাপে আছি সেখান থেকেই রিজিউম হবে)
        st = await state.get_state()
        await _sess_save(m.from_user.id, (st.split(":", 1)[1] if st and ":" in st else "waiting_for_photo"), await state.get_data())
    await m.answer(
        f"📄 আরেকটা ফাইল বাফার হয়েছে (মোট <b>{len(pend)}টা</b> অপেক্ষমাণ)।\n"
        "✅ চিন্তা নেই — আপলোড শেষ হওয়ার পরে এগুলোও ক্রমান্বয়ে পার্ট হিসেবে জমা হবে (কিছু হারাবে না)।\n"
        "👉 আগে বর্তমান ধাপটা শেষ করুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_photo, F.content_type.in_({'video', 'document'}), lambda m: m.from_user.id in admin_cache)
async def buffer_files_at_photo(m: types.Message, state: FSMContext):
    await _buffer_extra_file(m, state)

@dp.message(AdminStates.waiting_for_photo, F.photo)
async def receive_movie_photo(m: types.Message, state: FSMContext):
    await state.update_data(photo_id=m.photo[-1].file_id)
    await state.set_state(AdminStates.waiting_for_title)
    await _sess_save(m.from_user.id, "waiting_for_title", await state.get_data())
    await m.answer("✅ এবার <b>মুভি/সিরিজের নাম</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_photo, Command("skip"))
async def skip_movie_photo(m: types.Message, state: FSMContext):
    # 🆗 পোস্টার ঐচ্ছিক: /skip দিলে ছবি ছাড়াই পরের ধাপে যাওয়া যায়
    # (পোস্টার না থাকলে লগ চ্যানেলে/ব্রডকাস্টে ছবির বদলে টেক্সট পোস্ট যাবে)
    await state.update_data(photo_id=None)
    await state.set_state(AdminStates.waiting_for_title)
    await _sess_save(m.from_user.id, "waiting_for_title", await state.get_data())
    await m.answer("✅ পোস্টার ছাড়াই এগোনো হচ্ছে। এবার <b>মুভি/সিরিজের নাম</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_photo)
async def fallback_photo(m: types.Message):
    await m.answer("⚠️ পোস্টার হিসেবে শুধুমাত্র <b>ছবি (Photo)</b> পাঠান, অথবা <b>/skip</b> লিখে পোস্টার ছাড়া এগিয়ে যান। বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_title, F.content_type.in_({'video', 'document'}), lambda m: m.from_user.id in admin_cache)
async def buffer_files_at_title(m: types.Message, state: FSMContext):
    await _buffer_extra_file(m, state)

@dp.message(AdminStates.waiting_for_title, F.text)
async def receive_movie_title(m: types.Message, state: FSMContext):
    q = m.text.strip()
    if q.startswith("/"):
        await m.answer("⚠️ কমান্ড এখানে চলবে না — মুভির নাম লিখুন, অথবা বাতিল করতে /cancel দিন।", parse_mode="HTML")
        return
    await state.update_data(title=q)
    await state.set_state(AdminStates.waiting_for_part)
    await _sess_save(m.from_user.id, "waiting_for_part", await state.get_data())
    # 🆕 মালিকের নতুন ফ্লো: নামের পরে কোনো সাল/ক্যাটাগরি/কোয়ালিটি চাওয়া হয় না —
    # শুধু "এই ভিডিওটা কোন পার্ট?" — বাকি ফাইলগুলো নিজে নিজে পরের পার্ট হয়ে যাবে
    await m.answer(
        f"✅ <b>{q}</b> সেভ হয়েছে!\n\n"
        "🔢 এই ভিডিওটা কি <b>পার্ট 1 নাকি 2</b>? শুধু <b>পার্ট-নম্বর</b> লিখুন (যেমন: <code>1</code> বা <code>Part 1</code>)।",
        parse_mode="HTML")

@dp.message(AdminStates.waiting_for_title)
async def fallback_title(m: types.Message):
    await m.answer("⚠️ দয়া করে <b>মুভির নাম (টেক্সট)</b> লিখুন। অথবা /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_part, F.content_type.in_({'video', 'document'}), lambda m: m.from_user.id in admin_cache)
async def buffer_files_at_part(m: types.Message, state: FSMContext):
    await _buffer_extra_file(m, state)

@dp.message(AdminStates.waiting_for_part, F.text)
async def receive_part_number(m: types.Message, state: FSMContext):
    q = m.text.strip()
    if q.startswith("/"):
        await m.answer("⚠️ কমান্ড এখানে চলবে না — পার্ট-নম্বর লিখুন (যেমন: <code>1</code>), অথবা বাতিল করতে /cancel দিন।", parse_mode="HTML")
        return
    num = _part_num_of(q)
    if not num or not (1 <= num <= 500):
        await m.answer("⚠️ শুধু <b>পার্ট-নম্বর</b> লিখুন — যেমন: <code>1</code> বা <code>Part 1</code> (১ থেকে ৫০০-এর মধ্যে)।", parse_mode="HTML")
        return
    data = await state.get_data()
    files = data.get("files") or [{"file_id": data.get("file_id"), "file_type": data.get("file_type"), "quality": None}]
    # 🆕 প্রথম ফাইলের লেবেলই হলো এই পার্ট-নম্বর — এর পরের প্রতিটা ফাইল অটো Part num+1, num+2…
    if files:
        files[0]["quality"] = f"Part {num}"
    # 🆕 অ্যালবাম-বাফার খালি: পোস্টার/নাম-ধাপে একসাথে ছাড়া ফাইলগুলো ক্রমে পরের পার্টগুলো নেবে
    pend = data.get("pending_extra") or []
    for p in pend:
        num += 1
        files.append({"file_id": p["file_id"], "file_type": p.get("file_type", "video"), "quality": f"Part {num}"})
    files = _sorted_upload_files(files)
    await state.update_data(files=files, next_part=num + 1, pending_extra=[])
    await state.set_state(AdminStates.waiting_for_more_file)
    await _sess_save(m.from_user.id, "waiting_for_more_file", await state.get_data())
    if pend:
        # বাফার থেকে পার্ট বসানো শেষ → ফাইলগুলোর নিচে সামারি (বাকি ফাইল শেয়ার করা যাবে / পরবর্তীতে যান)
        _first_buf = num - len(pend) + 1  # বাফারের প্রথম ফাইলের পার্ট-নম্বর
        _schedule_batch_summary(m.chat.id, m.from_user.id, len(files))
        await m.answer(
            f"✅ মোট <b>{len(files)}টি</b> ফাইল সেভ হয়েছে (<b>Part {_first_buf} – Part {num}</b>, বাফারের {len(pend)}টাসহ)!\n\n"
            "📥 <b>আরও ফাইল থাকলে এখনই ছেড়ে দিন</b> — একসাথে যত খুশি (আনলিমিটেড), আমি নিজে নিজে পরের পার্টগুলো ধরে নিব।\n"
            "✅ সব শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে চাপুন।",
            reply_markup=_collect_kb(), parse_mode="HTML")
        return
    await m.answer(
        f"✅ <b>Part {num}</b> সেভ হয়েছে! 🗃️ লিঙ্ক হয়েছে (1টি): <b>Part {num}</b>\n\n"
        "📥 <b>আপনি এখন বাকি ভিডিওগুলো ছেড়ে দিন</b> — একসাথে ৯-১০টা বা যত খুশি (আনলিমিটেড),\n"
        "আমি নিজে নিজে পার্ট বাই পার্ট ধরে নিব: <b>Part " + str(num + 1) + ", Part " + str(num + 2) + ", Part " + str(num + 3) + "…</b>\n"
        "প্রতি ব্যাচ শেষ হলে আমি ফাইলগুলোর নিচে মোট কাউন্ট দিয়ে জানিয়ে দেব।\n"
        "✅ সব ফাইল দেওয়া শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে চাপুন।",
        reply_markup=_collect_kb(), parse_mode="HTML")

@dp.message(AdminStates.waiting_for_part)
async def fallback_part(m: types.Message):
    await m.answer("⚠️ শুধু <b>পার্ট-নম্বর (টেক্সট)</b> লিখুন — যেমন: <code>1</code> বা <code>Part 1</code>। অথবা /cancel লিখুন।", parse_mode="HTML")

# ➡️ "পরবর্তীতে যান" — সব ফাইল (পার্ট) দেওয়া শেষ হলে অ্যাকশন-মেনু (Movie Box-এর সেম সিস্টেম:
#    ওদের "এখনই পাবলিশ"-এর বদলে আমাদের নিজের সিস্টেম — লগ/ব্রডকাস্ট/অ্যাড-অনলি)
@dp.callback_query(AdminStates.waiting_for_more_file, F.data == "more_files_done")
async def more_files_done_cb(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    files = data.get("files") or []
    if files and not files[-1].get("quality"):
        return await c.answer("⚠️ আগে প্রথম ফাইলটির পার্ট-নম্বর সেট করুন!", show_alert=True)
    # 🆕 পেন্ডিং ব্যাচ-টাইমার বাতিল — পরে আর কোনো অপ্রয়োজনীয় সামারি-মেসেজ যাবে না
    if c.message: _cancel_batch_timer((c.message.chat.id, c.from_user.id))
    files = _sorted_upload_files(files)
    await state.update_data(files=files)
    quals = [f.get("quality") or "?" for f in files]
    await state.set_state(AdminStates.waiting_for_action)
    await _sess_save(c.from_user.id, "action_menu", await state.get_data())
    builder = InlineKeyboardBuilder()
    builder.button(text="📝 Log Only (No Broadcast)", callback_data="action_log_only")
    builder.button(text="🚀 New Movie (Broadcast & Log)", callback_data="action_new_bcast")
    builder.button(text="➕ Add File Only (No Broadcast)", callback_data="action_add_file")
    builder.adjust(1)
    await safe_edit(c,
        f"✅ মোট <b>{len(files)}টি</b> ফাইল যোগ হয়েছে: <b>{', '.join(quals)}</b>\n\n👇 এখন আপনি কি করতে চান তা নিচের যেকোনো একটি বাটনে ক্লিক করে নির্বাচন করুন:\n\n"
        "📝 <b>Log Only</b> → লগ চ্যানেলে পোস্ট হবে, ব্রডকাস্ট হবে না\n"
        "🚀 <b>Broadcast & Log</b> → লগ + সব ইউজারকে নোটিফিকেশন\n"
        "➕ <b>Add File Only</b> → শুধু ওয়েব অ্যাপে যুক্ত হবে, লগ/ব্রডকাস্ট কিছুই হবে না",
        reply_markup=builder.as_markup(), alert="🎯 এবার অ্যাকশন বাটন")

@dp.message(AdminStates.waiting_for_action)
async def fallback_action(m: types.Message):
    await m.answer("⚠️ আপলোড প্রায় শেষ — উপরের <b>অ্যাকশন-বাটন</b> (Log Only / Broadcast / Add File) ক্লিক করুন। বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

async def _menu_data_or_expire(c: types.CallbackQuery, state: FSMContext):
    """🛡️ রিস্টার্ট-হাইড্রেশন + সেশন-গার্ড (Movie Box-এর সেম সিস্টেম): FSM মরে গেলে Mongo-সেশন
    থেকে ডেটা ফিরিয়ে আনে; সেশনও না থাকলে None — আগের KeyError/স্পিনার-মৃত্যুর বদলে সুন্দর বার্তা।"""
    data = await state.get_data()
    if not data.get("title") and c.from_user.id in admin_cache:
        sess = await _sess_get(c.from_user.id)
        if sess and sess[0] == "action_menu":
            data = dict(sess[1])
            await state.set_state(AdminStates.waiting_for_action)
            await state.update_data(**data)
    if not data.get("title"):
        await state.clear()
        await _sess_delete(c.from_user.id)
        await safe_edit(c, "⚠️ <b>এই আপলোড-সেশনটি আর নেই!</b> (বট রিস্টার্ট হয়েছে বা প্রসেস বাতিল হয়েছে)\n\n📥 নতুন করে আপলোড শুরু করতে শুধু ফাইলটা আবার পাঠান।", alert="⚠️ সেশন মেয়াদ শেষ")
        return None
    return data

async def _insert_movie_files(data, selected_cats):
    """🆕 মাল্টি-কোয়ালিটি: যতগুলো ফাইল যোগ করা হয়েছে সব একই টাইটেলে আলাদা ডক হিসেবে জমে;
    প্রথম ফাইলের _id ফেরত দেয় (লগ/ব্রডকাস্টের Watch Now ডিপ-লিংকের জন্য)"""
    files = data.get("files") or [{"file_id": data.get("file_id"), "file_type": data.get("file_type"), "quality": data.get("quality") or "HD"}]
    movie_id = None
    for f in files:
        doc = {"title": data["title"], "quality": f.get("quality") or "HD", "photo_id": data.get("photo_id"),
               "file_id": f["file_id"], "file_type": f["file_type"], "categories": selected_cats or [],
               "clicks": 0, "created_at": datetime.datetime.utcnow()}
        mid = (await db.movies.insert_one(doc)).inserted_id
        if movie_id is None: movie_id = mid
    return movie_id

# 📝 লগ চ্যানেলের জন্য পোস্ট বানানোর হেল্পার — প্রাইমারি পোস্ট ফেল করলে বাটন ছাড়া প্লেইন টেক্সট
# পোস্ট অন্তত যায়; আসল ফলাফল (সফল/ব্যর্থ) রিটার্ন করে — আর কোনো ভুয়া "পোস্ট হয়েছে" নেই।
async def send_log_post(data, movie_id):
    quals = _post_quals(data)
    q_label = "Episodes" if _is_series_quals(quals) else ("Parts" if _is_part_quals(quals) else "Quality")
    if not LOG_CHANNEL_ID:
        return False, "লগ চ্যানেল সেট নেই (LOG_CHANNEL_ID)"
    try:
        log_kb = [
            [types.InlineKeyboardButton(text="🎬 Watch Now", url=f"https://t.me/{BOT_USER}?startapp={movie_id}")],
            [types.InlineKeyboardButton(text="📥 ডাউনলোড কিভাবে করবেন", url="https://t.me/SakibMovieBox/62")],
            [types.InlineKeyboardButton(text="📝 Request Movie", url="https://t.me/requestmoviebox")]
        ]
        log_markup = types.InlineKeyboardMarkup(inline_keyboard=log_kb)
        log_text = f"🎬 <b>New Movie Uploaded</b>\n\n🏷 Title: <b>{data['title']}</b>\n📺 {q_label}: <b>{', '.join(quals)}</b>\n\n👤 Uploaded by Admin"
        if data.get("photo_id"):
            await bot.send_photo(LOG_CHANNEL_ID, photo=data["photo_id"], caption=log_text, parse_mode="HTML", reply_markup=log_markup)
        else:
            await bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode="HTML", reply_markup=log_markup)
        return True, None
    except Exception as e:
        try:
            link_line = f"\n🔗 দেখুন: https://t.me/{BOT_USER}?startapp={movie_id}\n" if movie_id else ""
            plain = f"🎬 <b>New Movie Uploaded</b>\n\n🏷 Title: <b>{data['title']}</b>\n📺 {q_label}: <b>{', '.join(quals)}</b>{link_line}\n👤 Uploaded by Admin"
            await bot.send_message(LOG_CHANNEL_ID, plain, parse_mode="HTML")
            return True, f"পোস্ট বাটন ছাড়া গেছে (কারণ: {e})"
        except Exception as e2:
            return False, str(e2)

# 📝 শুধু লগ চ্যানেলে পোস্ট হবে (DB-তে মুভি যুক্ত হবে, কিন্তু কোনো ব্রডকাস্ট হবে না)
@dp.callback_query(F.data == "action_log_only")
async def action_log_only_cb(c: types.CallbackQuery, state: FSMContext):
    data = await _menu_data_or_expire(c, state)
    if not data: return
    await state.clear()
    await _sess_delete(c.from_user.id)   # 🛡️ সেশন শেষ — রিস্টার্ট-রিজিউমে ডাবল-ইনসার্ট হবে না
    movie_id = await _insert_movie_files(data, data.get("categories", []))
    ok, err = await send_log_post(data, str(movie_id))
    if ok:
        log_line = "📝 লগ চ্যানেলে পোস্ট হয়েছে।" + (f"\n⚠️ ছোট সমস্যা: {err}" if err else "")
    else:
        log_line = f"⚠️ <b>লগ পোস্ট ব্যর্থ হয়েছে!</b>\nকারণ: <code>{err}</code>"
    await safe_edit(c, f"✅ <b>{data['title']} [{', '.join(_post_quals(data))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n{log_line}\n❌ কোনো ব্রডকাস্ট পাঠানো হয়নি।", alert="📝 লগ পোস্ট হয়েছে!" if ok else "⚠️ লগ পোস্ট ব্যর্থ!")

# নতুন মুভি হিসেবে ব্রডকাস্ট করার ফাংশন (DB + লগ পোস্ট + সব ইউজারকে নোটিফিকেশন)
@dp.callback_query(F.data == "action_new_bcast")
async def action_new_broadcast(c: types.CallbackQuery, state: FSMContext):
    data = await _menu_data_or_expire(c, state)
    if not data: return
    await state.clear()
    await _sess_delete(c.from_user.id)   # 🛡️ সেশন শেষ — রিস্টার্ট-রিজিউমে ডাবল-ইনসার্ট হবে না
    movie_id = await _insert_movie_files(data, data.get("categories", []))
    ok, err = await send_log_post(data, str(movie_id))
    if ok:
        log_line = "📝 লগ চ্যানেলে পোস্ট হয়েছে।" + (f"\n⚠️ ছোট সমস্যা: {err}" if err else "")
    else:
        log_line = f"⚠️ <b>লগ পোস্ট ব্যর্থ হয়েছে!</b>\nকারণ: <code>{err}</code>"
    await safe_edit(c, f"🎉 <b>{data['title']} [{', '.join(_post_quals(data))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n{log_line}\n⏳ <b>ব্রডকাস্ট কিউতে যোগ করা হয়েছে...</b>\nআপনি চাইলে আরও মুভি আপলোড করতে পারেন, বট একটি একটি করে ইউজারদের কাছে মেসেজ পাঠাবে।", alert="🚀 ব্রডকাস্ট শুরু হচ্ছে...")
    await broadcast_queue.put({"data": data, "admin_id": c.from_user.id, "movie_id": str(movie_id)})

# শুধু ফাইল অ্যাড করার ফাংশন (কোনো ব্রডকাস্ট বা লগ হবে না)
@dp.callback_query(F.data == "action_add_file")
async def action_add_file_only(c: types.CallbackQuery, state: FSMContext):
    data = await _menu_data_or_expire(c, state)
    if not data: return
    await state.clear()
    await _sess_delete(c.from_user.id)   # 🛡️ সেশন শেষ — রিস্টার্ট-রিজিউমে ডাবল-ইনসার্ট হবে না
    await _insert_movie_files(data, data.get("categories", []))
    await safe_edit(c, f"✅ <b>{data['title']} [{', '.join(_post_quals(data))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n❌ কোনো ব্রডকাস্ট বা লগ পোস্ট করা হয়নি। ফাইলটি শুধুমাত্র ওয়েব অ্যাপে যুক্ত হয়েছে।", alert="✅ ফাইল অ্যাড হয়েছে!")


async def run_movie_broadcast(data, admin_id, movie_id=None):
    bcast_success = 0
    tg_cfg = await db.settings.find_one({"id": "tg_link"})
    tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"
    link_18 = "https://t.me/+W5V9-mn08jMyYTE1"
    web_app_url = APP_URL if APP_URL else "https://t.me/" 
    # ডিপ-লিংক: Watch Now এ ক্লিক করতেই সরাসরি এই মুভির ডাউনলোড পেজ খুলবে (হোম পেজে না)
    if movie_id and BOT_USER:
        watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", url=f"https://t.me/{BOT_USER}?startapp={movie_id}")]
    else:
        watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=web_app_url))]
    bcast_kb = [
        watch_btn, 
        [types.InlineKeyboardButton(text="📥 ডাউনলোড কিভাবে করবেন", url="https://t.me/SakibMovieBox/62")],
        [types.InlineKeyboardButton(text="🚀 Join Channel", url=tg_link)],
        [types.InlineKeyboardButton(text="🔴 18+ Channel", url=link_18)],
        [types.InlineKeyboardButton(text="📝 Request Movie", url="https://t.me/requestmoviebox")],
    ]
    # 🔥 স্পনসর্ড বাটন: ১৮+ অ্যাড লিংক থাকলে প্রতিটি নিউ-মুভি ব্রডকাস্টে যুক্ত হবে
    adl_cfg_b = await db.settings.find_one({"id": "adult_direct_links"})
    bcast_links = adl_cfg_b.get("links", []) if adl_cfg_b else []
    if bcast_links and APP_URL:
        sp_url = f"{APP_URL.rstrip('/')}/api/ad/go?u={urllib.parse.quote(secrets.choice(bcast_links))}&slot=bcast"
        bcast_kb.append([types.InlineKeyboardButton(text="🔥 Today's Special Offer", url=sp_url)])
    bcast_markup = types.InlineKeyboardMarkup(inline_keyboard=bcast_kb)
    # 🆕 মাল্টি-কোয়ালিটি: সব কোয়ালিটি/এপিসোড একসাথে দেখায় (পর্ব-ধাঁচ হলে 'Episodes' লেবেল)
    _quals_b = _post_quals(data)
    _qlabel_b = "Episodes" if _is_series_quals(_quals_b) else ("Parts" if _is_part_quals(_quals_b) else "Quality")
    bcast_text = f"🆕 <b>New Movie Alert!</b>\n\n🎬 <b>{data['title']}</b>\n📺 {_qlabel_b}: <b>{', '.join(_quals_b)}</b>\n\n👇 এখনই দেখুন!"
    
    now = datetime.datetime.utcnow()
    # ২৪ ঘণ্টা (১ দিন) পর ডিলিট হবে
    delete_at = now + datetime.timedelta(days=1) 
    
    # 🆗 পোস্টার ছাড়া আপলোড (/skip) হলে ছবির বদলে টেক্সট ব্রডকাস্ট যাবে — কোনো ইউজার বঞ্চিত হবে না
    async def _bcast_send(uid_target):
        if data.get("photo_id"):
            return await bot.send_photo(uid_target, photo=data["photo_id"], caption=bcast_text, reply_markup=bcast_markup, parse_mode="HTML")
        return await bot.send_message(uid_target, bcast_text, reply_markup=bcast_markup, parse_mode="HTML")

    async for u in db.users.find():
        try:
            sent_msg = await _bcast_send(u['user_id'])
            await db.auto_delete.insert_one({"chat_id": u['user_id'], "message_id": sent_msg.message_id, "delete_at": delete_at})
            bcast_success += 1
            await asyncio.sleep(0.05) # ১ লাখ ইউজারের জন্য স্পিড বাড়ানো হয়েছে
        except TelegramRetryAfter as e:
            # টেলিগ্রাম যদি বল কিছুক্ষন অপেক্ষা করতে, তাহলে অপেক্ষা করবে
            await asyncio.sleep(e.retry_after + 1)
            try:
                sent_msg = await _bcast_send(u['user_id'])
                await db.auto_delete.insert_one({"chat_id": u['user_id'], "message_id": sent_msg.message_id, "delete_at": delete_at})
                bcast_success += 1
            except: pass
        except: pass
        
    try:
        await bot.send_message(admin_id, f"✅ <b>{data['title']}</b> এর ব্রডকাস্ট শেষ!\n\nসফলভাবে পাঠানো হয়েছে: <b>{bcast_success}</b> জনকে।\n⏳ নোটিফিকেশনগুলো <b>২৪ ঘণ্টা</b> পর অটো-ডিলিট হবে।", parse_mode="HTML")
    except: pass

@dp.message(Command("cast"))
async def broadcast_prep(m: types.Message, state: FSMContext):
    if m.from_user.id not in admin_cache: return
    await state.set_state(AdminStates.waiting_for_bcast)
    await m.answer("📢 ব্রডকাস্ট মেসেজ পাঠান। (ভিডিও/ছবি/টেক্সট যেটা পাঠাবেন সেটাই হুবহু সবার কাছে যাবে, কোনো বাটন যুক্ত হবে না)\n\n⚠️ বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_bcast)
async def execute_broadcast(m: types.Message, state: FSMContext):
    if m.text and m.text.startswith("/"):
        await state.clear()
        await m.answer("⚠️ ব্রডকাস্ট বাতিল হয়েছে।", parse_mode="HTML")
        return
    if m.reply_to_message:
        await state.clear()
        await m.answer("⚠️ ব্রডকাস্ট বাতিল করা হয়েছে কারণ আপনি রিপ্লাই করেছেন!", parse_mode="HTML")
        return
    await state.clear()
    prog_msg = await m.answer("⏳ <b>Broadcast started in background...</b>", parse_mode="HTML")
    
    asyncio.create_task(run_manual_broadcast(m, prog_msg, m.from_user.id))

async def run_manual_broadcast(m, prog_msg, admin_id):
    total_users = await db.users.count_documents({})
    success = 0
    blocked = 0
    async for u in db.users.find():
        try: 
            await m.copy_to(chat_id=u['user_id'])
            success += 1
            await asyncio.sleep(0.05)
        except: 
            blocked += 1
            
    stats_text = f"✅ <b>Broadcast Complete!</b>\n\n👥 Total Users: <b>{total_users}</b>\n✅ Successful: <b>{success}</b>\n🚫 Blocked Users: <b>{blocked}</b>"
    try:
        await prog_msg.edit_text(stats_text, parse_mode="HTML")
    except:
        try: await bot.send_message(admin_id, stats_text, parse_mode="HTML")
        except: pass

@dp.callback_query(F.data.startswith("trx_"))
async def handle_trx_approval(c: types.CallbackQuery):
    if c.from_user.id not in admin_cache: return
    action = c.data.split("_")[1]; pay_id = c.data.split("_")[2]
    payment = await db.payments.find_one({"_id": ObjectId(pay_id)})
    if not payment or payment["status"] != "pending": return await c.answer("⚠️ প্রসেস করা হয়েছে!", show_alert=True)
    user_id = payment["user_id"]; days = payment["days"]
    if action == "approve":
        now = datetime.datetime.utcnow(); user = await db.users.find_one({"user_id": user_id})
        current_vip = user.get("vip_until", now) if user else now
        if current_vip < now: current_vip = now
        await db.users.update_one({"user_id": user_id}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=days)}})
        await db.payments.update_one({"_id": ObjectId(pay_id)}, {"$set": {"status": "approved"}})
        await c.message.edit_text(c.message.text + "\n\n✅ <b>অ্যাপ্রুভ!</b>", parse_mode="HTML")
    else:
        await db.payments.update_one({"_id": ObjectId(pay_id)}, {"$set": {"status": "rejected"}})
        await c.message.edit_text(c.message.text + "\n\n❌ <b>রিজেক্ট!</b>", parse_mode="HTML")

# ==========================================
# 8. Web Admin Panel API & UI
# ==========================================
@app.get("/panel", response_class=HTMLResponse)
@app.get("/admin_panel", response_class=HTMLResponse)
async def admin_panel_ui(request: Request, auth: bool = Depends(verify_admin)):
    html_code = r'''
    <!DOCTYPE html>
    <html lang="bn">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>BD Viral Box — Admin Panel v2</title>
        <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
        <style>
            :root { --bg:#0B0F1F; --card:#151B33; --card2:#10142A; --line:#232B4A; --txt:#C9D2F5; --mut:#8494b5;
                    --acc:#00E5A0; --acc2:#7C6CFF; --ok:#10b981; --warn:#f59e0b; --bad:#ef4444; --sky:#38bdf8; }
            * { margin:0; padding:0; box-sizing:border-box; }
            body { font-family:'Segoe UI',Tahoma,sans-serif; background:var(--bg); color:var(--txt); min-height:100vh; }
            .topbar { position:sticky; top:0; z-index:100; background:rgba(11,15,31,.92); backdrop-filter:blur(10px);
                      border-bottom:1px solid var(--line); padding:14px 20px; display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; }
            .brand { font-size:20px; font-weight:900; background:linear-gradient(90deg,#00E5A0,#7C6CFF); -webkit-background-clip:text; -webkit-text-fill-color:transparent; display:flex; align-items:center; gap:8px; }
            .brand small { font-size:11px; color:var(--mut); -webkit-text-fill-color:var(--mut); font-weight:600; }
            .tabs { display:flex; gap:6px; flex-wrap:wrap; }
            .tab-btn { border:1px solid var(--line); background:var(--card); color:var(--mut); padding:9px 16px; border-radius:10px;
                       cursor:pointer; font-weight:700; font-size:13px; transition:.2s; }
            .tab-btn:hover { color:#fff; border-color:#33456e; }
            .tab-btn.active { background:linear-gradient(90deg,#00E5A0,#7C6CFF); color:#04121B; border-color:transparent; box-shadow:0 4px 14px rgba(0,229,160,.35); }
            main { max-width:1180px; margin:0 auto; padding:22px 16px 60px; }
            .sec { display:none; } .sec.active { display:block; animation:fadeIn .25s ease; }
            @keyframes fadeIn { from{opacity:0; transform:translateY(6px);} to{opacity:1; transform:none;} }
            h2.sec-title { font-size:17px; font-weight:800; color:#fff; margin:4px 0 14px; display:flex; align-items:center; gap:8px; }
            h2.sec-title i { color:var(--acc); }
            .grid { display:grid; gap:14px; }
            .g5 { grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); }
            .g3 { grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); }
            .g2 { grid-template-columns:repeat(auto-fit,minmax(300px,1fr)); }
            .card { background:var(--card); border:1px solid var(--line); border-radius:16px; padding:18px; }
            .card h3 { font-size:12px; color:var(--mut); text-transform:uppercase; letter-spacing:1px; margin-bottom:10px; display:flex; align-items:center; gap:8px; }
            .card .big { font-size:30px; font-weight:900; color:#fff; }
            .card .sub { font-size:12px; color:var(--mut); margin-top:6px; }
            .ic { width:34px; height:34px; border-radius:10px; display:flex; align-items:center; justify-content:center; font-size:15px; }
            .ic.blue { background:rgba(56,189,248,.15); color:var(--sky); } .ic.green { background:rgba(16,185,129,.15); color:var(--ok); }
            .ic.orange { background:rgba(245,158,11,.15); color:var(--warn); } .ic.red { background:rgba(239,68,68,.15); color:var(--bad); }
            .ic.pink { background:rgba(255,93,122,.15); color:#ff5d7a; }
            .stat-top { display:flex; align-items:center; justify-content:space-between; margin-bottom:8px; }
            /* Funnel */
            .funnel { display:flex; align-items:stretch; gap:10px; flex-wrap:wrap; }
            .f-step { flex:1; min-width:150px; background:var(--card2); border:1px solid var(--line); border-radius:14px; padding:14px; text-align:center; position:relative; }
            .f-step .num { font-size:26px; font-weight:900; color:#fff; }
            .f-step .lbl { font-size:12px; color:var(--mut); margin-top:4px; }
            .f-arrow { align-self:center; color:var(--mut); font-size:18px; }
            .f-bar { height:8px; border-radius:6px; background:#0e1729; overflow:hidden; margin-top:8px; }
            .f-bar > div { height:100%; border-radius:6px; background:linear-gradient(90deg,#00E5A0,#7C6CFF); transition:width .5s; }
            /* Tables */
            .tbl-wrap { background:var(--card); border:1px solid var(--line); border-radius:16px; overflow:auto; }
            table { width:100%; border-collapse:collapse; min-width:620px; }
            th { text-align:left; padding:13px 15px; font-size:11px; color:var(--mut); text-transform:uppercase; letter-spacing:1px; border-bottom:1px solid var(--line); }
            td { padding:12px 15px; font-size:13px; border-bottom:1px solid rgba(36,50,82,.5); color:var(--txt); }
            tr:last-child td { border-bottom:none; } tr:hover td { background:rgba(255,255,255,.02); }
            .badge { display:inline-block; padding:3px 10px; border-radius:20px; font-size:11px; font-weight:700; }
            .b-blue { background:rgba(56,189,248,.15); color:var(--sky); } .b-pink { background:rgba(255,93,122,.15); color:#ff5d7a; }
            .b-green { background:rgba(16,185,129,.15); color:var(--ok); } .b-red { background:rgba(239,68,68,.15); color:var(--bad); }
            .link-cell { max-width:280px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--sky); font-size:12px; }
            .tail-badge { display:inline-block; background:var(--card2); border:1px solid var(--line); border-radius:6px; padding:1px 6px; font-size:10px; color:var(--acc2); font-family:Consolas,monospace; margin-left:6px; }
            /* 🏷️ সিরিজ ট্যাগ (নতুন ফিচার): এডিট মোডালের সিলেক্টর + মুভি টেবিলের ব্যাজ */
            .tag-selector { display:flex; gap:8px; flex-wrap:wrap; }
            .tag-opt { border:1px solid var(--line); background:#0e1729; color:var(--txt); padding:9px 16px; border-radius:10px; cursor:pointer; font-weight:700; font-size:13px; transition:.2s; }
            .tag-opt:hover { border-color:#33456e; }
            .tag-opt.selected-off { background:rgba(132,148,181,.15); color:#fff; border-color:var(--mut); }
            .tag-opt.selected-new { background:#10b981; color:#fff; border-color:#10b981; box-shadow:0 0 10px rgba(16,185,129,.4); }
            .tag-opt.selected-end { background:#f59e0b; color:#1e293b; border-color:#f59e0b; box-shadow:0 0 10px rgba(245,158,11,.4); }
            .table-tag { padding:2px 8px; border-radius:10px; font-size:10.5px; font-weight:800; margin-left:6px; display:inline-block; }
            .table-tag.new { background:rgba(16,185,129,.2); color:#34d399; }
            .table-tag.end { background:rgba(245,158,11,.2); color:#fbbf24; }
            /* Forms */
            .row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
            input[type=text], input[type=number], select {
                background:#0e1729; border:1px solid var(--line); color:#fff; padding:10px 13px; border-radius:10px; font-size:13px; outline:none; }
            input:focus, select:focus { border-color:var(--acc); }
            .btn { border:none; cursor:pointer; font-weight:800; font-size:13px; padding:10px 16px; border-radius:10px; transition:.2s; color:#fff; }
            .btn-grad { background:linear-gradient(135deg,#7C6CFF,#5A3FE0); box-shadow:0 4px 14px rgba(124,108,255,.3); }
            .btn-grad:hover { transform:translateY(-1px); }
            .btn-ghost { background:var(--card2); border:1px solid var(--line); color:var(--txt); }
            .btn-ghost:hover { border-color:#33456e; }
            .btn-mini { padding:6px 11px; font-size:12px; border-radius:8px; }
            .btn-del { background:rgba(239,68,68,.15); color:var(--bad); border:1px solid rgba(239,68,68,.3); }
            .btn-del:hover { background:var(--bad); color:#fff; }
            /* Link pool items */
            .pool-item { display:flex; align-items:center; justify-content:space-between; gap:10px; background:var(--card2);
                         border:1px solid var(--line); border-radius:12px; padding:10px 12px; margin-bottom:8px; }
            .pool-item .url { font-size:12px; color:var(--sky); word-break:break-all; }
            .pool-item .meta { font-size:11px; color:var(--mut); margin-top:3px; }
            .empty { text-align:center; padding:26px; color:var(--mut); font-size:13px; }
            /* Toggle switch */
            .switch { position:relative; display:inline-block; width:52px; height:28px; }
            .switch input { opacity:0; width:0; height:0; }
            .slider { position:absolute; cursor:pointer; inset:0; background:#243252; border-radius:28px; transition:.3s; }
            .slider:before { content:""; position:absolute; height:20px; width:20px; left:4px; top:4px; background:#8494b5; border-radius:50%; transition:.3s; }
            .switch input:checked + .slider { background:linear-gradient(90deg,#00E5A0,#7C6CFF); }
            .switch input:checked + .slider:before { transform:translateX(24px); background:#fff; }
            /* Range slider */
            input[type=range] { width:100%; accent-color:#7C6CFF; }
            .range-val { font-size:26px; font-weight:900; color:#fff; min-width:70px; text-align:center; background:var(--card2); border:1px solid var(--line); border-radius:12px; padding:6px 10px; }
            .note { font-size:12px; color:var(--mut); background:var(--card2); border:1px solid var(--line); border-radius:12px; padding:12px 14px; margin-top:12px; line-height:1.7; }
            .toast { position:fixed; bottom:20px; left:50%; transform:translateX(-50%) translateY(80px); background:#1a2540; color:#fff;
                     border:1px solid var(--line); padding:12px 20px; border-radius:12px; font-size:13px; font-weight:700; opacity:0; transition:.3s; z-index:999; box-shadow:0 8px 24px rgba(0,0,0,.4); }
            .toast.show { transform:translateX(-50%) translateY(0); opacity:1; }
            .toast.ok { border-color:rgba(16,185,129,.5); } .toast.err { border-color:rgba(239,68,68,.5); }
            @media (max-width:640px) { .tab-btn { padding:8px 12px; font-size:12px; } .card .big { font-size:24px; } }
        </style>
    </head>
    <body>
        <div class="topbar">
            <div class="brand"><i class="fa-solid fa-fire-flame-curved"></i> BD Viral Box <small>ADMIN v2</small></div>
            <div class="tabs">
                <button class="tab-btn active" data-tab="overview" onclick="showTab('overview', this)"><i class="fa-solid fa-chart-pie"></i> ওভারভিউ</button>
                <button class="tab-btn" data-tab="ads" onclick="showTab('ads', this)"><i class="fa-solid fa-bullhorn"></i> অ্যাডস ম্যানেজার</button>
                <button class="tab-btn" data-tab="gate" onclick="showTab('gate', this)"><i class="fa-solid fa-shield-halved"></i> গেট সেটিংস</button>
                <button class="tab-btn" data-tab="scriptads" onclick="showTab('scriptads', this)"><i class="fa-solid fa-tv"></i> স্ক্রিপ্ট অ্যাড</button>
                <button class="tab-btn" data-tab="movies" onclick="showTab('movies', this)"><i class="fa-solid fa-film"></i> মুভি</button>
            </div>
        </div>
        <main>
            <!-- ═══════════════ 📊 OVERVIEW ═══════════════ -->
            <section id="sec-overview" class="sec active">
                <h2 class="sec-title"><i class="fa-solid fa-chart-pie"></i> লাইভ ওভারভিউ</h2>
                <div class="grid g5" style="margin-bottom:16px;">
                    <div class="card"><div class="stat-top"><h3>Total Users</h3><span class="ic blue"><i class="fa-solid fa-users"></i></span></div><div class="big" id="totalUsers">0</div></div>
                    <div class="card"><div class="stat-top"><h3>আজকের নতুন</h3><span class="ic green"><i class="fa-solid fa-user-plus"></i></span></div><div class="big" id="todayUsers">0</div></div>
                    <div class="card"><div class="stat-top"><h3>Total Views</h3><span class="ic orange"><i class="fa-solid fa-eye"></i></span></div><div class="big" id="totalClicks">0</div></div>
                    <div class="card"><div class="stat-top"><h3>আজকের Views</h3><span class="ic red"><i class="fa-solid fa-chart-line"></i></span></div><div class="big" id="todayClicks">0</div></div>
                    <div class="card"><div class="stat-top"><h3>লাইভ (১ মিনিট)</h3><span class="ic green"><i class="fa-solid fa-signal"></i></span></div><div class="big" id="activeUsers">0</div></div>
                </div>

                <h2 class="sec-title"><i class="fa-solid fa-filter"></i> অ্যাড গেট ফানেল — শেষ ৭ দিন (শুধু এই বটের কাউন্ট)</h2>
                <div class="card" style="margin-bottom:16px;">
                    <div class="funnel">
                        <div class="f-step"><div class="num" id="fStarts">0</div><div class="lbl">🎯 গেট খুলেছে (অ্যাড লিংক গেছে)</div><div class="f-bar"><div id="fStartsBar" style="width:100%"></div></div></div>
                        <div class="f-arrow"><i class="fa-solid fa-angles-right"></i></div>
                        <div class="f-step"><div class="num" id="fVerified">0</div><div class="lbl">✅ পুরো সময় দেখে ভেরিফাই</div><div class="f-bar"><div id="fVerifiedBar" style="width:0%"></div></div></div>
                        <div class="f-arrow"><i class="fa-solid fa-angles-right"></i></div>
                        <div class="f-step"><div class="num" id="fDelivered">0</div><div class="lbl">📥 ফাইল ডেলিভারি</div><div class="f-bar"><div id="fDeliveredBar" style="width:0%"></div></div></div>
                    </div>
                    <div class="row" style="margin-top:14px; gap:20px; flex-wrap:wrap;">
                        <span class="badge b-green" id="fComplete">কমপ্লিট: 0%</span>
                        <span class="badge b-red" id="fSuspect">সন্দেহজনক (বিকন ছাড়া): 0</span>
                        <span class="badge b-blue" id="fUnique">ইউনিক ইউজার (৭ দিন): 0</span>
                    </div>
                    <div class="note">💡 <b>কীভাবে পড়বেন:</b> এখানে শুধু <b>এই বটের</b> গেট-কাউন্ট দেখানো হয় (অ্যাপ/অন্য-জায়গার কাউন্ট মেশে না)। "গেট খুলেছে" = অ্যাড লিংক ওপেন হয়েছে (এটাই আপনার ইম্প্রেশনের সুযোগ)। "ভেরিফাই" = পুরো সময় অ্যাড পেজে ছিল (রিয়েল ইম্প্রেশন)। খুলেছে অনেক কিন্তু ভেরিফাই কম = ইউজার আগেই ফিরে আসছে (লিংক লোড ধীর বা কনটেন্ট দুর্বল)। খুলেছেই কম = গেটে পৌঁছানোর আগেই ইউজার ঝেড়ে যাচ্ছে। <b>🧹 ডাটা ৭ দিনের — প্রতি ৭ দিনে নিজে নিজে মুছে ফ্রেশ শুরু হয়।</b></div>
                </div>

                <h2 class="sec-title"><i class="fa-solid fa-link"></i> লিংক পারফরম্যান্স (শেষ ৭ দিন)</h2>
                <div class="tbl-wrap"><table><thead><tr><th>লিংক</th><th>টাইপ</th><th>খোলা হয়েছে</th><th>ভেরিফাই</th><th>রেট</th></tr></thead>
                <tbody id="linkTable"><tr><td colspan="5" class="empty">লোড হচ্ছে...</td></tr></tbody></table></div>
            </section>

            <!-- ═══════════════ 📢 ADS MANAGER (🔞 ১৮+ অনলি — নরমাল পুল এই বটে নেই) ═══════════════ -->
            <section id="sec-ads" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-bullhorn"></i> অ্যাডস ম্যানেজার — 🔞 অ্যাডাল্ট পুল অনলি, প্যানেল থেকেই ফুল কন্ট্রোল</h2>
                <div class="grid g2">
                    <div class="card">
                        <h3><i class="fa-solid fa-fire" style="color:#ff5d7a"></i> অ্যাডাল্ট ডাইরেক্ট লিংক পুল (<span id="adultCount">0</span>)</h3>
                        <div class="row" style="margin-bottom:12px;">
                            <input type="text" id="adultUrl" placeholder="https://... (Adsterra/Monetag direct link)" style="flex:1; min-width:180px;">
                            <button class="btn btn-grad" onclick="addLink()"><i class="fa-solid fa-plus"></i> যোগ</button>
                        </div>
                        <div id="adultPool"><div class="empty">লোড হচ্ছে...</div></div>
                        <div class="note">🔞 এই বট ১৮+ অনলি — সব গেট/স্পনসর অ্যাড এই পুল থেকেই আসে। লিংক যোগ/বাদ করলে সাথে সাথে সব ইউজারের জন্য চালু হয়।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-rectangle-ad" style="color:var(--warn)"></i> ব্যানার অ্যাড</h3>
                        <div class="row" style="justify-content:space-between;">
                            <div><b style="font-size:14px;">সব ব্যানার (হোম/ডিটেইল/সাকসেস)</b><div class="sub">মিনি অ্যাপের ব্যানার জোন</div></div>
                            <label class="switch"><input type="checkbox" id="bannersToggle" onchange="saveBanners(this.checked)"><span class="slider"></span></label>
                        </div>
                        <div class="note" style="margin-top:14px;">⚠️ টেলিগ্রামের ইন-অ্যাপ ব্রাউজারে ব্যানার প্রায়ই ব্লক হয় — অনেক সময় লোডই হয় না (ডেড রিকোয়েস্ট → CPM পড়ে যায়)। ব্যানারের বদলে গেটের ডাইরেক্ট লিংকই আসল ইনকাম। <b>সাজেস্টেড: OFF</b> রেখে ২-৩ দিন ফানেল দেখুন — কমপ্লিট রেট বাড়লে প্যানেল থেকেই ফিরে ON করতে পারবেন।</div>
                    </div>
                </div>
            </section>

            <!-- ═══════════════ 🛡️ GATE SETTINGS ═══════════════ -->
            <section id="sec-gate" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-shield-halved"></i> গেট সেটিংস — Movie Box BD-এর সেম সার্ভার-সাইড সিস্টেম</h2>
                <div class="grid g2">
                    <div class="card">
                        <h3><i class="fa-solid fa-hourglass-half" style="color:var(--sky)"></i> ডাউনলোড গেট টাইম</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="adWaitRange" min="5" max="60" step="1" value="10" oninput="document.getElementById('adWaitVal').innerText=this.value+'s'">
                            <div class="range-val" id="adWaitVal">10s</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">ডাউনলোড গেটে (বিজ্ঞাপন খুলুন → ফাইল ডেলিভারি) ইউজার কত সেকেন্ড অ্যাড পেজে থাকবে (৫–৬০ সেকেন্ড, ডিফল্ট ১০)। সার্ভার নিজেই টাইম যাচাই করে — PC/DevTools দিয়ে ফাঁকি অসম্ভব।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-clapperboard" style="color:var(--warn)"></i> Watch Now গেট টাইম</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="watchWaitRange" min="5" max="60" step="1" value="5" oninput="document.getElementById('watchWaitVal').innerText=this.value+'s'">
                            <div class="range-val" id="watchWaitVal">5s</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">ব্রডকাস্ট/লগ-চ্যানেল পোস্ট/শেয়ার লিংকের <b>Watch Now</b> গেটে (ফাইলটি প্রস্তুত! → Watch Now) কত সেকেন্ড থাকতে হবে (৫–৬০)। ডিফল্ট ৫ সেকেন্ড — ডাউনলোড গেটের থেকে সম্পূর্ণ আলাদা, যেটাকে ইচ্ছা মতো ৫→১০ করা যাবে।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-layer-group" style="color:var(--ok)"></i> অ্যাড রাউন্ড (প্রতি ফাইলে)</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="adCountRange" min="1" max="5" step="1" value="1" oninput="document.getElementById('adCountVal').innerText=this.value+'টি'">
                            <div class="range-val" id="adCountVal">1টি</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">একটা ফাইল পেতে কতটা অ্যাড দেখতে হবে (১–৫)। প্রতিটি রাউন্ডে fresh র‍্যান্ডম লিংক (একই লিংক পরপর দুইবার যায় না)।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-mobile-screen-button" style="color:var(--acc)"></i> অ্যাড খোলার ধরন (ইন-অ্যাপ বনাম ডিফল্ট)</h3>
                        <div class="row" style="margin-top:10px; justify-content:space-between; align-items:center;">
                            <label id="openModeLabel" style="font-size:13.5px; font-weight:800; color:#fff;">📱 ইন-অ্যাপে চলবে</label>
                            <label class="switch"><input type="checkbox" id="openModeToggle" onchange="saveOpenMode(this.checked)"><span class="slider"></span></label>
                        </div>
                        <div class="sub" style="margin-top:8px;">🧭 <b>ON (ইন-অ্যাপ)</b> = "বিজ্ঞাপন খুলুন" চাপলে অ্যাড মিনি-অ্যাপের ভিতরেই খুলবে (টপ-বারে Ad ব্যাজ + BD Viral Bot + কাউন্টডাউন — Movie Box-এর সেম সিস্টেম)। <b>OFF (ডিফল্ট)</b> = অ্যাড ইউজারের ডিফল্ট ব্রাউজারে খুলবে (পুরনো ফ্লো — অ্যাপে ফিরে এলেই অটো-ডেলিভারি)। iPhone/Mac/পিসি-তে ইন-অ্যাপ মোডেও অটো ডিফল্ট-ব্রাউজার ফলব্যাক থাকবে (সেখানে iframe ব্লক হয়)। টগলের সাথে সাথেই সব ইউজারে চালু।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-clock-rotate-left" style="color:var(--warn)"></i> 🔒 আনলক টাইমার (আবার লক হবে)</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="unlockHoursRange" min="0.25" max="168" step="0.25" value="24" oninput="document.getElementById('unlockHoursVal').innerText=fmtUnlockHours(this.value)">
                            <div class="range-val" id="unlockHoursVal">২৪ ঘণ্টা</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">ইউজার ভিডিও আনলক করলে পেজে <b>কাউন্টডাউন টাইমার</b> দেখাবে (নিচে ছোট করে লেখা: "এই সময় শেষ হলে ভিডিওটি আবার লক হয়ে যাবে") — এই সময় শেষ হলে ভিডিওটি আপনি-আপনি <b>আবার লক</b> হয়ে যাবে 🔒। ০.২৫ = ১৫ মিনিট (Gopon Ghor-এর মতো), ১ = ১ ঘণ্টা, ২৪ = ১ দিন, ১৬৮ = ৭ দিন। /setunlockhours কমান্ডেও বদলানো যায়।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-fire" style="color:var(--acc)"></i> 🔥 সাজেশন সংখ্যা (আরো ভিডিও)</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="suggestCountRange" min="10" max="100" step="5" value="60" oninput="document.getElementById('suggestCountVal').innerText=this.value+'টি'">
                            <div class="range-val" id="suggestCountVal">60টি</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">প্রতি মুভির পেজের নিচে "🔥 আরো ভিডিও দেখুন" সেকশনে কতগুলো ভিডিও দেখানো হবে (১০–১০০)। ইউজার যত ভিডিও খুলবে তত অ্যাড-ইম্প্রেশন — ইনকাম বাড়ার মূল হাতিয়ার। /setsuggestcount কমান্ডেও বদলানো যায়।</div>
                    </div>
                </div>
                <div class="row" style="margin-top:16px;">
                    <button class="btn btn-grad" onclick="saveGate()"><i class="fa-solid fa-floppy-disk"></i> সেটিংস সেভ করুন</button>
                    <span class="sub" style="font-size:12px; color:var(--mut);">বট কমান্ড /setadwait, /setwatchwait, /setadcount, /setunlockhours, /setsuggestcount-এর সাথে সিঙ্ক করা — যেকোনো জায়গা থেকে বদলান</span>
                </div>
                <!-- 🎬 সিরিজ পেজিনেশন (নতুন ফিচার): ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড — অ্যাডমিন সেট করবেন -->
                <div class="row" style="margin-top:16px; align-items:center; gap:10px; flex-wrap:wrap;">
                    <label style="font-size:13px; font-weight:700;">🎬 সিরিজ পেজিনেশন — পপ-আপে প্রতি পেজে এপিসোড:</label>
                    <input type="number" id="seriesPerPageInput" min="1" max="50" value="10" style="width:80px; padding:8px 10px; border-radius:8px; border:1px solid var(--line); background:#0e1729; color:#fff; font-weight:700; text-align:center;">
                    <button class="btn btn-grad" onclick="saveSeriesPerPage()" style="padding:8px 14px;"><i class="fa-solid fa-floppy-disk"></i> সেভ</button>
                    <span class="sub" style="font-size:12px; color:var(--mut);">১–৫০ (ডিফল্ট ১০)। বট কমান্ড /setseriespage-এর সাথে সিঙ্ক করা। ইউজাররা চিপ/তীর দিয়ে পেজ সুইচ করবে, ⇅ Latest/Oldest দিয়ে ক্রম বদলাবে।</span>
                </div>
                <div class="note">🛡️ <b>সিস্টেমটা যেভাবে চলে (Movie Box BD-এর মতো):</b> প্রতিটি ডাউনলোড ক্লিকে fresh গেট → সার্ভার র‍্যান্ডম লিংক দেয় → ইউজার অ্যাড পেজে থাকার সময় সার্ভারে জমা হয় (visibility + blur-বিকন, PC-তেও কাজ করে) → ফিরে এসে সার্ভার যাচাই করে → ভেরিফাইড গেট ছাড়া /api/send ফাইল দেয় না। গেটে কোনো টাইম-লিমিট নেই — যখন ভেরিফাই করবে তখনই। সময়ের আগে ফিরলে "আবার চেষ্টা করুন" মেসেজ। VIP ইউজার গেট-ফ্রি। আনলক ১৫ মিনিট valid — একবার ডেলিভারির পর গেট খরচ হয়ে যায় (রিপ্লে বন্ধ)।</div>
            </section>

            <!-- ═══════════════ 📺 স্ক্রিপ্ট অ্যাড (মিনি-অ্যাপ অ্যাড নেটওয়ার্ক — Monetag/TAds) ═══════════════ -->
            <section id="sec-scriptads" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-tv"></i> স্ক্রিপ্ট অ্যাড — মিনি অ্যাপের ভিতরের অ্যাড লেয়ার</h2>
                <!-- 🎯 TADS Placement ID (movieboxx-বটের সেম কার্ড — মালিকের হুকুম: "আইডি ছাড়া তো হবে না") -->
                <div class="card" style="border-color:rgba(56,189,248,.45);">
                    <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
                        <div style="flex:1; min-width:200px;">
                            <b style="font-size:14px; color:#fff;">🎯 TADS Placement ID (উইজেট আইডি)</b>
                            <div class="sub">TADS ক্যাবিনেট → Monetization → Widgets থেকে পাওয়া উইজেট-আইডি (যেমন: BD Viral Box Rewarded → <b>14017</b>) এখানে বসিয়ে <b>সেভ</b> চাপুন। <b>এই আইডিই স্বাধীন ট্রিগার</b> — নিচের লিস্টে কোনো স্ক্রিপ্ট না থাকলেও TAds অ্যাড চলবে এবং সবার আগে (প্রথম প্রায়োরিটিতে) চলবে (movieboxx-ফ্লো)। <b>আইডি ছাড়া TADS-অ্যাড চলে না</b>; সেভ চাপলে নিচের স্ক্রিপ্ট-লিস্ট অক্ষত থাকে (আগের ওয়াইপ-বাগ ফিক্সড)। কোনো পেস্ট-করা স্ক্রিপ্টে নিজস্ব data-widget থাকলে সেটা ফলব্যাক হিসেবে চলবে।</div>
                        </div>
                        <input id="tadsPlacementInp" placeholder="যেমন: 14017" style="width:110px; padding:10px 12px; text-align:center; border-radius:10px; border:1px solid var(--line); background:#0e1729; color:#fff; font-weight:800; font-size:13px;">
                        <button class="btn btn-grad" onclick="saveTadsPlacement()"><i class="fa-solid fa-floppy-disk"></i> সেভ</button>
                    </div>
                </div>
                <!-- 🩺 অ্যাড ডায়াগনস্টিক (movieboxx-ফ্লো): কোনো অ্যাড না চললে কারণ এখানেই দেখা যাবে -->
                <div class="card">
                    <h3><i class="fa-solid fa-stethoscope" style="color:#f59e0b"></i> অ্যাড ডায়াগনস্টিক (আজ + গতকাল) <button class="btn" style="padding:5px 12px;" onclick="fetchNetDiag()"><i class="fa-solid fa-rotate"></i></button></h3>
                    <div id="netDiagBox" class="sub">লোড হচ্ছে…</div>
                    <div class="sub" style="margin-top:8px;">💡 মিনি-অ্যাপের প্রতিটা অ্যাড-রাউন্ডের সফলতা/ফেল-কারণ এখানে জমে। মোবাইলে অ্যাপ খুলে একবার ডাউনলোড-ফ্লো চালিয়ে এখানে ↻ চাপুন — কারণটা ধরা পড়ে যাবে: <b>net_pool_empty</b> = চালু ট্রিগার-যোগ্য স্ক্রিপ্টই নেই, <b>tads_not_found</b> = TADS-এ এখন fill নেই, <b>tads_sdk_missing</b> = widget.js লোড হয়নি, <b>tads_no_placement</b> = Placement ID বসানো হয়নি।</div>
                </div>
                <div class="card">
                    <h3><i class="fa-solid fa-rotate" style="color:var(--ok)"></i> যেভাবে কাজ করে</h3>
                    <div class="sub">ডাউনলোড গেটের <b>ডাইরেক্ট-লিংক অ্যাড থেকে ইউজার অ্যাপে ফিরে এলেই</b> নিচের লিস্টের চালু স্ক্রিপ্টগুলোর মধ্যে থেকে <b>র‍্যান্ডম রোটেশনে একটা</b> মিনি-অ্যাপের ভিতরে ফুলস্ক্রিন লেয়ারে চলবে। পরপর দুইবার একই নেটওয়ার্ক আসে না — একবার Monetag, পরেরবার TAds এভাবে ঘুরে ঘুরে। ইউজার অ্যাডটা দেখে <b>✕ (ক্রস) চেপে বন্ধ করলেই</b> পরের ধাপের অ্যাড (অ্যাড রাউন্ড ১-এর বেশি হলে) বা সরাসরি ফাইল ডেলিভারি। নতুন নেটওয়ার্ক যোগ করতে ওদের দেওয়া <b>&lt;script&gt; ট্যাগটা হুবহু পেস্ট</b> করে নাম দিয়ে সেভ করুন — সাথে সাথেই রোটেশনে ঢুকে যাবে।</div>
                    <div id="scriptAdsList" style="margin-top:12px; display:flex; flex-direction:column; gap:10px;"></div>
                    <div style="margin-top:14px; border-top:1px dashed var(--line); padding-top:14px;">
                        <div class="row" style="gap:8px; flex-wrap:wrap; align-items:center;">
                            <input id="scriptAdName" placeholder="নাম (যেমন: Monetag)" style="flex:0 0 170px; padding:10px 12px; border-radius:10px; border:1px solid var(--line); background:#0e1729; color:#fff; font-weight:700; font-size:13px;">
                            <input id="scriptAdCode" placeholder="&lt;script src='…'&gt;&lt;/script&gt; — পুরো ট্যাগ পেস্ট করুন" style="flex:1; min-width:230px; padding:10px 12px; border-radius:10px; border:1px solid var(--line); background:#0e1729; color:#fff; font-weight:600; font-size:12px;">
                            <button class="btn btn-grad" onclick="addScriptAd()"><i class="fa-solid fa-plus"></i> যোগ করুন</button>
                        </div>
                        <div class="sub" style="margin-top:8px;">⚠️ স্ক্রিপ্ট কোডে <b>&lt;/script&gt;</b> পর্যন্ত পুরোটা পেস্ট হয়েছে কিনা দেখে নিন। সর্বোচ্চ ২০টা রাখা যায় — টগল OFF করলে রোটেশন থেকে সাময়িক বাদ, 🗑️ দিলে চিরতরে মুছে যাবে। বদলানো মাত্রই সব ইউজারের অ্যাপে খারিজ/চালু হয়ে যায় (রিস্টার্ট লাগে না)। 💡 <b>কাজ কড়া করে দেখবে যে কোডটা?</b> — <b>data-sdk</b> অ্যাট্রিবিউট আছে এমন কোড (Monetag SDK-স্টাইল, যেমন show_12538104) ডাউনলোডের সময় অটো-ট্রিগার হয় আর ওদের নিজের অ্যাড-বন্ধ হওয়া ধরা পড়ে; <b>data-widget</b> অ্যাট্রিবিউট আছে এমন কোডও (TADS রিওয়ার্ডেড উইজেট, যেমন BD Viral Box = <b>14017</b>) অটো-ট্রিগার হয় — ওদের অফিসিয়াল API: <code>tads.ads.init({placement}) → showAd()</code>; দুটোই নেই এমন কোড শুধু নেটিভ লোড হয় (analytics) — অ্যাড-ফ্লোতে ঢোকে না। 🎛️ <b>টগল = ওই নেটওয়ার্কটা রোটেশনে চালু/বন্ধ</b> — Monetag ↔ TAds পালা করে ঘোরে; একটা বন্ধ করলে বাকিরা চলে, সব বন্ধ করলে আগের পুরনো ফ্লো (নেটওয়ার্ক-অ্যাড ছাড়া — ডাইরেক্ট-লিংক → সরাসরি ভিডিও)। 👁️ <b>নতুন ফ্লো:</b> অ্যাড চলবে শুধু ইউজার অ্যাপে ফিরে দেখছে অবস্থায় — বাইরে থাকাকালীন টাইমার শেষ হলেও চুপচাপ চলবে না, ইউজার ফিরতেই পপ; আর পিক করা নেটওয়ার্কে ফিল না থাকলে (অ্যাড ১.২ সে-র কম চললে) সাথে সাথে পরের চালু নেটওয়ার্ক চেষ্টা হয় — কোনো রাউন্ড বৃথা যায় না। ➕ <b>নতুন নেটওয়ার্ক বা নতুন আইডি যোগ করতে</b>: উপরের নাম+কোড ফিল্ডে পেস্ট করে "যোগ করুন" — data-sdk বা data-widget আট্রিবিউট থাকলেই সেটা রোটেশনে ঢুকে যাবে (যেমন TADS-এর আরেকটা উইজেট: data-widget='নতুন-উইজেট-ID')।</div>
                    </div>
                </div>
            </section>

            <!-- ═══════════════ 🎬 MOVIES ═══════════════ -->
            <section id="sec-movies" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-film"></i> আপলোড করা মুভি</h2>
                <div class="tbl-wrap">
                    <div style="padding:14px 15px; border-bottom:1px solid var(--line); display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
                        <b style="color:#fff;"><i class="fa-solid fa-film" style="color:var(--acc)"></i> সব মুভি (<span id="movieTotal">0</span>)</b>
                        <input type="text" id="movieSearchInput" placeholder="🔍 মুভি সার্চ..." style="min-width:170px;">
                    </div>
                    <table><thead><tr><th>টাইটেল</th><th>কোয়ালিটি</th><th>Views</th><th>অ্যাকশন</th></tr></thead>
                    <tbody id="movieTableBody"><tr><td colspan="4" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                </div>
            </section>
        </main>

        <!-- Edit Modal -->
        <div id="editModal" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,.7); z-index:2000; align-items:center; justify-content:center;">
            <div style="background:var(--card); padding:24px; border-radius:16px; width:92%; max-width:420px; border:1px solid var(--line);">
                <h3 style="color:var(--acc); margin-bottom:16px;"><i class="fa-solid fa-pen"></i> মুভি এডিট</h3>
                <input type="hidden" id="editId">
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">টাইটেল</label><input type="text" id="editTitle" style="width:100%;"></div>
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">পোস্টার File ID</label><input type="text" id="editPhoto" style="width:100%;" placeholder="নতুন Telegram File ID"></div>
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">কোয়ালিটি</label><input type="text" id="editQuality" style="width:100%;"></div>
                <!-- 🏷️ সিরিজ ট্যাগ (নতুন ফিচার): NEW/END বেছে Save চাপলে পুরো সিরিজে প্রযোজ্য।
                     ⚠️ এই বটে সাল নেই (মালিকের নির্দেশ) — এডিট মোডালেও সাল ফিল্ড নেই। -->
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">🏷️ Series Tag — NEW / END (পুরো সিরিজে প্রযোজ্য, Save চাপলেই সবার কাছে চলে যাবে)</label>
                    <div class="tag-selector" id="tagSelector">
                        <button type="button" class="tag-opt selected-off" data-tag="" onclick="pickTag('', this)">ট্যাগ নেই</button>
                        <button type="button" class="tag-opt" data-tag="NEW" onclick="pickTag('NEW', this)">NEW</button>
                        <button type="button" class="tag-opt" data-tag="END" onclick="pickTag('END', this)">END</button>
                    </div>
                </div>
                <div class="row">
                    <button class="btn btn-grad" style="flex:1;" onclick="saveMovieEdit()"><i class="fa-solid fa-floppy-disk"></i> সেভ</button>
                    <button class="btn btn-ghost" style="flex:1;" onclick="document.getElementById('editModal').style.display='none'">বাতিল</button>
                </div>
            </div>
        </div>
        <div class="toast" id="toast"></div>

        <script>
            function showToast(msg, ok) { const t = document.getElementById('toast'); t.innerText = msg; t.className = 'toast show ' + (ok ? 'ok' : 'err'); setTimeout(() => t.classList.remove('show'), 2600); }
            function showTab(name, btn) {
                document.querySelectorAll('.sec').forEach(s => s.classList.remove('active'));
                document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
                document.getElementById('sec-' + name).classList.add('active');
                btn.classList.add('active');
                if (name === 'overview') { fetchStats(); fetchFunnel(); }
                if (name === 'ads') fetchConfig();
                if (name === 'gate') { fetchConfig(); loadSeriesPerPage(); }  // 🎬 সিরিজ পেজিনেশন সেটিং-ও লোড
                if (name === 'scriptads') fetchScriptAds();  // 📺 স্ক্রিপ্ট-অ্যাড লিস্ট লোড
            }

            /* ═══ 📊 STATS + FUNNEL ═══ */
            async function fetchStats() { try { const res = await fetch('/api/admin/stats'); const d = await res.json();
                document.getElementById('totalUsers').innerText = d.total_users; document.getElementById('todayUsers').innerText = d.today_users;
                document.getElementById('totalClicks').innerText = d.total_clicks; document.getElementById('todayClicks').innerText = d.today_clicks;
                document.getElementById('activeUsers').innerText = d.active_users; } catch(e) {} }
            async function fetchFunnel() { try {
                const res = await fetch('/api/admin/funnel'); const d = await res.json(); if (!d.ok) return;
                const f = d.d7 || d.h24;
                document.getElementById('fStarts').innerText = f.starts; document.getElementById('fVerified').innerText = f.verified;
                document.getElementById('fDelivered').innerText = f.delivered;
                document.getElementById('fVerifiedBar').style.width = (f.starts ? Math.min(100, f.verified * 100 / f.starts) : 0) + '%';
                document.getElementById('fDeliveredBar').style.width = (f.starts ? Math.min(100, f.delivered * 100 / f.starts) : 0) + '%';
                document.getElementById('fComplete').innerText = 'কমপ্লিট: ' + f.complete_pct + '%';
                document.getElementById('fSuspect').innerText = 'সন্দেহজনক (বিকন ছাড়া): ' + f.suspect;
                document.getElementById('fUnique').innerText = 'ইউনিক ইউজার (৭ দিন): ' + ((d.unique_users_7d != null ? d.unique_users_7d : d.unique_users_24h) || 0);
                const tb = document.getElementById('linkTable');
                if (!d.links || !d.links.length) { tb.innerHTML = '<tr><td colspan="5" class="empty">এখনো কোনো গেট খোলা হয়নি (শেষ ৭ দিনে)</td></tr>'; return; }
                tb.innerHTML = d.links.map(l => {
                    const rate = l.starts ? Math.round(l.verified * 100 / l.starts) : 0;
                    const host = (() => { try { return new URL(l.link).hostname; } catch(e) { return l.link; } })();
                    // 🔖 লিংকের শেষ ৮ অক্ষর — একই ডোমেইনের একাধিক লিংক আলাদা করে চেনার জন্য
                    const tail = (l.link || '').slice(-8);
                    return '<tr><td class="link-cell" title="' + l.link + '"><a href="' + l.link + '" target="_blank" rel="noreferrer" style="color:var(--sky);text-decoration:none;">' + host + '</a><span class="tail-badge">#' + tail + '</span></td>' +
                        '<td><span class="badge b-pink">অ্যাডাল্ট</span></td>' +
                        '<td><b>' + l.starts + '</b></td><td><b style="color:var(--ok)">' + l.verified + '</b></td>' +
                        '<td><span class="badge ' + (rate >= 60 ? 'b-green' : (rate >= 30 ? 'b-blue' : 'b-red')) + '">' + rate + '%</span></td></tr>';
                }).join('');
            } catch(e) {} }

            /* ═══ 📢 ADS CONFIG (🔞 adult-only) ═══ */
            async function fetchConfig() { try {
                const res = await fetch('/api/admin/config'); const d = await res.json(); if (!d.ok) return;
                document.getElementById('adultCount').innerText = (d.adult_links || []).length;
                renderPool('adultPool', d.adult_links || []);
                document.getElementById('bannersToggle').checked = !!d.banners_enabled;
                document.getElementById('adWaitRange').value = d.ad_wait; document.getElementById('adWaitVal').innerText = d.ad_wait + 's';
                document.getElementById('watchWaitRange').value = (d.watch_wait || 5); document.getElementById('watchWaitVal').innerText = (d.watch_wait || 5) + 's';
                document.getElementById('adCountRange').value = d.ad_count; document.getElementById('adCountVal').innerText = d.ad_count + 'টি';
                /* 🔒🔥⏱️ Gopon Ghor-স্টাইল নতুন সেটিংস: আনলক টাইমার, সাজেশন সংখ্যা, অ্যাড-চেইন গ্যাপ */
                document.getElementById('unlockHoursRange').value = (d.unlock_hours || 24); document.getElementById('unlockHoursVal').innerText = fmtUnlockHours(d.unlock_hours || 24);
                document.getElementById('suggestCountRange').value = (d.suggest_count || 60); document.getElementById('suggestCountVal').innerText = (d.suggest_count || 60) + 'টি';
                /* 🧭 অ্যাড খোলার ধরন: ON = ইন-অ্যাপ, OFF = ডিফল্ট ব্রাউজার */
                document.getElementById('openModeToggle').checked = ((d.ad_open_mode || 'inapp') !== 'external');
                updateOpenModeLabel();
            } catch(e) {} }
            function updateOpenModeLabel() {
                const el = document.getElementById('openModeLabel'); if (!el) return;
                el.textContent = document.getElementById('openModeToggle').checked ? '📱 ইন-অ্যাপে চলবে' : '🌐 ডিফল্ট ব্রাউজারে চলবে';
            }
            async function saveOpenMode(on) {
                try { const res = await fetch('/api/admin/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ad_open_mode: on ? 'inapp' : 'external'}) });
                    const d = await res.json(); if (d.ok) { updateOpenModeLabel(); showToast(on ? '📱 অ্যাড এখন ইন-অ্যাপে চলবে — সব ইউজারে চালু' : '🌐 অ্যাড এখন ইউজারের ডিফল্ট ব্রাউজারে চলবে — সব ইউজারে চালু', true); } else { showToast('❌ ব্যর্থ', false); document.getElementById('openModeToggle').checked = !on; }
                } catch(e) { showToast('❌ এরর', false); document.getElementById('openModeToggle').checked = !on; }
            }
            function renderPool(elId, links) {
                const el = document.getElementById(elId);
                if (!links.length) { el.innerHTML = '<div class="empty">পুল খালি — উপরে লিংক যোগ করুন</div>'; return; }
                el.innerHTML = links.map(u => {
                    let host = u; try { host = new URL(u).hostname; } catch(e) {}
                    // 🔖 শেষ ৮ অক্ষরের ব্যাজ — পারফরম্যান্স টেবিলের #ব্যাজের সাথে মিলিয়ে চেনার জন্য
                    return '<div class="pool-item"><div><div class="url">' + u + '</div><div class="meta">' + host + ' <span class="tail-badge">#' + u.slice(-8) + '</span></div></div>' +
                        '<button class="btn btn-del btn-mini" onclick="delLink(this)" data-url="' + u.replace(/"/g, '&quot;') + '"><i class="fa-solid fa-trash"></i></button></div>';
                }).join('');
            }
            async function addLink() {
                const input = document.getElementById('adultUrl');
                const url = (input.value || '').trim();
                if (!url) { showToast('লিংক লিখুন', false); return; }
                try { const res = await fetch('/api/admin/links', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({pool: 'adult', action: 'add', url: url}) });
                    const d = await res.json(); if (d.ok) { input.value = ''; fetchConfig(); showToast('✅ লিংক যোগ হয়েছে', true); } else showToast('❌ ' + (d.msg || 'ব্যর্থ'), false);
                } catch(e) { showToast('❌ এরর', false); } }
            async function delLink(btn) {
                const url = btn.getAttribute('data-url');
                if (!confirm('এই লিংক মুছে ফেলবেন?')) return;
                try { const res = await fetch('/api/admin/links', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({pool: 'adult', action: 'del', url: url}) });
                    const d = await res.json(); if (d.ok) { fetchConfig(); showToast('🗑️ মুছে ফেলা হয়েছে', true); } else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }
            async function saveBanners(on) {
                try { const res = await fetch('/api/admin/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({banners_enabled: on}) });
                    const d = await res.json(); if (d.ok) showToast(on ? '📢 ব্যানার চালু হয়েছে' : '🚫 ব্যানার বন্ধ হয়েছে', true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ 🛡️ GATE SETTINGS ═══ */
            function fmtUnlockHours(h) { h = parseFloat(h) || 24; if (h < 1) return Math.round(h * 60) + ' মিনিট'; return (h % 1 ? h.toFixed(2).replace(/\\.?0+$/, '') : h) + ' ঘণ্টা'; }
            async function saveGate() {
                const body = { ad_wait: parseInt(document.getElementById('adWaitRange').value),
                               watch_wait: parseInt(document.getElementById('watchWaitRange').value),
                               ad_count: parseInt(document.getElementById('adCountRange').value),
                               unlock_hours: parseFloat(document.getElementById('unlockHoursRange').value),
                               suggest_count: parseInt(document.getElementById('suggestCountRange').value) };
                try { const res = await fetch('/api/admin/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
                    const d = await res.json(); if (d.ok) showToast('✅ গেট সেটিংস সেভ হয়েছে — এখনই সব ইউজারের জন্য চালু', true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ 🎬 সিরিজ পেজিনেশন (নতুন ফিচার) ═══ */
            async function saveSeriesPerPage() {
                const v = parseInt(document.getElementById('seriesPerPageInput').value);
                if (!v || v < 1 || v > 50) { showToast('⚠️ ১–৫০ এর মধ্যে সংখ্যা দিন', false); return; }
                try { const res = await fetch('/api/admin/series-per-page', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({value: v}) });
                    const d = await res.json(); if (d.ok) showToast('✅ সেভ হয়েছে — এখন পপ-আপে প্রতি পেজে ' + d.value + 'টি এপিসোড', true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }
            async function loadSeriesPerPage() {
                try { const res = await fetch('/api/settings/public'); const s = await res.json();
                    document.getElementById('seriesPerPageInput').value = Math.max(1, s.series_per_page || 10);
                } catch(e) {} }

            /* ═══ 🎬 MOVIES ═══ */
            let allMovies = [];
            /* ═══ 📺 স্ক্রিপ্ট অ্যাড ম্যানেজার (মিনি-অ্যাপ অ্যাড নেটওয়ার্ক — Monetag/TAds ইত্যাদি) ═══ */
            let scriptAds = [];
            async function fetchScriptAds() { try { const res = await fetch('/api/admin/script-ads'); const d = await res.json(); if (d.ok) { scriptAds = d.ads || [];
                /* 🎯 প্যানেলের TADS Placement ID ইনপুটে বসিয়ে দাও (movieboxx-ফ্লো) */
                const _tp = document.getElementById('tadsPlacementInp'); if (_tp && !_tp.value) _tp.value = String(d.tads_placement || '');
                renderScriptAds(); } } catch(e) {} }
            function esc(s) { return String(s || '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
            function renderScriptAds() {
                const box = document.getElementById('scriptAdsList'); if (!box) return;
                if (!scriptAds.length) { box.innerHTML = '<div class="sub">এখনো কোনো স্ক্রিপ্ট-অ্যাড নেই — নিচের ফর্ম থেকে যোগ করুন।</div>'; return; }
                box.innerHTML = scriptAds.map((a, i) => `
                    <div style="display:flex; align-items:center; gap:10px; padding:10px 12px; border:1px solid var(--line); border-radius:10px; background:#0e1729; flex-wrap:wrap;">
                        <b style="color:#fff; font-size:13px; min-width:90px;">${esc(a.name)}</b>
                        <code style="flex:1; min-width:200px; font-size:11px; color:#94a3b8; word-break:break-all;">${esc(a.code)}</code>
                        <span style="display:flex; align-items:center; gap:6px; font-size:12px; color:${a.on !== false ? '#00E5A0' : '#64748b'}; font-weight:800;">${a.on !== false ? 'চালু' : 'বন্ধ'}
                            <label class="switch"><input type="checkbox" ${a.on !== false ? 'checked' : ''} onchange="toggleScriptAd(${i}, this.checked)"><span class="slider"></span></label>
                        </span>
                        <button class="btn" style="padding:6px 10px; background:#7f1d1d;" onclick="delScriptAd(${i})"><i class="fa-solid fa-trash"></i></button>
                    </div>`).join('');
            }
            async function saveScriptAds() {
                try { const res = await fetch('/api/admin/script-ads', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ads: scriptAds}) }); const d = await res.json();
                    if (d.ok) { scriptAds = d.ads; renderScriptAds(); showToast('📺 স্ক্রিপ্ট-অ্যাড সেভ হয়েছে', true); } else showToast('সেভ হয়নি: ' + (d.msg || 'ত্রুটি'), false);
                } catch(e) { showToast('নেটওয়ার্ক ত্রুটি', false); }
            }
            function addScriptAd() {
                const n = document.getElementById('scriptAdName'); const c = document.getElementById('scriptAdCode');
                const code = (c.value || '').trim();
                if (!code) { showToast('আগে স্ক্রিপ্ট কোড পেস্ট করুন', false); return; }
                if (scriptAds.length >= 20) { showToast('সর্বোচ্চ ২০টা স্ক্রিপ্ট-অ্যাড রাখা যায়', false); return; }
                scriptAds.push({ name: (n.value || '').trim() || ('অ্যাড ' + (scriptAds.length + 1)), code: code, on: true });
                n.value = ''; c.value = ''; saveScriptAds();
            }
            function toggleScriptAd(i, on) { if (scriptAds[i]) { scriptAds[i].on = on; saveScriptAds(); } }
            function delScriptAd(i) { if (!confirm('"' + (scriptAds[i] ? scriptAds[i].name : '') + '" পুরোপুরি মুছে ফেলবেন?')) return; scriptAds.splice(i, 1); saveScriptAds(); }
            /* 🎯 TADS Placement ID সেভ (movieboxx-বটের সেম ফাংশন-স্টাইল) — tads.ads.init({placement})-এ যাওয়ার আইডি
               🛠 ফিক্স: আগে পুরো scriptAds-লিস্টসহ POST যেত — লিস্ট লোড না হয়ে থাকলে খালি [] সেভ হয়ে
               পুরো অ্যাড-লিস্ট মুছে যেত ("একটাও অ্যাড চলতেছে না" বাগের মূল কারণ)। এখন শুধু placement যায়। */
            async function saveTadsPlacement() {
                const i = document.getElementById('tadsPlacementInp'); const v = (i.value || '').trim();
                if (v && !/^[A-Za-z0-9_-]{1,40}$/.test(v)) { showToast('Placement ID-তে শুধু অক্ষর/সংখ্যা/-/_ রাখা যায় (সর্বোচ্চ ৪০)', false); return; }
                try { const res = await fetch('/api/admin/script-ads', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({tads_placement: v}) }); const d = await res.json();
                    if (d.ok) { if (d.ads) { scriptAds = d.ads; renderScriptAds(); } showToast('🎯 TADS Placement ID সেভ হয়েছে' + (v ? ': ' + v : ' (খালি — TAds অ্যাড ট্রিগার হবে না)'), true); } else showToast('সেভ হয়নি: ' + (d.msg || 'ত্রুটি'), false);
                } catch(e) { showToast('নেটওয়ার্ক ত্রুটি', false); }
            }
            /* 🩺 অ্যাড ডায়াগনস্টিক লোড (movieboxx-ফ্লো) — কোন অ্যাড চলল/কেন চলেনি সব গোনা */
            async function fetchNetDiag() {
                const box = document.getElementById('netDiagBox'); if (!box) return;
                try { const res = await fetch('/api/admin/net-diag'); const d = await res.json();
                    if (!d.ok) { box.innerText = 'ডায়াগ লোড ব্যর্থ'; return; }
                    const labels = d.labels || {}; const diag = d.diag || {};
                    let html = '';
                    Object.keys(labels).forEach(function(k) { const v = diag[k] || 0; if (!v) return;
                        const col = (k.indexOf('_ok') > -1) ? '#00E5A0' : (k === 'net_round_start' ? '#38bdf8' : '#f59e0b');
                        html += '<div style="display:flex; justify-content:space-between; gap:10px; align-items:center; padding:7px 10px; border:1px solid var(--line); border-radius:8px; margin-top:6px;"><span style="font-size:12px;">' + esc(labels[k]) + '</span><b style="color:' + col + '; font-size:14px;">' + v + '</b></div>'; });
                    box.innerHTML = html || 'এখনো কোনো রাউন্ড রিপোর্ট হয়নি — মিনি-অ্যাপে একবার ডাউনলোড-ফ্লো চালিয়ে ↻ চাপুন।';
                } catch(e) { box.innerText = 'ডায়াগ লোড ব্যর্থ'; }
            }

            async function fetchMovies() { try { const res = await fetch('/api/admin/movies'); allMovies = await res.json();
                document.getElementById('movieTotal').innerText = allMovies.length; renderMovies(allMovies); } catch(e) {} }
            function renderMovies(list) {
                const tbody = document.getElementById('movieTableBody');
                if (!list.length) { tbody.innerHTML = '<tr><td colspan="4" class="empty">কোনো মুভি নেই</td></tr>'; return; }
                tbody.innerHTML = list.map(m => '<tr id="row-' + m._id + '">' +
                    '<td><strong>' + (m.title || '') + '</strong>' + (m.tag === 'NEW' ? '<span class="table-tag new">NEW</span>' : (m.tag === 'END' ? '<span class="table-tag end">END</span>' : '')) + '<br><small style="color:var(--mut)">ID: ' + m._id + '</small></td>' +
                    '<td>' + (m.quality || 'N/A') + '</td>' +
                    '<td><span class="badge b-blue"><i class="fa-solid fa-eye"></i> ' + (m.clicks || 0) + '</span></td>' +
                    '<td><button class="btn btn-ghost btn-mini" onclick="openEditModal(\'' + m._id + '\')" style="margin-right:6px;"><i class="fa-solid fa-pen"></i> এডিট</button>' +
                    '<button class="btn btn-del btn-mini" onclick="deleteMovie(\'' + m._id + '\')"><i class="fa-solid fa-trash"></i></button></td></tr>').join(''); }
            document.getElementById('movieSearchInput').addEventListener('input', function(e) {
                const q = e.target.value.toLowerCase();
                renderMovies(allMovies.filter(m => (m.title||'').toLowerCase().includes(q) || (m.quality||'').toLowerCase().includes(q))); });
            async function deleteMovie(id) { if (!confirm('এই ফাইল মুছবেন?')) return;
                try { const res = await fetch('/api/admin/movie/' + id, { method: 'DELETE' }); const d = await res.json();
                    if (d.ok) { const r = document.getElementById('row-' + id); if (r) r.remove(); allMovies = allMovies.filter(m => m._id !== id); document.getElementById('movieTotal').innerText = allMovies.length; fetchStats(); showToast('🗑️ মুছে ফেলা হয়েছে', true); } } catch(e) {} }
            // 🏷️ ট্যাগ সিলেক্টর (নতুন ফিচার): Edit মোডালে NEW/END বেছে Save চাপলে পুরো সিরিজে প্রয়োগ
            let currentEditTag = '';
            function pickTag(tag, btnEl) {
                currentEditTag = tag;
                document.querySelectorAll('#tagSelector .tag-opt').forEach(function(b) { b.classList.remove('selected-new', 'selected-end', 'selected-off'); });
                btnEl.classList.add(tag === 'NEW' ? 'selected-new' : (tag === 'END' ? 'selected-end' : 'selected-off'));
            }
            function applyTagSelection(tag) {
                document.querySelectorAll('#tagSelector .tag-opt').forEach(function(b) {
                    b.classList.remove('selected-new', 'selected-end', 'selected-off');
                    if ((b.dataset.tag || '') === tag) b.classList.add(tag === 'NEW' ? 'selected-new' : (tag === 'END' ? 'selected-end' : 'selected-off'));
                });
            }
            function openEditModal(id) { const m = allMovies.find(x => x._id === id); if (!m) return;
                document.getElementById('editId').value = m._id; document.getElementById('editTitle').value = m.title || '';
                document.getElementById('editPhoto').value = m.photo_id || ''; document.getElementById('editQuality').value = m.quality || '';
                currentEditTag = m.tag || ''; applyTagSelection(currentEditTag);
                document.getElementById('editModal').style.display = 'flex'; }
            async function saveMovieEdit() {
                const id = document.getElementById('editId').value;
                const data = { title: document.getElementById('editTitle').value, photo_id: document.getElementById('editPhoto').value,
                    quality: document.getElementById('editQuality').value, tag: currentEditTag };  // ⚠️ সাল নেই (মালিকের নির্দেশ) — ট্যাগ পুরো সিরিজে যায়
                try { const res = await fetch('/api/admin/movie/' + id, { method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
                    const r = await res.json();
                    if (r.ok) { showToast('✅ মুভি আপডেট হয়েছে', true); document.getElementById('editModal').style.display = 'none'; fetchMovies(); }
                    else showToast('❌ ' + (r.detail || 'এরর'), false); } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ BOOT ═══ */
            fetchStats(); fetchFunnel(); fetchConfig(); fetchMovies(); loadSeriesPerPage(); fetchScriptAds(); fetchNetDiag();  // 📺 স্ক্রিপ্ট-অ্যাড লিস্ট + 🩺 ডায়াগও বুটে লোড
            setInterval(fetchStats, 60000); setInterval(fetchFunnel, 120000);
        </script>
    </body></html>'''
    # 🔧 ফিক্স (মালিকের কমপ্লেইন — "প্যানেল থেকে বদলালে কাজ করতেছে না"): max-age=600 বাদ — এখন no-cache,
    #    প্রতিবার সার্ভারে রিভ্যালিডেট হয় (ETag-ক্যাশ থাকায় না বদলালে ফাঁকা ৩০৪ ~০.৩KB — ব্যান্ডউইথ প্রায়-জিরো)
    etag = '"' + hashlib.sha256(html_code.encode("utf-8")).hexdigest()[:32] + '"'
    _cc = "no-cache"
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": _cc})
    return HTMLResponse(html_code, headers={"ETag": etag, "Cache-Control": _cc})

@app.get("/api/admin/stats")
async def admin_stats(auth: bool = Depends(verify_admin)):
    now = datetime.datetime.utcnow(); today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total_users = await db.users.count_documents({}); today_users = await db.users.count_documents({"joined_at": {"$gte": today_start}})
    # 💰 অ্যাকটিভ-উইন্ডো ১ মিনিট → ১০ মিনিট (Movie Box-এর সেম সিস্টেম) — প্যানেল-রিফ্রেশ কম → ব্যান্ডউইথ কম
    active_ago = now - datetime.timedelta(minutes=10); active_users = await db.users.count_documents({"last_active": {"$gte": active_ago}})
    total_clicks_res = await db.movies.aggregate([{"$group": {"_id": None, "total": {"$sum": "$clicks"}}}]).to_list(1); total_clicks = total_clicks_res[0]["total"] if total_clicks_res else 0
    today_clicks = await db.user_unlocks.count_documents({"unlocked_at": {"$gte": today_start}})
    return {"total_users": total_users, "today_users": today_users, "active_users": active_users, "total_clicks": total_clicks, "today_clicks": today_clicks}

@app.get("/api/movies/trending")
async def get_trending_movies():
    try:
        now = datetime.datetime.utcnow()
        # গত ৩০ দিনের মধ্যে যেগুলো বেশি দেখা হয়েছে (Top 10)
        thirty_days_ago = now - datetime.timedelta(days=30)
        movies = await db.movies.find({"created_at": {"$gte": thirty_days_ago}}).sort("clicks", -1).limit(10).to_list(10)
        
        for m in movies:
            m["_id"] = str(m["_id"])
        return movies
    except Exception as e:
        return []

@app.get("/api/movies/recent")
async def get_recent_movies():
    try:
        # সবশেষে আপলোড করা ১০টি মুভি (created_at অনুযায়ী সর্ট করা)
        movies = await db.movies.find({}).sort("created_at", -1).limit(10).to_list(10)
        for m in movies:
            m["_id"] = str(m["_id"])
        return movies
    except Exception as e:
        return []

@app.get("/api/admin/movies")
async def admin_movies(auth: bool = Depends(verify_admin)):
    movies = await db.movies.find({}).sort("created_at", -1).to_list(1000)
    for m in movies: m["_id"] = str(m["_id"])
    await attach_series_tags(movies)  # 🏷️ প্যানেল টেবিলেও ট্যাগ ব্যাজ দেখাবে
    return movies

@app.delete("/api/admin/movie/{movie_id}")
async def delete_movie(movie_id: str, auth: bool = Depends(verify_admin)):
    result = await db.movies.delete_one({"_id": ObjectId(movie_id)})
    if result.deleted_count == 1: return {"ok": True}
    raise HTTPException(status_code=404, detail="Movie not found")

@app.post("/api/user/ping")
async def user_ping(request: Request):
    # 💰 ব্যান্ডউইথ-সেভ (Movie Box-এর সেম সিস্টেম): রেসপন্সে কোনো বডি নেই (204) —
    # প্রতি পিং-এ খরচ মাত্র কয়েক ডজন বাইট হেডার
    try:
        body = await request.json()
        user_id = body.get("user_id")
        if user_id:
            await db.users.update_one({"user_id": user_id}, {"$set": {"last_active": datetime.datetime.utcnow()}})
    except Exception:
        pass
    return Response(status_code=204)

@app.put("/api/admin/movie/{movie_id}")
async def update_movie(movie_id: str, movie_data: dict = Body(...), auth: bool = Depends(verify_admin)):
    # 🏷️ ট্যাগ (নতুন ফিচার — Movie Box-এর সেম সিস্টেম): পুরো সিরিজের (একই টাইটেল) উপর প্রযোজ্য —
    # series_tags কালেকশনে সেভ, মুভি ডকে লেখা হয় না। সেভ করলেই সব ইউজারের কাছে সাথে সাথে দেখা যায় (লিস্ট API-তে এমবেড)।
    had_tag = "tag" in movie_data
    if had_tag:
        doc = await db.movies.find_one({"_id": ObjectId(movie_id)})
        title_for_tag = (movie_data.get("title") or "").strip() or (doc.get("title", "") if doc else "")
        if title_for_tag:
            tag = (str(movie_data["tag"]) or "").strip().upper()
            if tag in ("NEW", "END"): await db.series_tags.update_one({"title": title_for_tag}, {"$set": {"tag": tag}}, upsert=True)
            else: await db.series_tags.delete_one({"title": title_for_tag})
        movie_data = {k: v for k, v in movie_data.items() if k != "tag"}

    # খালি ভ্যালু ফিল্টার করা
    update_data = {k: v for k, v in movie_data.items() if v is not None and v != ""}

    # ডাটাবেস আপডেট
    result = await db.movies.update_one({"_id": ObjectId(movie_id)}, {"$set": update_data}) if update_data else None

    if (result and result.modified_count > 0) or had_tag:
        return {"ok": True, "message": "Movie updated successfully"}
    raise HTTPException(status_code=400, detail="Failed to update movie")

# 🏷️ সিরিজ ট্যাগ (NEW/END) — অ্যাডমিন প্যানেল/বট থেকে সেট/সরানো; পুরো সিরিজ (একই টাইটেল) একটাই ট্যাগ
@app.get("/api/admin/series-tag")
async def get_series_tag(title: str = "", auth: bool = Depends(verify_admin)):
    t = await db.series_tags.find_one({"title": title})
    return {"ok": True, "title": title, "tag": (t.get("tag", "") if t else "")}

@app.post("/api/admin/series-tag")
async def set_series_tag(data: dict = Body(...), auth: bool = Depends(verify_admin)):
    title = (data.get("title") or "").strip()
    tag = (data.get("tag") or "").strip().upper()
    if not title: raise HTTPException(status_code=400, detail="title required")
    if tag not in ("NEW", "END", ""): raise HTTPException(status_code=400, detail="tag must be NEW/END/empty")
    if tag: await db.series_tags.update_one({"title": title}, {"$set": {"tag": tag}}, upsert=True)
    else: await db.series_tags.delete_one({"title": title})
    return {"ok": True, "title": title, "tag": tag}

# 🎬 সিরিজ পেজিনেশন সেটিং — ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড দেখাবে (প্যানেল/বট — দুই জায়গাই সিঙ্কড)
@app.post("/api/admin/series-per-page")
async def set_series_per_page(value: int = Body(..., embed=True), auth: bool = Depends(verify_admin)):
    v = min(50, max(1, int(value)))
    await db.settings.update_one({"id": "series_per_page"}, {"$set": {"value": v}}, upsert=True)
    return {"ok": True, "value": v}

# ✅ পাবলিক সেটিংস: ওয়েব অ্যাপ গেট-সেটিং (ad_wait/ad_count/watch_wait) ও সিরিজ পেজিনেশন
# (series_per_page) জানার জন্য — অ্যাডমিন যা সেট করবেন সব ইউজারের কাছে সাথে সাথে চলে যায়
@app.get("/api/settings/public")
async def get_public_settings():
    try:
        aw, ac = await gate_get_settings()
        ww = await watch_wait_get()
        # 🎬 সিরিজ পেজিনেশন: ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড (অ্যাডমিন সেট করেন, ডিফল্ট ১০)
        sp = await get_setting("series_per_page", 10)
        try: sp = max(1, min(50, int(sp)))
        except: sp = 10
        # 🔒🔥 Gopon Ghor-স্টাইল নতুন সেটিংস: আনলক টাইমার, সাজেশন সংখ্যা
        uh = await unlock_window_hours()
        sc = await get_setting("suggest_count", DEFAULT_SUGGEST_COUNT)
        try: sc = max(10, min(100, int(sc or DEFAULT_SUGGEST_COUNT)))
        except Exception: sc = DEFAULT_SUGGEST_COUNT
        return {"ok": True, "ad_count": ac, "ad_wait": aw, "watch_wait": ww, "series_per_page": sp,
                "unlock_hours": uh, "suggest_count": sc}
    except Exception:
        return {"ok": True, "ad_count": 1, "ad_wait": 10, "watch_wait": 5, "series_per_page": 10,
                "unlock_hours": DEFAULT_UNLOCK_HOURS, "suggest_count": DEFAULT_SUGGEST_COUNT}

# ❤️ লাইক (Movie Box-এর সেম সিস্টেম — এই বটের নিজের movie_likes): টাইটেল-কী, ইউনিক ইউজার লিস্ট;
# লাইক উঠানো যায় (আবার চাপলে), ভুয়া uid initData-ভেরিফাই দিয়ে আটকানো
class MovieActionModel(BaseModel):
    movie_id: str; initData: str

@app.get("/api/web/like/{movie_id}")
async def web_like_get(movie_id: str, uid: int = 0):
    title = await movie_title_by_id(movie_id)
    if not title: return {"ok": True, "liked": False, "likes": 0}
    doc = await db.movie_likes.find_one({"key": title})
    return {"ok": True, "liked": bool(uid and doc and uid in doc.get("users", [])), "likes": len(doc.get("users", [])) if doc else 0}

@app.post("/api/web/like/toggle")
async def web_like_toggle(d: MovieActionModel):
    wuid, _ = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    title = await movie_title_by_id(d.movie_id)
    if not title: return {"ok": False}
    doc = await db.movie_likes.find_one({"key": title})
    liked = bool(doc and wuid in doc.get("users", []))
    if liked:
        await db.movie_likes.update_one({"key": title}, {"$pull": {"users": wuid}}, upsert=True)
        liked = False
    else:
        await db.movie_likes.update_one({"key": title}, {"$addToSet": {"users": wuid}}, upsert=True)
        liked = True
    doc = await db.movie_likes.find_one({"key": title})
    return {"ok": True, "liked": liked, "likes": len(doc.get("users", [])) if doc else 0}

# ==========================================
# 👁 ভিউ সিস্টেম (Gopon Ghor-স্টাইল নতুন ফিচার — এই বটের নিজের movie_views):
# মুভির পেজ খোলার মুহূর্তে ক্লায়েন্ট /api/web/view ডাকে → কাউন্ট বাড়ে। একই ইউজারের
# রিফ্রেশ-স্প্যাম আটকাতে ৩০ মিনিটে একবারই কাউন্ট বাড়ে (per-user ডিডুপ, initData-যাচাইসহ)।
# কাউন্ট = কার্ড-চিপ + ডিটেইলস চিপ-রোতে "👁 N ভিউ"।
# ==========================================
@app.get("/api/web/view/{movie_id}")
async def web_view_get(movie_id: str):
    # 👁 রিয়েল ভিউ = এই টাইটেলের সব পার্টের clicks যোগ (আগে অ্যাডমিন-ব্যাজে দেখাত, এখন সবার জন্য)
    title = await movie_title_by_id(movie_id)
    if not title: return {"ok": True, "views": 0}
    res = await db.movies.aggregate([{"$match": {"title": title}}, {"$group": {"_id": None, "s": {"$sum": "$clicks"}}}]).to_list(1)
    return {"ok": True, "views": int(res[0]["s"]) if res else 0}

@app.post("/api/web/view")
async def web_view_add(d: MovieActionModel):
    # 👁 রিয়েল ভিউ: মুভির পেজ খুললেই টাইটেলের সব পার্টের clicks বাড়ে (ওদের ৮,৯২৬ ভিউ-র মতো বড় সংখ্যা)।
    # একই ইউজার ৩০ মিনিটে একবারই গোনা হয় — ডিডুপ-লেজার হিসেবে movie_views ব্যবহার হয় (initData-যাচাইসহ)।
    wuid, _ = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    title = await movie_title_by_id(d.movie_id)
    if not title: return {"ok": False}
    try:
        doc = await db.movie_views.find_one({"key": title})
        seen = ((doc or {}).get("users") or {})
        last = seen.get(str(wuid), 0)
        now_ts = time.time()
        if now_ts - last < 1800:  # 🕐 ৩০ মিনিটের মধ্যে আবার খুললে ডাবল-কাউন্ট নয়
            res = await db.movies.aggregate([{"$match": {"title": title}}, {"$group": {"_id": None, "s": {"$sum": "$clicks"}}}]).to_list(1)
            return {"ok": True, "views": int(res[0]["s"]) if res else 0, "counted": False}
        seen[str(wuid)] = now_ts
        # users ম্যাপ বড় হয়ে গেলে পুরনো এন্ট্রি ঝাড়া (ডক ছোট রাখতে — সর্বশেষ ২০০ ইউজার)
        if len(seen) > 200:
            seen = dict(sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:200])
        await db.movie_views.update_one({"key": title},
            {"$set": {"users": seen}}, upsert=True)
        await db.movies.update_many({"title": title}, {"$inc": {"clicks": 1}})
        res = await db.movies.aggregate([{"$match": {"title": title}}, {"$group": {"_id": None, "s": {"$sum": "$clicks"}}}]).to_list(1)
        return {"ok": True, "views": int(res[0]["s"]) if res else 0, "counted": True}
    except Exception:
        return {"ok": False}

# ==========================================
# 🔥 সাজেশন API (Gopon Ghor-স্টাইল নতুন ফিচার): ডিটেইলস পপ-আপের নিচে "আরো ভিডিও দেখুন" —
# একই টাইটেল বাদ দিয়ে ডাটাবেস থেকে র‍্যান্ডম মুভি, প্যানেল-সেট সংখ্যা পর্যন্ত (১০–১০০, ডিফল্ট ৬০)।
# ইউজার যত ভিডিও খুলবে তত অ্যাড-ইম্প্রেশন — মালিকের মূল উদ্দেশ্য।
# ==========================================
@app.get("/api/suggest/{movie_id}")
async def suggest_movies(movie_id: str):
    try:
        exclude_title = await movie_title_by_id(movie_id)
        limit_n = DEFAULT_SUGGEST_COUNT
        try: limit_n = max(10, min(100, int(await get_setting("suggest_count", DEFAULT_SUGGEST_COUNT))))
        except Exception: pass
        match = {"title": {"$ne": exclude_title}} if exclude_title else {}
        pipeline = [
            {"$match": match},
            {"$sample": {"size": limit_n}},
            {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"},
                        "created_at": {"$max": "$created_at"}, "categories": {"$first": "$categories"},
                        "clicks": {"$sum": "$clicks"},
                        "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}},
            {"$sort": {"created_at": -1}},
        ]
        rows = await db.movies.aggregate(pipeline).to_list(limit_n)
        titles = [r["_id"] for r in rows]
        likes_map = {}
        if titles:
            try:
                async for ld in db.movie_likes.find({"key": {"$in": titles}}):
                    likes_map[ld["key"]] = len(ld.get("users", []) or [])
            except Exception: pass
        out = []
        for r in rows:
            _files = r.get("files") or []
            out.append({"_id": r["_id"], "title": r["_id"], "photo_id": r.get("photo_id"),
                        "fid": (_files[0]["id"] if _files else ""),  # 🎯 আসল ObjectId — কার্ড-ক্লিকে openDetailById-এর জন্য
                        "categories": r.get("categories", []),
                        "is_adult": "Adult Content" in (r.get("categories") or []),
                        "parts": len(_files),
                        "likes": likes_map.get(r["_id"], 0),
                        "views": int(r.get("clicks", 0) or 0)})  # 👁 রিয়েল ভিউ (clicks যোগ)
        return {"ok": True, "movies": out}
    except Exception:
        return {"ok": True, "movies": []}

# ==========================================
# Get Photo ID for Admin Panel
# ==========================================
@dp.message(F.photo, StateFilter(None))
async def get_file_id_for_admin(message: types.Message, state: FSMContext):
    if message.from_user.id not in admin_cache: 
        return
    # 🛡️ রিস্টার্ট-রিজিউম: আপলোড পোস্টার-ধাপে আটকে থাকলে ছবিটা ফাইল-আইডি নয় — পোস্টার হিসেবেই নেওয়া হবে
    if await _try_resume_flow(message, state):
        return

    file_id = message.photo[-1].file_id
    
    await message.answer(
        f"🖼️ <b>New Photo File ID:</b>\n\n<code>{file_id}</code>\n\n✅ এই আইডিটি কপি করে Admin Panel এর 'Poster Photo ID' বক্সে পেস্ট করুন।", 
        parse_mode="HTML"
    )

# ==========================================
# 9. Main Web App UI
# ==========================================
@app.get("/", response_class=HTMLResponse)
async def web_ui(request: Request):
    adl_cfg = await db.settings.find_one({"id": "adult_direct_links"}); adult_direct_links = adl_cfg.get('links', []) if adl_cfg else []; adl_json = json.dumps(adult_direct_links)
    # নতুন অ্যাড সিস্টেম: ব্যানার জোন, স্পনসর বাটন ও অ্যাড গেট কাউন্ট
    ac_cfg = await db.settings.find_one({"id": "ad_count"}); ad_count = ac_cfg.get("count", 1) if ac_cfg else 1
    # 🛡️ গেট-অপেক্ষার সেকেন্ড (সার্ভার-সাইড যাচাই — /setadwait বা প্যানেল থেকে বদলানো যায়)
    aw_cfg = await db.settings.find_one({"id": "ad_wait"}); ad_wait = aw_cfg.get("value", DEFAULT_AD_WAIT) if aw_cfg else DEFAULT_AD_WAIT
    try: ad_wait = max(5, min(120, int(ad_wait)))
    except Exception: ad_wait = DEFAULT_AD_WAIT
    bh_cfg = await db.settings.find_one({"id": "banner_home"}); banner_home = bh_cfg.get("code", "") if bh_cfg else ""
    bd_cfg = await db.settings.find_one({"id": "banner_detail"}); banner_detail = bd_cfg.get("code", "") if bd_cfg else ""
    bp_cfg = await db.settings.find_one({"id": "banner_profile"}); banner_profile = bp_cfg.get("code", "") if bp_cfg else ""
    bdb_cfg = await db.settings.find_one({"id": "banner_detail_bottom"}); banner_detail_bottom = bdb_cfg.get("code", "") if bdb_cfg else ""
    bs_cfg = await db.settings.find_one({"id": "banner_success"}); banner_success = bs_cfg.get("code", "") if bs_cfg else ""
    # 🎛️ অ্যাডমিন প্যানেলের ব্যানার-টগল: OFF থাকলে সব ব্যানার-স্লট খালি যাবে (ডেড ইম্প্রেশন বন্ধ)
    try:
        _banners_on = bool(await get_setting("banners_enabled", False))
    except Exception:
        _banners_on = True
    if not _banners_on:
        banner_home = banner_detail = banner_profile = banner_detail_bottom = banner_success = ""
    sp_cfg = await db.settings.find_one({"id": "sponsor_buttons"}); sponsor_buttons = sp_cfg.get("buttons", []) if sp_cfg else []

    html_code = '''
    <!DOCTYPE html>
    <html lang="bn">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
        <title>BD Viral Box</title>
        <script src="https://telegram.org/js/telegram-web-app.js"></script>
        <!-- 📺 নেটিভ অ্যাড নেটওয়ার্ক (Monetag/TADS): TADS-এর অফিসিয়াল নিয়ম — widget.js অবশ্যই <head>-এ,
             অ্যাপের নিজের স্ক্রিপ্টের আগে বসতে হবে; নাহলে TADS-এর signed-open যাচাই হয় না
             (Verified: 0 of 50 ঘিরে থাকে) আর অ্যাড নির্ভরযোগ্যভাবে আসে না। চালু কোডগুলো সার্ভার থেকেই এখানে বসায়। -->
        __SCRIPT_ADS_HEAD__
        <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css">
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800;900&display=swap');
            * { margin: 0; padding: 0; box-sizing: border-box; }
            body { background: #0f172a; font-family: 'Inter', sans-serif; color: #fff; overscroll-behavior-y: none; transition: background 0.3s; } 
            body.oled-mode { background: #000000; }
            #welcomeScreen { position: fixed; top:0; left:0; width:100%; height:100%; background: #0f172a; z-index: 99999; display: flex; flex-direction: column; align-items: center; justify-content: center; transition: opacity 0.8s ease; }
            #welcomeScreen.hide { opacity: 0; visibility: hidden; }
            .ws-brand { font-size: 48px; font-weight: 900; background: linear-gradient(45deg, #ff416c, #ff4b2b); -webkit-background-clip: text; -webkit-text-fill-color: transparent; animation: pulse 1.5s infinite; }
            .ws-bn { font-size: 18px; color: #94a3b8; margin-top: 10px; opacity: 0; animation: fadeUp 1s 0.5s forwards; }
            @keyframes pulse { 0% { transform: scale(1); } 50% { transform: scale(1.05); } 100% { transform: scale(1); } }
            @keyframes fadeUp { to { opacity: 1; transform: translateY(-10px); } }
            header { display: flex; justify-content: center; align-items: center; padding: 15px; border-bottom: 1px solid #1e293b; position: sticky; top: 0; background: rgba(15, 23, 42, 0.95); backdrop-filter: blur(10px); z-index: 1000; cursor: pointer; }
            body.oled-mode header { background: rgba(0, 0, 0, 0.95); border-color: #1a1a1a; }
            .logo { display: flex; align-items: center; font-size: 24px; font-weight: 900; background: linear-gradient(45deg, #ff416c, #ff4b2b); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
            .page-section { display: none; padding-bottom: 80px; }
            .page-section.active { display: block; }
            .cat-row { display: flex; flex-wrap: wrap; gap: 8px; padding: 15px; }
            .cat-chip { background: #1e293b; padding: 8px 16px; border-radius: 20px; white-space: nowrap; cursor: pointer; border: 1px solid #ef4444; font-weight: 600; font-size: 12px; transition: 0.3s; color: #cbd5e1; }
            .cat-chip.active { background: linear-gradient(45deg, #ef4444, #dc2626); border-color: #ef4444; color: white; box-shadow: 0 0 12px rgba(239, 68, 68, 0.4); }
            .movie-list { padding: 0 15px; display: flex; flex-direction: column; gap: 15px; }
            
            /* ✅ STATIC RAINBOW BORDER STYLE (No Animation) */
            .movie-card { 
                display: flex; 
                flex-direction: column; 
                background: #0f172a; 
                border-radius: 16px; 
                overflow: hidden; 
                cursor: pointer; 
                transition: 0.3s; 
                position: relative; 
                z-index: 1;
                border: none; 
            }
            body.oled-mode .movie-card { background: #000; }
            .movie-card:active { transform: scale(0.98); }
            
            /* Static Border (ডার্ক — মালিকের নির্দেশ): আগের লাল-কমলা গ্রেডিয়েন্ট স্ট্রিপ বাদ —
               এখন "আরো ভিডিও দেখুন" কার্ডের মতোই শান্ত ডার্ক বর্ডার */
            .movie-card::before {
                content: "";
                position: absolute;
                inset: -3px; /* Border thickness */
                z-index: -1;
                background: #1e293b;
                border-radius: 18px; /* Slightly larger than card radius */
            }
            /* 🎬 কার্ডের নিচের তথ্য-অংশ (টাইটেল + ভিউ/লাইক স্ট্যাটস) — সাজেশন কার্ডের সেম ডার্ক ডিজাইন:
               ডার্ক ব্যাকগ্রাউন্ডে সাদা টাইটেল + কমলা স্ট্যাটস (মালিকের নির্দেশ — কমলা-লাল রং বাদ) */
            .movie-info { background: #0f172a; padding: 10px 10px 8px; }
            body.oled-mode .movie-info { background: #000; }

            .movie-card img { width: 100%; aspect-ratio: 16/9; object-fit: cover; display: block; }
            .movie-overlay { position: absolute; bottom: 0; left: 0; width: 100%; background: linear-gradient(to top, rgba(0,0,0,0.95) 0%, transparent 100%); padding: 40px 10px 10px 10px; }
            .movie-title { font-size: 14px; font-weight: 700; color: #fff; margin-bottom: 5px; text-shadow: 0 2px 4px rgba(0,0,0,0.8); white-space: normal; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
            .movie-cats { display: flex; flex-wrap: wrap; gap: 5px; }
            .movie-cat-tag { background: rgba(251,146,60,.16); border: 1px solid rgba(251,146,60,.4); padding: 3px 8px; border-radius: 6px; font-size: 10px; font-weight: 700; color: #fb923c; }
            .fav-btn { position: absolute; top: 10px; right: 10px; background: rgba(0,0,0,0.6); border: none; width: 30px; height: 30px; border-radius: 50%; color: white; font-size: 14px; cursor: pointer; display: flex; align-items: center; justify-content: center; z-index: 10; }
            .fav-btn.active { color: #ef4444; }
            .admin-view-badge {
                position: absolute;
                top: 10px;
                left: 10px;
                background: rgba(0,0,0,0.8);
                color: #fbbf24; /* Gold */
                padding: 2px 6px;
                border-radius: 4px;
                font-size: 10px;
                font-weight: 800;
                z-index: 10;
                border: 1px solid #fbbf24;
                display: flex;
                align-items: center;
                gap: 3px;
            }
            .adult-lock-overlay { position: absolute; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); display: flex; align-items: center; justify-content: center; color: #f59e0b; font-size: 40px; z-index: 5; }
            /* ═══ 🎯 কর্নারের ছোট চ্যানেল বাটন (আগের সিস্টেম — ফিরিয়ে আনা হয়েছে) ═══
               দুটো ছোট স্থির বাটন ডান কর্নারে: 🔴 18+ চ্যানেল + 🚀 মেইন চ্যানেল —
               (Gopon Ghor-স্টাইল ড্র্যাগযোগ্য ফ্লোটিং মেনু বাদ — মালিকের নির্দেশ), সাইজ আরো ছোট। */
            .corner-fabs { position: fixed; right: 10px; bottom: 84px; z-index: 500; display: flex; flex-direction: column; gap: 8px; }
            .corner-fab { width: 36px; height: 36px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 14px; text-decoration: none; cursor: pointer; box-shadow: 0 3px 10px rgba(0,0,0,.5); border: 1.5px solid rgba(255,255,255,.28); transition: transform .2s; }
            .corner-fab:active { transform: scale(.9); }
            .corner-fab.fab-18 { background: linear-gradient(45deg, #ef4444, #b91c1c); }
            .corner-fab.fab-main { background: linear-gradient(45deg, #24A1DE, #1b7ba8); }
            body.oled-mode .corner-fab { border-color: rgba(255,255,255,.16); }
            /* 🎯 রিয়েল আইকন (ইমোজির বদলে): 18+ ব্যাজ-লেখা + টেলিগ্রামের অফিসিয়াল ব্র্যান্ড আইকন */
            .corner-fab .fab-18-txt { font-size: 11.5px; font-weight: 900; color: #fff; letter-spacing: -.2px; line-height: 1; text-shadow: 0 1px 2px rgba(0,0,0,.4); }
            .corner-fab.fab-main i { font-size: 19px; color: #fff; }
            /* 📺 নেটিভ অ্যাড-নেটওয়ার্ক (Monetag/TADS): তাদের নিজের SDK/উইজেট নিজেরাই রেন্ডার করে
               (নিজেদের UI + নিজেদের ক্লোজ-বাটন) — আমাদের আলাদা কোনো কাস্টম অ্যাড-লেয়ার CSS লাগে না
               (মালিকের নির্দেশ: স্কিপ-লেয়ার/মিনি-অ্যাপ স্টাইল ওভারলে বাদ)। */
            /* ═══ Gopon Ghor-স্টাইল নতুন ফিচারের CSS (চিপ-রো, 👉 হাত, আনলক টাইমার, সাজেশন, অ্যাড-চেইন) ═══ */
            .act-chips-row { display: flex; align-items: center; gap: 8px; margin: 4px 0 18px; position: relative; flex-wrap: wrap; }
            .act-chip { flex: 1; min-width: 90px; display: flex; align-items: center; justify-content: center; gap: 6px; padding: 11px 10px; border-radius: 12px; font-size: 13.5px; font-weight: 800; border: 1px solid #334155; background: #0f172a; color: #cbd5e1; cursor: pointer; }
            .act-chip b { font-weight: 900; }
            body.oled-mode .act-chip { background: #050505; border-color: #1a1a1a; }
            .act-chip.act-like { border-color: rgba(239,68,68,.5); color: #f87171; }
            .act-chip.act-like.liked { background: linear-gradient(45deg,#ef4444,#b91c1c); color: #fff; border-color: #ef4444; }
            .act-chip.act-view { border-color: rgba(245,158,11,.55); color: #f59e0b; cursor: default; }
            .act-chip.act-share { border-color: rgba(34,197,94,.5); color: #4ade80; }
            .act-chip.act-like.like-pop { animation: likePop .35s cubic-bezier(.2,2.2,.4,1); }
            /* 👉 হাত: লাইক-চিপের ঠিক নিচে বসে উপরের দিকে তাকিয়ে (rotate -90°) বারবার ইশারা করে —
               Gopon Ghor-এর মতো "লাইক দাও" ইশারা; লাইক দিলেই সরে যায় */
            .like-hand { position: absolute; left: 24px; bottom: -24px; font-size: 22px; animation: handPoint 1.1s ease-in-out infinite; filter: drop-shadow(0 2px 6px rgba(0,0,0,.6)); z-index: 2; }
            @keyframes handPoint { 0%,100% { transform: rotate(-90deg) translateY(0) scale(1); } 50% { transform: rotate(-90deg) translateY(-6px) scale(1.15); } }
            /* 🔒 আনলক টাইমার (ছোট): প্রতিটি আনলক করা পার্ট-বাটনের পাশে ⏳ ঘড়ি + বাটনগুলোর নিচে ছোট লেখা */
            .ut-mini { margin-left: auto; padding: 4px 9px; border-radius: 8px; background: rgba(245,158,11,.16); border: 1px solid rgba(245,158,11,.5); color: #fbbf24; font-size: 12px; font-weight: 900; font-variant-numeric: tabular-nums; white-space: nowrap; }
            .ut-note-line { margin-top: 8px; font-size: 11px; color: #94a3b8; text-align: center; line-height: 1.5; }
            .suggest-head { display: flex; align-items: center; gap: 8px; margin: 18px 0 10px; font-size: 15px; font-weight: 900; color: #fbbf24; }
            .suggest-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
            .suggest-card { position: relative; background: #0f172a; border: 1px solid #1e293b; border-radius: 12px; overflow: hidden; cursor: pointer; }
            body.oled-mode .suggest-card { background: #050505; }
            .suggest-card img { width: 100%; aspect-ratio: 16/9; object-fit: cover; display: block; }
            .suggest-card .sg-title { font-size: 12.5px; font-weight: 700; color: #e2e8f0; padding: 8px 9px 4px; line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
            .suggest-card .sg-stats { display: flex; gap: 10px; padding: 0 9px 8px; font-size: 11px; color: #64748b; font-weight: 700; }
            .suggest-card .sg-stats .sg-view { color: #f59e0b; }
            .suggest-more-btn { width: 100%; padding: 12px; margin-top: 12px; border: none; border-radius: 12px; background: linear-gradient(45deg, #d97706, #b45309); color: #fff; font-weight: 800; font-size: 14px; cursor: pointer; }
            #chainSplash { position: fixed; inset: 0; z-index: 100000; background: rgba(0,0,0,.96); display: none; flex-direction: column; align-items: center; justify-content: center; gap: 14px; text-align: center; padding: 24px; }
            #chainSplash .cs-icon { font-size: 54px; }
            #chainSplash .cs-title { font-size: 20px; font-weight: 900; color: #fff; }
            #chainSplash .cs-sub { font-size: 13px; color: #94a3b8; }
            #chainSplash .cs-count { min-width: 74px; height: 74px; border-radius: 50%; border: 3px solid #7C6CFF; display: flex; align-items: center; justify-content: center; font-size: 28px; font-weight: 900; color: #C4B5FD; box-shadow: 0 0 24px rgba(124,108,255,.35); font-variant-numeric: tabular-nums; }
            #chainSplash .cs-spinner { width: 44px; height: 44px; border-radius: 50%; border: 4px solid rgba(124,108,255,.25); border-top-color: #7C6CFF; animation: csSpin 1s linear infinite; }
            @keyframes csSpin { to { transform: rotate(360deg); } }
            /* ═══ শেষ: Gopon Ghor-স্টাইল নতুন CSS ═══ */
            .bottom-nav { position: fixed; bottom: 0; left: 0; width: 100%; background: rgba(15, 23, 42, 0.95); backdrop-filter: blur(10px); border-top: 1px solid #1e293b; display: flex; justify-content: space-around; padding: 10px 0; z-index: 1000; }
            body.oled-mode .bottom-nav { background: rgba(0, 0, 0, 0.95); border-color: #1a1a1a; }
            .nav-item { display: flex; flex-direction: column; align-items: center; color: #64748b; font-size: 11px; font-weight: 600; cursor: pointer; border: none; background: none; }
            .nav-item i { font-size: 20px; margin-bottom: 3px; }
            .nav-item.active { color: #ef4444; }
            .modal { position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.85); display: none; align-items: flex-end; justify-content: center; z-index: 3000; }
            .modal-content { background: #1e293b; width: 100%; max-width: 400px; padding: 25px; border-radius: 20px 20px 0 0; max-height: 90vh; overflow-y: auto; position: relative; }
            body.oled-mode .modal-content { background: #000000; }
            .detail-img { width: 100%; height: 250px; object-fit: cover; border-radius: 12px; margin-bottom: 15px; }
            .detail-title { font-size: 22px; font-weight: 800; margin-bottom: 5px; }
            .detail-meta { color: #94a3b8; font-size: 14px; margin-bottom: 15px; }
            .close-icon { position: absolute; top: 12px; right: 15px; width: 32px; height: 32px; border-radius: 50%; background: rgba(0,0,0,0.6); color: #fff; font-size: 18px; display: flex; align-items: center; justify-content: center; cursor: pointer; border: none; }
            .dl-file-btn { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 15px; background: #0f172a; border: 1px solid #334155; color: white; font-weight: 700; border-radius: 10px; margin-bottom: 10px; cursor: pointer; }
            body.oled-mode .dl-file-btn { background: #050505; border-color: #1a1a1a; }
            .dl-file-btn i { color: #ef4444; font-size: 18px; }
            .dl-file-btn.unlocked i { color: #10b981; }
            .age-box { text-align: center; }
            .age-btn { width: 100%; padding: 15px; border-radius: 12px; font-weight: 700; border: none; font-size: 16px; cursor: pointer; margin-top: 15px; }
            .age-yes { background: #ef4444; color: white; }
            .age-no { background: #334155; color: white; }
            .ad-box { text-align: center; padding: 20px; }
            .ad-icon { font-size: 60px; margin-bottom: 10px; color: #fbbf24; }
            .ad-title { color: #fbbf24; font-size: 20px; font-weight: 800; margin-bottom: 15px; }
            .ad-box-orange { background: #ea580c; color: white; padding: 12px; border-radius: 8px; margin-bottom: 10px; font-weight: 600; }
            .ad-box-black { background: #000000; color: #e2e8f0; padding: 12px; border-radius: 8px; margin-bottom: 20px; font-size: 14px; }
            /* 📳 ভাইব্রেট-নোট বাদ (মালিকের নির্দেশ): "সহজ নিয়ম" লেখাটা মোডাল থেকে পুরোপুরি সরানো হয়েছে —
               টাইমার শেষ/ফিরে এলে মিনি অ্যাপ নিজেই ফোন ভাইব্রেট করায় (navigator.vibrate + HapticFeedback) */
            .ad-action-btn { width: 100%; padding: 15px; border-radius: 8px; font-weight: 700; border: none; font-size: 16px; cursor: pointer; margin-bottom: 10px; }
            .btn-ad-open { background: #ea580c; color: white; }
            .btn-ad-unlock { background: #10b981; color: white; }
            .btn-ad-tryagain { background: #ef4444; color: white; }
            .banner-slot { margin: 10px 15px 5px 15px; text-align: center; overflow: hidden; border-radius: 12px; }
            .banner-slot iframe, .banner-slot img { max-width: 100%; border: none; }
            .ad-progress { background: #334155; color: #fbbf24; padding: 10px; border-radius: 8px; margin-bottom: 10px; font-weight: 700; }
            .search-box { padding: 0 15px 15px; }
            .search-input { width: 100%; padding: 14px; border-radius: 12px; border: none; outline: none; background: #1e293b; color: #fff; font-size: 15px; border: 1px solid #334155; }
            body.oled-mode .search-input { background: #0a0a0a; border-color: #1a1a1a; }
            .profile-card { background: #1e293b; margin: 15px; border-radius: 16px; padding: 20px; border: 1px solid #334155; }
            body.oled-mode .profile-card { background: #0a0a0a; border-color: #1a1a1a; }
            .profile-action-btn { display: block; width: 100%; padding: 14px; border-radius: 12px; font-weight: 700; text-align: center; margin-bottom: 10px; border: none; color: white; text-decoration: none; cursor: pointer; font-size: 15px; transition: 0.2s; }
            .profile-action-btn:active { transform: scale(0.97); }
            .btn-dark-mode { background: #334155; display: flex; align-items: center; justify-content: center; gap: 10px; }
            .btn-fb { background: #1877F2; }
            .btn-main-ch { background: #24A1DE; }
            .btn-18-ch { background: #ef4444; }
            .btn-sax-grp { background: #8B5CF6; }
            .skeleton { background: #1e293b; border-radius: 12px; height: 160px; position: relative; overflow: hidden; }
            .skeleton::after { content: ""; position: absolute; top: 0; left: 0; width: 100%; height: 100%; background: linear-gradient(90deg, transparent, rgba(255,255,255,0.05), transparent); animation: shimmer 1.5s infinite; }
            @keyframes shimmer { 0% { transform: translateX(-100%); } 100% { transform: translateX(100%); } }
            .join-channel-btn { display: block; width: 100%; padding: 15px; border-radius: 12px; background: #24A1DE; color: white; font-weight: 700; text-decoration: none; font-size: 16px; text-align: center; margin-top: 15px; margin-bottom: 10px; box-shadow: 0 4px 10px rgba(36, 161, 222, 0.3); }
            
            /* ✅ Pagination Styles */
            .pagination-container { display: flex; justify-content: center; align-items: center; gap: 8px; padding: 20px 15px 80px 15px; }
            .page-btn { background: #1e293b; color: #cbd5e1; border: 1px solid #334155; padding: 10px 15px; border-radius: 10px; font-weight: 700; cursor: pointer; transition: 0.2s; font-size: 14px; }
            body.oled-mode .page-btn { background: #0a0a0a; border-color: #1a1a1a; }
            .page-btn:hover { background: #334155; color: white; }
            .page-btn.active { background: linear-gradient(45deg, #ef4444, #dc2626); color: white; border-color: #ef4444; box-shadow: 0 0 8px rgba(239, 68, 68, 0.3); }
            .page-btn:disabled { background: #1e293b; color: #475569; cursor: not-allowed; border-color: #1e293b; }

           /* নতুন মেটা রো (Year এবং Category এর জন্য) */
           .movie-meta-row {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-top: 5px;
           }
         .year-badge {
          background-color: rgba(251,146,60,.16);
          border: 1px solid rgba(251,146,60,.4);
          color: #fb923c;
          padding: 3px 8px;
          border-radius: 4px;
          font-size: 11px;
          font-weight: 700;
         }
         .cat-small-tag {
         background: rgba(255, 255, 255, 0.1);
         color: #cbd5e1;
         padding: 2px 6px;
         border-radius: 4px;
         font-size: 10px;
         margin-left: 4px;
         display: inline-block;
         }

         /* ========================= */
         /* 🗳️ রেটিং পোল (Movie Box-এর সেম সিস্টেম) — Must Watch / Good / Average */
         /* ========================= */
         .poll-wrap { margin: 16px 0 6px; }
         .poll-header { background: #232b3b; border: 1px solid #2f3a4f; border-radius: 16px; padding: 14px 16px; margin-bottom: 12px; }
         body.oled-mode .poll-header { background: #0a0a0a; border-color: #1a1a1a; }
         .poll-track { height: 10px; background: #3a4356; border-radius: 999px; overflow: hidden; }
         .poll-bar { height: 100%; width: 0%; background: #22d3ee; border-radius: 999px; transition: width .8s cubic-bezier(.22,1,.36,1); box-shadow: 0 0 10px rgba(34,211,238,.55); }
         .poll-headline { margin-top: 10px; font-size: 15px; color: #e2e8f0; }
         .poll-headline b { font-size: 18px; color: #fff; margin-right: 4px; }
         .poll-votes { margin-top: 4px; font-size: 13px; color: #94a3b8; }
         .poll-opt { display: flex; align-items: center; gap: 12px; padding: 13px 14px; border-radius: 16px; border: 1.5px solid transparent; margin-bottom: 10px; cursor: pointer; opacity: 0; transform: translateY(14px); animation: pollIn .45s cubic-bezier(.22,1,.36,1) forwards; transition: border-color .25s ease, box-shadow .25s ease; }
         .poll-opt:active { transform: scale(.985) !important; }
         @keyframes pollIn { to { opacity: 1; transform: translateY(0); } }
         .poll-opt.must { background: rgba(34,197,94,.14); border-color: rgba(34,197,94,.28); }
         .poll-opt.good { background: rgba(56,189,248,.13); border-color: rgba(56,189,248,.26); }
         .poll-opt.avg { background: rgba(245,158,11,.13); border-color: rgba(245,158,11,.26); }
         .poll-check { width: 26px; height: 26px; min-width: 26px; border-radius: 9px; border: 3px solid; display: flex; align-items: center; justify-content: center; font-size: 13px; color: transparent; transition: background .25s ease, color .25s ease, transform .25s cubic-bezier(.34,1.56,.64,1); }
         .poll-opt.must .poll-check { border-color: #22c55e; }
         .poll-opt.good .poll-check { border-color: #38bdf8; }
         .poll-opt.avg .poll-check { border-color: #f59e0b; }
         .poll-emoji { width: 46px; height: 46px; min-width: 46px; border-radius: 13px; display: flex; align-items: center; justify-content: center; font-size: 24px; }
         .poll-opt.must .poll-emoji { background: rgba(34,197,94,.28); }
         .poll-opt.good .poll-emoji { background: rgba(56,189,248,.26); }
         .poll-opt.avg .poll-emoji { background: rgba(245,158,11,.26); }
         .poll-txt { flex: 1; min-width: 0; }
         .poll-title { font-weight: 800; font-size: 16px; color: #fff; }
         .poll-sub { font-size: 12.5px; color: #cbd5e1; margin-top: 1px; }
         .poll-count { width: 46px; height: 46px; min-width: 46px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-weight: 800; font-size: 15px; color: #fff; }
         .poll-opt.must .poll-count { background: #16a34a; }
         .poll-opt.good .poll-count { background: #0284c7; }
         .poll-opt.avg .poll-count { background: #d97706; }
         /* ✅ ভোট দেওয়া অবস্থা — চেক ভরা + কার্ড গ্লো (ভোট উঠানো যায় না, শুধু বদলানো যায়) */
         .poll-opt.voted { box-shadow: 0 6px 18px rgba(0,0,0,.3); }
         .poll-opt.must.voted { border-color: #22c55e; }
         .poll-opt.good.voted { border-color: #38bdf8; }
         .poll-opt.avg.voted { border-color: #f59e0b; }
         .poll-opt.voted .poll-check { color: #fff; }
         .poll-opt.must.voted .poll-check { background: #22c55e; }
         .poll-opt.good.voted .poll-check { background: #38bdf8; }
         .poll-opt.avg.voted .poll-check { background: #f59e0b; }
         /* 🎬 পোল অ্যানিমেশন — ইমোজি বাউন্স + ব্যাজ পপ */
         .poll-emoji.bounce { animation: emojiBounce .5s cubic-bezier(.34,1.56,.64,1); }
         @keyframes emojiBounce { 0% { transform: scale(1); } 35% { transform: scale(1.3) rotate(-6deg); } 70% { transform: scale(.95) rotate(4deg); } 100% { transform: scale(1); } }
         .poll-count.pop { animation: countPop .45s cubic-bezier(.34,1.56,.64,1); }
         @keyframes countPop { 0% { transform: scale(1); } 40% { transform: scale(1.35); } 100% { transform: scale(1); } }
         .poll-note { font-size: 11.5px; color: #64748b; text-align: center; margin-top: 4px; line-height: 1.5; }

         /* ========================= */
         /* ✅ TRENDING SLIDER STYLES */
         /* ========================= */
         .trending-section-wrapper {
            background: rgba(30, 41, 59, 0.4);
            margin: 10px 15px 20px 15px;
            padding: 15px;
            border-radius: 16px;
            border: 1px solid #334155;
         }
         body.oled-mode .trending-section-wrapper { background: #0a0a0a; border-color: #1a1a1a; }

         .section-header { 
            padding-bottom: 10px; 
            font-size: 18px; 
            font-weight: 800; 
            color: #fff; 
            display: flex; 
            align-items: center; 
            gap: 8px; 
            margin-bottom: 10px;
         }
         .section-header i { color: #ff4b2b; }

         .trending-slider-container {
            overflow-x: auto;
            display: flex;
            gap: 15px;
            scroll-behavior: smooth;
            padding-bottom: 5px;
            -ms-overflow-style: none;  
            scrollbar-width: none;  
         }
         .trending-slider-container::-webkit-scrollbar { display: none; }

         .trending-card { 
            flex: 0 0 auto;
            width: 240px; /* Wide Thumbnail Size */
            background: #0f172a;
            border-radius: 12px;
            overflow: hidden;
            box-shadow: 0 4px 10px rgba(0,0,0,0.5);
            border: 2px solid #334155;
            cursor: pointer;
            position: relative;
            transition: transform 0.2s;
         }
         body.oled-mode .trending-card { background: #000; border-color: #1a1a1a; }
         .trending-card:active { transform: scale(0.95); }

         .poster-slider { 
            width: 100%; 
            aspect-ratio: 16/9; 
            position: relative; 
         }
         .poster-slider img { 
            width: 100%; 
            height: 100%; 
            object-fit: cover; 
            display: block; 
         }

         .badge-18-slider { 
            position: absolute; 
            top: 5px; 
            left: 5px; 
            background: #ef4444; 
            color: white; 
            font-size: 9px; 
            font-weight: 800; 
            padding: 2px 6px; 
            border-radius: 4px; 
            z-index: 2; 
            box-shadow: 0 2px 4px rgba(0,0,0,0.5);
         }

         .rank-badge {
            position: absolute;
            top: 5px;
            right: 5px;
            background: rgba(0, 0, 0, 0.7);
            color: #fbbf24;
            width: 24px;
            height: 24px;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 12px;
            font-weight: 800;
            z-index: 2;
            border: 1px solid #fbbf24;
         }

         .info-slider { 
            padding: 8px; 
         }
         .movie-title-slider { 
            font-size: 12px; 
            color: #fff; 
            font-weight: 600; 
            white-space: nowrap; 
            overflow: hidden; 
            text-overflow: ellipsis; 
            margin-bottom: 2px;
         }
         .movie-meta-slider {
            font-size: 10px;
            color: #94a3b8;
            display: flex;
            justify-content: space-between;
         }

         /* ═══ Movie Box-এর সেম আপডেট (এই বটের লাল থিমে): অ্যানিমেটেড ডাউনলোড বাটন + সিরিজ পেজিনেশন + 🏷️ ট্যাগ ব্যাজ + ❤️ লাইক ═══ */
         .dl-file-btn { position: relative; overflow: hidden; transition: transform .18s ease, box-shadow .18s ease, border-color .18s ease; animation: filePop .3s ease both; }
         @keyframes filePop { from { opacity: 0; transform: translateY(10px) scale(.95); } to { opacity: 1; transform: none; } }
         .dl-file-btn::after { content: ''; position: absolute; top: 0; left: -130%; width: 55%; height: 100%; background: linear-gradient(105deg, transparent, rgba(255,255,255,.10), transparent); transform: skewX(-18deg); animation: dlShimmer 3.4s ease-in-out infinite; pointer-events: none; }
         .dl-file-btn.unlocked::after { background: linear-gradient(105deg, transparent, rgba(16,185,129,.18), transparent); animation-duration: 2.4s; }
         .dl-file-btn:hover { transform: translateY(-2px); box-shadow: 0 10px 26px rgba(239,68,68,.25); }
         .dl-file-btn.unlocked:hover { box-shadow: 0 10px 26px rgba(16,185,129,.28); }
         .dl-file-btn i { animation: lockPulse 2.6s ease-in-out infinite; }
         .dl-file-btn.unlocked i { animation: unlockGlow 2.6s ease-in-out infinite; }
         @keyframes dlShimmer { 0% { left: -130%; } 55% { left: 140%; } 100% { left: 140%; } }
         @keyframes lockPulse { 0%, 100% { transform: scale(1); } 50% { transform: scale(1.16); } }
         @keyframes unlockGlow { 0%, 100% { text-shadow: 0 0 3px rgba(16,185,129,.25); } 50% { text-shadow: 0 0 12px rgba(16,185,129,.85); } }
         .dl-file-btn .dl-chev { font-size: 12px; color: #64748b; animation: none; }
         /* 🎬 সিরিজ পেজিনেশন: এপিসোড পেজ চিপ + ‹ › তীর + ⇅ Latest/Oldest ক্রম-টগল */
         .ep-pagination { display: flex; align-items: center; gap: 8px; margin: 4px 0 10px; }
         .ep-chip-row { flex: 1; display: flex; gap: 6px; overflow-x: auto; scrollbar-width: none; padding: 2px; }
         .ep-chip-row::-webkit-scrollbar { display: none; }
         .ep-page-chip { flex-shrink: 0; padding: 7px 12px; border-radius: 999px; border: 1px solid #ef4444; background: transparent; color: #fca5a5; font-weight: 700; font-size: 12px; cursor: pointer; white-space: nowrap; transition: all .18s ease; }
         .ep-page-chip.active { background: linear-gradient(45deg, #ef4444, #dc2626); color: #fff; border-color: #ef4444; animation: chipGlow 2.8s ease-in-out infinite; }
         @keyframes chipGlow { 0%, 100% { box-shadow: 0 4px 14px rgba(239,68,68,.35); } 50% { box-shadow: 0 4px 20px rgba(239,68,68,.6); } }
         .ep-nav-btn { flex-shrink: 0; width: 34px; height: 34px; border-radius: 50%; border: 1px solid #ef4444; background: transparent; color: #fca5a5; cursor: pointer; font-size: 12px; transition: all .18s ease; }
         .ep-nav-btn:hover:not(:disabled) { background: rgba(239,68,68,.15); }
         .ep-nav-btn:disabled { opacity: .35; cursor: default; }
         .ep-order-btn { flex-shrink: 0; padding: 8px 12px; border-radius: 999px; border: 1px solid #ef4444; background: rgba(239,68,68,.08); color: #fca5a5; font-weight: 700; font-size: 11.5px; cursor: pointer; white-space: nowrap; transition: all .18s ease; display: flex; align-items: center; gap: 6px; }
         .ep-order-btn:hover { background: rgba(239,68,68,.18); transform: translateY(-1px); }
         .ep-page-indicator { text-align: center; font-size: 12px; color: #94a3b8; margin: 2px 0 10px; }
         .ep-page-indicator i { color: #f87171; }
         body.oled-mode .ep-page-chip, body.oled-mode .ep-nav-btn, body.oled-mode .ep-order-btn { border-color: #b91c1c; }
         /* 🏷️ NEW/END ট্যাগ ব্যাজ — শুধুমাত্র সর্বশেষ এপিসোডের ডাউনলোড বাটনে (সিস্টেমে অন্য কোথাও নেই — মালিকের নির্দেশ) */
         .ep-tag-badge { position: absolute; top: 8px; right: 12px; padding: 2.5px 9px; border-radius: 999px; font-size: 10px; font-weight: 800; letter-spacing: .6px; box-shadow: 0 3px 8px rgba(0,0,0,.45); animation: badgePop .35s cubic-bezier(.2,.9,.3,1.4) both; z-index: 2; }
         .ep-tag-badge.tag-new { background: linear-gradient(135deg, #10b981, #059669); color: #fff; }
         .ep-tag-badge.tag-end { background: linear-gradient(135deg, #f59e0b, #d97706); color: #1e293b; }
         @keyframes badgePop { from { opacity: 0; transform: scale(.5); } to { opacity: 1; transform: scale(1); } }
         /* ❤️ লাইক বাটন + ইউনিক এনগেজমেন্ট অ্যানিমেশন (হার্ট বার্স্ট + পপ + গ্লো) */
         .act-btn { padding: 13px; border-radius: 12px; font-weight: 800; font-size: 14px; border: none; cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 8px; font-family: 'Inter', sans-serif; width: 100%; }
         .act-btn:active { transform: scale(0.97); }
         .act-like { background: rgba(239,68,68,0.12); border: 1px solid rgba(239,68,68,0.5); color: #f87171; }
         .act-like.liked { background: linear-gradient(45deg,#ef4444,#b91c1c); color: #fff; border-color: #ef4444; }
         .like-pop { animation: likePop .35s cubic-bezier(.2,2.2,.4,1); }
         @keyframes likePop { 0% { transform: scale(1); } 45% { transform: scale(1.18); } 100% { transform: scale(1); } }
         .act-like.liked { animation: likeGlow .6s ease; }
         @keyframes likeGlow { 0% { box-shadow: 0 0 0 0 rgba(239,68,68,.55); } 100% { box-shadow: 0 0 0 14px rgba(239,68,68,0); } }
         .burst-heart { position: fixed; pointer-events: none; z-index: 9999; animation: heartFly .85s ease-out forwards; }
         @keyframes heartFly { 0% { transform: translate(0,0) scale(.5); opacity: 1; } 70% { opacity: .9; } 100% { transform: translate(var(--tx), var(--ty)) scale(1.35); opacity: 0; } }
         @media (prefers-reduced-motion: reduce) { .dl-file-btn, .dl-file-btn i, .dl-file-btn::after, .ep-page-chip.active, .ep-tag-badge, .act-like.liked { animation: none !important; } }

        </style>
    </head>
    <body>
        <div id="welcomeScreen"><div class="ws-brand">BD Viral Box</div><div class="ws-bn"> ভাইরাল বক্স জগতে স্বাগতম</div></div>
        <header onclick="switchTab('home')"><div class="logo">BD Viral Box</div></header>

        <div id="tabHome" class="page-section active">
            <div class="search-box"><input type="text" id="searchInput" class="search-input" placeholder="🔍 খুঁজুন..."></div>
            <div class="banner-slot" id="bannerHome">__BANNER_HOME__</div>
            <div class="cat-row">
                <div class="cat-chip active" onclick="filterCat('Home', this)">HOME</div>
            </div>
            
            <!-- ✅ TRENDING NOW SLIDER -->
            <div class="trending-section-wrapper">
                <div class="section-header"><i class="fa-solid fa-fire"></i> Trending Now</div>
                <div class="trending-slider-container" id="trendingSlider">
                    <div style="width: 100%; text-align: center; color: #64748b; padding: 20px;">Loading...</div>
                </div>
            </div>

            <!-- ✅ RECENTLY ADDED HEADER -->
            <div style="padding: 0 15px 10px 15px;">
                <div class="section-header" style="margin-bottom: 5px; margin-left: 0px;">
                    <i class="fa-solid fa-clock"></i> Recently Added
                </div>
            </div>

            <div class="movie-list" id="movieListHome"><div class="skeleton"></div><div class="skeleton"></div></div>
            <div id="paginationHome" class="pagination-container"></div>
        </div>

        <div id="tabSearch" class="page-section"><div class="search-box" style="padding-top:15px;"><input type="text" id="searchInputMain" class="search-input" placeholder="🔍 সার্চ..." oninput="searchMovies()"></div><div class="movie-list" id="movieListSearch"></div><div id="paginationSearch" class="pagination-container"></div></div>
        <div id="tabFav" class="page-section"><h3 style="padding: 15px; color: #fbbf24;">❤️ ফেভারিট</h3><div class="movie-list" id="movieListFav"></div></div>
        
        <div id="tabSurprise" class="page-section">
            <div style="display: flex; flex-direction: column; align-items: center; justify-content: center; min-height: 60vh; text-align: center; padding: 20px;">
                <div style="font-size: 80px; margin-bottom: 20px; animation: pulse 1.5s infinite;">🎲</div>
                <h2 style="margin-bottom: 15px; color: #fbbf24;">মুভি রুলেট!</h2>
                <p style="color: #94a3b8; margin-bottom: 30px;">কী দেখবেন ঠিক করতে পারছেন না? বট আপনার জন্য একটি মুভি বেছে নিচ্ছে!</p>
                <button onclick="loadSurprise()" style="padding: 15px 40px; background: linear-gradient(45deg, #ff416c, #ff4b2b); color: white; border: none; border-radius: 30px; font-size: 18px; font-weight: 800; cursor: pointer; box-shadow: 0 0 20px rgba(255, 65, 108, 0.5);">🎲 Surprise Me!</button>
            </div>
        </div>

        <div id="tabProfile" class="page-section">
            <div class="profile-card">
                <div style="text-align: center; margin-bottom: 20px;"><h2 id="profileName">User</h2></div>
                <button class="profile-action-btn btn-dark-mode" onclick="toggleOledMode()">🌙 ডার্ক মোড (OLED) <span id="darkModeStatus">OFF</span></button>
                <a href="https://facebook.com/" class="profile-action-btn btn-fb" target="_blank">📘 Facebook Group</a>
                <a href="https://t.me/addlist/MwbWNafSFK4yZjhl" class="profile-action-btn btn-main-ch" target="_blank">🚀 Main Channel</a>
                <a href="https://t.me/+W5V9-mn08jMyYTE1" class="profile-action-btn btn-18-ch" target="_blank">🔴 18+ Channel</a>
                <a href="#" class="profile-action-btn btn-sax-grp" target="_blank">🔥 Sax Group</a>
                <div id="sponsorBtns"></div>
                <!-- 🧠 CPM: প্রোফাইল ব্যানার খালি — Profile ট্যাব খোলার মুহূর্তে JS দিয়ে মাউন্ট হয় (mountBannerSlot)।
                     পেজ-লোডে লুকানো সেকশনে ব্যানার লোড হলে ইউজার কিছু না দেখেই "মৃত" ইম্প্রেশন জমে, CPM পড়ে যায়। -->
                <div class="banner-slot" id="bannerProfile"></div>
            </div>
        </div>

        <!-- 🎯 কর্নারের ছোট চ্যানেল বাটন (আগের সিস্টেম): দুটো ছোট স্থির বাটন — 🔴 18+ চ্যানেল + 🚀 মেইন চ্যানেল -->
        <div class="corner-fabs">
            <a class="corner-fab fab-18" href="https://t.me/+W5V9-mn08jMyYTE1" target="_blank" aria-label="18+ চ্যানেল"><span class="fab-18-txt">18+</span></a>
            <a class="corner-fab fab-main" href="https://t.me/addlist/MwbWNafSFK4yZjhl" target="_blank" aria-label="মেইন চ্যানেল"><i class="fa-brands fa-telegram"></i></a>
        </div>

        <!-- 🧹 নেটিভ অ্যাড-স্ক্রিপ্টগুলো এখন আর body-তে মাউন্ট হয় না — সার্ভার থেকেই <head>-এ বসে আসে
             (TADS-এর অফিসিয়াল নিয়ম: "in <head>, before other scripts" — নাহলে signed-open যাচাই আর
             অ্যাড-ডেলিভারি ঠিক চলে না)। JS শুধু data-sdk নাম স্ক্যান করে। -->

        <div class="bottom-nav">
            <button class="nav-item active" onclick="switchTab('home', this)"><i class="fa-solid fa-house"></i>Home</button>
            <button class="nav-item" onclick="switchTab('search', this)"><i class="fa-solid fa-magnifying-glass"></i>Search</button>
            <button class="nav-item" onclick="switchTab('fav', this)"><i class="fa-solid fa-heart"></i>Favorites</button>
            <button class="nav-item" onclick="switchTab('surprise', this)"><i class="fa-solid fa-dice"></i>Surprise</button>
            <button class="nav-item" onclick="switchTab('profile', this)"><i class="fa-solid fa-user"></i>Profile</button>
        </div>

        <div id="ageModal" class="modal"><div class="modal-content age-box"><h2 style="color:#ef4444;">⚠️ বয়স সীমাবদ্ধতা</h2><p style="color:#cbd5e1; margin:15px 0;">আপনার বয়স কি ১৮ বছরের বেশি?</p><button class="age-btn age-yes" onclick="access18()">হ্যাঁ, আমি ১৮+</button><button class="age-btn age-no" onclick="closeModal('ageModal')">না</button></div></div>

        <div id="startModal" class="modal"><div class="modal-content age-box" style="text-align:center;"><i class="fa-solid fa-circle-check" style="font-size:60px; color:#4ade80;"></i><h2 style="color:#f59e0b;">🎉 সাকসেসফুল!</h2><p style="color:#cbd5e1; margin:15px 0;">আপনার ফাইল প্রস্তুত! নিচের বাটনে ক্লিক করে বট চ্যাট খুলুন, তারপর <b style="color:#22c55e;">START</b> চাপুন — ফাইলটি সাথে সাথেই আপনার বট-ইনবক্সে চলে আসবে।</p><button class="age-btn age-yes" onclick="openStartChat()">🤖 বটে যান</button><p style="color:#64748b; font-size:12px; margin:8px 0 0 0;">⚠️ অবশ্যই START চাপবেন — START চাপলেই ফাইলটা একা একা চলে আসবে, কোনো লেখা আসবে না!</p></div></div>

        <div id="detailModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('detailModal')"><i class="fa-solid fa-xmark"></i></button>
                <img id="detailImg" class="detail-img" src="">
                <h2 id="detailTitle" class="detail-title"></h2>
                <div id="detailMeta" class="detail-meta"></div>
                <div id="detailCats" style="margin-bottom: 15px;"></div>
                <!-- 🧠 CPM: ডিটেইলস ব্যানার খালি — মুভি খোলার মুহূর্তে JS দিয়ে মাউন্ট (লুকানো মোডালে পেজ-লোডে লোড = মৃত ইম্প্রেশন) -->
                <div class="banner-slot" id="bannerDetail"></div>
                <!-- ❤️👁↗ চিপ-রো (Gopon Ghor-স্টাইল): লাইক · ভিউ · শেয়ার — পোস্টারের ঠিক নিচেই -->
                <div class="act-chips-row" id="actChipsRow">
                    <button id="likeBtn" class="act-chip act-like" onclick="toggleLike()"><i class="fa-regular fa-heart"></i> <b id="chipLikeCount">0</b> লাইক</button>
                    <div class="act-chip act-view"><i class="fa-solid fa-eye"></i> <b id="chipViewCount">0</b> ভিউ</div>
                    <button class="act-chip act-share" onclick="shareCurrentMovie()"><i class="fa-solid fa-share-nodes"></i> শেয়ার</button>
                    <span class="like-hand" id="likeHand">👉</span>
                </div>
                <!-- 🔒 আনলক কাউন্টডাউন (Gopon Ghor-স্টাইল): বড় বক্স নেই — প্রতিটি আনলক করা
                     পার্ট-বাটনের পাশেই ছোট টাইমার বসে (renderUnlockTimers JS দিয়ে) + নিচে ছোট লেখা -->
                <div id="fileButtonsContainer"></div>
                <button class="dl-file-btn unlocked" style="background: linear-gradient(45deg, #2563eb, #1e40af);" onclick="shareCurrentMovie()"><span><i class="fa-solid fa-share-nodes"></i> 🔗 লিংক কপি করে শেয়ার করুন</span></button>
                <!-- 🔥 সাজেশন (Gopon Ghor-স্টাইল): মুভির পেজের নিচেই আরো ভিডিও — ইউজার যত খুলবে তত অ্যাড-ইম্প্রেশন -->
                <div id="suggestSection">
                    <div class="suggest-head"><i class="fa-solid fa-fire"></i> আরো ভিডিও দেখুন</div>
                    <div class="suggest-grid" id="suggestGrid"></div>
                    <button id="suggestMoreBtn" class="suggest-more-btn" style="display:none;" onclick="loadMoreSuggestions()">🔥 আরো দেখুন</button>
                </div>
                <div class="banner-slot" id="bannerDetailBottom"></div>
            </div>
        </div>

        <div id="adModal" class="modal">
            <div class="modal-content ad-box">
                <div class="ad-icon">📺</div>
                <h2 class="ad-title">সতর্কতা!</h2>
                <div id="adProgress" class="ad-progress"></div>
                <div class="ad-box-orange">ডাউনলোড করতে হলে অবশ্যই বিজ্ঞাপন দেখুন!</div>
                <div class="ad-box-black" id="adBoxBlack"><span id="adStepText">লিংকে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b id="adWaitText">__AD_WAIT__ সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই ফাইলটি অটোমেটিক পাঠানো হবে!</span></div>
                <button class="ad-action-btn btn-ad-open" id="adClickBtn" onclick="openAdLink()">বিজ্ঞাপন খুলুন</button>
                <!-- 🚫 মালিকের নতুন নির্দেশ (Movie Box-এর সেম ফ্লো): "✅ অ্যাড দেখে ফিরে এসেছি" যাচাই-বাটন আর নেই —
                     ১০ সেকেন্ড শেষ হয়ে অ্যাপে ফিরতেই অটোমেটিক "Sending File..." + ফাইল ডেলিভারি (কোনো বাটন-চাপ লাগবে না) -->
            </div>
        </div>

        <!-- 🆕 ইন-অ্যাপ অ্যাড-ব্রাউজার (Movie Box-এর সেম সিস্টেম কপি — মনিটেগ-স্টাইল রেফারেন্স):
             ডাইরেক্ট-লিঙ্ক আর বাইরের ব্রাউজারে না নিয়ে মিনি-অ্যাপের ভিতরেই ওয়েবসাইট-ভিউ:
             টপ-বারে "Ad" ব্যাজ + লোগো + বটের নাম (BD Viral Bot) + কাউন্টডাউন + ✕ বাটন।
             • কাউন্টডাউন শুরু হয় iframe-এর অ্যাড-পেজ লোড হলে ("লোড হচ্ছে…" চিপ);
               ৭ সে-তে লোড না হলে ক্যাশ-বাস্টার রিট্রাই, ১২ সে-তেও না হলে সেফটি-স্টার্ট (গেট কখনো আটকায় না)
             • ✕ চাপলে সময়ের আগে বাধা ("X সেকেন্ড বাকি"), শেষ হলে বন্ধ করা যায়
             • iOS/Mac/পিসি-তে অটো বাইরের-ব্রাউজার মোড — কাউন্টডাউন-ওভারলে দুই পথেই চলে -->
        <style>
            #inappAdBrowser { position:fixed; inset:0; z-index:99999; background:#0B0F1F; display:none; flex-direction:column; }
            #inappAdBar { display:flex; align-items:center; gap:8px; padding:9px 12px; background:#111827; border-bottom:1px solid #1F2A44; flex:0 0 auto; min-height:52px; box-sizing:border-box; }
            .inapp-ad-badge { background:#FBBF24; color:#111; font-size:12px; font-weight:900; padding:3px 9px; border-radius:7px; letter-spacing:.4px; flex:0 0 auto; }
            .inapp-ad-logo { width:26px; height:26px; border-radius:8px; background:linear-gradient(45deg,#ff416c,#ff4b2b); color:#fff; font-weight:900; font-size:15px; display:flex; align-items:center; justify-content:center; flex:0 0 auto; }
            .inapp-ad-name { font-size:15px; font-weight:800; color:#F3F4F6; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; flex:0 1 auto; }
            #inappAdTimerChip { font-size:12px; font-weight:800; color:#C4B5FD; background:rgba(124,108,255,.16); border:1px solid rgba(124,108,255,.35); padding:4px 10px; border-radius:999px; white-space:nowrap; flex:0 0 auto; }
            #inappAdTimerChip.done { color:#4ADE80; background:rgba(74,222,128,.14); border-color:rgba(74,222,128,.4); }
            #inappAdCloseBtn { width:34px; height:34px; border-radius:50%; background:#EF4444; color:#fff; font-size:16px; font-weight:900; border:none; cursor:pointer; flex:0 0 auto; display:flex; align-items:center; justify-content:center; opacity:.45; }
            #inappAdCloseBtn.done { opacity:1; animation:inappPulse 1.4s infinite; }
            #inappAdCloseBtn.shake { animation:inappShake .45s; opacity:1; }
            #inappAdBackBtn, #inappAdReloadBtn { width:32px; height:32px; border-radius:50%; background:rgba(148,163,184,.16); color:#CBD5E1; font-size:17px; font-weight:900; border:1px solid rgba(148,163,184,.35); cursor:pointer; flex:0 0 auto; display:flex; align-items:center; justify-content:center; }
            #inappAdBackBtn:active, #inappAdReloadBtn:active { background:rgba(148,163,184,.34); }
            @keyframes inappPulse { 0%,100% { box-shadow:0 0 0 0 rgba(239,68,68,.55); } 50% { box-shadow:0 0 0 8px rgba(239,68,68,0); } }
            @keyframes inappShake { 0%,100% { transform:translateX(0); } 20% { transform:translateX(-5px); } 40% { transform:translateX(5px); } 60% { transform:translateX(-4px); } 80% { transform:translateX(4px); } }
            #inappAdProg { height:3px; background:#1F2A44; flex:0 0 auto; }
            #inappAdProg i { display:block; height:100%; width:100%; background:linear-gradient(90deg,#7C6CFF,#22D3EE); transition:width .25s linear; }
            #inappAdFrame { flex:1 1 auto; width:100%; border:none; background:#fff; }
        </style>
        <div id="inappAdBrowser">
            <div id="inappAdBar">
                <button id="inappAdBackBtn" onclick="inappAdBack_()" title="ফিরে যান (বিজ্ঞাপন বাদ)">←</button>
                <span class="inapp-ad-badge">Ad</span>
                <span class="inapp-ad-logo">B</span>
                <span class="inapp-ad-name">BD Viral Bot</span>
                <span id="inappAdTimerChip">⏳ ...</span>
                <button id="inappAdReloadBtn" onclick="inappAdReload_()" title="অ্যাড-পেজ রিলোড">⟳</button>
                <button id="inappAdCloseBtn" onclick="inappAdCloseClick_()">✕</button>
            </div>
            <div id="inappAdProg"><i id="inappAdProgBar"></i></div>
            <iframe id="inappAdFrame" src="about:blank" sandbox="allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-forms allow-top-navigation-by-user-activation" allow="autoplay; fullscreen; encrypted-media; picture-in-picture; clipboard-write; storage-access" referrerpolicy="no-referrer-when-downgrade"></iframe>
        </div>

        <!-- ⏳ অ্যাড-চেইন স্প্ল্যাশ (Gopon Ghor-স্টাইল): "Preparing Premium Ad..." স্ক্রিন — অ্যাড খোলার আগে
             আর এক অ্যাড শেষ হয়ে পরের অ্যাড খোলার আগে প্যানেল-সেট সেকেন্ড (ডিফল্ট ৩) কাউন্টডাউন দেখায়,
             তারপর অ্যাড আপনি-আপনি খুলে যায় — ইউজারের কোনো বাটন-চাপ লাগে না -->
        <div id="chainSplash">
            <div class="cs-icon">📺</div>
            <div class="cs-title" id="chainSplashTitle">Preparing Premium Ad...</div>
            <div class="cs-sub" id="chainSplashSub">প্রিমিয়াম অ্যাড প্রস্তুত হচ্ছে… অপেক্ষা করুন</div>
            <div class="cs-spinner" id="chainSplashSpin"></div>
            <div class="cs-count" id="chainSplashCount" style="display:none;">3</div>
        </div>

        <!-- 🎯 "ফাইলটি প্রস্তুত!" গেট — ব্রডকাস্ট/লগ চ্যানেল পোস্ট/শেয়ার লিংকে Watch Now চাপলে সবাই আগে এটা দেখবে (Movie Box-এর সেম সিস্টেম).
             Watch Now ক্লিকে অ্যাড খুলবে → প্যানেল-সেট সেকেন্ড (ডিফল্ট ৫) পূর্ণ হলে ফিরে এসেই ফোন ভাইব্রেট করবে →
             ফিরে এসে "ফাইলটি দেখুন" চাপলেই মুভির পেজ খুলবে। ডাউনলোড গেট আগের মতোই আলাদাভাবে কাজ করবে। -->
        <div id="fileGateModal" class="modal">
            <div class="modal-content" style="text-align: center;">
                <button class="close-icon" onclick="closeModal('fileGateModal')"><i class="fa-solid fa-xmark"></i></button>
                <div class="ad-icon">🎉</div>
                <h2 class="ad-title">ফাইলটি প্রস্তুত!</h2>
                <div class="ad-box-black">✨ সুখবর! আপনি এই ফাইলটি পাচ্ছেন: <b id="gateMovieTitle"></b><br><br>নিচের <b>Watch Now</b> বাটনে ক্লিক করে ফাইলটি দেখুন।</div>
                <button class="ad-action-btn btn-ad-open" id="gateWatchBtn" onclick="gateNextStep()">🎬 Watch Now</button>
                <button class="ad-action-btn" style="background:#334155; color:#fff;" onclick="closeModal('fileGateModal')">❌ বন্ধ করুন</button>
                <p style="color:#64748b; font-size:12px; margin-top:8px;">✨ প্রতিদিন নতুন মুভি আপডেট পেতে চ্যানেলে জয়েন করুন।</p>
            </div>
        </div>

        <div id="successModal" class="modal">
            <div class="modal-content" style="text-align: center; padding-top: 40px;">
                <i class="fa-solid fa-circle-check" style="font-size:70px; color:#4ade80; margin-bottom:20px;"></i>
                <h2>ফাইল পাঠানো হয়েছে!</h2>
                <p style="color:#94a3b8; margin-top:10px;">বট চেক করুন। নতুন মুভি আপডেট পেতে চ্যানেলে জয়েন করুন!</p>
                <a href="https://t.me/addlist/MwbWNafSFK4yZjhl" target="_blank" class="join-channel-btn">🚀 Join Channel</a>
                <button id="successOfferBtn" class="ad-action-btn btn-ad-open" style="background: linear-gradient(45deg, #d97706, #b45309); margin-top: 15px;" onclick="openSuccessOffer()">🔥 আজকের স্পেশাল অফার দেখুন!</button>
                <button class="dl-file-btn unlocked" onclick="goToBotForFile();"><i class="fa-solid fa-check"></i> বটে যান</button>
                <!-- 🧠 CPM: সাকসেস মোডালের ব্যানার খালি — ফাইল পাঠানোর পর মোডাল খুলবে তখনই JS দিয়ে মাউন্ট হয় -->
                <div class="banner-slot" id="bannerSuccess"></div>
            </div>
        </div>

        <!-- 📡 সেন্ডিং স্ক্রিন (Movie Box-এর সেম সিস্টেম): অ্যাডের ১০ সেকেন্ড শেষ হলে / ডাউনলোড চাপলে
             আগে এই "Sending File..." স্ক্রিনটা আসবে — তারপর বট অটোমেটিক রিডাইরেক্ট করে ইউজারকে বট-চ্যাটে নিয়ে যাবে,
             ফাইল আগেই বট-ইনবক্সে পৌঁছে যায়। এখানে কোনো START-টেক্সট বা ওয়েলকাম আর দেখানো হয় না। -->
        <style>
            #sendingOverlay { display: none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: 5000; background: rgba(2, 6, 23, 0.94); backdrop-filter: blur(6px); flex-direction: column; align-items: center; justify-content: center; text-align: center; padding: 24px; }
            .sending-spinner { width: 64px; height: 64px; border-radius: 50%; border: 6px solid rgba(239, 68, 68, 0.18); border-top-color: #ef4444; animation: sendspin 0.9s linear infinite; }
            @keyframes sendspin { to { transform: rotate(360deg); } }
            .sending-title { color: #ef4444; font-weight: 800; font-size: 22px; margin-top: 20px; }
            .sending-sub { color: #e2e8f0; font-size: 14px; margin-top: 8px; max-width: 300px; line-height: 1.5; }
            .sending-open-btn { display: none; margin-top: 22px; background: linear-gradient(45deg, #ff416c, #ff4b2b); color: #fff; border: none; border-radius: 10px; padding: 12px 26px; font-size: 15px; font-weight: 700; cursor: pointer; }
        </style>
        <div id="sendingOverlay">
            <div class="sending-spinner"></div>
            <div id="sendingTitle" class="sending-title">Sending File...</div>
            <div id="sendingSub" class="sending-sub">Please wait, video is going to your bot inbox!</div>
            <button id="sendingOpenBtn" class="sending-open-btn" onclick="openBotForFile()"><i class="fa-solid fa-robot"></i> 🤖 Open Bot</button>
        </div>

        <script>
            // Live Active Ping
            try {
                const tgPingUser = window.Telegram?.WebApp?.initDataUnsafe?.user;
                if (tgPingUser && tgPingUser.id) {
                    fetch('/api/user/ping', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({user_id: tgPingUser.id})
                    });
                    setInterval(() => {
                        fetch('/api/user/ping', {
                            method: 'POST',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({user_id: tgPingUser.id})
                        });
                    }, 480000);  // 💰 ৩০ সে → ৮ মিনিট: পিং-রেসপন্স ব্যান্ডউইথ বছরে কয়েক MB-এ নামল (Movie Box-এর সেম সিস্টেম)
                }
            } catch(e) {}

            let tg = window.Telegram.WebApp; tg.expand();
            const ADULT_DIRECT_LINKS = __ADL_JSON__; const SPONSOR_BTNS = __SPONSOR_JSON__; const AD_COUNT = __AD_COUNT__; const AD_WAIT = __AD_WAIT__; const INIT_DATA = tg.initData || "";
            let uid = tg.initDataUnsafe && tg.initDataUnsafe.user ? tg.initDataUnsafe.user.id : 0; 
            let isUserVip = false; 
            let isAdmin = false; // Admin Variable
            // 🛡️ নেটিভ-অ্যাড ফেজ (কাউন্টডাউন শেষ → Monetag/TADS চলছে/ভেরিফাই চলছে) — এই সময় blur/focus-হ্যান্ডলার চুপ থাকবে।
            // ⚠️ এই লাইনে সব ডিক্লারেশন একসাথে — `//` কমেন্ট কখনো লাইনের মাঝে বসাতে নেই (কমেন্টের পরের অর্ধেক গিলে ফেলে — BOT_USER মৃত্যু-বাগ ছিল)
            let activeCat = "Home"; let userFavs = []; let active18Btn = null; let activeFileId = null; let activeIsAdult = false; let adStartTime = 0; let adNativePhase = false; let currentViewMovies = []; let BOT_USER = "__BOT_USER__"; let currentDetailId = "";
            // 🛡️ সার্ভার-সাইড গেট স্টেট (Movie Box BD-এর সেম সিস্টেম): gate_id/away-time সার্ভারেই আসল
            let adSettings = { ad_wait: __AD_WAIT__, ad_count: __AD_COUNT__, series_per_page: 10 };
            let currentGateId = null; let gateOpening = false; let adRound = 0; let adBuzzDone = false; let adAutoTriggered = false;  // 📡 অটো-সেন্ড ফ্লো গার্ড (Movie Box-এর সেম সিস্টেম): একবারই ট্রিগার
            // 🔥🔒 Gopon Ghor-স্টাইল নতুন স্টেট: সাজেশন লিস্ট + আনলক কাউন্টডাউন টাইমার
            let suggestState = { list: [], shown: 0 }; let unlockTickTimer = null; let unlockLeftSec = 0;
            function fmtN(n) { n = parseInt(n) || 0; if (n >= 1000000) return (n/1000000).toFixed(1).replace(/\\.0$/,'') + 'M'; if (n >= 1000) return (n/1000).toFixed(1).replace(/\\.0$/,'') + 'K'; return String(n); }
            /* 🕐 কতদিন আগে (Gopon Ghor-এর মতো): ১০ মিনিট আগে / ৩ দিন আগে; ৭ দিনের বেশি পুরনো হলে
               তারিখ (২২ ডিসেম্বর ২০২৬)। created_at ISO স্ট্রিং বা Date — দুটোতেই কাজ করে। */
            function fmtAgo(v) {
                if (!v) return '';
                try {
                    let d = (v instanceof Date) ? v : new Date(String(v).length && !isNaN(Date.parse(v)) ? Date.parse(v) : (new Date(String(v).replace(' ', 'T') + 'Z')));
                    let ms = Date.now() - d.getTime();
                    if (!(ms > 0)) return '';
                    let mn = Math.floor(ms / 60000);
                    if (mn < 1) return 'এইমাত্র';
                    if (mn < 60) return bnD(mn) + ' মিনিট আগে';
                    let h = Math.floor(mn / 60);
                    if (h < 24) return bnD(h) + ' ঘণ্টা আগে';
                    let dd = Math.floor(h / 24);
                    if (dd <= 7) return bnD(dd) + ' দিন আগে';
                    let mo = ['জানুয়ারি','ফেব্রুয়ারি','মার্চ','এপ্রিল','মে','জুন','জুলাই','আগস্ট','সেপ্টেম্বর','অক্টোবর','নভেম্বর','ডিসেম্বর'];
                    return bnD(d.getDate()) + ' ' + mo[d.getMonth()] + ' ' + bnD(d.getFullYear());
                } catch(e) { return ''; }
            }
            function bnD(x) { return String(x).replace(/[0-9]/g, function(c) { return '০১২৩৪৫৬৭৮৯'[+c]; }); }

            // 📳 ভাইব্রেশন হেল্পার (মালিকের নির্দেশ) — বট আর কোনো "🔔" মেসেজ পাঠায় না; ফোন কাঁপবে মিনি অ্যাপের নিজের কলে:
            // 'success' = টাইমার শেষ/ফাইল রেডি (শক্ত লম্বা ভাইব্রেশন), 'warn' = সময়ের আগে ফিরে এসেছে (ছোট),
            // 'tap' = বাটন-ক্লিক ("বটে যান" সহ)। navigator.vibrate + Telegram HapticFeedback দুটোই ট্রাই করে —
            // তাই সব অ্যান্ড্রয়েড/আইফোনেই কাঁপবে (আইফোনে Telegram-এর নিজের হ্যাপটিক)।
            function vbVibrate(kind) {
                try { if (navigator.vibrate) navigator.vibrate(kind === 'success' ? [320,140,320,140,520] : (kind === 'warn' ? [130,90,130] : [200,90,200])); } catch(e) {}
                try {
                    if (!tg.HapticFeedback) return;
                    if ((kind === 'success' || kind === 'warn') && tg.HapticFeedback.notificationOccurred) tg.HapticFeedback.notificationOccurred(kind === 'success' ? 'success' : 'warning');
                    else if (tg.HapticFeedback.impactOccurred) tg.HapticFeedback.impactOccurred('medium');
                } catch(e) {}
            }
            let adAwayMs = 0; let adAwayStart = null; let adWasHidden = false; let adCountdownTimer = null; let lastGateLink = '';
            let homeCurrentPage = 1;
            let searchCurrentPage = 1;
            let trendingMovies = []; 

            setTimeout(function() { document.getElementById('welcomeScreen').classList.add('hide'); }, 2500);
            if(tg.initDataUnsafe && tg.initDataUnsafe.user) { document.getElementById('profileName').innerText = tg.initDataUnsafe.user.first_name; }
            
            async function fetchUserInfo() { 
                try { 
                    const res = await fetch('/api/user/' + uid); 
                    const data = await res.json(); 
                    isUserVip = data.vip; 
                    isAdmin = data.is_admin || false; // Set Admin Status
                } catch(e) {} 
            }
            
            function switchTab(tabName, btnEl) { document.querySelectorAll('.page-section').forEach(function(el) { el.classList.remove('active'); }); document.querySelectorAll('.nav-item').forEach(function(el) { el.classList.remove('active'); }); if(tabName === 'home') { activeCat = 'Home'; homeCurrentPage = 1; document.querySelectorAll('.cat-chip').forEach(function(el) { el.classList.remove('active'); }); var fc = document.querySelector('.cat-chip'); if(fc) fc.classList.add('active'); } document.getElementById('tab' + tabName.charAt(0).toUpperCase() + tabName.slice(1)).classList.add('active'); if(btnEl) btnEl.classList.add('active'); if(tabName === 'home') loadHomeMovies(1); if(tabName === 'fav') loadFavorites(); if(tabName === 'profile') mountBannerSlot('bannerProfile'); window.scrollTo({top:0, behavior:'smooth'}); }
            function filterCat(cat, btnEl) { activeCat = cat; homeCurrentPage = 1; document.querySelectorAll('.cat-chip').forEach(function(el) { el.classList.remove('active'); }); btnEl.classList.add('active'); loadHomeMovies(1); }
            
            function verify18(btnEl) { active18Btn = btnEl; if(localStorage.getItem('isAdult')) { if(btnEl) filterCat('Adult Content', btnEl); } else { document.getElementById('ageModal').style.display = 'flex'; } }
            function access18() { localStorage.setItem('isAdult', 'true'); closeModal('ageModal'); if(active18Btn) { filterCat('Adult Content', active18Btn); } else { loadHomeMovies(1); } }
            
            function closeModal(id) { document.getElementById(id).style.display = 'none'; }
            function toggleOledMode() { document.body.classList.toggle('oled-mode'); let sEl = document.getElementById('darkModeStatus'); if(document.body.classList.contains('oled-mode')) { sEl.innerText = 'ON'; localStorage.setItem('oledMode', 'true'); } else { sEl.innerText = 'OFF'; localStorage.setItem('oledMode', 'false'); } }
            if(localStorage.getItem('oledMode') === 'true') { document.body.classList.add('oled-mode'); document.getElementById('darkModeStatus').innerText = 'ON'; }
            
            // ✅ TRENDING SLIDER LOAD FUNCTION
            async function loadTrending() {
                try {
                    const res = await fetch('/api/movies/trending');
                    const movies = await res.json();
                    trendingMovies = movies;
                    const container = document.getElementById('trendingSlider');
                    
                    if (movies.length === 0) {
                        document.querySelector('.trending-section-wrapper').style.display = 'none';
                        return;
                    }

                    container.innerHTML = movies.map((m, index) => {
                        const badgeHtml = m.categories && m.categories.includes('Adult Content') 
                            ? '<div class="badge-18-slider">18+</div>' 
                            : '';
                        
                        const imgUrl = `/api/image/${m.photo_id}`;
                        const rank = index + 1;

                        return `
                        <div class="trending-card" onclick="openTrendingDetail(${index})">
                            <div class="poster-slider">
                                <img src="${imgUrl}" loading="lazy" alt="${m.title}">
                                ${badgeHtml}
                                <div class="rank-badge">${rank}</div>
                            </div>
                            <div class="info-slider">
                                <div class="movie-title-slider">${m.title}</div>
                                <div class="movie-meta-slider">
                                    <span>${m.quality || 'HD'}</span>
                                    ${m.year ? `<span>${m.year}</span>` : ''}
                                </div>
                            </div>
                        </div>
                        `;
                    }).join('');

                    startAutoSlider('trendingSlider');
                    
                } catch (error) {
                    console.error("Trending Error:", error);
                    document.querySelector('.trending-section-wrapper').style.display = 'none';
                }
            }

            // Auto Scroll Function (Updated)
            function startAutoSlider(sliderId) {
                const slider = document.getElementById(sliderId);
                if(!slider) return;

                const intervalId = setInterval(() => {
                    const cardWidth = 260; // 240px card + 20px gap
                    const maxScroll = slider.scrollWidth - slider.clientWidth;
                    
                    if (slider.scrollLeft >= maxScroll) {
                        slider.scrollTo({ left: 0, behavior: 'smooth' });
                    } else {
                        slider.scrollBy({ left: cardWidth, behavior: 'smooth' });
                    }
                }, 3000); 
            }

            function openTrendingDetail(index) {
                const originalView = currentViewMovies;
                currentViewMovies = trendingMovies;
                openDetail(index);
                currentViewMovies = originalView;
            }

            // ✅ Pagination Functions
            async function loadHomeMovies(page = 1) { 
                homeCurrentPage = page;
                const list = document.getElementById('movieListHome'); 
                list.innerHTML = '<div class="skeleton"></div>'; 
                try { 
                    const res = await fetch('/api/list?cat='+activeCat+'&uid='+uid+'&page='+page); 
                    const data = await res.json(); 
                    currentViewMovies = data.movies || []; 
                    let cardsHtml = currentViewMovies.map(function(m, index) { return createMovieCard(m, index, 'home'); }); if(cardsHtml.length > 4) cardsHtml.splice(4, 0, sponsoredCardHtml()); if(cardsHtml.length > 11) cardsHtml.splice(11, 0, sponsoredCardHtml()); list.innerHTML = cardsHtml.length > 0 ? cardsHtml.join('') : '<p style="text-align:center; color:#64748b; padding:30px;">কোনো মুভি পাওয়া যায়নি!</p>';
                    renderPagination(data.total_pages, homeCurrentPage, 'paginationHome', 'loadHomeMovies'); 
                } catch(e) {} 
            }

            async function searchMovies(page = 1) { 
                const q = document.getElementById('searchInputMain').value.trim(); 
                const list = document.getElementById('movieListSearch'); 
                if(!q) { list.innerHTML = ''; document.getElementById('paginationSearch').innerHTML = ''; return; } 
                searchCurrentPage = page;
                try { 
                    const res = await fetch('/api/list?q='+encodeURIComponent(q)+'&uid='+uid+'&page='+page); 
                    const data = await res.json(); 
                    currentViewMovies = data.movies || []; 
                    let cardsHtmlS = currentViewMovies.map(function(m, index) { return createMovieCard(m, index, 'search'); }); if(cardsHtmlS.length > 4) cardsHtmlS.splice(4, 0, sponsoredCardHtml()); list.innerHTML = cardsHtmlS.length > 0 ? cardsHtmlS.join('') : '<p style="text-align:center; color:#64748b;">খুঁজে পাওয়া যায়নি!</p>';
                    renderPagination(data.total_pages, searchCurrentPage, 'paginationSearch', 'searchMovies'); 
                } catch(e) {} 
            }

            function renderPagination(totalPages, currentPage, containerId, functionName) {
                const container = document.getElementById(containerId);
                if(totalPages <= 1) { container.innerHTML = ''; return; }
                let html = '';
                html += `<button class="page-btn" onclick="${functionName}(${currentPage - 1})" ${currentPage === 1 ? 'disabled' : ''}><i class="fa-solid fa-chevron-left"></i> Prev</button>`;
                let startPage = Math.max(1, currentPage - 1);
                let endPage = Math.min(totalPages, currentPage + 1);
                if(startPage > 1) { html += `<button class="page-btn" onclick="${functionName}(1)">1</button>`; if(startPage > 2) html += `<span style="color:#64748b;">...</span>`; }
                for(let i = startPage; i <= endPage; i++) { html += `<button class="page-btn ${i === currentPage ? 'active' : ''}" onclick="${functionName}(${i})">${i}</button>`; }
                if(endPage < totalPages) { if(endPage < totalPages - 1) html += `<span style="color:#64748b;">...</span>`; html += `<button class="page-btn" onclick="${functionName}(${totalPages})">${totalPages}</button>`; }
                html += `<button class="page-btn" onclick="${functionName}(${currentPage + 1})" ${currentPage === totalPages ? 'disabled' : ''}>Next <i class="fa-solid fa-chevron-right"></i></button>`;
                container.innerHTML = html;
                window.scrollTo({top:0, behavior:'smooth'});
            }

            function createMovieCard(m, index, srcName) {
                let isFav = userFavs.includes(m._id);
                let isAdult = m.categories && m.categories.includes("Adult Content");
                let isVerified = localStorage.getItem('isAdult') === 'true';
                let catsHtml = (m.categories || []).map(function(c) { return `<span class="movie-cat-tag">${c}</span>`; }).join('');
                let imgSrc = (isAdult && !isVerified) ? 'https://via.placeholder.com/300x169/1e293b/f59e0b?text=18%2B+🔒' : `/api/image/${m.photo_id}`;
                let lockOverlay = (isAdult && !isVerified) ? `<div class="adult-lock-overlay"><i class="fa-solid fa-lock"></i></div>` : '';
                // 🎬 সোর্স পাস (home/search/fav) — সিরিজ খুললে কোন ক্রমে দেখাবে সেটার ডিফল্ট ঠিক করে (হোম = সর্বশেষ এপিসোড আগে)
                let clickAction = (isAdult && !isVerified) ? `onclick="verify18(null)"` : `onclick="openDetail(${index}${srcName ? ", '" + srcName + "'" : ''})"`;

                /* 👁❤️🕐 স্ট্যাটস রো (Gopon Ghor-এর মতো — পোস্টারের নিচেই): রিয়েল ভিউ (কমলা চোখ),
                   কমলা হার্ট-লাইক, ডানে কতদিন আগে শেয়ার হয়েছে (১০ মিনিট আগে / ৩ দিন আগে / ২২ ডিসেম্বর ২০২৬)।
                   আগের অ্যাডমিন-ওয়ালা "রিয়েল ভিউ" ব্যাজ বাদ — এখন সবার জন্যই নিচে এই রোতে দেখা যাবে। */
                let statsRow = `<div style="display:flex; align-items:center; gap:12px; padding:6px 10px 0; font-size:11.5px; font-weight:800;"><span style="color:#f59e0b;"><i class="fa-solid fa-eye"></i> ${fmtN(m.views || 0)}</span><span style="color:#f59e0b;"><i class="fa-solid fa-heart"></i> ${fmtN(m.likes || 0)}</span><span style="margin-left:auto; color:#94a3b8; font-weight:700;">${fmtAgo(m.created_at)}</span></div>`;

    return `<div class="movie-card" ${clickAction}>
                <div style="position: relative; flex-shrink: 0;">
                    <img src="${imgSrc}" style="width: 100%; aspect-ratio: 16/9; object-fit: cover;">
                    ${lockOverlay}
                </div>
                <div class="movie-info">
                    <div class="movie-title">${m.title}</div>
                    ${statsRow}
                    <div class="movie-meta-row">
                        <div class="left-meta">
                            ${m.year ? `<span class="year-badge">${m.year}</span>` : ''}
                        </div>
                        <div class="right-meta">
                            ${(m.categories || []).map(function(c) { return `<span class="cat-small-tag">${c}</span>`; }).join('')}
                        </div>
                    </div>
                </div>
                <button class="fav-btn ${isFav ? 'active' : ''}" onclick="event.stopPropagation(); toggleFav('${m._id}', this)"><i class="fa-solid fa-heart"></i></button>
            </div>`;
            }

            // 💰 পোস্টার রিট্রাই (Movie Box-এর সেম সিস্টেম; capture-phase: img error বাবল করে না): টেলিগ্রাম লিংক মরলে
            // একবার ?r=1 দিয়ে সার্ভার থেকে ফ্রেশ লিংক নেয়; তাতেও না এলে ২৪-ঘণ্টা-ক্যাশ করা প্লেসহোল্ডার
            document.addEventListener('error', function(e) {
                try {
                    var el = e.target;
                    if (!el || el.tagName !== 'IMG' || !el.src || el.src.indexOf('/api/image/') === -1) return;
                    if (!el.dataset.mbxRetry) {
                        el.dataset.mbxRetry = '1';
                        var mm = el.src.match(/api\\/image\\/([^?\\/]+)/);
                        if (mm) { el.src = '/api/image/' + mm[1] + '?r=1'; return; }
                    }
                    if (el.dataset.mbxRetry === '1') { el.dataset.mbxRetry = '2'; el.src = '/api/poster.svg'; }
                } catch (err) {}
            }, true);

            /* ═══ 🎬 সিরিজ পেজিনেশন + ⇅ ক্রম-টগল (Movie Box-এর সেম ফিচার — ডিটেইলস মোডালের ভিতরে) ═══
               প্রতি পেজে কতগুলো এপিসোড = অ্যাডমিনের সেট করা series_per_page (প্যানেল / /setseriespage)।
               order 'new' = সর্বশেষ এপিসোড আগে (হোম ফিড থেকে খুললে — শর্টকাট), 'old' = EP 1 থেকে
               (সার্চ/ট্রেন্ডিং/ফেভারিট/ডিপ-লিংক থেকে খুললে)। ⇅ বাটনে ইউজার যেকোনো সময় সুইচ করতে পারে। */
            let seriesState = { files: [], page: 1, perPage: 10, isAdult: false, label: '', order: 'old', tag: '', key: '', src: '' };
            let activeDetailSrc = '';

            // এপিসোড নামের ধরন ধরা: সব কোয়ালিটি "EP ..." হলে চিপে "EP 1-10" লেখা হবে, "Part ..." হলে "Part 1-10", নাহলে শুধু "1-10"
            function detectSeriesLabel(files) {
                try {
                    if (files.length && files.every(function(f) { return /^ep\\b/i.test((f.quality || '').trim()); })) return 'EP';
                    if (files.length && files.every(function(f) { return /^part\\b/i.test((f.quality || '').trim()); })) return 'Part';
                } catch(e) {}
                return '';
            }

            // ⇅ ক্রম উল্টানো — লেখা ইংরেজিতেই: Latest / Oldest (বাংলা নয় — মালিকের নির্দেশ)
            function toggleSeriesOrder() {
                seriesState.order = (seriesState.order === 'new') ? 'old' : 'new';
                renderSeriesPage(1);
            }

            function renderSeriesPage(page) {
                const st = seriesState, perPage = Math.max(1, st.perPage || 10);
                const total = st.files.length;
                const totalPages = Math.max(1, Math.ceil(total / perPage));
                if (page < 1) page = 1;
                if (page > totalPages) page = totalPages;
                st.page = page;
                const desc = (st.order === 'new');
                // 🎯 এই পেজের এপিসোডগুলো: 'old' = EP 1 থেকে ধাপে ধাপে, 'new' = সর্বশেষ (যেমন EP 40) আগে, তারপর 39, 38...
                let pageFiles, lo, hi;
                if (desc) {
                    hi = total - (page - 1) * perPage; lo = Math.max(1, hi - perPage + 1);
                    pageFiles = st.files.slice(Math.max(0, total - page * perPage), total - (page - 1) * perPage).slice().reverse();
                } else {
                    lo = (page - 1) * perPage + 1; hi = Math.min(page * perPage, total);
                    pageFiles = st.files.slice(lo - 1, hi);
                }
                // 🏷️ NEW/END ব্যাজ সর্বশেষ এপিসোডের বাটনে বসবে — ক্রম উল্টালেও ব্যাজ এপিসোড ফলো করে (রেফারেন্সের মতো)
                const newEpId = total ? st.files[total - 1].id : null;
                let btnsHtml = pageFiles.map(function(f, i) {
                    let isFree = f.is_unlocked || isUserVip;
                    let fq = (f.quality && f.quality !== 'Main') ? f.quality : 'HD';
                    let tagBadge = (st.tag && f.id === newEpId) ? `<span class="ep-tag-badge ${st.tag === 'NEW' ? 'tag-new' : 'tag-end'}">${st.tag}</span>` : '';
                    return `<button class="dl-file-btn ${isFree ? 'unlocked' : ''}" style="animation-delay:${(i * 0.05).toFixed(2)}s" data-fid="${f.id}" onclick="handleFileClick('${f.id}', ${isFree ? 'true' : 'false'}, ${st.isAdult ? 'true' : 'false'})"><span><i class="fa-solid fa-${isFree ? 'lock-open' : 'lock'}"></i> Download ${fq}</span>${tagBadge}<i class="fa-solid fa-chevron-right dl-chev"></i></button>`;
                }).join('');
                // ১টার বেশি পেজ হলে উপরে পেজ-চিপস + ‹ › তীর + ⇅ ক্রম-টগল বসবে; ১ পেজ হলে বাটনগুলোই শুধু (আগের মতো)
                if (totalPages > 1) {
                    let chips = '';
                    for (let p = 1; p <= totalPages; p++) {
                        let s, e, range;
                        if (desc) { e = total - (p - 1) * perPage; s = Math.max(1, e - perPage + 1); range = e + '-' + s; }  // নতুন আগে: "EP 47-38" — যেটা আগে দেখায় সেটা আগে
                        else { s = (p - 1) * perPage + 1; e = Math.min(p * perPage, total); range = s + '-' + e; }
                        chips += `<button class="ep-page-chip ${p === page ? 'active' : ''}" onclick="renderSeriesPage(${p})">${st.label ? st.label + ' ' : ''}${range}</button>`;
                    }
                    const orderTxt = desc ? 'Latest' : 'Oldest';  // ইংরেজি লেখা — এই UI-তে কোনো বাংলা নেই (মালিকের নির্দেশ)
                    const orderIcon = desc ? 'arrow-down-short-wide' : 'arrow-up-short-wide';
                    btnsHtml = `<div class="ep-pagination">
                            <button class="ep-nav-btn" ${page <= 1 ? 'disabled' : ''} onclick="renderSeriesPage(${page - 1})" aria-label="Previous page"><i class="fa-solid fa-chevron-left"></i></button>
                            <div class="ep-chip-row">${chips}</div>
                            <button class="ep-nav-btn" ${page >= totalPages ? 'disabled' : ''} onclick="renderSeriesPage(${page + 1})" aria-label="Next page"><i class="fa-solid fa-chevron-right"></i></button>
                            <button class="ep-order-btn" onclick="toggleSeriesOrder()" title="Toggle episode order"><i class="fa-solid ${orderIcon}"></i> ${orderTxt}</button>
                        </div>
                        <div class="ep-page-indicator"><i class="fa-regular fa-file-lines"></i> Page ${page}/${totalPages} &nbsp;•&nbsp; <i class="fa-solid fa-clapperboard"></i> ${total} ${st.label === 'Part' ? 'Parts' : 'Episodes'}</div>` + btnsHtml;
                }
                document.getElementById('fileButtonsContainer').innerHTML = btnsHtml;
                // 🔒 পেজ বদলালেও আনলক করা পার্টের ছোট টাইমারগুলো আবার বসবে (Gopon Ghor-স্টাইল)
                renderUnlockTimers(st.files);
                // অ্যাক্টিভ চিপটা চিপ-রো-তে মাঝখানে এনে দেখানো (বড় সিরিজে সুবিধা)
                const chipRow = document.querySelector('.ep-chip-row');
                const activeChip = document.querySelector('.ep-page-chip.active');
                if (chipRow && activeChip) { chipRow.scrollLeft = activeChip.offsetLeft - (chipRow.clientWidth - activeChip.offsetWidth) / 2; }
            }

            // ✅ openDetail — Single File ও Multi File (সিরিজ) দুই-ই: সিরিজ হলে এপিসোড পেজে পেজে (পেজিনেশন) +
            // ⇅ Latest/Oldest টগল + 🏷️ NEW/END ব্যাজ সর্বশেষ এপিসোডের বাটনে (Movie Box-এর সেম সিস্টেম)
            function openDetail(index, srcName) {
                let m = currentViewMovies[index];
                if(!m) return;
                currentDetailId = (m.files && m.files[0] && m.files[0].id) ? m.files[0].id : (m._id || '');
                activeDetailSrc = srcName || '';  // 🎬 সিরিজ ক্রমের ডিফল্ট ঠিক করে (হোম = সর্বশেষ আগে, বাকি সব = EP 1 থেকে)
                document.getElementById('detailImg').src = `/api/image/${m.photo_id}`;
                // Fix for "undefined" title
                document.getElementById('detailTitle').innerText = m.title || 'Unknown Movie';
                // ⚠️ এই বটে সাল নেই (মালিকের নির্দেশ) — সাল সেট থাকলেই শুধু দেখাবে, নাহলে খালি
                document.getElementById('detailMeta').innerHTML = m.year ? `<span>${m.year}</span>` : '';
                document.getElementById('detailCats').innerHTML = (m.categories || []).map(function(c) { return `<span class="movie-cat-tag">${c}</span>`; }).join(' ');

                let isAdult = m.categories && m.categories.includes("Adult Content");

                // মাল্টি-ফাইল (সিরিজ) → পেজিনেশন সিস্টেম; সিঙ্গেল ফাইল → আগের মতোই ১ বাটন
                if (m.files && Array.isArray(m.files) && m.files.length > 0) {
                    seriesState.files = m.files;
                    seriesState.perPage = adSettings.series_per_page || 10;
                    seriesState.isAdult = !!isAdult;
                    seriesState.label = detectSeriesLabel(m.files);
                    seriesState.tag = m.tag || '';
                    // একই মুভি + একই সোর্সে আবার রেন্ডার হলে ইউজারের বেছে নেওয়া ক্রম থাকে;
                    // নতুন মুভি বা সোর্স বদলালে (হোম ↔ সার্চ ইত্যাদি) সোর্স অনুযায়ী ডিফল্ট ক্রমে ফিরে যায়
                    if (seriesState.key !== (m.title || '') || seriesState.src !== activeDetailSrc) { seriesState.key = (m.title || ''); seriesState.src = activeDetailSrc; seriesState.order = (activeDetailSrc === 'home') ? 'new' : 'old'; }
                    renderSeriesPage(1);
                } else {
                    // Handle Single File (The current bot structure)
                    // 🔒 আনলক-উইন্ডো: সার্ভার is_unlocked দিলে (টাইমারের মধ্যে) নতুন অ্যাড ছাড়াই ডেলিভারি
                    let isFree = isUserVip || !!(m.files && m.files[0] && m.files[0].is_unlocked);
                    document.getElementById('fileButtonsContainer').innerHTML = `<button class="dl-file-btn ${isFree ? 'unlocked' : ''}" data-fid="${(m.files && m.files[0] && m.files[0].id) || m._id}" onclick="handleFileClick('${m._id}', ${isFree ? 'true' : 'false'}, ${isAdult ? 'true' : 'false'})"><span><i class="fa-solid fa-${isFree ? 'lock-open' : 'lock'}"></i> Download ${m.quality || 'Full Movie'}</span><i class="fa-solid fa-chevron-right dl-chev"></i></button>`;
                }

                loadLikes(m);  // ❤️ লাইক লোড (Movie Box-এর সেম সিস্টেম)
                // 🔥🔒 Gopon Ghor-স্টাইল নতুন ফিচার: চিপ (লাইক/ভিউ/শেয়ার), ভিউ-কাউন্ট, আনলক টাইমার, সাজেশন
                renderDetailChips(m); startViewPing(); renderUnlockTimers(m.files || []); resetSuggestSection(); loadSuggestions();
                // 🧠 CPM: মোডাল খোলার মুহূর্তেই ব্যানার মাউন্ট — ইউজার দেখার মতো ব্যানারই ইম্প্রেশন খাবে
                mountBannerSlot('bannerDetail'); mountBannerSlot('bannerDetailBottom');
                document.getElementById('detailModal').style.display = 'flex';
            }
            
            // শেয়ার ডিপ-লিংক: t.me/<bot>?startapp=<movieId> খুললেই আগে "ফাইলটি প্রস্তুত!" Watch-গেট —
            // Watch Now → অ্যাড (প্যানেল-সেট সেকেন্ড, ডিফল্ট ৫) → ফিরে এসেই ফোন ভাইব্রেট → "ফাইলটি দেখুন" চাপলেই মুভির পেজ
            // ডিপ-লিংক (viaDeepLink=true — ব্রডকাস্ট/শেয়ার লিংক থেকে): আগে "ফাইলটি প্রস্তুত!" Watch-গেট —
            // Watch Now → অ্যাড (প্যানেল-সেট সেকেন্ড, ডিফল্ট ৫) → ফিরে এসেই ফোন ভাইব্রেট → "ফাইলটি দেখুন" চাপলেই মুভির পেজ।
            // 🔧 ওয়েব-অ্যাপের ভিতরে (সাজেশন কার্ড ইত্যাদি — viaDeepLink ছাড়া) গেট আসবে না — সরাসরি পোস্টের পেজে (মালিকের নির্দেশ)।
            function openDetailById(mid, viaDeepLink) {
                fetch('/api/movie/' + mid + '?uid=' + uid).then(function(r){ return r.json(); }).then(function(res) {
                    if(!res || !res.ok || !res.movie) { tg.showAlert('😢 মুভিটা খুঁজে পাওয়া যায়নি! হোম পেজে খুঁজে দেখো।'); return; }
                    currentViewMovies = [res.movie];
                    if (viaDeepLink) { showFileGate(res.movie); }  // 🎬 শুধু ব্রডকাস্ট/শেয়ার ডিপ-লিংকে Watch Now গেট
                    else { openDetail(0, 'suggest'); }             // ⚡ অ্যাপের ভিতরে → সাথে সাথেই পোস্টের পেজ
                }).catch(function(e) {});
            }
            function shareCurrentMovie() {
                if(!currentDetailId) return;
                let shareLink = 'https://t.me/' + BOT_USER + '?startapp=' + currentDetailId;
                const done = function(){ try { tg.showAlert('✅ লিংক কপি হয়েছে! 🔥\\n\\nবন্ধুদের পাঠাও — সে লিংকে ক্লিক করতেই সরাসরি এই মুভির ডাউনলোড পেজে চলে আসবে!'); } catch(e) {} };
                if(navigator.clipboard && navigator.clipboard.writeText) { navigator.clipboard.writeText(shareLink).then(done, function(){ tg.showAlert(shareLink); }); }
                else { tg.showAlert(shareLink); }
            }
            
            /* ❤️ লাইক সিস্টেম (Movie Box-এর সেম সিস্টেম): হার্ট পপ + ছোট হার্টগুলো উপরে উড়ে যাওয়া;
               আবার চাপলে লাইক উঠে যায়, ভুয়া uid initData-ভেরিফাই দিয়ে সার্ভারেই আটকানো */
            function heartBurst(btn) {
                if (!btn) return;
                let r = btn.getBoundingClientRect();
                let colors = ['#ef4444','#f43f5e','#ec4899','#fb7185'];
                for (let i = 0; i < 7; i++) {
                    let h = document.createElement('span');
                    h.className = 'burst-heart';
                    h.innerHTML = '<i class="fa-solid fa-heart"></i>';
                    h.style.left = (r.left + r.width/2 - 8) + 'px';
                    h.style.top = (r.top + r.height/2 - 8) + 'px';
                    h.style.setProperty('--tx', (Math.random()*140-70) + 'px');
                    h.style.setProperty('--ty', (-55 - Math.random()*95) + 'px');
                    h.style.fontSize = (10 + Math.random()*9) + 'px';
                    h.style.color = colors[i % colors.length];
                    document.body.appendChild(h);
                    (function(el){ setTimeout(function(){ el.remove(); }, 900); })(h);
                }
            }
            function fmtLikeCount(n) { n = n || 0; if (n >= 1000) return (n/1000).toFixed(1) + 'K'; return String(n); }
            function setLikeUI(liked, count) {
                let b = document.getElementById('likeBtn');
                if (!b) return;
                b.classList.toggle('liked', !!liked);
                // ❤️ চিপ (Gopon Ghor-স্টাইল): "❤ N লাইক" — 👉 হাত লাইক দিলেই সরে যায়, না দিলে বারবার ইশারা করতেই থাকে
                b.innerHTML = `<i class="fa-${liked ? 'solid' : 'regular'} fa-heart"></i> <b id="chipLikeCount">${fmtLikeCount(count)}</b> লাইক`;
                let hand = document.getElementById('likeHand');
                if (hand) hand.style.display = liked ? 'none' : 'block';
            }
            async function loadLikes(m) {
                if (!currentDetailId) return;
                try { const res = await fetch('/api/web/like/' + currentDetailId + '?uid=' + (uid || 0)); const d = await res.json(); if (d && d.ok) setLikeUI(d.liked, d.likes); } catch(e) {}
            }
            async function toggleLike() {
                if (!currentDetailId) return;
                if (!uid) { tg.showAlert('বট থেকে অ্যাপ খুলে লাইক দিতে পারবেন!'); return; }
                try {
                    const res = await fetch('/api/web/like/toggle', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: currentDetailId, initData: INIT_DATA})});
                    const d = await res.json();
                    if (d.ok) {
                        setLikeUI(d.liked, d.likes);
                        let b = document.getElementById('likeBtn');
                        b.classList.remove('like-pop'); void b.offsetWidth; b.classList.add('like-pop');
                        if (d.liked) heartBurst(b);
                        if (tg.HapticFeedback && tg.HapticFeedback.impactOccurred) { try { tg.HapticFeedback.impactOccurred('light'); } catch(e) {} }
                    }
                } catch(e) {}
            }

            /* ═══ 🔥🔒 Gopon Ghor-স্টাইল নতুন ফিচারের JS (চিপ, ভিউ, আনলক টাইমার, সাজেশন) ═══ */
            function renderDetailChips(m) {
                let vEl = document.getElementById('chipViewCount');
                if (vEl) vEl.innerText = fmtN(m.views || 0);
                let lEl = document.getElementById('chipLikeCount');
                if (lEl && typeof m.likes === 'number') lEl.innerText = fmtN(m.likes);
                let hand = document.getElementById('likeHand');
                if (hand) hand.style.display = 'block';  // 👉 হাত প্রতি মুভিতে দেখাবে — লাইক দিলেই সরে যাবে
            }
            function startViewPing() {
                // 👁 ভিউ-কাউন্ট (Gopon Ghor-এর মতো): মুভির পেজ খুললেই সার্ভারে কাউন্ট — একই ইউজার ৩০ মিনিটে একবারই
                if (!currentDetailId || !uid) return;
                try { fetch('/api/web/view', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({movie_id: currentDetailId, initData: INIT_DATA}) }).then(function(r){ return r.json(); }).then(function(d) { if (d && d.ok) { let vEl = document.getElementById('chipViewCount'); if (vEl) vEl.innerText = fmtN(d.views); } }).catch(function(e){}); } catch(e) {}
            }
            function renderUnlockTimers(files) {
                /* 🔒 আনলক কাউন্টডাউন (Gopon Ghor-এর মতো — মালিকের নির্দেশে ঠিক করা): বড় বক্স নেই —
                   প্রতিটি আনলক করা পার্ট-বাটনের পাশেই ছোট টাইমার (⏳ H:MM:SS) বসে, আর বাটনগুলোর
                   নিচে ছোট করে লেখা থাকে "এই সময় শেষ হলে পার্টটি আবার লক হবে"।
                   সার্ভার প্রতি ফাইলের unlock_left সেকেন্ড পাঠায়; শেষ হলে পেজ নতুন করে লোড হয়ে
                   বাটনগুলো আবার লক-স্টেটে চলে যায়। */
                let cont = document.getElementById('fileButtonsContainer'); if (!cont) return;
                if (unlockTickTimer) { clearInterval(unlockTickTimer); unlockTickTimer = null; }
                cont.querySelectorAll('.ut-mini').forEach(function(el) { el.remove(); });
                let oldNote = document.getElementById('utNoteLine'); if (oldNote) oldNote.remove();
                let anyLeft = 0;
                (files || []).forEach(function(f) {
                    if (!f || !f.unlock_left || f.unlock_left <= 0) return;
                    if (f.unlock_left > anyLeft) anyLeft = f.unlock_left;
                    let btn = cont.querySelector('[data-fid="' + f.id + '"]');
                    if (!btn) return;
                    let mini = document.createElement('span');
                    mini.className = 'ut-mini';
                    mini.dataset.left = f.unlock_left;
                    mini.innerHTML = '⏳ ' + utFmt(f.unlock_left);
                    let chev = btn.querySelector('.dl-chev');
                    if (chev) btn.insertBefore(mini, chev); else btn.appendChild(mini);
                });
                if (anyLeft > 0) {
                    let note = document.createElement('div');
                    note.className = 'ut-note-line'; note.id = 'utNoteLine';
                    note.innerHTML = '⏳ এই সময় শেষ হলে পার্টটি নিজে নিজে আবার লক হয়ে যাবে — তখন নতুন করে বিজ্ঞাপন দেখে আনলক করতে হবে 🔒';
                    cont.appendChild(note);
                    unlockTickTimer = setInterval(utMiniTick, 1000);
                }
            }
            function utFmt(sec) {
                let h = Math.floor(sec / 3600), mn = Math.floor((sec % 3600) / 60), s = sec % 60;
                return (h > 0 ? h + ':' : '') + String(mn).padStart(2, '0') + ':' + String(s).padStart(2, '0');
            }
            function utMiniTick() {
                let any = false;
                document.querySelectorAll('.ut-mini').forEach(function(el) {
                    let left = parseInt(el.dataset.left || '0') - 1;
                    if (left > 0) { el.dataset.left = left; el.innerHTML = '⏳ ' + utFmt(left); any = true; }
                    else el.remove();
                });
                let note = document.getElementById('utNoteLine');
                if (!any) {
                    if (unlockTickTimer) { clearInterval(unlockTickTimer); unlockTickTimer = null; }
                    if (note) note.remove();
                    // 🔒 সময় শেষ → আবার লক: মুভির পেজ নতুন করে লোড (পার্ট-বাটনগুলো আবার লক-স্টেটে)
                    if (currentDetailId && document.getElementById('detailModal').style.display !== 'none') {
                        fetch('/api/movie/' + currentDetailId + '?uid=' + uid).then(function(r){ return r.json(); }).then(function(res) {
                            if (res && res.ok && res.movie) { currentViewMovies = [res.movie]; openDetail(0, 'refresh'); }
                        }).catch(function(e){});
                    }
                }
            }
            function resetSuggestSection() { suggestState = { list: [], shown: 0 }; let g = document.getElementById('suggestGrid'); if (g) g.innerHTML = ''; let mb = document.getElementById('suggestMoreBtn'); if (mb) mb.style.display = 'none'; }
            async function loadSuggestions() {
                // 🔥 সাজেশন (Gopon Ghor-এর মতো): এই মুভির নিচে আরো ভিডিও — প্যানেল-সেট সংখ্যা পর্যন্ত,
                // ১২টা করে দেখায় + "আরো দেখুন" বাটন; ক্লিক করলে ওই মুভির পেজ (Watch-গেটসহ) খোলে
                if (!currentDetailId) return;
                try {
                    const res = await fetch('/api/suggest/' + currentDetailId);
                    const d = await res.json();
                    suggestState = { list: (d.movies || []), shown: 0 };
                    renderMoreSuggestions(12);
                } catch(e) {}
            }
            function renderMoreSuggestions(n) {
                let g = document.getElementById('suggestGrid'); if (!g) return;
                let next = suggestState.list.slice(suggestState.shown, suggestState.shown + n);
                let verified = localStorage.getItem('isAdult') === 'true';
                next.forEach(function(m) {
                    if (!m.fid) return;  // আসল ObjectId না থাকলে কার্ড বাদ (খালি কার্ড ক্লিকে এরর খাবে না)
                    let imgSrc = (m.is_adult && !verified) ? 'https://via.placeholder.com/300x169/1e293b/f59e0b?text=18%2B+🔒' : '/api/image/' + m.photo_id;
                    let card = document.createElement('div');
                    card.className = 'suggest-card';
                    card.onclick = function() { closeModal('detailModal'); setTimeout(function(){ openDetailById(m.fid); }, 200); };
                    card.innerHTML = `<img src="${imgSrc}" loading="lazy"><div class="sg-title">${m.title}</div><div class="sg-stats"><span class="sg-view"><i class="fa-solid fa-eye"></i> ${fmtN(m.views)}</span><span style="color:#f59e0b;"><i class="fa-solid fa-heart"></i> ${fmtN(m.likes)}</span></div>`;
                    g.appendChild(card);
                });
                suggestState.shown += next.length;
                let mb = document.getElementById('suggestMoreBtn');
                if (mb) mb.style.display = (suggestState.shown < suggestState.list.length) ? 'block' : 'none';
            }
            function loadMoreSuggestions() { renderMoreSuggestions(12); }

            function handleFileClick(fileId, isFree, isAdult) {
                activeFileId = fileId; activeIsAdult = true;  // 🔞 এই বট ১৮+ অনলি — সব গেট অ্যাডাল্ট পুল
                // 🎯 ফিক্স: আগে সরাসরি অ্যাড-মোডাল খুলত — এখন আগে /api/send চেষ্টা: সদ্য ভেরিফাই হওয়া গেট/আনলক থাকলে
                // ফাইল সাথে সাথে যাবে (রিলোড/ডিপ-লিংক ফ্লোতে দ্বিতীয়বার অ্যাড দেখতে হবে না)। সার্ভার gate_required
                // ফিরিয়ে দিলে (কোনো ভেরিফাইড গেট নেই) তখনই অ্যাড-মোডাল দেখাবে। 💎 VIP/গেট-অফ সরাসরি ফাইল।
                if(isFree || AD_COUNT <= 0) { sendFileRequest(fileId); return; }
                if(!(ADULT_DIRECT_LINKS && ADULT_DIRECT_LINKS.length)) { sendFileRequest(fileId); return; }
                sendFileRequest(fileId);
            }
            function showStartPrompt() { document.getElementById('startModal').style.display = 'flex'; }
            function openStartChat() { closeModal('startModal'); openBotDeep('https://t.me/' + BOT_USER + '?start=' + (activeFileId || '')); }
            // 🧠 CPM ফিক্স: লুকানো মোডাল/সেকশনের ব্যানারগুলো (bannerDetail, bannerDetailBottom, bannerSuccess,
            // bannerProfile) এখন খালি — যে মুহূর্তে ইউজারের চোখে সত্যিই দেখা যাবে, ঠিক তখনই JS দিয়ে srcdoc-iframe
            // মাউন্ট হয়। আগে পেজ-লোডেই ৪টা ব্যানার লুকানো অবস্থায় লোড হয়ে মৃত ইম্প্রেশন জমত — বিজ্ঞাপনদাতা ওগুলোর
            // জন্য টাকা দেয় না, তাই ইম্প্রেশন বাড়লেও রেভিনিউ না বাড়িয়ে CPM (রেভিনিউ ÷ ইম্প্রেশন) প্রতিদিন পড়ে যেত।
            // একই স্লটে আগে বানানো iframe ক্যাশে থেকে রিইউজ হয় (move করলে reload হয় না) → এক সেশনে এক স্লট = এক ইম্প্রেশন।
            const LAZY_BANNERS = __LAZY_BANNERS_JSON__;
            const adIframeCache = {};
            function mountBannerSlot(slotId) {
                let slot = document.getElementById(slotId); if (!slot) return;
                let code = LAZY_BANNERS[slotId];
                if (!code || !String(code).trim()) { slot.innerHTML = ''; return; }
                let cacheKey = 'banner::' + slotId;
                let f = adIframeCache[cacheKey];
                if (!f) {
                    f = document.createElement('iframe');
                    f.setAttribute('scrolling', 'no'); f.setAttribute('frameborder', '0');
                    f.style.cssText = 'border:0;overflow:hidden;width:100%;height:50px;max-width:100%;';
                    f.srcdoc = "<html><body style='margin:0;padding:0;background:transparent'>" + code + "</body></html>";
                    // অ্যাড স্ক্রিপ্ট লোড হওয়ার পর ভেতরের ব্যানারের আসল উচ্চতা অনুযায়ী iframe বসানো
                    let tries = 0;
                    let rt = setInterval(function() {
                        tries++;
                        try { let d = f.contentDocument; if (d && d.body && d.body.scrollHeight > 20) f.style.height = (d.body.scrollHeight + 2) + 'px'; } catch(e) {}
                        if (tries > 20) clearInterval(rt);
                    }, 300);
                    adIframeCache[cacheKey] = f;
                }
                if (slot.firstChild !== f) { slot.innerHTML = ''; slot.appendChild(f); }
            }
            function pickAdLink() {
                // সব অ্যাড ১৮+: শুধু এডাল্ট লিংক লিস্ট ব্যবহার হয়
                if(ADULT_DIRECT_LINKS && ADULT_DIRECT_LINKS.length > 0) return ADULT_DIRECT_LINKS[Math.floor(Math.random() * ADULT_DIRECT_LINKS.length)];
                return null;
            }
            async function logAdClick(slot, url) { try { await fetch('/api/ad/click', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({userId: uid, slot: slot, url: url, initData: INIT_DATA})}); } catch(e) {} }
            function updateAdProgress() { const el = document.getElementById('adProgress'); if(!el) return; const total = Math.max(adSettings.ad_count, 1); el.innerHTML = `📺 বিজ্ঞাপন স্টেপ: <b>${Math.min(adRound + 1, total)} / ${total}</b>`; }
            // 💰 অ্যাড রাউন্ড সিস্টেম: ad_count সেটিং অনুযায়ী ১টির বেশি অ্যাড দেখানো যায় + সার্ভার-সাইড লিংক রোটেশন
            function resetAdModal() {
                adStartTime = 0; adRound = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false; gateOpening = false; adBuzzDone = false; adAutoTriggered = false; adNativePhase = false;  // 🛡️ রিসেট = নেটিভ-অ্যাড ফেজও শেষ
                clearGateLS();  // 🔧 রিকভারি-রেকর্ডও বাতিল
                // 🛡️ চলমান সার্ভার-গেট বাতিল (BACK/আগে ফিরে এলে পুরনো গেট আর গোনা হবে না)
                if (currentGateId) { try { fetch('/api/ad/abort', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: currentGateId, initData: INIT_DATA}), keepalive: true}).catch(function(){}); } catch(e) {} currentGateId = null; }
                if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                // 📡 Movie Box-এর সেম ফ্লো: "সময় শেষে ফিরে এলেই ফাইল অটোমেটিক পাঠানো হবে" — কোনো যাচাই-বাটন নেই
                let stepEl = document.getElementById('adStepText');
                let warn = ' ⚠️ সময়ের আগে ফিরে এলে আবার শুরু থেকে দেখতে হবে!';
                if(stepEl) { if(adSettings.ad_count > 1) { stepEl.innerHTML = `আপনাকে মোট <b>${adSettings.ad_count}টি</b> বিজ্ঞাপন দেখতে হবে। প্রতিটি লিংকে ক্লিক করে কমপক্ষে <b>${adSettings.ad_wait} সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই ফাইলটি অটোমেটিক পাঠানো হবে!${warn}`; } else { stepEl.innerHTML = `লিংকে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>${adSettings.ad_wait} সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই ফাইলটি অটোমেটিক পাঠানো হবে!${warn}`; } }
                updateAdProgress();
                document.getElementById('adClickBtn').innerText = 'বিজ্ঞাপন খুলুন';
                document.getElementById('adClickBtn').style.display = 'block';
            }

            // 📡 সার্ভার-বিকন: মিনি অ্যাপ লুকালে/ফোকাস হারালে (অ্যাড খুলল) 'away', ফিরলে 'back' — সার্ভার আসল অ্যাড-দেখার
            // সময় নিজে জমা রাখে। কনসোল থেকে টাইমার বদলালেও সার্ভারের হিসাব বদলায় না (PC বাইপাস বন্ধ)।
            function sendGateBeat(phase) {
                const gid = currentGateId || gateGateId;  // ডাউনলোড গেট আর Watch Now গেট — দুটোতেই বিকন কাজ করবে
                if (!gid) return;
                try {
                    const blob = new Blob([JSON.stringify({gateId: gid, initData: INIT_DATA, phase: phase})], {type: 'application/json'});
                    if (navigator.sendBeacon && navigator.sendBeacon('/api/ad/beat', blob)) return;
                } catch(e) {}
                try { fetch('/api/ad/beat', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: gid, initData: INIT_DATA, phase: phase}), keepalive: true}).catch(function(){}); } catch(e) {}
            }

            // 🔧 রিলোড-রিকভারি (ফাইল-না-দেওয়ার বাগ ফিক্স): মোবাইলে অ্যাড থেকে ফিরলে কখনো কখনো মিনি-অ্যাপ
            // রিলোড হয়ে যায় — তখন চলমান গেটের gate_id JS-স্টেটের সাথে মুছে যেত → ইউজার ১০ সেকেন্ড
            // পুরো অ্যাড দেখে ফিরেও ফাইল পেত না। এখন gate_id localStorage-এ সেভ হয় — পেজ লোডে
            // সার্ভারকে জিজ্ঞেস করে: ওই গেটের সময় পুরো হয়ে থাকলে অটো-ভেরিফাই করে ফাইল ডেলিভারি!
            function saveGateLS(gid, fid) { try { localStorage.setItem('vb_pending_gate', JSON.stringify({g: gid, f: fid, t: Date.now()})); } catch(e) {} }
            function clearGateLS() { try { localStorage.removeItem('vb_pending_gate'); } catch(e) {} }
            async function recoverPendingGate() {
                let rec = null; try { rec = JSON.parse(localStorage.getItem('vb_pending_gate') || 'null'); } catch(e) {}
                if (!rec || !rec.g) return;
                // 🔧 বাগ-ফিক্স: আগে যাচাইয়ের আগেই রেকর্ড মুছে ফেলত — নেটওয়ার্ক একটু নাড়লেই ১০ সেকেন্ডের অ্যাড মানা গেট হারিয়ে যেত।
                // এখন: ৩০ মিনিট পুরনো হলে বাদ, নাহলে যাচাই সফল/চূড়ান্ত-ব্যর্থ হলেই রেকর্ড মোছা হবে —
                // নেটওয়ার্ক-ফেল হলে রেকর্ড থেকে যায়, পরের পেজ-লোডে আবার চেষ্টা হয় → অ্যাড দেখা ইউজার কখনোই ফাইল হারাবে না
                if (Date.now() - (rec.t || 0) > 30*60*1000) { clearGateLS(); return; }
                try {
                    const res = await fetch('/api/ad/verify', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: rec.g, initData: INIT_DATA})});
                    const v = await res.json();
                    if (v && v.ok && v.done && rec.f) { clearGateLS(); sendFileRequest(rec.f, true); }  // ✅ আগের অ্যাড পুরো দেখা ছিল → ফাইল অটো-ডেলিভারি
                    else if (v && v.ok === false && v.msg && v.msg !== 'error') { clearGateLS(); }  // গেট আর নেই (বাতিল/খরচ) → রেকর্ড বাদ
                } catch(e) {}  // নেটওয়ার্ক সমস্যা → রেকর্ড রেখে দাও, পরে আবার হবে
            }

            /* ═══ 🎬 Watch Now গেট (Movie Box-এর সেম সিস্টেম): ব্রডকাস্ট/লগ-চ্যানেল পোস্ট/শেয়ার লিংকে অ্যাপ খুললে
               আগে "ফাইলটি প্রস্তুত!" গেট — Watch Now চাপলে অ্যাড খুলবে, সার্ভার-সেট সেকেন্ড (প্যানেলের "Watch Now
               গেট টাইম", ডিফল্ট ৫) পূর্ণ হলে ফিরে এসেই ফোন ভাইব্রেট করবে — "ফাইলটি দেখুন" চাপলেই
               মুভির পেজ খুলবে। ডাউনলোড গেট (১০ সেকেন্ড) আগের মতোই আলাদাভাবে কাজ করবে। ═══ */
            let gateMovie = null; let gateStep = 0; let gateGateId = null; let gateTimer = null; let gateBuzzDone = false; let gateWaitSec = 5;  // 📳 Watch-গেটের হ্যাপটিক একবারই
            function wbWatchReset() {
                try { if (typeof inappAdSt !== 'undefined' && inappAdSt.active) inappAdHide_(); } catch(eInapp) {}  // 🆕 খোলা ওভারলে থাকলে বন্ধ — স্টেল কলব্যাক আটকায়
                if (gateGateId) { try { fetch('/api/ad/abort', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: gateGateId, initData: INIT_DATA}), keepalive: true}).catch(function(){}); } catch(e) {} }
                gateGateId = null; gateStep = 0; gateBuzzDone = false;
                try { localStorage.removeItem('vb_watch_gate'); } catch(e) {}
                adStartTime = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                let btn = document.getElementById('gateWatchBtn');
                if (btn) { btn.disabled = false; btn.innerText = '🎬 Watch Now'; }
            }
            function showFileGate(m) {
                gateMovie = m; gateStep = 0; gateBuzzDone = false; gateGateId = null;
                if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                let q = (m.files && m.files[0] && m.files[0].quality) ? ' [' + m.files[0].quality + ']' : '';
                document.getElementById('gateMovieTitle').innerText = (m.title || 'Movie') + q;
                document.getElementById('gateWatchBtn').innerText = '🎬 Watch Now';
                document.getElementById('gateWatchBtn').disabled = false;
                document.getElementById('fileGateModal').style.display = 'flex';
            }
            async function gateNextStep() {
                let btn = document.getElementById('gateWatchBtn');
                if (gateStep === 0) {
                    // 🛡️ লিংক + gate_id সার্ভার থেকেই — সেকেন্ডও সার্ভার-ভেরিফাইড (flow:'watch' → আলাদা টাইমার)
                    btn.disabled = true; btn.innerText = '⏳ প্রস্তুত হচ্ছে...';
                    try {
                        const fid = (gateMovie.files && gateMovie.files[0] && gateMovie.files[0].id) ? gateMovie.files[0].id : (gateMovie._id || '');
                        const res = await fetch('/api/ad/start', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({initData: INIT_DATA, movieId: String(fid || ''), adult: true, flow: 'watch'})});
                        const g = await res.json();
                        if (!g.ok || !g.link) {
                            // লিংক পুল খালি → আটকে রাখব না, মুভির পেজে পাঠিয়ে দিই
                            closeModal('fileGateModal');
                            if (gateMovie) { currentViewMovies = [gateMovie]; openDetail(0); }
                            return;
                        }
                        gateGateId = g.gate_id;
                        try { localStorage.setItem('vb_watch_gate', JSON.stringify({g: gateGateId, m: String(fid || ''), t: Date.now()})); } catch(e) {}
                        gateWaitSec = (typeof g.wait === 'number' && g.wait > 0) ? g.wait : 5;
                        gateStep = 1;
                        adStartTime = Date.now(); adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                        if (g.open_mode === 'external') {
                            /* 🌐 অ্যাডমিন প্যানেলে 'ডিফল্ট ব্রাউজার' সেট — পুরনো ফ্লো: অ্যাড ইউজারের নিজের
                               ব্রাউজারে খুলবে; সেকেন্ড পূর্ণ + অ্যাপে ফিরে এলেই gateAutoVerify (নিচের
                               adWasHidden/adAwayStart-বিকন হিসাব আগের মতোই কাজ করবে) */
                            tg.openLink(g.link);
                        } else {
                            /* 📱 ইন-অ্যাপ অ্যাড-ব্রাউজার (Movie Box-এর সেম সিস্টেম, অ্যাডমিনের ডিফল্ট সেটিং):
                               Watch Now গেটের লিঙ্কও মিনি-অ্যাপের ভিতরেই খুলবে — কাউন্টডাউন শেষ হলে
                               অটোমেটিক gateAutoVerify() (সরাসরি ফাইলের পেজ)। ← ব্যাক চাপলে গেট-রিসেট;
                               iOS/Mac/পিসি-তে অটো বাইরের-ব্রাউজার ফলব্যাক — ওভারলে-কাউন্টডাউন তবু চলে। */
                            inappAdOpenUI_(g.link, gateWaitSec, 'generic', function() { gateAutoVerify(); }, function() {
                                // ↩️ ব্যাক = Watch-গেট বাতিল — চলমান সার্ভার-গেট abort + মোডাল রিসেট
                                if (gateGateId) { try { fetch('/api/ad/abort', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: gateGateId, initData: INIT_DATA}), keepalive: true}).catch(function(){}); } catch(e) {} }
                                wbWatchReset();
                                closeModal('fileGateModal');
                            });
                        }
                        let left = gateWaitSec;
                        btn.innerText = `⏳ অপেক্ষা করুন ${left}s`;
                        if (gateTimer) clearInterval(gateTimer);
                        const t0 = Date.now();
                        // ⏱️ ওয়াল-ক্লক কাউন্টডাউন — বাইরের-ব্রাউজার (ডিফল্ট মোড/ফলব্যাক) থেকে ফিরে এলেও বাটন আটকাবে না
                        // (ইন-অ্যাপ মোডে adWasHidden আর হয় না — ওভারলে-কলব্যাক-ই gateAutoVerify ডাকে)
                        gateTimer = setInterval(function() {
                            const rem = Math.max(0, Math.ceil((left * 1000 - (Date.now() - t0)) / 1000));
                            // 📡 মালিকের নতুন অটো-ফ্লো (Movie Box-এর সেম সিস্টেম): সেকেন্ড পূর্ণ + ইউজার অ্যাড থেকে অ্যাপে ফিরে এলেই
                            // সরাসরি ফাইলের পেজ — "✅ ফাইলটি দেখুন" বাটন-চাপ আর লাগবে না।
                            if (rem <= 0 && adWasHidden && adAwayStart === null) { clearInterval(gateTimer); gateTimer = null; gateAutoVerify(); }
                            else if (rem > 0) { btn.innerText = `⏳ অপেক্ষা করুন ${rem}s`; }
                        }, 250);
                    } catch(e) { btn.disabled = false; btn.innerText = '🎬 Watch Now'; }
                } else {
                    // 🛡️ ফলব্যাক ম্যানুয়াল-ভেরিফাই (সাধারণত লাগে না — টিক-টাইমার/ফিরতেই gateAutoVerify নিজেই চলে)
                    gateAutoVerify();
                }
            }
            // 📡 Watch Now গেট অটো-ভেরিফাই (Movie Box-এর সেম ফ্লো): wait সেকেন্ড পূর্ণ + অ্যাপে ফিরতেই
            // সার্ভার-ভেরিফাই → সরাসরি ফাইলের পেজ খুলে যাবে — কোনো বাটন-চাপ লাগবে না।
            let gateAutoRunning = false;
            async function gateAutoVerify() {
                if (gateAutoRunning || !gateGateId) return;
                gateAutoRunning = true;
                let btn = document.getElementById('gateWatchBtn');
                try {
                    if (btn) { btn.disabled = true; btn.innerText = '🔍 যাচাই হচ্ছে...'; }
                    const vres = await fetch('/api/ad/verify', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: gateGateId, initData: INIT_DATA})});
                    const v = await vres.json();
                    if (v.ok && v.done) {
                        if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                        gateGateId = null; gateStep = 0;
                        try { localStorage.removeItem('vb_watch_gate'); } catch(e) {}  // 🔧 গেট শেষ — রিকভারি-রেকর্ড মুছে দাও
                        adStartTime = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                        if (!gateBuzzDone) { gateBuzzDone = true; vbVibrate('success'); }  // 📳 টাইমার-শেষ হ্যাপটিক (এই বটের ফিচার) — একবারই
                        closeModal('fileGateModal');
                        // 🔧 ফিক্স: গেট খোলার পর ব্যাকগ্রাউন্ডে হোম ফিড লোড হয়ে currentViewMovies ওভাররাইট হলে
                        // openDetail(0) ভুল মুভি খুলে ফেলত — গেটে যে মুভিটা দেখানো হয়েছিল (gateMovie) সেটাই খুলবে
                        if (gateMovie) { currentViewMovies = [gateMovie]; openDetail(0); }
                    } else {
                        let rem = (v && typeof v.remain === 'number') ? v.remain : gateWaitSec;
                        // ⚠️ সময় বাকি ছিল — স্পষ্ট মেসেজ + গেট রিসেট (আবার Watch Now থেকে শুরু)
                        wbWatchReset();
                        tg.showAlert(`⚠️ পুরো ${gateWaitSec} সেকেন্ড অ্যাড পেজে থাকতে হবে! (${rem}s বাকি ছিল) — আবার Watch Now চেপে অ্যাড দেখুন।`);
                    }
                } catch(e) {
                    wbWatchReset();
                    tg.showAlert('⚠️ যাচাই করা গেল না — আবার চেষ্টা করুন।');
                } finally { gateAutoRunning = false; }
            }

            // 🔧 রিলোড-রিকভারি: অ্যাড থেকে ফিরে মিনি-অ্যাপ রিলোড হলে চলমান Watch-গেট অটো-ভেরিফাই করে মুভির পেজ খুলে দেয়
            async function recoverWatchGate() {
                let rec = null; try { rec = JSON.parse(localStorage.getItem('vb_watch_gate') || 'null'); } catch(e) {}
                if (!rec || !rec.g) return;
                if (Date.now() - (rec.t || 0) > 30*60*1000) { try { localStorage.removeItem('vb_watch_gate'); } catch(e) {} return; }
                try {
                    const res = await fetch('/api/ad/verify', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: rec.g, initData: INIT_DATA})});
                    const v = await res.json();
                    try { localStorage.removeItem('vb_watch_gate'); } catch(e) {}
                    if (v && v.ok && v.done && rec.m) { openDetailById(rec.m); }
                } catch(e) {}  // নেটওয়ার্ক সমস্যা → চুপচাপ পাস
            }
            // 📳 "বটে যান" — ক্লিক করলেই ফোন ভাইব্রেট (মালিকের নির্দেশ: আগে কাঁপত, মাঝখানে ভাঙা ছিল — এখন ফিক্সড),
            // তারপর ?start=f_<movieId> ডিপ-লিংকে বট চ্যাট খুলবে — ফাইল ওপরেই থাকবে, বাড়তা কোনো মেসেজ যাবে না।
            function goToBotForFile() {
                vbVibrate('tap');
                closeModal('successModal');
                const fid = activeFileId || currentDetailId || '';
                const httpsUrl = 'https://t.me/' + BOT_USER + '?start=f_' + fid;
                let tgUrl = httpsUrl;
                try { tgUrl = 'tg://resolve?domain=' + BOT_USER + '&start=f_' + fid; } catch(e) {}
                try { window.location.href = tgUrl; } catch(e) {}
                setTimeout(function(){ try { if (tg.openTelegramLink) { tg.openTelegramLink(httpsUrl); } else { window.open(httpsUrl, '_blank'); } } catch(e) { try { window.open(httpsUrl, '_blank'); } catch(e2) {} } }, 800);
                setTimeout(function(){ try { tg.close(); } catch(e) {} }, 900);
            }

            // 🛡️ অ্যান্টি-বাইপাস হেল্পার: শুধু অ্যাড পেজে (মিনি অ্যাপ লুকানো থাকা অবস্থায়) কাটানো সময়ই গোনা হয়;
            // অ্যাপে ফিরে বসে থাকলে টাইমার এগোবে না — আগে ফিরলে আবার শুরু থেকে অ্যাড দেখতে হবে
            function adTotalAway() { return adAwayMs + (adAwayStart !== null ? (Date.now() - adAwayStart) : 0); }

            /* ═══ 🆕 ইন-অ্যাপ অ্যাড-ব্রাউজার (Movie Box-এর সেম সিস্টেম কপি — নাম: BD Viral Bot) ═══
               ডাউনলোড/Watch Now গেটের অ্যাড আর বাইরের ব্রাউজারে না নিয়ে মিনি-অ্যাপের ভিতরেই:
               টপ-বারে "Ad" ব্যাজ + লোগো "B" + "BD Viral Bot" + কাউন্টডাউন ("Close in Xs") + ✕ বাটন।
               • লোড-ওয়েট: কাউন্টডাউন শুরু হয় iframe-এর অ্যাড-পেজ লোড হলে; ৭ সে-তে লোড না হলে
                 ক্যাশ-বাস্টার রিট্রাই; ১২ সে-তেও না হলে সেফটি-স্টার্ট (গেট কখনো আটকায় না)
               • ✕ চাপলে সময়ের আগে বাধা ("X সেকেন্ড বাকি"), শেষ হলে বন্ধ; ← চাপলে গেট-বাতিল
               • iOS/iPad/Mac/পিসি (tdesktop/web) → অটো বাইরের-ব্রাউজার — ওভারলে-কাউন্টডাউন তবু চলে,
                 ফিরে এলে অটো-ভেরিফাই — অ্যাড দেখা ও ফাইল-ডেলিভারি দুই পথেই নিশ্চিত */
            function bnNum(n) { return String(n); }  // বাংলা-সংখ্যা শিম (Movie Box-এর হেল্পার)
            function showPulldown(msg, kind) {  // ছোট টোস্ট-শিম (Movie Box-এর পুলডাউন-বারের বদলে)
                try {
                    let t = document.createElement('div');
                    t.style.cssText = 'position:fixed;left:50%;transform:translateX(-50%);bottom:84px;z-index:100000;background:#1e293b;color:#e2e8f0;padding:10px 16px;border-radius:12px;font-size:13px;font-weight:700;box-shadow:0 8px 24px rgba(0,0,0,.45);max-width:88%;text-align:center;';
                    t.textContent = msg; document.body.appendChild(t);
                    setTimeout(function() { try { t.remove(); } catch(e) {} }, 3200);
                } catch(e) { try { tg.showAlert(msg); } catch(e2) {} }
            }
            let inappAdSt = { active: false, mode: '', timer: null, wait: 10, t0: 0, done: false, cb: null, onBack: null, link: '', loading: false, loadWaitTimer: null, retryTimer: null, extFallback: false, ext: false };
            function inappAdStartCountdown_() {
                /* ⏱️ আসল কাউন্টডাউন-স্টার্ট — অ্যাড-পেজ লোড হলে/সেফটি-ক্যাপে ডাকা হয়;
                   টাইমার একবারই শুরু — সেফটি-ক্যাপের পরে দেরিতে লোড হলেও রিসেট হবে না */
                if (!inappAdSt.active || inappAdSt.done || inappAdSt.timer) return;
                inappAdSt.loading = false; inappAdSt.t0 = Date.now();
                inappAdUI_(inappAdSt.wait * 1000);
                inappAdSt.timer = setInterval(inappAdTick_, 250);
            }
            function inappAdFrameOnload_() {
                /* 🖼 iframe-এ অ্যাড-পেজ লোড হয়েছে → এখনই কাউন্টডাউন শুরু */
                if (!inappAdSt.active || inappAdSt.done) return;
                try { if (inappAdSt.loadWaitTimer) { clearTimeout(inappAdSt.loadWaitTimer); inappAdSt.loadWaitTimer = null; } if (inappAdSt.retryTimer) { clearTimeout(inappAdSt.retryTimer); inappAdSt.retryTimer = null; } } catch(e) {}
                inappAdStartCountdown_();
            }
            function inappAdUseExternal_() {
                /* 🌐 কোথায় অ্যাড খুলবে — 'auto': Android মোবাইল ও PC/ডেস্কটপ (tdesktop/web) →
                   মিনি-ব্রাউজার (ওভারলে iframe — অ্যাপের ভিতরেই অ্যাড);
                   🔧 ডেস্কটপ আর বাইরের ব্রাউজারে যেত না — tg.openLink বারবার "Open this link?"
                   কনফার্ম-পপআপ দেখাত (মালিকের নির্দেশে বাদ)। iframe-এ অ্যাড-পেজ না চললে ওভারলের
                   নিজের "ব্রাউজারে খুলুন" ফলব্যাক বাটন আসে — তখনই শুধু ইউজারের ইচ্ছায় বাইরে যাবে।
                   শুধু iPhone/iPad/Mac (ios/macos) → বাইরের ব্রাউজার (ওভারলে-iframe iOS-এ ঠিকমতো চলে না)। */
                try {
                    const p = String((typeof tg !== 'undefined' && tg.platform) || '').toLowerCase();
                    if (p === 'ios' || p === 'macos') return true;
                } catch(e) {}
                return false;
            }
            function inappAdOpenUI_(link, waitSec, mode, cb, onBack) {
                adGateInappOpen = true;  // 🛡️ ওভারলে চলাকালীন পুরনো visibility-বিকন-ফ্লো থামবে (নিচের গার্ড)
                if (inappAdSt.timer) { clearInterval(inappAdSt.timer); inappAdSt.timer = null; }  /* পুরনো সেশনের টাইমার — নতুন গেটে লোড-ওয়েট স্টেট ওভাররাইড করতে পারে না */
                inappAdSt.active = true; inappAdSt.mode = mode || 'generic'; inappAdSt.link = String(link || '');
                inappAdSt.wait = Math.max(1, parseInt(waitSec) || 10); inappAdSt.t0 = Date.now();
                inappAdSt.done = false; inappAdSt.cb = cb || null; inappAdSt.onBack = onBack || null;
                inappAdSt.loading = false; inappAdSt.extFallback = false;
                document.getElementById('adGateModal') && (document.getElementById('adGateModal').style.display = 'none');
                document.getElementById('inappAdBrowser').style.display = 'flex';
                if (inappAdUseExternal_()) {
                    /* 🌐 বাইরের-ব্রাউজার মোড: অ্যাড-লিঙ্ক ডিফল্ট ব্রাউজারে খুলে যায় (নেটওয়ার্কের
                       কুকি-ভেরিফিকেশন সবচেয়ে ভালো পায়); কাউন্টডাউন-ওভারলে ও অটো-ভেরিফাই তবু এখানেই চলে */
                    inappAdSt.ext = true;
                    try { document.getElementById('inappAdFrame').src = 'about:blank'; } catch(e) {}
                    try { tg.openLink(link); } catch(e) { try { window.open(link, '_blank'); } catch(e2) {} }
                    inappAdStartCountdown_();  // বাইরে খুলছে — অপেক্ষার দরকার নেই, এখনই টাইমার
                    return;
                }
                inappAdSt.ext = false;
                /* 🖼 ইন-অ্যাপ মোড: কাউন্টডাউন এখনই শুরু নয় — চিপে "লোড হচ্ছে…", iframe-লোডে শুরু */
                inappAdSt.loading = true;
                try { document.getElementById('inappAdFrame').src = link; } catch(e) { inappAdStartCountdown_(); return; }
                const chip = document.getElementById('inappAdTimerChip');
                try { chip.innerHTML = '⏳ লোড হচ্ছে…'; chip.className = 'load'; document.getElementById('inappAdCloseBtn').className = 'load'; document.getElementById('inappAdProgBar').style.width = '100%'; } catch(e2) {}
                try {
                    const fr = document.getElementById('inappAdFrame');
                    if (inappAdSt._onload) { try { fr.removeEventListener('load', inappAdSt._onload); } catch(e3) {} }
                    inappAdSt._onload = inappAdFrameOnload_;
                    fr.addEventListener('load', inappAdFrameOnload_);
                } catch(e4) { inappAdStartCountdown_(); return; }
                /* 🔁 ৭ সে: লোড না হলে একবার ক্যাশ-বাস্টার রিট্রাই (স্লো নেটওয়ার্কে ফাঁকা-সাদা পেজ ফিক্স) */
                inappAdSt.retryTimer = setTimeout(function() {
                    if (!inappAdSt.active || inappAdSt.done || !inappAdSt.loading) return;
                    try { const fr2 = document.getElementById('inappAdFrame'); fr2.src = inappAdSt.link + (inappAdSt.link.indexOf('?') > -1 ? '&' : '?') + 'vbr=' + Date.now(); } catch(e) {}
                }, 7000);
                /* 🛡 ১২ সে: সেফটি-ক্যাপ — কাউন্টডাউন তবু শুরু (গেট কখনো আটকাবে না) */
                inappAdSt.loadWaitTimer = setTimeout(function() {
                    if (!inappAdSt.active || inappAdSt.done || !inappAdSt.loading) return;
                    inappAdStartCountdown_();
                }, 12000);
            }
            /* ↩️ "ব্যাক বাটন": ইউজার অ্যাড থেকে বেরিয়ে আসতে পারে। ব্যাক = গেট-বাতিল (ফাইল নেই);
               অ্যাড পুরো দেখলে আগের মতোই প্রসেস কমপ্লিট হবে — সার্ভার নিজেই যাচাই করে, বাইপাস অসম্ভব */
            function inappAdBack_() {
                if (!inappAdSt.active) return;
                const ob = inappAdSt.onBack; inappAdSt.onBack = null;
                inappAdHide_();
                if (ob) { try { ob(); } catch(e) {} }
                else { try { closeModal('adModal'); resetAdModal(); } catch(e2) {} }
                try { showPulldown('↩️ বিজ্ঞাপন থেকে বেরিয়ে এসেছেন — ফাইল পেতে আবার "বিজ্ঞাপন খুলুন" চাপুন', 'info'); } catch(e2) {}
            }
            /* 🔄 ম্যানুয়াল রিলোড — ফাঁকা/আটকে-থাকা অ্যাড-পেজ ইউজার নিজেই রিফ্রেশ করতে পারে;
               কাউন্টডাউন রিসেট হয় না, শুধু iframe-পেজ নতুন করে লোড হয় */
            function inappAdReload_() {
                if (!inappAdSt.active || inappAdSt.done) return;
                if (inappAdSt.ext || inappAdUseExternal_()) { try { tg.openLink(inappAdSt.link); } catch(e) { try { window.open(inappAdSt.link, '_blank'); } catch(e2) {} } return; }
                try {
                    const fr = document.getElementById('inappAdFrame');
                    try { fr.contentWindow.location.reload(); }
                    catch(e) { fr.src = fr.src; }  /* ক্রস-অরিজিনে reload() ব্লকড → একই URL আবার নেভিগেট */
                } catch(e3) {}
            }
            function inappAdTick_() {
                if (!inappAdSt.active) return;
                const remain = Math.max(0, inappAdSt.wait * 1000 - (Date.now() - inappAdSt.t0));
                inappAdUI_(remain);
                if (remain <= 0 && !inappAdSt.done) { inappAdSt.done = true; inappAdUI_(0); inappAdFinish_(); }
            }
            function inappAdFinish_() {
                /* ⏰ সময় শেষ → কলব্যাক (অটো-ভেরিফাই/ডেলিভারি) — একবারই (cb নিজের হাতে নিয়ে ফেলা হয়) */
                const cb = inappAdSt.cb; inappAdSt.cb = null;
                inappAdHide_();
                if (cb) { try { cb(); } catch(e) {} }
            }
            function inappAdUI_(remainMs) {
                try {
                    const chip = document.getElementById('inappAdTimerChip');
                    const btn = document.getElementById('inappAdCloseBtn');
                    const bar = document.getElementById('inappAdProgBar');
                    if (inappAdSt.done) {
                        chip.innerHTML = '✅ Close';
                        chip.className = 'done'; btn.className = 'done'; bar.style.width = '0%';
                    } else {
                        /* মালিকের নির্দেশ (Movie Box-এর রেফারেন্স): কাউন্টডাউন-লেখাটা ইংলিশে — "Close in Xs" */
                        const s = Math.max(0, Math.ceil(remainMs / 1000));
                        chip.innerHTML = (inappAdSt.extFallback ? '🌐 ' : '') + 'Close in ' + bnNum(s) + 's';
                        chip.className = ''; btn.className = '';
                        bar.style.width = Math.max(0, Math.min(100, (remainMs / (inappAdSt.wait * 1000)) * 100)) + '%';
                    }
                } catch(e) {}
            }
            function inappAdHide_() {
                adGateInappOpen = false;
                inappAdSt.active = false;
                if (inappAdSt.timer) { clearInterval(inappAdSt.timer); inappAdSt.timer = null; }
                /* 🧹 লোড-ওয়েট টাইমার + iframe-লিসেনার পরিষ্কার — পরের গেটে বাসি হ্যান্ডলার চলবে না */
                try { if (inappAdSt.loadWaitTimer) { clearTimeout(inappAdSt.loadWaitTimer); inappAdSt.loadWaitTimer = null; } if (inappAdSt.retryTimer) { clearTimeout(inappAdSt.retryTimer); inappAdSt.retryTimer = null; } } catch(e) {}
                try { const fr = document.getElementById('inappAdFrame'); if (inappAdSt._onload) { fr.removeEventListener('load', inappAdSt._onload); inappAdSt._onload = null; } } catch(e2) {}
                inappAdSt.loading = false;
                inappAdSt.extFallback = false; inappAdSt.ext = false;
                try {
                    document.getElementById('inappAdBrowser').style.display = 'none';
                    document.getElementById('inappAdFrame').src = 'about:blank';
                } catch(e3) {}
            }
            function inappAdCloseClick_() {
                if (!inappAdSt.active) return;
                if (!inappAdSt.done) {
                    /* 🚫 সময়ের আগে ✕ চাপলে বাধা — বাকি সময় জানিয়ে alert + বাটন-শেক */
                    const s = Math.ceil(Math.max(0, inappAdSt.wait * 1000 - (Date.now() - inappAdSt.t0)) / 1000);
                    try { const b = document.getElementById('inappAdCloseBtn'); b.className = 'shake'; setTimeout(function() { if (!inappAdSt.done) b.className = ''; }, 500); } catch(e) {}
                    try { tg.showAlert('⚠️ সময়ের আগে বন্ধ করা যাবে না! আর ' + bnNum(s) + ' সেকেন্ড বিজ্ঞাপন দেখতে হবে — সময় শেষ হলে অটোমেটিক ফাইল পেয়ে যাবেন।'); } catch(e) {}
                    return;
                }
                inappAdFinish_();
            }
            let adGateInappOpen = false;  // 🛡️ ওভারলে-চলাকালীন visibility/blur-হ্যান্ডলারের গার্ড

            /* ═══ ⏳ অ্যাড-চেইন স্প্ল্যাশ (Gopon Ghor-এর সেম ফ্লো) ═══
               "Preparing Premium Ad..." + কাউন্টডাউন — এক অ্যাড শেষ হলে প্যানেল-সেট সেকেন্ড (ডিফল্ট ৩)
               গুনে পরের অ্যাড আপনি-আপনি খুলে যায়; স্ক্রিনে ট্যাপ করলে অপেক্ষা স্কিপ করে সাথে সাথেই খুলবে। */
            let chainSplashTimer = null; let chainSplashCb = null;
            function showChainSplash(secs, subText, withCount, onDone) {
                let sp = document.getElementById('chainSplash');
                if (!sp) { if (onDone) onDone(); return; }
                document.getElementById('chainSplashTitle').innerText = 'Preparing Premium Ad...';
                document.getElementById('chainSplashSub').innerText = subText || 'প্রিমিয়াম অ্যাড প্রস্তুত হচ্ছে… অপেক্ষা করুন';
                document.getElementById('chainSplashSpin').style.display = (withCount ? 'none' : 'block');
                let cEl = document.getElementById('chainSplashCount');
                cEl.style.display = (withCount ? 'flex' : 'none');
                let left = Math.max(1, parseInt(secs) || 1);
                cEl.innerText = left;
                sp.style.display = 'flex';
                chainSplashCb = onDone;
                if (chainSplashTimer) clearInterval(chainSplashTimer);
                chainSplashTimer = setInterval(function() {
                    left--;
                    if (left <= 0) { hideChainSplash(); let cb = chainSplashCb; chainSplashCb = null; if (cb) cb(); }
                    else cEl.innerText = left;
                }, 1000);
                sp.onclick = function() { hideChainSplash(); let cb = chainSplashCb; chainSplashCb = null; if (cb) cb(); };  // ট্যাপ = স্কিপ
            }
            function hideChainSplash() { let sp = document.getElementById('chainSplash'); if (sp) sp.style.display = 'none'; if (chainSplashTimer) { clearInterval(chainSplashTimer); chainSplashTimer = null; } }

            async function openAdLink() {
                if (gateOpening) return; gateOpening = true;
                document.getElementById('adClickBtn').style.display = 'none';
                try {
                    // 🛡️ লিঙ্ক + gate_id সার্ভার থেকেই আসে (র‍্যান্ডম রোটেশন, no-repeat) — ক্লায়েন্টে লিংক বদলানোর সুযোগ নেই
                    const res = await fetch('/api/ad/start', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({initData: INIT_DATA, movieId: String(activeFileId || ''), adult: true})});
                    const g = await res.json();
                    if (!g.ok || !g.link) {
                        // লিঙ্ক পুল খালি/সমস্যা → ইউজার যেন আটকে না থাকে
                        gateOpening = false; finishAdRounds(); return;
                    }
                    currentGateId = g.gate_id; lastGateLink = g.link;
                    saveGateLS(g.gate_id, String(activeFileId || ''));  // 🔧 রিলোড-রিকভারি: gate_id সেভ
                    if (g.wait) adSettings.ad_wait = g.wait;
                    if (g.count) adSettings.ad_count = Math.max(1, g.count);
                    adStartTime = Date.now(); adAutoTriggered = false; adNativePhase = false;  // 🛡️ নতুন গেট — নেটিভ ফেজ কাউন্টডাউন শেষে আবার চালু হবে
                    adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                    if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                    if (g.open_mode === 'external') {
                        /* 🌐 অ্যাডমিন প্যানেলে 'ডিফল্ট ব্রাউজার' সেট — অ্যাড ইউজারের নিজের ব্রাউজারে খুলবে;
                           সময় পূর্ণ হলে (hidden→visible / focus ফিরলে) অটোমেটিক "Sending File..." +
                           সার্ভার-ভেরিফাই + ডেলিভারি (কোনো বাটন-চাপ লাগবে না)।
                           🔧 ফিক্স: আগে ডেস্কটপে hidden-সংকেত না ধরা পড়লে কাউন্টডাউন শেষ হয়েও কিছু না হয়ে
                           লিঙ্ক আবার দেখাত — এখন সময় শেষ হলে "⏳ অপেক্ষা করুন" স্টেটে গিয়ে ৩ সেকেন্ডের মাথায়
                           অটো-ভেরিফাই + ডেলিভারি করবেই (সার্ভারের দেওয়াল-ঘড়িতে wait সেকেন্ড প্রমাণ আছে)।
                           আর লিঙ্ক ব্লক হয়ে না খুললে ২ সেকেন্ডে বাটন ফিরে আসবে — আটকে থাকার সুযোগ নেই। */
                        tg.openLink(g.link);
                        setTimeout(function() {
                            // 🔧 ফলব্যাক: লিঙ্ক খুলেই ইউজার অ্যাপ ছেড়ে যায় (hidden) — ২ সেকেন্ডেও না গেলে লিঙ্ক ব্লকড;
                            // বাটন ফিরিয়ে আনি যাতে ইউজার নিজে চেপে খুলতে পারে (গেট তখনো চলছে — রিসেট নয়)
                            if (!adWasHidden && gateOpening && currentGateId === g.gate_id) {
                                let ob = document.getElementById('adClickBtn');
                                if (ob && document.getElementById('adModal').style.display !== 'none') {
                                    gateOpening = false; adAutoTriggered = false;
                                    ob.innerText = 'বিজ্ঞাপন খুলুন';
                                    ob.style.display = 'block';
                                }
                            }
                        }, 2000);
                        adCountdownTimer = setInterval(() => {
                            const remain = Math.max(0, Math.ceil((adSettings.ad_wait * 1000 - (Date.now() - adStartTime)) / 1000));
                            if (remain <= 0) {
                                clearInterval(adCountdownTimer); adCountdownTimer = null;
                                if (adWasHidden && adAwayStart === null) {
                                    // 📺 সময় শেষ + ইউজার অ্যাপে ফিরে আছে → কোনো অপেক্ষা/স্পিনার/লেয়ার নেই — সরাসরি
                                    // নেটওয়ার্কের নিজের অ্যাড (Monetag/TADS র‍্যান্ডম রোটেশন); তাদের ক্লোজ হলেই ভেরিফাই + ফাইল
                                    adNativePhase = true;  // 🛡️ এখন থেকে blur/focus-হ্যান্ডলার চুপ (নেটিভ অ্যাডের focus-ঘটা আসল away নয়)
                                    runNetworkAdThen(function() { autoSendAfterAd(); });
                                }
                                // (ইউজার এখনো অ্যাড পেজে থাকলে কিছু করার নেই — অ্যাপে ফিরতেই visibilitychange/focus →
                                // adUserReturned() নেটওয়ার্কের অ্যাড চালাবে। আগের ৩-সেকেন্ড "অপেক্ষা করুন" লেআউট
                                // টোটালি বাদ — মালিকের নির্দেশ: ব্যাক করলেই ২য় অ্যাড, কোনো গ্যাপ নয়।)
                            }
                        }, 250);
                    } else {
                        /* 📱 ইন-অ্যাপ অ্যাড-ব্রাউজার (Movie Box-এর সেম সিস্টেম, অ্যাডমিনের ডিফল্ট সেটিং):
                           অ্যাড মিনি-অ্যাপের ভিতরেই খুলবে — কাউন্টডাউন শেষ হলেই অটোমেটিক autoSendAfterAd()
                           ("Sending File..." + সার্ভার-ভেরিফাই + ডেলিভারি); ← ব্যাক চাপলে গেট-বাতিল →
                           আবার "বিজ্ঞাপন খুলুন" বাটন। অ্যাডস আসবে এই বটের নিজের পুল থেকে (র‍্যান্ডম রোটেশন)।
                           ⏳ Gopon Ghor-স্টাইল: খোলার আগে ছোট "Preparing Premium Ad..." স্প্ল্যাশ। */
                        showChainSplash(1, 'প্রিমিয়াম অ্যাড প্রস্তুত হচ্ছে… অপেক্ষা করুন', false, function() {
                            /* 👁️ এই cb টাইমার-শেষেই ফায়ার করতে পারে (ইউজার তখনও অ্যাড-পেজে) — তবে
                               runNetworkAdThen-এর দর্শক-গেট নিজেই ইউজার-ফিরতে অপেক্ষা করে; অ্যাপে ফিরতেই
                               নেটওয়ার্কের অ্যাড পপ করবে (মালিকের নির্দেশ: ইউজারের চোখের সামনেই অ্যাড)। */
                            inappAdOpenUI_(g.link, adSettings.ad_wait, 'generic', function() { adNativePhase = true; runNetworkAdThen(function() { autoSendAfterAd(); }); }, function() {
                                // ↩️ ব্যাক = গেট-বাতিল — চলমান সার্ভার-গেট abort + মোডাল রিসেট
                                gateOpening = false; adAutoTriggered = false;
                                if (currentGateId) { try { fetch('/api/ad/abort', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: currentGateId, initData: INIT_DATA}), keepalive: true}).catch(function(){}); } catch(e) {} currentGateId = null; }
                                clearGateLS();
                                resetAdModal();
                            });
                        });
                    }
                } catch(e) {
                    gateOpening = false;
                    document.getElementById('adClickBtn').style.display = 'block';
                }
            }

            /* ═══ 📺 নেটিভ অ্যাড-নেটওয়ার্ক ইন্টিগ্রেশন (Monetag / TADS — টেলিগ্রাম মিনি-অ্যাপ অফিসিয়াল) ═══
               মালিকের নির্দেশ: এখানে আমাদের বানানো কোনো "মিনি-অ্যাপ স্টাইল" অ্যাড লেয়ার/স্কিপ-বাটন চলবে না —
               Monetag আর TADS নিজেরাই মিনি-অ্যাপ সাপোর্ট করে, তাই তাদের নিজের SDK/উইজেট-ই নিজেদের UI দিয়ে
               অ্যাড দেখাবে (তাদের নিজেদের ক্লোজ-বাটনসহ)।
               👁️ মালিকের নির্দেশ ১ (দর্শক-গেট): অ্যাড চলবে শুধু তখনই, যখন ইউজার সত্যিই অ্যাপে ফিরে এসে দেখছে
                 (visible + focus, নয়তো টাচ-সংকেত)। ডাইরেক্ট-লিংকে থাকাকালীন টাইমার শেষ হলেও অ্যাড আর
                 চুপচাপ চলবে না (চোখে পড়ে না, রাউন্ড বৃথা) — ইউজার অ্যাপে ফিরতেই অ্যাড পপ করবে।
               🎯 মালিকের নির্দেশ ২ (ফলব্যাক-চেইন): পিক করা নেটওয়ার্কের প্রমিস ১.২ সেকেন্ডের কমে সেটল =
                 অ্যাড দেখায়নি (ফিল নেই/এরর) → সাথে সাথে পরের চালু নেটওয়ার্ক চেষ্টা; সবাই ফেল করলে পরের
                 ধাপ। এক নেটওয়ার্কের ফাঁকা ফিড আর কোনো রাউন্ড খেয়ে ফেলবে না — Monetag ফেল → TADS, TADS
                 ফেল → Monetag।
               • অফিসিয়াল নিয়ম (docs.monetag.com / tads.me): এক জোনের SDK পেজে একবারই থাকে — তাই সব চালু
                 স্ক্রিপ্ট সার্ভার থেকেই <head>-এ বসে (TADS-এর "in <head>, before other scripts" নিয়মসহ) —
                 পেজ-লোডেই প্রি-লোড হয়ে অ্যাড সাথে সাথে আসে।
               • data-sdk থাকা স্ক্রিপ্টের শো-ফাংশন (যেমন show_12538104) প্রমিস দেয় — রিজলভ = অ্যাড বন্ধ।
               • TADS-এর রিওয়ার্ডেড উইজেট (data-widget আট্রিবিউট, যেমন "14017" — BD Viral Box): অ্যাড আনতে
                 তাদের অফিসিয়াল API: tads.ads.init({placement}) → unit.showAd() (ওদের widget.js সোর্স থেকে
                 যাচাইকৃত; শো-ফাংশন মতোই প্রমিস-ভিত্তিক)।
               • 🎛️ প্যানেল-কন্ট্রোল: "স্ক্রিপ্ট অ্যাড" ট্যাবে প্রত্যেক নেটওয়ার্কের আলাদা টগল — একটা বন্ধ করলে
                 বাকিরা চলবে, সব বন্ধ করলে আগের পুরনো ফ্লো (নেটওয়ার্ক-অ্যাড ছাড়া, ডাইরেক্ট-লিংক → ভিডিও);
                 নতুন নেটওয়ার্ক/নতুন আইডি যোগ করা যায় যত খুশি (data-sdk/data-widget আট্রিবিউটসহ কোড)। */
            const SCRIPT_ADS = __SCRIPT_ADS_JSON__;
            const TADS_PLACEMENT = __TADS_PLACEMENT_JSON__;   // 🎯 প্যানেলের TADS Placement ID — data-widget-ছাড়া স্ক্রিপ্টে এটাই উইজেট-আর্গ
            let scriptAdBusy = false;
            let scriptAdLastIdx = -1;
            let NET_AD_SAFETY_MS = 45000;   // 🛟 প্রমিস কোনোভাবে ঝুলে থাকলে সর্বোচ্চ এই সময় পরেই পরের ধাপ — ইউজার কখনো আটকাবে না
            const netAdSdkNames = {};       // idx → data-sdk শো-ফাংশনের নাম ('tads' = data-widget রিওয়ার্ডেড) — মাউন্টের সময়ই জমা হয়
            const netAdSdkArgs = {};        // idx → TADS data-widget-এর উইজেট-ID (যেমন 14017)
            try { scriptAdLastIdx = parseInt(sessionStorage.getItem('vbScriptAdLast') || '-1', 10); if (isNaN(scriptAdLastIdx)) scriptAdLastIdx = -1; } catch(eSA0) {}
            /* 🩺 নেটওয়ার্ক-অ্যাড ডায়াগনস্টিক (movieboxx-বটের সেম সিস্টেম — মালিকের "অ্যাড আসতেছে না" সমস্যার
               স্থায়ী-সমাধান): প্রতিটা সাফল্য/ফেল-কারণ সার্ভারে রিপোর্ট হয় → অ্যাডমিন প্যানেলের "স্ক্রিপ্ট অ্যাড"
               ট্যাবে গোনা দেখা যাবে — কেন অ্যাড চলেনি সেটা আর অন্ধকারে গুটিয়ে বসে থাকতে হবে না। */
            function _netDiag(tag) {
                try { if (typeof INIT_DATA === 'undefined' || !INIT_DATA) return;
                    fetch('/api/ad/net-diag', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({initData: INIT_DATA, tag: String(tag || '')})}).catch(function(){});
                } catch(eDg) {}
            }
            function netAdSdkCandidates() {
                /* 🛠 ফিক্স ("একটাও অ্যাড চলতেছে না"): আগে ট্রিগার-যোগ্য অ্যাড = শুধু পেস্ট-করা স্ক্রিপ্টের
                   data-sdk/data-widget স্ক্যান — লিস্ট খালি হলে (Placement-সেভের ওয়াইপ-বাগে খালি হয়ে গিয়েছিল)
                   বা স্ক্রিপ্ট-কোড স্ক্যানে না ধরা পড়লে pool খালি → রাউন্ড অ্যাড ছাড়াই পাস।
                   🎯 এখন movieboxx-ফ্লো: প্যানেলের TADS Placement ID নিজেই স্বাধীন ট্রিগার — আইডি বসালেই
                   TAds প্রথম প্রায়োরিটিতে চলবে (মালিক: "আপাতত টিয়ার্স অ্যাডটা চালাবো"); পেস্ট-করা এন্ট্রিগুলো
                   পরে (ফলব্যাক/অতিরিক্ত) — Monetag-এন্ট্রি টগল-অফ থাকলে সেটা তবু চলবে না। */
                const out = [];
                const _tp = String(TADS_PLACEMENT || '').trim();
                if (_tp) out.push({a: {name: 'TAds', code: '', on: true}, i: -1, sdk: 'tads', arg: _tp});
                (SCRIPT_ADS || []).forEach((a, i) => {
                    const _s = netAdSdkNames[i] || '', _g = netAdSdkArgs[i] || '';
                    if (a && a.on !== false && a.code && _s) { if (_tp && _s === 'tads' && _g === _tp) return; out.push({a: a, i: i, sdk: _s, arg: _g}); }
                });
                return out;
            }
            function mountNetAdScripts() {
                /* 🧠 স্ক্রিপ্টগুলো এখন সার্ভার থেকেই <head>-এ বসে আসে (TADS-এর অফিসিয়াল নিয়ম:
                   "in <head>, before other scripts" — body-তে JS দিয়ে বসালে ওদের signed-open যাচাই
                   ও অ্যাড নির্ভরযোগ্যভাবে চলে না)। তাই এখানে আর DOM-এ বসানো হয় না (ডাবল-লোড বন্ধ) —
                   শুধু কোড স্ক্যান করে data-sdk শো-ফাংশনের নাম জমা হয়, যাতে runNetworkAdThen পোলিং করতে পারে। */
                (SCRIPT_ADS || []).forEach(function(a, i) {
                    if (!a || a.on === false || !a.code) return;
                    try {
                        const doc = new DOMParser().parseFromString(String(a.code), 'text/html');
                        /* ⚠️ আসল ব্রাউজারে DOMParser শুরুতেই পাওয়া <script> ট্যাগ <head>-এ বসায়
                           (body.childNodes খালি থেকে যায়!) — তাই querySelectorAll('script') —
                           head হোক বা body, সব স্ক্রিপ্ট-ট্যাগ ধরা পড়বে। */
                        Array.from(doc.querySelectorAll('script')).forEach(function(node) {
                            const ds = node.getAttribute('data-sdk');
                            if (ds) netAdSdkNames[i] = ds;
                            /* 🎬 TADS রিওয়ার্ডেড উইজেট: data-widget আট্রিবিউট (যেমন 14017 — BD Viral Box) —
                               এই এন্ট্রিও এখন ট্রিগার-যোগ্য: runNetworkAdThen তাদের অফিসিয়াল API চালায়:
                               tads.ads.init({placement}) → ইউনিট.showAd() — প্রমিস রিজলভ = অ্যাড বন্ধ। */
                            const dw = node.getAttribute('data-widget');
                            if (dw) { netAdSdkNames[i] = 'tads'; netAdSdkArgs[i] = String(dw); }
                            /* 🎯 প্যানেলের TADS Placement ID (movieboxx-ফ্লো — "আইডি ছাড়া তো হবে না"): পেস্ট করা
                               tads-স্ক্রিপ্টে data-widget অ্যাট্রিবিউট না থাকলে প্যানেলে বসানো আইডিই উইজেট-আর্গ হয় —
                               নইলে অ্যাড ট্রিগারই হতো না। স্ক্রিপ্টে নিজস্ব data-widget থাকলে সেটাই প্রাধান্য পায়। */
                            else if (/w\\.tads\\.me\\/widget\\.js/i.test(String(node.getAttribute('src') || '')) && String(TADS_PLACEMENT || '').trim()) { netAdSdkNames[i] = 'tads'; netAdSdkArgs[i] = String(TADS_PLACEMENT).trim(); }
                        });
                    } catch(eSA1) {}
                });
            }
            /* 👁️ দর্শক-গেট (মালিকের নির্দেশ): "ইউজার দেখছে" সংকেত — পেজ visible + focused; কিছু ওয়েবভিউতে
               focus-সংকেত অনির্ভরযোগ্য, তাই ইউজারের যেকোনো টাচ/ক্লিক/কি-প্রেসও "দেখছে" হিসেবে গণ্য। */
            let NET_AD_MIN_SHOWN_MS = 1200;  // প্রমিস এর চেয়ে দ্রুত সেটল = অ্যাড আসলে দেখায়নি (ফিল নেই/এরর)
            let NET_AD_WATCH_MAX_MS = 120000;  // ইউজার ২ মিনিটেও না ফিরলে অ্যাড ছাড়াই পরের ধাপ (আটকাবে না)
            let netAdGestureSeen = false;
            function netAdWatchBind_() {
                ['pointerdown', 'touchstart', 'keydown'].forEach(function(ev) {
                    try { document.addEventListener(ev, function() { netAdGestureSeen = true; }, {passive: true}); } catch(eWA0) {}
                });
            }
            function netAdWatchingNow() {
                let vis = true, foc = true;
                try { vis = !document.hidden; } catch(eWA1) {}
                try { foc = document.hasFocus(); } catch(eWA2) { foc = true; }
                return vis && (foc || netAdGestureSeen);
            }
            /* 🎬 একটা নেটওয়ার্কের অ্যাড চালানো — SDK-লোড পোলিংসহ; cb(shown): অ্যাড সত্যিই দেখাল (≥
               NET_AD_MIN_SHOWN_MS চলেছিল) = true; ফিল নেই/এরর/SDK লোড হয়নি = false → চেইন পরেরটা চাইবে। */
            function runOneNetAd(pick, cb) {
                let tries = 0;
                const pollT = setInterval(function() {
                    tries++;
                    if (pick.sdk === 'tads') {
                        /* 🎯 প্যানেল-ফিক্স (movieboxx-প্যাটার্ন): আইডি নেই / ভুল ফরম্যাট → এই নেটওয়ার্ক স্কিপ —
                           পরের চালু নেটওয়ার্ক চেষ্টা হবে; আগে init({placement: undefined}) চুপচাপ ব্যর্থ হয়ে
                           পুরো অ্যাড-রাউন্ড খেয়ে ফেলত। সংখ্যা-আইডি = নম্বর, না হলে স্ট্রিং হুবহু যায়। */
                        const _P = String(pick.arg || '').trim();
                        if (!_P || !/^[A-Za-z0-9_-]+$/.test(_P)) { clearInterval(pollT); try { _netDiag('tads_no_placement'); } catch(eDgP) {} try { cb(false); } catch(eP0) {} return; }
                        /* 🎬 TADS রিওয়ার্ডেড শাখা (অফিসিয়াল API — ওদের widget.js থেকে যাচাইকৃত, movieboxx-এর সেম কল):
                           tads.ads.init({placement, onShowReward, onAdsNotFound}) → ctrl.showAd() —
                           • onShowReward = ইমপ্রেশন গোনা হয়েছে → অ্যাড সত্যিই চলেছে
                           • onAdsNotFound = এখন অ্যাড (fill) নেই → সাথে সাথে পরের নেটওয়ার্ক (আগে এই কলব্যাক
                             ছিল না — ফাঁকা ফিডে প্রমিস ঝুলে রাউন্ড খেয়ে ফেলত / কিছুই চলত না) */
                        let T = null;
                        try { T = window.tads; } catch(eWA3) {}
                        if (T && T.ads && typeof T.ads.init === 'function') {
                            clearInterval(pollT);
                            const shownAt = Date.now();
                            let nDone = false;  // একবারই সেটল — কলব্যাক আর প্রমিস দুই দিক থেকে ডাবল-cb বন্ধ
                            const nFin = function(ok) { if (nDone) return; nDone = true; try { cb(!!ok); } catch(eN0) {} };
                            try {
                                const pr = T.ads.init({
                                    placement: (/^\\d+$/.test(_P) ? parseInt(_P, 10) : _P),
                                    type: 'FULLSCREEN_REWARDED',  // 🛠 movieboxx-বটের verified API-সেম প্যারাম — এটা ছাড়া ফুলস্ক্রিন-রিওয়ার্ডেড ইউনিট আসত না
                                    onShowReward: function() { try { _netDiag('tads_ok'); } catch(eDg1) {} setTimeout(function() { nFin(true); }, 400); },
                                    onAdsNotFound: function() { try { _netDiag('tads_not_found'); } catch(eDg2) {} nFin(false); }
                                });
                                if (pr && typeof pr.then === 'function') {
                                    pr.then(function(u) {
                                        if (nDone) return;
                                        let p2 = null;
                                        try { p2 = (u && typeof u.showAd === 'function') ? u.showAd() : null; } catch(eWA6) { try { _netDiag('tads_err'); } catch(eDg3) {} nFin(false); return; }
                                        if (p2 && typeof p2.then === 'function') {
                                            p2.then(function() { nFin(Date.now() - shownAt >= NET_AD_MIN_SHOWN_MS); },
                                                    function() { nFin(Date.now() - shownAt >= NET_AD_MIN_SHOWN_MS); });
                                        } else { setTimeout(function() { nFin(true); }, 1500); }  // প্রমিস নেই — বিরতির পরে "দেখাল" ধরা হয়
                                    }, function() { if (Date.now() - shownAt < NET_AD_MIN_SHOWN_MS) { try { _netDiag('tads_err'); } catch(eDg4) {} } nFin(Date.now() - shownAt >= NET_AD_MIN_SHOWN_MS); });
                                } else { setTimeout(function() { nFin(true); }, 1500); }
                            } catch(eWA4) { try { _netDiag('tads_err'); } catch(eDg5) {} nFin(false); return; }
                        } else if (tries > 15) {  // ~৬ সেকেন্ডেও widget.js লোড হয়নি (নেট ফেল)
                            clearInterval(pollT); try { _netDiag('tads_sdk_missing'); } catch(eDg6) {} try { cb(false); } catch(eWA13) {}
                        }
                        return;
                    }
                    let f = null;
                    try { f = window[pick.sdk]; } catch(eWA14) {}
                    if (typeof f === 'function') {
                        clearInterval(pollT);
                        const shownAt = Date.now();
                        let pr = null;
                        try { pr = f(); } catch(eWA15) { try { _netDiag('monetag_err'); } catch(eDg7) {} try { cb(false); } catch(eWA16) {} return; }  // 🎬 নেটওয়ার্কের নিজের ইন্টারস্টিশিয়াল
                        if (pr && typeof pr.then === 'function') {
                            pr.then(function() { if (Date.now() - shownAt >= NET_AD_MIN_SHOWN_MS) { try { _netDiag('monetag_ok'); } catch(eDg8) {} } try { cb(Date.now() - shownAt >= NET_AD_MIN_SHOWN_MS); } catch(eWA17) {} },
                                    function() { if (Date.now() - shownAt < NET_AD_MIN_SHOWN_MS) { try { _netDiag('monetag_err'); } catch(eDg9) {} } try { cb(Date.now() - shownAt >= NET_AD_MIN_SHOWN_MS); } catch(eWA18) {} });
                        } else { setTimeout(function() { try { _netDiag('monetag_ok'); } catch(eDg10) {} try { cb(true); } catch(eWA19) {} }, 1500); }
                    } else if (tries > 15) {  // ~৬ সেকেন্ডেও SDK লোড হয়নি (নেট ফেল)
                        clearInterval(pollT); try { _netDiag('monetag_sdk_missing'); } catch(eDg11) {} try { cb(false); } catch(eWA20) {}
                    }
                }, 400);
            }
            function runNetworkAdThen(onDone) {
                // 👁️ ইউজার দেখছে তখনই অ্যাড; 🎯 ফিল না থাকলে পরের নেটওয়ার্ক; সবাই ফেল করলে পরের ধাপ — কোনো কাস্টম লেয়ার নেই
                if (scriptAdBusy) { try { onDone(); } catch(eSA4) {} return; }
                const pool = netAdSdkCandidates();
                if (!pool.length) { try { _netDiag('net_pool_empty'); } catch(eDg0) {} try { onDone(); } catch(eSA5) {} return; }  // সব টগল-অফ → আগের পুরনো ফ্লো (নেটওয়ার্ক-অ্যাড ছাড়া)
                try { _netDiag('net_round_start'); } catch(eDg1) {}
                scriptAdBusy = true;
                netAdGestureSeen = false;
                let settled = false, safetyT = null, tried = [];
                const finish = function() { if (settled) return; settled = true; scriptAdBusy = false; if (safetyT) clearTimeout(safetyT); try { onDone(); } catch(eSA6) {} };
                /* 🧠 ধাপ ১ (দর্শক-গেট): ইউজার অ্যাপে ফিরে দেখছে কি না — না দেখলে অপেক্ষা; ফিরতেই অ্যাড
                   চলবে। ২ মিনিটেও না ফিরলে সেফটি-ক্যাপ এগিয়ে দেবে — ইউজার কখনো আটকাবে না। */
                const t0 = Date.now();
                const watchT = setInterval(function() {
                    if (settled) { clearInterval(watchT); return; }
                    if (netAdWatchingNow() || Date.now() - t0 >= NET_AD_WATCH_MAX_MS) {
                        clearInterval(watchT);
                        tryNext();
                    }
                }, 400);
                /* 🧠 ধাপ ২ (রোটেশন + ফলব্যাক-চেইন): শেষবারের নেটওয়ার্ক বাদ — বাকিদের মধ্যে র‍্যান্ডম পিক;
                   "অ্যাড দেখায়নি" হলে পরের নেটওয়ার্ক; প্রথম অ্যাড শুরুর সময় থেকেই ৪৫ সে-র সেফটি-ক্যাপ। */
                function tryNext() {
                    if (settled) return;
                    const rest = pool.filter(x => tried.indexOf(x.i) < 0);
                    if (!rest.length) { finish(); return; }  // সব নেটওয়ার্ক ফেল → পরের ধাপ (আটকাবে না)
                    /* 🎯 TAds-first (মালিক: "আপাতত টিয়ার্স অ্যাডটা চালাবো"): প্যানেলের Placement আইডির সিনথেটিক
                       ট্রিগার (i = -1) আছে ও এখনো চেষ্টা হয়নি → সেটাই সবার আগে; ফেল করলে তারপর বাকিদের র‍্যান্ডম রোটেশন */
                    let pick = rest.find(x => x.i === -1);
                    if (!pick) {
                        let cands = rest.filter(x => x.i !== scriptAdLastIdx);
                        if (!cands.length) cands = rest;
                        pick = cands[Math.floor(Math.random() * cands.length)];
                    }
                    scriptAdLastIdx = pick.i;
                    try { sessionStorage.setItem('vbScriptAdLast', String(pick.i)); } catch(eSA21) {}
                    if (!safetyT) safetyT = setTimeout(finish, NET_AD_SAFETY_MS);  // 🛟 প্রমিস ঝুললেও ইউজার আটকাবে না
                    runOneNetAd(pick, function(shown) {
                        if (settled) return;
                        tried.push(pick.i);
                        if (shown) { finish(); return; }  // ✅ অ্যাড সত্যিই দেখাল (≥১.২ সে চলেছিল) → পরের ধাপ
                        tryNext();  // ওই নেটওয়ার্কে ফিল নেই → পরের নেটওয়ার্ক
                    });
                }
            }
            mountNetAdScripts();  // 🚀 অ্যাপ খুলতেই সব নেটওয়ার্ক নেটিভ লোড (প্রি-লোড — অ্যাড সাথে সাথে আসবে)
            netAdWatchBind_();    // 👁️ টাচ/ক্লিক-শোনা চালু — "ইউজার দেখছে" সংকেতের ফলব্যাক

            // 📡 মালিকের নতুন অটো-সেন্ড ফ্লো (Movie Box-এর সেম সিস্টেম): ১০ সেকেন্ড শেষ হয়ে অ্যাপে ফিরতেই — কোনো বাটন চাপা লাগবে না।
            // সাথে সাথে "Sending File..." দেখিয়ে সার্ভার-ভেরিফাই → সব রাউন্ড শেষ হলে ফাইল ডেলিভারি;
            // আরও রাউন্ড বাকি থাকলে পরের অ্যাড খুলতে বলা হবে। 📳 ফিরতেই একবার শক্ত ভাইব্রেশন (এই বটের নিজের ফিচার)।
            async function autoSendAfterAd() {
                if (adAutoTriggered || adStartTime === 0 || !currentGateId) return;
                adAutoTriggered = true;
                adNativePhase = true;  // 🛡️ ভেরিফাই-চেইনও নেটিভ ফেজের অংশ — blur/focus-ঘটা থেকে সুরক্ষা
                if (!adBuzzDone) { adBuzzDone = true; vbVibrate('success'); }  // 📳 সময় পুরো হয়ে ফিরে এসেছে — একবারই
                showSending();  // 📡 ফিরতেই সাথে সাথে "Sending File..." — যাচাই-বাটন/অপেক্ষা কিছুই নেই
                // ⏳ Gopon Ghor-এর সেম "অপেক্ষা করুন" মেসেজ — যাচাই চলাকালীন ইউজার দেখবে
                try { document.getElementById('sendingSub').innerText = '⏳ অপেক্ষা করুন — বিজ্ঞাপন যাচাই ও ফাইল প্রস্তুত হচ্ছে…'; } catch(eSub) {}
                try {
                    // 🛡️ সার্ভার-ভেরিফাই: আসল সময় সার্ভারের হিসাব — ক্লায়েন্ট শুধু ফল দেখায়
                    const res = await fetch('/api/ad/verify', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: currentGateId, initData: INIT_DATA})});
                    const v = await res.json();
                    if (v.ok && v.done) {
                        currentGateId = null; gateOpening = false;
                        adRound++;
                        /* 📺 নেটওয়ার্কের নিজের অ্যাড (Monetag/TADS) এখন আগেই চলে গেছে — ডাইরেক্ট-লিংক থেকে
                           ফিরতেই চালু হয়, তাদের নিজের ক্লোজ (শো-ফাংশনের প্রমিস রিজলভ)-এর পরেই ভেরিফাই হয়।
                           তাই এখানে সরাসরি: সব রাউন্ড শেষ → ফাইল ডেলিভারি; আরও রাউন্ড বাকি → "বিজ্ঞাপন খুলুন (২/২)" বাটন। */
                        if (adRound >= adSettings.ad_count) {
                            finishAdRounds();  // → sendFileRequest: ফাইল ডেলিভারি + অটো-রিডাইরেক্ট + ক্লোজ
                        } else {
                            /* 🔙 আগের ফ্লো (ধাপে ধাপে — মালিকের নির্দেশ, সেম টু সেম): ধাপ ১ শেষ →
                               "বিজ্ঞাপন খুলুন" বাটন আবার ফিরে আসবে, উপরে "বিজ্ঞাপন স্টেপ: 2 / 2" দেখাবে →
                               ইউজার চেপে পরের অ্যাড দেখবে → সব ধাপ শেষ হলেই ফাইল সেন্ডিং হয়ে যাবে।
                               (অটো-চেইন বাদ — আগের মতো ম্যানুয়াল ধাপ।) */
                            hideSending();
                            adStartTime = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false; adNativePhase = false;  // 🛡️ ধাপ-স্ক্রিনে ফেরা — নেটিভ ফেজ শেষ
                            adAutoTriggered = false; adBuzzDone = false;
                            if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                            updateAdProgress();  // 📺 "বিজ্ঞাপন স্টেপ: 2 / 2"
                            let ab = document.getElementById('adClickBtn');
                            ab.innerText = 'বিজ্ঞাপন খুলুন (' + (adRound + 1) + '/' + adSettings.ad_count + ')';
                            ab.style.display = 'block';
                            document.getElementById('adModal').style.display = 'flex';
                        }
                    } else {
                        hideSending();
                        let remaining = (v && typeof v.remain === 'number') ? v.remain : 0;
                        if (v.ok === false) {
                            // auth/error/bad_gate — যাচাই-ই হয়নি, স্পষ্ট মেসেজ
                            resetAdModal();
                            tg.showAlert('⚠️ যাচাই করা গেল না — আবার অ্যাড খুলে চেষ্টা করুন।');
                        } else if (remaining > 0) {
                            // 🛡️ নেটওয়ার্ক-রেসে সামান্য সময় বাকি থাকলে সেই সামান্যটুকু পরে আবার অটো-চেষ্টা
                            // (সার্ভারে ১.২ সেকেন্ড গ্রেস আছে — সাধারণত এই শাখায় আসাই লাগে না)
                            setTimeout(function() { adAutoTriggered = false; autoSendAfterAd(); }, Math.min(remaining, 3) * 1000);
                        } else { resetAdModal(); }
                    }
                } catch(e) {
                    hideSending(); adAutoTriggered = false;
                    tg.showAlert('⚠️ নেটওয়ার্ক সমস্যা — অ্যাপে ফিরে আবার চেষ্টা করুন।');
                }
            }

            function finishAdRounds() {
                adStartTime = 0; adAwayMs = 0; adAwayStart = null; gateOpening = false;
                clearGateLS();  // 🔧 গেট শেষ — রিকভারি-রেকর্ড মুছে দাও (ডুপ্লিকেট যোগাযোগ বন্ধ)
                if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                closeModal('adModal');
                // 📳 ফাইল ডেলিভারির সময় আর ভাইব্রেট নয় — ঝাঁকুনি ফিরতেই একবার হয়ে গেছে (Movie Box-এর সেম ফ্লো)
                sendFileRequest(activeFileId, true);
            }

            // 🛡️ অ্যান্টি-বাইপাস মূল চেক: ইউজার অ্যাড থেকে অ্যাপে ফিরে এলেই চেক হয় (visibility + focus — দুই সংকেতেই) —
            // পুরো wait সেকেন্ড অ্যাডে থাকলে ভেরিফাই চালু হয়, আগে ফিরলে স্পষ্ট এলার্ট + আবার শুরু থেকে অ্যাড দেখতে হবে
            function adUserReturned() {
                if (adStartTime === 0) return;
                if (adNativePhase) return;  // 🛡️ নেটিভ-অ্যাড ফেজে (কাউন্টডাউন শেষ, Monetag/TADS চলছে) blur/focus-ঘটা ভুয়া "আগে ফিরে এসেছেন" — এখানেই থামুন (PC-তে গেট-abort → ফেল-লুপ বাগের ফিক্স)
                if (adAwayStart !== null) { adAwayMs += Date.now() - adAwayStart; adAwayStart = null; }
                sendGateBeat('back');  // 📡 সার্ভারকে "ফিরে এসেছি" জানানো — আসল অ্যাড-টাইম জমা হলো
                // ⏱️ কোন গেট চলছে সেই টাইমারই: Watch Now গেট → gateWaitSec (ডিফল্ট ৫), ডাউনলোড গেট → ad_wait (১০)
                const activeWait = gateGateId ? gateWaitSec : adSettings.ad_wait;
                const remain = Math.max(0, Math.ceil((activeWait * 1000 - adTotalAway()) / 1000));
                if (remain <= 0) {
                    // ✅ পুরো সময় অ্যাডে ছিল → মালিকের নতুন ফ্লো (Movie Box-এর সেম): কোনো বাটন নেই, সাথে সাথে অটো-অ্যাকশন
                    if (gateGateId) {  // ডিপ-লিংক গেট → সরাসরি ফাইলের পেজ
                        if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                        gateAutoVerify();
                    } else {           // ডাউনলোড গেট → সরাসরি নেটওয়ার্কের নিজের অ্যাড (Monetag/TADS), তাদের ক্লোজের পরে ভেরিফাই + ফাইল
                        if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                        adNativePhase = true;  // 🛡️ এখন থেকে blur/focus-হ্যান্ডলার চুপ
                        runNetworkAdThen(function() { autoSendAfterAd(); });
                    }
                } else {
                    // ⚠️ আগে ফিরে এসেছে — স্পষ্ট মেসেজ + আবার শুরু থেকে (সব ডিভাইসে কাজ করে)
                    try { if (typeof inappAdSt !== 'undefined' && inappAdSt.active) inappAdHide_(); } catch(eInapp) {}  // 🆕 ওভারলে-কাউন্টডাউনও বন্ধ — পরে স্টেল কলব্যাক চলবে না
                    const msg = `⚠️ আপনি সময়ের আগেই ফিরে এসেছেন! বিজ্ঞাপন পুরো ${activeWait} সেকেন্ড থাকতে হবে। (${remain}s বাকি ছিল) — আবার অ্যাড খুলে দেখুন।`;
                    if (gateGateId) { wbWatchReset(); } else { resetAdModal(); }
                    vbVibrate('warn');  // 📳 ছোট ভাইব্রেশন — সময় পুরো হয়নি বোঝার জন্য
                    tg.showAlert(msg);
                }
            }

            // 🛡️ ইন-অ্যাপ অ্যাড-ব্রাউজার চালু থাকলে (বাইরের-ব্রাউজার ফলব্যাক ছাড়া) এই away/back-বিকন-ফ্লো থামবে —
            // অ্যাড তখন মিনি-অ্যাপের ভিতরেই দেখা হচ্ছে, অ্যাপ hidden হয় না; ওভারলের নিজের কাউন্টডাউন-ই ভেরিফাই ডাকে।
            function inappOverlayDrives() { return (typeof adGateInappOpen !== 'undefined') && adGateInappOpen && (typeof inappAdSt !== 'undefined') && inappAdSt.active && !inappAdSt.ext; }
            document.addEventListener('visibilitychange', function() {
                if (adStartTime === 0) return;  // অ্যাড ফেজ চলছে না
                if (adNativePhase) return;  // 🛡️ নেটিভ-অ্যাড ফেজ — away/back-বিকন চুপ (Monetag-অ্যাডের focus-ঘটা আসল away নয়)
                if (inappOverlayDrives()) return;
                if (document.hidden) { adAwayStart = Date.now(); adWasHidden = true; sendGateBeat('away'); }
                else { adUserReturned(); }
            });
            // 🖥️ PC-ফিক্স: এক্সটার্নাল ব্রাউজারে অ্যাড খুললে টেলিগ্রাম উইন্ডো hidden হয় না — blur/focus-ই আসল সংকেত।
            window.addEventListener('blur', function() {
                if (adStartTime === 0) return;
                if (adNativePhase) return;  // 🛡️ নেটিভ-অ্যাড ফেজ — চুপ
                if (inappOverlayDrives()) return;
                if (adAwayStart === null) { adAwayStart = Date.now(); adWasHidden = true; sendGateBeat('away'); }
            });
            window.addEventListener('focus', function() {
                if (adStartTime === 0) return;
                if (adNativePhase) return;  // 🛡️ নেটিভ-অ্যাড ফেজ — চুপ
                if (inappOverlayDrives()) return;
                if (adAwayStart !== null) { adUserReturned(); }
            });

            // 📡 সেন্ডিং-ফ্লো (Movie Box-এর সেম সিস্টেম): ফাইল সার্ভার থেকেই ইউজারের বট চ্যাটে ডেলিভারি হয়ে যায় (/api/send) —
            // তারপর এই ডিপ-লিংক দিয়ে বট অটোমেটিক ইউজারকে বট-চ্যাটে নিয়ে যায় (ফাইল সামনেই থাকে) + মিনি অ্যাপ বন্ধ হয়ে যায়
            let botFileLink = 'https://t.me/' + BOT_USER;
            /* 🔗 বটে নেওয়ার ডিপ-লিংক: ওয়েবভিউতে t.me-লিংক খুললে টেলিগ্রাম 'START' ওয়েব-পেজ দেখায় কিন্তু চ্যাটে ঢোকে না —
               তাই আগে tg://resolve (সরাসরি বট-চ্যাটে ঢোকে), না হলে tg.openTelegramLink, শেষ ফলব্যাক নতুন-ট্যাব */
            function openBotDeep(httpsUrl) {
                let tgUrl = httpsUrl;
                try { const u = new URL(httpsUrl); const dom = u.pathname.replace('/', ''); const st = u.searchParams.get('start') || u.searchParams.get('startapp'); tgUrl = 'tg://resolve?domain=' + dom + (st ? '&start=' + st : ''); } catch(e) {}
                try { window.location.href = tgUrl; } catch(e) {}
                setTimeout(function(){ try { if (tg.openTelegramLink) { tg.openTelegramLink(httpsUrl); } else { window.open(httpsUrl, '_blank'); } } catch(e) { try { window.open(httpsUrl, '_blank'); } catch(e2) {} } }, 800);
            }
            // 🔇 বটে নেওয়ার সময় কোনো ভাইব্রেশন নেই — ছোট ৩৫০ms অপেক্ষার পর সরাসরি বট-চ্যাট খোলে (ফাইল আগেই বটে ডেলিভারি হয়ে থাকে)
            function openBotForFile() { setTimeout(function(){ openBotDeep(botFileLink); setTimeout(function(){ try { tg.close(); } catch(e) {} }, 900); }, 350); }

            // 📡 সেন্ডিং-স্ক্রিন হেল্পার: ফাইল পাঠানোর সময় পুরো স্ক্রিনে "Sending File..." দেখায় (মালিকের স্ক্রিনশট অনুযায়ী)
            function showSending() { const ov = document.getElementById('sendingOverlay'); if (!ov) return; document.getElementById('sendingOpenBtn').style.display = 'none'; document.getElementById('sendingTitle').innerText = 'Sending File...'; document.getElementById('sendingSub').innerText = 'Please wait, video is going to your bot inbox!'; ov.style.display = 'flex'; }
            function hideSending() { const ov = document.getElementById('sendingOverlay'); if (ov) ov.style.display = 'none'; }

            async function sendFileRequest(fileId, fromGate) {
                showSending();  // 📡 অ্যাডের কাউন্টডাউন শেষ হতেই / ডাউনলোড চাপতেই সাথে সাথে "Sending File..." স্ক্রিন
                try {
                    const res = await fetch('/api/send', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({userId: uid, movieId: fileId, initData: INIT_DATA})});
                    const data = await res.json();
                    if (data.ok) {
                        // ✅ ফাইল বট-ইনবক্সে চলে গেছে → সরাসরি বট-চ্যাটে নিয়ে যাওয়া হবে + মিনি অ্যাপ অটো-ক্লোজ।
                        botFileLink = 'https://t.me/' + BOT_USER;
                        document.getElementById('sendingTitle').innerText = '✅ File Sent!';
                        document.getElementById('sendingSub').innerText = 'Taking you to your bot inbox...';
                        fetchUserInfo();
                        setTimeout(function() { openBotForFile(); }, 1000);
                        // 🛡️ ফলব্যাক: কোনো কারণে অটো-রিডাইরেক্ট না হলে ৩ সেকেন্ড পর ম্যানুয়াল "Open Bot" বাটন জেগে ওঠে
                        setTimeout(function() { const ob = document.getElementById('sendingOpenBtn'); if (ob && document.getElementById('sendingOverlay').style.display !== 'none') ob.style.display = 'inline-block'; }, 3200);
                    } else if (data.new_user) {
                        // 🆕 বটকে এখনো START করেননি — টেলিগ্রামের নিয়মে বট নিজে থেকে ফাইল পাঠাতে পারে না।
                        // সেন্ডিং-স্ক্রিন সরিয়ে "বটে যান + START" মোডাল: START চাপলেই ফাইলটা একা একা চলে আসবে (বট কোনো লেখা পাঠাবে না)।
                        hideSending(); closeModal('detailModal'); showStartPrompt();
                    } else if (data.gate_required) {
                        /* 🛡️ ভেরিফাইড গেট নেই — কিন্তু ইউজার অ্যাড দেখে ফেলেছিল (গেট ফ্লো থেকে এসেছে) আর
                           সার্ভারে অন্তত ১টা ভেরিফাইড গেট আছে (have > 0) → শুরু থেকে ফিরে যায় না!
                           যতগুলো ভেরিফাই হয়েছে সেটাই গোনা হবে — বাকি ধাপের "বিজ্ঞাপন খুলুন" বাটন
                           ফিরে আসবে (আগের ফ্লোর ধাপে-ধাপে সিস্টেম); বাকি ধাপ শেষ হলেই ফাইল।
                           have == 0 হলে সাধারণ অ্যাড-মোডাল (ইউজার এখনো কোনো অ্যাড দেখেনি — দেখানোই ঠিক)। */
                        hideSending(); closeModal('detailModal');
                        let haveN = (typeof data.have === 'number') ? data.have : 0;
                        let needN = (typeof data.need === 'number') ? data.need : adSettings.ad_count;
                        if (fromGate && haveN > 0) {
                            adRound = Math.max(0, haveN);  // ✅ যতগুলো ভেরিফাই হয়েছে সেটাই গোনা — ওভারহেড নেই
                            adSettings.ad_count = Math.max(1, needN);
                            gateOpening = false; adAutoTriggered = false; adBuzzDone = false; adStartTime = 0; adNativePhase = false;  // 🛡️ ধাপ-স্ক্রিনে ফেরা — নেটিভ ফেজ শেষ
                            if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                            updateAdProgress();  // 📺 বাকি ধাপ দেখাবে
                            let ab = document.getElementById('adClickBtn');
                            ab.innerText = 'বিজ্ঞাপন খুলুন (' + (adRound + 1) + '/' + adSettings.ad_count + ')';
                            ab.style.display = 'block';
                            document.getElementById('adModal').style.display = 'flex';
                        } else {
                            resetAdModal();
                            document.getElementById('adModal').style.display = 'flex';
                        }
                    } else { hideSending(); tg.showAlert("⚠️ Failed!"); }
                } catch(e) {
                    /* 🔧 নেটওয়ার্ক-ফেল → অ্যাড-গেট মোডালই দেখাও, ইউজার যেন আটকে না থাকে */
                    hideSending();
                    resetAdModal(); try { document.getElementById('adModal').style.display = 'flex'; } catch(e2) {}
                }
            }
            async function loadFavorites() { const list = document.getElementById('movieListFav'); list.innerHTML = '<div class="skeleton"></div>'; try { const res = await fetch('/api/favs/' + uid); const data = await res.json(); userFavs = data.map(function(m) { return m._id; }); currentViewMovies = data; list.innerHTML = data.length > 0 ? data.map(function(m, index) { return createMovieCard(m, index, 'fav'); }).join('') : '<p style="text-align:center; color:#64748b; padding:30px;">কোনো ফেভারিট নেই!</p>'; } catch(e) {} }
            async function toggleFav(title, btnEl) { try { const res = await fetch('/api/fav/toggle', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({uid: uid, title: title, initData: INIT_DATA})}); const data = await res.json(); if(data.isFav) { btnEl.classList.add('active'); userFavs.push(title); } else { btnEl.classList.remove('active'); userFavs = userFavs.filter(function(t) { return t !== title; }); } } catch(e) {} }
            async function loadSurprise() { try { const res = await fetch('/api/random'); const data = await res.json(); if(data.movie) { currentViewMovies = [data.movie]; openDetail(0); } else { tg.showAlert("⚠️ ডাটাবেসে কোনো মুভি নেই!"); } } catch(e) {} }
            document.getElementById('searchInput').addEventListener('focus', function() { document.querySelector('.nav-item:nth-child(2)').click(); setTimeout(function() { document.getElementById('searchInputMain').focus(); }, 100); });
            function openSuccessOffer() { let link = pickAdLink(); if(!link) return; logAdClick('success_offer', link); tg.openLink(link); }
            function renderSponsorBtns() {
                const box = document.getElementById('sponsorBtns');
                if(!box || !SPONSOR_BTNS.length) return;
                box.innerHTML = SPONSOR_BTNS.map(function(b, i) {
                    return `<button class="profile-action-btn" style="background: linear-gradient(45deg, #d97706, #b45309);" onclick="openSponsorBtn(${i})">🔥 ${b.label}</button>`;
                }).join('');
            }
            function openSponsorBtn(i) { let b = SPONSOR_BTNS[i]; if(!b) return; logAdClick('profile_btn', b.url); tg.openLink(b.url); }
            function sponsoredCardHtml() {
                let link = (ADULT_DIRECT_LINKS && ADULT_DIRECT_LINKS.length) ? ADULT_DIRECT_LINKS[Math.floor(Math.random() * ADULT_DIRECT_LINKS.length)] : null;
                if(!link) return '';
                const enc = encodeURIComponent(link).replace(/'/g, '%27');
                return `<div class="movie-card" onclick="openSponsored('${enc}')">
                    <div style="position:relative; flex-shrink:0;">
                        <div style="width:100%; aspect-ratio:16/9; background:linear-gradient(45deg,#1e293b,#0f172a); display:flex; flex-direction:column; align-items:center; justify-content:center; gap:6px;">
                            <span style="font-size:26px;">🔥</span>
                            <span style="font-weight:800; font-size:14px; color:#fbbf24;">স্পনসর অফার</span>
                            <span style="font-size:11px; color:#94a3b8;">বিজ্ঞাপন — এখনই চেক করুন</span>
                        </div>
                    </div>
                    <div class="movie-info">
                        <div class="movie-title" style="color:#fbbf24;">🔥 Sponsored</div>
                    </div>
                </div>`;
            }
            function openSponsored(enc) { let url = decodeURIComponent(enc); logAdClick('native_list', url); tg.openLink(url); }
            const successOfferBtn = document.getElementById('successOfferBtn');
            if(successOfferBtn && !(ADULT_DIRECT_LINKS && ADULT_DIRECT_LINKS.length)) successOfferBtn.style.display = 'none';
            renderSponsorBtns();
            // (Gopon Ghor-স্টাইল ড্র্যাগযোগ্য ফ্লোটিং মেনু বাদ — মালিকের নির্দেশ; কর্নারের ছোট বাটনগুলো স্থির <a> লিঙ্ক, আলাদা JS লাগে না)
            fetchUserInfo(); loadHomeMovies(1); loadFavorites(); loadTrending();
            // 🎬 সিরিজ পেজিনেশন + গেট সেটিংস (অ্যাডমিন প্যানেল/কমান্ড থেকে সেট করলেই সব ইউজারের কাছে চলে আসে)
            (async function() { try { const res = await fetch('/api/settings/public'); const s = await res.json(); if (s && s.ok) { adSettings.series_per_page = Math.max(1, s.series_per_page || 10); if (s.ad_wait) adSettings.ad_wait = s.ad_wait; if (s.ad_count) adSettings.ad_count = s.ad_count; } } catch(e) {} })();
            recoverPendingGate();  // 🔧 রিলোড-রিকভারি: চলমান গেট থাকলে অটো-ভেরিফাই করে ফাইল ডেলিভারি
            recoverWatchGate();    // 🔧 রিলোড-রিকভারি: চলমান Watch-গেট থাকলে অটো-ভেরিফাই করে মুভির পেজ
            // শেয়ার ডিপ-লিংক সাপোর্ট: ?startapp=<movieId> দিয়ে অ্যাপ খুললে সরাসরি ওই মুভির ডাউনলোড পেজ
            try {
                let startPayload = tg.initDataUnsafe && tg.initDataUnsafe.start_param ? String(tg.initDataUnsafe.start_param).trim() : '';
                if(startPayload && /^[0-9a-fA-F]{24}$/.test(startPayload)) { setTimeout(function(){ openDetailById(startPayload, true); }, 900); }  // 🎬 ডিপ-লিংক = Watch-গেটসহ (ব্রডকাস্ট/শেয়ার)
            } catch(e) {}
        </script>
    </body></html>'''
    
    html_code = html_code.replace("__ADL_JSON__", adl_json)
    # 🔒 সিকিউরিটি: আগে এখানে __BOT_TOKEN__-এ আসল বট-টোকেন পাবলিক HTML-এ বসে যেত
    # (যেকোনো ইউজার DevTools খুললেই টোকেন চুরি করতে পারত) — ক্লায়েন্ট-JS-এ টোকেনের কোনো ব্যবহারই নেই, তাই বাদ।
    html_code = html_code.replace("__AD_COUNT__", str(max(int(ad_count), 0)))
    html_code = html_code.replace("__AD_WAIT__", str(ad_wait))
    html_code = html_code.replace("__SPONSOR_JSON__", json.dumps(sponsor_buttons))
    html_code = html_code.replace("__BANNER_HOME__", banner_home)
    # 🧠 CPM: বাকি ৪টা ব্যানার জোন (detail/detail_bottom/success/profile) স্ট্যাটিক স্ক্রিপ্ট হিসেবে বসানো হতো —
    # পেজ খুললেই লুকানো মোডালে লোড হয়ে মৃত ইম্প্রেশন জমত। এখন কোডগুলো JSON আকারে JS-এ যায় (LAZY_BANNERS),
    # মোডাল/সেকশন খোলার মুহূর্তে mountBannerSlot() iframe বানিয়ে বসায়। '</' এস্কেপ না করলে কোডের ভেতরের
    # </script> ট্যাগ বাইরের <script> ব্লক তাড়াতাড়ি বন্ধ করে দিত।
    lazy_banners = {"bannerDetail": banner_detail, "bannerDetailBottom": banner_detail_bottom, "bannerSuccess": banner_success, "bannerProfile": banner_profile}
    html_code = html_code.replace("__LAZY_BANNERS_JSON__", json.dumps(lazy_banners).replace('</', '<\\/'))
    # 📺 নেটিভ অ্যাড-নেটওয়ার্ক ইন্টিগ্রেশন: শুধু চালুগুলোই পেজে যায় (অ্যাপ খুলতেই নেটিভ মাউন্ট); '</' এস্কেপ না করলে
    # স্ক্রিপ্টের ভিতরের </script> ট্যাগ বাইরের <script> ব্লক তাড়াতাড়ি বন্ধ করে দিত — ব্যানারের সেম কায়দা
    _script_ads = [a for a in await script_ads_get() if a.get("on", True)]
    html_code = html_code.replace("__SCRIPT_ADS_JSON__", json.dumps(_script_ads).replace('</', '<\\/'))
    # 🎯 প্যানেলের TADS Placement ID মিনি-অ্যাপে পাঠানো হলো — data-widget-ছাড়া TAds-স্ক্রিপ্টেও অ্যাড ট্রিগার হবে
    _tads_tp = str(await tads_placement_get() or "").strip()
    html_code = html_code.replace("__TADS_PLACEMENT_JSON__", json.dumps(_tads_tp))
    # 🧠 TADS/Monetag-এর অফিসিয়াল নিয়ম: widget.js "<head>-এ, অ্যাপের স্ক্রিপ্টের আগে" বসতে হবে —
    # body-তে JS দিয়ে বসালে TADS-এর signed-open যাচাই হয় না (Verified: 0 of 50 ঘিরে থাকে)।
    # তাই চালু স্ক্রিপ্টগুলোর কোড সরাসরি head-এ বসানো হয় (উপরের placeholder); ক্লায়েন্ট JS শুধু
    # data-sdk নাম স্ক্যান করে — DOM-এ দ্বিতীয়বার বসায় না (ডাবল-লোড/ডাবল-ইম্প্রেশন বন্ধ)।
    # 🛠 ফিক্স ("একটাও অ্যাড চলতেছে না" — ২য় কারণ): Placement ID বসানো থাকলে widget.js কোনো অবস্থাতেই
    #    বাদ যাবে না — পেস্ট-করা স্ক্রিপ্ট না থাকলে/Monetag-স্ক্রিপ্ট বাদ দিলেও (মালিক: "মনিটেক উঠাই ফেলব,
    #    শুধু TAds চালাব") movieboxx-বটের মতো ক্যানোনিকাল লোডারটাই head-এ বসবে; নইলে window.tads-ই
    #    তৈরি হতো না → tads_sdk_missing → রাউন্ড খালি-খালি পাস। পেস্ট-করা কোডে tads.me থাকলে সেটাই যথেষ্ট।
    _head_codes = [str(a.get("code") or "").strip() for a in _script_ads if str(a.get("code") or "").strip()]
    _tads_loader = ""
    if _tads_tp and all("tads.me" not in c.lower() for c in _head_codes):
        _tads_loader = '<script src="https://w.tads.me/widget.js" data-app="app_8L5Kxa883uwzxQfK"></script>'
    _script_ads_head = "\n".join([_tads_loader] + _head_codes if _tads_loader else _head_codes)
    html_code = html_code.replace("__SCRIPT_ADS_HEAD__", _script_ads_head)
    html_code = html_code.replace("__BOT_USER__", BOT_USER)
    # 🔧 ফিক্স (মালিকের কমপ্লেইন — "মনিটর অফ করেছি তাও চলে"): আগে max-age=600 ছিল — ইউজারের ব্রাউজার/
    #    টেলিগ্রাম-ওয়েবভিউ ১০ মিনিট পর্যন্ত পুরনো HTML (অফ-করা Monetag স্ক্রিপ্টসহ) ক্যাশ থেকে চালাত, তাই
    #    প্যানেলের টগল সেভ হয়েও অ্যাপে কাজ দেখাত না। এখন no-cache — প্রতিবার রিভ্যালিডেট; ETag থাকায়
    #    কনটেন্ট না বদলালে ফাঁকা ৩০৪ (~০.৩KB) — টগল/কনফিগ বদলালেই পরের অ্যাপ-ওপেনে নতুন পেজ।
    etag = '"' + hashlib.sha256(html_code.encode("utf-8")).hexdigest()[:32] + '"'
    _cc = "no-cache"
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": _cc})
    return HTMLResponse(html_code, headers={"ETag": etag, "Cache-Control": _cc})

# ==========================================
# 10. Main Web App APIs
# ==========================================
@app.get("/api/user/{uid}")
async def get_user_info(uid: int):
    user = await db.users.find_one({"user_id": uid})
    if not user:
        # ইউজার না থাকলে ডিফল্ট রিটার্ন (exists=False মানে এই ইউজার এখনো বটে START দায়নি)
        return {"vip": False, "is_admin": False, "exists": False}
    
    # ভিআইপি চেক
    is_vip = user.get("vip_until", datetime.datetime.min) > datetime.datetime.utcnow()
    
    # অ্যাডমিন চেক (Owner ID এর সাথে মিলিয়ে)
    is_admin = (uid == OWNER_ID)
    
    return {
        "vip": is_vip,
        "is_admin": is_admin
    }

# ✅ Pagination API Updated
@app.get("/api/list")
async def list_movies(page: int = 1, q: str = "", uid: int = 0, cat: str = "Home"):
    if uid in banned_cache: return {"movies": [], "total_pages": 0}
    limit = 20
    unlocked_map = {}  # 🔒 movie_id → unlocked_at (আনলক-উইন্ডো অনুযায়ী বাকি-সময় হিসাবের জন্য)
    if uid != 0:
        uw_h = await unlock_window_hours()
        time_limit = datetime.datetime.utcnow() - datetime.timedelta(hours=uw_h)
        async for u in db.user_unlocks.find({"user_id": uid, "unlocked_at": {"$gt": time_limit}}):
            unlocked_map[u["movie_id"]] = u["unlocked_at"]
    match_stage = {}
    if q: match_stage["title"] = {"$regex": q, "$options": "i"}
    if cat and cat != "Home": match_stage["categories"] = {"$in": [cat]}
    
    total_unique_titles = len(await db.movies.distinct("title", match_stage))
    total_pages = math.ceil(total_unique_titles / limit)
    
    pipeline = [
        {"$match": match_stage}, 
        {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}, 
        {"$sort": {"created_at": -1}}, {"$skip": (page - 1) * limit}, {"$limit": limit},
        {"$addFields": {"title": "$_id"}}  # <--- এই লাইনটি যোগ করা হয়েছে
    ]
    movies = await db.movies.aggregate(pipeline).to_list(limit)
    # ❤️ লাইক চিপ (Gopon Ghor-স্টাইল): এই পেজের টাইটেলগুলোর লাইক একবারেই আনা — কার্ডের পোস্টারেই দেখাবে
    # 👁 ভিউ = রিয়েল ভিউ: পাইপলাইনেই টাইটেলের সব পার্টের clicks যোগ হয়ে আসে ($sum clicks) — ওইটাই দেখানো হয়
    _page_titles = [m["_id"] for m in movies]
    _likes_map = {}
    try:
        async for _ld in db.movie_likes.find({"key": {"$in": _page_titles}}):
            _likes_map[_ld["key"]] = len(_ld.get("users", []) or [])
    except Exception: pass
    for m in movies:
        m["is_adult"] = "Adult Content" in m.get("categories", [])
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট (EP 1,2,...10) — শুধু দেখানোর ক্রম
        m["likes"] = _likes_map.get(m["_id"], 0)   # ❤️ কার্ড-চিপ
        m["views"] = int(m.get("clicks", 0) or 0)  # 👁 রিয়েল ভিউ (আগে অ্যাডমিন-ব্যাজে ছিল, এখন সবার জন্য নিচে)
        # নিচের লাইনে movie_id কনভার্সন করা হয়েছে, এটি ঠিক আছে কিন্তু চেক করে দেখুন
        for f in m["files"]:
            # ফাইল আনলক চেক (🔒 আনলক-উইন্ডো শেষ হলে আবার লক + বাকি-সেকেন্ড পাঠানো হয় — কাউন্টডাউন টাইমারের জন্য)
            _left = await unlock_left_seconds(unlocked_map[f["id"]]) if f["id"] in unlocked_map else 0
            f["is_unlocked"] = _left > 0
            if _left > 0: f["unlock_left"] = _left
    await attach_series_tags(movies)  # 🏷️ NEW/END ট্যাগ রেসপন্সেই এমবেড (অতিরিক্ত রিকোয়েস্ট নেই — ব্যান্ডউইথ-জিরো অক্ষত)
    return {"movies": movies, "total_pages": total_pages}

@app.get("/api/random")
async def get_random_movie():
    try:
        # ডাটাবেস থেকে র‍্যান্ডমলি ১টি মুভি আনা
        movie = await db.movies.aggregate([{"$sample": {"size": 1}}]).to_list(1)
        if movie:
            m = movie[0]
            m["_id"] = str(m["_id"]) # ObjectId কে স্ট্রিং-এ কনভার্ট করা
            return {"movie": m}
        return {"movie": None}
    except Exception as e:
        return {"movie": None}

@app.get("/api/movie/{movie_id}")
async def get_movie_by_id(movie_id: str, uid: int = 0):
    # শেয়ার ডিপ-লিংকের জন্য: এক ফাইলের id দিলে পুরো মুভি (একই টাইটেলের সব পার্টসহ) ফেরত দেয়
    try:
        mv = await db.movies.find_one({"_id": ObjectId(movie_id)})
    except Exception:
        return {"ok": False}
    if not mv: return {"ok": False}
    unlocked_map = {}  # 🔒 movie_id → unlocked_at (আনলক-উইন্ডো অনুযায়ী বাকি-সময়)
    if uid != 0:
        uw_h = await unlock_window_hours()
        time_limit = datetime.datetime.utcnow() - datetime.timedelta(hours=uw_h)
        async for u in db.user_unlocks.find({"user_id": uid, "unlocked_at": {"$gt": time_limit}}):
            unlocked_map[u["movie_id"]] = u["unlocked_at"]
    parts = await db.movies.find({"title": mv.get("title")}).sort("created_at", 1).to_list(50)
    files = []
    for p in parts:
        pid = str(p["_id"])
        _left = await unlock_left_seconds(unlocked_map[pid]) if pid in unlocked_map else 0
        _f = {"id": pid, "quality": p.get("quality", "Main"), "is_unlocked": _left > 0}
        if _left > 0: _f["unlock_left"] = _left  # ⏳ কাউন্টডাউন টাইমারের বাকি-সেকেন্ড
        files.append(_f)
    # ❤️ 👁 ডিটেইলস চিপ (Gopon Ghor-স্টাইল): এই মুভির লাইক + রিয়েল ভিউ (সব পার্টের clicks যোগ)
    _ttl = mv.get("title")
    try:
        _ld = await db.movie_likes.find_one({"key": _ttl})
        movie_out_likes = len((_ld or {}).get("users", []) or [])
    except Exception:
        movie_out_likes = 0
    movie_out_views = sum(int(p.get("clicks", 0) or 0) for p in parts)  # 👁 রিয়েল ভিউ (clicks যোগ)
    files = sort_series_files(files)  # 🎬 এপিসোড ন্যাচারাল সর্ট (ডিপ-লিংকেও ঠিক ক্রম)
    movie_out = {"_id": str(mv["_id"]), "title": mv.get("title"), "photo_id": mv.get("photo_id"), "year": mv.get("year"), "categories": mv.get("categories", []), "files": files, "is_adult": "Adult Content" in mv.get("categories", []), "likes": movie_out_likes, "views": movie_out_views}
    await attach_series_tags([movie_out])  # 🏷️ NEW/END ট্যাগ এমবেড
    if not files:
        movie_out["quality"] = mv.get("quality", "Full Movie")
    return {"ok": True, "movie": movie_out}

# ==========================================
# 🗳️ রেটিং পোল APIs (Movie Box-এর সেম সিস্টেম — Must Watch / Good / Average)
# Worst অপশনটি পুরোপুরি বাদ (মালিকের নির্দেশে)। নিয়ম: এক ইউজার এক ভোট — ভোট বদলাতে
# পারবে (আগেরটা সরে নতুনটা বসে), কিন্তু উঠাতে পারবে না (কোনো unvote/ডিলিট API-ই নেই)।
# সব কী মুভির টাইটেল দিয়ে — একই মুভির সব পার্ট/কোয়ালিটি একই পোল শেয়ার করে।
# (এই বটের নিজের vb_votes কালেকশন — অন্য বটের ভোটের সাথে কখনো মিশবে না)
# ==========================================
async def movie_title_by_id(movie_id: str):
    """ফাইল-আইডি থেকে টাইটেল — পোল সব পার্টে শেয়ার হয় (টাইটেল-কী)"""
    try:
        doc = await db.movies.find_one({"_id": ObjectId(movie_id)}, {"title": 1})
        return doc["title"] if doc else None
    except Exception:
        return None

VOTE_OPTIONS = {"must": "Must Watch", "good": "Good", "avg": "Average"}

def _poll_percent(counts):
    """দর্শক-পরামর্শ পার্সেন্ট = (Must Watch + Good) ÷ মোট ভোট × ১০০"""
    total = sum(counts.values())
    if not total: return 0
    return int(round((counts.get("must", 0) + counts.get("good", 0)) * 100 / total))

async def poll_snapshot(title: str, uid: int = 0):
    """পোলের হিসাব — কাউন্ট সবসময় vb_votes থেকে লাইভ অ্যাগ্রিগেট (ভোট বদলালেও সবসময় সঠিক থাকে)"""
    counts = {k: 0 for k in VOTE_OPTIONS}
    async for row in db.vb_votes.aggregate([{"$match": {"title": title}}, {"$group": {"_id": "$option", "n": {"$sum": 1}}}]):
        if row["_id"] in counts: counts[row["_id"]] = row["n"]
    my = None
    if uid:
        doc = await db.vb_votes.find_one({"title": title, "uid": uid}, {"option": 1})
        my = doc.get("option") if doc else None
    return {"counts": counts, "total": sum(counts.values()), "percent": _poll_percent(counts), "user_vote": my}

class VoteModel(BaseModel):
    movie_id: str; option: str; initData: str

@app.post("/api/web/poll/vote")
async def web_poll_vote(d: VoteModel):
    """🗳 ভোট দেওয়া/বদলানো — ভুয়া uid স্প্যাম আটকাতে initData ভেরিফাই করা হয়।
    ইউজার আগে ভোট দিয়ে থাকলে $set দিয়ে নতুন অপশনে বদলে যাবে — উঠানোর (মুছে ফেলার) কোনো পথ নেই।"""
    wuid, wname = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    if d.option not in VOTE_OPTIONS: return {"ok": False}
    title = await movie_title_by_id(d.movie_id)
    if not title: return {"ok": False}
    now = datetime.datetime.utcnow()
    await db.vb_votes.update_one(
        {"title": title, "uid": wuid},
        {"$set": {"option": d.option, "name": wname, "updated_at": now}, "$setOnInsert": {"created_at": now}},
        upsert=True)
    snap = await poll_snapshot(title, wuid)
    return {"ok": True, **snap}

@app.get("/api/web/poll/{movie_id}")
async def web_poll(movie_id: str, uid: int = 0):
    title = await movie_title_by_id(movie_id)
    if not title: return {"ok": True, "counts": {}, "total": 0, "percent": 0, "user_vote": None}
    return {"ok": True, **(await poll_snapshot(title, uid))}

# ✅ UptimeRobot ও সেলফ-পিংয়ের Health Check Route
@app.get("/ping")
async def ping():
    return {"status": "ok"}

# ✅ অ্যান্টি-স্লিপ: প্রতি ১৪ মিনিটে নিজেকে পিং (Render ফ্রি ১৫ মিনিটে ঘুমায় — এতে বট ২৪ ঘণ্টা জাগ্রত থাকে)
# খরচ: প্রতি পিং ~০.৩KB → মাসে ১০KB-এরও কম — ব্যান্ডউইথে কোনো চাপ নেই।
async def self_pinger():
    while True:
        try:
            base = os.getenv("RENDER_EXTERNAL_URL") or APP_URL or ""
            if base:
                async with aiohttp.ClientSession() as session:
                    async with session.get(base.rstrip("/") + "/ping") as resp:
                        print(f"Self-ping successful: {resp.status}")
        except Exception as e:
            print(f"Self-ping failed: {e}")
        await asyncio.sleep(14 * 60)

# 💰 ব্যান্ডউইথ-সেভ পোস্টার-এন্ডপয়েন্ট (Movie Box-এর সিস্টেমের মতো):
# 🔒 সিকিউরিটি ফিক্স: আগে টেলিগ্রাম CDN-এ রিডাইরেক্ট করত — রিডাইরেক্ট URL-এ বট-টোকেন খোলা যেত!
# এখন: একবার ডাউনলোড → ছোট থাম্বনেইল (max 480px JPEG) → ডিস্ক-ক্যাশ → ব্রাউজারে ৩০ দিনের ক্যাশ।
# একই পোস্টারের বাইট বারবার সার্ভার থেকে যায় না — ব্যান্ডউইথ প্রায়-জিরো।
_PLACEHOLDER_POSTER_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="220" height="330"><rect width="100%" height="100%" fill="#1e293b"/><text x="50%" y="50%" fill="#64748b" font-family="sans-serif" font-size="16" text-anchor="middle">BD Viral</text></svg>'

def _svg_response(svg: str) -> Response:
    # 💰 প্লেসহোল্ডারেও ২৪-ঘণ্টার ব্রাউজার-ক্যাশ — বারবার রিকোয়েস্টই হবে না
    return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

# ==========================================
# 💰💰 ব্যান্ডউইথ-জিরো পোস্টার সিস্টেম (Movie Box-এর সেম সিস্টেম — মালিকের নির্দেশ)
# আগে: পোস্টার Pillow দিয়ে রিসাইজ হয়ে রেন্ডার সার্ভার দিয়েই স্ট্রিম হতো — প্রতিটি পোস্টারের
# বাইট রেন্ডারের ব্যান্ডউইথ খেয়ে ফেলত (মাসে GB-গুলো)।
# এখন: রেন্ডার থেকে যায় শুধু ~৩০০ বাইটের একটা 302 রিডাইরেক্ট — ছবির বাইট ব্রাউজার
# সরাসরি টেলিগ্রামের নিজের সার্ভার (api.telegram.org) থেকে নেয়। রেন্ডারের ব্যান্ডউইথ = জিরো।
# ==========================================
@app.get("/api/image/{photo_id}")
async def get_image(photo_id: str, r: int = 0):
    # r=1 → ক্যাশ-রিফ্রেশ: JS onerror রিট্রাই করলে নতুন getFile হয় (টেলিগ্রাম লিংক সাধারণত
    # অনেকদিন বাঁচে; ১ ঘণ্টার গ্যারান্টির পরেও মরলে এই রিট্রাই-ই যত্ন নেয়)
    try:
        if not photo_id or photo_id in ("null", "undefined", "None", "none"):
            return _svg_response(_PLACEHOLDER_POSTER_SVG)
        now = datetime.datetime.utcnow()
        cache = await db.file_cache.find_one({"photo_id": photo_id})
        if r == 1 or not cache or cache.get("expires_at", now) <= now:
            file_info = await bot.get_file(photo_id)
            file_path = file_info.file_path
            if not file_path:
                return _svg_response(_PLACEHOLDER_POSTER_SVG)
            await db.file_cache.update_one(
                {"photo_id": photo_id},
                {"$set": {"file_path": file_path, "expires_at": now + datetime.timedelta(hours=1)}},
                upsert=True,
            )
        else:
            file_path = cache["file_path"]
        # ছবি নয় (ভিডিও/ডকুমেন্ট/অডিও থাম্বনেইল) → প্লেসহোল্ডার; টোকেন-URL কোথাও যায় না
        prefix = (file_path or "").split("/", 1)[0].lower()
        if prefix in ("videos", "documents", "audios", "animations", "stickers", "video_notes"):
            return _svg_response(_PLACEHOLDER_POSTER_SVG)
        # 💰 ম্যাজিক লাইন: ছবির বাইট রেন্ডার দিয়ে যায় না — ব্রাউজার নিজেই টেলিগ্রাম CDN থেকে নেয়।
        # 302 (স্থায়ী নয়) + ৬ ঘণ্টার ব্রাউজার-ক্যাশ → একই পোস্টারের রিকোয়েস্ট দিনে ৪-এর মতো।
        # টেলিগ্রাম লিংক মরে গেলে (বিরল) JS onerror নিজেই ?r=1 দিয়ে ফ্রেশ লিংক নেয়।
        return RedirectResponse(
            f"https://api.telegram.org/file/bot{TOKEN}/{file_path}",
            status_code=302,
            headers={"Cache-Control": "public, max-age=21600"},
        )
    except Exception:
        return _svg_response(_PLACEHOLDER_POSTER_SVG)

@app.get("/api/poster.svg")
async def poster_fallback_svg():
    # JS ইমেজ-ফেইল ফলব্যাক — ইনলাইন SVG স্ট্রিং, প্রায় জিরো ব্যান্ডউইথ
    return _svg_response(_PLACEHOLDER_POSTER_SVG)

# ✅ Rate Limiter / Queue System added to prevent Telegram Ban
send_semaphore = asyncio.Semaphore(20)

class SendRequestModel(BaseModel):
    userId: int; movieId: str; initData: str

@app.post("/api/send")
async def send_file(d: SendRequestModel):
    if d.userId == 0 or d.userId in banned_cache or not validate_tg_data(d.initData): return {"ok": False}
    # 🛡️ আইডি-ম্যাচ: initData-র আসল ইউজার আইডি আর পাঠানো userId আলাদা হলে রিজেক্ট
    # (আগে initData শুধু লগইন প্রমাণ হতো — এখন uid মিলতে হবে, ভুয়া/ধার-করা আইডি চলবে না)
    real_uid, _ = tg_user_from_init(d.initData)
    if not real_uid or real_uid != d.userId: return {"ok": False, "gate_required": True}

    async with send_semaphore:
        try:
            m = await db.movies.find_one({"_id": ObjectId(d.movieId)})
            if not m:
                return {"ok": False, "msg": "Movie not found"}

            now = datetime.datetime.utcnow()
            user_data = await db.users.find_one({"user_id": d.userId})
            is_vip = user_data and user_data.get("vip_until", now) > now

            # 🛡️ সার্ভার-সাইড গেট-প্রহরী (Movie Box BD-এর সেম সিস্টেম): ভেরিফাইড অ্যাড-গেট না থাকলে ফাইল নয়
            # (PC/DevTools বাইপাস বন্ধ — গেট সার্ভারেই যাচাই হয়; TTL নেই, ভেরিফাই হলেই ১৫ মিনিটের মধ্যে ব্যবহারযোগ্য)
            gate_ok, have, need = await gate_check_and_consume(d.userId, d.movieId, bool(is_vip))
            if not gate_ok:
                # 🔒 আনলক-উইন্ডো বাইপাস (Gopon Ghor-এর ফ্লো): এই ফাইল এখনো আনলক-টাইমারের মধ্যে থাকলে
                # নতুন অ্যাড ছাড়াই আবার ডেলিভারি — টাইমার শেষ হলে আবার লক হবে, তখন আবার অ্যাড লাগবে
                try:
                    _uw = await unlock_window_hours()
                    _rec = await db.user_unlocks.find_one({"user_id": d.userId, "movie_id": d.movieId,
                                                           "unlocked_at": {"$gt": now - datetime.timedelta(hours=_uw)}})
                    if _rec:
                        gate_ok = True
                except Exception:
                    pass
            if not gate_ok:
                return {"ok": False, "gate_required": True, "have": have, "need": need}

            # 🔁 ডাবল-ট্যাপ ডুপ্লিকেট গার্ড: একই ইউজারের একই মুভি মাত্র ১৫ সেকেন্ডের মধ্যে আবার এলে
            # দ্বিতীয়বার ফাইল পাঠানো হয় না (ক্লায়েন্টকে ok রেসপন্স — ভিডিও একবারই চলে আসবে)
            if not is_vip:
                dup_unlock = await db.user_unlocks.find_one({"user_id": d.userId, "movie_id": d.movieId, "unlocked_at": {"$gte": now - datetime.timedelta(seconds=15)}})
                if dup_unlock:
                    return {"ok": True}
            protect_cfg = await db.settings.find_one({"id": "protect_content"})
            is_protected = protect_cfg.get("status", False) if protect_cfg else False
            time_cfg = await db.settings.find_one({"id": "del_time"})
            del_minutes = time_cfg['minutes'] if time_cfg else 60
            tg_cfg = await db.settings.find_one({"id": "tg_link"})
            tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"
            
            base_caption = f"🎥 <b>{m['title']} [{m.get('quality', '')}]</b>\n\n📥 Join: {tg_link}"
            if is_vip:
                caption = base_caption + "\n\n💎 VIP সুবিধা: এই ফাইলটি কখনো ডিলিট হবে না!"
            else:
                caption = base_caption + f"\n\n⏳ সতর্কতা: সিকিউরিটির জন্য এই ভিডিওটি {del_minutes} মিনিট পর অটোমেটিক ডিলিট হয়ে যাবে!"
            
            # 🔗 মালিকের নির্দেশ (Movie Box-এর সেম সিস্টেম): ফাইল পাঠানোর সময় সাথে শেয়ার-লিঙ্কও যাবে —
            # ইউজার বন্ধুদের শেয়ার করলে বন্ধুও সেইম মুভির পেজে চলে আসবে
            try:
                _share_url = f"https://t.me/{BOT_USER}?startapp={d.movieId}"
                _share_txt = "🎬 এই মুভিটা দেখুন! লিঙ্কে ক্লিক করলেই আমার মতো আপনিও এই মুভিটা দেখতে পারবেন 👇"
                caption += "\n\n📌 আপনার বন্ধুদেরকে এই লিঙ্কটা শেয়ার করলে সে-ও আপনার মতন এই মুভিটা দেখতে পারবে।"
                file_kb = types.InlineKeyboardMarkup(inline_keyboard=[[
                    types.InlineKeyboardButton(text="📤 বন্ধুদের সাথে শেয়ার করুন",
                        url="https://t.me/share/url?url=" + urllib.parse.quote_plus(_share_url) + "&text=" + urllib.parse.quote_plus(_share_txt))]])
            except Exception:
                file_kb = None
            sent_msg = None
            try:
                if m.get("file_type") == "video": 
                    sent_msg = await bot.send_video(d.userId, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, reply_markup=file_kb)
                else: 
                    sent_msg = await bot.send_document(d.userId, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, reply_markup=file_kb)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                if m.get("file_type") == "video": 
                    sent_msg = await bot.send_video(d.userId, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, reply_markup=file_kb)
                else: 
                    sent_msg = await bot.send_document(d.userId, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, reply_markup=file_kb)
            except TelegramForbiddenError:
                # 🆕 নতুন ইউজার: Telegram নিয়মে বট একবার START না দেওয়া ইউজারকে ফাইল পাঠাতে পারে না।
                # অ্যাড গেট ততক্ষণে পাস হয়ে গেছে (ইনকাম গোনা) — অ্যাপ এখন "বটে যান + START" মোডাল দেখাবে
                # (Movie Box-এর সেম সিস্টেম): START চাপতেই /start হ্যান্ডলার ফাইল সাইলেন্টলি পাঠিয়ে দেবে।
                return {"ok": False, "new_user": True, "bot_username": BOT_USER, "movie_id": d.movieId}
            
            if sent_msg:
                await db.movies.update_one({"_id": ObjectId(d.movieId)}, {"$inc": {"clicks": 1}})
                await db.user_unlocks.update_one({"user_id": d.userId, "movie_id": d.movieId}, {"$set": {"unlocked_at": now}}, upsert=True)
                if not is_vip:
                    delete_at = now + datetime.timedelta(minutes=del_minutes)
                    await db.auto_delete.insert_one({"chat_id": d.userId, "message_id": sent_msg.message_id, "delete_at": delete_at})
                    # 🧾 ডেলিভারি সফল → গেট খরচ (একবারের গেট = একবারের ফাইল — রিপ্লে বন্ধ)
                    await gate_consume(d.userId, d.movieId)
                return {"ok": True}
            return {"ok": False, "msg": "Failed to send"}
            
        except Exception as e:
            print(f"Send File Error: {e}")
            return {"ok": False, "msg": "Server error"}

# ==========================================
# Ad Click Tracking APIs (নতুন অ্যাড সিস্টেম)
# ==========================================
class AdClickModel(BaseModel):
    userId: int; slot: str; url: str; initData: str

@app.post("/api/ad/click")
async def ad_click(d: AdClickModel):
    # ওয়েব অ্যাপ থেকে প্রতিটি বিজ্ঞাপন ক্লিক সার্ভারে লগ হবে (স্ট্যাটস + গেট যাচাই)
    if not validate_tg_data(d.initData): return {"ok": False}
    try:
        await db.ad_clicks.insert_one({
            "user_id": d.userId,
            "slot": d.slot[:40],
            "url": d.url[:500],
            "clicked_at": datetime.datetime.utcnow()
        })
        return {"ok": True}
    except: return {"ok": False}

@app.get("/api/ad/go")
async def ad_go(u: str = "", slot: str = "bcast"):
    # ট্র্যাকেবল রিডাইরেক্ট: শুধু নিজের অ্যাড লিংকগুলোর জন্য (ওপেন রিডাইরেক্ট আটকাতে)
    adl_cfg = await db.settings.find_one({"id": "adult_direct_links"}); adls = adl_cfg.get("links", []) if adl_cfg else []
    if u not in adls:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        await db.ad_clicks.insert_one({"user_id": 0, "slot": slot[:40], "url": u[:500], "clicked_at": datetime.datetime.utcnow()})
    except: pass
    return RedirectResponse(url=u)

@app.get("/api/favs/{uid}")
async def get_favs(uid: int):
    user = await db.users.find_one({"user_id": uid})
    if not user: return []
    fav_titles = user.get("favorites", [])
    if not fav_titles: return []
    pipeline = [{"$match": {"title": {"$in": fav_titles}}}, {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}]
    movies = await db.movies.aggregate(pipeline).to_list(len(fav_titles))
    for m in movies:
        m["is_adult"] = "Adult Content" in m.get("categories", [])
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট (ফেভারিটেও ঠিক ক্রম)
        m["title"] = m["_id"]
    await attach_series_tags(movies)  # 🏷️ NEW/END ট্যাগ এমবেড
    return movies

class FavModel(BaseModel):
    uid: int; title: str; initData: str

@app.post("/api/fav/toggle")
async def toggle_fav(data: FavModel):
    if not validate_tg_data(data.initData): return {"isFav": False}
    user = await db.users.find_one({"user_id": data.uid})
    favs = user.get("favorites", []) if user else []
    if data.title in favs: await db.users.update_one({"user_id": data.uid}, {"$pull": {"favorites": data.title}}); return {"isFav": False}
    else: await db.users.update_one({"user_id": data.uid}, {"$push": {"favorites": data.title}}); return {"isFav": True}

class PaymentModel(BaseModel):
    uid: int; method: str; trx_id: str; days: int; price: int; initData: str

@app.post("/api/payment/submit")
async def submit_payment(data: PaymentModel):
    if not validate_tg_data(data.initData): return {"ok": False}
    if await db.payments.find_one({"trx_id": data.trx_id}): return {"ok": False, "msg": "TrxID used!"}
    res = await db.payments.insert_one({"user_id": data.uid, "method": data.method, "trx_id": data.trx_id, "amount": data.price, "days": data.days, "status": "pending"})
    try:
        builder = InlineKeyboardBuilder()
        builder.button(text="✅ Approve", callback_data=f"trx_approve_{res.inserted_id}")
        builder.button(text="❌ Reject", callback_data=f"trx_reject_{res.inserted_id}")
        await bot.send_message(OWNER_ID, f"💰 <b>Payment!</b>\n👤 <code>{data.uid}</code>\n🏦 {data.method.upper()}\n🧾 <code>{data.trx_id}</code>\n💵 {data.price} BDT", parse_mode="HTML", reply_markup=builder.as_markup())
    except: pass
    return {"ok": True}

# ==========================================
# 11. Main Application Startup
# ==========================================
async def start():
    # 🛡️ বুট ক্র্যাশ-প্রুফ: ডাটাবেজ/কনফিগ লোডে কোনো ভুল হলেও বট মরবে না — লগে কারণ দেখাবে,
    # বট উঠে যাবে আর /start সহ সব কমান্ড কাজ করবে (আগে এই ধাপে এরর হলে পুরো বট বন্ধ হয়ে যেত)
    for _name, _coro in (("db-init", init_db()), ("admins", load_admins()), ("banned", load_banned_users())):
        try: await _coro
        except Exception as e: print(f"⚠️ Startup step '{_name}' failed — বট তবুও চলবে: {e}")
    port = int(os.getenv("PORT", 8000))
    config = uvicorn.Config(app, host="0.0.0.0", port=port, loop="asyncio")
    server = uvicorn.Server(config)
    asyncio.create_task(auto_delete_worker())

    # 🔄 পোলিং-সুপারভাইজার + 🛡️ S2 পোলিং-লিজ (Movie Box-এর সেম সিস্টেম):
    # নেটওয়ার্ক খারাপ/অন্য কোথাও টোকেন কনফ্লিক্ট হলেও বট নিজে থেকে ১০ সেকেন্ড পর আবার
    # polling চালু করে — তাই /start একদিনের জন্যও মরে থাকবে না।
    # 🛡️ ডিপ্লয়-ওভারল্যাপে দুই ইনস্ট্যান্স আপডেট ভাগাভাগি করে ফেলত → "মাঝে মাঝে উল্টাপাল্টা",
    # ডাবল-প্রম্পট, বাটন মৃত্যু, /start মৃত্যু। লিজ = যেকোনো মুহূর্তে ঠিক ১টি ইনস্ট্যান্সই পোল করবে।
    # 🛡️ drop_pending_updates শুধু প্রথম বুটে True — রিস্টার্টের পর পুরনো আপডেট-রিপ্লে হয়ে
    # "প্রম্পট দুইবার আসা" বাগ আটকায়; ফ্ল্যাপ-রিট্রাইতে False — ইউজারদের আসল মেসেজ হারাবে না।
    async def polling_supervisor():
        _first_boot = True
        while True:
            if not await _lease_try_acquire():
                # অন্য ইনস্ট্যান্স (সদ্য-বন্ধ হওয়া পুরনো ডিপ্লয়) এখনো লিজ ধরে আছে → অপেক্ষা
                await asyncio.sleep(10)
                continue
            stop_evt = asyncio.Event()
            refresher = asyncio.create_task(_lease_refresh_loop(stop_evt))
            try:
                await bot.delete_webhook(drop_pending_updates=_first_boot)
                print("✅ Polling চালু — /start সহ সব কমান্ড এখন কাজ করবে।")
                await dp.start_polling(bot, drop_pending_updates=_first_boot)
                break
            except Exception as e:
                print(f"⚠️ Polling বন্ধ হয়েছিল ({e}) → ১০ সেকেন্ড পর আবার চালু হচ্ছে...")
                _first_boot = False
                await asyncio.sleep(10)
            finally:
                stop_evt.set()
                refresher.cancel()
                await _lease_release()

    await asyncio.gather(server.serve(), polling_supervisor())

if __name__ == "__main__": 
    loop = asyncio.get_event_loop()
    loop.run_until_complete(start())
