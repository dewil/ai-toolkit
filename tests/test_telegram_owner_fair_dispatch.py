import unittest
from collections import deque

import test_telegram_owner_folder as F
import test_telegram_owner_overflow as O
import test_telegram_session_owner_fakes as fakes
from test_telegram_session_owner_fakes import read_status, run, send_request, write_package

LOGGER = 'telegram_owner_telethon'


class OverflowCauses(unittest.IsolatedAsyncioTestCase):
    setUp = O.AdapterShortUpdates.setUp
    events_for = O.AdapterShortUpdates.events_for
    short = O.AdapterShortUpdates.short
    kinds = O.AdapterShortUpdates.kinds

    def lines(self, cm):
        import re
        out = []
        for r in cm.records:
            m = re.search(r'OWNER_OVERFLOW cause=(\w+) count=(\d+) queue_depth=(\d+)$', r.getMessage())
            if m:
                out.append(m.groups())
        return out

    def text(self, cm):
        return '\n'.join(r.getMessage() for r in cm.records)

    async def test_too_long_causes_one_line_without_leak(self):
        for name, cause, attrs in (('UpdatesTooLong', 'updates_too_long', {}),
                                   ('UpdateChannelTooLong', 'channel_too_long', {'channel_id': 777777})):
            with self.subTest(cause), self.assertLogs(LOGGER, level='WARNING') as cm:
                result = await self.events_for(self.short(name, **attrs))
            self.assertIn('overflow', self.kinds(result))
            self.assertEqual(self.lines(cm), [(cause, '1', '1')])
            self.assertNotIn('777777', self.text(cm))
        self.a._updates = deque([self.short('UpdatesTooLong'), self.short('UpdatesTooLong')])
        with self.assertLogs(LOGGER, level='WARNING') as cm:
            await self.a.events()
        self.assertEqual(self.lines(cm), [('updates_too_long', '2', '2')])

    async def test_mirrored_short_marked_and_unregistered_silent(self):
        base = dict(id=1, message='SECRET-body', out=False, pts=1, pts_count=1, date=0)
        with self.assertLogs(LOGGER, level='WARNING') as cm:
            result = await self.events_for(self.short('UpdateShortMessage', user_id=1, **base))
        self.assertIn('overflow', self.kinds(result))
        self.assertEqual([x[0] for x in self.lines(cm)], ['mirrored_short_update'])
        self.assertNotIn('SECRET-body', self.text(cm))
        with self.assertNoLogs(LOGGER, level='WARNING'):
            result = await self.events_for(self.short('UpdateShortMessage', user_id=999, **base))
        self.assertNotIn('overflow', self.kinds(result))

    async def test_raw_buffer_full_marked_once(self):
        class Raw:
            pass
        self.a._updates = deque()
        with self.assertLogs(LOGGER, level='WARNING') as cm:
            for _ in range(100000):
                await self.a._enqueue(Raw())
            result = await self.a.events()
        self.assertIn('overflow', self.kinds(result))
        self.assertEqual([x[0] for x in self.lines(cm)], ['raw_buffer_full'])


class FolderSendFairness(fakes.Base):
    ids = (2001, 2002, 2003, 2004)
    envelope = F.FolderRead.envelope

    def setUp(self):
        super().setUp()
        self.clock, self.store, self.port = fakes.FakeClock(), fakes.FakeStore(), F.FolderPort()
        self.port.channels = [{'id': i, 'title': 'C%d' % i, 'username': None} for i in self.ids]
        self.port.rows = {i: [] for i in self.ids}
        self.root = self.env.root('a')
        self.owner = self.env.make_owner(tg=self.port, clock=self.clock, store=self.store,
                                         folders={F.FOLDER: F.TITLE})
        self.assertEqual(run(self.owner.start())['code'], 'READY')
        self.addCleanup(lambda: run(self.owner.close()))
        self.calls, orig = [], self.port._log

        def log(name, *a, **k):
            self.calls.append(name)
            return orig(name, *a, **k)
        self.port._log = log

    def folder(self):
        q = self.envelope(expires_at=self.clock.utc() + 3600)
        write_package(self.root, q)
        return q

    def send(self):
        r = send_request(now=self.clock.utc())
        write_package(self.root, r)
        return r

    def step(self, n=1, dt=0):
        for _ in range(n):
            run(self.owner.step())
            self.clock.advance(dt)

    def seq(self):
        return ['F' if n == 'folder_messages' else 'S'
                for n in self.calls if n == 'folder_messages' or 'send' in n]

    def finish(self, q, dt=0):
        for _ in range(20):
            st = read_status(self.root, q['request_id']) or {}
            if st.get('state') in ('refreshed', 'rejected'):
                break
            self.step(1, dt)
        self.assertEqual((st.get('state'), st.get('code')), ('refreshed', 'FOLDER_READ'))

    def test_ready_send_takes_one_turn_between_channels(self):
        q = self.folder()
        self.step()
        self.assertEqual(self.seq(), ['F'])
        self.send()
        self.step()
        self.assertEqual(self.seq(), ['F', 'S'])
        self.finish(q)
        self.assertEqual(self.seq()[:2], ['F', 'S'])

    def test_many_sends_do_not_starve_folder(self):
        q = self.folder()
        self.step()
        for _ in range(3):
            self.send()
        self.finish(q, dt=300)
        self.step(6, dt=300)
        s = self.seq()
        self.assertGreaterEqual(s.count('S'), 2)
        last_f = len(s) - 1 - s[::-1].index('F')
        self.assertNotIn('SS', ''.join(s[:last_f + 1]))

    def test_folder_alone_advances_one_portion_per_step(self):
        q = self.folder()
        for k in range(1, len(self.ids) + 1):
            self.step()
            self.assertEqual(self.calls.count('folder_messages'), k)
        self.assertNotIn('S', self.seq())
        self.finish(q)


if __name__ == "__main__":
    unittest.main(verbosity=2)
