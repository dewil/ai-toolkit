import unittest
import uuid

try:
    from tests.test_telegram_owner_recovery_queue import (
        RecoveryBase, FakeClock, FakeTelegram, NOW)
    from tests.test_telegram_session_owner_fakes import (
        send_request, read_status, run, write_file)
except ImportError:
    from test_telegram_owner_recovery_queue import (
        RecoveryBase, FakeClock, FakeTelegram, NOW)
    from test_telegram_session_owner_fakes import (
        send_request, read_status, run, write_file)


def _code(reply):
    if isinstance(reply, dict):
        return reply.get("code")
    return getattr(reply, "code", None)


def _rid(n):
    return str(uuid.UUID(int=0xB0000 + n, version=4))


SCHED_AT = {"at": NOW + 1800, "timezone": None,
            "exact_minute": True, "remind": False}
SCHED_REMIND = {"at": None, "timezone": None,
                "exact_minute": False, "remind": True}


class ScheduleAckTelegram(FakeTelegram):
    async def send(self, request, peer, uploads):
        at = request["schedule"]["at"]
        if at is None:
            return await super().send(request, peer, uploads)
        self._log("send", request, peer, list(uploads))
        self.next_id += 1
        self.scheduled_data = [{"id": self.next_id, "text": request["text"], "at": at}]
        return {"message_ids": [], "scheduled_ids": [self.next_id], "at": at}


class OwnerRecoveryAdmissionTests(RecoveryBase):

    def _root(self):
        return self.env.root("a")

    def _kinds(self, base):
        return [
            ("ordinary", self._short(_rid(base), peer=100)),
            ("scheduled", self._short(_rid(base + 1), peer=200, schedule=dict(SCHED_AT))),
            ("remind", self._short(_rid(base + 2), schedule=dict(SCHED_REMIND))),
        ]

    def _heartbeat_files(self, root):
        found = [p for p in root.rglob("*heartbeat*") if p.is_file()]
        self.assertTrue(found, "synthetic heartbeat file not found")
        return found

    def _drop_heartbeat(self, root):
        for p in self._heartbeat_files(root):
            p.unlink()

    def _drain(self, owner, limit=20):
        for _ in range(limit):
            if not run(owner.step()):
                break

    def test_positive_control_ready_fresh_ordinary(self):
        self._setup_account(state="ready", age=0.0)
        root = self._root()
        rid = _rid(1)
        reply = self._submit(root, self._short(rid))
        self.assertEqual(_code(reply), "WAIT_TIMEOUT")
        self.assertTrue(self._pkg(root, rid).exists())
        self.assertEqual(self._count(root), 1)
        tg = FakeTelegram("a")
        owner = self.env.make_owner(acc="a", tg=tg, clock=FakeClock(utc=NOW, mono=1000.0))
        try:
            self.assertEqual(run(owner.start())["code"], "READY")
            self._drain(owner)
        finally:
            run(owner.close())
        self.assertEqual(len(tg.sends()), 1)
        self.assertEqual(_code(self._status(root, rid)), "SENT")

    def test_unavailable_states_accept_all_kinds(self):
        cases = [
            ("fresh-degraded", "degraded", 0.0, False),
            ("stale-degraded", "degraded", 3600.0, False),
            ("stale-ready", "ready", 3600.0, False),
            ("missing-heartbeat", "degraded", 0.0, True),
        ]
        tg = FakeTelegram("a")
        root = self._root()
        total = 0
        for i, (name, state, age, drop) in enumerate(cases):
            with self.subTest(case=name):
                self._setup_account(state=state, age=age, register=True)
                if drop:
                    self._drop_heartbeat(root)
                for kind, req in self._kinds(10 + i * 10):
                    with self.subTest(kind=kind):
                        reply = self._submit(root, req)
                        self.assertEqual(_code(reply), "QUEUED")
                        rid = req["request_id"]
                        self.assertEqual((reply["request_id"], reply["exit_code"]), (rid, 4))
                        self.assertTrue(self._pkg(root, rid).exists())
                        self.assertEqual(_code(self._status(root, rid)), "QUEUED")
                        total += 1
                        self.assertEqual(self._count(root), total)
        self.assertEqual(tg.sends(), [])

    def test_recovery_processes_scheduled_and_remind(self):
        self._setup_account(state="degraded", age=3600.0)
        root = self._root()
        reqs = self._kinds(100)
        for _, req in reqs:
            self.assertEqual(_code(self._submit(root, req)), "QUEUED")
        self.assertEqual(self._count(root), 3)
        tg = ScheduleAckTelegram("a")
        owner = self.env.make_owner(acc="a", tg=tg, clock=FakeClock(utc=NOW + 90, mono=1000.0))
        try:
            self.assertEqual(run(owner.start())["code"], "READY")
            self._drain(owner)
        finally:
            run(owner.close())
        self.assertEqual(len(tg.sends()), 3)
        for n, code in ((100, "SENT"), (101, "SCHEDULED"), (102, "SCHEDULED")):
            self.assertEqual(_code(self._status(root, _rid(n))), code)
        self.assertEqual(self._status(root, _rid(101))["result"]["at"], NOW + 1800)
        self.assertIn(self._status(root, _rid(102))["result"]["at"] - (NOW + 90), range(181, 240))

    def test_stopping_pause_even_when_stale(self):
        root = self._root()
        for i, age in enumerate((0.0, 3600.0)):
            with self.subTest(age=age):
                self._setup_account(state="stopping", age=age)
                rid = _rid(200 + i)
                reply = self._submit(root, self._short(rid))
                self._assert_refused(root, rid, reply)
                self.assertEqual(self._count(root), 0)
                self.assertNotEqual(_code(reply), "QUEUED")

    def test_unsafe_registration_and_malformed_heartbeat_refused(self):
        root = self._root()
        self._setup_account(state="degraded", age=0.0, register=False)
        rid = _rid(300)
        reply = self._submit(root, self._short(rid))
        self._assert_refused(root, rid, reply)
        self._drop_heartbeat(root)
        rid = _rid(301)
        reply = self._submit(root, self._short(rid))
        self._assert_refused(root, rid, reply)
        self._setup_account(state="degraded", age=0.0, register=True)
        for p in self._heartbeat_files(root):
            write_file(p, b"{not valid json", 0o600)
        rid = _rid(302)
        reply = self._submit(root, self._short(rid))
        self._assert_refused(root, rid, reply)
        self.assertNotEqual(_code(reply), "QUEUED")
        self.assertEqual(self._count(root), 0)

    def test_dedupe_before_processing_and_id_conflict(self):
        self._setup_account(state="degraded", age=3600.0)
        root = self._root()
        rid = _rid(400)
        req = self._short(rid)
        self.assertEqual(_code(self._submit(root, req)), "QUEUED")
        before = self._pkg(root, rid).read_bytes()
        self.assertEqual(_code(self._submit(root, req)), "QUEUED")
        self.assertEqual(self._count(root), 1)
        self.assertEqual(self._pkg(root, rid).read_bytes(), before)
        changed = send_request(account="a", text="Другой текст", rid=rid)
        reply = self._submit(root, changed)
        self.assertEqual(_code(reply), "REQUEST_ID_CONFLICT")
        self.assertEqual(self._count(root), 1)
        self.assertEqual(self._pkg(root, rid).read_bytes(), before)
        self.assertIsNotNone(self._status(root, rid))
        tg = FakeTelegram("a")
        owner = self.env.make_owner(acc="a", tg=tg, clock=FakeClock(utc=NOW, mono=1000.0))
        try:
            run(owner.start())
            self._drain(owner)
        finally:
            run(owner.close())
        self.assertEqual(len(tg.sends()), 1)

    def test_expired_request_not_sent_after_recovery(self):
        self._setup_account(state="degraded", age=0.0)
        root = self._root()
        rid = _rid(500)
        self.assertEqual(_code(self._submit(root, self._short(rid, ttl=30, schedule=dict(SCHED_REMIND)))), "QUEUED")
        tg = FakeTelegram("a")
        owner = self.env.make_owner(
            acc="a", tg=tg, clock=FakeClock(utc=NOW + 3600, mono=1000.0))
        try:
            run(owner.start())
            self._drain(owner)
        finally:
            run(owner.close())
        self.assertEqual(tg.sends(), [])
        self.assertEqual(_code(self._status(root, rid)), "REQUEST_EXPIRED")


if __name__ == "__main__":
    unittest.main()
