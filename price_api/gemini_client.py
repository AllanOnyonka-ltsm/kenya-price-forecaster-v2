# gemini_client.py
# Shared Gemini Flash helper — import this everywhere you were calling Claude
# Free tier: 15 req/min, 1500 req/day — more than enough for a hackathon
#
# pip install httpx
# Set env var: GEMINI_API_KEY=your_key
# Get key free at: https://aistudio.google.com/app/apikey

import logging
import os
import httpx
from typing import Optional
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"

last_error: Optional[str] = None


async def gemini(prompt: str, max_tokens: int = 200, json_output: bool = False) -> Optional[str]:
    """Returns the response text, or None when no key is set or the call fails (see last_error)."""
    global last_error
    key = os.getenv("GEMINI_API_KEY", "")
    if not key:
        return None

    config = {"maxOutputTokens": max_tokens, "temperature": 0.3}
    if json_output:
        config["responseMimeType"] = "application/json"
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": config}

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.post(GEMINI_URL, params={"key": key}, json=payload)
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
    except httpx.HTTPStatusError as exc:
        last_error = f"HTTP {exc.response.status_code}"
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        last_error = type(exc).__name__
    else:
        last_error = None
        return text
    logger.warning("Gemini call failed: %s", last_error)
    return None
