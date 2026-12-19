"""Reel -> transcript -> category -> Airtable, run on a schedule (GitHub Actions).

Each run:
  1. reads the messages you sent to your Telegram bot since the last run
  2. for every reel link: downloads audio (yt-dlp) -> transcribes (Groq Whisper)
     -> categorizes (Groq Llama) -> saves a row in Airtable
  3. replies in Telegram with the category and the Airtable link
Messages are marked as handled one by one, so nothing is processed twice.
"""
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("reelbot")

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])  # only your messages are processed
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
AIRTABLE_TOKEN = os.environ["AIRTABLE_TOKEN"]
AIRTABLE_BASE_ID = os.environ["AIRTABLE_BASE_ID"]
AIRTABLE_TABLE = os.environ.get("AIRTABLE_TABLE", "Reels")
COOKIES_FILE = os.environ.get("INSTAGRAM_COOKIES_FILE", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "openai/gpt-oss-120b")  # on Groq

TG = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
URL_RE = re.compile(r"https?://[^\s]+")
AIRTABLE_URL = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{requests.utils.quote(AIRTABLE_TABLE)}"
AIRTABLE_HEADERS = {
    "Authorization": f"Bearer {AIRTABLE_TOKEN}",
    "Content-Type": "application/json",
}


# ---------- Telegram ----------
def tg_get_updates(offset: int | None = None) -> list[dict]:
    params = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if offset is not None:
        params["offset"] = offset
    r = requests.get(f"{TG}/getUpdates", params=params, timeout=30)
    r.raise_for_status()
    return r.json()["result"]


def tg_reply(chat_id: int, text: str) -> None:
    r = requests.post(f"{TG}/sendMessage",
                      json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                      timeout=30)
    if not r.ok:
        log.error("Telegram sendMessage failed: %s %s", r.status_code, r.text[:200])
    else:
        log.info("reply sent")


def tg_confirm(update_id: int) -> None:
    """Telling Telegram the next offset marks everything up to update_id as handled."""
    tg_get_updates(offset=update_id + 1)


# ---------- Pipeline ----------
def download_audio(url: str, out_dir: Path) -> Path:
    # No ffmpeg needed: grab the audio stream as-is (m4a/mp4/webm), Groq accepts these directly.
    cmd = ["yt-dlp", "-f", "bestaudio/best", "--no-playlist",
           "-o", str(out_dir / "audio.%(ext)s")]
    if COOKIES_FILE:
        cmd += ["--cookies", COOKIES_FILE]
    cmd.append(url)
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
            "Name": meta["title"][:200],
            "Category": meta["category"][:100].replace(",", " "),
            "URL": url,
            "Summary": meta["summary"][:5000],
            "Tags": [t[:50].replace(",", " ") for t in meta.get("tags", [])],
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
    updates = tg_get_updates()
    log.info("%d pending update(s)", len(updates))
    for u in updates:
        msg = u.get("message") or {}
        user_id = (msg.get("from") or {}).get("id")
        chat_id = (msg.get("chat") or {}).get("id")
        text = msg.get("text") or ""

        if user_id != ALLOWED_USER_ID:
            log.info("message from a user who is not allowed")
            if chat_id:
                tg_reply(chat_id, f"Not authorized. Your Telegram user id is {user_id}. "
                                  "Put exactly this number in the ALLOWED_USER_ID secret.")
            tg_confirm(u["update_id"])
            continue

        match = URL_RE.search(text)
        if not match:
            tg_reply(chat_id, "Send me a reel link.")
            tg_confirm(u["update_id"])
            continue

        url = match.group(0)
        log.info("processing a reel link")  # never log transcripts or links (public repo logs)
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
        tg_confirm(u["update_id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
