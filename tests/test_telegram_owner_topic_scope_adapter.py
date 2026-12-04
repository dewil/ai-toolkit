"""Contract checks for the topic-specific Telegram adapter. No Telegram connection."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_telegram_session_owner_fakes import run
from telegram_owner_telethon import Telegram


class ForumTopic:
    def __init__(self, topic_id):
        self.id = topic_id


class DeletedTopic:
    id = 7


class TopicAdapter(unittest.TestCase):
    def setUp(self):
        self.peer = {"id": 123, "kind": "Channel"}
        self.transport = Telegram.__new__(Telegram)
        self.transport._entity = lambda peer: peer["id"]

    def test_scoped_history_and_recent_pass_reply_filter(self):
        self.transport._read = AsyncMock(return_value=[])
        run(self.transport.history(self.peer, after_id=50, limit=100, topic_id=7))
        self.transport._read.assert_awaited_once_with(
            self.peer, min_id=50, reverse=True, limit=100, history_page=True,
            wait_time=0, download_media=False, reply_to=7,
        )
        self.transport._read.reset_mock()
        run(self.transport.recent(self.peer, limit=50, topic_id=7))
        self.transport._read.assert_awaited_once_with(
            self.peer, limit=50, wait_time=0, download_media=False, reply_to=7,
        )
        self.transport._read.reset_mock()
        run(self.transport.history(self.peer, after_id=50, limit=100))
        self.transport._read.assert_awaited_once_with(
            self.peer, min_id=50, reverse=True, limit=100, history_page=True,
            wait_time=0, download_media=True,
        )

    def test_resolve_uses_forum_topics_by_id_and_exact_topic(self):
        self.transport.functions = SimpleNamespace(messages=SimpleNamespace(
            GetForumTopicsByIDRequest=SimpleNamespace,
        ))
        self.transport.types = SimpleNamespace(ForumTopic=ForumTopic)
        self.transport.client = AsyncMock()
        self.transport._call = self.await_result
        for topics, expected in (([], False), ([DeletedTopic()], False), ([ForumTopic(8)], False), ([ForumTopic(7)], True)):
            with self.subTest(topics=topics):
                self.transport.client.return_value = SimpleNamespace(topics=topics)
                self.assertIs(run(self.transport.resolve_topic(self.peer, topic_id=7)), expected)
                request = self.transport.client.await_args.args[0]
                self.assertEqual((request.peer, request.topics), (123, [7]))

    async def await_result(self, task):
        return await task


if __name__ == "__main__":
    unittest.main()
