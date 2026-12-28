from fastapi import HTTPException
from pydantic import BaseModel
from typing import List, Literal, Optional

from gemini_client import gemini

class RecommendationRequest(BaseModel):
    commodity:      str
    market:         str
    admin1:         str
    pricetype:      str
    predicted_price: float
    previous_price:  float
    lower_bound:     float   # from /predict response
    upper_bound:     float   # from /predict response
    confidence_pct:  float   # from /predict response
    unreasonable:    bool    # from /predict response
    model_used:      Optional[str] = None
    unit:            Optional[str] = None

class RecommendationResponse(BaseModel):
    commodity:       str
    market:          str
    action:          Literal["sell", "hold", "monitor"]
    urgency:         Literal["immediate", "soon", "later", "none"]
    price_trend:     str          # rising | falling | stable
    trend_pct:       float
    model_confidence: str         # high | medium | low
    reasons:         List[str]
    farmer_message:  str          # WhatsApp-ready, Claude-generated
    rationale:       str


def _decision_logic(
    predicted: float,
    previous:  float,
    lower:     float,
    upper:     float,
    conf_pct:  float,
    unreasonable: bool,
    model_used:   Optional[str] = None,
    unit:         Optional[str] = None,
) -> tuple[str, str, str, str, list[str]]:
    """
    Returns: (action, urgency, trend, model_confidence, reasons)
    Uses the full prediction output — not just a naive % change.
    """
    per = f" per {unit}" if unit else ""
    trend_pct = ((predicted - previous) / previous) * 100
    interval_width = upper - lower
    # Relative uncertainty: how wide is the confidence band vs predicted price
    uncertainty_ratio = interval_width / predicted if predicted > 0 else 1.0

    # ── Trend label ──────────────────────────────────────────────────────────
    if trend_pct > 5:
        trend = "rising"
    elif trend_pct < -5:
        trend = "falling"
    else:
        trend = "stable"

    # ── Model confidence: degrade if interval is wide or flag is set ─────────
    if unreasonable or uncertainty_ratio > 0.35:
        conf = "low"
    elif uncertainty_ratio > 0.20 or conf_pct < 80:
        conf = "medium"
    else:
        conf = "high"

    reasons: list[str] = []

    if model_used == "naive_last":
        action, urgency = "monitor", "none"
        reasons.append("No directional signal: the forecast is last month's price")
        if unreasonable:
            reasons.append("Predicted price is outside historical norms, verify locally")

    elif conf == "low":
        # Don't make strong sell/hold calls when the model is uncertain
        action, urgency = "monitor", "later"
        reasons.append("Model confidence is low — treat this as a rough guide")
        if unreasonable:
            reasons.append("Predicted price is outside historical norms — verify locally")
        if uncertainty_ratio > 0.35:
            reasons.append(
                f"Wide price range (KES {lower:.0f}–{upper:.0f}{per}) signals market volatility"
            )

    elif trend == "rising":
        if trend_pct > 15:
            action, urgency = "hold", "soon"
            reasons.append(f"Strong price rise of {trend_pct:.1f}% expected — hold for now")
            reasons.append(f"Sell when prices peak near KES {upper:.0f}{per}")
        else:
            action, urgency = "hold", "later"
            reasons.append(f"Moderate rise of {trend_pct:.1f}% expected — no urgency to sell yet")

    elif trend == "falling":
        if trend_pct < -15:
            action, urgency = "sell", "immediate"
            reasons.append(f"Sharp drop of {abs(trend_pct):.1f}% forecast — sell before prices fall further")
        elif trend_pct < -5:
            action, urgency = "sell", "soon"
            reasons.append(f"Prices expected to drop {abs(trend_pct):.1f}% — consider selling this week")
        else:
            action, urgency = "monitor", "later"
            reasons.append(f"Slight dip of {abs(trend_pct):.1f}% expected — monitor market daily")

    else:  # stable
        action, urgency = "hold", "none"
        reasons.append("Prices are stable — no urgent action needed")

    # ── Shared contextual notes ───────────────────────────────────────────────
    reasons.append(
        f"Forecast range: KES {lower:.0f}–{upper:.0f}{per} "
        f"(currently KES {previous:.0f}{per})"
    )

    return action, urgency, trend, conf, reasons


async def get_recommendations(req: RecommendationRequest, ALLOWED_COMMODITIES: set) -> RecommendationResponse:
    norm = req.commodity.strip().lower()
    if norm not in ALLOWED_COMMODITIES:
        raise HTTPException(400, f"Commodity '{req.commodity}' not supported.")
    if req.previous_price <= 0:
        raise HTTPException(400, "previous_price must be > 0")

    trend_pct = ((req.predicted_price - req.previous_price) / req.previous_price) * 100

    action, urgency, trend, conf, reasons = _decision_logic(
        req.predicted_price, req.previous_price,
        req.lower_bound, req.upper_bound,
        req.confidence_pct, req.unreasonable,
        req.model_used, req.unit,
    )
    per = f" per {req.unit}" if req.unit else ""

    # ── Farmer-facing WhatsApp message via Claude ─────────────────────────────
    prompt = f"""You are a market advisor for Kenyan farmers. Write a WhatsApp message (under 180 chars) for this prediction.

Crop: {req.commodity} | Market: {req.market} | Pricetype: {req.pricetype}
Predicted: KES {req.predicted_price:.0f}{per} | Previous: KES {req.previous_price:.0f}{per} | Change: {trend_pct:+.1f}%
Range: KES {req.lower_bound:.0f}–{req.upper_bound:.0f}{per} | Confidence: {conf}
Action: {action.upper()} ({urgency})

Use simple English, occasional Swahili (habari, bei, mazao). Do not use emojis.
Tell the farmer exactly what to do. Return ONLY the message."""

    farmer_msg = await gemini(prompt, max_tokens=120)
    if not farmer_msg:
        farmer_msg = (
            f"{req.commodity} @ {req.market}: KES {req.predicted_price:.0f}{per} forecast. "
            f"Trend: {trend_pct:+.1f}%. Recommendation: *{action.upper()}*."
        )

    rationale = (
        f"Price {trend} ({trend_pct:+.1f}%) "
        f"from KES {req.previous_price:.0f} → KES {req.predicted_price:.0f}{per} at {req.market}. "
        f"Model confidence: {conf}. Interval width: KES {req.upper_bound - req.lower_bound:.0f}{per}."
    )

    return RecommendationResponse(
        commodity=req.commodity,
        market=req.market,
        action=action,
        urgency=urgency,
        price_trend=trend,
        trend_pct=round(trend_pct, 2),
        model_confidence=conf,
        reasons=reasons,
        farmer_message=farmer_msg,
        rationale=rationale,
    )
