# intent_router.py
# CropEx — Intelligent WhatsApp intent classifier
# Drop this into your FastAPI app and wire /webhook to route_message()

import re
import json
import logging
from enum import Enum
from dataclasses import dataclass
from typing import Optional

# ─── Enums & Data ────────────────────────────────────────────────────────────

class Intent(str, Enum):
    GREETING    = "GREETING"
    PRICE_QUERY = "PRICE_QUERY"
    SELL_ORDER  = "SELL_ORDER"
    BUY_ORDER   = "BUY_ORDER"
    UNKNOWN     = "UNKNOWN"

# Swahili + English → canonical exchange symbol
CROP_MAP: dict[str, str] = {
    # Maize
    "maize": "MAIZE", "corn": "MAIZE", "mahindi": "MAIZE",
    # Tomatoes
    "tomatoes": "TOMATO", "tomato": "TOMATO", "nyanya": "TOMATO",
    # Potatoes
    "potatoes": "POTATO", "potato": "POTATO", "viazi": "POTATO",
    # Beans
    "beans": "BEANS", "bean": "BEANS", "maharagwe": "BEANS",
    # Wheat
    "wheat": "WHEAT", "ngano": "WHEAT",
    # Rice
    "rice": "RICE", "mchele": "RICE", "wali": "RICE",
    # Sorghum
    "sorghum": "SORGHUM", "mtama": "SORGHUM",
    # Onions
    "onions": "ONION", "onion": "ONION", "vitunguu": "ONION",
    # Cassava
    "cassava": "CASSAVA", "muhogo": "CASSAVA",
}

GREETINGS = {
    "hi", "hello", "hey", "hei",          # English
    "jambo", "habari", "mambo", "sasa",    # Swahili
    "niaje", "salama", "vipi", "uko",
}

PRICE_KEYWORDS = {"price", "bei", "cost", "thamani", "ngapi", "how much", "market", "rate"}

TRADE_UNITS = {"bags", "kg", "tonnes", "crates"}
UNIT_ALIASES = {
    "bag": "bags", "sack": "bags", "sacks": "bags", "gunia": "bags", "magunia": "bags",
    "kgs": "kg", "tonne": "tonnes", "crate": "crates",
}

MENU_TEXT = (
    "*CropEx* — Your Smart Market / Soko Lako\n"
    "━━━━━━━━━━━━━━\n"
    "*Check prices / Angalia bei:*\n"
    "  'Price of maize' / 'Bei ya mahindi'\n\n"
    "*Sell crops / Uza mazao:*\n"
    "  'Sell 50 bags of maize' / 'Uza magunia 50 ya mahindi'\n\n"
    "*Buy crops / Nunua mazao:*\n"
    "  'Buy 10 bags of potatoes' / 'Nunua magunia 10 ya viazi'\n\n"
    "*Supported crops / Mazao yanayoungwa mkono:*\n"
    "Maize/Mahindi • Tomatoes/Nyanya\n"
    "Potatoes/Viazi • Beans/Maharagwe\n"
    "Wheat/Ngano • Rice/Mchele\n"
    "━━━━━━━━━━━━━━\n"
    "_Powered by CropEx Exchange_ "
)

# ─── Dataclass ───────────────────────────────────────────────────────────────

@dataclass
class ParsedIntent:
    intent:   Intent
    symbol:   Optional[str]   = None
    quantity: Optional[float] = None
    unit:     Optional[str]   = None
    raw_text: str             = ""
    via_llm:  bool            = False   # flag if Claude fallback was used

# ─── Rule-based parser ───────────────────────────────────────────────────────

def _find_crop(text: str) -> Optional[str]:
    for word in re.findall(r"[a-z]+", text.lower()):
        if word in CROP_MAP:
            return CROP_MAP[word]
    return None

_UNITS = r"(?:bags?|sacks?|magunia|gunia|kgs?|tonnes?|crates?)"

TRADE_RE = re.compile(
    r'\b(sell|buy|uza|nunua)\b'
    rf'.*?(?:\b({_UNITS})\s+)?(\d+(?:\.\d+)?)\s*'
    rf'(?:({_UNITS})\b)?\s*'
    r'(?:(?:of|ya)\s+)?([a-z]+)?',
    re.IGNORECASE
)

def rule_based_parse(text: str) -> Optional[ParsedIntent]:
    t = text.strip().lower()
    tokens = set(re.findall(r"[a-z]+", t))

    match = TRADE_RE.search(t)
    if match:
        verb, unit_before, qty, unit_after, crop_word = match.groups()
        intent = Intent.SELL_ORDER if verb in ("sell", "uza") else Intent.BUY_ORDER
        unit = unit_after or unit_before or "bags"
        return ParsedIntent(
            intent=intent,
            symbol=CROP_MAP.get(crop_word) or _find_crop(t),
            quantity=float(qty),
            unit=UNIT_ALIASES.get(unit, unit),
            raw_text=text,
        )

    if tokens & PRICE_KEYWORDS:
        return ParsedIntent(intent=Intent.PRICE_QUERY, symbol=_find_crop(t), raw_text=text)

    sym = _find_crop(t)
    if sym:
        return ParsedIntent(intent=Intent.PRICE_QUERY, symbol=sym, raw_text=text)

    if tokens & GREETINGS:
        return ParsedIntent(intent=Intent.GREETING, raw_text=text)

    return None  # hand off to LLM fallback

# ─── Claude fallback (handles fuzzy / Swahili-heavy inputs) ──────────────────

FALLBACK_PROMPT_TEMPLATE = """You are an intent parser for CropEx, an agricultural trading platform in Kenya.

Classify this farmer WhatsApp message: "{text}"

Return ONLY valid JSON, no markdown, no explanation:
{{"intent": "GREETING|PRICE_QUERY|SELL_ORDER|BUY_ORDER|UNKNOWN", "symbol": "MAIZE|TOMATO|POTATO|BEANS|WHEAT|RICE|SORGHUM|ONION|CASSAVA|null", "quantity": number_or_null, "unit": "bags|kg|tonnes|crates|null"}}

Swahili: mahindi=MAIZE, nyanya=TOMATO, viazi=POTATO, maharagwe=BEANS, ngano=WHEAT, mchele=RICE, mtama=SORGHUM, vitunguu=ONION, muhogo=CASSAVA. uza=sell, nunua=buy"""

async def llm_fallback(text: str) -> ParsedIntent:
    from gemini_client import gemini
    
    prompt = FALLBACK_PROMPT_TEMPLATE.format(text=text)
    raw = await gemini(prompt, max_tokens=80, json_output=True)
    
    if not raw:
        return ParsedIntent(intent=Intent.UNKNOWN, raw_text=text)
    
    try:
        clean = raw.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(clean)
        intent = Intent(parsed.get("intent", "UNKNOWN"))
        symbol, quantity, unit = parsed.get("symbol"), parsed.get("quantity"), parsed.get("unit")
        return ParsedIntent(
            intent=intent,
            symbol=symbol if symbol in set(CROP_MAP.values()) else None,
            quantity=float(quantity) if type(quantity) in (int, float) and quantity > 0 else None,
            unit=unit if unit in TRADE_UNITS else None,
            raw_text=text,
            via_llm=True,
        )
    except (ValueError, TypeError, AttributeError) as exc:
        logging.getLogger(__name__).warning("unusable Gemini intent reply: %s", type(exc).__name__)
        return ParsedIntent(intent=Intent.UNKNOWN, raw_text=text)

# ─── Main entry point ────────────────────────────────────────────────────────

async def parse_intent(text: str) -> ParsedIntent:
    """
    Try rule-based first (zero latency).
    Fall back to Claude Haiku only when rules can't classify.
    """
    result = rule_based_parse(text)
    if result is not None:
        return result
    return await llm_fallback(text)

# ─── Response builder (returns dict for Liman's engine) ──────────────────────

def build_response(p: ParsedIntent) -> dict:
    """
    Returns structured payload for the C++ engine + optional sms fallback.
    Engine reads: intent, symbol, quantity, unit
    SMS is returned when the engine doesn't need to respond (greetings, errors).
    """
    base = {
        "intent":   p.intent,
        "symbol":   p.symbol,
        "quantity": p.quantity,
        "unit":     p.unit,
        "via_llm":  p.via_llm,
        "sms":      None,
    }

    if p.intent == Intent.GREETING:
        base["sms"] = MENU_TEXT

    elif p.intent == Intent.PRICE_QUERY and not p.symbol:
        base["sms"] = (
            "Which crop do you want prices for? / Unataka bei ya zao gani?\n"
            "E.g: 'Price of maize' or 'Bei ya mahindi'"
        )

    elif p.intent in (Intent.SELL_ORDER, Intent.BUY_ORDER) and not p.symbol:
        base["sms"] = (
            "Which crop? / Unauza au unanunua zao gani?\n"
            "Try: 'Sell 50 bags of *maize*' or 'Uza magunia 50 ya *mahindi*'"
        )

    elif p.intent == Intent.UNKNOWN:
        base["sms"] = f"Sijui hiyo / I didn't understand.\n\n{MENU_TEXT}"

    return base
