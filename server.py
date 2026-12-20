import os
import re
import json
import base64
import asyncio
import hashlib
import time
import unicodedata
from contextlib import asynccontextmanager
from collections import OrderedDict
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ValidationError, field_validator
from google import genai
from google.genai import types
from google.genai import errors as genai_errors

# ใช้ HTTP connection pool ร่วมกันทุก request ลดต้นทุนการเปิด TCP/TLS connection ซ้ำ
HTTP_CLIENT: Optional[httpx.AsyncClient] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP_CLIENT
    HTTP_CLIENT = httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(25.0, connect=10.0),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
    )
    try:
        yield
    finally:
        await HTTP_CLIENT.aclose()
        HTTP_CLIENT = None


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
# ไล่ลองโมเดลตามลำดับ ถ้าตัวไหนใช้ไม่ได้ (404) จะข้ามไปตัวถัดไปเอง
# ตั้งบน Render ได้ 2 แบบ:
#   GEMINI_MODEL  = ชื่อเดียว  -> ลองตัวนี้ก่อน แล้วค่อยไล่ลิสต์ด้านล่าง
#   GEMINI_MODELS = ชื่อคั่นด้วยจุลภาค (เช่น gemini-3.5-flash,gemini-3.5-flash-lite) -> ลองตามลำดับนี้ก่อน
_env_models = [m.strip() for m in os.environ.get("GEMINI_MODELS", "").split(",") if m.strip()]
MODEL_CANDIDATES = [
    m
    for m in dict.fromkeys(
        [
            *_env_models,
            os.environ.get("GEMINI_MODEL"),
            # 3.7 คุณภาพคำแปลดีกว่า 3.5 จึงให้มาก่อน (ถ้าโควต้าเต็ม/ใช้ไม่ได้ จะไล่ลงไปตัวถัดไปเอง)
            # ตั้ง GEMINI_MODEL / GEMINI_MODELS บน Render เพื่อบังคับลำดับเองได้
            "gemini-3.7-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",  # เร็วและโควต้าแยก ใช้เป็นตัวสำรองสุดท้าย
        ]
    )
    if m
]
working_model: Optional[str] = None
# โมเดลที่โควต้าเต็มจะถูกพักไว้ชั่วคราว (ไม่ยิงซ้ำให้เสียเวลา): model -> (เวลาที่พักถึง, "daily"/"minute")
model_cooldown: dict = {}
DAILY_COOLDOWN_S = 1200   # โควต้ารายวัน: ลองใหม่ทุก ~20 นาที เผื่อรีเซ็ตแล้ว
MINUTE_COOLDOWN_S = 45    # โควต้าต่อนาที
# ไม่ให้เซิร์ฟเวอร์ล้มตั้งแต่ตอนเริ่มถ้าลืมตั้งค่า key (จะแจ้ง error ที่ชัดเจนตอนเรียกใช้แทน)
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# โฟลเดอร์เก็บความจำแยกตามเรื่อง
# โน้ตสไตล์ส่วนตัว (ตั้งเป็น Environment Variable บน Render) เช่น ชื่อตัวละคร/คำพูดเฉพาะตัวที่อยากให้ยึดตลอด
STYLE_NOTES = os.environ.get("STYLE_NOTES", "").strip()[:1500]

MEMORY_DIR = Path("memory")
MEMORY_DIR.mkdir(exist_ok=True)
memory_lock = asyncio.Lock()

# แคชผลแปลตามเนื้อรูป (อ่านซ้ำหรือรีเฟรชแล้วไม่ต้องเรียก Gemini อีก ประหยัดโควต้า)
RESULT_CACHE: "OrderedDict[str, str]" = OrderedDict()
RESULT_CACHE_MAX = 300

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
SUPPORTED_MIMES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}


# --- Schema ข้อมูลเข้า/ออก ---
class TranslateRequest(BaseModel):
    series_id: str
    image_url: str = ""
    image_b64: Optional[str] = None         # รูปที่เบราว์เซอร์โหลดมาให้เอง (แก้ปัญหาเว็บบล็อกเซิร์ฟเวอร์)
    image_mime: Optional[str] = None
    prev_image_url: Optional[str] = None    # รูปก่อนหน้า (ช่วยดูหน้าตัวละครใน Manhwa)
    prev_image_b64: Optional[str] = None
    prev_image_mime: Optional[str] = None
    referer: str = ""


def clean_thai_text(text: str) -> str:
    """เก็บกวาดคำแปลให้อ่านสะอาดตา: ตัดช่องว่าง/ขึ้นบรรทัด/สัญลักษณ์ markdown ที่โมเดลเผลอใส่มา
    และจัดวรรคตอนให้เป็นแบบที่คนไทยพิมพ์จริง (ไม่แตะเนื้อความ)"""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", t)       # อักขระล่องหน
    t = re.sub(r"(\*\*|__|`+)", "", t)                            # markdown ตัวหนา/โค้ด
    t = re.sub(r"\s*[\r\n]+\s*", " ", t)                          # ขึ้นบรรทัดเอง -> เว้นวรรค (ให้เบราว์เซอร์ตัดบรรทัดให้)
    t = re.sub(r"[ \t\u00a0\u3000]+", " ", t)
    t = re.sub(r"\s+([!?.,…～~ๆ])", r"\1", t)                      # ไม่เว้นวรรคหน้า ! ? ... ๆ
    t = re.sub(r"\.{4,}", "...", t)                                 # จุดไข่ปลายาวเกิน -> 3 จุด
    t = re.sub(r"…{3,}", "……", t)
    t = re.sub(r"([!?])\1{2,}", r"\1\1", t)                         # !!!! -> !!
    t = re.sub(r"ๆ{2,}", "ๆ", t)
    t = re.sub(r"([\u0e00-\u0e7f])\1{3,}", r"\1\1\1", t)         # ลากเสียงยาวเกิน (เช่น ววววว) -> สูงสุด 3 ตัว
    t = t.strip()
    # ตัดเครื่องหมายคำพูดที่ครอบทั้งประโยคโดยไม่จำเป็น
    for a, b in (('"', '"'), ("“", "”"), ("'", "'")):
        if len(t) > 2 and t[0] == a and t[-1] == b and a not in t[1:-1] and b not in t[1:-1]:
            t = t[1:-1].strip()
            break
    return t


class SpeechBubble(BaseModel):
    box_2d: list[float]     # [ymin, xmin, ymax, xmax] สเกล 0-1000
    speaker_desc: str       # เช่น "ชายผมดำ", "หญิงชุดนักเรียน", "กล่องบรรยาย"
    pronoun_style: str      # เช่น "ฉัน/นาย", "ข้า/เจ้า", "ผม/คุณ"
    thai_text: str          # คำแปลภาษาไทย

    @field_validator("thai_text")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        return clean_thai_text(v)


class PageTranslation(BaseModel):
    # ลำดับฟิลด์สำคัญ: ให้ bubbles มาก่อน โมเดลจะเขียนกรอบแรกออกมาเลย ไม่ต้องรอเขียนแนวเรื่อง/ศัพท์ก่อน
    bubbles: list[SpeechBubble]
    detected_genre: Optional[str] = None   # แนวเรื่อง เช่น "Murim", "Modern Action", "Fantasy"
    new_glossary: list[str] = []           # ตัวละคร/ศัพท์ใหม่ที่เจอในหน้านี้ (เขียนหลังบับเบิล)


# --- ฟังก์ชันจัดการความจำแยกเรื่อง ---
def get_memory_path(series_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", series_id)[:60] or "default"
    return MEMORY_DIR / f"{safe_id}.json"


def load_memory(series_id: str) -> dict:
    default = {"genre": "Unknown", "glossary": [], "recent_dialogues": []}
    path = get_memory_path(series_id)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return {**default, **data}
        except Exception:
            return default  # ไฟล์เสีย/อ่านไม่ได้ -> เริ่มใหม่ ไม่ให้ทั้งคำขอล้ม
    return default


def save_memory(series_id: str, data: dict):
    path = get_memory_path(series_id)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# --- ฟังก์ชันจัดการรูป ---
def sniff_mime(data: bytes, fallback: str = "image/jpeg") -> str:
    """ดูชนิดไฟล์จากเนื้อไฟล์จริง (บาง CDN ส่ง content-type เป็น octet-stream)"""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return fallback


async def fetch_image(http_client: httpx.AsyncClient, url: str, referer: str):
    origin = ""
    if referer:
        p = urlparse(referer)
        if p.scheme and p.netloc:
            origin = f"{p.scheme}://{p.netloc}/"
    # ลอง Referer แบบเบราว์เซอร์จริง (origin) ก่อน แล้วค่อยลองลิงก์เต็ม
    referers = [r for r in dict.fromkeys([origin, referer]) if r] or [""]

    last_status = None
    for ref in referers:
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if ref:
            headers["Referer"] = ref
        try:
            resp = await http_client.get(url, headers=headers)
        except httpx.HTTPError as e:
            raise HTTPException(status_code=502, detail=f"โหลดรูปไม่สำเร็จ ({type(e).__name__})")
        if resp.status_code == 200 and resp.content:
            declared = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            return resp.content, sniff_mime(resp.content, declared)
        last_status = resp.status_code

    raise HTTPException(
        status_code=400,
        detail=f"โหลดรูปจากเว็บต้นทางไม่สำเร็จ (HTTP {last_status}) เว็บอาจบล็อกเซิร์ฟเวอร์",
    )


async def get_image(http_client, url, b64, mime, referer, required):
    """ใช้รูปที่เบราว์เซอร์ส่งมาก่อน ถ้าไม่มีค่อยให้เซิร์ฟเวอร์โหลดเอง"""
    if b64:
        try:
            data = base64.b64decode(b64)
        except Exception:
            if required:
                raise HTTPException(status_code=400, detail="ข้อมูลรูป (base64) ไม่ถูกต้อง")
            return None
        return data, sniff_mime(data, mime or "image/jpeg")
    if url:
        try:
            return await fetch_image(http_client, url, referer)
        except HTTPException:
            if required:
                raise
            return None
    if required:
        raise HTTPException(status_code=400, detail="ไม่ได้ส่งรูปหลักมา")
    return None


def short_name(model: str) -> str:
    return model.replace("gemini-", "")


async def _call_with_fallback(invoke):
    """เรียก Gemini แบบ async (invoke(model, config) คือวิธีเรียกจริง ใช้ร่วมกันทั้งแบบปกติและสตรีม)
    - 404 (โมเดลใช้ไม่ได้) -> ข้ามไปรุ่นถัดไป
    - 429 (โควต้าเต็ม; นับแยกตามโมเดล) -> พักรุ่นนั้นไว้แล้วข้ามไปรุ่นถัดไป
    - 500/503 (Gemini ไม่ว่าง) -> ลองซ้ำครั้งเดียวแล้วข้ามไปรุ่นถัดไป
    """
    global working_model
    now = time.monotonic()
    ordered = ([working_model] if working_model else []) + [
        m for m in MODEL_CANDIDATES if m != working_model
    ]
    ready = [m for m in ordered if model_cooldown.get(m, (0, ""))[0] <= now]

    if not ready:
        # ทุกรุ่นกำลังพักเพราะโควต้าเต็ม -> ตอบทันที ไม่ต้องยิง Gemini ซ้ำ
        soonest = min(model_cooldown[m][0] for m in ordered)
        kinds = {model_cooldown[m][1] for m in ordered}
        kind = "รายวัน" if kinds == {"daily"} else "ต่อนาที"
        mins = max(1, int((soonest - now) // 60) + 1)
        raise HTTPException(status_code=429, detail=f"โควต้า Gemini {kind}เต็มทุกรุ่น ลองใหม่อีกประมาณ {mins} นาที")

    delays = [1.5]
    quota_models = []   # [(model, daily?)]
    overloaded_models = []
    last_msg = ""

    for model in ready:
        use_thinking = True
        for attempt in range(len(delays) + 1):
            try:
                cfg = dict(response_mime_type="application/json", response_schema=PageTranslation)
                if model.startswith("gemini-3"):
                    # ค่าเริ่มต้นของตระกูล 3 คือคิดระดับ medium ซึ่งช้า งานอ่านแล้วแปลใช้ low พอ
                    # (LOW รองรับทุกรุ่น; MINIMAL ใช้กับ 3.7/3.8 ไม่ได้)
                    if use_thinking:
                        cfg["thinking_config"] = types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)
                else:
                    cfg["temperature"] = 0.25
                result = await invoke(model, types.GenerateContentConfig(**cfg))
                working_model = model
                return result
            except genai_errors.APIError as e:
                code = getattr(e, "code", None)
                raw = str(e)
                last_msg = f"{short_name(model)}: {code} {getattr(e, 'message', raw)}"
                if code == 400 and use_thinking and "thinking" in raw.lower():
                    use_thinking = False  # รุ่นนี้ไม่รับ thinking_level -> ลองใหม่แบบไม่ตั้ง
                    continue
                if code == 404:
                    if model == working_model:
                        working_model = None
                    break
                if code == 429:
                    daily = "perday" in raw.lower().replace(" ", "").replace("_", "")
                    cool = DAILY_COOLDOWN_S if daily else MINUTE_COOLDOWN_S
                    model_cooldown[model] = (time.monotonic() + cool, "daily" if daily else "minute")
                    quota_models.append((model, daily))
                    break
                if code in (500, 503):
                    if attempt < len(delays):
                        await asyncio.sleep(delays[attempt])
                        continue
                    overloaded_models.append(model)
                    break
                # error อื่น (400/403 ฯลฯ) ลองซ้ำไม่ช่วย ส่ง 500 เพื่อไม่ให้ฝั่งเบราว์เซอร์ retry
                raise HTTPException(status_code=500, detail=f"Gemini error {last_msg}"[:300])

    def names(ms):
        return ", ".join(short_name(m) for m in ms)

    quota_txt = ""
    if quota_models:
        kind = "รายวัน" if all(d for _, d in quota_models) else "ต่อนาที"
        quota_txt = f"โควต้า{kind}เต็ม ({names([m for m, _ in quota_models])})"

    if overloaded_models:
        # ไม่ว่างชั่วคราว -> 503 เพื่อให้ฝั่งมือถือรอแล้วลองใหม่ (ต่างจากโควต้ารายวันที่รอไปก็ไม่หาย)
        parts = [quota_txt, f"{names(overloaded_models)} ไม่ว่างชั่วคราว"]
        raise HTTPException(status_code=503, detail=" / ".join(x for x in parts if x)[:300])
    if quota_models:
        raise HTTPException(status_code=429, detail=quota_txt[:300])
    raise HTTPException(
        status_code=500,
        detail=f"ไม่มีโมเดล Gemini ที่ใช้ได้ (ลอง {names(ready)}) ล่าสุด: {last_msg}"[:300],
    )


async def call_gemini(contents):
    async def invoke(model, config):
        return await client.aio.models.generate_content(model=model, contents=contents, config=config)

    return await _call_with_fallback(invoke)


async def call_gemini_stream(contents):
    """เปิดสตรีมและรอ chunk แรกเพื่อให้ error ช่วงต้น (404/429/503)
    ยังถูกจัดการ/สลับรุ่นได้ก่อนส่ง HTTP response กลับไปยังผู้ใช้
    คืน (ตัววนอ่าน chunk ที่เหลือ, chunk แรก, เวลาที่ได้รับ chunk แรก)"""

    async def invoke(model, config):
        stream = await client.aio.models.generate_content_stream(model=model, contents=contents, config=config)
        it = stream.__aiter__()
        try:
            first = await it.__anext__()
            first_chunk_at = time.perf_counter()
        except StopAsyncIteration:
            first = None
            first_chunk_at = None
        return it, first, first_chunk_at

    return await _call_with_fallback(invoke)


class BubbleStreamParser:
    """ดึงบับเบิลที่ 'ครบแล้ว' ออกจาก JSON ที่ Gemini ทยอยส่งมา (ทีละ chunk)
    มองหา array ของ "bubbles" แล้วนับปีกกาให้ครบทีละก้อน โดยไม่สนใจปีกกาที่อยู่ในสตริง"""

    def __init__(self):
        self.buf = ""
        self.scan = 0
        self.in_array = False
        self.finished = False
        self.depth = 0
        self.in_str = False
        self.esc = False
        self.start = None

    def feed(self, chunk: str) -> list:
        out = []
        if self.finished:
            return out
        self.buf += chunk
        if not self.in_array:
            k = self.buf.find('"bubbles"')
            if k < 0:
                return out
            a = self.buf.find("[", k)
            if a < 0:
                return out
            self.in_array = True
            self.scan = a + 1
        buf = self.buf
        i = self.scan
        n = len(buf)
        while i < n:
            ch = buf[i]
            if self.in_str:
                if self.esc:
                    self.esc = False
                elif ch == "\\":
                    self.esc = True
                elif ch == '"':
                    self.in_str = False
            elif ch == '"':
                self.in_str = True
            elif ch == "{":
                if self.depth == 0:
                    self.start = i
                self.depth += 1
            elif ch == "}":
                self.depth -= 1
                if self.depth == 0 and self.start is not None:
                    try:
                        out.append(json.loads(buf[self.start : i + 1]))
                    except Exception:
                        pass
                    self.start = None
            elif ch == "]" and self.depth == 0:
                self.finished = True
                i += 1
                break
            i += 1
        self.scan = i
        return out


@app.api_route("/", methods=["GET", "HEAD"])
async def health():
    # ใช้ปลุกเซิร์ฟเวอร์ Render ที่หลับอยู่ + เช็กว่าตั้งค่า key แล้วหรือยัง
    now = time.monotonic()
    cooling = {short_name(m): f"{kind} {int(until - now)}s" for m, (until, kind) in model_cooldown.items() if until > now}
    return {
        "status": "ok",
        "gemini_key_set": client is not None,
        "model": working_model,
        "candidates": MODEL_CANDIDATES,
        "cooling_down": cooling,
    }


async def prepare_translation(req: TranslateRequest) -> dict:
    """โหลดรูป + เช็กแคช + สร้าง prompt (ใช้ร่วมกันทั้ง /translate และ /translate_stream)"""
    t_start = time.perf_counter()
    if client is None:
        raise HTTPException(status_code=500, detail="เซิร์ฟเวอร์ยังไม่ได้ตั้งค่า GEMINI_API_KEY ใน Render")

    # 1. โหลดเฉพาะภาพหลักก่อน เพื่อให้ตรวจ Cache ได้ทันทีโดยไม่ต้องรอภาพก่อนหน้า
    # HTTP_CLIENT ถูกสร้างครั้งเดียวใน FastAPI lifespan และใช้ connection pool ร่วมกัน
    http_client = HTTP_CLIENT
    if http_client is None:
        raise HTTPException(status_code=503, detail="HTTP client ยังเริ่มทำงานไม่สมบูรณ์ กรุณาลองใหม่")

    main = await get_image(http_client, req.image_url, req.image_b64, req.image_mime, req.referer, True)
    img_bytes, mime_type = main
    if mime_type not in SUPPORTED_MIMES:
        raise HTTPException(status_code=415, detail=f"Gemini ไม่รองรับไฟล์รูปชนิด {mime_type}")

    # โหลด Memory ก่อนตรวจ Cache เพื่อไม่ใช้คำแปลเก่าที่สร้างจากบริบท/ศัพท์คนละชุด
    mem = load_memory(req.series_id)
    # Cache identity uses stable series/style context. Recent dialogue changes after
    # every successful page, so including it would invalidate the same page immediately.
    memory_fingerprint = json.dumps(
        {"style_notes": STYLE_NOTES},
        ensure_ascii=False,
        sort_keys=True,
    )
    # ระบุภาพก่อนหน้าด้วย URL หรือ hash ของ base64 โดยไม่ต้องดาวน์โหลดก่อนตรวจ Cache
    if req.prev_image_b64:
        prev_identity = hashlib.sha1(req.prev_image_b64.encode("utf-8")).hexdigest()
    else:
        prev_identity = req.prev_image_url or "no-prev-image"
    cache_payload = (
        b"manhwa-prompt-v4\0"
        + req.series_id.encode("utf-8", errors="replace")
        + b"\0" + img_bytes
        + b"\0" + prev_identity.encode("utf-8", errors="replace")
        + b"\0" + memory_fingerprint.encode("utf-8")
    )
    cache_key = hashlib.sha256(cache_payload).hexdigest()
    cached = RESULT_CACHE.get(cache_key)
    if cached:
        RESULT_CACHE.move_to_end(cache_key)
        return {"cached": PageTranslation.model_validate_json(cached), "cache_key": cache_key}

    # 2. โหลดภาพก่อนหน้าเฉพาะ Cache miss; ไม่จำเป็นต้องบล็อกการโหลดภาพหลัก
    prev = await get_image(
        http_client, req.prev_image_url, req.prev_image_b64, req.prev_image_mime, req.referer, False
    )
    t_img = time.perf_counter()
    prev_bytes, prev_mime = prev if prev else (None, None)
    if prev_mime and prev_mime not in SUPPORTED_MIMES:
        prev_bytes = None

    # 3. โหลดความจำของเรื่องนี้ (โหลดไว้ก่อนหน้าเพื่อใช้ตรวจ Cache แล้ว)
    glossary_text = "\n".join(f"- {item}" for item in mem["glossary"][-40:]) or "ยังไม่มีข้อมูล"
    recent_text = "\n".join(mem["recent_dialogues"][-15:]) or "ยังไม่มีบทสนทนาก่อนหน้า"

    style_block = f"\n[โน้ตสไตล์จากผู้ใช้ (ให้ยึดตามนี้เป็นอันดับแรก)]\n{STYLE_NOTES}\n" if STYLE_NOTES else ""

    # 3. สร้าง Prompt พร้อมบริบท
    prompt = f"""
คุณคือนักแปล Manhwa มืออาชีพที่แปลจากภาษาอังกฤษ/ญี่ปุ่น เป็นภาษาไทยให้เป็นธรรมชาติ

[ข้อมูลเรื่องนี้]
- แนวเรื่อง (Genre): {mem['genre']}
- ตัวละครและศัพท์เฉพาะที่รู้แล้ว:
{glossary_text}

[บทสนทนาล่าสุดจากหน้าก่อนหน้า]
{recent_text}
{style_block}
[คำสั่ง]
1. แปลเฉพาะข้อความที่อยู่ใน "ภาพหลัก (ภาพสุดท้าย)" เท่านั้น หากมีภาพก่อนหน้าแนบมา ให้ใช้ดูหน้าตาตัวละครและบริบทต่อเนื่องเท่านั้น ห้ามดึงพิกัดจากภาพก่อนหน้า
2. ดูหางกรอบคำพูดและหน้าตาตัวละครเพื่อระบุเพศ/อารมณ์ใน `speaker_desc` และเลือกสรรพนามใน `pronoun_style` ให้เข้ากับแนวเรื่อง (เช่น แนว Murim/แฟนตาซี ใช้ ข้า/เจ้า, แนวปัจจุบันใช้ ฉัน/นาย หรือ กู/มึง ตามความสนิท)
3. แปลให้ได้ "น้ำหนักอารมณ์" เท่าต้นฉบับ: ถ้าตัวละครตะโกน โกรธ ประหม่า เขินอาย ประชด หรืออ้อน ต้องให้ความรู้สึกนั้นออกมาตรงๆ ไม่ลดความแรง ไม่ทำให้สุภาพหรือซอฟต์กว่าต้นฉบับ ไม่เติมคำสุภาพที่ต้นฉบับไม่มี และไม่ตัดความหมายทิ้ง ใช้ภาษาพูดของคนไทยจริงๆ มากกว่าภาษาเขียน อ่านลื่นตา ไม่แปลตรงตัวทื่อๆ
4. ข้ามเสียงเอฟเฟกต์ (SFX) ขนาดใหญ่ที่เป็นส่วนหนึ่งของฉาก
5. หากเจอชื่อตัวละครใหม่หรือศัพท์เฉพาะสำคัญที่ยังไม่มีในลิสต์ ให้เพิ่มใน `new_glossary` (ตอบท้ายสุด หลังรายการบับเบิลทั้งหมด) ในรูปแบบ "ชื่อ (เพศ, เรียกตัวเอง/เรียกอีกฝ่าย, ลักษณะการพูด/คำลงท้ายประจำตัว)" เขียนให้สั้น เพื่อให้หน้าถัดไปรักษาเสียงตัวละครได้ตรงกัน
6. ระบุพิกัดกรอบคำพูดใน `box_2d` แบบ [ymin, xmin, ymax, xmax] (สเกล 0-1000)
7. ให้ `box_2d` ครอบข้อความต้นฉบับทุกตัวอักษรในกรอบคำพูดนั้นให้ครบ โดยใช้กรอบสี่เหลี่ยมที่ "แนบชิดข้อความ" มีระยะเผื่อรอบข้อความเพียงเล็กน้อย (ประมาณ 1-2% ของขนาดภาพ) ห้ามขยายเต็มกรอบคำพูดโดยไม่จำเป็น และห้ามลามออกนอกขอบกรอบคำพูดไปทับภาพวาด/ฉากหลัง พิกัดต้องอิงภาพหลักจริงเท่านั้น
8. คำแปลต้องพอใส่ลงในพื้นที่ข้อความเดิมได้ ให้ตัดคำฟุ่มเฟือยก่อน แต่ห้ามตัดสิ่งที่ข้อ 11-12 สั่งให้รักษาไว้เพื่อให้สั้น และไม่ต้องขึ้นบรรทัดใหม่เอง
9. ถ้าข้อความในกรอบคำพูดเดียวกันเป็นประโยคเดียวกันแต่ถูกแบ่งเป็นหลายบรรทัดหรือหลายส่วน (เช่น คำท้ายประโยคที่ตัวอักษรจางหรือเล็กกว่า) ให้รวมเป็นรายการเดียว แปลเป็นประโยคต่อเนื่อง และให้ `box_2d` ครอบทุกบรรทัดนั้น ห้ามแยกเป็นหลายรายการ
10. `box_2d` ของแต่ละรายการต้องไม่ทับกัน ถ้ากรอบคำพูดสองกรอบอยู่ใกล้กัน ให้แบ่งพิกัดตรงรอยต่อและอย่าล้ำเข้าไปในกรอบข้างเคียง
11. รักษา "เสียงเฉพาะตัว" ของตัวละครให้สม่ำเสมอทุกหน้า: คำลงท้าย (ค่ะ/คะ/นะ/โว้ย/จ้ะ/ฮะ ฯลฯ), การเรียกตัวเองและอีกฝ่าย, นิสัยการพูด (ตะกุกตะกัก ลากเสียง พูดห้วน สุภาพเกินเหตุ เรียกตัวเองด้วยชื่อตัวเอง) ถ้ามีข้อมูลในลิสต์ตัวละครให้ยึดตามนั้น
12. รักษาสิ่งที่สื่ออารมณ์ไว้: คำอุทาน เสียงตกใจ/สะดุ้ง/ถอนหายใจ (เช่น อะ เอ๊ะ หวา ฮึ), การลากเสียง, ประโยคที่พูดไม่จบหรือสะดุด (...), เครื่องหมายอย่าง ! ? … ～ ♪ และข้อความที่ตัวใหญ่/ตัวหนาเพื่อสื่อว่าตะโกน อย่าตัดทิ้งเพื่อให้กระชับ
13. เลือกระดับภาษา (สุภาพ/กันเอง/ห้วน) จากความสัมพันธ์ระหว่างผู้พูดกับผู้ฟัง เช่น รุ่นพี่-รุ่นน้อง ครู-นักเรียน เพื่อนสนิท คนแปลกหน้า ไม่ใช้ระดับเดียวกันทุกคน
14. `thai_text` ต้องเป็นข้อความล้วนบรรทัดเดียว ห้ามใส่ markdown, เครื่องหมายคำพูดครอบทั้งประโยค, วงเล็บอธิบาย หรือคำว่า "แปล:" และกระชับเท่าที่ความหมายกับอารมณ์ยังครบ เพราะต้องใส่ในกรอบเดิมด้วยตัวอักษรขนาดพอดีอ่านง่าย
15. ถ้าเป็นแฟนเวิร์กของเกม/อนิเมะ/ซีรีส์ที่มีอยู่จริง (เช่น Genshin Impact, Blue Archive) ให้ใส่ชื่อเรื่องต้นฉบับใน `detected_genre` ใช้ชื่อตัวละคร/สถานที่/ศัพท์ตามที่แฟนไทยหรือเกมฉบับไทยใช้ ถ้าไม่แน่ใจให้ทับศัพท์ให้สม่ำเสมอ และยึดลักษณะการพูดเฉพาะตัวของตัวละครในต้นฉบับเท่าที่แน่ใจ (เช่น Paimon เรียกตัวเองด้วยชื่อ) ห้ามเดาสิ่งที่ไม่รู้ ถ้าไม่รู้จักตัวละครให้ตีความจากภาพและบทสนทนา
"""

    contents = []
    if prev_bytes:
        contents.append("นี่คือภาพก่อนหน้า (ใช้ดูบริบทและความต่อเนื่องเท่านั้น):")
        contents.append(types.Part.from_bytes(data=prev_bytes, mime_type=prev_mime))
    contents.append("นี่คือภาพหลักที่ต้องแปลและระบุพิกัด:")
    contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime_type))
    contents.append(prompt)

    return {
        "cached": None,
        "cache_key": cache_key,
        "contents": contents,
        "t_start": t_start,
        "t_img": t_img,
        "img_kb": len(img_bytes) // 1024,
    }


def parse_gemini_text(text: Optional[str]) -> PageTranslation:
    if not text:
        raise HTTPException(status_code=502, detail="Gemini ไม่ส่งคำตอบกลับมา (อาจถูกบล็อกโดยตัวกรองเนื้อหา)")
    try:
        return PageTranslation.model_validate_json(text)
    except ValidationError:
        raise HTTPException(status_code=502, detail="Gemini ตอบกลับในรูปแบบที่อ่านไม่ได้ ลองใหม่อีกครั้ง")


async def finalize_translation(series_id: str, cache_key: str, result: PageTranslation):
    RESULT_CACHE[cache_key] = result.model_dump_json()
    while len(RESULT_CACHE) > RESULT_CACHE_MAX:
        RESULT_CACHE.popitem(last=False)

    # อัปเดตความจำของเรื่องนี้ลงไฟล์ JSON (ล็อกกันหลายคำขอเขียนทับกัน)
    try:
        async with memory_lock:
            mem = load_memory(series_id)
            if result.detected_genre and mem["genre"] == "Unknown":
                mem["genre"] = result.detected_genre

            for entry in result.new_glossary:
                if entry not in mem["glossary"]:
                    mem["glossary"].append(entry)

            for b in result.bubbles:
                mem["recent_dialogues"].append(f"[{b.speaker_desc}]: {b.thai_text}")
            mem["recent_dialogues"] = mem["recent_dialogues"][-20:]  # เก็บแค่ 20 บรรทัดล่าสุด

            save_memory(series_id, mem)
    except Exception as e:
        # เซฟความจำพลาดไม่ควรทำให้คำแปลที่ได้มาแล้วหายไป
        print(f"memory save failed: {e}")


# รับ POST / ด้วย เผื่อ API_URL ใน userscript ลืมใส่ /translate ต่อท้าย
@app.post("/", response_model=PageTranslation, include_in_schema=False)
@app.post("/translate", response_model=PageTranslation)
async def translate_manhwa_page(req: TranslateRequest, response: Response):
    prep = await prepare_translation(req)
    if prep["cached"] is not None:
        response.headers["Server-Timing"] = "cache;dur=0"
        return prep["cached"]

    t_gem0 = time.perf_counter()
    gem = await call_gemini(prep["contents"])
    t_gem1 = time.perf_counter()
    timing = (
        f"img;dur={(prep['t_img'] - prep['t_start']) * 1000:.0f}, "
        f"gemini;dur={(t_gem1 - t_gem0) * 1000:.0f}"
    )
    response.headers["Server-Timing"] = timing
    print(f"[timing] {timing} model={working_model} in={prep['img_kb']}KB")

    result = parse_gemini_text(gem.text)
    await finalize_translation(req.series_id, prep["cache_key"], result)
    return result


STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def ndjson(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


@app.post("/translate_stream")
async def translate_stream(req: TranslateRequest):
    """สตรีมบับเบิลกลับทีละก้อน (NDJSON: bubble ... done | error)
    error ก่อนเริ่มสตรีมคืน HTTP status ปกติ (userscript จะ retry ตามเดิม) ส่วน error กลางทางส่งเป็นบรรทัด error"""
    prep = await prepare_translation(req)

    if prep["cached"] is not None:
        cached = prep["cached"]

        async def cached_stream():
            for b in cached.bubbles:
                yield ndjson({"t": "bubble", "b": b.model_dump()})
            yield ndjson({"t": "done", "cache": True})

        return StreamingResponse(cached_stream(), media_type="application/x-ndjson", headers=STREAM_HEADERS)

    t_gem0 = time.perf_counter()
    it, first, t_first_chunk = await call_gemini_stream(prep["contents"])
    model_used = working_model

    async def event_stream():
        parser = BubbleStreamParser()
        parts = []
        t_first = None
        try:

            async def chunks():
                if first is not None:
                    yield first
                async for c in it:
                    yield c

            async for chunk in chunks():
                try:
                    piece = chunk.text or ""
                except Exception:
                    piece = ""
                if not piece:
                    continue
                parts.append(piece)
                for raw in parser.feed(piece):
                    try:
                        b = SpeechBubble.model_validate(raw)
                    except ValidationError:
                        continue
                    if t_first is None:
                        t_first = time.perf_counter()
                    yield ndjson({"t": "bubble", "b": b.model_dump()})

            result = parse_gemini_text("".join(parts))
            await finalize_translation(req.series_id, prep["cache_key"], result)
        except HTTPException as e:
            yield ndjson({"t": "error", "status": e.status_code, "detail": str(e.detail)})
            return
        except genai_errors.APIError as e:
            code = getattr(e, "code", None)
            status = 429 if code == 429 else 503 if code in (500, 503) else 502
            yield ndjson({"t": "error", "status": status, "detail": f"Gemini ขัดข้องระหว่างสตรีม ({code})"})
            return
        except Exception as e:
            yield ndjson({"t": "error", "status": 502, "detail": f"สตรีมขัดข้อง ({type(e).__name__})"})
            return

        t_end = time.perf_counter()
        first_chunk_ms = int((t_first_chunk - t_gem0) * 1000) if t_first_chunk else None
        first_bubble_ms = int((t_first - t_gem0) * 1000) if t_first else None
        bubble_after_chunk_ms = (
            int((t_first - t_first_chunk) * 1000)
            if t_first and t_first_chunk else None
        )
        total_ms = int((t_end - t_gem0) * 1000)
        img_ms = int((prep["t_img"] - prep["t_start"]) * 1000)
        print(
            f"[timing] stream img={img_ms}ms "
            f"gemini_first_chunk={first_chunk_ms}ms "
            f"first_complete_bubble={first_bubble_ms}ms "
            f"bubble_after_chunk={bubble_after_chunk_ms}ms "
            f"total_translation={total_ms}ms "
            f"model={model_used} in={prep['img_kb']}KB"
        )
        yield ndjson({
            "t": "done",
            "first_ms": first_bubble_ms,  # คงชื่อเดิมไว้เพื่อ backward compatibility กับ userscript
            "first_chunk_ms": first_chunk_ms,
            "first_complete_bubble_ms": first_bubble_ms,
            "total_ms": total_ms,
            "img_ms": img_ms,
        })

    return StreamingResponse(event_stream(), media_type="application/x-ndjson", headers=STREAM_HEADERS)
