"""Run with python -m unittest test_contracts from the repository root."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from task3_load_balancer import load_balancer as lb

from task1_url_shortener import app as links
from task2_rate_limiter import app as limits


class LinkTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = patch.object(links, "DB_PATH", str(Path(directory.name) / "test.db"))
        db.start()
        self.addCleanup(db.stop)
        links.init_db()
        self.client = links.app.test_client()

    def test_invalid_input_returns_400(self):
        for body in ([1], {"url": 7}, {"url": "http://["}, {"url": "http://:80"},
                     {"url": "https://example.org:70000"}, {"url": "http://bad host"}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/shorten", json=body).status_code, 400)

    def test_redirect_preserves_query(self):
        target = "https://example.org/page?q=a%20b"
        response = self.client.post("/shorten", json={"url": target})
        self.assertEqual(response.status_code, 201)
        redirect = self.client.get("/" + response.json["short_id"])
        self.assertEqual(redirect.status_code, 302)
        self.assertEqual(redirect.location, target)


class WindowTests(unittest.TestCase):
    @patch.object(limits, "next_cleanup", 0.0)
    @patch.object(limits, "request_log", new_callable=dict)
    @patch.object(limits.time, "monotonic")
    def test_window_boundary_and_independent_users(self, clock, log):
        client = limits.app.test_client()
        clock.return_value = 100
        for _ in range(5):
            self.assertEqual(client.get("/data?user_id=a").status_code, 200)
        for now, delay in [(100, "60"), (159.5, "1")]:
            clock.return_value = now
            response = client.get("/data?user_id=a")
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers["Retry-After"], delay)
        self.assertEqual(client.get("/data?user_id=b").status_code, 200)
        clock.return_value = 160
        self.assertEqual(client.get("/data?user_id=a").status_code, 200)


    @patch.object(limits, "next_cleanup", 0.0)
    @patch.object(limits, "request_log", new_callable=dict)
    @patch.object(limits.time, "monotonic")
    def test_idle_user_logs_are_purged_without_resetting_active_users(self, clock, log):
        client = limits.app.test_client()
        clock.return_value = 100
        self.assertEqual(client.get("/data?user_id=idle").status_code, 200)
        clock.return_value = 159
        for _ in range(5):
            self.assertEqual(client.get("/data?user_id=active").status_code, 200)
        clock.return_value = 160
        self.assertEqual(client.get("/data?user_id=new").status_code, 200)
        self.assertNotIn("idle", log)
        self.assertEqual(client.get("/data?user_id=active").status_code, 429)


class BalancerTests(unittest.TestCase):
    @patch.object(lb.requests, "request")
    def test_timeout_does_not_replay_writes(self, send):
        send.side_effect = requests.exceptions.Timeout()
        for method in ("POST", "PATCH", "PUT", "DELETE"):
            with self.subTest(method=method):
                send.reset_mock()
                result = lb.app.test_client().open("/items", method=method)
                self.assertEqual(result.status_code, 502)
                send.assert_called_once()
                self.assertFalse(send.call_args.kwargs["allow_redirects"])

    @patch.object(lb.requests, "request")
    def test_read_fails_over_and_preserves_redirect(self, send):
        send.side_effect = [requests.exceptions.Timeout(),
                            Mock(status_code=307, content=b"", headers={"Location": "/next"})]
        result = lb.app.test_client().get("/items?tag=a&tag=b")
        self.assertEqual(result.status_code, 307)
        self.assertEqual(result.headers["Location"], "/next")
        self.assertEqual(send.call_count, 2)
        first, second = send.call_args_list
        self.assertNotEqual(first.kwargs["url"], second.kwargs["url"])
        self.assertEqual(second.kwargs["params"], b"tag=a&tag=b")
        self.assertFalse(second.kwargs["allow_redirects"])
