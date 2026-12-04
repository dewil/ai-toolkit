"""Слепые тесты чтения одной темы Telegram (TOOLKIT-TG-READ-SCOPES-20261203).

Проверяются только публичные операции владельца: start, step, close,
пакет refresh и ответ status. Данные полностью синтетические.
"""
import copy
import unittest

from test_telegram_session_owner_fakes import (
    Base, FakeTelegram, NOW, run, refresh_request, write_package, read_status,
)

PEER = 123  # значение для env.destination(did, peer, dest); при другом формате правится здесь
TOPIC = 7
OTHER_TOPIC = 9
GENERAL_TOPIC = 1
ABSENT = "-"  # в журнале фейка: вызов пришел без kwarg topic_id
STATE_NAME = ".telegram-owner-state.json"


def _rec(mid, topic, text=None):
    return {
        "id": mid,
        "type": "message",
        "date": "2026-12-03T10:00:00",
        "date_unixtime": 1796292000 + mid,
        "text": text or "synthetic message %d" % mid,
        "topic_id": topic,
    }


class ScopedTelegram(FakeTelegram):
    """Фейк с журналом вызовов, фильтрацией по теме и подстановкой чужих записей."""

    def __init__(self, account="a", *, topic_exists=True):
        super().__init__(account)
        self.peer_map[PEER] = {"kind": "Channel", "id": PEER}
        self.topic_exists = topic_exists
        self.chat_records = []    # все записи чата, все темы
        self.inject_history = []  # чужие записи, добавляемые в scoped history
        self.inject_recent = []   # чужие записи, добавляемые в scoped recent
        self.topic_reads = []

    @staticmethod
    def _topic(kw):
        topic = kw.pop("topic_id", ABSENT)
        if kw:
            raise AssertionError("unexpected kwargs: %r" % sorted(kw))
        return topic

    def _select(self, topic):
        if topic == ABSENT:
            return sorted(self.chat_records, key=lambda r: r["id"])
        return sorted(
            (r for r in self.chat_records if r["topic_id"] == topic),
            key=lambda r: r["id"],
        )

    async def resolve_topic(self, peer, *, topic_id):
        self.topic_reads.append(("resolve", topic_id))
        return self.topic_exists

    async def history(self, peer, *, after_id, limit, **kw):
        topic = self._topic(kw)
        self.topic_reads.append(("history", topic))
        rows = [r for r in self._select(topic) if r["id"] > after_id][:limit]
        if topic != ABSENT:
            rows = rows + [r for r in self.inject_history if r["id"] > after_id]
        return copy.deepcopy(rows)

    async def recent(self, peer, *, limit, **kw):
        topic = self._topic(kw)
        self.topic_reads.append(("recent", topic))
        rows = self._select(topic)[-limit:]
        if topic != ABSENT:
            rows = rows + list(self.inject_recent)
        return copy.deepcopy(rows)


class TelegramOwnerTopicScopeTest(Base):

    # ---- вспомогательные операции только через публичные порты ----

    def _dest(self, did, dest, **config):
        d = self.env.destination(did, PEER, dest)
        d["project_config"] = dict(config)
        return d

    def _scoped_dest(self, did, dest):
        return self._dest(did, dest, topic_only=True, topic_id=TOPIC, media=False)

    def _owner(self, tg, destinations):
        calls = []
        owner = self.env.make_owner(
            "a", tg=tg, destinations=destinations, factory_calls=calls)
        self.addCleanup(lambda: run(owner.close()))
        return owner, calls

    def _refresh(self, owner, did):
        root = self.env.root("a")
        request = refresh_request("a", did, now=NOW)
        write_package(root, request)
        run(owner.step())
        return read_status(root, request["request_id"])

    def _mirror(self, dest):
        return self.env.projects / dest / "result.json"

    def _state(self, dest):
        return self.env.projects / dest / STATE_NAME

    @staticmethod
    def _bytes(path):
        return path.read_bytes() if path.exists() else None

    @staticmethod
    def _ids(path):
        import json
        doc = json.loads(path.read_text(encoding="utf-8"))
        return sorted(m["id"] for m in doc["messages"]), doc

    # ---- тесты ----

    def test_same_peer_other_topic_isolated_from_plain_mirror(self):
        tg = ScopedTelegram("a")
        tg.chat_records = [
            _rec(1, TOPIC), _rec(2, OTHER_TOPIC), _rec(3, TOPIC),
            _rec(4, GENERAL_TOPIC),
        ]
        owner, _ = self._owner(tg, [
            self._scoped_dest("topic-7", "scoped"),
            self._dest("plain-chat", "plain"),
        ])
        started = run(owner.start())
        self.assertEqual(started["code"], "READY")

        # старт не подтверждает тему и не читает ее
        self.assertFalse([e for e in tg.topic_reads if e[0] == "resolve"])
        self.assertFalse([e for e in tg.topic_reads if e[1] == TOPIC])
        self.assertFalse(self._mirror("scoped").exists())

        # refresh темы: сначала подтверждение, затем только чтение этой темы
        plain_before = (self._bytes(self._mirror("plain")), self._bytes(self._state("plain")))
        tg.topic_reads.clear()
        status = self._refresh(owner, "topic-7")
        self.assertEqual(status["code"], "REFRESHED")
        self.assertEqual(tg.topic_reads[0], ("resolve", TOPIC))
        reads = [e for e in tg.topic_reads[1:]]
        self.assertTrue(reads)
        self.assertTrue(all(e[0] in ("history", "recent") and e[1] == TOPIC for e in reads), tg.topic_reads)
        ids, doc = self._ids(self._mirror("scoped"))
        self.assertEqual(ids, [1, 3])
        self.assertEqual(doc["topic_id"], TOPIC)
        self.assertEqual(
            plain_before,
            (self._bytes(self._mirror("plain")), self._bytes(self._state("plain"))))

        # refresh обычного зеркала того же peer: прежние вызовы без kwargs, тема не затронута
        scoped_before = (self._bytes(self._mirror("scoped")), self._bytes(self._state("scoped")))
        tg.topic_reads.clear()
        status = self._refresh(owner, "plain-chat")
        self.assertEqual(status["code"], "REFRESHED")
        self.assertTrue(tg.topic_reads)
        self.assertTrue(all(e[0] in ("history", "recent") and e[1] == ABSENT for e in tg.topic_reads), tg.topic_reads)
        plain_ids, _ = self._ids(self._mirror("plain"))
        self.assertEqual(plain_ids, [1, 2, 3, 4])
        self.assertEqual(
            scoped_before,
            (self._bytes(self._mirror("scoped")), self._bytes(self._state("scoped"))))

    def test_missing_topic_gate_blocks_reads_and_checkpoint(self):
        tg = ScopedTelegram("a", topic_exists=False)
        tg.chat_records = [_rec(1, TOPIC), _rec(2, TOPIC)]
        owner, _ = self._owner(tg, [self._scoped_dest("topic-7", "scoped")])
        self.assertEqual(run(owner.start())["code"], "READY")
        self.assertEqual(tg.topic_reads, [])  # подтверждение не на старте

        status = self._refresh(owner, "topic-7")
        self.assertEqual(status["code"], "TOPIC_NOT_AVAILABLE")
        self.assertEqual(tg.topic_reads, [("resolve", TOPIC)])
        self.assertFalse(self._mirror("scoped").exists())
        self.assertFalse(self._state("scoped").exists())

    def test_foreign_topic_page_rejected_before_write(self):
        for case in ("history", "recent"):
            with self.subTest(case=case):
                did, dest = "topic-" + case, "scoped-" + case
                tg = ScopedTelegram("a")
                tg.chat_records = [_rec(1, TOPIC), _rec(2, TOPIC)]
                owner, _ = self._owner(tg, [self._scoped_dest(did, dest)])
                self.assertEqual(run(owner.start())["code"], "READY")
                self.assertEqual(self._refresh(owner, did)["code"], "REFRESHED")
                before = (self._bytes(self._mirror(dest)), self._bytes(self._state(dest)))
                self.assertIsNotNone(before[0])
                self.assertIsNotNone(before[1])

                foreign = _rec(40 if case == "history" else 50, OTHER_TOPIC)
                if case == "history":
                    tg.inject_history = [foreign]
                else:
                    tg.inject_recent = [foreign]
                status = self._refresh(owner, did)
                self.assertEqual(status["code"], "TOPIC_SCOPE_MISMATCH")
                self.assertEqual(
                    before, (self._bytes(self._mirror(dest)), self._bytes(self._state(dest))))
                run(owner.close())

    def test_invalid_topic_config_refused_before_telegram_start(self):
        cases = [
            ("topic_id_one", {"topic_only": True, "topic_id": 1, "media": False}),
            ("topic_id_zero", {"topic_only": True, "topic_id": 0, "media": False}),
            ("topic_id_negative", {"topic_only": True, "topic_id": -5, "media": False}),
            ("topic_id_string", {"topic_only": True, "topic_id": "7", "media": False}),
            ("topic_id_float", {"topic_only": True, "topic_id": 7.5, "media": False}),
            ("topic_id_none", {"topic_only": True, "topic_id": None, "media": False}),
            ("topic_id_missing", {"topic_only": True, "media": False}),
            ("media_enabled", {"topic_only": True, "topic_id": TOPIC, "media": True}),
        ]
        for name, config in cases:
            with self.subTest(case=name):
                tg = ScopedTelegram("a")
                dest = "bad-" + name
                owner, calls = self._owner(tg, [self._dest("did-" + name, dest, **config)])
                result = run(owner.start())
                self.assertEqual(result["code"], "INVALID_CONFIG")
                self.assertFalse(calls)        # фабрика Telegram не вызывалась
                self.assertEqual(tg.topic_reads, [])
                self.assertFalse(self._mirror(dest).exists())
                self.assertFalse(self._state(dest).exists())
                run(owner.close())


if __name__ == "__main__":
    unittest.main()
