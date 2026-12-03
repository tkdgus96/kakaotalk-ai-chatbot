import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.boss.db import init_schema
from app.config import settings
from app.services import usage_service as us
from app.tools import grounded_search as gs


class GroundedSearchTests(unittest.TestCase):
    def setUp(self):
        self._old = (settings.boss_db_url, settings.web_search_reasoning_effort)
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'g.db'}"
        settings.web_search_reasoning_effort = "low"
        init_schema()

    def tearDown(self):
        settings.boss_db_url, settings.web_search_reasoning_effort = self._old
        self._tmp.cleanup()

    def test_reasoning_model_gets_effort_and_bigger_budget(self):
        opts = gs._request_options("gpt-6-luna")
        self.assertEqual(opts["reasoning"], {"effort": "low"})
        self.assertEqual(opts["max_output_tokens"], gs.REASONING_MAX_OUTPUT)
        self.assertEqual(gs._request_options("gpt-4o"), {"max_output_tokens": gs.PLAIN_MAX_OUTPUT})

    def test_records_tokens_and_each_search_call(self):
        resp = SimpleNamespace(
            usage=SimpleNamespace(input_tokens=20_000, output_tokens=800,
                                  input_tokens_details=SimpleNamespace(cached_tokens=0)),
            output=[SimpleNamespace(type="web_search_call"), SimpleNamespace(type="web_search_call"),
                    SimpleNamespace(type="message")],
        )
        gs._record(resp, "gpt-6-luna")
        # 20k*$0.10 + 800*$0.50 per 1M = $0.0024, plus 2 calls * $0.01
        self.assertAlmostEqual(us.spend_since_usd(1), 0.0224, places=6)


if __name__ == "__main__":
    unittest.main()
