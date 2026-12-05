# tests/test_telegram_owner_history_reload.py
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
        self.hook = None

    async def history(self, peer, *, after_id, limit, topic_id=None, download_media=False):
        self.hist.append((after_id, limit, topic_id, download_media))
        if self.hook:
            self.hook(len(self.hist))
        rows = [m for m in self.history_data.get(peer['id'], []) if m['id'] > after_id]
        return rows[:limit]

    async def recent(self, peer, *, limit, topic_id=None):
        return self.recent_data.get(peer['id'], [])[-limit:]


class HistoryReloadTest(Base):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.tg = Rec('a')
        self.mirror = self.env.projects / 'chat1'
        self.mirror.mkdir(parents=True, exist_ok=True)
        self.dests = [self.env.destination()]

    def put(self, d, ids, text, peer=1001):
        doc = {'name': 'chat1', 'type': 'personal_chat', 'id': peer, 'topics': [],
               'messages': [msg(i, text, NOW - 400 * 86400) for i in ids]}
        p = d / 'result.json'
        p.write_text(json.dumps(doc))
        p.chmod(0o600)

    def start(self):
        self.owner = self.env.make_owner('a', tg=self.tg, clock=self.clock, destinations=self.dests)
        self.assertEqual(run(self.owner.start())['code'], 'READY')
        self.addCleanup(lambda: run(self.owner.close()))
        run(self.owner.step())

    def ids(self):
        return [m['id'] for m in json.loads((self.mirror / 'result.json').read_text())['messages']]

    def reload_req(self, n):
        req = refresh_request(rid=str(uuid.UUID(int=n, version=4)), now=self.clock.utc())
        req['operation'] = 'reload_history'
        req.pop('checkpoint')
        return req

    def drive(self, req, steps=20, resend=True):
        root, rid = self.env.root('a'), req['request_id']
        if resend:
            write_package(root, req)
        st = {}
        for _ in range(steps):
            run(self.owner.step())
            st = read_status(root, rid) or {}
            if st.get('state') in ('refreshed', 'rejected'):
                break
        return st

    def age(self, seconds):
        self.clock.advance(seconds)
        run(self.owner.step())
        run(self.owner.step())

    def test_reload_envelope_is_accepted_not_invalid_request(self):
        self.tg.history_data[1001] = [msg(1)]
        self.start()
        control = self.drive(refresh_request(now=self.clock.utc()))
        self.assertEqual((control['state'], control['code']), ('refreshed', 'REFRESHED'))
        st = self.drive(self.reload_req(1))
        self.assertNotEqual(st.get('code'), 'INVALID_REQUEST')
        self.assertEqual(st.get('state'), 'refreshed')

    def test_reload_restores_expired_text_with_receipt_and_new_ttl(self):
        self.put(self.mirror, [5], 'old')
        self.start()
        self.age(TTL)
        self.assertEqual(self.ids(), [])
        self.tg.history_data[1001] = [msg(5, 'old restored'), msg(6, 'six')]
        self.tg.recent_data[1001] = []
        self.tg.hist.clear()
        req = self.reload_req(2)
        st = self.drive(req)
        self.assertEqual((st.get('state'), st.get('code'), st.get('exit_code')), ('refreshed', 'HISTORY_RELOADED', 0))
        res = st['result']
        self.assertEqual((res['destination_id'], res['message_count']), ('d1', 2))
        self.assertEqual(res['updated_at'], self.clock.utc())
        self.assertGreaterEqual(res['cursor'], 6)
        self.assertEqual(self.tg.hist[0][0], 0)
        self.assertIn('old restored', json.dumps(json.loads((self.mirror / 'result.json').read_text())))
        calls = len(self.tg.hist)
        self.assertEqual(self.drive(req), st)  # same UUID returns the pinned result
        self.assertEqual(len(self.tg.hist), calls)
        self.age(TTL - 3600)
        self.assertEqual(sorted(self.ids()), [5, 6])
        self.age(3600)  # TTL counted from publication
        self.assertEqual(self.ids(), [])

    def test_reload_pages_without_media_and_leaves_other_mirror(self):
        other = self.env.projects / 'chat2'
        other.mkdir(parents=True, exist_ok=True)
        self.put(other, [900], 'other', peer=1002)
        self.dests = [self.env.destination(), self.env.destination('d2', 1002, 'chat2')]
        self.start()
        before = (other / 'result.json').read_bytes()
        self.tg.hist.clear()
        self.tg.history_data[1001] = [msg(i) for i in range(1, 103)]
        self.tg.hook = lambda n: self.clock.advance(7)
        st = self.drive(self.reload_req(3))
        self.assertEqual(st.get('code'), 'HISTORY_RELOADED')
        self.assertEqual(st['result']['message_count'], 102)
        self.assertEqual(st['result']['updated_at'], self.clock.utc())
        self.assertGreaterEqual(len(self.tg.hist), 2)
        self.assertEqual(self.tg.hist[0][0], 0)
        afters = [h[0] for h in self.tg.hist]
        self.assertEqual(afters, sorted(set(afters)))
        self.assertTrue(all(h[3] is False for h in self.tg.hist), self.tg.hist)
        self.assertEqual(sorted(self.ids()), list(range(1, 103)))
        self.assertEqual((other / 'result.json').read_bytes(), before)

    def test_second_page_failure_keeps_previous_snapshot(self):
        self.put(self.mirror, [1], 'keep')
        self.start()
        before = (self.mirror / 'result.json').read_bytes()
        self.tg.hist.clear()
        self.tg.history_data[1001] = [msg(i, 'new') for i in range(1, 103)]

        def boom(n):
            if n == 2:
                raise RuntimeError('page2')
        self.tg.hook = boom
        st = self.drive(self.reload_req(4), steps=8)
        self.assertGreaterEqual(len(self.tg.hist), 2)  # second page was really attempted
        self.assertNotEqual(st.get('code'), 'HISTORY_RELOADED')
        self.assertEqual((self.mirror / 'result.json').read_bytes(), before)

if __name__ == "__main__":
    unittest.main()
