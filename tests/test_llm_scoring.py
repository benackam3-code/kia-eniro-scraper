"""Ověření skutečného SDK proti simulovanému HTTP API; bez klíče a bez sítě."""

import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI

from llm_scoring import analyze_listings
from scoring import score_listing, score_listings
from scraper import build_email_html, main, score_candidates

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "listings.json"


def examples():
    return json.loads(EXAMPLES.read_text(encoding="utf-8"))


def api_response(output, status="completed"):
    return {"id": "resp_test", "object": "response", "created_at": 1,
            "model": "gpt-6.1-terra", "status": status, "output": output}


def tool_response(arguments="{}", name="score_listings"):
    return api_response([
        {"id": "rs_test", "type": "reasoning", "summary": [], "encrypted_content": "encrypted-test"},
        {"id": "fc_test", "type": "function_call", "name": name,
         "arguments": arguments, "call_id": "call_score", "status": "completed"},
    ])


def final_response(evaluations=None):
    if evaluations is None:
        evaluations = [
            {"listing_id": "demo-unknown", "comment": "Neznámé údaje ověřte u prodejce."},
            {"listing_id": "demo-top", "comment": "Vysoké skóre; SoH ověřte certifikátem."},
        ]
    return api_response([{"id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                          "content": [{"type": "output_text", "text": json.dumps({"evaluations": evaluations}),
                                       "annotations": []}]}])


class ScoringTests(unittest.TestCase):
    def test_examples_and_unknown_features(self):
        cars = examples()
        result = score_listings(cars)
        self.assertEqual([car["score"] for car in result], [13, 4])
        self.assertEqual(result[0]["category"], "TOP NABÍDKA")
        self.assertEqual(result[1]["score_breakdown"]["heat_pump"], 0)
        self.assertNotIn("score", cars[0])

    def test_price_and_mileage_boundaries(self):
        prices = [(16500, 4), (16501, 3), (17500, 3), (17501, 2),
                  (18500, 2), (18501, 1), (19000, 1), (19001, 0), (None, 0)]
        mileages = [(69999, 3), (70000, 2), (89999, 2), (90000, 1),
                    (109999, 1), (110000, 0), (120000, 0), (None, 0)]
        for field, cases in (("price", prices), ("mileage", mileages)):
            for value, expected in cases:
                with self.subTest(field=field, value=value):
                    car = {field: value, "features": {"heat_pump": "NEZJIŠTĚNO", "soh": "NE"}}
                    score_listing(car)
                    self.assertEqual(car["score"], expected)


class LLMFlowTests(unittest.TestCase):
    def run_flow(self, replies, cars=None):
        requests = []

        def handler(request):
            self.assertEqual(request.url.path, "/v1/responses")
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=replies[len(requests) - 1])

        transport = httpx.MockTransport(handler)
        with OpenAI(api_key="test-key", max_retries=0, http_client=httpx.Client(transport=transport)) as client:
            result = analyze_listings(cars if cars is not None else examples(), client=client)
        return result, requests

    def test_api_round_trip_preserves_call_id_reasoning_and_scores(self):
        result, requests = self.run_flow([tool_response(), final_response()])
        self.assertEqual(len(requests), 2)
        first, second = requests
        self.assertEqual(first["tool_choice"], {"type": "function", "name": "score_listings"})
        self.assertFalse(first["parallel_tool_calls"])
        self.assertFalse(first["store"])
        self.assertEqual(second["tool_choice"], "none")
        self.assertTrue(second["text"]["format"]["strict"])
        reasoning = [item for item in second["input"] if item.get("type") == "reasoning"]
        self.assertEqual(reasoning[0]["encrypted_content"], "encrypted-test")
        calls = [item for item in second["input"] if item.get("type") == "function_call"]
        outputs = [item for item in second["input"] if item.get("type") == "function_call_output"]
        self.assertEqual(calls[0]["call_id"], outputs[0]["call_id"])
        self.assertEqual([car["score"] for car in json.loads(outputs[0]["output"])], [13, 4])
        self.assertEqual([car["score"] for car in result], [13, 4])
        self.assertTrue(result[0]["llm_comment"].startswith("Vysoké"))  # spojení podle id, ne pořadí
        self.assertEqual(result[0]["score_source"], "llm_tool")

    def test_only_scoring_fields_are_sent(self):
        cars = examples()
        cars[0].update(detail_text="private-detail", dealer="private-dealer", images=["private-photo"])
        _, requests = self.run_flow([tool_response(), final_response()], cars)
        body = json.dumps(requests)
        for value in ("private-detail", "private-dealer", "private-photo"):
            self.assertNotIn(value, body)

    def test_unexpected_or_missing_tool_is_rejected(self):
        for reply in (tool_response(name="other"), tool_response(arguments='{"price": 1}'), api_response([])):
            with self.subTest(reply=reply):
                with self.assertRaises(RuntimeError):
                    self.run_flow([reply])

    def test_incomplete_response_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "není dokončená"):
            self.run_flow([api_response([], status="incomplete")])
        final = final_response()
        final["status"] = "incomplete"
        with self.assertRaisesRegex(RuntimeError, "není dokončená"):
            self.run_flow([tool_response(), final])

    def test_bad_final_ids_or_comments_leave_inputs_unchanged(self):
        invalid = [
            [{"listing_id": "unknown", "comment": "Text"}],
            [{"listing_id": "demo-top", "comment": "A"}, {"listing_id": "demo-top", "comment": "B"}],
            [{"listing_id": "demo-top", "comment": "Text"}],
            [{"listing_id": "demo-top", "comment": " "}],
        ]
        for entries in invalid:
            with self.subTest(entries=entries):
                cars = examples()
                original = copy.deepcopy(cars)
                with self.assertRaises(RuntimeError):
                    self.run_flow([tool_response(), final_response(entries)], cars)
                self.assertEqual(cars, original)

    def test_duplicate_input_ids_are_rejected_before_api(self):
        cars = examples()
        cars[1]["id"] = cars[0]["id"]
        with self.assertRaises(ValueError):
            self.run_flow([], cars)

    def test_missing_key_fails_instead_of_faking_demo(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
                analyze_listings(examples())


class ScraperIntegrationTests(unittest.TestCase):
    def test_failed_llm_batch_uses_local_rules(self):
        with patch("llm_scoring.analyze_listings", side_effect=RuntimeError("API unavailable")):
            result = score_candidates(examples(), use_llm=True)
        self.assertEqual([car["score"] for car in result], [13, 4])
        self.assertEqual({car["score_source"] for car in result}, {"local_fallback"})

    def test_batches_are_processed_and_sorted(self):
        cars = [dict(examples()[i % 2], id=f"car-{i}") for i in range(11)]
        def fake_analyze(batch, **kwargs):
            scored = score_listings(batch)
            for car in scored:
                car.update(score_source="llm_tool", llm_comment="Ukázkový komentář z testu.")
            return scored

        with patch("llm_scoring.analyze_listings", side_effect=fake_analyze) as analyze:
            result = score_candidates(cars, use_llm=True)
        self.assertEqual([len(call.args[0]) for call in analyze.call_args_list], [10, 1])
        self.assertEqual(len(result), 11)
        self.assertEqual(result[0]["score"], 13)
        self.assertEqual(result[-1]["score"], 4)
        self.assertEqual({car["score_source"] for car in result}, {"llm_tool"})

    def test_email_escapes_generated_text(self):
        car = score_listings(examples())[0]
        car.update(status="NOVÉ", seller_type="DEALER", llm_comment='<script>alert("test")</script>',
                   score_source="llm_tool", url="https://example.com/car")
        body = build_email_html([car])
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("<script>", body)
        self.assertIn("13/13", body)
        self.assertIn("LLM nástroj", body)

    def test_forced_llm_without_key_stops_before_scraping(self):
        with patch.dict("os.environ", {}, clear=True), patch("scraper.load_dotenv"), \
             patch("sys.argv", ["scraper.py", "--llm"]), patch("scraper.scrape") as scrape:
            self.assertEqual(main(), 1)
            scrape.assert_not_called()

    def test_dry_run_does_not_call_llm_even_with_key(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}), patch("scraper.load_dotenv"), \
             patch("sys.argv", ["scraper.py", "--dry-run"]), patch("scraper.scrape", return_value=[]), \
             patch("scraper.score_candidates", return_value=[]) as score, \
             patch("scraper.save_seen") as save, patch("scraper.send_email") as send:
            self.assertEqual(main(), 0)
            self.assertFalse(score.call_args.kwargs["use_llm"])
            save.assert_not_called()
            send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
