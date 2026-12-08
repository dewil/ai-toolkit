"""Telethon implementation of the owner's Telegram port.

Construction happens inside the locked factory. No interactive authorization
or hidden RPC retries. Only dialog loading permits bounded FloodWait sleeps;
the durable owner controls backoff for other operations.
"""
from __future__ import annotations

from collections import Counter, deque
from contextlib import redirect_stderr
from datetime import datetime, timezone
import asyncio
import importlib.util
import io
import logging
from pathlib import Path
import time
import mimetypes
import uuid

from telegram_session_owner import Disconnected, FloodWait, HistoryPage, SendUncertain


DIALOG_FLOOD_SLEEP_THRESHOLD = 120
DIALOG_REQUEST_RETRIES = 3
CONNECT_TIMEOUT = 30


def _snapshot():
    spec = importlib.util.spec_from_file_location("owner_snapshot", Path(__file__).with_name("telegram-snapshot.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.load_telethon()
    return module


class Telegram:
    def __init__(self, config):
        from telethon import TelegramClient, events, errors, utils
        from telethon.tl import types, functions

        self.config, self.account = config, config["account"]
        self.types, self.functions = types, functions
        self.errors, self.utils = errors, utils
        # Legacy auth validation may include a malformed proxy in its error.
        # Discard that diagnostic; the owner reports only INVALID_CONFIG.
        try:
            with redirect_stderr(io.StringIO()):
                self.snapshot = _snapshot()
                self.snapshot.AUTH_PATH = Path(config["auth_path"])
                self.snapshot.AUTH_DIR = Path(config["auth_path"]).parent
                auth = self.snapshot.load_auth(self.account)
                kwargs = self.snapshot.client_kwargs(auth)
        except SystemExit:
            raise ValueError("INVALID_CONFIG") from None
        self.client = TelegramClient(str(config["session_path"]), auth["api_id"], auth["api_hash"],
                                     **kwargs,
                                     request_retries=0, connection_retries=0,
                                     auto_reconnect=False, flood_sleep_threshold=0,
                                     raise_last_call_error=True)
        self._entities, self._dialogs, self._aliases = {}, {}, {}
        self._updates, self._uploads = deque(), {}
        self._overflow = 0
        self._seq = 0
        self._media_cleanup = {}
        self._media_errors = {}
        self.client.add_event_handler(self._enqueue, events.Raw())

    async def _call(self, awaitable, *, sending=False, timeout=None, operation=None):
        try:
            if timeout is not None:
                return await asyncio.wait_for(awaitable, timeout=timeout)
            return await awaitable
        except asyncio.TimeoutError:
            logging.getLogger(__name__).warning(
                "OWNER_RPC_TIMEOUT operation=%s timeout=%s", operation, timeout)
            if sending:
                raise SendUncertain() from None
            raise Disconnected() from None
        except self.errors.FloodWaitError as exc:
            raise FloodWait(exc.seconds) from None
        except Exception:
            if sending:
                raise SendUncertain() from None
            raise Disconnected() from None

    async def _enqueue(self, update):
        # Raw includes forum service messages, unlike NewMessage's filter.
        if len(self._updates) >= 1000:
            self._updates.clear()
            self._overflow += 1
        self._updates.append(update)

    async def connect(self):
        sender = getattr(self.client, "_sender", None)
        if hasattr(sender, "_ping"):
            stale_ping = sender._ping is not None
            sender._ping = None
            if stale_ping:
                logging.getLogger(__name__).info("stale keepalive reset")
        else:
            logging.getLogger(__name__).debug("keepalive reset skipped: sender or ping field missing")
        await self._call(self.client.connect(), timeout=CONNECT_TIMEOUT, operation="transport_connect")
        if not await self._call(self.client.is_user_authorized(), timeout=CONNECT_TIMEOUT,
                                operation="is_user_authorized"):
            raise Disconnected()
        # Dialog loading is the only place that may sleep on FloodWait: a large
        # account always hits it on GetDialogs. Telethon sleeps only when a retry
        # is allowed, so both the threshold and the retries are raised here and
        # restored afterwards. A partial dialog list is never accepted.
        retries = self.client._request_retries
        self.client.flood_sleep_threshold = DIALOG_FLOOD_SLEEP_THRESHOLD
        self.client._request_retries = DIALOG_REQUEST_RETRIES
        try:
            async for dialog in self.client.iter_dialogs():
                self._dialogs[dialog.entity.id] = dialog.entity
        except self.errors.FloodWaitError as exc:
            raise FloodWait(exc.seconds) from None
        except Exception:
            raise Disconnected() from None
        finally:
            self.client.flood_sleep_threshold = 0
            self.client._request_retries = retries

    async def disconnect(self):
        try:
            await self.client.disconnect()
        finally:
            self._uploads.clear()

    def _peer(self, entity):
        kind = ("Channel" if isinstance(entity, self.types.Channel) else
                "Chat" if isinstance(entity, self.types.Chat) else "User")
        peer = {"account": self.account, "kind": kind, "id": entity.id,
                "username": getattr(entity, "username", None)}
        self._entities[(kind, entity.id)] = entity
        return peer

    async def resolve(self, account, peer):
        if account != self.account:
            raise ValueError("ACCOUNT_NOT_MANAGED")
        # Tokens from an abandoned upload batch are not reused across requests.
        self._uploads.clear()
        if peer == "me":
            entity = await self._call(self.client.get_me())
        elif peer in self._dialogs:
            # Preserve the dialog's peer kind, but refresh mutable username.
            entity = await self._call(self.client.get_entity(self._dialogs[peer]))
        else:
            entity = await self._call(self.snapshot.resolve_entity(self.client, peer, self._dialogs))
        self._aliases[peer] = self._peer(entity)
        return dict(self._aliases[peer])

    def _entity(self, peer):
        return self._entities[(peer["kind"], peer["id"])]

    async def _record(self, msg, sequence=0):
        t = msg.edit_date or msg.date
        revision = [t.timestamp(), sequence]
        topic = self.snapshot.extract_topic_meta(msg)
        if topic is None and isinstance(msg.action, self.types.MessageActionTopicEdit):
            root = self.snapshot.topic_id_from_reply(msg.reply_to)
            if root and msg.action.title is not None:
                topic = {"id": root, "title": msg.action.title}
        if topic is not None:
            return {"kind": "topic", "record": topic, "revision": revision}
        record = await self.snapshot.message_to_record(self.client, msg)
        return record

    def _media_configs(self, peer):
        # One history read feeds all destinations of this canonical peer.
        for dest in self.config["destinations"]:
            resolved = self._aliases.get(dest["peer"])
            if resolved and all(resolved[k] == peer[k] for k in ("kind", "id")):
                yield dest

    async def _media(self, peer, msg):
        done = set()
        for dest in self._media_configs(peer):
            destination_id = dest["destination_id"]
            if destination_id in self._media_errors:
                continue
            cfg = dest["project_config"]
            if cfg.get("media", True) is False:
                continue
            reason = "MEDIA_SETTINGS_INVALID"
            try:
                # Legacy helpers can exit with config values in their diagnostics.
                # Refuse this destination's media without stopping text catch-up.
                with redirect_stderr(io.StringIO()):
                    self.snapshot.PROJECT_ROOT = Path(dest["project_root"])
                    self.snapshot.apply_media_settings(cfg)
                    # Account is part of the namespace: equal ids in other sessions
                    # cannot collide. The helper preserves message filenames.
                    cache = self.snapshot.MEDIA_CACHE / self.account / f"{peer['kind']}-{peer['id']}"
                    if cache in done:
                        continue
                    last = self._media_cleanup.get(cache)
                    if last is None or time.monotonic() - last >= 3600:
                        reason = "MEDIA_CLEANUP_REFUSED"
                        old_cache = self.snapshot.MEDIA_CACHE
                        try:
                            self.snapshot.MEDIA_CACHE = cache
                            self.snapshot.cleanup_old_media()
                            self._media_cleanup[cache] = time.monotonic()
                        finally:
                            self.snapshot.MEDIA_CACHE = old_cache
            except SystemExit:
                self._media_errors[destination_id] = reason
                index = self.config["destinations"].index(dest) + 1
                logging.getLogger(__name__).warning("%s destination_index=%d", reason, index)
                continue
            done.add(cache)
            await self.snapshot.download_message_media(self.client, msg, cache, safe_errors=True)

    async def _read(self, peer, *, download_media=True, history_page=False, **kwargs):
        records = []
        scanned, next_id = 0, kwargs.get("min_id", 0)
        try:
            async for msg in self.client.iter_messages(self._entity(peer), **kwargs):
                if history_page:
                    scanned += 1
                    next_id = max(next_id, msg.id)
                record = await self._record(msg)
                if record is not None:
                    records.append(record)
                if download_media and msg.action is None:
                    await self._media(peer, msg)
            if history_page:
                return HistoryPage(records, next_id=next_id, complete=scanned < kwargs["limit"])
            return records
        except self.errors.FloodWaitError as exc:
            raise FloodWait(exc.seconds) from None
        except Exception:
            raise Disconnected() from None

    async def download_attachment(self, peer, *, message_id, topic_id, file, max_bytes):
        import telegram_owner_client as client

        try:
            msg = await self.client.get_messages(self._entity(peer), ids=message_id)
        except self.errors.FloodWaitError as error:
            raise FloodWait(error.seconds) from None
        except (ConnectionError, TimeoutError):
            raise Disconnected() from None
        except self.errors.RPCError:
            raise client._Error("ATTACHMENT_DOWNLOAD_FAILED") from None
        if msg is None or msg.id != message_id:
            raise client._Error("ATTACHMENT_NOT_FOUND")
        identity = self._update_peer(getattr(msg, "peer_id", None))
        if (identity is None or any(identity[k] != peer[k] for k in ("account", "kind", "id"))
                or (topic_id is not None
                    and self.snapshot.topic_id_from_reply(getattr(msg, "reply_to", None)) != topic_id)
                or not isinstance(getattr(msg, "media", None),
                                  (self.types.MessageMediaDocument, self.types.MessageMediaPhoto))
                or msg.file is None):
            raise client._Error("ATTACHMENT_NOT_FOUND")
        size = msg.file.size
        if type(size) is not int or size < 0:
            raise client._Error("ATTACHMENT_DOWNLOAD_FAILED")
        if size > max_bytes:
            raise client._Error("LIMIT_EXCEEDED")
        name = Path(msg.file.name or f"{message_id}{msg.file.ext or '.bin'}").name
        if not name or not name.isprintable() or name in (".", ".."):
            name = f"{message_id}.bin"
        try:
            result = await self.client.download_media(msg, file=file)
        except self.errors.FloodWaitError as error:
            raise FloodWait(error.seconds) from None
        except (ConnectionError, TimeoutError):
            raise Disconnected() from None
        except self.errors.RPCError:
            raise client._Error("ATTACHMENT_DOWNLOAD_FAILED") from None
        if result is None:
            raise client._Error("ATTACHMENT_DOWNLOAD_FAILED")
        return {"name": name, "size": size}

    async def resolve_topic(self, peer, *, topic_id):
        if peer["kind"] != "Channel":
            return False

        async def lookup():
            try:
                request = self.functions.messages.GetForumTopicsByIDRequest(
                    peer=self._entity(peer), topics=[topic_id])
                return await self.client(request)
            except (self.errors.ChannelForumMissingError, self.errors.ChannelInvalidError,
                    self.errors.ChannelPrivateError, self.errors.PeerIdInvalidError,
                    self.errors.TopicDeletedError):
                return None

        result = await self._call(lookup())
        return result is not None and any(
            isinstance(topic, self.types.ForumTopic) and topic.id == topic_id
            for topic in result.topics
        )

    async def history(self, peer, *, after_id, limit, topic_id=None, download_media=True):
        # Export filtering and topic-root ids cannot determine raw page progress.
        topic_args = {"reply_to": topic_id} if topic_id is not None else {}
        return await self._read(peer, min_id=after_id, reverse=True, limit=limit,
                                history_page=limit is not None, wait_time=0,
                                download_media=download_media and topic_id is None, **topic_args)

    async def recent(self, peer, *, limit, topic_id=None):
        topic_args = {"reply_to": topic_id} if topic_id is not None else {}
        return await self._read(peer, limit=limit, wait_time=0, download_media=False, **topic_args)

    async def folder_channels(self, title):
        response = await self._call(self.client(self.functions.messages.GetDialogFiltersRequest()))
        for folder in getattr(response, "filters", response):
            value = getattr(folder, "title", None)
            if value is None or getattr(value, "text", value) != title:
                continue
            channel_types = (self.types.InputPeerChannel, self.types.InputPeerChannelFromMessage)
            handles = [peer for peer in folder.include_peers if isinstance(peer, channel_types)]
            if not handles:
                return []
            entities = await self._call(self.client.get_entity(handles))
            if not isinstance(entities, list) or len(entities) != len(handles):
                raise ValueError("FOLDER_CHANNEL_SCOPE_MISMATCH")
            channels = []
            for handle, entity in zip(handles, entities):
                if (not isinstance(entity, (self.types.Channel, self.types.ChannelForbidden))
                        or entity.id != handle.channel_id):
                    raise ValueError("FOLDER_CHANNEL_SCOPE_MISMATCH")
                if isinstance(entity, self.types.Channel) and getattr(entity, "broadcast", False):
                    peer = self._peer(entity)
                    channels.append({"id": peer["id"], "username": peer["username"], "title": entity.title})
            return channels
        return None

    async def folder_messages(self, peer, *, cursor, since, limit):
        entity = self._entities.get(("Channel", peer)) or self._dialogs.get(peer)
        if not isinstance(entity, self.types.Channel) or not getattr(entity, "broadcast", False):
            raise ValueError("FOLDER_CHANNEL_UNAVAILABLE")
        args = {"min_id": cursor} if cursor else {}
        records = []
        try:
            async for msg in self.client.iter_messages(entity, limit=limit, **args):
                stamp = int(msg.date.timestamp())
                records.append({"id": msg.id, "published_at": stamp, "text": msg.text or "",
                                "views": msg.views})
                if not cursor and stamp < since:
                    break
        except self.errors.FloodWaitError as error:
            raise FloodWait(error.seconds) from None
        except (ConnectionError, TimeoutError):
            raise Disconnected() from None
        return records

    def _update_peer(self, value):
        if value is None:
            return None
        for name, kind in (("channel_id", "Channel"), ("chat_id", "Chat"), ("user_id", "User")):
            ident = getattr(value, name, None)
            if ident is not None:
                return {"account": self.account, "kind": kind, "id": ident, "username": None}
        return None

    async def events(self):
        if not self.client.is_connected():
            raise Disconnected()
        result = []
        causes = Counter()
        queue_depth = len(self._updates)
        if self._overflow:
            causes["raw_buffer_full"] = self._overflow
            result.append({"kind": "overflow"})
            self._overflow = 0
        batch = [self._updates.popleft() for _ in range(min(100, queue_depth))]
        for update in batch:
            self._seq += 1
            sequence = getattr(update, "pts", None) or self._seq
            if isinstance(update, self.types.UpdateDeleteChannelMessages):
                result.append({"kind": "delete", "peer": {"account": self.account, "kind": "Channel",
                               "id": update.channel_id, "username": None}, "ids": update.messages,
                               "revision": [time.time(), sequence]})
            elif isinstance(update, self.types.UpdateDeleteMessages):
                # Telegram gives no peer: never guess one from a message id.
                continue
            elif isinstance(update, (self.types.UpdateNewMessage, self.types.UpdateNewChannelMessage,
                                     self.types.UpdateEditMessage, self.types.UpdateEditChannelMessage)):
                msg = update.message
                # Raw messages need the normal Telethon client/entity context.
                if hasattr(msg, "_finish_init"):
                    msg._finish_init(self.client, {}, None)
                peer = self._update_peer(msg.peer_id)
                if peer is None or (peer["kind"], peer["id"]) not in self._entities:
                    continue
                destinations = tuple(self._media_configs(peer))
                if destinations and all(d["project_config"].get("topic_only") for d in destinations):
                    continue
                try:
                    record = await self._record(msg, sequence)
                    if record is None:
                        continue
                    if record.get("kind") == "topic":
                        result.append({**record, "peer": peer})
                    else:
                        edited = isinstance(update, (self.types.UpdateEditMessage, self.types.UpdateEditChannelMessage))
                        result.append({"kind": "edit" if edited else "new", "peer": peer, "record": record,
                                       "revision": [(msg.edit_date or msg.date).timestamp(), sequence]})
                    await self._media(peer, msg)
                except Exception:
                    # A conversion failure loses no durable cursor: force catch-up.
                    causes["message_processing_error"] += 1
                    result.append({"kind": "overflow"})
            elif isinstance(update, self.types.UpdatesTooLong):
                causes["updates_too_long"] += 1
                result.append({"kind": "overflow"})
            elif isinstance(update, self.types.UpdateChannelTooLong):
                causes["channel_too_long"] += 1
                result.append({"kind": "overflow"})
            elif isinstance(update, (self.types.UpdateShortMessage, self.types.UpdateShortChatMessage)):
                # Short updates lack the full message context. Catch up only
                # mirrored destinations, using their resolved kind/id (including
                # basic Chat groups configured with a positive numeric peer).
                peer = self._update_peer(update)
                if peer is not None and any(self._media_configs(peer)):
                    causes["mirrored_short_update"] += 1
                    result.append({"kind": "overflow"})
        for cause, count in causes.items():
            logging.getLogger(__name__).warning(
                "OWNER_OVERFLOW cause=%s count=%d queue_depth=%d", cause, count, queue_depth)
        return result

    async def upload(self, path, name=None):
        name = name or Path(path).name
        handle = await self._call(self.client.upload_file(str(path), file_name=name))
        token = str(uuid.uuid4())
        self._uploads[token] = (handle, Path(path), name)
        return token

    async def send(self, request, peer, uploads):
        at = request["schedule"]["at"]
        schedule = datetime.fromtimestamp(at, timezone.utc) if at is not None else None
        opts, target = request["options"], request["target"]
        kwargs = {"reply_to": target["reply_to"] or target["topic_id"],
                  "silent": opts["silent"], "parse_mode": "html" if opts["html"] else None,
                  "schedule": schedule}
        try:
            if uploads:
                handles = [self._uploads[token][0] for token in uploads]
                if len(handles) > 1:
                    rpc = self.client.send_file(self._entity(peer), handles,
                                                caption=[request["text"]] + [""] * (len(handles) - 1),
                                                force_document=True, **kwargs)
                else:
                    entry = self._uploads[uploads[0]]
                    path = entry[1]
                    name = entry[2] if len(entry) > 2 else path.name
                    attrs, mime = self.utils.get_attributes(str(path),
                                                           force_document=not opts["voice"], voice_note=opts["voice"])
                    # The copy is files/<index>; name and type come from the original file name.
                    if not opts["voice"]:
                        fn = self.types.DocumentAttributeFilename
                        attrs = [a for a in attrs if not isinstance(a, fn)] + [fn(name)]
                        mime = mimetypes.guess_type(name)[0] or mime
                    rpc = self.client.send_file(self._entity(peer), handles[0], caption=request["text"],
                                                attributes=attrs, mime_type=mime,
                                                force_document=not opts["voice"], voice_note=opts["voice"], **kwargs)
            else:
                rpc = self.client.send_message(self._entity(peer), request["text"], **kwargs)
            sent = await self._call(rpc, sending=True)
            messages = sent if isinstance(sent, list) else [sent]
            ids = [msg.id for msg in messages if msg is not None]
            if len(ids) != max(1, len(uploads)):
                raise SendUncertain(ids)
            return {"message_ids": ids if at is None else [], "scheduled_ids": ids if at is not None else [],
                    "at": messages[0].date.timestamp() if at is not None else None,
                    "text": messages[0].message}
        finally:
            for token in uploads:
                self._uploads.pop(token, None)

    async def react(self, peer, message_id):
        request = self.functions.messages.SendReactionRequest(
            peer=self._entity(peer),
            msg_id=message_id,
            reaction=[self.types.ReactionEmoji(emoticon="👀")],
        )
        await self._call(self.client(request), sending=True)

    async def scheduled(self, peer):
        response = await self._call(self.client(self.functions.messages.GetScheduledHistoryRequest(
            peer=self._entity(peer), hash=0)))
        return [{"id": msg.id, "at": msg.date.timestamp(), "text": msg.message}
                for msg in response.messages]
