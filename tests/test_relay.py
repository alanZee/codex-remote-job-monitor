"""Offline tests. No SSH connection, Codex session or running service is needed."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

scripts = Path(__file__).resolve().parents[1] / "skills/academic-zero-token-polling-notification/scripts"
sys.path.insert(0, str(scripts))
import poll_terminal as relay


def job(number, status="COMPLETED"):
    return dict(event="job_terminal", event_id=f"e-{number}", job_id=f"job-{number}",
                queue_id="batch", status=status)


class InboxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "relay.json"
        self.state = {"events": {}, "ignored_records": 0, "previous_absence": None}
        self.profile = dict(thread="owner", project="demo", batch_seconds=0)
        mock = patch.object(relay.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", ""))
        self.queue = mock.start()
        self.addCleanup(mock.stop)

    def poll(self, rows, owner=None):
        relay.apply_snapshot(self.state, dict(cursors={}, events=rows, owner=owner, ignored_records=0))
        relay.deliver_ready(self.path, self.state, self.profile, "fake-codex")
        self.state = json.loads(self.path.read_text())

    def test_burst_and_unread_pages(self):
        self.poll([job(n) for n in range(60)])
        self.poll([job(n) for n in range(100)])
        self.assertEqual(self.queue.call_count, 1)
        processed = set()
        while relay.pending(self.state, "owner"):
            page = relay.inbox(self.state, "owner", 1)
            self.assertTrue(page["receipt"])
            processed.update(item["event_id"] for item in page["items"])
            relay.acknowledge(self.state, page["receipt"], None)
            self.poll([])
        self.assertEqual(len(processed), 100)
        self.assertEqual(self.queue.call_count, 1)

    def test_same_result_and_queue_end(self):
        first = job(1)
        retry = dict(first, event_id="retry")
        end = dict(event="queue_terminal", queue_id="batch", status="COMPLETED", event_id="end")
        self.poll([first, first, retry, end])
        self.assertEqual(relay.inbox(self.state, "owner", 1)["count"], 3)

    def test_late_failure_and_stale_receipt(self):
        self.poll([job(1)])
        receipt = relay.inbox(self.state, "owner", 1)["receipt"]
        self.poll([job(2, "FAILED")])
        relay.acknowledge(self.state, receipt, None)
        self.poll([])
        self.assertEqual(self.queue.call_count, 2)
        self.assertEqual(relay.inbox(self.state, "owner", 1)["items"][0]["status"], "FAILED")
        with self.assertRaises(ValueError):
            relay.acknowledge(self.state, receipt, None)

    def test_filter_omissions_remain_pending(self):
        self.profile["filter_thread"] = "filter"
        self.poll([job(1), job(2), job(3, "FAILED")])
        page = relay.inbox(self.state, "filter", 1)
        relay.acknowledge(self.state, page["receipt"], str(page["items"][0]["seq"]))
        self.assertEqual(len(relay.pending(self.state, "filter")), 1)
        self.assertEqual(len(relay.pending(self.state, "owner")), 2)
        self.state["wakes"]["filter"]["since"] = 0
        self.poll([])
        self.assertEqual(len(relay.pending(self.state, "owner")), 3)
        self.assertEqual(self.queue.call_count, 2)

    def test_lost_connection_is_not_an_exit(self):
        owner = dict(queue_id="batch", pid=42, start_ticks=99, terminal=False, presence="absent")
        self.poll([], owner)
        self.poll([], dict(owner, presence="unknown"))
        self.poll([], owner)
        self.assertFalse(self.queue.called)
        self.poll([], owner)
        self.assertEqual(self.queue.call_count, 1)

    def test_no_blind_resend(self):
        self.queue.side_effect = subprocess.TimeoutExpired("fake-codex", 1)
        self.poll([job(1)])
        self.poll([job(2)])
        self.assertEqual(self.queue.call_count, 1)
        self.assertEqual(self.state["wakes"]["owner"]["delivery"], "check_delivery")


if __name__ == "__main__":
    unittest.main()
