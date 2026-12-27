"""
content_generator.py - dark mystery script generator for Mysterious AI
"""
import json
import os
import random
import re
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
USED_TOPICS_FILE = BASE_DIR / "used_topics.json"

# Tried in this order. Override with the GEMINI_MODELS env var (comma separated).
DEFAULT_MODELS = [
    "gemini-helium",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3-flash-preview",
]

STRUCTURES = [
    "Start with the most impossible detail, then explain how it happened, then end on the unanswered question.",
    "Start with a direct question to the viewer, give three escalating clues, then a twist.",
    "Start in the middle of the scariest moment, rewind, then reveal what investigators found.",
    "Start with what everyone believes, then show the one detail that breaks that explanation.",
]


class QuotaExhausted(Exception):
    """Raised when all configured Gemini API keys/models hit quota or rate limits."""


def _get_api_keys() -> list:
    keys = []
    names = [f"GEMINI_API_KEY_{i}" for i in range(1, 21)] + ["GEMINI_API_KEY"]
    for name in names:
        val = os.environ.get(name, "").strip()
        if val and val not in keys:
            keys.append(val)
    return keys


def _get_models() -> list:
    raw = os.environ.get("GEMINI_MODELS", "").strip()
    models = [m.strip().removeprefix("models/") for m in raw.split(",") if m.strip()]
    return models or DEFAULT_MODELS


def _load_used_topics() -> list:
    try:
        data = json.loads(USED_TOPICS_FILE.read_text(encoding="utf-8"))
        return [str(x).strip() for x in data if str(x).strip()]
    except Exception:
        return []


def mark_topic_used(topic: str) -> None:
    cleaned = str(topic or "").strip()
    topics = _load_used_topics()
    if cleaned and cleaned.lower() not in {t.lower() for t in topics}:
        topics.append(cleaned)
        USED_TOPICS_FILE.write_text(
            json.dumps(topics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )


def _build_prompt(used_topics: list) -> str:
    avoid = ", ".join(used_topics[-200:]) or "None"
    return f"""
You write YouTube Shorts about real mysteries, unexplained events and eerie history.

Rules:
- The first sentence is the hook: under 10 words, concrete and surprising. No "Did you know", no greeting.
- Story structure for this video: {random.choice(STRUCTURES)}
- 75 to 100 words, short spoken sentences, simple English.
- Be truthful. Do not invent names, dates, quotes or evidence. If something is a legend or unproven theory, say so in the narration.
- End with one specific question that makes viewers comment.
- The script is narration only: no stage directions, brackets, hashtags or emojis.

Do NOT repeat these topics: {avoid}

Return only JSON:
{{
  "topic": "short topic name",
  "title": "curiosity title under 70 characters, honest, ending with #shorts",
  "script": "narration",
  "description": "2 lines with the main keyword, then #shorts #mystery #unexplained",
  "tags": ["5 to 8 search tags specific to this topic"],
  "image_queries": ["6 simple stock photo searches matching the story in order, 1-3 words each"]
}}
""".strip()


def _parse(raw_text: str) -> dict:
    start, end = raw_text.find("{"), raw_text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("No JSON object in model response.")
    parsed = json.loads(raw_text[start : end + 1])

    script = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", str(parsed.get("script", "")))
    script = re.sub(r"\s+", " ", script).strip()
    if len(script.split()) < 50:
        raise ValueError("Script too short.")

    topic = str(parsed.get("topic", "")).strip() or "Unexplained Anomaly"
    title = str(parsed.get("title", "")).strip() or topic
    if "#shorts" not in title.lower():
        title = f"{title[:90].strip()} #shorts"

    def as_list(key):
        value = parsed.get(key)
        return [str(x).strip() for x in value if str(x).strip()] if isinstance(value, list) else []

    return {
        "topic": topic,
        "title": title[:100],
        "script": script,
        "description": str(parsed.get("description", "")).strip() or f"{title}\n\n#mystery #unexplained",
        "tags": as_list("tags") or ["dark mystery", "unexplained", "shorts"],
        "image_queries": as_list("image_queries"),
    }


def _call_gemini(api_key: str, model: str, prompt: str) -> dict:
    # key goes in a header, so it never appears in URLs or error logs
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": api_key},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        },
        timeout=90,
    )
    if resp.status_code in (403, 429):
        raise QuotaExhausted(f"Key/quota error ({resp.status_code}) on {model}")
    resp.raise_for_status()
    candidates = resp.json().get("candidates") or [{}]
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return _parse("".join(str(p.get("text", "")) for p in parts))


def generate_content(save: bool = False) -> dict:
    keys = _get_api_keys()
    if not keys:
        raise QuotaExhausted("No Gemini API key found in environment.")

    prompt = _build_prompt(_load_used_topics())
    missing = set()  # models that returned 404, not retried
    attempts = quota_hits = 0
    last_error = None

    for key in keys:
        for model in _get_models():
            if model in missing:
                continue
            attempts += 1
            try:
                result = _call_gemini(key, model, prompt)
                if save:
                    mark_topic_used(result["topic"])
                print(f"[INFO] Generated via {model} -> {result['topic']}")
                return result
            except QuotaExhausted as e:
                quota_hits += 1
                last_error = e
                print(f"[WARN] {e}")
            except requests.HTTPError as e:
                last_error = e
                if e.response.status_code == 404:
                    missing.add(model)
                print(f"[WARN] {model}: HTTP {e.response.status_code}")
            except Exception as e:
                last_error = e
                print(f"[WARN] {model}: {str(e)[:120]}")

    if attempts and quota_hits == attempts:
        raise QuotaExhausted(f"All keys/models hit quota. Last error: {last_error}")
    raise RuntimeError(f"Content generation failed after {attempts} attempts: {last_error}")
