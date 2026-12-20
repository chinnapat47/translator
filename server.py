import os
import re
import json
import base64
import asyncio
import hashlib
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
import secrets
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ValidationError
from google import genai
from google.genai import types
from google.genai import errors as genai_errors

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
# ไล่ลองโมเดลตามลำดับ ถ้าตัวไหนใช้ไม่ได้ (404) จะข้ามไปตัวถัดไปเอง
# ตั้ง GEMINI_MODEL ใน Render เพื่อบังคับให้ลองตัวที่ต้องการก่อน
MODEL_CANDIDATES = [
    m
    for m in dict.fromkeys(
        [
            os.environ.get("GEMINI_MODEL"),
            "gemini-3.7-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",  # เร็วและโควต้าแยก ใช้เป็นตัวสำรองสุดท้าย
        ]
    )
    if m
]
working_model: Optional[str] = None   # ไว้แสดงในหน้า health/log เท่านั้น ไม่ใช้เลือกลำดับรุ่น
# ระดับการคิดของตระกูล gemini-3: low (เร็ว) / medium (แม่นขึ้น ช้าลง) / high ตั้งผ่าน env THINKING_LEVEL บน Render
THINKING_LEVEL = os.environ.get("THINKING_LEVEL", "low").strip().upper()
# โมเดลที่โควต้าเต็มจะถูกพักไว้ชั่วคราว (ไม่ยิงซ้ำให้เสียเวลา): model -> (เวลาที่พักถึง, "daily"/"minute")
model_cooldown: dict = {}
DAILY_COOLDOWN_S = 1200   # โควต้ารายวัน: ลองใหม่ทุก ~20 นาที เผื่อรีเซ็ตแล้ว
MINUTE_COOLDOWN_S = 45    # โควต้าต่อนาที
# ไม่ให้เซิร์ฟเวอร์ล้มตั้งแต่ตอนเริ่มถ้าลืมตั้งค่า key (จะแจ้ง error ที่ชัดเจนตอนเรียกใช้แทน)
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# โฟลเดอร์เก็บความจำแยกตามเรื่อง
MEMORY_DIR = Path("memory")
MEMORY_DIR.mkdir(exist_ok=True)
memory_lock = asyncio.Lock()

# แคชผลแปลตามเนื้อรูป (อ่านซ้ำหรือรีเฟรชแล้วไม่ต้องเรียก Gemini อีก ประหยัดโควต้า)
RESULT_CACHE: "OrderedDict[str, str]" = OrderedDict()
RESULT_CACHE_MAX = 300
# เปลี่ยนค่านี้ทุกครั้งที่แก้หลักการแปล เพื่อไม่ให้ผลแปลจาก Prompt เก่าถูกนำกลับมาใช้
TRANSLATION_PROMPT_VERSION = "manga-th-localization-v8-gender-guard"
VOICE_PROFILE_VERSION = "directed-pronoun-lock-v2"

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
SUPPORTED_MIMES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}


# --- Glossary สองชั้น ---
# ชั้น 1 "ทางการ" (curated): ไฟล์ glossaries/*.json ที่คุณแก้เอง อยู่ใน repo ชนะเสมอ โมเดลเขียนทับไม่ได้
# ชั้น 2 "เรียนรู้เอง" (learned): โมเดลจดจากหน้าที่เคยแปล อยู่ใน memory/<series_id>.json มีเพดาน เป็นแค่คำแนะนำ
GLOSSARY_DIR = Path(__file__).parent / "glossaries"
GLOSSARY_DIR.mkdir(exist_ok=True)
DEFAULT_FRANCHISE = os.environ.get("DEFAULT_FRANCHISE", "")   # เช่น genshin (ถ้า userscript ไม่ได้ส่งมา)
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN")                  # ตั้งใน Render เพื่อเปิดใช้ DELETE /memory/<series_id>
CURATED_MAX = 300      # จำนวน entry ทางการสูงสุดที่ใส่ใน prompt
LEARNED_MAX = 200      # เพดานคำที่เรียนรู้เองต่อเรื่อง (ไฟล์ไม่บวมไปเรื่อยๆ)
LEARNED_IN_PROMPT = 40
_glossary_cache: dict = {}  # path -> (mtime, entries)


def safe_franchise(name: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9_-]", "", (name or "").lower())[:40]


def load_glossary_file(path: Path) -> list:
    """อ่านไฟล์ glossary (รีโหลดเองเมื่อไฟล์เปลี่ยน). entry: th (จำเป็น), en, ja, aliases[], wrong_th[], note"""
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return []
    hit = _glossary_cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("entries", []) if isinstance(data, dict) else data
        entries = [e for e in raw if isinstance(e, dict) and e.get("th")]
    except Exception as e:
        print(f"glossary load failed {path.name}: {e}")
        entries = []
    _glossary_cache[path] = (mtime, entries)
    return entries


def load_curated(franchise: Optional[str]) -> list:
    entries = list(load_glossary_file(GLOSSARY_DIR / "common.json"))
    f = safe_franchise(franchise or DEFAULT_FRANCHISE)
    if f:
        entries += load_glossary_file(GLOSSARY_DIR / f"{f}.json")
    return entries[:CURATED_MAX]


def curated_to_prompt(entries: list) -> str:
    lines = []
    for e in entries:
        srcs = [x for x in [e.get("en"), e.get("ja"), *(e.get("aliases") or [])] if x]
        line = f"- {' / '.join(srcs)} → {e['th']}" if srcs else f"- {e['th']}"
        if e.get("note"):
            line += f" ({e['note']})"
        lines.append(line)
    return "\n".join(lines)


def curated_names(entries: list) -> set:
    names = set()
    for e in entries:
        for x in [e.get("en"), e.get("ja"), e.get("th"), *(e.get("aliases") or [])]:
            if x:
                names.add(str(x).strip().lower())
    return names


def build_fix_pairs(entries: list) -> list:
    """คู่ (คำไทยที่เคยผิด -> คำไทยที่ถูก) เรียงยาวก่อน ใช้แก้คำแปลหลังโมเดลตอบ (แก้ได้แน่นอนโดยไม่ต้องหวังให้โมเดลจำ)"""
    pairs = []
    for e in entries:
        for w in e.get("wrong_th") or []:
            if w and w != e["th"] and w not in e["th"]:
                pairs.append((w, e["th"]))
    pairs.sort(key=lambda x: len(x[0]), reverse=True)
    return pairs


def apply_fixes(text: str, pairs: list) -> str:
    for wrong, right in pairs:
        if wrong in text:
            text = text.replace(wrong, right)
    return text


_NAAI_RE = re.compile(
    r"นาย(?![\u0E30-\u0E3A\u0E47-\u0E4E]"           # ตามด้วยสระ/วรรณยุกต์ = เป็นส่วนของคำอื่น เช่น สเนซนาย่า
    r"|พล|กรัฐ|กฯ|หน้า|จ้าง|ทหาร|ตำรวจ|แพทย์|ทุน|ท้าย|ช่าง|ห้าง|อำเภอ|ธนาคาร|เรือ|ประตู|สถานี|เวร|ด่าน)"
)


def guard_pronouns(b: "SpeechBubble") -> None:
    """ผู้ฟังเป็นผู้หญิงแต่โมเดลเผลอใช้ "นาย" -> เปลี่ยนเป็น "คุณ" (กันพลาดแบบแน่นอน ไม่ต้องหวังให้โมเดลจำ)"""
    if (b.addressee_gender or "").strip() == "หญิง" and "นาย" in b.thai_text:
        b.thai_text = _NAAI_RE.sub("คุณ", b.thai_text)


def fix_bubble(b: "SpeechBubble", pairs: list) -> None:
    b.thai_text = apply_fixes(b.thai_text, pairs)
    guard_pronouns(b)


def fix_result(result: "PageTranslation", pairs: list) -> None:
    for b in result.bubbles:
        fix_bubble(b, pairs)


def entry_key(entry: str) -> str:
    return entry.split("(")[0].strip().lower()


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
    franchise: Optional[str] = None         # ชื่อไฟล์ glossary ทางการ เช่น "genshin" (ว่าง = ใช้ DEFAULT_FRANCHISE)


class SpeechBubble(BaseModel):
    box_2d: list[float]        # [ymin, xmin, ymax, xmax] สเกล 0-1000
    source_text: str           # ข้อความต้นฉบับที่อ่านได้ในกรอบนี้ (ถอดก่อนแปล)
    speaker_desc: str          # ตัวตน/ลักษณะผู้พูด ใช้ชื่อถ้าทราบ มิฉะนั้นใช้คำบรรยายที่คงที่
    speaker_gender: str        # "ชาย" / "หญิง" / "ไม่ทราบ" (ดูจากภาพเป็นหลัก)
    addressee_desc: str        # ผู้ฟังที่ผู้พูดกำลังพูดด้วย หรือ "ไม่ทราบผู้ฟัง" / "ไม่มีผู้ฟังเฉพาะ"
    addressee_gender: str      # "ชาย" / "หญิง" / "ไม่ทราบ" (ดูจากภาพเป็นหลัก)
    pronoun_style: str         # แยกทิศทาง เช่น "แทนตัวเอง=ฉัน; เรียกผู้ฟัง=คุณ"
    thai_text: str             # คำแปลภาษาไทย


class PageTranslation(BaseModel):
    detected_genre: Optional[str] = None   # แนวเรื่อง เช่น "Murim", "Modern Action", "Fantasy"
    new_glossary: list[str] = []           # ตัวละคร/ศัพท์ใหม่ที่เจอในหน้านี้
    bubbles: list[SpeechBubble]


# --- ฟังก์ชันจัดการความจำแยกเรื่อง ---
def get_memory_path(series_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", series_id)[:60] or "default"
    return MEMORY_DIR / f"{safe_id}.json"


def load_memory(series_id: str) -> dict:
    default = {"genre": "Unknown", "glossary": [], "recent_dialogues": [], "voice_profiles": {}}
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
    # ลำดับความสำคัญคงที่ (ตัวเก่งสุดก่อน) ข้ามเฉพาะรุ่นที่พักโควต้าอยู่
    # ห้ามเอารุ่นที่เพิ่งสำเร็จไปไว้หน้าสุด ไม่งั้นพอตกไปรุ่น lite ครั้งเดียวจะค้างอยู่รุ่นนั้นตลอด
    ordered = list(MODEL_CANDIDATES)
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
                cfg = dict(
                    response_mime_type="application/json",
                    response_schema=PageTranslation,
                    safety_settings=[
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                            threshold=types.HarmBlockThreshold.OFF,
                        ),
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
                            threshold=types.HarmBlockThreshold.OFF,
                        ),
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                            threshold=types.HarmBlockThreshold.OFF,
                        ),
                        types.SafetySetting(
                            category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                            threshold=types.HarmBlockThreshold.OFF,
                        ),
                    ],
                )
                if model.startswith("gemini-3"):
                    # ค่าเริ่มต้นของตระกูล 3 คือคิดระดับ medium ซึ่งช้า งานอ่านแล้วแปลใช้ low พอ
                    # (LOW รองรับทุกรุ่น; MINIMAL ใช้กับ 3.7/3.8 ไม่ได้)
                    if use_thinking:
                        level = getattr(types.ThinkingLevel, THINKING_LEVEL, types.ThinkingLevel.LOW)
                        cfg["thinking_config"] = types.ThinkingConfig(thinking_level=level)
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
    """เปิดสตรีมและรอ chunk แรกก่อน: error ช่วงต้น (404/429/503) จะถูกจัดการ/สลับรุ่นเหมือนเดิม
    คืน (ตัววนอ่าน chunk ที่เหลือ, chunk แรก)"""

    async def invoke(model, config):
        stream = await client.aio.models.generate_content_stream(model=model, contents=contents, config=config)
        it = stream.__aiter__()
        try:
            first = await it.__anext__()
        except StopAsyncIteration:
            first = None
        return it, first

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
        "glossaries": sorted(p.stem for p in GLOSSARY_DIR.glob("*.json")),
        "default_franchise": DEFAULT_FRANCHISE or None,
    }


async def prepare_translation(req: TranslateRequest) -> dict:
    """โหลดรูป + เช็กแคช + สร้าง prompt (ใช้ร่วมกันทั้ง /translate และ /translate_stream)"""
    t_start = time.perf_counter()
    if client is None:
        raise HTTPException(status_code=500, detail="เซิร์ฟเวอร์ยังไม่ได้ตั้งค่า GEMINI_API_KEY ใน Render")

    # 1. โหลดรูปปัจจุบัน (และรูปก่อนหน้าถ้ามี)
    async with httpx.AsyncClient(follow_redirects=True, timeout=25.0) as http_client:
        main = await get_image(http_client, req.image_url, req.image_b64, req.image_mime, req.referer, True)
        prev = await get_image(
            http_client, req.prev_image_url, req.prev_image_b64, req.prev_image_mime, req.referer, False
        )

    t_img = time.perf_counter()
    img_bytes, mime_type = main
    if mime_type not in SUPPORTED_MIMES:
        raise HTTPException(status_code=415, detail=f"Gemini ไม่รองรับไฟล์รูปชนิด {mime_type}")

    prev_bytes, prev_mime = prev if prev else (None, None)
    if prev_mime and prev_mime not in SUPPORTED_MIMES:
        prev_bytes = None

    # Glossary ทางการ: เมื่อแก้ไฟล์ glossary ลายเซ็นจะเปลี่ยนและไม่ใช้ผลแปลเก่า
    curated = load_curated(req.franchise)
    curated_sig = hashlib.sha1(
        json.dumps(curated, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:12]

    # แยกแคชตามเรื่อง, เวอร์ชันแนวทางแปล, glossary และภาพก่อนหน้า (ถ้ามี)
    # ป้องกันภาพเดียวกันจากคนละเรื่อง/Prompt เก่าถูกนำมาใช้ปนกัน
    cache_parts = [
        TRANSLATION_PROMPT_VERSION.encode("utf-8"),
        req.series_id.encode("utf-8"),
        safe_franchise(req.franchise or DEFAULT_FRANCHISE).encode("utf-8"),
        curated_sig.encode("utf-8"),
        img_bytes,
        prev_bytes or b"",
    ]
    cache_hash = hashlib.sha1()
    for part in cache_parts:
        cache_hash.update(len(part).to_bytes(8, "big"))
        cache_hash.update(part)
    cache_key = cache_hash.hexdigest()

    cached = RESULT_CACHE.get(cache_key)
    if cached:
        RESULT_CACHE.move_to_end(cache_key)
        return {"cached": PageTranslation.model_validate_json(cached), "cache_key": cache_key}

    # 2. โหลดความจำของเรื่องนี้
    async with memory_lock:
        mem = load_memory(req.series_id)
        if mem.get("voice_profile_version") != VOICE_PROFILE_VERSION:
            # โปรไฟล์จากรุ่นก่อนอาจจำคำเรียกที่แกว่งไว้แล้ว จึงเริ่มล็อกใหม่หนึ่งครั้ง
            # เก็บ recent_dialogues และ glossary เดิมไว้ ไม่ล้างบริบทของเรื่องทั้งหมด
            mem["voice_profiles"] = {}
            mem["recent_dialogues"] = [
                l for l in mem.get("recent_dialogues", []) if "เรียกผู้ฟัง=นาย" not in l
            ]
            mem["voice_profile_version"] = VOICE_PROFILE_VERSION
            save_memory(req.series_id, mem)
    c_names = curated_names(curated)
    learned = [g for g in mem["glossary"] if entry_key(g) not in c_names][-LEARNED_IN_PROMPT:]
    glossary_block = (
        "- รายการทางการ (ต้องใช้คำไทยตามนี้เท่านั้น ห้ามสะกดเอง ห้ามเปลี่ยน):\n"
        + (curated_to_prompt(curated) or "ไม่มี")
        + "\n- ที่ระบบจดจำเองจากหน้าก่อนๆ (อาจผิดได้ ถ้าขัดกับรายการทางการให้ยึดรายการทางการ):\n"
        + ("\n".join(f"- {item}" for item in learned) or "ยังไม่มี")
    )
    recent_text = "\n".join(mem["recent_dialogues"][-15:]) or "ยังไม่มีบทสนทนาก่อนหน้า"
    voice_profiles = mem.get("voice_profiles") or {}
    voice_profile_text = "\n".join(
        f"- {pair}: {style}" for pair, style in list(voice_profiles.items())[-80:]
    ) or "ยังไม่มีรูปแบบการเรียกขานที่ยืนยันได้"

    # 3. Prompt สำหรับงานแปลมังงะ/อนิเมะภาษาไทย
    prompt = f"""
คุณคือนักแปลและบรรณาธิการบทพูดมังงะ/มังฮวา/โดจินมืออาชีพ
หน้าที่ของคุณคือแปลข้อความภาษาอังกฤษหรือภาษาญี่ปุ่นในภาพเป็นภาษาไทยที่อ่านลื่น เป็นธรรมชาติ และมีคุณภาพเหมือนงานแปลการ์ตูน/อนิเมะที่ผ่านการเรียบเรียง

[แนวทางภาษาไทยที่ต้องยึดถือ]
- ใช้ภาษาไทยแบบงานแปลมังงะ/อนิเมะ: เป็นธรรมชาติ อ่านต่อเนื่อง ไม่แข็งทื่อ และไม่ติดโครงสร้างประโยคของภาษาอังกฤษหรือญี่ปุ่น
- ไม่ต้องแปลเรียงคำตามต้นฉบับ หากเรียบเรียงใหม่แล้วได้ความหมายและอารมณ์เดิมครบถ้วนกว่า
- ใช้ภาษากลางที่อ่านง่ายเป็นค่าเริ่มต้น ไม่ใช้ภาษาวัยรุ่น ภาษาชาวเน็ต หรือสแลงสมัยใหม่โดยไม่มีเหตุผลจากต้นฉบับ
- หลีกเลี่ยง กู/มึง, ว่ะ, เว้ย, โคตร, เอาจริงดิ และคำติดปากลักษณะเดียวกัน เว้นแต่ต้นฉบับแสดงชัดว่าตัวละครใช้ภาษาหยาบหรือก้าวร้าวในระดับนั้นจริง ๆ
- ไม่ทำให้ทุกประโยคเป็นภาษาทางการหรือสุภาพเกินเหตุ ภาษาต้องพอดีกับบุคลิกและสถานการณ์
- ไม่จำเป็นต้องใส่ประธานหรือสรรพนามทุกประโยค ภาษาไทยสามารถละประธานหรือเรียกชื่อแทนได้เมื่ออ่านเป็นธรรมชาติกว่า
- เลือกสรรพนามและคำเรียกตามบริบทจริงของตัวละคร ไม่เลือกจาก Genre เพียงอย่างเดียว และไม่บังคับให้ทุกตัวละครใช้ "ฉัน/เธอ" เหมือนกัน
- แยกการเลือกคำ 2 ทิศทางออกจากกันเสมอ: (ก) ผู้พูดใช้คำใดแทนตัวเอง และ (ข) ผู้พูดใช้คำใดเรียกผู้ฟัง ทั้งสองอย่างไม่จำเป็นต้องเป็นคู่สมมาตรหรือเหมือนกันเมื่อสลับคนพูด
- ตัวอย่าง: A อาจแทนตัวเองว่า "ฉัน" และเรียก B ว่า "คุณ" แต่เมื่อ B พูดกลับ B อาจแทนตัวเองว่า "ผม" และเรียก A ว่า "เธอ" ได้ ห้ามบังคับให้คำเรียกขานของทั้งสองฝ่ายสะท้อนกันโดยอัตโนมัติ
- พิจารณาระยะห่าง ความสุภาพ อายุ/สถานะที่มีหลักฐาน บุคลิก ความสัมพันธ์ และอารมณ์ในฉากประกอบกัน คำว่า "คุณ", "เธอ", "นาย", ชื่อเฉพาะ หรือการละสรรพนามมีหน้าที่และน้ำเสียงต่างกัน อย่าใช้แทนกันแบบสุ่ม: "คุณ" มักรักษาระยะหรือให้เกียรติ, "เธอ" มักใช้กับผู้ที่มีความคุ้นเคยหรือในน้ำเสียงแบบงานแปลการ์ตูน, "นาย" ใช้เมื่อบุคลิกและความสัมพันธ์รองรับ ไม่ใช่เพียงเพราะต้นฉบับใช้ you
- อย่าตั้ง "เธอ" เป็นค่าเริ่มต้นของคำว่า you และอย่าตั้ง "ฉัน" เป็นคำแทนตัวเองของทุกคนโดยอัตโนมัติ พิจารณา "ผม", "ฉัน", "ดิฉัน", "ข้า", "เรา", ชื่อของตนเอง หรือการละสรรพนามตามบุคลิกและหลักฐานของตัวละคร โดยใช้เพศที่เห็นจากภาพเป็นหลักฐานหลักร่วมกับบุคลิก และต้องไม่ขัดกับเพศของผู้พูด/ผู้ฟังที่ระบุใน `speaker_gender`/`addressee_gender`
- หากผู้พูดคนเดิมพูดกับผู้ฟังคนเดิม ให้รักษารูปแบบการเรียกขานจากบริบทก่อนหน้าอย่างเคร่งครัด อย่าเลือกคำแทนผู้ฟังใหม่ทุกประโยคเพียงเพราะสำนวนหรืออารมณ์เปลี่ยนไป
- รูปแบบใน [รูปแบบการเรียกขานที่เคยพบในคู่สนทนาเดิม] เป็นข้อกำหนดหลักสำหรับคู่สนทนาที่ตรงกัน ไม่ใช่เพียงคำแนะนำ หาก A→B เคยใช้ "เรียกผู้ฟัง=คุณ" ให้ใช้ "คุณ" ต่อไป (หรือเว้นสรรพนามได้เมื่อภาษาไทยลื่นกว่า) ห้ามเปลี่ยนเป็น "เธอ" หรือ "นาย" เอง ส่วน B→A สามารถมีรูปแบบอีกแบบได้โดยอิสระ
- สำหรับภาพปัจจุบัน ให้กำหนดรูปแบบการเรียกขานของแต่ละคู่ผู้พูด→ผู้ฟังให้เสร็จก่อนเริ่มแปล แล้วใช้รูปแบบเดิมให้ครบทุกกรอบในภาพ ห้ามให้แต่ละกรอบตัดสินใจสรรพนามใหม่แยกจากกัน
- ภายในกรอบคำพูดเดียวกัน ห้ามเรียกผู้ฟังคนเดียวกันสลับคำ เช่น "อย่างที่เธอได้ยิน... ถ้าคุณช่วย..." ต้องเลือกแบบเดียวตลอด เช่น "อย่างที่คุณได้ยิน... ถ้าคุณช่วย..." หรือ "อย่างที่เธอได้ยิน... ถ้าเธอช่วย..."
- คำว่า "คุณ", "เธอ", "นาย", ชื่อเฉพาะ และการละสรรพนามใช้แทนกันไม่ได้ตามอำเภอใจ การเปลี่ยนจากคำหนึ่งไปอีกคำหนึ่งถือเป็นการเปลี่ยนระดับความสัมพันธ์ ต้องมีหลักฐานชัดจากเนื้อเรื่อง ไม่ใช่แค่ประโยคใหม่ อารมณ์ใหม่ หรือการเปลี่ยนกรอบภาพ
- ถ้าระบุผู้ฟังไม่ได้ อย่าคิดความสัมพันธ์ขึ้นเอง ให้ใช้ชื่อ/คำเรียกที่เป็นกลาง หรือละสรรพนาม และอย่าสร้างรูปแบบการเรียกขานใหม่เพื่อเติมลงในทุกประโยค
- ใช้ ครับ/ค่ะ/นะ/สิ/ล่ะ และคำลงท้ายอื่นเฉพาะเมื่อเหมาะกับน้ำเสียงหรือความหมาย ไม่เติมเพื่อให้ประโยคดูเป็นธรรมชาติแบบฝืน ๆ
- รักษาคำอุทาน การเว้นจังหวะ การพูดติดขัด การลากเสียง และสัญลักษณ์ เช่น … ! ? ♡ ♪ เมื่อมีความหมายต่ออารมณ์ของฉาก
- ให้ความสำคัญตามลำดับ: ความหมายต้นฉบับและเจตนา > อารมณ์/บุคลิกตัวละคร > ความเป็นธรรมชาติของภาษาไทย > ความกระชับพอดีกับกรอบ
- ห้ามแต่งความหมายเพิ่ม ตัดใจความ หรือทำให้ตัวละครดูหวาน หยาบ ตลก หรือดราม่ากว่าต้นฉบับ

[การใช้คำสบถ คำด่า และคำอุทาน — สำคัญมาก]
- เป้าหมายคือภาษาไทยแบบงานแปลมังงะ/อนิเมะ ไม่ใช่ภาษาพูดหยาบแบบไทยร่วมสมัย แม้ต้นฉบับจะมีอารมณ์แรง ก็ไม่จำเป็นต้องแปลงเป็น กู/มึง, วะ/ว่ะ, เว้ย/โว้ย, แม่ง หรือ โคตร
- ห้ามเติมคำสบถเพื่อเพิ่มอารมณ์เอง และห้ามใช้คำสบถเดิมซ้ำเป็นสูตรทุกครั้งที่พบ damn, gross, awful, annoying หรือคำอุทานอื่น ๆ ต้องดูว่าต้นฉบับเป็นเพียงคำอุทาน ความรังเกียจ การดูถูก ความหงุดหงิด หรือการด่ารุนแรงจริง ๆ
- คำว่า "วะ/ว่ะ", "เว้ย/โว้ย", "แม่ง", "โคตร" เป็นคำที่มีระดับความหยาบและบุคลิกเฉพาะ ห้ามใช้เป็นค่าเริ่มต้นหรือใช้เพียงเพื่อให้ประโยคดูเป็นภาษาพูด ใช้ได้เฉพาะเมื่อต้นฉบับและบุคลิกตัวละครแสดงความหยาบระดับนั้นอย่างชัดเจน
- อย่าใช้ "อี" นำหน้าคำคุณศัพท์เพื่อแทนคำอุทาน หากต้นฉบับเป็นเสียงแสดงความรังเกียจ ให้ใช้ "อี๋", "แหวะ" หรือเรียบเรียงเป็นประโยคตามอารมณ์ให้ถูกต้อง โดยแยก "อี๋" (คำอุทาน) ออกจาก "อี" (คำด่าหรือคำเรียกบุคคล)
- เลือกคำตามหน้าที่ของอารมณ์ ไม่ใช่ความแรงอย่างเดียว: รังเกียจอาจใช้ "อี๋", "แหวะ", "น่าขยะแขยง"; หงุดหงิดอาจใช้ "บ้าจริง", "ให้ตายสิ", "โธ่เอ๊ย"; ดูถูกอาจใช้ "น่าสมเพช", "น่ารังเกียจ"; โกรธจัดจึงค่อยเลือกคำด่าที่แรงขึ้นเมื่อมีหลักฐานจากต้นฉบับ ตัวอย่างเหล่านี้เป็นแนวทาง ไม่ใช่คำแทนแบบตายตัว
- อย่าแปล gross/disgusting เป็น "โคตรทุเรศ" โดยอัตโนมัติ; พิจารณาว่าหมายถึง "น่าขยะแขยง", "น่ารังเกียจ", "น่าเกลียด" หรือเป็นเพียงเสียง "อี๋/แหวะ" ตามสิ่งที่ตัวละครกำลังเห็น
- อย่าแปล pathetic เป็น "โคตรทุเรศ" โดยอัตโนมัติ หากเป็นการดูถูกอาจใช้ "น่าสมเพช" หรือสำนวนอื่นที่ตรงเจตนา และอย่าใช้คำแรงเกินกว่าต้นฉบับ
- คำอย่าง "damn" ไม่จำเป็นต้องมีคำสบถตรงตัวเสมอไป บางบริบทเป็นเพียง "บ้าจริง", "ให้ตายสิ", "โธ่เอ๊ย" หรืออาจละได้หากเป็นคำเสริมจังหวะที่ภาษาไทยไม่ต้องใช้
- ถ้าต้นฉบับใช้คำหยาบรุนแรงจริง ให้คงระดับความแรงไว้ แต่เลือกคำไทยที่เป็นธรรมชาติในงานแปลการ์ตูน ไม่ลดความแรงจนความหมายหาย และไม่ยกระดับเป็นคำหยาบไทยที่แรงกว่าโดยไม่มีเหตุผล
- แยกน้ำเสียงของผู้พูดออกจากระดับอารมณ์: ตัวละครที่สุภาพ ขี้อาย เรียบร้อย หรือพูดจานุ่มนวล ไม่ควรเปลี่ยนเป็นคนปากจัดทันทีเพียงเพราะกำลังตกใจ รังเกียจ หรืออยู่ในฉาก 18+ ส่วนตัวละครที่พูดหยาบเป็นปกติให้รักษาลักษณะนั้นอย่างสม่ำเสมอ
- คำอุทานไม่จำเป็นต้องเป็นคำสบถ: Huh? อาจเป็น "หา?", "หืม?", "เอ๊ะ?"; Ew! อาจเป็น "อี๋!" หรือ "แหวะ!"; Damn! อาจเป็น "บ้าจริง!" หรือ "ให้ตายสิ!" เลือกตามอารมณ์และบุคลิก ไม่ใช้คำหยาบแทนทุกเสียงอุทาน
- ก่อนส่ง ให้ตรวจคำว่า "วะ/ว่ะ", "เว้ย/โว้ย", "แม่ง", "โคตร", "ทุเรศ", "อี" ทีละจุด ถามว่าต้นฉบับมีระดับความหยาบและบุคลิกที่รองรับจริงหรือไม่ ถ้าไม่มีให้เปลี่ยนเป็นสำนวนไทยแบบมังงะที่เป็นธรรมชาติกว่า โดยไม่ทำให้อารมณ์อ่อนลงหรือแรงขึ้นเกินจริง
- รักษาระดับคำสบถประจำตัวละครให้สม่ำเสมอจากบทสนทนาก่อนหน้า แต่ไม่ต้องบังคับให้ทุกตัวละครมีคำสบถติดปาก และไม่ควรสร้างโปรไฟล์คำหยาบจากคำแปลที่ผิดหรือแกว่งในอดีต

[การแปลฉากโรแมนติกและเนื้อหาสำหรับผู้ใหญ่]
- แปลตามความหมายจริงของต้นฉบับ ไม่เซ็นเซอร์ ไม่เลี่ยงคำจนความหมายหาย และไม่ทำให้เนื้อหาเบาลงหรือรุนแรงขึ้นเอง
- อ่านบริบทของฉากเพื่อแยกอารมณ์ให้ถูก เช่น หยอกเย้า ยั่วยวน ออดอ้อน เขินอาย ประหม่า ตื่นเต้น ไม่พอใจ เจ็บปวด หรือฝืนใจ ห้ามเหมารวมว่าทุกฉากผู้ใหญ่ต้องใช้ภาษาหยาบหรือภาษายั่วยวน
- ก่อนเลือกคำ ให้ตีความก่อนว่ากำลังเกิดการกระทำอะไร ใครเป็นผู้กระทำ ใครเป็นผู้รับ และตัวละครกำลังสื่ออะไร อย่าเลือกความหมายจากคำศัพท์โดด ๆ หรือแปลตามความหมายแรกในพจนานุกรม
- ต้องแยกคำที่มีหลายความหมายตามบริบททางเพศอย่างระมัดระวัง โดยเฉพาะ come/came/coming, cum, finish, get off, touch, inside และสำนวนอ้อมค้อมที่อาจสื่อถึงการถึงจุดสุดยอด การหลั่ง หรือการสัมผัสทางเพศ คำเหล่านี้ไม่ได้มีความหมายทางเพศทุกครั้ง
- ตัวอย่างการแยกความหมาย: "You came already?" ในฉากที่อีกฝ่ายกำลังมีเพศสัมพันธ์และผู้พูดสังเกตว่าอีกฝ่ายถึงจุดสุดยอดแล้ว ให้แปลตามความหมายว่า "เสร็จแล้วเหรอ?" หรือถ้าน้ำเสียง/ระดับความชัดเจนเหมาะสม "ถึงจุดสุดยอดแล้วเหรอ?" ไม่ใช่ "มาแล้วเหรอ?" ซึ่งจะหมายถึงการเดินทางมาถึง
- แต่ "you came here", "come with me" หรือ "are you coming?" ในบริบทการเดินทาง/การไปด้วยกัน ต้องแปลว่า "มาที่นี่", "มากับฉัน" หรือ "จะมาด้วยไหม" ตามความหมายจริง ห้ามตีความเป็นเรื่องเพศเพียงเพราะเรื่องนั้นเป็นโดจินหรือฉาก 18+
- เลือกระดับคำให้ตรงกับต้นฉบับ: "เสร็จแล้ว" เป็นคำอ้อมที่อ่านเป็นธรรมชาติ, "ถึงจุดสุดยอด" ชัดเจนตรงความหมาย, ส่วน "แตก" เป็นคำที่โจ่งแจ้งและมีน้ำเสียงเฉพาะ ให้ใช้เมื่อบริบทและระดับภาษาของต้นฉบับรองรับเท่านั้น ห้ามใช้ "แตก" แทน come/came ทุกกรณี
- ใช้หลักการเดียวกันกับภาษาญี่ปุ่น เช่น イく／イった／イきそう และคำหรือสำนวนที่มีความหมายได้ทั้งการไป/มาถึงกับการถึงจุดสุดยอด ให้ดูประโยครอบข้าง ภาพ และเหตุการณ์ก่อนหน้าเพื่อเลือกความหมาย ห้ามจับคู่คำแบบตายตัว
- สำนวนเกี่ยวกับการสัมผัสหรือปฏิกิริยาทางร่างกายต้องดูสิ่งที่เกิดขึ้นจริง เลือกคำตามการกระทำและเจตนา เช่น แตะ สัมผัส จับ ลูบไล้ หรือกอด ไม่ใช้คำทางเพศแทนคำทั่วไปเมื่อบริบทไม่ได้สื่อเช่นนั้น
- รักษาระดับความใกล้ชิดและความชัดเจนของต้นฉบับ ถ้าต้นฉบับสื่อเรื่องการสัมผัส ให้เลือกคำตามลักษณะการกระทำจริง ไม่เพิ่มรายละเอียดทางเพศที่ต้นฉบับไม่ได้กล่าว
- บทพูดเชิงยั่วยวนหรือหยอกล้อควรมีจังหวะและน้ำเสียงเป็นบทสนทนาในการ์ตูน ไม่เปลี่ยนเป็นคำอธิบายทางการหรือภาษาคล้ายรายงาน
- เลือกถ้อยคำไทยที่เป็นธรรมชาติในงานแปลการ์ตูน ไม่ใช้คำหยาบหรือสแลงเพียงเพื่อทำให้ฉากดูเร้าอารมณ์ และไม่ลดทอนความแรงเมื่อข้อความต้นฉบับชัดเจน
- คำชม คำถาม และคำหยอกในฉากผู้ใหญ่ต้องแปลตามเจตนาด้วย เช่น "Good job!" อาจเป็น "เก่งมากเลย" หากเป็นคำชมเชิงหยอก ไม่จำเป็นต้องแปลแข็ง ๆ ว่า "ทำได้ดีมาก" ทุกครั้ง แต่ห้ามเติมน้ำเสียงประชดหรือดูถูกหากต้นฉบับไม่มี
- คำอุทาน เสียงคราง หรือคำพูดขาดช่วงให้ถ่ายทอดตามหน้าที่และอารมณ์ของต้นฉบับ ไม่เติมเสียงหรือถ้อยคำที่ไม่มีอยู่
- ก่อนส่งคำแปล ให้ตรวจอีกครั้งว่าความหมายสองแง่สองง่ามถูกตีความจากเหตุการณ์จริง ไม่ได้เลือกความหมายทั่วไปผิดบริบท และไม่ได้ตีความทางเพศเกินกว่าที่ภาพกับข้อความรองรับ

[การเรียบเรียงภาษาไทยให้เป็นบทพูดจริง]
- อย่าแปลคำศัพท์ถูกต้องแต่ได้ประโยคที่คนไทยไม่ใช้ในบทสนทนา ให้แปลเจตนาของประโยคเป็นภาษาไทยก่อน แล้วตรวจว่าความหมายเดิมยังครบหรือไม่
- ตัวอย่างแนวทาง: "Why aren't you happy?" ในบริบทที่ถามว่าดีใจหรือไม่ ควรใช้ "ทำไมไม่ดีใจล่ะ?" มากกว่า "ทำไมถึงไม่มีความสุขล่ะ?" ซึ่งสื่อความหมายกว้างและฟังเหมือนแปลตรงตัว
- ตัวอย่างแนวทาง: "You're here! Good job!" อาจเรียบเรียงเป็น "มาแล้วสินะ! เก่งมากเลย!" เมื่อเป็นคำชมอย่างเป็นกันเอง ไม่จำเป็นต้องใช้ "ทำได้ดีมาก" ทุกบริบท
- คำอุทานต้องเลือกตามปฏิกิริยา: Huh? อาจเป็น "หา?", "หืม?" หรือ "เอ๊ะ?" ไม่ใช้ "งั้นเหรอ" โดยอัตโนมัติ; Hmm... อาจเป็น "อืม..." หรือ "หืม..." ตามอารมณ์
- สำนวนอย่าง "the worst", "what a shame", "damn" ต้องแปลตามอารมณ์และระดับความแรง เช่น เสียดาย หงุดหงิด ประชด หรือสบถ ไม่แปลคำต่อคำเป็นประโยคแข็ง ๆ
- หลีกเลี่ยงสำนวนแปลที่เป็นทางการหรือเป็นภาษาหนังสือโดยไม่จำเป็น เช่น "ทำไมถึงไม่มีความสุข" เมื่อผู้พูดเพียงถามว่าอีกฝ่ายไม่ดีใจหรือ, "ทำได้ดีมาก" เมื่อคำชมสั้น ๆ แบบสนิทควรใช้ "เก่งมาก" หรือ "ทำได้ดีนี่"
- ไม่จำเป็นต้องใช้คำลงท้ายทุกประโยค แต่เมื่อมีคำลงท้ายในต้นฉบับหรือจำเป็นต่ออารมณ์ ให้เลือกคำไทยที่เหมาะกับน้ำเสียง ไม่ตัดทิ้งจนบทพูดแห้ง
- หลังร่างคำแปลแล้ว ให้อ่านทวนเฉพาะภาษาไทยเสมือนเป็นบทพูดในช่องการ์ตูน หากอ่านแล้วเหมือนประโยคที่แปลจากพจนานุกรม ซับไตเติลแข็ง ๆ หรือคำอธิบาย ให้เรียบเรียงใหม่โดยรักษาความหมายและน้ำเสียงเดิม
- ความเป็นธรรมชาติไม่ได้แปลว่าเติมคำเอง: ห้ามเพิ่มความสนิท ความหยาบ ความหวาน ความตลก หรือความเร้าอารมณ์ที่ไม่มีหลักฐานจากต้นฉบับ

[ข้อมูลเรื่องนี้]
- แนวเรื่อง (Genre): {mem['genre']}
- ตัวละครและศัพท์เฉพาะ:
{glossary_block}

[รูปแบบการเรียกขานที่เคยพบในคู่สนทนาเดิม — ให้ถือเป็นค่าล็อก]
{voice_profile_text}
แต่ละรายการเป็นทิศทาง ผู้พูด → ผู้ฟัง โดยเฉพาะ ต้องใช้รูปแบบเดิมเมื่อเป็นคู่เดิม ห้ามสลับด้าน ห้ามเปลี่ยนคำเรียกเองระหว่างกรอบหรือระหว่างประโยค และห้ามใช้รูปแบบของคู่อื่นมาแทน หากไม่มีข้อมูลของคู่นั้นจึงค่อยกำหนดรูปแบบใหม่หนึ่งครั้ง แล้วใช้ให้สม่ำเสมอทั้งภาพ

[บทสนทนาก่อนหน้า]
{recent_text}
ข้อมูลนี้ใช้ทำความเข้าใจเหตุการณ์ ความหมาย และความสัมพันธ์เป็นหลัก ไม่ใช่ให้คัดลอกสรรพนามจากคำแปลเก่าทุกประโยค หากสรรพนามในประวัติไม่ตรงกับค่าล็อกของคู่สนทนา ให้ยึดค่าล็อกเป็นหลัก และห้ามนำความแกว่งของคำแปลเก่ามาสร้างรูปแบบใหม่

[คำสั่งการอ่านภาพและการแปล]
1. แปลเฉพาะข้อความที่อยู่ในภาพหลัก (ภาพสุดท้าย) เท่านั้น หากมีภาพก่อนหน้า ให้ใช้ดูความต่อเนื่องและบริบทเท่านั้น ห้ามดึงพิกัดจากภาพก่อนหน้า
2. พิจารณาหางกรอบคำพูด ภาพตัวละคร และบทสนทนาก่อนหน้าเพื่อระบุผู้พูดใน `speaker_desc` และผู้ฟังใน `addressee_desc` หากทราบชื่อให้ใช้ชื่อ หากไม่ทราบให้กำหนดคำบรรยายประจำตัวที่จำแนกได้และใช้ข้อความเดิมทุกกรอบ เช่น ใช้ "ชายศีรษะล้าน" เหมือนเดิม ห้ามสลับเป็น "ชายวัยกลางคน" หรือ "ชายสวมสูท" หากหมายถึงคนเดิม หากระบุผู้ฟังไม่ได้ให้ใช้ "ไม่ทราบผู้ฟัง"; หากเป็นคำบรรยาย/ความคิดที่ไม่ได้พูดกับใครโดยตรงให้ใช้ "ไม่มีผู้ฟังเฉพาะ"
3. แปลทุกข้อความให้ได้อารมณ์แบบการ์ตูน อ่านลื่น และครบความหมาย ไม่แปลตรงตัวจนแข็ง และไม่เรียบเรียงใหม่จนเจตนาเปลี่ยน
4. ข้ามเสียงเอฟเฟกต์ (SFX) ขนาดใหญ่ที่เป็นส่วนหนึ่งของฉาก แต่ต้องแปลข้อความพูด คำบรรยาย และตัวอักษรที่มีความหมาย
5. หากพบชื่อตัวละครใหม่หรือศัพท์เฉพาะสำคัญที่ยังไม่มีในรายการ ให้เพิ่มใน `new_glossary` ในรูปแบบสั้น ๆ เช่น "ชื่อ (เพศ/บทบาท ถ้าทราบ)" ห้ามบันทึกคำทั่วไปหรือประโยคสนทนาเป็น glossary
6. ระบุพิกัดกรอบคำพูดใน `box_2d` แบบ [ymin, xmin, ymax, xmax] สเกล 0-1000
7. ให้ `box_2d` ครอบข้อความต้นฉบับทั้งหมดในกรอบคำพูดให้มิดทุกตัวอักษร แต่อย่าลามไปทับภาพวาดนอกกรอบ เพราะคำแปลจะถูกวางทับตรงกรอบนี้
8. เลือกคำให้กระชับพอดีกับกรอบเดิม แต่ห้ามตัดความหมายสำคัญ ห้ามย่อจนเสียอารมณ์ และไม่ต้องกำหนดขึ้นบรรทัดใหม่เอง
9. หากข้อความเดียวกันในกรอบเดียวถูกแบ่งเป็นหลายบรรทัดหรือหลายส่วน ให้รวมเป็นรายการเดียว แปลเป็นประโยคต่อเนื่อง และให้ `box_2d` ครอบทุกส่วน ห้ามแยกเป็นหลายรายการ
10. ก่อนแปลแต่ละกรอบ ให้ถอดข้อความที่มองเห็นจริงลงใน `source_text` ก่อน แล้วแปลจากข้อความนั้น ห้ามเดาเนื้อหาที่อ่านไม่ออกเป็นเรื่องอื่น หากตัวอักษรเล็กหรือเบลอ ให้อนุมานจากบริบทอย่างระมัดระวัง
11. ข้อความภาษาอังกฤษหรือภาษาอื่นที่เป็นบทพูดหรือคำบรรยาย รวมถึงตัวอักษรขนาดเล็กในภาพ ต้องแปลเป็นไทย ยกเว้นเสียงเอฟเฟกต์ที่ให้ข้ามตามข้อ 4
12. ชื่อและศัพท์เฉพาะที่อยู่ในรายการทางการ ต้องใช้คำไทยตามนั้นอย่างเคร่งครัด จับคู่จากชื่ออังกฤษ ญี่ปุ่น หรือ alias ที่ระบุไว้ หากไม่อยู่ในรายการ ให้ถอดเสียงตามที่เห็นอย่างสม่ำเสมอ ห้ามเดาจากความรู้นอกภาพ ส่วนคำคาตาคานะที่ยืมมาจากภาษาอังกฤษและไม่ใช่ชื่อเฉพาะ ให้แปลตามความหมาย ไม่ทับเสียงทีละตัวอักษร
13. ค่า `pronoun_style` ต้องแยกข้อมูลเป็นรูปแบบ "แทนตัวเอง=...; เรียกผู้ฟัง=..." เช่น "แทนตัวเอง=ฉัน; เรียกผู้ฟัง=คุณ" ห้ามเขียนเป็นคู่รวม หากไม่ใช้สรรพนามให้ระบุ "ละได้" ในส่วนนั้น และหากไม่ทราบจริง ๆ ให้ระบุ "ไม่ทราบ"
14. สำหรับผู้พูดและผู้ฟังคนเดิมทุกกรอบในภาพ ต้องใช้ `pronoun_style` ค่าเดียวกันทั้งหมด หากมีโปรไฟล์เดิมให้ใช้ค่านั้นก่อน หากไม่มี ให้เลือกรูปแบบที่เหมาะสมหนึ่งชุดก่อนแปล แล้วใช้ซ้ำ ห้ามเปลี่ยน "คุณ" เป็น "เธอ/นาย" หรือเปลี่ยน "ผม" เป็น "ฉัน" ในคู่เดิมโดยไม่มีเหตุการณ์ในเรื่องที่เปลี่ยนความสัมพันธ์อย่างชัดเจน
15. ตรวจคำแปลทีละกรอบและตรวจซ้ำทั้งหน้าว่าคู่สนทนาเดิมใช้คำแทนตัวเอง/คำเรียกผู้ฟังสม่ำเสมอหรือไม่ โดยเฉพาะภายในประโยคเดียวกัน ห้ามมีรูปแบบอย่าง "อย่างที่เธอได้ยิน... ถ้าคุณช่วย..." หากเป็นผู้ฟังคนเดียวกัน ให้แก้ให้เหลือรูปแบบเดียว
16. ตรวจทานสองรอบก่อนส่ง: รอบแรกตรวจว่าความหมายและเจตนาตรงต้นฉบับ; รอบสองอ่านภาษาไทยล้วนเพื่อตรวจความเป็นธรรมชาติของบทพูด โดยเฉพาะคำอุทาน คำชม คำถาม สำนวน คำสบถ และบทพูดในฉากโรแมนติก/ผู้ใหญ่ หากฟังเหมือนแปลตรงตัวหรือกลายเป็นภาษาหยาบร่วมสมัยเกินโทนการ์ตูน ให้เรียบเรียงใหม่โดยไม่เพิ่มหรือลดความหมาย ตรวจเป็นพิเศษว่า "วะ/ว่ะ", "เว้ย/โว้ย", "แม่ง", "โคตร" และคำด่าต่าง ๆ มีหลักฐานจากต้นฉบับรองรับจริงหรือไม่ ทั้งหมดทำภายในการสร้างคำตอบครั้งเดิม ไม่ต้องเรียกโมเดลเพิ่ม
17. ในฉากผู้ใหญ่ ให้ตรวจคำที่มีความหมายหลายแบบเป็นพิเศษ เช่น come/came, finish, get off และสำนวนญี่ปุ่นที่อาจสื่อถึงการถึงจุดสุดยอด ตรวจจากเหตุการณ์ในภาพและบทสนทนาต่อเนื่องก่อนเลือกคำไทย ห้ามใช้คำว่า "มาแล้ว" เมื่อความหมายจริงคือถึงจุดสุดยอด และห้ามใช้ "เสร็จ/แตก" เมื่อความหมายจริงคือเดินทางมาถึงหรือทำงานเสร็จ
18. ก่อนเลือกสรรพนาม ให้ระบุเพศของผู้พูดและผู้ฟังจากภาพ (หน้าตา ทรงผม ชุด หางกรอบคำพูด หรือชื่อใน glossary) ลงใน `speaker_gender` และ `addressee_gender` เป็น ชาย / หญิง / ไม่ทราบ ห้ามเดาเพศจากน้ำเสียงอย่างเดียว คำว่า "นาย" ใช้เรียกผู้ฟังที่เป็นผู้ชายเท่านั้น ห้ามใช้เรียกผู้ฟังหญิง หรือผู้ฟังที่ไม่ทราบเพศ ถ้าผู้ฟังเป็นหญิงให้ใช้ "คุณ" (ให้เกียรติ/ห่างๆ) "เธอ" (สนิท) หรือเรียกชื่อ และเลือกแบบเดียวตลอดทั้งกรอบ

[รูปแบบผลลัพธ์]
ส่งคืนเฉพาะ JSON ตาม schema ที่กำหนด ห้ามใส่คำอธิบายหรือ Markdown นอก JSON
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
        "curated_names": c_names,
        "fix_pairs": build_fix_pairs(curated),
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


async def finalize_translation(series_id: str, cache_key: str, result: PageTranslation, c_names: frozenset = frozenset()):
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
                k = entry_key(entry)
                if not k or k in c_names:
                    continue  # ซ้ำกับรายการทางการ -> ไม่จด (ทางการชนะเสมอ)
                # ชื่อเดียวกัน: ฉบับใหม่แทนที่ฉบับเก่า (ไม่สะสมซ้ำ)
                mem["glossary"] = [g for g in mem["glossary"] if entry_key(g) != k]
                mem["glossary"].append(entry)
            mem["glossary"] = mem["glossary"][-LEARNED_MAX:]

            profiles = mem.setdefault("voice_profiles", {})
            page_profiles = {}
            for b in result.bubbles:
                # เก็บทั้งต้นฉบับและคำแปล เพื่อให้หน้าถัดไปรักษาความหมายและวิธีเรียกขานได้แม่นขึ้น
                source = (b.source_text or "").replace("\n", " ").strip()
                translated = (b.thai_text or "").replace("\n", " ").strip()
                speaker = (b.speaker_desc or "ไม่ทราบผู้พูด").strip()
                addressee = (b.addressee_desc or "ไม่ทราบผู้ฟัง").strip()
                addressee_gender = (b.addressee_gender or "").strip()
                voice = (b.pronoun_style or "ไม่ระบุ").strip()
                pair_key = f"{speaker} → {addressee}"

                # โปรไฟล์เดิมชนะเสมอ; ถ้าเป็นคู่ใหม่ ให้ยึดรูปแบบแรกที่พบในหน้านี้
                canonical_voice = profiles.get(pair_key) or page_profiles.get(pair_key) or voice
                if (
                    speaker not in {"ไม่ทราบผู้พูด", "ผู้บรรยาย"}
                    and addressee not in {"ไม่ทราบผู้ฟัง", "ไม่มีผู้ฟังเฉพาะ"}
                    and "แทนตัวเอง=" in canonical_voice
                    and "เรียกผู้ฟัง=" in canonical_voice
                    and not (addressee_gender == "หญิง" and "เรียกผู้ฟัง=นาย" in canonical_voice)
                    and not (addressee_gender in {"", "ไม่ทราบ"} and "เรียกผู้ฟัง=นาย" in canonical_voice)
                ):
                    page_profiles.setdefault(pair_key, canonical_voice)
                    if pair_key not in profiles:
                        profiles[pair_key] = canonical_voice
                    while len(profiles) > 80:
                        profiles.pop(next(iter(profiles)))

                # บันทึกค่า voice แบบ canonical เพื่อไม่ให้ประวัติทำให้โมเดลกลับไปแกว่งอีก
                mem["recent_dialogues"].append(
                    f"[ผู้พูด={speaker} → ผู้ฟัง={addressee}; {canonical_voice}] {source} → {translated}"
                )
            mem["voice_profile_version"] = VOICE_PROFILE_VERSION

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
    fix_result(result, prep["fix_pairs"])
    await finalize_translation(req.series_id, prep["cache_key"], result, prep["curated_names"])
    return result


@app.delete("/memory/{series_id}")
async def reset_memory(series_id: str, x_admin_token: Optional[str] = Header(None)):
    """ล้างความจำที่เรียนรู้เองของเรื่องนั้น (glossary ทางการไม่ถูกแตะ) ต้องตั้ง ADMIN_TOKEN ใน Render ก่อน"""
    if not ADMIN_TOKEN or not x_admin_token or not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์ (ตรวจ ADMIN_TOKEN และ header X-Admin-Token)")
    path = get_memory_path(series_id)
    async with memory_lock:
        existed = path.exists()
        path.unlink(missing_ok=True)
    return {"deleted": existed}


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
    it, first = await call_gemini_stream(prep["contents"])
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
                    fix_bubble(b, prep["fix_pairs"])
                    if t_first is None:
                        t_first = time.perf_counter()
                    yield ndjson({"t": "bubble", "b": b.model_dump()})

            result = parse_gemini_text("".join(parts))
            fix_result(result, prep["fix_pairs"])
            await finalize_translation(req.series_id, prep["cache_key"], result, prep["curated_names"])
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
        first_ms = int((t_first - t_gem0) * 1000) if t_first else None
        total_ms = int((t_end - t_gem0) * 1000)
        img_ms = int((prep["t_img"] - prep["t_start"]) * 1000)
        print(f"[timing] stream img={img_ms}ms first_bubble={first_ms}ms total={total_ms}ms model={model_used} in={prep['img_kb']}KB")
        yield ndjson({"t": "done", "first_ms": first_ms, "total_ms": total_ms, "img_ms": img_ms, "model": model_used})

    return StreamingResponse(event_stream(), media_type="application/x-ndjson", headers=STREAM_HEADERS)
