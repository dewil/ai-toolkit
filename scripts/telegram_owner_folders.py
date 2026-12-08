"""Bounded, scoped reads for a Telegram digest folder through the session owner."""
from hashlib import sha256
import json
import re

import telegram_owner_client as client
from telegram_session_owner import Disconnected, FloodWait


MAX_CHANNELS = 128
MAX_POSTS = 60
MAX_CHARS = 700
MAX_OUTPUT = 4 * 1024 * 1024
FOLDER_STAGE = 'folder-stage'
FOLDER_FINAL = '.folder-final'
FOLDER_OUTPUT = 'folder-output'


def _channels(value):
    if not isinstance(value, list) or len(value) > MAX_CHANNELS:
        raise client._Error('FOLDER_READ_FAILED')
    seen = set()
    for item in value:
        if (not isinstance(item, dict) or set(item) != {'id', 'username', 'title'}
                or type(item['id']) is not int or item['id'] <= 0 or item['id'] in seen
                or not isinstance(item['title'], str) or len(item['title']) > 512
                or item['username'] is not None and (not isinstance(item['username'], str)
                    or not re.fullmatch(r'[A-Za-z0-9_]{1,64}', item['username']))):
            raise client._Error('FOLDER_READ_FAILED')
        seen.add(item['id'])
    return value


def _result_channel(channel, rows, cursor, since):
    if not isinstance(rows, list) or len(rows) > MAX_POSTS:
        raise client._Error('FOLDER_READ_FAILED')
    username = channel['username']
    label = username or f"id{channel['id']}"
    previous = None
    high = cursor
    posts = []
    for row in rows:
        mid, stamp, text, views = (row[k] for k in ('id', 'published_at', 'text', 'views'))
        if (type(mid) is not int or mid <= cursor or previous is not None and mid >= previous
                or type(stamp) is not int or stamp < 0 or not isinstance(text, str)
                or views is not None and (type(views) is not int or views < 0)):
            raise client._Error('FOLDER_READ_FAILED')
        previous = mid
        high = max(high, mid)
        if not cursor and stamp < since:
            break
        value = text.strip()
        if not value:
            continue
        if len(value) > MAX_CHARS:
            value = value[:MAX_CHARS].rstrip() + ' […]'
        posts.append({'id': mid, 'published_at': stamp, 'views': views, 'text': value,
                      'link': f'https://t.me/{username}/{mid}' if username else ''})
    return {'label': label, 'title': channel['title'], 'username': username,
            'cursor': high, 'posts': list(reversed(posts))}


def _write(owner, path, raw):
    with owner.store.lock(owner.root / 'quota.lock'):
        _, used, _ = client._usage(owner.store, owner.root)
        before = owner._optional_inspect(path)
        replaced = 0 if before is None else client._private(owner.store, path, 'file')['size']
        if used - replaced + len(raw) > client.SPOOL_LIMIT:
            raise client._Error('QUEUE_FULL')
        owner.store.atomic_write(path, raw)


def _saved(owner, ready, identity):
    client._private(owner.store, ready, 'dir')
    receipt = ready / 'receipt.json'
    client._private(owner.store, receipt, 'file')
    stored = client._read_json(owner.store, receipt)
    body = ready / 'body.json'
    info = client._private(owner.store, body, 'file')
    result = stored['result']
    if (stored['identity'] != identity or result['folder_id'] != identity['folder_id']
            or result['path'] != str(body) or result['size'] != info['size']
            or info['size'] > MAX_OUTPUT
            or sha256(client._read_bytes(owner.store, body, MAX_OUTPUT)).hexdigest() != result['sha256']):
        raise client._Error('FOLDER_READ_FAILED')
    return result


async def read_folder(owner, package, request, status, *, allow_rpc):
    key = request['folder_id']
    title = owner.folders.get(key)
    if title is None:
        raise client._Error('FOLDER_NOT_REGISTERED')
    identity = {'folder_id': key, 'request_hash': status['request_hash'], 'title_hash': sha256(title.encode()).hexdigest()}
    ready = package / FOLDER_OUTPUT
    stage = package / FOLDER_STAGE
    tracking = stage / 'progress.json'
    if owner._optional_inspect(ready) is not None:
        try:
            result = _saved(owner, ready, identity)
        except (KeyError, TypeError, ValueError, OSError):
            raise client._Error('FOLDER_READ_FAILED') from None
        owner._write_status(request, status, 'refreshed', 'FOLDER_READ', result=result)
        return True
    try:
        if owner.clock.utc() >= request['expires_at']:
            raise client._Error('REQUEST_EXPIRED')
        if not allow_rpc:
            return False
        if owner._optional_inspect(tracking) is not None:
            client._private(owner.store, stage, 'dir')
            client._private(owner.store, tracking, 'file')
            progress = json.loads(client._read_bytes(owner.store, tracking, MAX_OUTPUT))
            chapters = _channels(progress['channels'])
            count = progress['count']
            if progress['identity'] != identity or type(count) is not int or not 0 <= count <= len(chapters):
                raise client._Error('FOLDER_READ_FAILED')
        else:
            channels = await owner._rpc('folder_channels', title)
            if channels is None:
                raise client._Error('FOLDER_NOT_FOUND')
            chapters = _channels(channels)
            count = 0
            progress = {'identity': identity, 'channels': chapters, 'count': count}
        if count < len(chapters):
            selected = chapters[count]
            label = selected['username'] or f"id{selected['id']}"
            cursor = request['cursors'].get(label, 0)
            rows = await owner._rpc('folder_messages', selected['id'], cursor=cursor,
                                    since=request['since'], limit=MAX_POSTS)
            value = _result_channel(selected, rows, cursor, request['since'])
            _write(owner, stage / f'channel-{count}.json', client._json(value))
            count += 1
            progress['count'] = count
            _write(owner, tracking, client._json(progress))
            if count < len(chapters):
                owner._write_status(request, status, 'queued', 'QUEUED')
                # The next step can service one send before resuming the folder.
                owner._yield_to_send = True
                return True
        if owner.clock.utc() >= request['expires_at']:
            raise client._Error('REQUEST_EXPIRED')
        output = []
        for index in range(count):
            path = stage / f'channel-{index}.json'
            client._private(owner.store, path, 'file')
            output.append(json.loads(client._read_bytes(owner.store, path, MAX_OUTPUT)))
        payload = client._json({'schema_version': 1, 'folder_id': key, 'channels': output})
        if len(payload) > MAX_OUTPUT:
            raise client._Error('LIMIT_EXCEEDED')
        result = {'folder_id': key, 'path': str(ready / 'body.json'), 'size': len(payload),
                  'sha256': sha256(payload).hexdigest()}
        final = package / FOLDER_FINAL
        _write(owner, final / 'body.json', payload)
        _write(owner, final / 'receipt.json', client._json({'identity': identity, 'result': result}))
        owner.store.publish(final, ready)
    except (Disconnected, FloodWait, BlockingIOError, client._Error):
        raise
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        raise client._Error('FOLDER_READ_FAILED') from None
    owner._write_status(request, status, 'refreshed', 'FOLDER_READ', result=result)
    return True
