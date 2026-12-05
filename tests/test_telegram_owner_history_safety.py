"""Crash recovery and subscriber boundaries on the synthetic owner port."""
import json
import unittest
import uuid

import test_telegram_owner_topic_scope as topic_fixture
from test_telegram_owner_history_reload import Rec, TTL, msg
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
        # Telegram returns a previously unseen ID between the regular
        # checkpoint and the newest event. It also restores a truly old ID.
        self.tg.history_data[1001] = [msg(5), msg(10), msg(15), msg(20)]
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
        self.assertEqual(self.ids(), [5, 10, 15, 20, 30])
        self.assertEqual(self.ids('result.prev.json'), [5, 10])

    def test_reload_from_empty_mirror_uses_durable_expired_cursor(self):
        self.seed('result.json', [10])
        owner = self.start()
        self.clock.advance(TTL)
        run(owner.step())
        self.assertEqual(self.ids(), [])
        self.tg.history_data[1001] = [msg(5), msg(10), msg(15)]
        request = self.submit()
        run(owner.step())
        reply = read_status(self.root, request)
        self.assertEqual((reply['code'], reply['result']['cursor']), ('HISTORY_RELOADED', 15))
        self.assertEqual(self.ids(), [5, 10, 15])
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


class TopicPort(topic_fixture.ScopedTelegram):
    def __init__(self):
        super().__init__('a')
        self.fail_after = 109
        self.reload_calls = []

    async def history(self, peer, *, after_id, limit, download_media=None, **kw):
        if download_media is not None:
            self.reload_calls.append((after_id, kw.get('topic_id'), download_media))
        elif after_id == self.fail_after:
            from telegram_owner_client import _Error
            self.fail_after = None
            raise _Error('FIXTURE_INTERRUPTED_TOPIC_READ')
        return await super().history(peer, after_id=after_id, limit=limit, **kw)


class TopicHistorySafety(Base):
    def test_complete_reload_finishes_interrupted_first_topic_read(self):
        port = TopicPort()
        topic = topic_fixture.TOPIC
        port.chat_records = [topic_fixture._rec(mid, topic) for mid in range(10, 110)]
        port.chat_records += [topic_fixture._rec(120, topic),
                              topic_fixture._rec(125, topic_fixture.OTHER_TOPIC)]
        destination = self.env.destination('d1', topic_fixture.PEER, 'scoped')
        destination['project_config'] = {'topic_only': True, 'topic_id': topic, 'media': False}
        clock = FakeClock()
        owner = self.env.make_owner(tg=port, clock=clock, destinations=[destination])
        self.assertEqual(run(owner.start())['code'], 'READY')
        self.addCleanup(lambda: run(owner.close()))
        root = self.env.root('a')
        mirror = self.env.projects / 'scoped'
        self.assertFalse((mirror / 'result.json').exists())
        original = refresh_request(now=clock.utc())
        write_package(root, original)
        run(owner.step())
        self.assertEqual(read_status(root, original['request_id'])['code'], 'FIXTURE_INTERRUPTED_TOPIC_READ')
        state_path = mirror / '.telegram-owner-state.json'
        partial = json.loads(state_path.read_bytes())
        self.assertEqual(partial['catchup']['after_id'], 109)
        self.assertTrue(partial['bootstrapping'])
        self.assertEqual(len(json.loads((mirror / 'result.json').read_bytes())['messages']), 100)

        request = refresh_request(now=clock.utc())
        request['operation'] = 'reload_history'
        request.pop('checkpoint')
        write_package(root, request)
        for _ in range(3):
            run(owner.step())
        self.assertEqual(read_status(root, request['request_id'])['code'], 'HISTORY_RELOADED')
        self.assertEqual(port.reload_calls, [(0, topic, False), (109, topic, False)])
        state = json.loads(state_path.read_bytes())
        self.assertNotIn('catchup', state)
        self.assertNotIn('bootstrapping', state)
        expected = list(range(10, 110)) + [120]
        for name in ('result.json', 'result.prev.json'):
            snapshot = json.loads((mirror / name).read_bytes())
            self.assertEqual(snapshot['topic_id'], topic)
            self.assertEqual([r['id'] for r in snapshot['messages']], expected)
        port.chat_records.append(topic_fixture._rec(130, topic))
        check = refresh_request(now=clock.utc())
        write_package(root, check)
        run(owner.step())
        self.assertEqual(read_status(root, check['request_id'])['result']['cursor'], 130)
        updated = json.loads((mirror / 'result.json').read_bytes())
        prev = json.loads((mirror / 'result.prev.json').read_bytes())
        self.assertEqual([r['id'] for r in prev['messages']], expected)
        self.assertEqual([r['id'] for r in updated['messages']], expected + [130])


if __name__ == '__main__':
    unittest.main()
