import asyncio
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from telegram_owner_telethon import Telegram  # noqa: E402


class FloodWaitError(Exception):
    def __init__(self, seconds=1):
        super().__init__("synthetic flood wait")
        self.seconds = seconds


class RateLimitSentinel(Exception):
    pass


class Channel:
    def __init__(self, id, broadcast, title, username=None):
        self.id = id
        self.broadcast = broadcast
        self.title = title
        self.username = username


class ChannelForbidden(SimpleNamespace):
    pass


class User:
    def __init__(self, id):
        self.id = id
        self.title = "user-%s" % id
        self.broadcast = True  # deliberately misleading


@dataclass
class InputPeerChannel:
    channel_id: int
    access_hash: Any = None


@dataclass
class InputPeerChannelFromMessage:
    peer: Any
    msg_id: int
    channel_id: int


@dataclass
class InputPeerUser:
    user_id: int
    access_hash: Any = None


@dataclass
class InputPeerChat:
    chat_id: int


@dataclass
class InputPeerSelf:
    pass


@dataclass
class InputPeerEmpty:
    pass


TYPES = SimpleNamespace(
    Channel=Channel,
    ChannelForbidden=ChannelForbidden,
    InputPeerChannel=InputPeerChannel,
    InputPeerChannelFromMessage=InputPeerChannelFromMessage,
    InputPeerUser=InputPeerUser,
    InputPeerChat=InputPeerChat,
    InputPeerSelf=InputPeerSelf,
    InputPeerEmpty=InputPeerEmpty,
)


class FakeClient:
    def __init__(self, filters, entities=None, reply=None):
        self.filters = filters
        self.entities = entities or {}
        self.reply = reply
        self.requests = []
        self.entity_calls = []
        self.dialog_calls = 0

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(filters=self.filters)

    async def get_entity(self, arg):
        self.entity_calls.append(list(arg) if isinstance(arg, (list, tuple)) else arg)
        if self.reply is not None:
            return self.reply(arg)
        items = arg if isinstance(arg, (list, tuple)) else [arg]
        out = []
        for handle in items:
            if not isinstance(handle, (InputPeerChannel, InputPeerChannelFromMessage)):
                raise AssertionError("non-channel handle resolved: %r" % (handle,))
            out.append(self.entities[handle.channel_id])
        return out if isinstance(arg, (list, tuple)) else out[0]

    async def get_dialogs(self, *args, **kwargs):
        self.dialog_calls += 1
        raise RateLimitSentinel("history refresh must not be called")


def make_port(client):
    port = Telegram.__new__(Telegram)
    port.client = client
    port.types = TYPES
    port.errors = SimpleNamespace(FloodWaitError=FloodWaitError)
    port.functions = SimpleNamespace(
        messages=SimpleNamespace(GetDialogFiltersRequest=object)
    )
    port._entities = {}
    port._dialogs = {}
    port.account = "a"
    return port


def folder(title, peers, as_object=False):
    t = SimpleNamespace(text=title) if as_object else title
    return SimpleNamespace(title=t, include_peers=list(peers))


def run(client, title):
    return asyncio.run(make_port(client).folder_channels(title))


class FolderChannelsBatchTest(unittest.TestCase):
    TITLE = "Каналы"

    def _mixed(self):
        h1 = InputPeerChannel(1, 111)
        h2 = InputPeerChannel(2, 222)  # nonbroadcast member
        h3 = InputPeerChannelFromMessage(InputPeerUser(7), 55, 3)
        h4 = InputPeerChannel(4)
        peers = [
            InputPeerUser(1), h1, InputPeerChat(1), InputPeerSelf(), h2,
            InputPeerUser(3), h3, InputPeerChat(2), InputPeerEmpty(), h4,
        ]
        entities = {
            1: Channel(1, True, "One", "one"),
            2: Channel(2, False, "Two group", "two"),
            3: Channel(3, True, "Three", "three"),
            4: Channel(4, True, "Four", None),
        }
        return [h1, h2, h3, h4], peers, entities

    def test_single_batch_no_history_refresh_exact_shape_and_order(self):
        accepted, peers, entities = self._mixed()
        client = FakeClient([folder(self.TITLE, peers)], entities)
        result = run(client, self.TITLE)
        self.assertEqual(client.dialog_calls, 0)
        self.assertLessEqual(len(client.entity_calls), 1)
        self.assertEqual(len(client.entity_calls), 1)
        sent = client.entity_calls[0]
        self.assertIsInstance(sent, list)
        self.assertEqual(len(sent), len(accepted))
        for got, want in zip(sent, accepted):
            self.assertIs(got, want)
        self.assertEqual([r["id"] for r in result], [1, 3, 4])
        self.assertEqual([r["title"] for r in result], ["One", "Three", "Four"])
        self.assertEqual(result[0]["username"], "one")
        self.assertIn(result[2]["username"], (None, ""))
        for r in result:
            self.assertEqual(set(r), {"id", "username", "title"})

    def test_first_exact_title_only_and_unrelated_folders_unresolved(self):
        accepted, peers, entities = self._mixed()
        other = [InputPeerChannel(9), InputPeerChannel(10)]
        entities.update({9: Channel(9, True, "N", "n"), 10: Channel(10, True, "M", "m")})
        folders = [
            folder("Другая", [InputPeerChannel(9)]),
            folder(self.TITLE + " ", [InputPeerChannel(10)]),
            folder(self.TITLE, peers, as_object=True),
            folder(self.TITLE, other, as_object=False),
        ]
        client = FakeClient(folders, entities)
        result = run(client, self.TITLE)
        self.assertEqual(client.dialog_calls, 0)
        self.assertEqual(len(client.entity_calls), 1)
        sent = client.entity_calls[0]
        self.assertEqual(len(sent), len(accepted))
        for got, want in zip(sent, accepted):
            self.assertIs(got, want)
        self.assertEqual([r["id"] for r in result], [1, 3, 4])

    def test_positive_controls_missing_empty_and_nonchannel_only(self):
        client = FakeClient([folder("Иная", [InputPeerChannel(1)])])
        self.assertIsNone(run(client, self.TITLE))
        self.assertEqual(client.entity_calls, [])
        self.assertEqual(client.dialog_calls, 0)

        client = FakeClient([folder(self.TITLE, [])])
        self.assertEqual(run(client, self.TITLE), [])
        self.assertEqual(client.entity_calls, [])
        self.assertEqual(client.dialog_calls, 0)

        peers = [InputPeerUser(1), InputPeerChat(1), InputPeerSelf(), InputPeerEmpty()]
        client = FakeClient([folder(self.TITLE, peers)])
        self.assertEqual(run(client, self.TITLE), [])
        self.assertEqual(client.entity_calls, [])
        self.assertEqual(client.dialog_calls, 0)

    def test_wrong_returned_identity_fails_closed(self):
        peers = [InputPeerChannel(1), InputPeerChannel(2)]
        cases = {
            "wrong_channel_id": [Channel(1, True, "One", "one"), Channel(99, True, "X", "x")],
            "same_id_other_kind": [Channel(1, True, "One", "one"), User(2)],
        }
        for name, reply in cases.items():
            with self.subTest(name):
                client = FakeClient([folder(self.TITLE, peers)], reply=lambda arg, r=reply: list(r))
                with self.assertRaises(ValueError):
                    run(client, self.TITLE)
                self.assertEqual(client.dialog_calls, 0)

    def test_incomplete_or_excess_batch_fails_closed(self):
        peers = [InputPeerChannel(1), InputPeerChannel(2), InputPeerChannel(3)]
        full = [Channel(1, True, "One", "one"), Channel(2, True, "Two", "two"),
                Channel(3, True, "Three", "three")]
        cases = {
            "missing_last": full[:2],
            "empty_reply": [],
            "extra_entity": full + [Channel(4, True, "Four", "four")],
        }
        for name, reply in cases.items():
            with self.subTest(name):
                client = FakeClient([folder(self.TITLE, peers)], reply=lambda arg, r=reply: list(r))
                with self.assertRaises(ValueError):
                    run(client, self.TITLE)
                self.assertEqual(client.dialog_calls, 0)

    def test_fresh_fake_repeat_is_deterministic(self):
        accepted, peers, entities = self._mixed()
        outs = []
        for _ in range(2):
            client = FakeClient([folder(self.TITLE, peers)], entities)
            outs.append(run(client, self.TITLE))
            self.assertEqual(len(client.entity_calls), 1)
            self.assertEqual(client.dialog_calls, 0)
        self.assertEqual(outs[0], outs[1])


if __name__ == "__main__":
    unittest.main()
