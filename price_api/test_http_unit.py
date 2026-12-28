"""In-process HTTP tests against the shipped artifacts. No network: the Gemini key is blanked.

Run from price_api/: python -m unittest test_http_unit -v
"""

import os
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from app import app
from intent_router import MENU_TEXT, Intent, rule_based_parse

CROPS = ("tomatoes", "tomato", "onions", "onion", "potatoes", "potato", "kale", "cabbage", "bananas", "banana")


class HttpTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def predict(self, commodity, market="Wakulima (Nairobi)", price=100.0, pricetype="wholesale"):
        return self.client.post("/predict", json={
            "date": "2026-11-15", "admin1": "Nairobi", "market": market, "commodity": commodity,
            "pricetype": pricetype, "previous_month_price": price,
        })

    def recommend(self, prediction):
        return self.client.post("/recommendations", json={
            "commodity": prediction["commodity"], "market": prediction["market"], "admin1": "Nairobi",
            "pricetype": prediction["market_type"], "predicted_price": prediction["prediction_per_kg"],
            "previous_price": prediction["previous_month_price"],
            "lower_bound": prediction["lower_bound"], "upper_bound": prediction["upper_bound"],
            "confidence_pct": prediction["confidence_pct"], "unreasonable": prediction["unreasonable"],
            "model_used": prediction["model_used"], "unit": prediction["unit"],
        })

    def test_every_crop_flows_from_predict_to_recommendations(self):
        for crop in CROPS:
            with self.subTest(crop=crop):
                prediction = self.predict(crop).json()
                response = self.recommend(prediction)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual((body["action"], body["urgency"], body["price_trend"]),
                                 ("monitor", "none", "stable"))
                self.assertIn("No directional signal", body["reasons"][0])
                self.assertIn("Price stable (+0.0%)", body["rationale"])
                self.assertNotIn("/kg", body["rationale"])

    def test_every_crop_is_accepted_by_micro_market(self):
        for crop in CROPS:
            with self.subTest(crop=crop):
                response = self.client.post("/micro-market", json={
                    "commodity": crop, "region": "Nairobi", "date": "2026-11-15"})
                self.assertEqual(response.status_code, 200, response.text)

    def test_ambiguous_and_empty_markets_are_rejected(self):
        for market in ("Kakuma", "Wakulima", "  "):
            with self.subTest(market=market):
                self.assertEqual(self.predict("kale", market=market).status_code, 400)

    def test_unique_partial_market_is_resolved_and_reported(self):
        self.assertEqual(self.predict("kale", market="Kibra").json()["resolved_market"], "Kibra (Nairobi)")

    def test_format_requires_a_price_and_omits_missing_confidence(self):
        data = {"commodity": "kale", "market": "Kitui", "date": "2026-11-15"}
        missing = self.client.post("/format", json={"prediction_data": data, "format_type": "sms"})
        self.assertEqual(missing.status_code, 422)
        data.update(prediction_per_kg=50, unit="50 KG")
        message = self.client.post("/format", json={"prediction_data": data, "format_type": "whatsapp"})
        text = message.json()["formatted_message"]
        self.assertIn("KES 50.0 per 50 KG", text)
        self.assertNotIn("Confidence", text)

    def test_naive_explainability_reports_no_data_quality(self):
        response = self.client.post("/explainability", json={
            "date": "2026-11-15", "admin1": "Nairobi", "market": "Wakulima (Nairobi)",
            "commodity": "kale", "pricetype": "wholesale", "previous_month_price": 100})
        factors = response.json()["confidence_factors"]
        self.assertEqual(factors["fields_estimated"], [])
        self.assertNotIn("data_quality", factors)

    def test_health_reports_price_and_gemini_state(self):
        body = self.client.get("/health").json()
        self.assertTrue(body["latest_prices_loaded"])
        self.assertIsNone(body["latest_prices_problem"])
        self.assertIn("gemini_last_error", body)

    def test_cors_never_allows_credentials(self):
        response = self.client.get("/", headers={"Origin": "https://example.org"})
        self.assertNotIn("access-control-allow-credentials", response.headers)

    def test_oversized_input_is_rejected(self):
        webhook = self.client.post("/webhook", json={"from_number": "1", "body": "a" * 1001})
        feedback = self.client.post("/feedback", json={"comments": "a" * 2001})
        self.assertEqual((webhook.status_code, feedback.status_code), (422, 422))


class MenuExampleTests(unittest.TestCase):
    def test_every_menu_example_parses_with_a_crop(self):
        examples = [part for line in MENU_TEXT.splitlines() if line.startswith("  '")
                    for part in line.split("'")[1::2]]
        self.assertEqual(len(examples), 6)
        for text in examples:
            with self.subTest(text=text):
                parsed = rule_based_parse(text)
                self.assertIsNotNone(parsed.symbol)
                self.assertNotEqual(parsed.intent, Intent.GREETING)

    def test_crop_before_quantity_keeps_crop_and_unit(self):
        for text, unit in (("sell maize 50 bags", "bags"), ("sell maize 50 kg", "kg")):
            with self.subTest(text=text):
                parsed = rule_based_parse(text)
                self.assertEqual((parsed.symbol, parsed.quantity, parsed.unit), ("MAIZE", 50.0, unit))

    def test_punctuation_does_not_hide_the_crop(self):
        self.assertEqual(rule_based_parse("price of maize?").symbol, "MAIZE")
        self.assertEqual(rule_based_parse("nyanya?").symbol, "TOMATO")


if __name__ == "__main__":
    unittest.main()
