import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import scraper


def job(n=1, tracking=""):
    return {"company": "Example", "role": "Software Engineer Intern",
            "location": "NY", "link": f"https://example.com/job?id={n}{tracking}"}


def response(status, delay="1.5", receipt=True):
    return Mock(status_code=status, headers={"Retry-After": delay},
                json=Mock(return_value={"id": "123"} if receipt else {}))


class DeliveryTests(unittest.TestCase):
    def test_retry_after_then_require_receipt(self):
        with patch.object(scraper.requests, "post", side_effect=[response(429), response(200)]) as post:
            with patch.object(scraper, "sleep") as sleep:
                scraper.send_discord(job(), "https://example.com/webhook")
                sleep.assert_called_once_with(1.5)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs["params"], {"wait": "true"})

    def test_do_not_retry_ambiguous_delivery_or_expose_secret(self):
        with patch.object(scraper.requests, "post", side_effect=requests.Timeout("secret")) as post:
            with self.assertRaisesRegex(RuntimeError, "^Discord delivery could not be confirmed"):
                scraper.send_discord(job(), "https://example.com/secret")
        post.assert_called_once()

    def test_stop_on_long_rate_limit(self):
        with patch.object(scraper.requests, "post", return_value=response(429, "600")) as post:
            with self.assertRaisesRegex(RuntimeError, "outside this run"):
                scraper.send_discord(job(), "https://example.com/webhook")
        post.assert_called_once()

    def test_missing_receipt_is_not_success(self):
        with patch.object(scraper.requests, "post", return_value=response(200, receipt=False)):
            with self.assertRaisesRegex(RuntimeError, "no message ID"):
                scraper.send_discord(job(), "https://example.com/webhook")


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(self.dir) / "seen_jobs.json"
        self.state.write_text(json.dumps([scraper.job_id(job(0))]))
        self.enterContext(patch.object(scraper, "SEEN_FILE", self.state))
        self.enterContext(patch.object(scraper, "get_readme", return_value="fixture"))
        self.parse = self.enterContext(patch.object(scraper, "parse_jobs"))
        self.send = self.enterContext(patch.object(scraper, "send_discord"))
        self.enterContext(patch.dict(scraper.os.environ, {"DISCORD_WEBHOOK_URL": "https://example.com/webhook"}))

    def test_tracking_changes_do_not_duplicate_distinct_jobs(self):
        self.assertEqual(scraper.job_id(job(1, "&utm_source=Simplify&ref=Simplify")), scraper.job_id(job(1)))
        self.assertNotEqual(scraper.job_id(job(1)), scraper.job_id(job(2)))

    def test_preview_and_baseline_never_send(self):
        self.parse.return_value = [job(0), job(1), job(1, "&utm_source=alt")]
        before = self.state.read_bytes()
        scraper.main()
        self.assertEqual(before, self.state.read_bytes())
        scraper.main("baseline")
        self.assertEqual(scraper.load_seen(), {scraper.job_id(job(0)), scraper.job_id(job(1))})
        scraper.main("notify")
        self.send.assert_not_called()

    def test_refuse_bulk_backlog_and_empty_parse(self):
        self.parse.return_value = [job(n) for n in range(1, 60)]
        with self.assertRaisesRegex(RuntimeError, "unusual backlog"):
            scraper.main("notify")
        self.parse.return_value = []
        with self.assertRaisesRegex(RuntimeError, "No matching jobs"):
            scraper.main("baseline")
        self.send.assert_not_called()

    def test_limit_delivery_and_do_not_lose_pending_jobs(self):
        self.parse.return_value = [job(n) for n in range(1, 8)]
        scraper.main("notify")
        self.assertEqual(self.send.call_count, 5)
        self.send.reset_mock()
        scraper.main("notify")
        self.assertEqual([call.args[0] for call in self.send.call_args_list], [job(6), job(7)])

    def test_partial_failure_saves_only_acknowledged_jobs(self):
        self.parse.return_value = [job(1), job(2)]
        self.send.side_effect = [None, RuntimeError("rate limit")]
        with self.assertRaisesRegex(RuntimeError, "rate limit"):
            scraper.main("notify")
        self.assertEqual(scraper.load_seen(), {scraper.job_id(job(0)), scraper.job_id(job(1))})
        self.send.reset_mock(side_effect=True)
        scraper.main("notify")
        self.send.assert_called_once_with(job(2), "https://example.com/webhook")
