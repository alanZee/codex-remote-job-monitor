"""只用临时账本和模拟 Codex 队列，禁止对真实会话投递。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                      "skills/academic-zero-token-polling-notification/scripts"))
import poll_terminal as relay
from test_relay import job

OWNER = '10000000-0000-4000-8000-000000000001'
MESSAGE = '20000000-0000-4000-8000-000000000001'


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'relay.json'
        self.profile = dict(thread=OWNER, project="demo", batch_seconds=0, owner_timeout_seconds=60)
        self.state = dict(events={}, ignored_records=0)
        self.clock = self.mock(relay.time, 'time', return_value=100)
        output = f"Queued message {MESSAGE} for thread {OWNER}.\nWarning: already has an active writer"
        self.queue = self.mock(relay.subprocess, 'run',
                               return_value=subprocess.CompletedProcess([], 0, output, ''))

    def mock(self, target, attr, **kw):
        m = patch.object(target, attr, **kw)
        self.addCleanup(m.stop)
        return m.start()

    def poll(self, rows=()):
        relay.apply_snapshot(self.state, dict(cursors={}, events=rows, owner=None, ignored_records=0))
        relay.deliver_ready(self.path, self.state, self.profile, 'fake-codex')
        self.state = json.loads(self.path.read_text())

    def test_ticket_timeout_and_restart(self):
        self.poll([job(1)])
        self.assertEqual(self.state['wakes']['owner']['message_id'], MESSAGE)
        recover = self.mock(relay, 'recover_message', return_value='busy')
        self.clock.return_value = 159
        self.poll()
        recover.assert_not_called()
        self.clock.return_value = 160
        self.poll([job(2)])
        recover.assert_called_once_with(OWNER, MESSAGE)
        self.poll()
        self.assertEqual(recover.call_count, 1)
        self.clock.return_value = 999
        self.poll()
        self.assertEqual(recover.call_count, 2)
        self.assertEqual(self.queue.call_count, 1)
        self.assertEqual(len(relay.pending(self.state, 'owner')), 2)

    def test_read_is_persisted_and_ack_only_covers_visible_items(self):
        self.poll([job(1)])
        with self.assertRaises(ValueError):
            relay.acknowledge(self.state, 'owner:1:1:1', None)
        with patch.object(sys, 'argv', ['relay', '--state-dir', str(self.path.parent), '--inbox', 'owner']), \
                patch('builtins.print') as out:
            self.assertEqual(relay.main(), 0)
        receipt = json.loads(out.call_args.args[0])['receipt']
        self.state = json.loads(self.path.read_text())
        self.assertEqual(self.state['wakes']['owner']['stage'], 'read')
        self.clock.return_value = 500
        with patch.object(relay, 'recover_message') as recover:
            self.poll([job(2)])
            recover.assert_not_called()
        self.assertEqual(self.state['wakes']['owner']['recovery'], 'ack_overdue')
        relay.acknowledge(self.state, receipt, None)
        self.assertEqual(self.state['last_ack']['owner']['stage'], 'accepted')
        self.assertIn('accepted_at', self.state['events']['log:e-1'])
        self.assertNotIn('read_at', self.state['events']['log:e-2'])
        self.poll()
        self.assertEqual(len(relay.pending(self.state, 'owner')), 1)

    def test_uncertain_submission_never_resends(self):
        self.queue.side_effect = subprocess.TimeoutExpired('fake', 1)
        self.poll([job(1)])
        self.clock.return_value = 1000
        self.poll()
        self.assertEqual(self.state['wakes']['owner']['recovery'], 'check_delivery')
        self.assertEqual(self.queue.call_count, 1)

    def test_only_original_head_and_idle_thread_can_start(self):
        rpc = Mock(side_effect=[{'data':[{'id':MESSAGE}]},
            {'thread':{'id':OWNER, 'status':{'type':'notLoaded'}}},
            {'thread':{'id':OWNER, 'status':{'type':'idle'}}},
            {'data':[{'id':MESSAGE}]}, {'turn':{'id':'turn'}}])
        self.assertEqual(relay.resume_head(rpc, OWNER, MESSAGE), 'start_requested')
        self.assertEqual(rpc.call_args.args, ('thread/queue/start',
                         {'threadId':OWNER,'queuedSubmissionId':MESSAGE}))
        for results in ([{'data':[]}], [{'data':[{'id':'other'}]}],
                        [{'data':[{'id':MESSAGE}]},{'thread':{'id':OWNER,'status':{'type':'active'}}}],
                        [{'data':[{'id':MESSAGE}]},{'thread':{'id':OWNER,'status':{'type':'idle'}}},
                         {'data':[]}]):
            rpc = Mock(side_effect=results)
            relay.resume_head(rpc, OWNER, MESSAGE)
            self.assertFalse(any('start' in c.args[0] for c in rpc.call_args_list))

    def test_filter_fallback_does_not_mark_owner_read(self):
        self.profile['filter_thread'] = 'filter'
        self.poll([job(1)])
        relay.inbox(self.state, 'filter', 1)
        self.clock.return_value = 1500
        self.poll()
        self.assertEqual(self.state['wakes']['owner']['stage'], 'queued')
        self.assertNotIn('read_at', relay.pending(self.state, 'owner')[0])

    def test_recovery_bound_and_no_duplicate_starts(self):
        self.poll([job(1)])
        with patch.object(relay, 'recover_message', return_value='start_requested') as recover:
            for instant in [160, 220, 340, 600]:
                self.clock.return_value = instant
                self.poll()
            recover.assert_called_once()
        self.assertEqual(self.state['wakes']['owner']['recovery'], 'start_unconfirmed')
        self.assertEqual(self.queue.call_count, 1)

    def test_recovery_limit(self):
        self.poll([job(1)])
        with patch.object(relay, 'recover_message', return_value='check_service') as recover:
            for instant in [160, 220, 340, 600, 900]:
                self.clock.return_value = instant
                self.poll()
            self.assertEqual(recover.call_count, 3)
        self.assertEqual(self.queue.call_count, 1)
        self.assertEqual(self.state['wakes']['owner']['recovery'], 'check_owner')

    def test_stale_receipt_after_handoff(self):
        self.profile['filter_thread'] = 'filter'
        self.poll([job(1)])
        page = relay.inbox(self.state, 'filter', 1)
        self.clock.return_value = 1100
        self.poll()
        with self.assertRaises(ValueError):
            relay.acknowledge(self.state, page['receipt'], 'none')
        self.assertEqual(len(relay.pending(self.state, 'owner')), 1)
