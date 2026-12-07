"""Офлайн-тесты приема заявок Telegram во время восстановления.

Задача TOOLKIT-TG-RECOVERY-QUEUE-20261207. Только синтетический временный
спул, без сети и реальных сообщений. Положительные контроли (поведение,
которое обязано сохраниться) отделены от RED-тестов нового поведения.
"""
import json
import unittest
import uuid
from pathlib import Path

import test_telegram_session_owner_fakes as _fakes

_Base = _fakes.Base
FakeClock = _fakes.FakeClock
FakeTelegram = _fakes.FakeTelegram
NOW = _fakes.NOW

WINDOW = 180
SHORT_TTL = 300


class RecoveryBase(_Base):
    """Общие заготовки. Своих тестов не содержит."""

    def _fx(self, name):
        fn = getattr(self, name, None)
        return fn if fn is not None else getattr(_fakes, name)

    def setUp(self):
        super().setUp()
        self.client = self._fx('import_client')()

    # --- заготовки спула -------------------------------------------------
    def _setup_account(self, acc='a', *, state='degraded', age=0.0,
                       register=True):
        root = Path(self.env.root(acc))
        self._fx('write_heartbeat')(root, age=age, now=NOW, state=state)
        reg = root / 'installation.json'
        if register:
            self._fx('write_file')(reg, self.env.registry_path.read_bytes())
        elif reg.exists():
            reg.unlink()
        return root

    def _short(self, rid, ttl=SHORT_TTL, account='a', **over):
        req = self._fx('send_request')(account=account, rid=rid, **over)
        req['created_at'] = int(NOW)
        req['expires_at'] = int(NOW) + ttl
        return req

    def _submit(self, root, req, clock=None):
        return self.client.submit(root, req, clock=clock or FakeClock(),
                                  timeout=1)

    def _status(self, root, rid, clock=None):
        return self.client.status(root, rid, clock=clock or FakeClock())

    @staticmethod
    def _pkg(root, rid):
        return Path(root) / 'outbox' / rid / 'request.json'

    @staticmethod
    def _count(root):
        out = Path(root) / 'outbox'
        return len(list(out.iterdir())) if out.is_dir() else 0

    def _assert_refused(self, root, rid, resp, code=None):
        self.assertNotEqual(resp.get('code'), 'QUEUED', resp)
        self.assertNotEqual(resp.get('exit_code'), 0, resp)
        if code is not None:
            self.assertEqual(resp.get('code'), code, resp)
        self.assertFalse(self._pkg(root, rid).exists())


class RecoveryControlTests(RecoveryBase):
    """Положительные контроли: отказы, которые обязаны сохраниться."""

    def test_control_refusals_keep_old_behavior(self):
        """Остановка приёма, будущий heartbeat и неверная регистрация блокируют запись."""
        cases = [
            ('stopping', dict(state='stopping', age=1.0), None),
            ('будущий heartbeat', dict(age=-30.0), 'OWNER_UNAVAILABLE'),
            ('нет регистрации', dict(age=5.0, register=False), None),
        ]
        for title, kw, code in cases:
            with self.subTest(title):
                root = self._setup_account(**kw)
                rid = str(uuid.uuid4())
                resp = self._submit(root, self._short(rid))
                self._assert_refused(root, rid, resp, code)

        with self.subTest('регистрация указывает на другой корень'):
            root = self._setup_account(age=5.0)
            reg_path = root / 'installation.json'
            data = json.loads(reg_path.read_text(encoding='utf-8'))
            data['accounts']['a']['owner_root'] = str(
                Path(self.env.root('b')))
            self._fx('write_file')(
                reg_path, json.dumps(data).encode('utf-8'))
            rid = str(uuid.uuid4())
            resp = self._submit(root, self._short(rid))
            self._assert_refused(root, rid, resp)

    def test_stale_heartbeat_refuses_refresh_and_reaction(self):
        def request(operation, **fields):
            return {"schema_version": 1, "request_id": str(uuid.uuid4()),
                    "account": "a", "created_at": NOW, "expires_at": NOW + 300,
                    "operation": operation, "destination_id": "d1", **fields}

        operations = (("refresh", {"checkpoint": True}), ("react", {"message_id": 1}))
        root = self._setup_account(state="ready")
        for operation, fields in operations:
            control = request(operation, **fields)
            self.assertEqual(self._submit(root, control)["code"], "WAIT_TIMEOUT")
            self.assertTrue(self._pkg(root, control["request_id"]).is_file())

        root = self._setup_account(state="degraded", age=1)
        refresh = request("refresh", checkpoint=True)
        self.assertEqual(self._submit(root, refresh)["code"], "QUEUED")
        reaction = request("react", message_id=1)
        self._assert_refused(root, reaction["request_id"], self._submit(root, reaction),
                             "OWNER_UNAVAILABLE")

        for state, age in (("ready", 16), ("degraded", WINDOW + 1)):
            root = self._setup_account(state=state, age=age)
            for operation, fields in operations:
                with self.subTest(state=state, operation=operation):
                    denied = request(operation, **fields)
                    self._assert_refused(root, denied["request_id"], self._submit(root, denied),
                                         "OWNER_UNAVAILABLE")

    def test_control_degraded_rejects_bad_envelopes(self):
        """Будущий и истекший конверты в degraded не пишутся в outbox."""
        root = self._setup_account(age=5.0)
        for ttl in (SHORT_TTL + 1, 7 * 86400):
            with self.subTest(valid_explicit_ttl=ttl):
                rid = str(uuid.uuid4())
                reply = self._submit(root, self._short(rid, ttl=ttl))
                self.assertEqual(reply['code'], 'QUEUED')
                self.assertTrue(self._pkg(root, rid).is_file())
        cases = {}

        def future(r):
            req = self._short(r)
            req['created_at'] = int(NOW) + 1
            req['expires_at'] = int(NOW) + 1 + SHORT_TTL
            return req

        def at_expiry(r):
            req = self._short(r)
            req['created_at'] = int(NOW) - 60
            req['expires_at'] = int(NOW)
            return req

        cases['created_at в будущем'] = future
        cases['now == expires_at'] = at_expiry
        for title, build in cases.items():
            with self.subTest(title):
                rid = str(uuid.uuid4())
                resp = self._submit(root, build(rid))
                code = 'REQUEST_EXPIRED' if title == 'now == expires_at' else 'OWNER_UNAVAILABLE'
                self._assert_refused(root, rid, resp, code)


class RecoveryRedTests(RecoveryBase):
    """RED: падают на старом поведении (отказ в degraded)."""

    def test_degraded_window_queues_once(self):
        """TG-QUEUE-01: age 0, 16, 100 и ровно 180 -> один пакет, QUEUED,
        код 4, исходный UUID."""
        for age in (0.0, 16.0, 100.0, float(WINDOW)):
            with self.subTest(age=age):
                root = self._setup_account(age=age)
                rid = str(uuid.uuid4())
                count_before = self._count(root)
                resp = self._submit(root, self._short(rid))
                self.assertEqual(resp.get('code'), 'QUEUED', resp)
                self.assertEqual(resp.get('exit_code'), 4, resp)
                self.assertEqual(resp.get('request_id'), rid)
                self.assertTrue(self._pkg(root, rid).is_file())
                self.assertEqual(self._count(root), count_before + 1)

    def test_account_state_is_independent(self):
        """Пауза приёма одного аккаунта сохраняет приём на другом."""
        root_a = self._setup_account('a', state='stopping', age=WINDOW + 1)
        root_b = self._setup_account('b', age=10.0)
        rid_a, rid_b = str(uuid.uuid4()), str(uuid.uuid4())
        resp_b = self._submit(root_b, self._short(rid_b, account='b'))
        resp_a = self._submit(root_a, self._short(rid_a, account='a'))
        self.assertEqual(resp_b.get('code'), 'QUEUED', resp_b)
        self._assert_refused(root_a, rid_a, resp_a, 'OWNER_UNAVAILABLE')

    def test_status_sees_published_package_only(self):
        """TG-QUEUE-02: QUEUED до первого ответа обработчика, в том числе
        при повторном чтении после потери подтверждения. Чужой UUID и
        временный пакет заявкой не считаются."""
        root = self._setup_account(age=20.0)
        rid = str(uuid.uuid4())
        resp = self._submit(root, self._short(rid))
        self.assertEqual(resp.get('code'), 'QUEUED', resp)
        for _ in range(2):
            st = self._status(root, rid)
            self.assertEqual(st.get('code'), 'QUEUED', st)
            self.assertEqual(st.get('request_id'), rid)

        foreign = self._status(root, str(uuid.uuid4()))
        self.assertNotEqual(foreign.get('code'), 'QUEUED', foreign)

        tmp_rid = str(uuid.uuid4())
        self._fx('write_package')(
            root, self._short(tmp_rid), where='tmp')
        tmp_st = self._status(root, tmp_rid)
        self.assertNotEqual(tmp_st.get('code'), 'QUEUED', tmp_st)

    def test_resubmit_is_idempotent_and_conflict_keeps_package(self):
        """Повтор с тем же UUID и данными - одна заявка; другие данные -
        REQUEST_ID_CONFLICT; пакет не меняется."""
        root = self._setup_account(age=30.0)
        rid = str(uuid.uuid4())
        first = self._submit(root, self._short(rid))
        self.assertEqual(first.get('code'), 'QUEUED', first)
        path = self._pkg(root, rid)
        before = path.read_bytes()

        again = self._submit(root, self._short(rid))
        self.assertEqual(again.get('code'), 'QUEUED', again)
        self.assertEqual(self._count(root), 1)
        self.assertEqual(path.read_bytes(), before)

        other = self._submit(root, self._short(rid, text='Другое'))
        self.assertEqual(other.get('code'), 'REQUEST_ID_CONFLICT', other)
        self.assertEqual(self._count(root), 1)
        self.assertEqual(path.read_bytes(), before)

    def test_full_queue_is_refused_without_false_queued(self):
        """TG-QUEUE-04: 99 ожидающих + новая = 100 принимается, следующая
        отклоняется без QUEUED и без пакета."""
        root = self._setup_account(age=40.0)
        for _ in range(99):
            self._fx('write_package')(
                root, self._short(str(uuid.uuid4())))
        last_ok, over = str(uuid.uuid4()), str(uuid.uuid4())
        ok = self._submit(root, self._short(last_ok))
        self.assertEqual(ok.get('code'), 'QUEUED', ok)
        resp = self._submit(root, self._short(over))
        self._assert_refused(root, over, resp)

    def test_owner_checks_expiry_before_rpc(self):
        """TG-QUEUE-03: на точной границе expires_at - REQUEST_EXPIRED без
        отправки; заявка с будущим сроком уходит ровно один раз."""
        root = Path(self.env.root('a'))
        expired, live = str(uuid.uuid4()), str(uuid.uuid4())
        self._fx('write_package')(root, self._short(expired, ttl=60))
        self._fx('write_package')(root, self._short(live, ttl=SHORT_TTL))

        clock = FakeClock()
        clock.advance(60)  # now == expires_at у первой заявки
        tg = FakeTelegram('a')
        owner = self.env.make_owner('a', tg=tg, clock=clock)

        async def go():
            await owner.start()
            try:
                for _ in range(4):
                    await owner.step()
            finally:
                await owner.close()

        _fakes.run(go())

        def text(rid):
            return json.dumps(self._fx('read_status')(root, rid),
                              default=str, ensure_ascii=False)

        self.assertIn('REQUEST_EXPIRED', text(expired))
        self.assertIn('SENT', text(live))
        self.assertNotIn('SEND_UNCERTAIN', text(live))
        sends = [n for n in tg.names() if 'send' in n.lower()]
        self.assertEqual(len(sends), 1, tg.names())


if __name__ == '__main__':
    unittest.main()
