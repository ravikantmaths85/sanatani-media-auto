#!/usr/bin/env python3
"""Zero-cost, YouTube-only automated video pipeline.

One run = pick the next unposted topic of the requested format, write a script
with the Gemini API, narrate it with edge-tts, gather openly licensed visuals
(Wikimedia Commons, then Pixabay), render an MP4 with FFmpeg, make a thumbnail
for long-form, upload to YouTube and record the upload in posted_history.json.

Environment variables (GitHub Actions secrets):
  GEMINI_API_KEY, PIXABAY_API_KEY, CONTACT_EMAIL,
  YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN
Optional:
  RUN_MODE=short|long_form, TEST_MODE=true|false, SKIP_UPLOAD=true|false
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
ASSETS = BUILD / "assets"
CONFIG_PATH = ROOT / "config.json"
HISTORY_PATH = ROOT / "posted_history.json"
FPS = 30
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name, default)
    if isinstance(v, str):
        v = v.strip()
    return v or default


def truthy(v: str | None, default: bool = False) -> bool:
    if v is None:
        return default
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


def clean_text(s: str) -> str:
    s = re.sub(r"```.*?```", " ", s or "", flags=re.S)
    s = re.sub(r"[*_#`>]+", "", s)
    s = re.sub(r"^\s*[-•]\s*", "", s, flags=re.M)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def find_font(bold: bool = True, devanagari: bool = True) -> str | None:
    names = []
    if devanagari:
        names += (["NotoSansDevanagari-Bold.ttf", "NotoSansDevanagari-Regular.ttf"]
                  if bold else ["NotoSansDevanagari-Regular.ttf", "NotoSansDevanagari-Bold.ttf"])
    names += (["DejaVuSans-Bold.ttf", "DejaVuSans.ttf"] if bold else ["DejaVuSans.ttf", "DejaVuSans-Bold.ttf"])
    paths = [Path("/usr/share/fonts"), Path.home() / ".fonts", Path.home() / ".local/share/fonts"]
    for name in names:
        for base in paths:
            if not base.exists():
                continue
            for hit in base.rglob(name):
                return str(hit)
    return None


def load_font(size: int, bold: bool = True, devanagari: bool = True) -> ImageFont.FreeTypeFont:
    path = find_font(bold=bold, devanagari=devanagari)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        words = para.split()
        if not words:
            lines.append("")
            continue
        cur = words[0]
        for w in words[1:]:
            trial = cur + " " + w
            if draw.textlength(trial, font=font) <= max_width:
                cur = trial
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
    return lines


def media_duration(path: Path) -> float:
    try:
        import subprocess
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, check=False,
        )
        return float(out.stdout.strip())
    except Exception:
        return 0.0


# --------------------------------------------------------------------------- #
# Topic selection + history
# --------------------------------------------------------------------------- #
def load_history() -> dict:
    if HISTORY_PATH.exists():
        try:
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            data.setdefault("posted", [])
            return data
        except Exception:
            pass
    return {"posted": []}


def save_history(data: dict) -> None:
    HISTORY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def pick_topic(cfg: dict, history: dict, run_mode: str) -> dict | None:
    posted = {p.get("topic_id") for p in history.get("posted", []) if p.get("topic_id")}
    for topic in cfg.get("topics", []):
        if topic.get("format") == run_mode and topic.get("id") not in posted:
            return topic
    return None


# --------------------------------------------------------------------------- #
# Script writing with Gemini
# --------------------------------------------------------------------------- #
def parse_json_object(text: str) -> dict | None:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def build_prompt(topic: dict, cfg: dict, run_mode: str) -> str:
    lang_code = cfg.get("channel_language", "hi")
    if lang_code == "hi":
        lang_line = "Write the narration in natural Hindi using Devanagari script (no Latin transliteration)."
    else:
        lang_line = "Write the narration in natural Indian English."
    if run_mode == "short":
        target = (f"a vertical short of about {cfg.get('short_target_seconds', 70)} seconds read aloud, "
                  "roughly 170 to 200 words")
    else:
        target = (f"a long-form video of about {cfg.get('long_form_target_minutes', 8)} minutes read aloud, "
                  "roughly 1100 to 1400 words, with clear chapter-like paragraphs")
    sources = topic.get("sources", "well-known traditional sources")
    return f"""You are writing an original, respectful, well-researched script for a Sanatani & Hindu mythology YouTube channel.

Topic: {topic.get('title')}
Angle: {topic.get('angle')}
Sources to rely on: {sources}
Format: {target}.
Language: {lang_line}

Editorial rules:
- Treat all traditions with respect; no sectarian insults, no sensationalism, no claims of secret knowledge.
- Never invent Sanskrit verses, chapter numbers, or quotations. If you mention a teaching, paraphrase it and attribute it to the text in general terms (e.g. "the Bhagavad Gita teaches...").
- Give genuine cultural and historical context, and explain why the story still matters.
- Start with a strong hook in the first sentence. End with a thoughtful takeaway, not a clickbait question.
- The narration must be pure voiceover text: no markdown, no stage directions, no speaker labels, no emojis.
- Do not repeat the title as the first line.

Return ONLY valid JSON with exactly these keys:
{{
  "title": "YouTube title, under 90 characters, no ALL CAPS clickbait",
  "description": "YouTube description (2-4 short paragraphs with a line listing the sources)",
  "tags": ["up to 12 short tags"],
  "narration": "full voiceover narration",
  "thumbnail_text": "2 to 5 punchy words for the thumbnail (same language as narration)",
  "image_queries": ["4 to 6 short English search phrases for openly licensed paintings, sculptures, temples or landscapes relevant to this episode"]
}}"""


def call_gemini(prompt: str, api_key: str, models: list[str]) -> tuple[dict, str]:
    last_err: Exception | None = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        gen_cfg = {"temperature": 0.85, "maxOutputTokens": 16384, "responseMimeType": "application/json"}
        if model.startswith("gemini-4-"):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gen_cfg}
        for attempt in range(3):
            try:
                r = requests.post(url, params={"key": api_key}, json=payload, timeout=240)
            except requests.RequestException as e:
                last_err = e
                time.sleep(3)
                continue
            if r.status_code == 429:
                last_err = RuntimeError(f"{model}: HTTP 429 rate limited")
                log(f"{model} returned 429; retrying/falling back")
                time.sleep(8)
                continue
            if r.status_code >= 500:
                last_err = RuntimeError(f"{model}: HTTP {r.status_code}")
                time.sleep(4)
                continue
            if r.status_code >= 400:
                last_err = RuntimeError(f"{model}: HTTP {r.status_code} {r.text[:300]}")
                log(f"{model} rejected the request (HTTP {r.status_code}); trying next model")
                break
            data = r.json()
            cands = data.get("candidates") or []
            if not cands:
                last_err = ValueError(f"{model}: no candidates returned ({str(data)[:200]})")
                break
            parts = (cands[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            obj = parse_json_object(text)
            if obj and obj.get("narration"):
                return obj, model
            last_err = ValueError(f"{model}: response was not the expected JSON")
            break
    raise RuntimeError(f"Gemini script generation failed: {last_err}")


# --------------------------------------------------------------------------- #
# Voiceover + subtitles (edge-tts)
# --------------------------------------------------------------------------- #
async def _tts_stream(text: str, voice: str, mp3_path: Path, rate: str) -> list[tuple[float, float, str]]:
    import edge_tts  # imported lazily so --help style checks work without it

    communicate = edge_tts.Communicate(text, voice, rate=rate)
    events: list[tuple[float, float, str]] = []
    with open(mp3_path, "wb") as f:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                f.write(chunk["data"])
            elif ctype == "WordBoundary":
                start = chunk["offset"] / 1e7
                dur = chunk["duration"] / 1e7
                events.append((start, dur, chunk["text"]))
    return events


def synthesize_voice(text: str, voice: str, mp3_path: Path) -> list[tuple[float, float, str]]:
    return asyncio.run(_tts_stream(text, voice, mp3_path, "+0%"))


def build_cues(events: list[tuple[float, float, str]], max_words: int, max_dur: float) -> list[tuple[float, float, str]]:
    if not events:
        return []
    cues, cur = [], []
    for start, dur, word in events:
        if cur and (len(cur) >= max_words or (start + dur - cur[0][0]) > max_dur):
            cues.append(cur)
            cur = []
        cur.append((start, dur, word))
    if cur:
        cues.append(cur)
    out = []
    for c in cues:
        s = c[0][0]
        e = max(x[0] + x[1] for x in c)
        out.append((s, e, " ".join(x[2] for x in c)))
    return out


def ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    cs = int(round((t - int(t)) * 100))
    if cs == 100:
        cs = 0
        s += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def srt_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:
        ms = 0
        s += 1
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_ass(cues, out_path: Path, width: int, height: int, font_size: int, margin_v: int, margin_h: int) -> None:
    outline = max(3, font_size // 16)
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {width}\nPlayResY: {height}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Noto Sans Devanagari,{font_size},&H00FFFFFF,&H000000FF,&H00141414,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,{outline},1,2,{margin_h},{margin_h},{margin_v},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [header]
    for s, e, text in cues:
        text = text.replace("{", "(").replace("}", ")").replace("\n", " ")
        override = ""
        if len(text) > 34:
            override = "{\\fs%d}" % max(30, int(font_size * 0.82))
        elif len(text) > 26:
            override = "{\\fs%d}" % max(34, int(font_size * 0.92))
        lines.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Default,,0,0,0,,{override}{text}\n")
    out_path.write_text("".join(lines), encoding="utf-8")


def write_srt(cues, out_path: Path) -> None:
    chunks = []
    for i, (s, e, text) in enumerate(cues, 1):
        chunks.append(f"{i}\n{srt_time(s)} --> {srt_time(e)}\n{text}\n")
    out_path.write_text("\n".join(chunks), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Visuals: Wikimedia Commons first, Pixabay as supplement
# --------------------------------------------------------------------------- #
def _strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def search_wikimedia(query: str, contact: str, limit: int = 5) -> list[dict]:
    headers = {"User-Agent": f"SanataniMediaAuto/1.0 ({contact})"}
    params = {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": f"{query} filetype:bitmap", "gsrnamespace": "6", "gsrlimit": str(limit),
        "prop": "imageinfo", "iiprop": "url|extmetadata|size|mime", "iiurlwidth": "1920",
    }
    try:
        r = requests.get("https://commons.wikimedia.org/w/api.php", params=params, headers=headers, timeout=30)
        r.raise_for_status()
        pages = (r.json().get("query") or {}).get("pages") or {}
    except Exception as e:
        log(f"Wikimedia search failed for '{query}': {e}")
        return []
    out = []
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        mime = info.get("mime", "")
        if mime not in {"image/jpeg", "image/png"}:
            continue
        if int(info.get("width", 0)) < 800:
            continue
        meta = info.get("extmetadata") or {}
        out.append({
            "url": info.get("thumburl") or info.get("url"),
            "source": "Wikimedia Commons",
            "title": page.get("title", "").replace("File:", ""),
            "author": _strip_html((meta.get("Artist") or {}).get("value", "")) or "Wikimedia contributor",
            "license": _strip_html((meta.get("LicenseShortName") or {}).get("value", "")) or "see source page",
            "page_url": info.get("descriptionurl", ""),
        })
    return [x for x in out if x["url"]]


def search_pixabay(query: str, key: str, orientation: str, cache_dir: Path) -> list[dict]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    ck = hashlib.sha1(f"{query}|{orientation}".encode()).hexdigest()[:16]
    cpath = cache_dir / f"{ck}.json"
    data = None
    if cpath.exists() and time.time() - cpath.stat().st_mtime < 24 * 3600:
        try:
            data = json.loads(cpath.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if data is None:
        params = {
            "key": key, "q": query, "image_type": "photo", "orientation": orientation,
            "per_page": "5", "safesearch": "true", "page": "1",
        }
        try:
            r = requests.get("https://pixabay.com/api/", params=params, timeout=30)
            r.raise_for_status()
            data = r.json()
            cpath.write_text(json.dumps(data), encoding="utf-8")
        except Exception as e:
            log(f"Pixabay search failed for '{query}': {e}")
            return []
    out = []
    for hit in (data.get("hits") or [])[:5]:
        out.append({
            "url": hit.get("largeImageURL") or hit.get("webformatURL"),
            "source": "Pixabay",
            "title": hit.get("tags", ""),
            "author": hit.get("user") or "Pixabay contributor",
            "license": "Pixabay Content License",
            "page_url": hit.get("pageURL", ""),
        })
    return [x for x in out if x["url"]]


def download_image(candidate: dict, index: int, contact: str) -> Path | None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    raw = ASSETS / f"raw_{index:02d}"
    try:
        headers = {"User-Agent": f"SanataniMediaAuto/1.0 ({contact})"}
        with requests.get(candidate["url"], headers=headers, stream=True, timeout=60) as r:
            r.raise_for_status()
            size = 0
            with open(raw, "wb") as f:
                for chunk in r.iter_content(64 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > MAX_DOWNLOAD_BYTES:
                        raise ValueError("image larger than 25 MB")
                    f.write(chunk)
        with Image.open(raw) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            if im.width < 700 or im.height < 500:
                raise ValueError("image too small")
            im.save(raw, "JPEG", quality=92)
        return raw
    except Exception as e:
        log(f"Skipping image {index} from {candidate['source']}: {e}")
        try:
            raw.unlink(missing_ok=True)
        except Exception:
            pass
        return None


def make_fallback_card(text: str, out_path: Path, width: int, height: int, palette: int) -> None:
    palettes = [((36, 18, 8), (96, 40, 12)), ((12, 20, 44), (48, 28, 80)),
                ((10, 34, 28), (70, 46, 14)), ((40, 12, 24), (90, 34, 22))]
    top, bottom = palettes[palette % len(palettes)]
    img = Image.new("RGB", (width, height), top)
    d = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(1, height - 1)
        d.line([(0, y), (width, y)], fill=tuple(int(top[c] + (bottom[c] - top[c]) * t) for c in range(3)))
    cx, cy = width // 2, int(height * 0.42)
    radius = int(min(width, height) * 0.36)
    for k in range(6):
        rr = radius - k * (radius // 9)
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], outline=(214, 164, 74), width=max(2, width // 300))
    for k in range(12):
        ang = math.radians(k * 30)
        x1, y1 = cx, cy
        d.line([(x1, y1), (x1 + int(radius * math.cos(ang)), y1 + int(radius * math.sin(ang)))],
               fill=(120, 84, 40), width=2)
    font = load_font(max(36, width // 18))
    lines = wrap_text(d, text, font, int(width * 0.8))[:5]
    line_h = int(font.size * 1.35) if hasattr(font, "size") else 50
    y = cy - (len(lines) * line_h) // 2
    for ln in lines:
        w = d.textlength(ln, font=font)
        d.text(((width - w) / 2, y), ln, font=font, fill=(250, 236, 204))
        y += line_h
    img.save(out_path, "JPEG", quality=92)


def fit_image(src: Path, dst: Path, width: int, height: int) -> Path:
    with Image.open(src) as im:
        im = ImageOps.fit(im.convert("RGB"), (width, height), method=Image.LANCZOS)
        im.save(dst, "JPEG", quality=92)
    return dst


def collect_visuals(topic: dict, script: dict, contact: str, pixabay_key: str | None,
                    orientation: str, target_count: int, width: int, height: int) -> tuple[list[Path], list[dict]]:
    queries: list[str] = []
    for q in list(topic.get("image_queries", [])) + list(script.get("image_queries", [])):
        q = str(q).strip()
        if q and q.lower() not in {x.lower() for x in queries}:
            queries.append(q)
    queries = queries[:8]

    candidates: list[dict] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        wm_results = list(pool.map(lambda q: search_wikimedia(q, contact), queries))
    for res in wm_results:
        candidates.extend(res)
        if len(candidates) >= target_count * 2:
            break

    if pixabay_key and len(candidates) < target_count:
        cache_dir = BUILD / "pixabay_cache"
        for q in queries:
            if len(candidates) >= target_count * 2:
                break
            candidates.extend(search_pixabay(q, pixabay_key, orientation, cache_dir))
            time.sleep(0.4)

    # de-duplicate by URL
    seen, unique = set(), []
    for c in candidates:
        u = c.get("url")
        if u and u not in seen:
            seen.add(u)
            unique.append(c)

    images: list[Path] = []
    credits: list[dict] = []
    raw_dir = ASSETS / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    up_w, up_h = width * 2, height * 2
    for cand in unique:
        if len(images) >= target_count:
            break
        raw = download_image(cand, len(images), contact)
        if not raw:
            continue
        dst = raw_dir / f"img_{len(images):02d}.jpg"
        try:
            fit_image(raw, dst, up_w, up_h)
        except Exception as e:
            log(f"Could not process image: {e}")
            continue
        raw.unlink(missing_ok=True)
        images.append(dst)
        credits.append({k: cand[k] for k in ("source", "title", "author", "license", "page_url")})

    # Guarantee enough frames even if every download failed.
    while len(images) < 4:
        dst = raw_dir / f"card_{len(images):02d}.jpg"
        make_fallback_card(topic.get("title", ""), dst, up_w, up_h, len(images))
        images.append(dst)
    return images, credits


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def make_thumbnail(main_text: str, out_path: Path) -> None:
    W, H = 1280, 720
    img = Image.new("RGB", (W, H), (18, 12, 8))
    d = ImageDraw.Draw(img)
    top, bottom = (46, 22, 8), (10, 8, 24)
    for y in range(H):
        t = y / (H - 1)
        d.line([(0, y), (W, y)], fill=tuple(int(top[c] + (bottom[c] - top[c]) * t) for c in range(3)))
    for k in range(7):
        r = 520 - k * 62
        d.ellipse([W - r - 140, H // 2 - r, W - 140 + r, H // 2 + r], outline=(150, 100, 36), width=3)
    d.rectangle([34, 34, W - 34, H - 34], outline=(224, 170, 70), width=5)
    size = 128
    while size > 48:
        font = load_font(size, bold=True, devanagari=True)
        lines = wrap_text(d, main_text, font, int(W * 0.74))
        if len(lines) <= 4:
            break
        size -= 8
    line_h = int(size * 1.28)
    y = (H - line_h * len(lines)) // 2
    for ln in lines:
        w = d.textlength(ln, font=font)
        d.text(((W - w) / 2 + 4, y + 4), ln, font=font, fill=(0, 0, 0))
        d.text(((W - w) / 2, y), ln, font=font, fill=(252, 236, 200))
        y += line_h
    img.save(out_path, "JPEG", quality=92)


def build_video(images: list[Path], voice: Path, out_path: Path, W: int, H: int,
                duration: float, music: Path | None) -> None:
    import subprocess

    n = len(images)
    per = max(2.6, duration / n)
    total = per * n
    sw, sh = (int(W * 1.5) // 2) * 2, (int(H * 1.5) // 2) * 2

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for img in images:
        cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{per:.3f}", "-i", str(img)]
    cmd += ["-i", str(voice)]
    if music:
        cmd += ["-stream_loop", "-1", "-i", str(music)]

    parts = []
    for i in range(n):
        if i % 2 == 0:
            z = "min(1+0.0010*on,1.16)"
        else:
            z = "max(1.16-0.0010*on,1.0)"
        parts.append(
            f"[{i}:v]scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={sw}:{sh},setsar=1,"
            f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS},"
            f"format=yuv420p[v{i}]"
        )
    parts.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[cat]")
    parts.append("[cat]subtitles=filename=captions.ass[vout]")
    if music:
        parts.append(f"[{n}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume=1.0[voice]")
        parts.append(f"[{n + 1}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,volume=0.10[bgm]")
        parts.append("[voice][bgm]amix=inputs=2:duration=first:dropout_transition=0,alimiter[aout]")
        amap = "[aout]"
    else:
        amap = f"{n}:a"

    cmd += [
        "-filter_complex", ";".join(parts), "-map", "[vout]", "-map", amap,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-b:a", "160k", "-t", f"{total:.3f}", "-movflags", "+faststart", str(out_path),
    ]
    log(f"Rendering {n} images into {W}x{H}, ~{total:.0f}s of video")
    subprocess.run(cmd, cwd=str(BUILD), check=True)


# --------------------------------------------------------------------------- #
# YouTube upload
# --------------------------------------------------------------------------- #
class QuotaExceeded(RuntimeError):
    pass


def yt_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    }, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"YouTube token refresh failed (HTTP {r.status_code}): {r.text[:300]}")
    return r.json()["access_token"]


def _yt_error(r: requests.Response) -> str:
    try:
        err = r.json().get("error", {})
        reasons = [e.get("reason", "") for e in err.get("errors", [])]
        msg = err.get("message", "")
    except Exception:
        reasons, msg = [], r.text[:300]
    if r.status_code == 403 and ("quotaExceeded" in reasons or "dailyLimitExceeded" in reasons
                                 or "uploadLimitExceeded" in reasons):
        return "QUOTA"
    return f"HTTP {r.status_code} reasons={reasons} message={msg}"


def upload_video(token: str, video_path: Path, title: str, description: str, tags: list[str],
                 privacy: str, category_id: str, language: str, short: bool) -> str:
    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:4900],
            "tags": [str(t)[:60] for t in tags][:15],
            "categoryId": category_id,
            "defaultLanguage": "hi" if language == "hi" else "en-IN",
            "defaultAudioLanguage": "hi" if language == "hi" else "en-IN",
        },
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "embeddable": True},
    }
    size = video_path.stat().st_size
    init = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4",
            "X-Upload-Content-Length": str(size),
        },
        json=body, timeout=120,
    )
    if init.status_code != 200:
        info = _yt_error(init)
        if info == "QUOTA":
            raise QuotaExceeded("YouTube API daily quota reached while starting the upload")
        raise RuntimeError(f"videos.insert init failed: {info}")
    location = init.headers.get("Location")
    if not location:
        raise RuntimeError("videos.insert did not return an upload URL")
    log(f"Uploading {video_path.name} ({size / 1e6:.1f} MB) to YouTube as {privacy}")
    with open(video_path, "rb") as f:
        res = requests.put(location, data=f, headers={
            "Content-Type": "video/mp4", "Content-Length": str(size),
        }, timeout=1800)
    if res.status_code not in (200, 201):
        info = _yt_error(res)
        if info == "QUOTA":
            raise QuotaExceeded("YouTube API daily quota reached during upload")
        raise RuntimeError(f"videos.insert upload failed: {info}")
    data = res.json()
    if not data.get("id"):
        raise RuntimeError(f"videos.insert returned no video id: {str(data)[:300]}")
    return data["id"]


def upload_thumbnail(token: str, video_id: str, thumb: Path) -> None:
    with open(thumb, "rb") as f:
        res = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
            params={"videoId": video_id},
            headers={"Authorization": f"Bearer {token}", "Content-Type": "image/jpeg"},
            data=f, timeout=120,
        )
    if res.status_code != 200:
        info = _yt_error(res)
        if info == "QUOTA":
            raise QuotaExceeded("YouTube API daily quota reached while setting the thumbnail")
        raise RuntimeError(f"thumbnails.set failed: {info}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def build_description(script_desc: str, topic: dict, credits: list[dict], short: bool) -> str:
    parts = [clean_text(script_desc or "")]
    parts.append("Sources consulted:\n" + (topic.get("sources") or "Traditional sources"))
    if credits:
        lines = ["Visual credits:"]
        seen = set()
        for c in credits:
            key = (c.get("author"), c.get("source"))
            if key in seen:
                continue
            seen.add(key)
            lines.append(f"- {c.get('source')}: {c.get('author')} / {c.get('license')} / {c.get('page_url')}")
        parts.append("\n".join(lines))
    if short:
        parts.append("#Shorts #Sanatani #HinduMythology")
    text = "\n\n".join(p for p in parts if p)
    return text[:4900]


def main() -> int:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    history = load_history()

    run_mode = env("RUN_MODE") or os.environ.get("RUN_MODE") or "short"
    if run_mode not in {"short", "long_form"}:
        log(f"Unknown RUN_MODE '{run_mode}', expected short or long_form")
        return 2
    test_mode = truthy(env("TEST_MODE"), default=False)
    skip_upload = truthy(env("SKIP_UPLOAD"), default=False)

    # Optional override used by the scheduler / manual dispatch
    mode_override = os.environ.get("PIPELINE_MODE", "").strip()
    if mode_override in {"short", "long_form"}:
        run_mode = mode_override

    topic = pick_topic(cfg, history, run_mode)
    if not topic:
        log(f"No unposted {run_mode} topics left in config.json. Add new topics and push.")
        return 0
    log(f"Selected topic [{topic['id']}] {topic['title']} ({run_mode})")

    gemini_key = env("GEMINI_API_KEY")
    if not gemini_key:
        log("GEMINI_API_KEY is not set. Add it under Settings -> Secrets and variables -> Actions.")
        return 2

    BUILD.mkdir(parents=True, exist_ok=True)
    for old in ASSETS.glob("*"):
        if old.is_file():
            old.unlink()

    # 1. Script -----------------------------------------------------------------
    models = [cfg.get("gemini_script_model", "gemini-4-hydrogen")]
    fb = cfg.get("gemini_fallback_model")
    if fb and fb not in models:
        models.append(fb)
    prompt = build_prompt(topic, cfg, run_mode)
    try:
        script, used_model = call_gemini(prompt, gemini_key, models)
    except Exception as e:
        log(f"Script step failed: {e}")
        return 1
    log(f"Script written with {used_model} ({len(str(script.get('narration', '')).split())} words)")

    narration = clean_text(str(script.get("narration", "")))
    if len(narration.split()) < 40:
        log("Gemini returned a narration that is too short; aborting rather than uploading empty audio.")
        return 1
    title = clean_text(str(script.get("title") or topic["title"]))[:100]
    tags = [str(t) for t in (script.get("tags") or [])][:12]
    thumb_text = clean_text(str(script.get("thumbnail_text") or title))[:80]

    # 2. Voiceover + subtitles ---------------------------------------------------
    lang = cfg.get("channel_language", "hi")
    voice = env("YOUTUBE_VOICE", cfg.get("youtube_voice", "hi-IN-MadhurNeural"))
    voice_path = BUILD / "voice.mp3"
    log(f"Generating voiceover with {voice} via edge-tts")
    events = synthesize_voice(narration, voice, voice_path)
    if not voice_path.exists() or voice_path.stat().st_size < 2000:
        log("edge-tts did not return audio; check the voice name and network access.")
        return 1
    duration = media_duration(voice_path)
    if duration <= 0:
        duration = max((s + d for s, d, _ in events), default=30.0) + 0.6
    log(f"Voiceover duration: {duration:.1f}s, {len(events)} word timings")

    short = run_mode == "short"
    W, H = (1080, 1920) if short else (1920, 1080)
    cues = build_cues(events, max_words=5 if short else 9, max_dur=2.4 if short else 4.2)
    write_ass(cues, BUILD / "captions.ass", W, H,
              font_size=62 if short else 50,
              margin_v=420 if short else 90,
              margin_h=110 if short else 160)
    write_srt(cues, BUILD / "captions.srt")

    # 3. Visuals -----------------------------------------------------------------
    pixabay_key = env("PIXABAY_API_KEY")
    contact = env("CONTACT_EMAIL", "contact@example.com")
    target_count = min(8, max(4, math.ceil(duration / 4.5))) if short else min(14, max(8, math.ceil(duration / 11)))
    images, credits = collect_visuals(
        topic, script, contact, pixabay_key,
        orientation="vertical" if short else "horizontal",
        target_count=target_count, width=W, height=H,
    )
    log(f"Collected {len(images)} visuals ({len(credits)} credited downloads)")

    music = None
    music_dir = ROOT / "assets" / "music"
    if music_dir.exists():
        tracks = sorted([p for p in music_dir.iterdir() if p.suffix.lower() in {".mp3", ".m4a", ".wav"}])
        if tracks:
            music = tracks[0]
            log(f"Background music: {music.name}")

    # 4. Render ------------------------------------------------------------------
    out_name = f"{topic['id']}_{run_mode}{'_test' if test_mode else ''}.mp4"
    out_path = BUILD / out_name
    try:
        build_video(images, voice_path, out_path, W, H, duration, music)
    except Exception as e:
        log(f"FFmpeg render failed: {e}")
        return 1
    if not out_path.exists() or out_path.stat().st_size < 10_000:
        log("FFmpeg finished but the MP4 is missing or tiny.")
        return 1
    log(f"Rendered {out_path.name} ({out_path.stat().st_size / 1e6:.1f} MB)")

    thumb_path = None
    if not short:
        thumb_path = BUILD / f"{topic['id']}_thumb.jpg"
        make_thumbnail(thumb_text, thumb_path)
        log(f"Thumbnail saved: {thumb_path.name}")

    # 5. Upload ------------------------------------------------------------------
    privacy = "private" if test_mode else str(cfg.get("youtube_privacy", "private"))
    description = build_description(str(script.get("description", "")), topic, credits, short)
    video_id = None

    if skip_upload:
        log("SKIP_UPLOAD=true: preview built, upload skipped.")
    else:
        cid, csec, rtok = env("YT_CLIENT_ID"), env("YT_CLIENT_SECRET"), env("YT_REFRESH_TOKEN")
        if not (cid and csec and rtok):
            log("Not uploaded: YT_CLIENT_ID, YT_CLIENT_SECRET and YT_REFRESH_TOKEN must all be set as GitHub Secrets.")
            return 2
        try:
            token = yt_access_token(cid, csec, rtok)
            video_id = upload_video(token, out_path, title, description, tags, privacy,
                                    str(cfg.get("youtube_category_id", "27")), lang, short)
            log(f"Uploaded to YouTube (privacy={privacy}) video id {video_id}")
            if thumb_path and thumb_path.exists():
                try:
                    upload_thumbnail(token, video_id, thumb_path)
                    log("Thumbnail set.")
                except QuotaExceeded as q:
                    log(f"Uploaded, but thumbnail not set: {q}")
        except QuotaExceeded as q:
            log(f"Stopped cleanly: {q}. Not retrying; the next scheduled run will try again.")
            return 2
        except Exception as e:
            log(f"YouTube upload failed: {e}")
            return 1

    if video_id:
        history.setdefault("posted", []).append({
            "topic_id": topic["id"],
            "format": run_mode,
            "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "video_id": video_id,
            "title": title,
            "privacy": privacy,
            "model": used_model,
        })
        save_history(history)
        log("posted_history.json updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
