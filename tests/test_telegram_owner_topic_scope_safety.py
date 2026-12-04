"""Independent negative tests for a topic mirror's persisted scope and live events."""
import json
import unittest

import test_telegram_owner_topic_scope as fixture


class TopicReadScopeBlindTest(fixture.Base):
    _scoped_dest = fixture.TelegramOwnerTopicScopeTest._scoped_dest
    _dest = fixture.TelegramOwnerTopicScopeTest._dest
    _owner = fixture.TelegramOwnerTopicScopeTest._owner
    _refresh = fixture.TelegramOwnerTopicScopeTest._refresh
    _mirror = fixture.TelegramOwnerTopicScopeTest._mirror
    _state = fixture.TelegramOwnerTopicScopeTest._state
    _ids = staticmethod(fixture.TelegramOwnerTopicScopeTest._ids)

    def _telegram(self):
        tg = fixture.ScopedTelegram("a")
        tg.chat_records = [fixture._rec(10, fixture.TOPIC)]
        return tg

    def _refresh_once(self, tg, destination, name):
        owner, _ = self._owner(tg, [destination])
        try:
            self.assertEqual(fixture.run(owner.start())["code"], "READY")
            return self._refresh(owner, name)["code"]
        finally:
            fixture.run(owner.close())

    def test_foreign_topic_seed_and_state_are_rejected(self):
        for case in ("seed", "identity", "boundary"):
            with self.subTest(case=case):
                tg = self._telegram()
                dest = self._scoped_dest(case, case)
                result, state = self._mirror(case), self._state(case)
                if case == "seed":
                    result.parent.mkdir(mode=0o700)
                    result.write_text(json.dumps({
                        "id": fixture.PEER, "type": "private_supergroup", "name": "fixture",
                        "topic_id": fixture.OTHER_TOPIC, "topics": [],
                        "messages": [fixture._rec(10, fixture.OTHER_TOPIC)],
                    }))
                else:
                    self.assertEqual(self._refresh_once(tg, dest, case), "REFRESHED")
                    data = json.loads(state.read_bytes())
                    block = "peer" if case == "identity" else "boundary"
                    self.assertEqual(data[block]["topic_id"], fixture.TOPIC)
                    data[block]["topic_id"] = fixture.OTHER_TOPIC
                    state.write_text(json.dumps(data))
                prior = result.read_bytes(), state.read_bytes() if state.is_file() else None
                tg.topic_reads.clear()
                self.assertEqual(self._refresh_once(tg, dest, case), "TOPIC_SCOPE_MISMATCH")
                self.assertEqual(prior, (result.read_bytes(), state.read_bytes() if state.is_file() else None))
                self.assertEqual(tg.topic_reads, [])

    def test_live_event_updates_only_whole_chat_mirror(self):
        tg = self._telegram()
        owner, _ = self._owner(tg, [self._scoped_dest("scoped", "scoped"), self._dest("whole", "whole")])
        self.assertEqual(fixture.run(owner.start())["code"], "READY")
        self.assertEqual(self._refresh(owner, "scoped")["code"], "REFRESHED")
        result, state = self._mirror("scoped"), self._state("scoped")
        prior = result.read_bytes(), state.read_bytes()
        self.assertNotIn(30, self._ids(self._mirror("whole"))[0])
        tg.event_batches = [[{
            "kind": "new",
            "peer": {"account": "a", "kind": "Channel", "id": fixture.PEER},
            "record": fixture._rec(30, fixture.TOPIC),
            "revision": [fixture.NOW + 1, 1],
        }]]

        fixture.run(owner.step())

        self.assertIn(30, self._ids(self._mirror("whole"))[0])
        self.assertEqual(prior, (result.read_bytes(), state.read_bytes()))


if __name__ == "__main__":
    unittest.main()
