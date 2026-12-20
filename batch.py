"""Reel -> transcript -> category -> Airtable. One reel per run (GitHub Actions).

The Cloudflare Worker receives your Telegram message and triggers this workflow once per link.
Environment: REEL_URL and CHAT_ID come from the trigger; the rest are repository secrets.
Logs never contain links or transcripts (public repo).
"""
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("reelbot")

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])  # extra safety: only your chat is served
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
AIRTABLE_TOKEN = os.environ["AIRTABLE_TOKEN"]
AIRTABLE_BASE_ID = os.environ["AIRTABLE_BASE_ID"]
AIRTABLE_TABLE = os.environ.get("AIRTABLE_TABLE", "Reels")
COOKIES_FILE = os.environ.get("INSTAGRAM_COOKIES_FILE", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "openai/gpt-oss-120b")  # on Groq

ALLOWED_HOSTS = ("instagram.com", "youtube.com", "youtu.be", "tiktok.com")

TG = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
AIRTABLE_URL = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{requests.utils.quote(AIRTABLE_TABLE)}"
AIRTABLE_HEADERS = {
    "Authorization": f"Bearer {AIRTABLE_TOKEN}",
    "Content-Type": "application/json",
}


# ---------- Telegram ----------
def tg_reply(chat_id: int, text: str) -> None:
    r = requests.post(f"{TG}/sendMessage",
                      json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                      timeout=30)
    if not r.ok:
        log.error("Telegram sendMessage failed: %s %s", r.status_code, r.text[:200])
    else:
        log.info("reply sent")


# ---------- Pipeline ----------
def valid_url(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and any(
        host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def download_audio(url: str, out_dir: Path) -> Path:
    # No ffmpeg needed: grab the audio stream as-is (m4a/mp4/webm), Groq accepts these directly.
    cmd = ["yt-dlp", "-f", "bestaudio/best", "--no-playlist",
           "-o", str(out_dir / "audio.%(ext)s")]
    if COOKIES_FILE:
        cmd += ["--cookies", COOKIES_FILE]
    cmd += ["--", url]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
    return next(out_dir.glob("audio.*"))


def transcribe(audio_path: Path) -> str:
    with open(audio_path, "rb") as f:
        r = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            files={"file": (audio_path.name, f)},
            data={"model": "whisper-large-v3", "response_format": "json"},
            timeout=180,
        )
    r.raise_for_status()
    return r.json()["text"].strip()


def existing_categories() -> list[str]:
    """Distinct categories already used in the table, so new reels reuse them."""
    cats: set[str] = set()
    offset = None
    while True:
        params = {"fields[]": "Category", "pageSize": 100}
        if offset:
            params["offset"] = offset
        r = requests.get(AIRTABLE_URL, headers=AIRTABLE_HEADERS, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        for rec in data.get("records", []):
            c = rec.get("fields", {}).get("Category")
            if c:
                cats.add(c)
        offset = data.get("offset")
        if not offset:
            return sorted(cats)


def categorize(transcript: str, categories: list[str]) -> dict:
    prompt = (
        "You organize saved Instagram reels. Given the transcript (may be Hindi, English or "
        "Hinglish), return ONLY a JSON object with keys: "
        '"title" (max 8 words, English), "category" (1-2 words, English), '
        '"summary" (2-3 sentences, English), "tags" (list of up to 4 lowercase words).\n'
        f"Existing categories: {categories or 'none yet'}. Reuse one if it fits well; "
        "only create a new category if none fits.\n\n"
        f"Transcript:\n{transcript[:8000]}"
    )
    text = ""
    last_err = ""
    # Try the main model first, then a smaller fallback. For each, try with strict JSON mode
    # and low reasoning effort first, then plain, in case the model rejects those options.
    for model in dict.fromkeys([LLM_MODEL, "openai/gpt-oss-20b"]):
        for extras in ({"response_format": {"type": "json_object"}, "reasoning_effort": "low"}, {}):
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                json={"model": model, "max_tokens": 2000, "temperature": 0.2,
                      "messages": [{"role": "user", "content": prompt}], **extras},
                timeout=90,
            )
            if r.ok:
                text = r.json()["choices"][0]["message"].get("content") or ""
                if "{" in text and "}" in text:
                    break
                last_err = f"{model}: no JSON in reply"
            else:
                last_err = f"{model}: {r.status_code} {r.text[:150]}"
        if "{" in text and "}" in text:
            break
    if not ("{" in text and "}" in text):
        raise RuntimeError(f"Groq categorize failed ({last_err})")
    data = json.loads(text[text.index("{"): text.rindex("}") + 1])
    data.setdefault("title", "Untitled reel")
    data.setdefault("category", "Uncategorized")
    data.setdefault("summary", "")
    data.setdefault("tags", [])
    return data


def save_to_airtable(url: str, transcript: str, meta: dict) -> str:
    body = {
        "typecast": True,  # lets Airtable create new Category/Tags options automatically
        "fields": {
            "Name": str(meta["title"])[:200],
            "Category": str(meta["category"])[:100].replace(",", " "),
            "URL": url,
            "Summary": str(meta["summary"])[:5000],
            "Tags": [str(t)[:50].replace(",", " ") for t in meta.get("tags", [])],
            "Transcript": transcript[:90000],
        },
    }
    r = requests.post(AIRTABLE_URL, headers=AIRTABLE_HEADERS, json=body, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Airtable {r.status_code}: {r.text[:200]}")
    return f"https://airtable.com/{AIRTABLE_BASE_ID}"


def process_reel(url: str) -> tuple[dict, str]:
    with tempfile.TemporaryDirectory() as tmp:
        audio = download_audio(url, Path(tmp))
        transcript = transcribe(audio)
    if not transcript:
        raise ValueError("No speech found in this reel.")
    meta = categorize(transcript, existing_categories())
    return meta, save_to_airtable(url, transcript, meta)


# ---------- Main ----------
def main() -> int:
    url = (os.environ.get("REEL_URL") or "").strip()
    try:
        chat_id = int(os.environ.get("CHAT_ID") or "")
    except ValueError:
        log.error("CHAT_ID missing or invalid")
        return 1

    if chat_id != ALLOWED_USER_ID:
        log.error("chat is not the allowed user; ignoring")
        return 0
    if not valid_url(url):
        tg_reply(chat_id, "That link isn't a supported reel link "
                          "(Instagram, YouTube or TikTok).")
        return 0

    log.info("processing one reel")
    try:
        meta, page_url = process_reel(url)
        tg_reply(chat_id, f"Saved under {meta['category']}\n{meta['title']}\n\n"
                          f"{meta['summary']}\n\n{page_url}")
    except subprocess.CalledProcessError as e:
        err_lines = [l for l in (e.stderr or "").splitlines() if l.strip()]
        reason = err_lines[-1][:300] if err_lines else "unknown error"
        tg_reply(chat_id, f"Couldn't download that reel.\nReason: {reason}")
    except Exception as e:
        log.error("failed: %s", type(e).__name__)
        tg_reply(chat_id, f"Failed: {type(e).__name__}: {str(e)[:200]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
