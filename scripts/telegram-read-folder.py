#!/usr/bin/env python3
"""Request a digest of a folder registered in the Telegram session owner."""
import argparse
import json
from pathlib import Path

import telegram_owner_cli as cli


def main():
    parser = argparse.ArgumentParser(description='Прочитать зарегистрированную папку через Telegram-шлюз')
    parser.add_argument('folder_id', help='ID зарегистрированного маршрута папки')
    parser.add_argument('--account', default='default')
    parser.add_argument('--since', required=True, type=int, help='начало окна без курсора, UTC epoch seconds')
    parser.add_argument('--cursors', type=Path, help='JSON с прежними курсорами по ключам канала')
    cli.arguments(parser)
    args = parser.parse_args()
    try:
        route = cli.Route(args, {}, Path.cwd(), allow_direct=False)
        if not route.enabled:
            return cli.error(args, 'OWNER_REQUIRED')
        cursors = {}
        if args.cursors is not None:
            with args.cursors.open('rb') as stream:
                raw = stream.read(cli.client.JSON_LIMIT + 1)
            if len(raw) > cli.client.JSON_LIMIT:
                raise cli.client._Error('INVALID_REQUEST')
            cursors = json.loads(raw)
        request = cli.envelope(args, 'read_folder', args.account)
        request.update(folder_id=args.folder_id, since=args.since, cursors=cursors)
        return cli.emit(cli.execute(route, request, args), args)
    except cli.client._Error as error:
        return cli.error(args, error.code, exit_code=error.exit_code)
    except (OSError, ValueError, UnicodeError):
        return cli.error(args, 'INVALID_REQUEST')


if __name__ == '__main__':
    raise SystemExit(main())
