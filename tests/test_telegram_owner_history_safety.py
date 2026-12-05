"""Crash recovery and subscriber boundaries on the synthetic owner port."""
import json
import unittest
import uuid

from test_telegram_owner_history_reload import Rec, msg
from test_telegram_session_owner_fakes import (
    Base, FakeClock, FakeStore, NOW, read_status, refresh_request, run, write_package,
)
from test_telegram_session_owner_mirror import ev


class Interrupted(BaseException):
    pass


class HistorySafety(Base):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.tg = Rec('a')
        self.store = FakeStore()
        self.destination = self.env.destination()
        self.mirror = self.env.projects / 'chat1'
        self.mirror.mkdir()
        self.root = self.env.root('a')

    def seed(self, path, ids):
        data = {'name': 'chat1', 'type': 'personal_chat', 'id': 1001, 'topics': [],
                'messages': [msg(i) for i in ids]}
        p = self.mirror / path
        p.write_text(json.dumps(data))
        p.chmod(0o600)

    def ids(self, name='result.json'):
        return [r['id'] for r in json.loads((self.mirror / name).read_bytes())['messages']]

    def start(self):
        owner = self.env.make_owner(tg=self.tg, clock=self.clock, store=self.store,
                                    destinations=[self.destination])
        self.assertEqual(run(owner.start())['code'], 'READY')
        self.addCleanup(lambda: run(owner.close()))
        return owner

    def submit(self):
        rid = str(uuid.uuid4())
        now = self.clock.utc()
        write_package(self.root, {'schema_version': 1, 'operation': 'reload_history',
                                  'request_id': rid, 'account': 'a', 'destination_id': 'd1',
                                  'created_at': now, 'expires_at': now + 600})
        return rid

    def test_reload_preserves_pending_deltas_and_quietly_restores_old_ids(self):
        self.seed('result.json', [10, 20])
        self.seed('result.prev.json', [10])
        owner = self.start()
        self.tg.history_data[1001] = [msg(5), msg(10), msg(20), msg(21)]
        request = self.submit()
        run(owner.step())
        self.assertEqual(read_status(self.root, request)['code'], 'HISTORY_RELOADED')
        self.assertEqual(self.ids(), [5, 10, 20, 21])
        self.assertEqual(self.ids('result.prev.json'), [5, 10])

    def test_refresh_after_reload_keeps_pending_messages_visible(self):
        self.seed('result.json', [10])
        self.tg.history_data[1001] = [msg(10)]
        self.tg.recent_data[1001] = [msg(10)]
        owner = self.start()
        original = refresh_request(now=self.clock.utc())
        write_package(self.root, original)
        run(owner.step())
        self.assertEqual(read_status(self.root, original['request_id'])['code'], 'REFRESHED')

        self.tg.event_batches = [[ev('new', msg(20), rev=(NOW + 1, 1))]]
        run(owner.step())
        self.assertEqual(self.ids(), [10, 20])
        self.tg.history_data[1001] = [msg(5), msg(10), msg(20)]
        reload_request = self.submit()
        run(owner.step())
        self.assertEqual(read_status(self.root, reload_request)['code'], 'HISTORY_RELOADED')
        self.assertEqual(self.ids('result.prev.json'), [5, 10])

        self.tg.history_data[1001].append(msg(30))
        self.tg.recent_data[1001] = list(self.tg.history_data[1001])
        ordinary = refresh_request(now=self.clock.utc())
        write_package(self.root, ordinary)
        run(owner.step())
        self.assertEqual(read_status(self.root, ordinary['request_id'])['code'], 'REFRESHED')
        self.assertEqual(self.ids(), [5, 10, 20, 30])
        self.assertEqual(self.ids('result.prev.json'), [5, 10])

    def test_committed_reload_recovers_receipt_without_reading_pages_again(self):
        self.seed('result.json', [10])
        owner = self.start()
        self.tg.history_data[1001] = [msg(5), msg(10)]
        request = self.submit()
        self.store.fail_on[('atomic_write', f'status/{request}.json')] = ('before', Interrupted())
        with self.assertRaises(Interrupted):
            run(owner.step())
        self.assertEqual(self.ids(), [5, 10])
        self.assertIsNone(read_status(self.root, request))
        first = sum(h[3] is False and h[0] == 0 for h in self.tg.hist)
        run(owner.close())
        self.clock.advance(601)
        owner = self.start()
        run(owner.step())
        self.assertEqual(read_status(self.root, request)['code'], 'HISTORY_RELOADED')
        self.assertEqual(sum(h[3] is False and h[0] == 0 for h in self.tg.hist), first)

    def test_expired_uncommitted_reload_does_not_call_history(self):
        self.seed('result.json', [10])
        owner = self.start()
        self.tg.history_data[1001] = [msg(5), msg(10)]
        request = self.submit()
        self.clock.advance(601)
        before = list(self.tg.hist)
        run(owner.step())
        self.assertEqual(read_status(self.root, request)['code'], 'REQUEST_EXPIRED')
        self.assertEqual(self.tg.hist, before)
        self.assertEqual(self.ids(), [10])

    def test_retention_uses_a_record_timestamp_and_preserves_a_malformed_future_one(self):
        self.seed('result.json', [10, 20, 30])
        now = self.clock.utc()
        owner = self.start()
        run(owner.close())
        state = self.mirror / '.telegram-owner-state.json'
        data = json.loads(state.read_bytes())
        data['loaded_at'] = {'10': now - 90 * 86400, '20': 10 ** 400}
        state.write_text(json.dumps(data))
        owner = self.start()
        self.assertEqual(self.ids(), [20, 30])
        self.assertEqual(owner._mirrors[0].cursor(*owner._mirrors[0].load()), 30)

    def test_interrupted_pruning_recovers_without_rewinding_history(self):
        self.seed('result.json', [10])
        self.seed('result.prev.json', [10])
        owner = self.start()
        self.tg.history_data[1001] = [msg(10)]
        self.store.fail_on[('atomic_write', '.telegram-owner-state.json')] = ('before', Interrupted())
        self.clock.advance(90 * 86400)
        with self.assertRaises(Interrupted):
            run(owner.step())
        self.assertTrue((self.mirror / '.telegram-owner-journal.json').is_file())
        run(owner.close())
        self.tg.hist.clear()
        self.start()
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.ids('result.prev.json'), [])
        self.assertTrue(self.tg.hist)
        self.assertTrue(all(h[0] >= 10 for h in self.tg.hist), self.tg.hist)
        self.assertFalse((self.mirror / '.telegram-owner-journal.json').exists())


if __name__ == '__main__':
    unittest.main()
