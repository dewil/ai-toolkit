#!/usr/bin/env python3
"""
Отправка сообщения в ОДИН Telegram-чат по id, минуя .telegram-snapshot.json.

Симметрия к telegram-pull-one.py: для сценариев, где адресат вне общего
конфига (разовый чат, клиент трека поддержки), id задается прямо в командной
строке. Вся логика (авторизация, прогрев диалогов, резолв entity, dry-run,
отправка) переиспользуется из telegram-send.py через импорт - здесь только
тонкая обертка: взять id, опционально сверить username, отправить.

Гейт отправки тот же, что в telegram-send.py: без --send печатается DRY-RUN и
ничего не уходит; отправка только с --send.

Пустой --file или путь к несуществующему файлу - отказ с кодом 2 до
создания клиента, как в dry-run, так и с --send. Если expected_username
задан, несовпадение или отсутствие username у чата - код 2 до отправки.
Пустой expected_username - ошибка ввода с кодом 2 до создания клиента.

Запуск:
    python3 scripts/telegram-send-one.py <chat_id> [expected_username] --text "..."
    python3 scripts/telegram-send-one.py <chat_id> [expected_username] --send <<'EOF'
    многострочный текст
    EOF

Пример:
    python3 scripts/telegram-send-one.py 123456789 somebody --text "привет" --send
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("tgsend", _HERE / "telegram-send.py")
tgs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tgs)


SAVED = "me"  # Telegram-адрес собственного чата ("Избранное")
REMIND_LEAD = 180  # --remind: запас до доставки, с (плюс 1-59 случайных секунд)


async def amain(args) -> int:
    # "me" - собственное "Избранное": туда уходят отчеты самому себе, и туда не
    # применимы гейты про живого получателя (outbound-timing.md: "на том конце
    # нет человека" - точнее, там сам отправитель)
    chat_id = SAVED if str(args.chat_id).strip().lower() == SAVED else int(args.chat_id)
    # getattr, не args.schedule: старые вызовы amain() (тесты) не знают об
    # этом поле и не должны из-за него ломаться.
    schedule_dt = getattr(args, "schedule", None)
    schedule_tz = getattr(args, "schedule_tz", None)
    want = args.username.lstrip("@").lower() if args.username is not None else None
    if want is not None and not want:
        sys.stderr.write("expected_username задан пустой строкой - проверь значение username.\n")
        return 2
    try:
        file_paths = tgs.validate_file_values(
            args.file, schedule=schedule_dt, voice=getattr(args, "voice", False),
            html=getattr(args, "html", False),
        )
    except ValueError as exc:
        sys.stderr.write(f"Файл не найден или недоступен: {exc}\n")
        return 2
    is_album = len(file_paths) > 1
    file_path = file_paths[0] if len(file_paths) == 1 else None
    text = tgs.read_text(args, allow_empty=bool(file_paths))

    if is_album:
        try:
            tgs.validate_album_caption(text)
        except ValueError as exc:
            sys.stderr.write(f"Подпись: {exc}\n")
            return 2
    elif file_path and text and len(text) > 1024:
        # лимит Telegram на подпись к файлу; длинный текст + файл - это
        # два сообщения (сначала --text без файла, потом файл с короткой
        # подписью), резать сами не пытаемся
        sys.stderr.write(
            f"Подпись к файлу длиннее лимита Telegram в 1024 символа "
            f"({len(text)}). Отправь текст и файл двумя сообщениями.\n"
        )
        return 2

    tgs.load_telethon()
    auth = tgs.load_auth(args.account)
    session_path = str(tgs.AUTH_DIR / auth["session_name"])
    client = tgs.TelegramClient(session_path, auth["api_id"], auth["api_hash"], **tgs.client_kwargs(auth))

    await tgs.connect_with_retry(client)
    if not await client.is_user_authorized():
        await tgs.disconnect_quietly(client)
        sys.stderr.write(
            f"Сессия не авторизована ({session_path}.session).\n"
            f"Настрой авторизацию - см. скилл telegram-snapshot.\n"
        )
        return 2

    album_send_started = False
    album_success_ids = None
    try:
        # Прогрев диалогов (как в telegram-snapshot/-send): карта свежих entity,
        # иначе resolve голого int на свежей сессии трактует его как PeerUser.
        dialog_entities: dict = {}
        async for d in client.iter_dialogs():
            eid = getattr(d.entity, "id", None)
            if eid is not None:
                dialog_entities[eid] = d.entity

        try:
            entity = (await client.get_me()) if chat_id == SAVED else await tgs.resolve_entity(
                client, chat_id, dialog_entities
            )
        except Exception as exc:
            sys.stderr.write(f"Не удалось найти чат id {chat_id}: {exc}\n")
            return 1

        # Опциональная сверка username - страховка от отправки не тому адресату.
        actual_username = (getattr(entity, "username", "") or "")
        if args.username is not None:
            if not actual_username or actual_username.lower() != want:
                sys.stderr.write(
                    f"username чата id {chat_id} = @{actual_username or '?'}, "
                    f"ожидали @{want}. Стоп, ничего не отправлено.\n"
                )
                return 2

        title = tgs.entity_title(entity, chat_id)
        kind = type(entity).__name__
        lines = text.split("\n")

        if not args.send:
            print("DRY-RUN (без --send отправка не сделана)")
            print(f"  -> \"{title}\" (@{actual_username or '?'}, {kind}, id={chat_id})")
            if schedule_dt is not None:
                print(f"  отложено до: {tgs.describe_schedule(schedule_dt, schedule_tz)}")
                if tgs.is_round_minute(schedule_dt):
                    # Дошло сюда только через --exact-minute - см. telegram-send.py.
                    print("  ровная минута: разрешена явно")
            print(f"  тема: {args.topic if args.topic is not None else '-'}   ответ на: {args.reply_to if args.reply_to is not None else '-'}   формат: {'html' if args.html else 'сырой текст'}   аккаунт: {args.account}   звук: {'нет' if args.silent else 'да'}")
            if is_album:
                print(f"  файлы альбома ({len(file_paths)}):")
                for index, path in enumerate(file_paths, 1):
                    print(f"  {index}. {path} ({path.stat().st_size} байт)")
            elif file_path:
                # полный резолвленный путь и точный размер: dry-run - это
                # предохранитель "тот ли файл", по одному имени его не проверить
                print(f"  файл: {file_path} ({file_path.stat().st_size} байт)")
            if text:
                print(f"  {'подпись' if file_path or is_album else 'текст'} ({len(lines)} строк):")
                for ln in lines:
                    print(f"  | {ln}")
            else:
                print("  подпись: нет (файл уйдет без текста)")
            wait, required = tgs.pace_check(args.account, entity, at=schedule_dt)
            if wait > 0:
                print(f"  темп: рано - после прошлого сообщения нужно {required:.0f} сек, осталось {wait:.0f}")
            return 0

        rc = tgs.pace_guard(args.account, entity, args.no_pace_check, at=schedule_dt)
        if rc:
            return rc

        if schedule_dt is not None:
            # Второй раз, как в telegram-send.py: connect, is_user_authorized
            # и прогрев диалогов уже потратили время, запас мог схлопнуться.
            lead = (schedule_dt - tgs.datetime.now(tgs.timezone.utc)).total_seconds()
            if lead < tgs.SCHEDULE_MIN_LEAD:
                sys.stderr.write(
                    f"До назначенного времени осталось {lead:.0f} сек - меньше "
                    f"{tgs.SCHEDULE_MIN_LEAD} (минимальный запас). Подключение и "
                    f"прогрев диалогов съели время; Telegram отправляет "
                    f"немедленно, если до срока меньше 10 сек, а такой запас "
                    f"граничит с этим. Отправка отменена, ничего не отправлено - "
                    f"повтори с более поздним временем.\n"
                )
                return 2

        reply_to = tgs.build_reply_to(args.topic, args.reply_to)
        parse_mode = "html" if args.html else None
        if is_album:
            album_send_started = True
            album_rc, album_ids = await tgs.send_document_album(
                client, entity, file_paths, text, reply_to=reply_to,
                silent=args.silent, account=args.account,
            )
            if album_rc == 0:
                album_success_ids = album_ids
            return album_rc
        if file_path:
            file_to_send = str(file_path)
            file_attrs, file_mime = None, None
            if schedule_dt is not None:
                # См. telegram-send.py: атрибуты вычисляются из исходного
                # файла ДО загрузки - после upload_file send_file видит только
                # InputFile-хендл без содержимого, и для голосового вложения
                # это дало бы DocumentAttributeAudio(voice=True, duration=0)
                # вместо настоящей длительности.
                file_attrs, file_mime = tgs.telethon_utils.get_attributes(
                    str(file_path), force_document=not args.voice, voice_note=args.voice,
                )
                # Telethon грузит файл ВНУТРИ send_file, до постановки в
                # очередь - большой файл может съесть весь запас между второй
                # проверкой выше и фактической отправкой. Грузим отдельно и
                # проверяем запас еще раз, уже после загрузки (см. telegram-send.py).
                file_to_send = await client.upload_file(str(file_path))
                lead = (schedule_dt - tgs.datetime.now(tgs.timezone.utc)).total_seconds()
                if lead < tgs.SCHEDULE_MIN_LEAD:
                    sys.stderr.write(
                        f"До назначенного времени осталось {lead:.0f} сек после "
                        f"загрузки файла - меньше {tgs.SCHEDULE_MIN_LEAD} (минимальный "
                        f"запас). Отправка отменена, ничего не отправлено - "
                        f"повтори с более поздним временем или файлом поменьше.\n"
                    )
                    return 2
            # voice_note - проигрываемое голосовое; force_document отправил бы
            # тот же ogg вложением, которое в дороге не послушать
            sent = await client.send_file(
                entity, file_to_send, caption=text, reply_to=reply_to,
                force_document=not args.voice, voice_note=args.voice,
                parse_mode=parse_mode, silent=args.silent, schedule=schedule_dt,
                attributes=file_attrs, mime_type=file_mime,
            )
        else:
            sent = await client.send_message(
                entity, text, reply_to=reply_to, parse_mode=parse_mode, silent=args.silent,
                schedule=schedule_dt,
            )
        tgs.pace_record(
            args.account, entity, len(text or ""),
            at=schedule_dt, scheduled=schedule_dt is not None,
        )
        if schedule_dt is not None:
            # См. tgs.verify_scheduled: до срока сообщение живет в очереди
            # отложенных, а не в обычной истории чата. Сверяем с тем, что
            # вернула САМА отправка (sent.date, sent.message), а не с нашим
            # входом - при --html Telegram сохраняет уже разобранный текст.
            found, verify_exc = await tgs.verify_scheduled(
                client, entity, sent.id, expected_date=sent.date, expected_text=sent.message,
            )
            if (not found and verify_exc is None and getattr(entity, "is_self", False)
                    and (schedule_dt - datetime.now(timezone.utc)).total_seconds() <= tgs.SELF_UNLISTED_WINDOW):
                # Избранное: отложенное себе на близкий срок Telegram доставляет как
                # напоминание, но в очереди отложенных его не показывает (проверено
                # 29.09.2026: срок +4 мин - в очереди нет, доставлено в срок; +1 день -
                # в очереди есть). Сверить нечем - говорим прямо, а не ложным кодом 4.
                # Только близкий срок: дальше окна запись в очереди видна, и "не
                # найдено" там - настоящий сбой, код 4.
                print(
                    f"OK: поставлено на {tgs.describe_schedule(schedule_dt, schedule_tz)} - \"{title}\" (id {sent.id}); "
                    f"сверка очереди для Избранного на близком сроке невозможна - "
                    f"Telegram такие напоминания в ней не показывает"
                )
                return 0
            if not found:
                # Неподтвержденная постановка - НЕ успех, см. telegram-send.py.
                reason = (
                    f"причина: {type(verify_exc).__name__}: {verify_exc}"
                    if verify_exc is not None else "не нашлось в очереди отложенных"
                )
                sys.stderr.write(
                    f"НЕОПРЕДЕЛЕННО: отправка вернула id {sent.id}, но в очереди "
                    f"отложенных не найдено - проверь \"Отложенные\" руками, "
                    f"повторно не отправляй ({reason}).\n"
                )
                return 4
            print(
                f"OK: поставлено в очередь на {tgs.describe_schedule(schedule_dt, schedule_tz)} "
                f"- \"{title}\" (id {sent.id})"
            )
        else:
            print(f"OK: отправлено в \"{title}\" (id сообщения {sent.id})")
        return 0
    finally:
        if album_send_started:
            if not await tgs.disconnect_album(client):
                if tgs.external_cancel():
                    raise asyncio.CancelledError
                return 4
            if album_success_ids is not None:
                print("OK: отправлен альбом (id сообщений " + ", ".join(map(str, album_success_ids)) + ")")
        else:
            await tgs.disconnect_quietly(client)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Отправка сообщения в один Telegram-чат по id, минуя .telegram-snapshot.json."
    )
    parser.add_argument("chat_id", help="числовой id чата (как в telegram-pull-one.py) "
                                        "или \"me\" - собственное Избранное")
    parser.add_argument("username", nargs="?", default=None,
                        help="ожидаемый username для сверки (без @); при несовпадении - стоп")
    parser.add_argument("--text", help="текст сообщения; если опущен - читается из stdin")
    parser.add_argument("--file", action="append", help="путь к файлу-вложению; повтори для альбома "
                                       "(лимит Telegram - 1024 символа, длиннее - двумя сообщениями)")
    parser.add_argument("--voice", action="store_true",
                        help="отправить файл голосовым сообщением (ogg/opus), а не вложением. "
                             "Телеграм проигрывает такое прямо в ленте - нужно, когда получатель "
                             "слушает на ходу и читать не может")
    parser.add_argument("--send", action="store_true", help="реально отправить (без флага - dry-run)")
    parser.add_argument("--proofread-sha256", metavar="SHA256",
                        help="отпечаток из пилотного dry-run после вычитки точной редакции")
    parser.add_argument("--no-pace-check", action="store_true", dest="no_pace_check",
                        help="не проверять паузу после предыдущего сообщения в этот чат "
                             "(см. тот же флаг в telegram-send.py)")
    parser.add_argument("--topic", type=int, help="id корня форумной темы (для форум-чатов)")
    parser.add_argument("--reply-to", type=int, dest="reply_to",
                        help="id сообщения, на которое отвечаем")
    parser.add_argument("--account", default="default",
                        help="имя аккаунта из auth.json (по умолчанию default)")
    parser.add_argument("--silent", action="store_true",
                        help="отправить без звука (получателю придет беззвучное уведомление). "
                             "Нужно, когда отправляем вне рабочего окна получателя - см. "
                             "rules/outbound-timing.md: звук ночью выдает автомат, но метка "
                             "времени остается видимой, поэтому это не обход правила")
    parser.add_argument("--html", action="store_true",
                        help="слать как HTML (жирный/код/ссылки). Без флага - сырой текст. "
                             "HTML, а не MarkdownV2: тот требует экранировать точки/дефисы/скобки, "
                             "на русском тексте это грабли. Спецсимволы < > & в HTML-режиме экранируй сам.")
    parser.add_argument("--schedule",
                        help="отложить до времени, ISO с оффсетом или без (без оффсета - "
                             "зона машины): 2026-09-22T09:30+03:00 или 2026-09-22T09:30. "
                             "Сообщение ляжет в очередь на серверах Telegram и уйдет само - "
                             "см. rules/outbound-timing.md и скилл telegram-send. Прошлое "
                             "и дальше года вперед отклоняются сразу, до сети")
    parser.add_argument("--schedule-tz", dest="schedule_tz", metavar="IANA",
                        help="пояс получателя по имени (Europe/Paris) для --schedule "
                             "(см. тот же флаг в telegram-send.py)")
    parser.add_argument("--remind", action="store_true",
                        help="только для me: отложить на ~3 минуты, чтобы Telegram показал "
                             "уведомление. Сообщение себе напрямую приходит молча - Telegram "
                             "считает его исходящим; отложенное доставляется как напоминание. "
                             "Сам снимает гейты темпа и ровной минуты, несовместим с --silent "
                             "и --schedule")
    parser.add_argument("--exact-minute", action="store_true", dest="exact_minute",
                        help="разрешить ровную минуту (:00/:15/:30/:45, независимо от секунд) в "
                             "--schedule (см. тот же флаг в telegram-send.py)")
    parser.add_argument("--expires-at", type=int, metavar="UNIX_SECONDS",
                        help="срок начала обычной отправки через шлюз")
    tgs.owner_cli.arguments(parser)
    args = parser.parse_args()
    proofread_mode = os.environ.get("TOOLKIT_TELEGRAM_REQUIRE_PROOFREAD", "")
    if proofread_mode not in ("", "0", "1"):
        return tgs.owner_cli.error(args, "INVALID_CONFIG")
    require_proofread = proofread_mode == "1"
    try:
        cfg = tgs.owner_cli.project(tgs.PROJECT_CONFIG_PATH)
        route = tgs.owner_cli.Route(args, cfg, tgs.PROJECT_ROOT)
        if args.expires_at is not None and (not route.enabled or args.schedule is not None or args.remind):
            return tgs.owner_cli.error(args, "INVALID_REQUEST")
        if route.enabled:
            peer = SAVED if args.chat_id.strip().lower() == SAVED else int(args.chat_id)
            return tgs.owner_cli.send(route, args, account=args.account, peer=peer,
                                      topic=args.topic, username=args.username,
                                      require_proofread=require_proofread)
        if require_proofread:
            return tgs.owner_cli.error(args, "OWNER_REQUIRED")
    except tgs.owner_cli.client._Error as exc:
        return tgs.owner_cli.error(args, exc.code)
    except (OSError, ValueError, KeyError, TypeError):
        return tgs.owner_cli.error(args)

    if args.remind:
        # Сообщение себе напрямую Telegram не сопровождает уведомлением (исходящее),
        # отложенное - доставляет как напоминание, со звуком на всех устройствах.
        # Запас: SCHEDULE_MIN_LEAD проверяется и перед отправкой, а подключение и
        # прогрев диалогов съедают десятки секунд - ровные +150 с иногда падали.
        if str(args.chat_id).strip().lower() != SAVED:
            sys.stderr.write("--remind только для адреса me: другому получателю уведомление приходит и так\n")
            return 2
        if args.silent or args.schedule is not None or args.schedule_tz is not None:
            sys.stderr.write("--remind несовместим с --silent, --schedule и --schedule-tz: "
                             "смысл флага - уведомление со звуком через ~3 минуты\n")
            return 2
        args.schedule = (datetime.now().astimezone()
                         + timedelta(seconds=REMIND_LEAD + random.randint(1, 59))).replace(microsecond=0)
        args.no_pace_check = True   # темп - про живого собеседника, себе он не нужен
        return asyncio.run(amain(args))
    if args.schedule_tz is not None and args.schedule is None:
        sys.stderr.write("--schedule-tz без --schedule: пояс задается только вместе со временем доставки\n")
        return 2
    if args.schedule is not None:
        # Разбор и все проверки - ДО asyncio.run/сети, как в telegram-send.py.
        # RoundMinuteRejected - раньше общего ValueError (см. там же).
        try:
            args.schedule = tgs.parse_schedule(
                args.schedule, exact_minute=args.exact_minute, tz_name=args.schedule_tz
            )
        except tgs.RoundMinuteRejected as exc:
            sys.stderr.write(f"{exc}\n")
            return 6
        except ValueError as exc:
            sys.stderr.write(f"{exc}\n")
            return 2
    return asyncio.run(amain(args))


if __name__ == "__main__":
    sys.exit(main())
