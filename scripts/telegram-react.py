#!/usr/bin/env python3
"""Поставить реакцию 👀 в зарегистрированном чате через Telegram-шлюз."""
import argparse
from pathlib import Path

import telegram_owner_cli as cli


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination_id", help="ID зарегистрированного маршрута всего чата")
    parser.add_argument("message_id", type=int)
    parser.add_argument("--account", default="default")
    parser.add_argument("--send", action="store_true", help="применить согласованную реакцию")
    cli.arguments(parser)
    args = parser.parse_args()
    if not args.send:
        return cli.error(args, "SEND_CONFIRMATION_REQUIRED")
    try:
        route = cli.Route(args, {}, Path.cwd(), allow_direct=False)
        if not route.enabled:
            return cli.error(args, "OWNER_REQUIRED")
        request = cli.envelope(args, "react", args.account)
        request.update(destination_id=args.destination_id, message_id=args.message_id)
        return cli.emit(cli.execute(route, request, args), args)
    except cli.client._Error as error:
        return cli.error(args, error.code, exit_code=error.exit_code)
    except (OSError, ValueError, TypeError):
        return cli.error(args, "INVALID_REQUEST")


if __name__ == "__main__":
    raise SystemExit(main())
