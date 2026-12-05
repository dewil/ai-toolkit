# tests/test_telegram_owner_history_retention.py
import json
import unittest
import uuid

try:
    from tests.test_telegram_session_owner_fakes import (
        Base, FakeClock, FakeTelegram, NOW, read_status, refresh_request, run, write_package)
except ModuleNotFoundError:
    from test_telegram_session_owner_fakes import (
        Base, FakeClock, FakeTelegram, NOW, read_status, refresh_request, run, write_package)

TTL = 90 * 86400


def msg(i, text='t', date=NOW):
    return {'id': i, 'type': 'message', 'date_unixtime': str(int(date)), 'text': text, 'topic_id': None}


class Rec(FakeTelegram):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.hist = []
        self.history_data = {}
        self.recent_data = {}

    async def history(self, peer, *, after_id, limit, topic_id=None, download_media=False):
        self.hist.append((after_id, limit, topic_id, download_media))
        rows = [m for m in self.history_data.get(peer['id'], []) if m['id'] > after_id]
        return rows[:limit]

    async def recent(self, peer, *, limit, topic_id=None):
        return self.recent_data.get(peer['id'], [])[-limit:]


class HistoryRetentionTest(Base):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.tg = Rec('a')
        self.mirror = self.env.projects / 'chat1'
        self.mirror.mkdir(parents=True, exist_ok=True)

    def put(self, name, ids, text='old'):
        doc = {'name': 'chat1', 'type': 'personal_chat', 'id': 1001, 'topics': [],
               'messages': [msg(i, text, NOW - 400 * 86400) for i in ids]}
        p = self.mirror / name
        p.write_text(json.dumps(doc))
        p.chmod(0o600)

    def start(self, seed=None):
        for name, ids in (seed or {}).items():
            self.put(name, ids)
        self.owner = self.env.make_owner('a', tg=self.tg, clock=self.clock,
                                         destinations=[self.env.destination()])
        self.assertEqual(run(self.owner.start())['code'], 'READY')
        self.addCleanup(lambda: run(self.owner.close()))
        run(self.owner.step())

    def age(self, seconds):
        self.clock.advance(seconds)
        run(self.owner.step())
        run(self.owner.step())

    def msgs(self, name='result.json'):
        p = self.mirror / name
        return json.loads(p.read_text())['messages'] if p.exists() else []

    def ids(self, name='result.json'):
        return [m['id'] for m in self.msgs(name)]

    def feed(self, *items):
        self.tg.history_data[1001] = list(items)
        self.tg.recent_data[1001] = list(items)

    def refresh(self, n):
        rid = str(uuid.UUID(int=n, version=4))
        write_package(self.env.root('a'), refresh_request(rid=rid, now=self.clock.utc()))
        for _ in range(3):
            run(self.owner.step())
        return read_status(self.env.root('a'), rid) or {}

    def test_legacy_record_gets_full_ttl_from_transition_mark(self):
        self.start({'result.json': [1, 2]})
        self.age(TTL - 3600)
        self.assertEqual(self.ids(), [1, 2])
        self.age(3600)  # boundary: loaded_at <= utc - TTL is deleted
        self.assertEqual(self.ids(), [])

    def test_new_record_ttl_counts_from_load_not_message_date(self):
        self.start()
        self.feed(msg(7, 'x', NOW - 300 * 86400))
        self.assertEqual(self.refresh(1).get('state'), 'refreshed')
        self.assertEqual(self.ids(), [7])
        self.age(TTL - 3600)
        self.assertEqual(self.ids(), [7])
        self.age(3600)
        self.assertEqual(self.ids(), [])

    def test_edit_does_not_extend_ttl(self):
        self.start()
        self.feed(msg(7, 'v1'))
        self.refresh(1)
        self.age(TTL // 2)
        self.feed({**msg(7, 'v2'), 'edited_unixtime': str(int(NOW + 1))})
        self.refresh(2)
        self.assertEqual([m['text'] for m in self.msgs()], ['v2'])
        self.age(TTL - TTL // 2 - 3600)
        self.assertEqual(self.ids(), [7])
        self.age(3600)
        self.assertEqual(self.ids(), [])

    def test_empty_snapshot_keeps_cursor_and_stale_input_does_not_resurrect(self):
        self.start()
        self.feed(msg(7))
        first = self.refresh(1)
        cursor = first['result']['cursor']
        self.assertGreaterEqual(cursor, 7)
        self.age(TTL)
        self.assertEqual(self.ids(), [])
        self.tg.hist.clear()
        second = self.refresh(2)  # history and recent still return old id 7
        self.assertEqual(self.ids(), [])
        self.assertGreaterEqual(second['result']['cursor'], cursor)
        self.assertTrue(self.tg.hist)
        self.assertTrue(all(h[0] >= 7 for h in self.tg.hist), self.tg.hist)

    def test_prev_and_generated_backups_expire_foreign_files_stay(self):
        names = ['result.json', 'result.prev.json', 'result.pre-migration.json', 'result.pre-repair.json']
        (self.mirror / 'notes.json').write_text('{"x": 1}')
        self.start({n: [i] for i, n in enumerate(names, 1)})
        self.age(TTL - 3600)
        self.assertEqual([self.ids(n) for n in names], [[1], [2], [3], [4]])
        self.age(3600)
        self.assertEqual([self.ids(n) for n in names], [[], [], [], []])
        self.assertEqual((self.mirror / 'notes.json').read_text(), '{"x": 1}')

    def test_utc_jump_over_five_minutes_keeps_content(self):
        self.start({'result.json': [1]})
        self.clock.advance(3600)
        self.clock._utc += TTL + 10  # UTC moved, monotonic did not
        run(self.owner.step())
        run(self.owner.step())
        self.assertEqual(self.ids(), [1])

if __name__ == "__main__":
    unittest.main()
