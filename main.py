"""
Mysterious AI - YouTube Shorts auto pipeline
content -> voice (word timings) -> images -> video -> YouTube upload (private by default)
"""
import asyncio
import io
import math
import os
import random
import re
import sys
import time
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

BASE_DIR = Path(__file__).resolve().parent
for candidate in (BASE_DIR, BASE_DIR.parent, BASE_DIR / "src", BASE_DIR / "app"):
    if candidate.exists() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from content_generator import QuotaExhausted, generate_content, mark_topic_used

W, H = 720, 1280
FPS = 24
SECONDS_PER_IMAGE = 2.5
WORDS_PER_CAPTION = 3
OUT_DIR = str(BASE_DIR / "output")
TTS_VOICE = os.environ.get("TTS_VOICE") or "en-US-AndrewNeural"
PRIVACY = os.environ.get("PRIVACY_STATUS") or "private"
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def _get_yt_env(*candidates):
    env = {k.upper(): str(v).strip() for k, v in os.environ.items()}
    for name in candidates:
        if env.get(name.upper()):
            return env[name.upper()]
    return ""


# ---------------- VOICE ----------------
async def _edge_tts(text, path):
    import edge_tts

    words = []
    communicate = edge_tts.Communicate(
        text, TTS_VOICE, rate="+8%", pitch="-2Hz", boundary="WordBoundary"
    )
    with open(path, "wb") as f:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 1e7
                words.append((chunk["text"], start, start + chunk["duration"] / 1e7))
    return words


def make_voice(text, path):
    """Returns a list of (word, start, end). Empty list if timings are unavailable."""
    try:
        words = asyncio.run(asyncio.wait_for(_edge_tts(text, path), timeout=90))
        if os.path.getsize(path) > 1000:
            print(f"[OK] Voice: edge-tts ({TTS_VOICE}), {len(words)} word timings")
            return words
    except Exception as e:
        print(f"[WARN] edge-tts fail ({str(e)[:120]}), trying gTTS...")

    from gtts import gTTS

    gTTS(text=text, lang="en", tld="com").save(path)
    print("[OK] Voice: gTTS")
    return []


# ---------------- IMAGES ----------------
def _build_vignette_mask(w, h):
    y, x = np.ogrid[:h, :w]
    nx = (x - w / 2.0) / (w * 0.55)
    ny = (y - h / 2.0) / (h * 0.55)
    dist = np.sqrt(nx * nx + ny * ny)
    return np.clip(1.0 - 0.45 * (dist ** 1.6), 0.35, 1.0).reshape(h, w, 1)


VIGNETTE_ARR = _build_vignette_mask(W, H)


def _cover(img, w, h):
    r = max(w / img.width, h / img.height)
    nw, nh = int(img.width * r) + 2, int(img.height * r) + 2
    img = img.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - w) // 2, (nh - h) // 2
    img = img.crop((left, top, left + w, top + h))
    img = ImageEnhance.Contrast(img).enhance(1.12)
    img = ImageEnhance.Brightness(img).enhance(0.72)
    arr = np.asarray(img, dtype=np.float32) * VIGNETTE_ARR
    return Image.fromarray(np.clip(arr, 0, 255).astype("uint8"), "RGB")


def _gradient(w, h):
    palettes = [
        ((10, 14, 28), (48, 18, 56)),
        ((8, 22, 32), (24, 58, 68)),
        ((24, 12, 18), (68, 24, 28)),
        ((12, 16, 24), (36, 44, 66)),
    ]
    c1, c2 = (np.array(c, dtype=np.float32) for c in random.choice(palettes))
    t = np.linspace(0, 1, h).reshape(h, 1, 1)
    arr = (c1 * (1.0 - t) + c2 * t) * np.ones((h, w, 1), dtype=np.float32)
    arr = np.clip(arr * VIGNETTE_ARR, 0, 255).astype("uint8")
    return Image.fromarray(arr, "RGB").filter(ImageFilter.GaussianBlur(radius=2))


def fetch_images(queries, need):
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    per_query = []
    if key:
        for q in queries:
            try:
                r = requests.get(
                    "https://pixabay.com/api/",
                    params={
                        "key": key,
                        "q": str(q)[:100],
                        "image_type": "photo",
                        "orientation": "vertical",
                        "min_height": 900,
                        "safesearch": "true",
                        "per_page": 20,
                    },
                    timeout=20,
                )
                r.raise_for_status()
                found = [h.get("largeImageURL") or h.get("webformatURL") for h in r.json().get("hits", [])]
                random.shuffle(found)
                per_query.append([u for u in found if u])
            except Exception as e:
                # error text can contain the request URL with the API key, so log only the type
                print(f"[WARN] Pixabay '{q}' fail: {type(e).__name__}")
    else:
        print("[WARN] PIXABAY_API_KEY not set, using gradient backgrounds.")

    # take one image from each query in turn, so the visuals vary
    urls = []
    for i in range(20):
        for found in per_query:
            if i < len(found) and found[i] not in urls:
                urls.append(found[i])

    images = []
    for u in urls:
        if len(images) >= need:
            break
        try:
            r = requests.get(u, timeout=30)
            r.raise_for_status()
            img = Image.open(io.BytesIO(r.content)).convert("RGB")
            images.append(_cover(img, W, H))
        except Exception as e:
            print(f"[WARN] Image download fail: {type(e).__name__}")

    while len(images) < need:
        images.append(_gradient(W, H))
    print(f"[OK] Images ready: {len(images)}")
    return images


# ---------------- CAPTIONS ----------------
def _font(size):
    for p in FONT_PATHS:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _caption_image(words, active):
    """Stacked words, the one being spoken is yellow."""
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    y = int(H * 0.52)
    for i, word in enumerate(words):
        word = word.upper()
        size = 78
        while size > 34 and d.textlength(word, font=_font(size)) > W - 80:
            size -= 4
        d.text(
            (W // 2, y),
            word,
            font=_font(size),
            anchor="ma",
            fill=(255, 221, 0) if i == active else (255, 255, 255),
            stroke_width=8,
            stroke_fill=(0, 0, 0),
        )
        y += 98
    return overlay


def build_captions(script, duration, timings):
    if not timings:  # gTTS: estimate timings from word length
        words = script.split()
        total = float(sum(len(w) + 1 for w in words))
        t, timings = 0.0, []
        for w in words:
            d = duration * (len(w) + 1) / total
            timings.append((w, t, t + d))
            t += d

    caps = []
    for i in range(0, len(timings), WORDS_PER_CAPTION):
        group = timings[i : i + WORDS_PER_CAPTION]
        texts = [g[0] for g in group]
        for j, (_, start, end) in enumerate(group):
            k = i + j + 1
            if k < len(timings):
                end = max(end, timings[k][1])  # hold until the next word starts
            caps.append((start, end, _caption_image(texts, j)))
    return caps


# ---------------- VIDEO ----------------
def render_video(content, audio_path, out_path, timings):
    from moviepy.editor import AudioFileClip, VideoClip

    audio = AudioFileClip(audio_path)
    duration = audio.duration + 0.3

    n_img = max(1, math.ceil(duration / SECONDS_PER_IMAGE))
    queries = content.get("image_queries") or (
        [content["topic"]] + [str(t) for t in content["tags"][:4]] + ["dark mystery"]
    )
    images = fetch_images(queries, n_img)
    seg = duration / n_img
    captions = build_captions(content["script"], audio.duration, timings)

    def make_frame(t):
        i = min(int(t / seg), n_img - 1)
        p = max(0.0, min(1.0, (t - i * seg) / seg))
        # alternate zoom in / zoom out
        scale = 1.04 + 0.12 * (p if i % 2 == 0 else 1 - p)
        cw, ch = W / scale, H / scale
        drift_x = ((i % 2) * 2 - 1) * (p - 0.5) * 30.0
        x0 = max(0.0, min(W - cw, (W - cw) / 2.0 + drift_x))
        y0 = (H - ch) / 2.0

        frame = images[i].resize(
            (W, H), Image.BILINEAR, box=(x0, y0, x0 + cw, y0 + ch)
        ).convert("RGBA")

        for start, end, overlay in captions:
            if start <= t < end:
                frame = Image.alpha_composite(frame, overlay)
                break
        return np.asarray(frame.convert("RGB"))

    clip = VideoClip(make_frame, duration=duration).set_audio(audio)
    try:
        clip.write_videofile(
            out_path,
            fps=FPS,
            codec="libx264",
            audio_codec="aac",
            preset="veryfast",
            threads=2,
            ffmpeg_params=["-pix_fmt", "yuv420p"],
            logger=None,
        )
    finally:
        clip.close()
        audio.close()
    print(f"[OK] Video ready: {out_path} ({duration:.1f}s)")
    return out_path


# ---------------- YOUTUBE UPLOAD ----------------
def upload_video(path, content):
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    refresh_token = _get_yt_env("YT_REFRESH_TOKEN", "YOUTUBE_REFRESH_TOKEN")
    client_id = _get_yt_env("YT_CLIENT_ID", "YOUTUBE_CLIENT_ID")
    client_secret = _get_yt_env("YT_CLIENT_SECRET", "YOUTUBE_CLIENT_SECRET")

    if not all([refresh_token, client_id, client_secret]):
        raise RuntimeError("Missing YouTube OAuth credentials in GitHub Secrets.")

    creds = Credentials(
        None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )

    try:
        youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

        title = re.sub(r"[<>]", "", content["title"]).strip()[:100]
        tags, total = [], 0
        for t in content["tags"]:
            t = re.sub(r"[<>]", "", str(t)).strip()
            if t and total + len(t) < 450:
                tags.append(t)
                total += len(t) + 1

        body = {
            "snippet": {
                "title": title,
                "description": content["description"][:4900],
                "tags": tags,
                "categoryId": "24",  # Entertainment
            },
            "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False},
        }

        media = MediaFileUpload(
            path, mimetype="video/mp4", chunksize=4 * 1024 * 1024, resumable=True
        )
        request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

        response, retries = None, 0
        while response is None:
            try:
                status, response = request.next_chunk()
                if status:
                    print(f"[UPLOAD] {int(status.progress() * 100)}%")
            except (HttpError, ConnectionError, TimeoutError) as e:
                temporary = not isinstance(e, HttpError) or e.resp.status in (500, 502, 503, 504)
                if not temporary or retries >= 5:
                    raise
                retries += 1
                print(f"[UPLOAD] temporary error, retry {retries}/5...")
                time.sleep(2 ** retries)
    except RefreshError as e:
        raise RuntimeError(
            "YouTube OAuth RefreshError: regenerate YOUTUBE_REFRESH_TOKEN with the same "
            "client ID and secret, then update GitHub Secrets."
        ) from e

    video_id = response["id"]
    print(f"[OK] Uploaded ({PRIVACY}): https://youtube.com/shorts/{video_id}")
    return video_id


# ---------------- MAIN ----------------
def main():
    os.makedirs(OUT_DIR, exist_ok=True)

    try:
        content = generate_content(save=False)
    except QuotaExhausted as e:
        print(f"[FATAL] {e}")
        sys.exit(1)
    print(f"[STEP 1/4] Content ready: {content['title']}")

    audio_path = os.path.join(OUT_DIR, "voice.mp3")
    timings = make_voice(content["script"], audio_path)
    print("[STEP 2/4] Voice ready")

    video_path = render_video(content, audio_path, os.path.join(OUT_DIR, "short.mp4"), timings)
    print("[STEP 3/4] Video ready")

    if DRY_RUN:
        print("[DRY_RUN] Upload skipped.")
        return

    upload_video(video_path, content)
    mark_topic_used(content["topic"])
    print("[STEP 4/4] Upload done, topic history updated")


if __name__ == "__main__":
    main()
