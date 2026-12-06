import hashlib
import json
import os
import unittest
import uuid

from test_telegram_session_owner_fakes import (
    Base, FakeClock, FakeRNG, FakeTelegram, NOW, run, write_package,
    read_status, write_file, send_request, import_client, write_heartbeat,
)


class AliasTelegram(FakeTelegram):
    """Псевдоним 'alias' разрешается в тот же канонический чат 100."""

    def resolve(self, account, peer):
        return super().resolve(account, 100 if peer == "alias" else peer)


def request_id(label):
    return str(uuid.UUID(bytes=hashlib.sha256(label.encode()).digest()[:16], version=4))


def mk(rid, peer, text, **kw):
    return send_request(rid=request_id(rid), peer=peer, text=text, **kw)


class OwnerPacedQueueTest(Base):
    def _start(self, clock, tg=None):
        tg = tg or AliasTelegram("a")
        owner = self.env.make_owner(
            "a", clock=clock, rng=FakeRNG(uniform=0), tg=tg)
        self.assertEqual(run(owner.start())["code"], "READY")
        self.addCleanup(lambda: run(owner.close()))
        return owner, tg

    def _pump(self, owner, n=3):
        for _ in range(n):
            run(owner.step())

    def _publish(self, req, mtime_offset):
        pkg = write_package(self.env.root("a"), req)
        ts = NOW + mtime_offset
        os.utime(pkg / "request.json", (ts, ts))
        return pkg

    def _st(self, rid):
        s = read_status(self.env.root("a"), request_id(rid))
        return "" if s is None else json.dumps(s, default=str)

    def _seed(self, owner, rid, peer):
        self._publish(mk(rid, peer, "a"), 0)
        self._pump(owner)
        self.assertIn("SENT", self._st(rid))  # предусловие: пауза создана

    # TG-PACE-01
    def test_second_send_queued_then_sent_once_same_uuid(self):
        clock = FakeClock()
        owner, tg = self._start(clock)
        self._seed(owner, "seed-1", 100)
        self._publish(mk("second-1", 100, "b", expires_at=None), 1)
        self._pump(owner)
        self.assertIn("QUEUED", self._st("second-1"))
        self.assertEqual(len(tg.sends()), 1)
        self.assertIn("QUEUED",
                      str(import_client().status(
                          self.env.root("a"), request_id("second-1"), clock=clock)))
        clock.advance(45)
        self._pump(owner)
        self.assertIn("SENT", self._st("second-1"))
        self.assertEqual(len(tg.sends()), 2)
        self._pump(owner)  # повторная обработка не дублирует RPC
        self.assertEqual(len(tg.sends()), 2)
        self.assertIn("SENT", self._st("second-1"))
        run(owner.close())

    # TG-PACE-02
    def test_fifo_by_envelope_write_time_across_alias_and_restart(self):
        clock = FakeClock()
        owner, tg = self._start(clock)
        self._seed(owner, "seed-2", 100)
        # Вызовом позже, но mtime раньше: должна идти первой.
        self._publish(mk("late-call", 100, "c", expires_at=None), 20)
        self._publish(mk("early-mtime", "alias", "b", expires_at=None), 10)
        self._publish(mk("other-chat", 200, "d", expires_at=None), 30)
        self._pump(owner)
        self.assertIn("SENT", self._st("other-chat"))  # чужой чат не ждет
        self.assertIn("QUEUED", self._st("early-mtime"))
        self.assertIn("QUEUED", self._st("late-call"))
        run(owner.close())

        owner, tg2 = self._start(clock, AliasTelegram("a"))
        self._pump(owner)
        self.assertEqual(len(tg2.sends()), 0)  # темп пережил перезапуск
        clock.advance(45)
        self._pump(owner)
        self.assertIn("SENT", self._st("early-mtime"))
        self.assertIn("QUEUED", self._st("late-call"))
        self.assertEqual(len(tg2.sends()), 1)
        clock.advance(45)
        self._pump(owner)
        self.assertIn("SENT", self._st("late-call"))
        self.assertEqual(len(tg2.sends()), 2)
        run(owner.close())

    # TG-PACE-03: граница срока
    def test_explicit_expiry_boundary_no_rpc(self):
        clock = FakeClock()
        owner, tg = self._start(clock)
        self._seed(owner, "seed-3", 100)
        self._publish(
            mk("edge", 100, "b", expires_at=NOW + 45), 1)
        self._pump(owner)
        self.assertIn("QUEUED", self._st("edge"))
        clock.advance(45)  # now == expires_at
        self._pump(owner)
        self.assertIn("REQUEST_EXPIRED", self._st("edge"))
        self.assertEqual(len(tg.sends()), 1)  # только seed
        run(owner.close())

    # TG-PACE-03: положительные контроли
    def test_control_before_expiry_and_no_expiry_after_five_minutes(self):
        clock = FakeClock()
        owner, tg = self._start(clock)
        self._seed(owner, "seed-4", 100)
        self._publish(mk("num", 100, "b", expires_at=NOW + 46), 1)
        self._publish(mk("never", 100, "c", expires_at=None), 2)
        clock.advance(45)
        self._pump(owner)
        self.assertIn("SENT", self._st("num"))
        self.assertIn("QUEUED", self._st("never"))
        clock.advance(301)
        self._pump(owner)
        self.assertIn("SENT", self._st("never"))
        self.assertEqual(len(tg.sends()), 3)
        run(owner.close())


if __name__ == "__main__":
    unittest.main()
