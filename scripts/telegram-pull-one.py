#!/usr/bin/env python3
"""
Снапшот одного Telegram-чата в произвольную папку.

В отличие от telegram-snapshot.py (который тянет весь список чатов из
.telegram-snapshot.json в общий chats_root), этот драйвер тянет ОДИН чат
по id в указанный путь. Для сценариев, где адресат вне общего конфига
(разовый чат, клиент трека поддержки): чат живет в своей папке, а не в
общем зеркале, и в ежедневные pull/дельты не попадает.

Вся логика (резолв entity, парсинг сообщений, инкремент, атомарная запись,
формат TG Desktop) переиспользуется из telegram-snapshot.py через импорт -
здесь только тонкая обертка: выбрать чат, задать путь, опционально сверить
username, поправить шапку личного чата.

Если expected_username задан, несовпадение или отсутствие username у чата
прерывает работу с кодом 2 до выкачки.
Пустой expected_username - ошибка ввода с кодом 2 до создания клиента.

Запуск:
    python3 scripts/telegram-pull-one.py <chat_id> <out_path> [expected_username]
    python3 scripts/telegram-pull-one.py <chat_id> <out_path> --account cv

Пример:
    python3 scripts/telegram-pull-one.py 123456789 "support/@somebody/чат" somebody

out_path - относительный путь от корня проекта; результат пишется в
<out_path>/result.json. Повторный запуск делает инкрементальный pull.
--account выбирает аккаунт из auth.json (по умолчанию default).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("tgs", _HERE / "telegram-snapshot.py")
tgs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tgs)


def display_name(entity) -> str:
    parts = [getattr(entity, "first_name", "") or "", getattr(entity, "last_name", "") or ""]
    name = " ".join(p for p in parts if p).strip()
    if name:
        return name
    return getattr(entity, "title", None) or getattr(entity, "username", None) or ""


async def amain(
    chat_id: int, out_path: str, expected_username: str | None, account: str = "default",
    download_media: bool = True,
) -> int:
    want = expected_username.lstrip("@").lower() if expected_username is not None else None
    if want is not None and not want:
        sys.stderr.write("expected_username задан пустой строкой - проверь значение username.\n")
        return 2

    if (tgs.PROJECT_ROOT / out_path).resolve().is_relative_to(tgs.PROJECT_ROOT.resolve()):
        sys.stderr.write(
            f"внимание: зеркало пишется внутрь проекта ({(tgs.PROJECT_ROOT / out_path)}).\n"
            "Папка проекта обычно синкается: выгрузка уедет на все устройства и в бэкапы за секунды,\n"
            "и исключение из синка задним числом этого уже не отменит "
            '(docs-maintenance.md, "Технические артефакты в синкаемой папке").\n'
            f"Штатное место: {tgs.MIRROR_STORE / tgs.project_store_slug()}/<label>\n"
        )

    tgs.load_telethon()
    auth = tgs.load_auth(account)
    session_path = str(tgs.AUTH_DIR / auth["session_name"])

    client = tgs.TelegramClient(session_path, auth["api_id"], auth["api_hash"], **tgs.client_kwargs(auth))
    # disconnect в finally: раньше он стоял на двух путях выхода, и любое
    # исключение между ними (резолв, выкачка) оставляло соединение висеть
    try:
        await tgs.connect_with_retry(client, interactive=True)

        # Карта диалогов - авторитетный источник entity (см. resolve_entity в
        # telegram-snapshot.py: get_entity на голый int бывает резолвит чужой чат).
        dialog_entities: dict = {}
        async for d in client.iter_dialogs():
            eid = getattr(d.entity, "id", None)
            if eid is not None:
                dialog_entities[eid] = d.entity

        entity = await tgs.resolve_entity(client, chat_id, dialog_entities)
        uname = getattr(entity, "username", None)
        print(f"resolved {chat_id}: {display_name(entity)!r} @{uname} (type {type(entity).__name__})")

        if want is not None and (not uname or uname.lower() != want):
            sys.stderr.write(
                f"!! username не совпал: ожидали @{expected_username}, получили @{uname or '?'}. "
                f"Прерываю, чтобы не выкачать чужой чат.\n"
            )
            return 2

        n, last_date = await tgs.process_chat(
            client, tgs.PROJECT_ROOT, out_path, chat_id, dialog_entities,
            download_media=download_media,
        )
    finally:
        await tgs.disconnect_quietly(client)

    # Шапку личного чата TG Desktop именует контактом, а не путем-лейблом.
    # process_chat при bootstrap кладет name = title|label; для User title нет,
    # поэтому правим name на имя контакта и дописываем username.
    result_path = tgs.PROJECT_ROOT / out_path / "result.json"
    if result_path.exists():
        data = tgs.load_existing(result_path)
        new_name = display_name(entity)
        changed = False
        if new_name and data.get("name") != new_name:
            data["name"] = new_name
            changed = True
        if uname and data.get("username") != uname:
            data["username"] = uname
            changed = True
        if changed:
            tgs.atomic_write_json(result_path, data)

    print(f"\nOK: +{n} сообщений, последнее {last_date}")
    print(f"    {result_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Снапшот одного Telegram-чата по id в произвольную папку."
    )
    parser.add_argument("chat_id", type=int, help="числовой id чата")
    parser.add_argument(
        "out_path",
        help="путь папки назначения: абсолютный (штатно - в хранилище зеркал вне синка) "
             "или от корня проекта",
    )
    parser.add_argument(
        "username", nargs="?", default=None,
        help="ожидаемый username для сверки (без @); при несовпадении - стоп",
    )
    parser.add_argument(
        "--account", default="default",
        help="имя аккаунта из auth.json (по умолчанию default)",
    )
    parser.add_argument(
        "--no-media", action="store_true",
        help="не скачивать вложения (только текст и метаданные)",
    )
    special = parser.add_mutually_exclusive_group()
    special.add_argument("--download-message", type=int, metavar="MESSAGE_ID",
                         help="скачать вложение из указанного сообщения через шлюз")
    special.add_argument("--reload-history", action="store_true",
                         help="заново загрузить доступную текстовую историю через шлюз")
    tgs.owner_cli.arguments(parser)
    args = parser.parse_args()
    try:
        cfg = tgs.owner_cli.project(tgs.PROJECT_CONFIG_PATH)
        requires_owner = args.download_message is not None or args.reload_history
        route = tgs.owner_cli.Route(args, cfg, tgs.PROJECT_ROOT, allow_direct=not requires_owner)
        if requires_owner and not route.enabled:
            return tgs.owner_cli.error(args, "OWNER_REQUIRED")
        if route.enabled:
            try:
                dest = tgs.resolve_dest(args.out_path)
            except SystemExit:
                raise tgs.owner_cli.client._Error("UNSAFE_PATH") from None
            if args.reload_history:
                request = tgs.owner_cli.envelope(args, "reload_history", args.account)
                request["selector"] = {"peer": args.chat_id, "dest": str(dest)}
            elif args.download_message is None:
                request = tgs.owner_cli.refresh_request(args, args.account, args.chat_id, dest)
            else:
                request = tgs.owner_cli.envelope(args, "download", args.account)
                request.update(selector={"peer": args.chat_id, "dest": str(dest)},
                               message_id=args.download_message)
            reply = tgs.owner_cli.execute(route, request, args)
            return tgs.owner_cli.emit(reply, args)
    except tgs.owner_cli.client._Error as exc:
        return tgs.owner_cli.error(args, exc.code)
    except (OSError, ValueError, KeyError, TypeError):
        return tgs.owner_cli.error(args)

    return asyncio.run(amain(
        args.chat_id, args.out_path, args.username, args.account,
        download_media=not args.no_media,
    ))


if __name__ == "__main__":
    sys.exit(main())
