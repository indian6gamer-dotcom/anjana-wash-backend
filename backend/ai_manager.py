import base64
import hashlib
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from PIL import Image

logger = logging.getLogger(__name__)

IST_OFFSET = timedelta(hours=5, minutes=30)
DEFAULT_GROQ_VISION_MODEL = "qwen/qwen3.8-27b"
DEFAULT_GROQ_TEXT_MODEL = "qwen/qwen3.8-27b"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"

# Cache AI photo analysis for 20 mins per image hash so Register -> Booking only uses 1 Groq call per car
VERIFIED_PHOTO_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def now_ist_dt() -> datetime:
    return (datetime.now(timezone.utc) + IST_OFFSET).replace(tzinfo=None)


def normalize_vehicle_number(v_num: Optional[str]) -> str:
    if not v_num:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "", v_num).upper()


def is_body_wash_service(service_name: str, category_id: str = "") -> bool:
    name_l = (service_name or "").strip().lower()
    if "body wash" in name_l or "bodywash" in name_l or "body_wash" in name_l:
        return True
    # Bike / Scooter has no "Body Wash" service; its base Foam/Full wash (without diesel spray) is the free 5th wash
    if (category_id or "").strip().lower() in ("bike", "scooter"):
        has_wash = "foam wash" in name_l or "full wash" in name_l or "fullwash" in name_l
        has_diesel = "diesel" in name_l or "disel" in name_l
        if has_wash and not has_diesel:
            return True
    return False


def is_qualifying_loyalty_wash(service_name: str) -> bool:
    """Only Body Wash or Full Wash counts toward the 4-wash loyalty cycle (not Water wash / Outside / Vacuum / etc.)."""
    name_l = (service_name or "").strip().lower()
    return (
        "body wash" in name_l
        or "bodywash" in name_l
        or "body_wash" in name_l
        or "full wash" in name_l
        or "fullwash" in name_l
        or "full_wash" in name_l
    )


VALID_LEAF_CATEGORY_IDS = {
    "small_car", "xuv", "7seater",
    "auto", "ape_auto", "tt", "tractor",
    "tata_ace", "bolero_leyland", "bike", "jcb",
}
CAR_SUBCATEGORIES = {"small_car", "xuv", "7seater"}
UNCERTAIN_WORDS = (
    "unsure", "uncertain", "not sure", "hard to tell", "ambiguous",
    "could be", "might be", "possibly", "mixed", "unclear", "cannot confirm",
)


def _resolve_certain_category(ai_result: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], bool, bool]:
    """Return (category_id, parent_id, is_200_percent_certain, is_car_200_percent_certain) ONLY when AI has zero confusion."""
    conf = (ai_result.get("category_confidence") or "").strip().lower()
    car_conf = (ai_result.get("car_confidence") or "").strip().lower()
    cat_id = (ai_result.get("detected_category_id") or "").strip().lower()
    ai_type = (ai_result.get("vehicle_type") or "").strip().lower()
    reason = (ai_result.get("reason") or "").strip().lower()

    # Combine bike & scooter into single "bike" (Bike / Scooter) category
    if cat_id == "scooter":
        cat_id = "bike"
    if ai_type == "scooter":
        ai_type = "bike"

    has_uncertainty = any(w in reason for w in UNCERTAIN_WORDS)
    if has_uncertainty:
        return None, None, False, False

    # Check if AI is 200% sure it is a Car (so user goes straight to Car Size picker)
    is_car_certain = (
        ai_type == "car"
        and (conf == "certain" or car_conf == "certain")
        and (not cat_id or cat_id in CAR_SUBCATEGORIES)
    )

    if conf != "certain" or cat_id not in VALID_LEAF_CATEGORY_IDS:
        return (None, "car", False, True) if is_car_certain else (None, None, False, False)

    if ai_type == "bike" and cat_id != "bike":
        return None, None, False, False
    if ai_type == "car" and cat_id not in CAR_SUBCATEGORIES:
        return None, None, False, False
    if ai_type == "auto" and cat_id not in ("auto", "ape_auto"):
        return None, None, False, False
    if ai_type == "commercial" and cat_id not in ("tt", "tractor", "tata_ace", "bolero_leyland", "jcb", "ape_auto"):
        return None, None, False, False

    parent_id = "car" if cat_id in CAR_SUBCATEGORIES else None
    return cat_id, parent_id, True, bool(parent_id == "car" or is_car_certain)


def compute_image_fingerprints(base64_str: str) -> Tuple[str, str]:
    raw_b64 = base64_str.split(",", 1)[1] if "," in base64_str else base64_str
    img_bytes = base64.b64decode(raw_b64)
    sha256_hash = hashlib.sha256(img_bytes).hexdigest()

    try:
        img = Image.open(io.BytesIO(img_bytes)).convert("L")
        img = img.resize((9, 8), Image.Resampling.LANCZOS)
        pixels = list(img.getdata())
        diff = []
        for row in range(8):
            for col in range(8):
                diff.append("1" if pixels[row * 9 + col] > pixels[row * 9 + col + 1] else "0")
        dhash_val = f"{int(''.join(diff), 2):016x}"
    except Exception as ex:
        logger.warning(f"Error computing dHash: {ex}")
        dhash_val = sha256_hash[:16]

    return sha256_hash, dhash_val


def hamming_distance(hex1: str, hex2: str) -> int:
    try:
        return bin(int(hex1, 16) ^ int(hex2, 16)).count("1")
    except Exception:
        return 64


def shrink_photo_for_storage(base64_str: Optional[str], max_dim: int = 480, quality: int = 55) -> Optional[str]:
    """Compress uploaded Base64 photos down to ~15-25 KB before DB storage so 512MB free tier never fills up."""
    if not base64_str or len(base64_str) < 200:
        return base64_str
    try:
        raw_b64 = base64_str.split(",", 1)[1] if "," in base64_str else base64_str
        img_bytes = base64.b64decode(raw_b64)
        img = Image.open(io.BytesIO(img_bytes))
        if img.mode in ("RGBA", "P", "LA"):
            img = img.convert("RGB")
        elif img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        shrunk_b64 = base64.b64encode(out.getvalue()).decode("ascii")
        # Only swap if actually smaller than original
        if len(shrunk_b64) < len(raw_b64):
            return f"data:image/jpeg;base64,{shrunk_b64}"
    except Exception as ex:
        logger.warning(f"Photo shrink skipped: {ex}")
    return base64_str


async def get_cluster_storage_stats(db, mongo_client=None) -> Dict[str, Any]:
    """Read live MongoDB Atlas free-tier usage (512 MB shared cluster limit)."""
    limit_mb = 512.0
    db_data_mb = 0.0
    db_storage_mb = 0.0
    cluster_data_mb = 0.0
    cluster_storage_mb = 0.0
    bookings_count = 0

    try:
        bookings_count = await db.bookings.count_documents({})
        stats = await db.command("dbStats")
        db_data_mb = round(stats.get("dataSize", 0) / (1024 * 1024), 2)
        db_storage_mb = round(stats.get("storageSize", 0) / (1024 * 1024), 2)
        cluster_data_mb = db_data_mb
        cluster_storage_mb = db_storage_mb

        if mongo_client is not None:
            total_d = 0.0
            total_s = 0.0
            for name in ("anjana_wash", "anjana_wash_test"):
                try:
                    st = await mongo_client.get_database(name).command("dbStats")
                    total_d += st.get("dataSize", 0)
                    total_s += st.get("storageSize", 0)
                except Exception:
                    pass
            if total_s > 0:
                cluster_data_mb = round(total_d / (1024 * 1024), 2)
                cluster_storage_mb = round(total_s / (1024 * 1024), 2)
    except Exception as ex:
        logger.warning(f"Storage stats unavailable: {ex}")

    pct = round(min(100.0, (cluster_storage_mb / limit_mb) * 100.0), 1)
    return {
        "limit_mb": limit_mb,
        "db_data_mb": db_data_mb,
        "db_storage_mb": db_storage_mb,
        "cluster_data_mb": cluster_data_mb,
        "cluster_storage_mb": cluster_storage_mb,
        "usage_percent": pct,
        "bookings_count": bookings_count,
        "safe_status": "healthy" if cluster_storage_mb < 350 else ("warning" if cluster_storage_mb < 440 else "critical"),
    }


async def enforce_free_tier_storage_guard(db, mongo_client=None) -> Dict[str, Any]:
    """Keep MongoDB Atlas M0 free tier safely below 512 MB without deleting text wash records or photo hashes."""
    now_ist = now_ist_dt()
    thirty_two_days_ago = (now_ist - timedelta(days=32)).isoformat()
    seven_days_ago = (now_ist - timedelta(days=7)).isoformat()
    one_day_ago = (now_ist - timedelta(hours=24)).isoformat()
    actions: List[str] = []

    try:
        # 0. Trim expired RAM photo cache (>20 min)
        import time as _time
        cutoff_ts = _time.time() - 1200
        expired_keys = [k for k, v in list(VERIFIED_PHOTO_CACHE.items()) if v[0] < cutoff_ts]
        for k in expired_keys:
            VERIFIED_PHOTO_CACHE.pop(k, None)

        # 1. Worker cash selfies only needed for 7 days
        res_w = await db.bookings.update_many(
            {"created_at": {"$lt": seven_days_ago}, "worker_photo": {"$nin": ["", None]}},
            {"$set": {"worker_photo": ""}},
        )
        if getattr(res_w, "modified_count", 0):
            actions.append(f"Cleared {res_w.modified_count} worker photos >7d")

        # 2a. Non-loyalty vehicle photos (Water / Outside / Vacuum etc.) cleared after 7 days
        res_non_loy = await db.bookings.update_many(
            {
                "created_at": {"$lt": seven_days_ago},
                "vehicle_photo": {"$nin": ["", None]},
                "service_name": {"$not": {"$regex": "body[_ ]?wash|full[_ ]?wash", "$options": "i"}},
            },
            {"$set": {"vehicle_photo": ""}},
        )
        if getattr(res_non_loy, "modified_count", 0):
            actions.append(f"Cleared {res_non_loy.modified_count} non-loyalty photos >7d")

        # 2b. Body/Full wash photos kept 32 days (full 30-day cycle + 2d buffer); hashes & wash records stay forever
        res_v = await db.bookings.update_many(
            {"created_at": {"$lt": thirty_two_days_ago}, "vehicle_photo": {"$nin": ["", None]}},
            {"$set": {"vehicle_photo": ""}},
        )
        if getattr(res_v, "modified_count", 0):
            actions.append(f"Cleared {res_v.modified_count} vehicle photos >32d")

        # 3. Delete ALL abandoned pending / failed payment drafts older than 24 hours
        res_d = await db.bookings.delete_many(
            {
                "created_at": {"$lt": one_day_ago},
                "payment_status": {"$in": ["pending", "failed"]},
            }
        )
        if getattr(res_d, "deleted_count", 0):
            actions.append(f"Purged {res_d.deleted_count} pending/failed drafts >24h")

        # 4. Cap fraud audit logs to newest 200
        try:
            old_logs = await db.ai_audit_logs.find({}, {"_id": 1}).sort("created_at", -1).skip(200).to_list(1000)
            if old_logs:
                ids = [x["_id"] for x in old_logs]
                await db.ai_audit_logs.delete_many({"_id": {"$in": ids}})
                actions.append(f"Trimmed {len(ids)} old audit logs")
        except Exception:
            pass

        # 5. Hard Free-Tier Safety Cap: if live data > 220 MB (or allocated > 380 MB), trim oldest vehicle photos early
        stats = await get_cluster_storage_stats(db, mongo_client)
        if stats["cluster_data_mb"] > 220 or stats["cluster_storage_mb"] > 380:
            for trim_days in (21, 14, 7, 3, 1):
                cutoff = (now_ist - timedelta(days=trim_days)).isoformat()
                res_trim = await db.bookings.update_many(
                    {"created_at": {"$lt": cutoff}, "vehicle_photo": {"$nin": ["", None]}},
                    {"$set": {"vehicle_photo": ""}},
                )
                if getattr(res_trim, "modified_count", 0):
                    actions.append(f"Safety-trimmed {res_trim.modified_count} photos >{trim_days}d")
                stats = await get_cluster_storage_stats(db, mongo_client)
                if stats["cluster_data_mb"] <= 200:
                    break
    except Exception as ex:
        logger.error(f"Free-tier storage guard error: {ex}")
        stats = await get_cluster_storage_stats(db, mongo_client)

    return {"actions": actions, "stats": stats}


async def get_ai_settings(db) -> Dict[str, Any]:
    cfg = None
    try:
        cfg = await db.config.find_one({"_id": "ai_settings"}, {"_id": 0})
    except Exception:
        cfg = None

    cfg = cfg or {}
    return {
        "groq_api_key": cfg.get("groq_api_key") or os.environ.get("GROQ_API_KEY", ""),
        "gemini_api_key": cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", ""),
        "ollama_base_url": cfg.get("ollama_base_url") or os.environ.get("OLLAMA_BASE_URL", ""),
        "cooldown_hours": max(2, int(cfg.get("cooldown_hours") or 2)),
        "strict_duplicate_photo": bool(cfg.get("strict_duplicate_photo", True)),
        "strict_ai_block": bool(cfg.get("strict_ai_block", True)),
        "strict_plate_match": bool(cfg.get("strict_plate_match", True)),
        "strict_vehicle_consistency": bool(cfg.get("strict_vehicle_consistency", True)),
        "offer_enabled": bool(cfg.get("offer_enabled", True)),
        "security_enabled": bool(cfg.get("security_enabled", True)),
        "proxy_enabled": bool(cfg.get("proxy_enabled", False)),
    }


def _extract_json_block(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if "```" in cleaned:
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
        if m:
            cleaned = m.group(1)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except Exception:
            return None
    return None


async def _call_groq_vision(
    api_key: str, data_url: str, entered_plate: str, selected_category: str
) -> Optional[Dict[str, Any]]:
    prompt = (
        "You are an AI vehicle security inspector & license plate reader for Anjana Wash car wash station.\n"
        f"Selected category (if known): '{selected_category or 'unspecified'}'.\n"
        "Inspect the uploaded photo carefully and respond ONLY with valid JSON containing these exact keys:\n"
        "{\n"
        '  "is_vehicle": true or false (true ONLY if a real physical car, bike, scooter, auto, truck, tractor, or JCB is clearly shown; false for selfies, blank walls, screenshots, or unrelated objects),\n'
        '  "vehicle_type": "car" | "bike" | "scooter" | "auto" | "commercial" | "none",\n'
        '  "vehicle_color": "single basic color word e.g. white, black, silver, grey, red, blue, green, yellow, brown, orange",\n'
        '  "vehicle_description": "brief color and vehicle model/body e.g. White Skoda Superb or Black Pulsar Bike",\n'
        '  "detected_plate": "carefully read EXACT license plate characters printed on the physical plate in UPPERCASE with NO spaces or dashes (e.g. KA24CE2008 or MH20DY2366). Return empty string ONLY if plate is missing/unreadable.",\n'
        '  "detected_category_id": "EXACT id ONLY if 200% certain, otherwise empty string: small_car (hatchback/small sedan like Alto/Swift/i10/Dzire), xuv (compact SUV like Creta/Nexon/Brezza/Seltos/Thar), 7seater (Innova/Ertiga/Scorpio/Fortuner/MUV), auto (passenger auto rickshaw), ape_auto (cargo goods auto), tt (Tempo Traveller minibus), tractor, tata_ace (mini truck/Chhota Hathi), bolero_leyland (Bolero Pik-Up / Leyland Dost), bike (ANY motorcycle OR scooter like Royal Enfield/Pulsar/Activa/Jupiter), jcb, or \'\'",\n'
        '  "category_confidence": "certain" ONLY if you are 200% sure of the exact detected_category_id with zero visual doubt or confusion, otherwise "uncertain",\n'
        '  "car_confidence": "certain" ONLY if you are 200% sure the vehicle is a 4-wheeler passenger Car (even if exact car size is unclear), otherwise "uncertain",\n'
        '  "is_screenshot_or_fake": true or false (true if photo is taken of a phone/laptop screen, monitor, printed paper photo, stock photo, or shows a fake paper/taped-on proxy plate),\n'
        '  "is_ai_generated": true or false (true if image is AI-generated, CGI, synthetic 3D render, or generated by Midjourney/DALL-E/ChatGPT/Gemini/Flux/Stable Diffusion — look closely for hyper-smooth plastic lighting, deformed wheels/spokes/badges, impossible reflections, garbled background text/plates, or Gemini/AI star watermarks; false ONLY for genuine real-world photographs),\n'
        '  "reason": "short 1-sentence explanation"\n'
        "}"
    )
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": DEFAULT_GROQ_VISION_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        "temperature": 0.1,
        "max_tokens": 350,
    }
    import asyncio
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions", headers=headers, json=body
                )
                if res.status_code == 200:
                    content = res.json()["choices"][0]["message"]["content"]
                    parsed = _extract_json_block(content)
                    if parsed:
                        parsed["provider"] = "groq-qwen3.8-27b"
                        return parsed
                elif res.status_code == 429 and attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                else:
                    logger.warning(f"Groq vision returned {res.status_code}: {res.text[:200]}")
                    break
        except Exception as ex:
            logger.warning(f"Groq vision error: {ex}")
            break
    return None


async def _call_gemini_vision(
    api_key: str, raw_b64: str, mime_type: str, entered_plate: str, selected_category: str
) -> Optional[Dict[str, Any]]:
    prompt = (
        "Inspect this photo for a car wash station.\n"
        f"Customer entered plate: '{entered_plate or 'UNKNOWN'}', category: '{selected_category}'.\n"
        "Return ONLY valid JSON with keys: is_vehicle (bool), vehicle_type (car/bike/scooter/auto/commercial/none), "
        "vehicle_description (color + body/model), detected_plate (no spaces, uppercase, or ''), "
        "detected_category_id (small_car/xuv/7seater/auto/ape_auto/tt/tractor/tata_ace/bolero_leyland/bike/jcb or ''), "
        "category_confidence ('certain' only if 200% sure else 'uncertain'), "
        "car_confidence ('certain' if 200% sure it is a Car else 'uncertain'), "
        "is_screenshot_or_fake (bool), is_ai_generated (bool - true if AI-generated/synthetic/CGI image), reason (1 short sentence)."
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{DEFAULT_GEMINI_MODEL}:generateContent?key={api_key}"
    body = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime_type, "data": raw_b64}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.post(url, json=body)
            if res.status_code == 200:
                text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
                parsed = _extract_json_block(text)
                if parsed:
                    parsed["provider"] = "gemini-2.5-flash"
                    return parsed
    except Exception as ex:
        logger.warning(f"Gemini vision error: {ex}")
    return None


async def _call_ollama_vision(
    ollama_url: str, raw_b64: str, entered_plate: str
) -> Optional[Dict[str, Any]]:
    if not ollama_url:
        return None
    prompt = (
        f"Is there a real vehicle in this image? Entered plate is {entered_plate}. "
        'Reply strictly in JSON: {"is_vehicle": true/false, "vehicle_type": "car/bike/auto/other/none", '
        '"vehicle_description": "color and vehicle", "detected_plate": "", "is_screenshot_or_fake": false, "is_ai_generated": false, "reason": "..."}'
    )
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            res = await client.post(
                f"{ollama_url.rstrip('/')}/api/generate",
                json={"model": "moondream", "prompt": prompt, "images": [raw_b64], "stream": False},
            )
            if res.status_code == 200:
                parsed = _extract_json_block(res.json().get("response", ""))
                if parsed:
                    parsed["provider"] = "ollama-local"
                    return parsed
    except Exception:
        pass
    return None


def _plates_conflict(entered: str, detected: str) -> bool:
    e = normalize_vehicle_number(entered)
    d = normalize_vehicle_number(detected)
    if not e or not d or len(d) < 5:
        return False
    if e in d or d in e:
        return False
    # Allow 1-character OCR confusion (e.g. O vs 0, B vs 8) if same length
    if len(e) == len(d):
        diffs = sum(1 for a, b in zip(e, d) if a != b)
        if diffs <= 2:
            return False
    # Check last 4 digits match
    e_digits = re.findall(r"\d{4}", e)
    d_digits = re.findall(r"\d{4}", d)
    if e_digits and d_digits and e_digits[-1] == d_digits[-1]:
        return False
    return True


def _categories_conflict(selected_cat: str, ai_type: str) -> bool:
    if not selected_cat or not ai_type or ai_type in ("none", "unknown", "other"):
        return False
    sc = selected_cat.lower()
    at = ai_type.lower()
    if sc == "others":
        return False
    if sc in ("bike", "scooter"):
        return at not in ("bike", "scooter")
    if sc in ("small_car", "xuv", "7seater", "car"):
        return at != "car"
    if sc == "auto":
        return at != "auto"
    if sc == "ape_auto":
        return at not in ("auto", "commercial")
    if sc in ("tt", "tractor", "tata_ace", "bolero_leyland", "jcb"):
        return at != "commercial"
    return False


async def _check_historical_vehicle_consistency(
    db, detected_plate: str, ai_type: str, ai_color: str, ai_desc: str, provider: str
) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """Reject cross-type swaps (e.g. bike plate reused on car) or blatant color swaps."""
    if not _is_valid_plate_format(detected_plate):
        return True, None, {}
    try:
        prev_cursor = db.bookings.find(
            {
                "vehicle_number": detected_plate,
                "$or": [{"payment_status": "paid"}, {"status": {"$in": ["queued", "completed"]}}],
            },
            {"_id": 0, "ai_description": 1, "ai_vehicle_type": 1, "category_id": 1},
        ).sort("created_at", -1).limit(3)
        prev_docs = await prev_cursor.to_list(3)
        for pdoc in prev_docs:
            p_type = (pdoc.get("ai_vehicle_type") or "").lower()
            p_desc = pdoc.get("ai_description") or ""
            p_cat = (pdoc.get("category_id") or "").lower()
            if p_type and ai_type and p_type != "none" and ai_type != "none":
                p_group = "bike" if p_type in ("bike", "scooter") else p_type
                a_group = "bike" if ai_type in ("bike", "scooter") else ai_type
                if p_group != a_group:
                    return (
                        False,
                        f"❌ Proxy Vehicle Swap Blocked! {detected_plate} was previously '{p_desc or p_type}', not a {ai_type}. / ❌ ಬೇರೆ ವಾಹನದ ಬದಲಾವಣೆ ಪತ್ತೆಯಾಗಿದೆ! {detected_plate} ಹಿಂದಿನ ದಾಖಲೆಯಲ್ಲಿ '{p_desc or p_type}' ಆಗಿತ್ತು.",
                        {"fraud_reason": "proxy_vehicle_swap", "ai_provider": provider},
                    )
            elif p_cat and _categories_conflict(p_cat, ai_type):
                return (
                    False,
                    f"❌ Proxy Vehicle Swap Blocked! {detected_plate} was previously registered as '{p_cat}', not a {ai_type}. / ❌ ಬೇರೆ ವಾಹನದ ಬದಲಾವಣೆ ಪತ್ತೆಯಾಗಿದೆ! {detected_plate} ಹಿಂದಿನ ದಾಖಲೆಯಲ್ಲಿ '{p_cat}' ಆಗಿತ್ತು.",
                    {"fraud_reason": "proxy_vehicle_swap", "ai_provider": provider},
                )
            if p_desc and _colors_strongly_conflict(p_desc, ai_color, ai_desc):
                return (
                    False,
                    f"❌ Proxy Vehicle Swap Blocked! {detected_plate} was previously '{p_desc}', but this looks like '{ai_desc}'. / ❌ ಬೇರೆ ಬಣ್ಣದ/ಮಾದರಿಯ ವಾಹನ ಪತ್ತೆಯಾಗಿದೆ! {detected_plate} ಹಿಂದಿನ ದಾಖಲೆಯಲ್ಲಿ '{p_desc}' ಆಗಿತ್ತು.",
                    {"fraud_reason": "proxy_color_swap", "ai_provider": provider},
                )
    except Exception as ex:
        logger.warning(f"Historical consistency check skipped: {ex}")
    return True, None, {}


def _is_valid_plate_format(plate: str) -> bool:
    p = normalize_vehicle_number(plate)
    if len(p) < 5 or len(p) > 13:
        return False
    return bool(re.search(r"[A-Z]", p) and re.search(r"\d", p))


def _colors_strongly_conflict(prev_desc: str, new_color: str, new_desc: str) -> bool:
    """Detect blatant color swaps (e.g., Red car claiming to be White car) while allowing lighting variations like white/silver/grey."""
    groups = {
        "red": "warm_red", "maroon": "warm_red", "orange": "warm_red",
        "blue": "cool_blue", "navy": "cool_blue",
        "green": "green",
        "yellow": "yellow", "gold": "yellow",
        "black": "dark",
        "white": "light", "silver": "light", "grey": "light", "gray": "light",
    }
    prev_l = (prev_desc or "").lower()
    new_l = f"{new_color or ''} {new_desc or ''}".lower()
    prev_g = {g for w, g in groups.items() if re.search(rf"\b{w}\b", prev_l)}
    new_g = {g for w, g in groups.items() if re.search(rf"\b{w}\b", new_l)}
    if prev_g and new_g and not (prev_g & new_g):
        return True
    return False


async def check_vehicle_reregistration_lock(
    db, vehicle_number: str, lock_hours: int = 2
) -> Tuple[bool, Optional[str]]:
    """Lock re-registration of the same vehicle number plate for lock_hours (minimum 2h) to prevent proxy bookings."""
    norm_vnum = normalize_vehicle_number(vehicle_number)
    effective_hours = max(2, int(lock_hours or 2))
    if not norm_vnum or norm_vnum in ("PENDING", "VEHICLE", "WALKIN"):
        return True, None

    now_ist = now_ist_dt()
    query = {
        "$or": [
            {"payment_status": "paid"},
            {"status": {"$in": ["queued", "completed"]}},
        ],
    }
    try:
        cursor = db.bookings.find(
            query,
            {"_id": 0, "vehicle_number": 1, "created_at": 1},
        ).sort("created_at", -1).limit(300)
        recent = await cursor.to_list(300)
    except Exception:
        recent = []

    for rec in recent:
        if normalize_vehicle_number(rec.get("vehicle_number", "")) != norm_vnum:
            continue
        b_dt = _parse_ist_iso(rec.get("created_at", ""), now_ist)
        elapsed = (now_ist - b_dt).total_seconds()
        if 0 <= elapsed < effective_hours * 3600:
            rem_secs = max(60, int(effective_hours * 3600 - elapsed))
            rem_h = rem_secs // 3600
            rem_m = (rem_secs % 3600 + 59) // 60
            if rem_m >= 60:
                rem_h += 1
                rem_m = 0
            if rem_h > 0 and rem_m > 0:
                wait_en = f"{rem_h}h {rem_m}m"
                wait_kn = f"{rem_h} ಗಂಟೆ {rem_m} ನಿಮಿಷ"
            elif rem_h > 0:
                wait_en = f"{rem_h}h"
                wait_kn = f"{rem_h} ಗಂಟೆ"
            else:
                wait_en = f"{rem_m} min"
                wait_kn = f"{rem_m} ನಿಮಿಷ"
            msg = (
                f"❌ Proxy Blocked! Vehicle {norm_vnum} was already registered recently. "
                f"Next registration is locked for {effective_hours} hours — please try again in {wait_en}. / "
                f"❌ ಪ್ರಾಕ್ಸಿ ತಡೆಗಟ್ಟಲಾಗಿದೆ! {norm_vnum} ವಾಹನವನ್ನು ಈಗಾಗಲೇ ನೋಂದಾಯಿಸಲಾಗಿದೆ. "
                f"{effective_hours} ಗಂಟೆಗಳವರೆಗೆ ಮರು-ನೋಂದಣಿ ಲಾಕ್ ಆಗಿದೆ — ದಯವಿಟ್ಟು {wait_kn} ನಂತರ ಮತ್ತೆ ಪ್ರಯತ್ನಿಸಿ."
            )
            return False, msg
    return True, None


async def verify_vehicle_photo_anti_cheat(
    db,
    vehicle_number: str,
    base64_photo: str,
    category_id: str = "",
    require_ai_plate: bool = True,
    photo_source: str = "uploaded",
    ai_metadata_hit: str = "",
) -> Tuple[bool, str, Dict[str, Any]]:
    norm_vnum = normalize_vehicle_number(vehicle_number)
    is_uploaded_photo = (photo_source or "uploaded").strip().lower() != "clicked"
    if not base64_photo:
        return False, "Please upload a live vehicle photo. / ದಯವಿಟ್ಟು ವಾಹನದ ಲೈವ್ ಫೋಟೋ ತೆಗೆಯಿರಿ.", {}

    settings = await get_ai_settings(db)
    # proxy_enabled=True means "Allow Proxy" (switch ON allows proxy; OFF blocks proxy)
    block_proxy = not bool(settings.get("proxy_enabled", False))
    sha256_hash, dhash_val = compute_image_fingerprints(base64_photo)

    # If owner turned OFF the Security System (via PIN 78920), bypass all photo/anti-cheat/AI blocks
    if not settings.get("security_enabled", True):
        meta = {
            "vehicle_photo_hash": sha256_hash,
            "vehicle_photo_dhash": dhash_val,
            "ai_verified": False,
            "ai_provider": "security-disabled",
            "ai_description": "",
            "ai_detected_plate": norm_vnum,
            "ai_vehicle_type": "",
            "is_ai_generated": False,
            "security_bypassed": True,
        }
        return True, "Photo accepted (Security check is OFF)", meta

    # Reject AI-generated metadata ONLY when uploaded and Proxy blocking is active (Allow Proxy is OFF)
    if block_proxy and is_uploaded_photo and ai_metadata_hit:
        return (
            False,
            f"❌ AI-Generated Image Detected! Please use a real photo of your physical vehicle. / ❌ AI ರಚಿಸಿದ ಫೋಟೋ ಕಂಡುಬಂದಿದೆ! ದಯವಿಟ್ಟು ನಿಮ್ಮ ವಾಹನದ ನಿಜವಾದ ಫೋಟೋವನ್ನು ಮಾತ್ರ ಬಳಸಿ.",
            {"fraud_reason": "ai_generated_metadata"},
        )

    mime_type = "image/jpeg"
    if "," in base64_photo:
        header, raw_b64 = base64_photo.split(",", 1)
        m = re.search(r"data:(image/[^;]+);", header)
        if m:
            mime_type = m.group(1)
        data_url = base64_photo
    else:
        raw_b64 = base64_photo
        data_url = f"data:{mime_type};base64,{raw_b64}"

    try:
        img_bytes = base64.b64decode(raw_b64)
        pil_img = Image.open(io.BytesIO(img_bytes))
        width, height = pil_img.size
    except Exception as ex:
        return False, f"Invalid image file: {ex} / ಅಮಾನ್ಯವಾದ ಫೋಟೋ ಫೈಲ್.", {}

    if width < 120 or height < 120:
        return (
            False,
            "❌ Photo resolution is too low. Please take a clear live photo of the vehicle. / ❌ ಫೋಟೋ ಸ್ಪಷ್ಟವಾಗಿಲ್ಲ. ದಯವಿಟ್ಟು ವಾಹನದ ಸ್ಪಷ್ಟವಾದ ಲೈವ್ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
            {},
        )

    try:
        extrema = pil_img.convert("L").getextrema()
        if extrema[1] - extrema[0] < 18:
            return (
                False,
                "❌ Blank or solid image detected. Please capture a real photo of your vehicle. / ❌ ಖಾಲಿ ಫೋಟೋ ಕಂಡುಬಂದಿದೆ. ದಯವಿಟ್ಟು ನಿಮ್ಮ ವಾಹನದ ನಿಜವಾದ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
                {},
            )
    except Exception:
        pass

    effective_vnum = "" if norm_vnum in ("", "PENDING", "VEHICLE") else norm_vnum

    # 1. Instant duplicate / re-used photo anti-cheat check against already-booked washes
    if block_proxy and settings.get("strict_duplicate_photo", True):
        paid_or_active = {"$or": [{"payment_status": "paid"}, {"status": {"$in": ["queued", "completed"]}}]}
        try:
            exact_hit = await db.bookings.find_one(
                {"vehicle_photo_hash": sha256_hash, **paid_or_active},
                {"_id": 0, "vehicle_number": 1},
            )
            if exact_hit:
                return (
                    False,
                    "❌ Duplicate Photo Detected! You cannot reuse an old photo. Please capture a fresh live photo. / ❌ ಹಳೆಯ ಫೋಟೋವನ್ನು ಮತ್ತೆ ಬಳಸುವಂತಿಲ್ಲ! ದಯವಿಟ್ಟು ಈಗಿನ ಹೊಸ ಲೈವ್ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
                    {"fraud_reason": "exact_duplicate_hash"},
                )
            past_cursor = db.bookings.find(
                {
                    "vehicle_photo_dhash": {"$exists": True, "$ne": None},
                    **paid_or_active,
                },
                {"_id": 0, "vehicle_number": 1, "vehicle_photo_hash": 1, "vehicle_photo_dhash": 1, "ai_description": 1},
            ).sort("created_at", -1).limit(500)
            past_records = await past_cursor.to_list(500)
        except Exception:
            past_records = []

        for rec in past_records:
            rec_sha = rec.get("vehicle_photo_hash", "")
            rec_dhash = rec.get("vehicle_photo_dhash", "")

            if rec_sha and rec_sha == sha256_hash:
                return (
                    False,
                    "❌ Duplicate Photo Detected! You cannot reuse an old photo. Please capture a fresh live photo. / ❌ ಹಳೆಯ ಫೋಟೋವನ್ನು ಮತ್ತೆ ಬಳಸುವಂತಿಲ್ಲ! ದಯವಿಟ್ಟು ಈಗಿನ ಹೊಸ ಲೈವ್ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
                    {"fraud_reason": "exact_duplicate_hash"},
                )
            if rec_dhash and hamming_distance(dhash_val, rec_dhash) <= 5:
                return (
                    False,
                    "❌ Re-used / Similar Photo Detected! Please take a fresh live photo from a new angle. / ❌ ಇದೇ ರೀತಿಯ ಹಳೆಯ ಫೋಟೋ ಕಂಡುಬಂದಿದೆ! ದಯವಿಟ್ಟು ಹೊಸ ಕೋನದಿಂದ ಲೈವ್ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
                    {"fraud_reason": "perceptual_duplicate_dhash"},
                )

    # 2. Check cached AI result for this exact photo hash (Register -> Payment flow uses only 1 AI call)
    import time as _time
    cached_entry = VERIFIED_PHOTO_CACHE.get(sha256_hash)
    if cached_entry and (_time.time() - cached_entry[0]) < 1200:
        cached_meta = dict(cached_entry[1])
        c_plate = cached_meta.get("ai_detected_plate", "")
        c_type = cached_meta.get("ai_vehicle_type", "")
        c_color = cached_meta.get("ai_vehicle_color", "")
        c_desc = cached_meta.get("ai_description", "")
        c_prov = cached_meta.get("ai_provider", "ai")
        if block_proxy and is_uploaded_photo and cached_meta.get("is_ai_generated"):
            return (
                False,
                "❌ AI-Generated / Fake Image Detected! Please upload or click a real photo of your physical vehicle. / ❌ AI ರಚಿಸಿದ ಅಥವಾ ನಕಲಿ ಫೋಟೋ ಕಂಡುಬಂದಿದೆ! ದಯವಿಟ್ಟು ನಿಮ್ಮ ವಾಹನದ ನಿಜವಾದ ಫೋಟೋವನ್ನು ಮಾತ್ರ ಬಳಸಿ.",
                {"fraud_reason": "ai_generated_image", "ai_provider": c_prov},
            )
        if require_ai_plate and not _is_valid_plate_format(c_plate):
            return (
                False,
                "❌ Number Plate Not Visible! Please take a clear front/rear photo showing the full plate. / ❌ ನಂಬರ್ ಪ್ಲೇಟ್ ಸ್ಪಷ್ಟವಾಗಿ ಕಾಣಿಸುತ್ತಿಲ್ಲ! ದಯವಿಟ್ಟು ನಂಬರ್ ಪ್ಲೇಟ್ ಕಾಣುವಂತೆ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
                {"fraud_reason": "unreadable_plate", "ai_provider": c_prov},
            )
        if block_proxy and settings["strict_plate_match"] and effective_vnum and c_plate and _plates_conflict(effective_vnum, c_plate):
            return (
                False,
                f"❌ Proxy Blocked! Photo plate '{c_plate}' does not match '{effective_vnum}'. / ❌ ನಂಬರ್ ಪ್ಲೇಟ್ ಹೊಂದಾಣಿಕೆಯಾಗುತ್ತಿಲ್ಲ! ಫೋಟೋದಲ್ಲಿರುವ ನಂಬರ್ '{c_plate}' ಬೇರೆ ಇದೆ.",
                {"fraud_reason": "plate_mismatch", "detected_plate": c_plate, "ai_provider": c_prov},
            )
        if settings["strict_vehicle_consistency"] and _categories_conflict(category_id, c_type):
            return (
                False,
                f"❌ Vehicle Type Mismatch! Photo shows a {c_type}, not '{category_id}'. / ❌ ವಾಹನದ ಪ್ರಕಾರ ಹೊಂದಾಣಿಕೆಯಾಗುತ್ತಿಲ್ಲ! ಫೋಟೋದಲ್ಲಿರುವ ವಾಹನ ({c_type}) ಬೇರೆ ಇದೆ.",
                {"fraud_reason": "category_mismatch", "ai_provider": c_prov},
            )
        if block_proxy and settings["strict_vehicle_consistency"]:
            ok_hist, err_hist, meta_hist = await _check_historical_vehicle_consistency(
                db, c_plate, c_type, c_color, c_desc, c_prov
            )
            if not ok_hist:
                return False, err_hist, meta_hist
        if block_proxy:
            lock_ok, lock_err = await check_vehicle_reregistration_lock(
                db, c_plate or effective_vnum, settings.get("cooldown_hours", 2)
            )
            if not lock_ok:
                return (
                    False,
                    lock_err,
                    {"fraud_reason": "reregistration_locked_2h", "detected_plate": c_plate or effective_vnum, "ai_provider": c_prov},
                )
        return True, f"AI Verified: {c_desc or 'Vehicle'} · {c_plate}", cached_meta

    # 3. Run AI Vision Analysis
    ai_result = None
    if settings["groq_api_key"]:
        ai_result = await _call_groq_vision(settings["groq_api_key"], data_url, effective_vnum, category_id)
    if not ai_result and settings["gemini_api_key"]:
        ai_result = await _call_gemini_vision(settings["gemini_api_key"], raw_b64, mime_type, effective_vnum, category_id)
    if not ai_result and settings["ollama_base_url"]:
        ai_result = await _call_ollama_vision(settings["ollama_base_url"], raw_b64, effective_vnum)

    if not ai_result:
        return (
            False,
            "❌ AI could not inspect the photo right now. Please wait 5 seconds and capture a clear front/rear photo again. / ❌ AI ಫೋಟೋವನ್ನು ಪರಿಶೀಲಿಸಲು ಸಾಧ್ಯವಾಗಲಿಲ್ಲ. ದಯವಿಟ್ಟು 5 ಸೆಕೆಂಡ್ ಕಾದು ಸ್ಪಷ್ಟ ಫೋಟೋ ಮತ್ತೆ ತೆಗೆಯಿರಿ.",
            {"fraud_reason": "ai_unavailable"},
        )

    is_vehicle = bool(ai_result.get("is_vehicle", True))
    is_fake = bool(ai_result.get("is_screenshot_or_fake", False))
    is_ai_img = bool(ai_result.get("is_ai_generated", False))
    ai_color = (ai_result.get("vehicle_color") or "").strip()
    ai_desc = (ai_result.get("vehicle_description") or "").strip()
    detected_plate = normalize_vehicle_number(ai_result.get("detected_plate", ""))
    ai_type = (ai_result.get("vehicle_type") or "").strip().lower()
    reason = (ai_result.get("reason") or "").strip()
    provider = ai_result.get("provider", "ai")
    certain_cat_id, certain_parent_id, is_cat_certain, is_car_certain = _resolve_certain_category(ai_result)

    if settings["strict_ai_block"] and not is_vehicle:
        return (
            False,
            f"❌ Proxy / Invalid Upload: No real vehicle detected in photo. ({reason or 'Please photograph your physical vehicle.'}) / ❌ ಫೋಟೋದಲ್ಲಿ ವಾಹನ ಕಂಡುಬಂದಿಲ್ಲ! ದಯವಿಟ್ಟು ನಿಮ್ಮ ವಾಹನದ ನಿಜವಾದ ಫೋಟೋವನ್ನು ಮಾತ್ರ ತೆಗೆಯಿರಿ.",
            {"fraud_reason": "no_vehicle", "ai_provider": provider},
        )
    if block_proxy and settings["strict_ai_block"] and is_fake:
        return (
            False,
            "❌ Proxy / Screenshot Blocked! Photo looks like a screen/printed image or tampered plate. Capture the live physical vehicle. / ❌ ಸ್ಕ್ರೀನ್‌ಶಾಟ್ ಅಥವಾ ನಕಲಿ ಫೋಟೋ ಅನುಮತಿಸಲಾಗುವುದಿಲ್ಲ! ದಯವಿಟ್ಟು ವಾಹನದ ನೇರ ಲೈವ್ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
            {"fraud_reason": "screenshot_fake", "ai_provider": provider},
        )
    if block_proxy and settings["strict_ai_block"] and is_uploaded_photo and is_ai_img:
        return (
            False,
            "❌ AI-Generated Image Detected! Please capture or upload a real photo of your physical vehicle. / ❌ AI ರಚಿಸಿದ ಫೋಟೋ ಕಂಡುಬಂದಿದೆ! ದಯವಿಟ್ಟು ನಿಮ್ಮ ವಾಹನದ ನಿಜವಾದ ಫೋಟೋವನ್ನು ಮಾತ್ರ ಬಳಸಿ.",
            {"fraud_reason": "ai_generated_image", "ai_provider": provider},
        )
    if require_ai_plate and not _is_valid_plate_format(detected_plate):
        return (
            False,
            "❌ Number Plate Not Visible! Please take a clear front or rear photo showing the full number plate clearly. / ❌ ನಂಬರ್ ಪ್ಲೇಟ್ ಸ್ಪಷ್ಟವಾಗಿ ಕಾಣಿಸುತ್ತಿಲ್ಲ! ದಯವಿಟ್ಟು ನಂಬರ್ ಪ್ಲೇಟ್ ಕಾಣುವಂತೆ ಮುಂಭಾಗ ಅಥವಾ ಹಿಂಭಾಗದ ಸ್ಪಷ್ಟ ಫೋಟೋ ತೆಗೆಯಿರಿ.",
            {"fraud_reason": "unreadable_plate", "ai_provider": provider},
        )
    if block_proxy and settings["strict_plate_match"] and effective_vnum and detected_plate and _plates_conflict(effective_vnum, detected_plate):
        return (
            False,
            f"❌ Proxy Blocked! Photo plate '{detected_plate}' does not match '{effective_vnum}'. / ❌ ನಂಬರ್ ಪ್ಲೇಟ್ ಹೊಂದಾಣಿಕೆಯಾಗುತ್ತಿಲ್ಲ! ಫೋಟೋದಲ್ಲಿರುವ ನಂಬರ್ '{detected_plate}' ಬೇರೆ ಇದೆ.",
            {"fraud_reason": "plate_mismatch", "detected_plate": detected_plate, "ai_provider": provider},
        )
    if settings["strict_vehicle_consistency"] and _categories_conflict(category_id, ai_type):
        return (
            False,
            f"❌ Vehicle Type Mismatch! Photo looks like a {ai_type}, which does not match '{category_id}'. / ❌ ವಾಹನದ ಪ್ರಕಾರ ಹೊಂದಾಣಿಕೆಯಾಗುತ್ತಿಲ್ಲ! ನೀವು ಆಯ್ಕೆ ಮಾಡಿದ ವಾಹನ ಮತ್ತು ಫೋಟೋದಲ್ಲಿರುವ ವಾಹನ ({ai_type}) ಬೇರೆ ಇದೆ.",
            {"fraud_reason": "category_mismatch", "ai_provider": provider},
        )

    # 4. Anti-Proxy Vehicle Identity Check against historical washes for this plate
    if block_proxy and settings["strict_vehicle_consistency"]:
        ok_hist, err_hist, meta_hist = await _check_historical_vehicle_consistency(
            db, detected_plate, ai_type, ai_color, ai_desc, provider
        )
        if not ok_hist:
            return False, err_hist, meta_hist

    # 5. Anti-Proxy 2-Hour Same-Plate Re-Registration Lock (active when Allow Proxy is OFF)
    if block_proxy:
        lock_ok, lock_err = await check_vehicle_reregistration_lock(
            db, detected_plate or effective_vnum, settings.get("cooldown_hours", 2)
        )
        if not lock_ok:
            return (
                False,
                lock_err,
                {"fraud_reason": "reregistration_locked_2h", "detected_plate": detected_plate or effective_vnum, "ai_provider": provider},
            )

    meta = {
        "vehicle_photo_hash": sha256_hash,
        "vehicle_photo_dhash": dhash_val,
        "ai_verified": True,
        "ai_provider": provider,
        "ai_description": ai_desc or reason or f"Verified by {provider}",
        "ai_detected_plate": detected_plate,
        "ai_vehicle_type": ai_type,
        "ai_vehicle_color": ai_color,
        "ai_certain_category_id": certain_cat_id or "",
        "ai_certain_parent_id": certain_parent_id or "",
        "ai_category_certain": bool(is_cat_certain),
        "ai_car_certain": bool(is_car_certain),
        "is_ai_generated": is_ai_img,
    }
    if len(VERIFIED_PHOTO_CACHE) > 200:
        VERIFIED_PHOTO_CACHE.clear()
    VERIFIED_PHOTO_CACHE[sha256_hash] = (_time.time(), meta)

    summary = f"AI Verified: {meta['ai_description']} · Plate {detected_plate}"
    return True, summary, meta


def _parse_ist_iso(val: str, fallback: datetime) -> datetime:
    if not val:
        return fallback
    try:
        return datetime.fromisoformat(str(val).replace("Z", ""))
    except Exception:
        return fallback


async def get_vehicle_loyalty_status(db, vehicle_number: str) -> Dict[str, Any]:
    norm_vnum = normalize_vehicle_number(vehicle_number)
    now_ist = now_ist_dt()
    month_name = now_ist.strftime("%B %Y")
    settings = await get_ai_settings(db)
    offer_enabled = bool(settings.get("offer_enabled", True))
    security_enabled = bool(settings.get("security_enabled", True))

    if not offer_enabled:
        return {
            "vehicle_number": norm_vnum,
            "month_name": month_name,
            "paid_washes_in_cycle": 0,
            "total_washes_this_month": 0,
            "free_washes_claimed_this_month": 0,
            "next_wash_number": 1,
            "is_eligible_for_free_body_wash": False,
            "washes_needed_for_free": 4,
            "days_remaining": 30,
            "cycle_start_date": "",
            "cycle_expires_date": "",
            "last_ai_vehicle": "",
            "offer_enabled": False,
            "security_enabled": security_enabled,
            "message": "",
        }

    if not norm_vnum or len(norm_vnum) < 4:
        return {
            "vehicle_number": norm_vnum,
            "month_name": month_name,
            "paid_washes_in_cycle": 0,
            "total_washes_this_month": 0,
            "free_washes_claimed_this_month": 0,
            "next_wash_number": 1,
            "is_eligible_for_free_body_wash": False,
            "washes_needed_for_free": 4,
            "days_remaining": 30,
            "cycle_start_date": "",
            "cycle_expires_date": "",
            "last_ai_vehicle": "",
            "offer_enabled": True,
            "security_enabled": security_enabled,
            "message": "Upload vehicle photo with clear number plate to track 4-wash Free Body Wash progress.",
        }

    # Query all paid/queued/completed bookings chronologically so rolling 30-day cycle matches Owner dashboard 1:1
    query = {
        "$or": [
            {"payment_status": "paid"},
            {"status": {"$in": ["queued", "completed"]}},
        ],
    }

    try:
        cursor = db.bookings.find(
            query,
            {
                "_id": 0,
                "id": 1,
                "vehicle_number": 1,
                "created_at": 1,
                "free_body_wash_applied": 1,
                "ai_description": 1,
                "service_name": 1,
                "price": 1,
            },
        ).sort("created_at", 1)
        all_bookings = await cursor.to_list(3000)
    except Exception:
        all_bookings = []

    vehicle_bookings = [
        b for b in all_bookings if normalize_vehicle_number(b.get("vehicle_number", "")) == norm_vnum
    ]

    cycle_start_dt: Optional[datetime] = None
    paid_in_cycle = 0
    total_qualifying = 0
    free_claimed = 0
    last_dt = None
    last_ai_vehicle = ""

    for b in vehicle_bookings:
        if b.get("ai_description"):
            last_ai_vehicle = b["ai_description"]

        svc_name = b.get("service_name") or ""
        # Only Body Wash or Full Wash counts toward the 4-wash loyalty cycle
        if not is_qualifying_loyalty_wash(svc_name):
            continue

        b_dt = _parse_ist_iso(b.get("created_at", ""), now_ist)

        # Start first 30-day cycle OR reset if >= 30 days elapsed since cycle_start_dt
        if cycle_start_dt is None or (b_dt - cycle_start_dt).total_seconds() >= 30 * 86400:
            cycle_start_dt = b_dt
            paid_in_cycle = 0
            total_qualifying = 0
            free_claimed = 0
            last_dt = None

        if b.get("free_body_wash_applied"):
            free_claimed += 1
            total_qualifying += 1
            paid_in_cycle = max(0, paid_in_cycle - 4)
            continue

        paid_in_cycle += 1
        total_qualifying += 1

    # Check if the active 30-day cycle has expired right now -> reset!
    if cycle_start_dt is not None and (now_ist - cycle_start_dt).total_seconds() >= 30 * 86400:
        cycle_start_dt = None
        paid_in_cycle = 0
        total_qualifying = 0
        free_claimed = 0

    if cycle_start_dt is not None:
        import math
        cycle_end_dt = cycle_start_dt + timedelta(days=30)
        days_remaining = max(0, math.ceil((cycle_end_dt - now_ist).total_seconds() / 86400))
        cycle_start_date = cycle_start_dt.strftime("%d %b %Y")
        cycle_expires_date = cycle_end_dt.strftime("%d %b %Y")
    else:
        days_remaining = 30
        cycle_start_date = ""
        cycle_expires_date = ""

    is_free_eligible = paid_in_cycle >= 4
    washes_needed = 0 if is_free_eligible else max(0, 4 - paid_in_cycle)
    next_wash_number = 5 if is_free_eligible else (paid_in_cycle + 1)

    if is_free_eligible:
        msg = (
            f"🎉 4 Paid Body/Full Washes Completed (valid until {cycle_expires_date})! "
            f"Vehicle {norm_vnum} unlocked a FREE 5th Body Wash today!"
        )
    elif paid_in_cycle == 0:
        msg = (
            "Wash 1 of 4 — your 30-day cycle starts on your 1st Body Wash or Full Wash. "
            "Complete 4 within 30 days to get your 5th Body Wash FREE!"
        )
    else:
        msg = (
            f"{paid_in_cycle} of 4 Body/Full washes completed for {norm_vnum} "
            f"({days_remaining} day{'s' if days_remaining != 1 else ''} left until {cycle_expires_date}). "
            f"{washes_needed} more for a FREE Body Wash!"
        )

    return {
        "vehicle_number": norm_vnum,
        "month_name": month_name,
        "paid_washes_in_cycle": paid_in_cycle,
        "total_washes_this_month": total_qualifying,
        "free_washes_claimed_this_month": free_claimed,
        "next_wash_number": next_wash_number,
        "is_eligible_for_free_body_wash": is_free_eligible,
        "washes_needed_for_free": washes_needed,
        "days_remaining": days_remaining,
        "cycle_start_date": cycle_start_date,
        "cycle_expires_date": cycle_expires_date,
        "last_ai_vehicle": last_ai_vehicle,
        "offer_enabled": offer_enabled,
        "security_enabled": security_enabled,
        "message": msg,
    }


async def log_fraud_attempt(db, vehicle_number: str, reason: str, detail: str):
    try:
        await db.ai_audit_logs.insert_one({
            "created_at": now_ist_dt().isoformat(),
            "vehicle_number": normalize_vehicle_number(vehicle_number),
            "reason": reason,
            "detail": detail,
        })
    except Exception as ex:
        logger.warning(f"Failed to log AI audit entry: {ex}")


async def build_owner_database_context(db) -> Dict[str, Any]:
    now_ist = now_ist_dt()
    today_prefix = now_ist.strftime("%Y-%m-%d")
    month_start_iso = datetime(now_ist.year, now_ist.month, 1, 0, 0, 0).isoformat()

    try:
        all_bookings_desc = await db.bookings.find(
            {},
            {"_id": 0, "vehicle_photo": 0, "worker_photo": 0},
        ).sort("created_at", -1).to_list(2000)
    except Exception:
        all_bookings_desc = []

    month_bookings = [b for b in all_bookings_desc if (b.get("created_at") or "") >= month_start_iso]
    today_bookings = [b for b in all_bookings_desc if (b.get("created_at") or "").startswith(today_prefix)]
    paid_today = [b for b in today_bookings if b.get("payment_status") == "paid"]

    # Aggregate per-vehicle 30-day rolling loyalty stats (ONLY Body Wash / Full Wash counts)
    vehicle_map: Dict[str, Dict[str, Any]] = {}
    for b in sorted(all_bookings_desc, key=lambda x: x.get("created_at") or ""):
        vnum = normalize_vehicle_number(b.get("vehicle_number", ""))
        if not vnum:
            continue
        is_paid_or_done = b.get("payment_status") == "paid" or b.get("status") in ("queued", "completed")
        if not is_paid_or_done:
            continue

        entry = vehicle_map.setdefault(
            vnum,
            {
                "vehicle_number": vnum,
                "paid_in_cycle": 0,
                "total_this_month": 0,
                "free_claimed": 0,
                "total_spent": 0,
                "ai_vehicle": "",
                "last_visit": "",
                "phone": b.get("phone", ""),
                "booking_ids": [],
                "latest_booking_id": "",
                "cycle_start_dt": None,
                "cycle_expires_date": "",
                "days_remaining": 30,
            },
        )
        entry["total_spent"] += int(b.get("price") or 0)
        entry["last_visit"] = b.get("created_at", "")
        if b.get("id"):
            entry["latest_booking_id"] = b["id"]
        if b.get("ai_description"):
            entry["ai_vehicle"] = b["ai_description"]

        svc_name = b.get("service_name") or ""
        if not is_qualifying_loyalty_wash(svc_name):
            continue

        b_dt = _parse_ist_iso(b.get("created_at", ""), now_ist)
        c_start = entry["cycle_start_dt"]
        if c_start is None or (b_dt - c_start).total_seconds() >= 30 * 86400:
            entry["cycle_start_dt"] = b_dt
            entry["paid_in_cycle"] = 0
            entry["total_this_month"] = 0
            entry["free_claimed"] = 0
            entry["booking_ids"] = []

        if b.get("id"):
            entry["booking_ids"].append(b["id"])
        entry["total_this_month"] += 1
        if b.get("free_body_wash_applied"):
            entry["free_claimed"] += 1
            entry["paid_in_cycle"] = max(0, entry["paid_in_cycle"] - 4)
        else:
            entry["paid_in_cycle"] += 1

    import math
    for v in vehicle_map.values():
        c_start = v.pop("cycle_start_dt", None)
        if c_start is not None and (now_ist - c_start).total_seconds() >= 30 * 86400:
            v["paid_in_cycle"] = 0
            v["total_this_month"] = 0
            v["free_claimed"] = 0
            c_start = None
        if c_start is not None:
            c_end = c_start + timedelta(days=30)
            v["days_remaining"] = max(0, math.ceil((c_end - now_ist).total_seconds() / 86400))
            v["cycle_expires_date"] = c_end.strftime("%d %b %Y")
        else:
            v["days_remaining"] = 30
            v["cycle_expires_date"] = ""
        v["free_body_wash_ready"] = v["paid_in_cycle"] >= 4
        v["is_close_loyalty"] = v["paid_in_cycle"] >= 3
        v["washes_left_for_free"] = max(0, 4 - v["paid_in_cycle"])

    all_vehicles_sorted = sorted(
        vehicle_map.values(),
        key=lambda x: (x["paid_in_cycle"], x["total_this_month"]),
        reverse=True,
    )
    loyalty_3plus = [v for v in all_vehicles_sorted if v["is_close_loyalty"]]

    try:
        fraud_logs = await db.ai_audit_logs.find({}, {"_id": 0}).sort("created_at", -1).limit(20).to_list(20)
    except Exception:
        fraud_logs = []

    db_reset_policy = {
        "daily_token_reset": "Every day at 12:00 AM midnight IST (T-001 resets daily)",
        "loyalty_counter_reset": "Per-vehicle 30-day rolling cycle: starts on the vehicle's 1st Body Wash / Full Wash and resets 30 days later (4 paid Body/Full washes -> 5th Body Wash FREE; Water/Outside washes do not count)",
        "photo_cleanup": "Body/Full wash photos kept 32 days (30-day cycle + 2d buffer); Water/other wash & worker photos cleared after 7 days; auto safety trim triggers if DB nears 220 MB (text history & hashes stay)",
        "unpaid_draft_purge": "Pending and failed payment drafts older than 24 hours are automatically deleted",
        "paid_booking_records": "Paid & completed wash history NEVER auto-deletes (stored permanently unless manually purged in Data Archive)",
    }

    return {
        "month": now_ist.strftime("%B %Y"),
        "today": today_prefix,
        "today_summary": {
            "total_bookings": len(today_bookings),
            "paid_earnings": sum(int(b.get("price") or 0) for b in paid_today),
            "cash_earnings": sum(int(b.get("price") or 0) for b in paid_today if b.get("payment_method") == "cash"),
            "online_earnings": sum(int(b.get("price") or 0) for b in paid_today if b.get("payment_method") == "online"),
            "queued_now": len([b for b in today_bookings if b.get("status") == "queued"]),
            "completed_today": len([b for b in today_bookings if b.get("status") == "completed"]),
        },
        "month_total_bookings": len(month_bookings),
        "month_total_revenue": sum(
            int(b.get("price") or 0) for b in month_bookings if b.get("payment_status") == "paid"
        ),
        "vehicles": all_vehicles_sorted,
        "loyalty_3plus_vehicles": loyalty_3plus,
        "recent_bookings": month_bookings[:25],
        "fraud_alerts": fraud_logs,
        "db_reset_policy": db_reset_policy,
    }


async def get_vehicle_full_history(db, vehicle_number: str) -> Dict[str, Any]:
    norm_vnum = normalize_vehicle_number(vehicle_number)
    if not norm_vnum:
        return {"vehicle_number": "", "lifetime": {}, "loyalty": {}, "washes": []}

    loyalty_status = await get_vehicle_loyalty_status(db, norm_vnum)

    try:
        cursor = db.bookings.find(
            {},
            {"_id": 0, "vehicle_photo": 0, "worker_photo": 0},
        ).sort("created_at", -1)
        all_bookings = await cursor.to_list(5000)
    except Exception:
        all_bookings = []

    matching = [
        b for b in all_bookings
        if normalize_vehicle_number(b.get("vehicle_number", "")) == norm_vnum
    ]

    qualifying = [
        b for b in matching
        if b.get("payment_status") == "paid" or b.get("status") in ("queued", "completed")
    ]

    lifetime = {
        "total_washes": len(qualifying),
        "total_bookings_all": len(matching),
        "total_spent": sum(int(b.get("price") or 0) for b in qualifying),
        "free_washes_claimed": sum(1 for b in qualifying if b.get("free_body_wash_applied")),
        "first_visit": matching[-1].get("created_at", "") if matching else "",
        "last_visit": matching[0].get("created_at", "") if matching else "",
        "phone": next((b.get("phone") for b in matching if b.get("phone")), ""),
        "ai_vehicle": next((b.get("ai_description") for b in matching if b.get("ai_description")), ""),
    }

    return {
        "vehicle_number": norm_vnum,
        "loyalty": loyalty_status,
        "lifetime": lifetime,
        "washes": matching,
    }


async def run_owner_ai_assistant(db, question: str) -> Dict[str, Any]:
    q = (question or "").strip()
    if not q:
        return {"reply": "Ask me anything about your vehicles, 4-wash free rewards (30-day cycle), today's sales, or suspicious uploads.", "provider": "system"}

    ctx = await build_owner_database_context(db)
    settings = await get_ai_settings(db)

    # Keep context compact for fast free-tier token usage
    compact_ctx = {
        "month": ctx["month"],
        "today": ctx["today"],
        "today_summary": ctx["today_summary"],
        "month_total_bookings": ctx["month_total_bookings"],
        "month_total_revenue": ctx["month_total_revenue"],
        "top_vehicles": ctx["vehicles"][:40],
        "close_to_free_vehicles_3_or_more": ctx["loyalty_3plus_vehicles"][:30],
        "db_reset_policy": ctx["db_reset_policy"],
        "recent_bookings": [
            {
                "token": b.get("token"),
                "vehicle_number": b.get("vehicle_number"),
                "service": b.get("service_name"),
                "price": b.get("price"),
                "payment": b.get("payment_method"),
                "status": b.get("status"),
                "free_wash": bool(b.get("free_body_wash_applied")),
                "ai_vehicle": b.get("ai_description"),
                "created_at": b.get("created_at"),
            }
            for b in ctx["recent_bookings"][:15]
        ],
        "fraud_alerts": ctx["fraud_alerts"][:10],
    }

    system_prompt = (
        "You are the Anjana Wash AI Database & Loyalty Manager.\n"
        "You help the shop owner inspect customer vehicles, the '4 paid Body/Full washes within 30 days -> 5th Body Wash FREE (Water/Outside washes do not count)' offer, "
        "revenue, queue, and anti-cheat fraud alerts using ONLY the verified database JSON below.\n"
        "Be concise, clear, accurate with rupee amounts (₹) and numbers. Never invent bookings.\n\n"
        f"LIVE DATABASE SNAPSHOT:\n{json.dumps(compact_ctx, default=str)}"
    )

    # 1. Try Groq API (Llama 4 Scout / Llama 3.3 70B)
    if settings["groq_api_key"]:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings['groq_api_key']}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": DEFAULT_GROQ_TEXT_MODEL,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": q},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 700,
                    },
                )
                if res.status_code == 200:
                    reply = res.json()["choices"][0]["message"]["content"]
                    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.DOTALL).strip()
                    return {"reply": reply, "provider": "groq-qwen3.8-27b"}
        except Exception as ex:
            logger.warning(f"Groq owner chat error: {ex}")

    # 2. Try Gemini Backup
    if settings["gemini_api_key"]:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{DEFAULT_GEMINI_MODEL}:generateContent?key={settings['gemini_api_key']}"
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    url,
                    json={
                        "contents": [{"parts": [{"text": f"{system_prompt}\n\nOwner Question: {q}"}]}],
                        "generationConfig": {"temperature": 0.2},
                    },
                )
                if res.status_code == 200:
                    reply = res.json()["candidates"][0]["content"]["parts"][0]["text"]
                    return {"reply": reply, "provider": "gemini-2.5-flash"}
        except Exception as ex:
            logger.warning(f"Gemini owner chat error: {ex}")

    # 3. Deterministic Smart Fallback (works 100% offline / even before API key is added)
    ql = q.lower()
    plate_match = re.search(r"\b[a-z]{2}\s*\d{1,2}\s*[a-z]{1,3}\s*\d{3,4}\b", ql)
    if plate_match:
        target = normalize_vehicle_number(plate_match.group(0))
        v = next((x for x in ctx["vehicles"] if x["vehicle_number"] == target), None)
        if not v:
            return {"reply": f"No qualifying Body/Full washes found for **{target}** in its current 30-day cycle.", "provider": "db-engine"}
        status = "🎉 **FREE Body Wash READY!**" if v["free_body_wash_ready"] else f"{v['paid_in_cycle']}/4 paid Body/Full washes"
        return {
            "reply": (
                f"**Vehicle {target}** ({v['ai_vehicle'] or 'Vehicle'}) — 30-Day Cycle\n"
                f"• Loyalty Progress: {status} ({v.get('days_remaining', 30)} days left)\n"
                f"• Qualifying Washes in Cycle: {v['total_this_month']} (Free claimed: {v['free_claimed']})\n"
                f"• Total Spent: ₹{v['total_spent']}"
            ),
            "provider": "db-engine",
        }

    if "reset" in ql or "delete" in ql or "clear" in ql or "database" in ql or "expire" in ql:
        p = ctx["db_reset_policy"]
        return {
            "reply": (
                "🗄️ **Database Reset & Retention Schedule:**\n"
                f"• **Daily Tokens (`T-001`):** {p['daily_token_reset']}\n"
                f"• **4-Wash Loyalty Counter (30-Day Cycle):** {p['loyalty_counter_reset']}\n"
                f"• **Vehicle Photos:** {p['photo_cleanup']}\n"
                f"• **Unpaid Abandoned Drafts:** {p['unpaid_draft_purge']}\n"
                f"• **Old Wash Records (History):** {p['paid_booking_records']}"
            ),
            "provider": "db-engine",
        }

    if "close" in ql or "3" in ql or "4" in ql or "almost" in ql or "near" in ql:
        close_list = ctx["loyalty_3plus_vehicles"]
        if not close_list:
            return {"reply": "No vehicles have 3+ qualifying Body/Full washes in their current 30-day cycle yet.", "provider": "db-engine"}
        lines = "\n".join(
            f"- **{v['vehicle_number']}** ({v['ai_vehicle'] or 'Vehicle'}) — **{v['paid_in_cycle']}/4 Paid** "
            + ("🎉 **FREE BODY WASH READY!**" if v["free_body_wash_ready"] else f"({v['washes_left_for_free']} left · {v.get('days_remaining', 30)}d)")
            for v in close_list
        )
        return {"reply": f"🔥 **Loyalty Vehicles Close to Free Wash (3+ Qualifying Washes):**\n{lines}", "provider": "db-engine"}

    if "free" in ql or "ready" in ql or "5" in ql or "loyalty" in ql:
        ready = [v for v in ctx["vehicles"] if v["free_body_wash_ready"]]
        if not ready:
            top = ctx["vehicles"][:5]
            lines = "\n".join(f"- **{v['vehicle_number']}**: {v['paid_in_cycle']}/4 paid Body/Full washes" for v in top) or "None yet."
            return {"reply": f"No vehicles have unlocked the 5th Free Body Wash yet.\n\n**Top Vehicles:**\n{lines}", "provider": "db-engine"}
        lines = "\n".join(f"- **{v['vehicle_number']}** ({v['ai_vehicle'] or 'Car'}) — Ready for FREE Body Wash!" for v in ready)
        return {"reply": f"🎉 **Vehicles Eligible for Free Body Wash ({len(ready)}):**\n{lines}", "provider": "db-engine"}

    if "fraud" in ql or "cheat" in ql or "suspicious" in ql or "reject" in ql:
        if not ctx["fraud_alerts"]:
            return {"reply": "✅ No suspicious or duplicate photo blocks recorded yet.", "provider": "db-engine"}
        lines = "\n".join(f"- **{f['vehicle_number']}**: {f['detail']}" for f in ctx["fraud_alerts"][:8])
        return {"reply": f"🛡️ **Recent Blocked Attempts ({len(ctx['fraud_alerts'])}):**\n{lines}", "provider": "db-engine"}

    ts = ctx["today_summary"]
    return {
        "reply": (
            f"📊 **Anjana Wash Live Summary ({ctx['today']})**\n"
            f"• Today's Bookings: **{ts['total_bookings']}** (Queued: {ts['queued_now']}, Done: {ts['completed_today']})\n"
            f"• Today's Revenue: **₹{ts['paid_earnings']}** (Cash: ₹{ts['cash_earnings']} | Online: ₹{ts['online_earnings']})\n"
            f"• {ctx['month']} Total: **{ctx['month_total_bookings']}** bookings · **₹{ctx['month_total_revenue']}**\n\n"
            f"💡 *Tip: Paste your free Groq API Key in AI Settings to enable full Llama 4 Scout conversational AI!*"
        ),
        "provider": "db-engine",
    }
