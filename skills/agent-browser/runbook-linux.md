# Установка на Linux: браузер по требованию для удаленного агента

Пошаговая установка схемы "браузер по требованию" на машину с Linux (проверено на Ubuntu 24.04). Итог тот же, что у `runbook-mac.md`: удаленный агент сам поднимает и гасит Chrome на этой машине. Отличия от macOS-версии - systemd-юнит вместо LaunchAgent, `apt` вместо Homebrew и путь к бинарю Chrome. Логика (chrome-ctl, forced command, выделенный ключ туннеля) переносится один в один.

Правила повседневной работы с уже развернутой схемой - `rules/agent-browser.md`; этот файл только про развертывание. Значения в угловых скобках - из таблицы в конце.

**Повтор безопасен для конфигурации, но не для работающего браузера.** Установочные команды идемпотентны: ключи не перегенерируются, строки в `authorized_keys` не дублируются, юниты перезаписываются своим же содержимым. Но проверки в Шагах 2 и 7 заканчиваются `stop`, то есть гасят Chrome, если он сейчас поднят. На живой машине повторный прогон делать в момент, когда агент не работает, иначе оборвется его сессия.

## Отличия от macOS-версии

| Что | macOS | Linux |
|---|---|---|
| Автозапуск туннеля | LaunchAgent (`~/Library/LaunchAgents/*.plist`) | systemd-юнит `/etc/systemd/system/agent-tunnel.service` |
| Установка autossh | `brew install autossh` | `apt-get install autossh` |
| Путь к Chrome | `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` | `/usr/bin/google-chrome-stable` |
| Входящий SSH | включить Remote Login | sshd обычно уже работает |
| Режим с окном | окно берет текущую сессию | нужен `DISPLAY` (плюс `XAUTHORITY`), иначе Chrome не стартует |
| Сторож простоя | LaunchAgent со `StartInterval` | systemd timer |

## Шаг 0. Выбрать порты, если схема на сервере уже есть

**Это первый шаг, а не примечание.** Один сервер обслуживает несколько машин с браузерами, и канонические `9222`/`2222` занимает та, которую развернули первой. Проверять до всего остального:

```bash
ssh <SERVER> 'ss -tln | grep -E ":(9222|2222)\b"'
```

Заняты - берем следующую свободную пару (`9223`/`2223`, дальше `9224`/`2224`) и подставляем ее везде: в `chrome-ctl`, в `-R` юнита, в `permitlisten`, в проверках и **в бэкапе сессии** (`chrome-cookies.py --port`, Шаг 8). Порты разных машин не пересекаются, ключи и forced command у каждой свои - схемы сосуществуют без конфликтов.

Последнее место - самое коварное: у `chrome-cookies.py` дефолт `--port 9222`, и забытый флаг уводит дамп на **чужую машину**. Если существующий бэкап помечен другим профилем, скрипт откажет в перезаписи (без `--force`). При первом дампе или бэкапе без метки такой проверки нет.

## Шаг 1. Пакеты

```bash
sudo apt-get install -y autossh
# Chrome из официального репозитория Google
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://dl.google.com/linux/linux_signing_key.pub | sudo gpg --batch --yes --dearmor -o /etc/apt/keyrings/google-chrome.gpg
sudo chmod 644 /etc/apt/keyrings/google-chrome.gpg
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" \
  | sudo tee /etc/apt/sources.list.d/google-chrome.list
sudo apt-get update && sudo apt-get install -y google-chrome-stable
google-chrome-stable --version
```

`chromium` из snap брать не стоит: конфайнмент мешает профилю вне домашнего каталога и усложняет CDP.

## Шаг 2. Скрипт chrome-ctl

**Скрипт целиком здесь не приводится - возьми его из `runbook-mac.md` (Шаг 3, блок `cat > "$HOME/bin/chrome-ctl"`)** и внеси три правки ниже. Дублировать полторы сотни строк в двух файлах дороже, чем один переход, но и сделать вид, что скрипт тут есть, нельзя: без него следующая же проверка упрется в `No such file or directory`.

Правки: `PORT` из Шага 0, `CHROME="/usr/bin/google-chrome-stable"` и блок `DISPLAY`/`XAUTHORITY` в ветке `start-gui`:

```bash
    if [ "$cmd" = "start" ]; then
      args+=( "--headless=new" )
    else
      # Режим с окном требует доступа к X-сессии: без DISPLAY Chrome не стартует.
      export DISPLAY="${DISPLAY:-:0}"
      [ -n "${XAUTHORITY:-}" ] || for x in /run/user/$(id -u)/gdm/Xauthority "$HOME/.Xauthority"; do
        [ -f "$x" ] && export XAUTHORITY="$x" && break
      done
    fi
```

Остальное - опознание своих процессов по паре "порт + профиль", длинная пауза перед `kill -9`, отказ при чужом браузере на порту - без изменений; смысл каждого решения разобран в `runbook-mac.md`.

Скрипт кладется в `<HOMEDIR>/bin/chrome-ctl`, владелец `<USER>`, права 755:

```bash
sudo -u <USER> -H mkdir -p ~<USER>/bin
# сюда - правленый скрипт из runbook-mac.md
sudo chown <USER>: ~<USER>/bin/chrome-ctl && sudo chmod 755 ~<USER>/bin/chrome-ctl
```

**`<HOMEDIR>` - фактический домашний каталог `<USER>`, а не всегда `/home/<USER>`.** На машине с LDAP или managed-аккаунтом он может лежать где угодно; `authorized_keys` и systemd `~` не раскрывают, им нужен абсолютный путь. Узнать и держать одно значение на всю установку:

```bash
HOMEDIR=$(getent passwd <USER> | cut -d: -f6); echo "$HOMEDIR"
```

Проверка локально (**гасит браузер, если он сейчас поднят** - на живой машине выполнять, когда агент не работает):

```bash
sudo -u <USER> -H ~<USER>/bin/chrome-ctl status   # stopped
sudo -u <USER> -H ~<USER>/bin/chrome-ctl start    # started (start)
sudo -u <USER> -H ~<USER>/bin/chrome-ctl stop     # stopped
```

**Chrome не запускается от root.** Поэтому и скрипт, и браузер живут под обычным пользователем; при развертывании из-под root не забыть `sudo -u <USER> -H`.

## Шаг 3. Ключ управления с forced command

Пара генерируется **на сервере** (приватная часть остается там), публичная кладется на Linux-машину:

```bash
# на сервере
mkdir -p ~/.ssh && chmod 700 ~/.ssh
[ -f ~/.ssh/chrome-ctl-<HOST> ] && [ -f ~/.ssh/chrome-ctl-<HOST>.pub ] \
  || ssh-keygen -y -f ~/.ssh/chrome-ctl-<HOST> > ~/.ssh/chrome-ctl-<HOST>.pub 2>/dev/null \
  || ssh-keygen -t ed25519 -N "" -C "chrome-ctl-<HOST>@server" -f ~/.ssh/chrome-ctl-<HOST>
awk '{print $1" "$2}' ~/.ssh/chrome-ctl-<HOST>.pub    # это и есть <AGENT_PUBKEY> - тело без комментария
```

Три ветки не украшение: пара на месте - ничего не делаем; уцелел только приватный ключ - восстанавливаем из него публичную часть; нет ничего - генерируем. Голый `ssh-keygen -f` на повторном прогоне спросил бы "Overwrite (y/n)?", а при неинтерактивном запуске мог бы перегенерировать пару - и уже прописанная на Linux-машине строка `authorized_keys` молча перестала бы пускать.

На Linux-машине строка добавляется под `<USER>` с той же двухшаговой проверкой, что на macOS:

```bash
sudo -u <USER> -H bash -c '
mkdir -p ~/.ssh && chmod 700 ~/.ssh
touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
KEYBODY="<AGENT_PUBKEY>"
LINE="command=\"<HOMEDIR>/bin/chrome-ctl\",restrict $KEYBODY"
if grep -qF "$LINE" ~/.ssh/authorized_keys; then
  echo "уже настроено"
elif grep -qF "$KEYBODY" ~/.ssh/authorized_keys; then
  echo "ВНИМАНИЕ: ключ уже в authorized_keys с другими ограничениями - заменить строку руками:"
  grep -nF "$KEYBODY" ~/.ssh/authorized_keys
else
  printf "%s\n" "$LINE" >> ~/.ssh/authorized_keys && echo "добавлено"
fi
'
```

Сравнение - по телу ключа (`тип base64`), а не по всей строке: комментарий произволен, и по нему тот же ключ не опознался бы. Найденную чужую строку скрипт не трогает: sshd применяет первую подошедшую, поэтому дописать правильную рядом со старой бесполезно - старую убирают руками. Путь в `command=` обязан быть абсолютным: `authorized_keys` не раскрывает `~` и `$HOME`.

## Шаг 4. Выделенный ключ туннеля

Генерируется **на Linux-машине** под `<USER>`, публичная часть уезжает на сервер. Проверка существования - та же трехветочная, по той же причине:

```bash
sudo -u <USER> -H bash -c '
mkdir -p ~/.ssh && chmod 700 ~/.ssh
[ -f ~/.ssh/agent-tunnel ] && [ -f ~/.ssh/agent-tunnel.pub ] \
  || ssh-keygen -y -f ~/.ssh/agent-tunnel > ~/.ssh/agent-tunnel.pub 2>/dev/null \
  || ssh-keygen -t ed25519 -N "" -C "agent-tunnel@<HOST>" -f ~/.ssh/agent-tunnel'

KEYBODY=$(sudo -u <USER> awk '{print $1" "$2}' ~<USER>/.ssh/agent-tunnel.pub)
[ -n "$KEYBODY" ] || { echo "не удалось прочитать agent-tunnel.pub"; exit 1; }
```

Строка на сервере (OpenSSH 7.8+) добавляется с той же двухшаговой проверкой:

```bash
LINE="command=\"/usr/bin/false\",restrict,port-forwarding,permitlisten=\"127.0.0.1:<CDP_PORT>\",permitlisten=\"127.0.0.1:<CTL_PORT>\",permitopen=\"127.0.0.1:1\" $KEYBODY agent-tunnel-<HOST>"
ssh <SERVER> "
  mkdir -p ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
  if grep -qF '$LINE' ~/.ssh/authorized_keys; then
    echo 'уже настроено'
  elif grep -qF '$KEYBODY' ~/.ssh/authorized_keys; then
    echo 'ВНИМАНИЕ: этот ключ уже есть с другими ограничениями - заменить строку руками:'
    grep -nF '$KEYBODY' ~/.ssh/authorized_keys
  else
    printf '%s\n' '$LINE' >> ~/.ssh/authorized_keys && echo 'добавлено'
  fi
"
```

`command="/usr/bin/false"` обязателен: одного `restrict` мало, он не запрещает выполнение команд. `permitlisten` сужает `-R` до двух наших точек, `permitopen` на заведомо неиспользуемый порт фактически запрещает `-L`.

## Шаг 5. Проверить GatewayPorts ДО поднятия туннеля

До запуска примени [общую проверку](SKILL.md#проверка-перед-запуском-туннеля). Администратор проверяет `GatewayPorts` через `sshd -T -C` на сервере для фактического пользователя, исходного хоста и адреса с учётом остальных условий `Match`. Не подставляй адрес привязки туннеля вместо адреса подключения. Допустимы `no` или `clientspecified` при локальной привязке. При `yes`, недостатке прав или неоднозначности не запускай туннель.

## Шаг 6. systemd-юнит

```bash
sudo tee /etc/systemd/system/agent-tunnel.service >/dev/null <<'EOF'
[Unit]
Description=Reverse SSH tunnel to <SERVER> (agent browser)
After=network-online.target
Wants=network-online.target

[Service]
User=<USER>
Environment=AUTOSSH_GATETIME=0
ExecStart=/usr/bin/autossh -M 0 -N \
  -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3 \
  -o ExitOnForwardFailure=yes \
  -o StrictHostKeyChecking=accept-new \
  -o IdentitiesOnly=yes \
  -i <HOMEDIR>/.ssh/agent-tunnel \
  -R 127.0.0.1:<CDP_PORT>:127.0.0.1:<CDP_PORT> \
  -R 127.0.0.1:<CTL_PORT>:127.0.0.1:22 \
  <SERVER_USER>@<SERVER_HOST>
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now agent-tunnel.service
# enable --now не перезапускает уже активный юнит: при повторном прогоне с
# новыми портами/сервером процесс продолжил бы жить со старым ExecStart
sudo systemctl restart agent-tunnel.service
journalctl -u agent-tunnel.service -n 20 --no-pager
```

Пояснения к параметрам, которые легко счесть лишними:

- `AUTOSSH_GATETIME=0` - без него autossh при `-M 0` под systemd считает быстрый обрыв фатальным и не перезапускается;
- `IdentitiesOnly=yes` - иначе ssh-агент подсунет первый попавшийся ключ, и туннель пойдет не под тем, под которым мы выдали forced command;
- `ExitOnForwardFailure=yes` - при занятом порте туннель честно падает в лог, а не поднимается наполовину; `Restart=always` потом повторит;
- **системный юнит, а не user-юнит.** На сервере без логина пользователя user-юниты не стартуют, пока не включен lingering, - системный юнит с `User=` проще и надежнее.

## Шаг 7. Приемка со стороны сервера

Именно так этим пользуется агент:

```bash
ss -tln | grep -E ":(<CDP_PORT>|<CTL_PORT>)\b"        # адрес обязан быть 127.0.0.1
ssh -p <CTL_PORT> -i ~/.ssh/chrome-ctl-<HOST> <USER>@127.0.0.1 status   # stopped
ssh -p <CTL_PORT> -i ~/.ssh/chrome-ctl-<HOST> <USER>@127.0.0.1 start    # started (start)
curl -s http://127.0.0.1:<CDP_PORT>/json/version                        # JSON с версией Chrome
ssh -p <CTL_PORT> -i ~/.ssh/chrome-ctl-<HOST> <USER>@127.0.0.1 "id; cat /etc/shadow"   # usage: ...
ssh -p <CTL_PORT> -i ~/.ssh/chrome-ctl-<HOST> <USER>@127.0.0.1 stop     # stopped
```

**Предпоследняя строка** должна вернуть подсказку по использованию `chrome-ctl`. Вернула результат команды - forced command не работает (ключ попал в `authorized_keys` без `command=` либо сработала более ранняя строка с тем же ключом), и схему в таком виде оставлять нельзя.

Но одной этой проверки мало: `command=` ограничивает только исполняемую команду, а проброс портов, PTY и agent forwarding запрещает `restrict`. Строка без него тест выше пройдет, оставив ключу доступ в сеть машины. На Linux-машине под `<USER>` строка с этим ключом должна быть одна, с `command=` и `restrict`:

```bash
grep -nF "<AGENT_PUBKEY>" ~/.ssh/authorized_keys
```

С сервера убедись, что проброс закрыт, по **тексту отказа** (порт 15556 на машине должен быть свободен, `-F /dev/null` отключает чужие ключи и настройки из `~/.ssh/config`):

```bash
timeout 5 ssh -F /dev/null -p <CTL_PORT> -i ~/.ssh/chrome-ctl-<HOST> -o IdentitiesOnly=yes \
  -W 127.0.0.1:22 <USER>@127.0.0.1 </dev/null   # administratively prohibited
timeout 5 ssh -F /dev/null -p <CTL_PORT> -i ~/.ssh/chrome-ctl-<HOST> -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes \
  -N -R 15556:127.0.0.1:22 <USER>@127.0.0.1     # remote port forwarding failed
```

Другой ответ или обрыв по `timeout` - запрет не подтвержден, ключ может пускать в домашнюю сеть. На код возврата не смотри: 255 дает и закрытый порт, и отказ во входе.

## Шаг 8. Бэкап сессии

Схема бэкапа общая с macOS (`runbook-mac.md`, "Шаг 6б"), скрипт тот же - `scripts/chrome-cookies.py`. Пропускать шаг не стоит: это единственное, что избавляет от повторного ручного логина с 2FA, когда профиль придется поднимать заново.

Порядок здесь обратный приемке: сначала поднять браузер **с окном** и залогиниться руками, и только потом снимать дамп - на чистом профиле снимать нечего.

```bash
ssh -p <CTL_PORT> -i ~/.ssh/chrome-ctl-<HOST> <USER>@127.0.0.1 start-gui   # окно на домашней машине
# зайти на нужный сайт руками, пройти 2FA
python3 scripts/chrome-cookies.py dump --port <CDP_PORT> --domain <ДОМЕН> --require-cookie <СЕССИОННАЯ_КУКА>
python3 scripts/chrome-cookies.py list
```

**`--port` обязателен, если пара нестандартная.** Дефолт скрипта - `9222`; забытый флаг подключит дамп к первой машине. Существующий бэкап с меткой другого профиля скрипт защитит отказом (без `--force`), но при первом дампе или бэкапе без метки сравнивать профили не с чем.

Проверка `--require-cookie` и сохранение дампа - по [rules/agent-browser.md](../../rules/agent-browser.md).

Хранилище (`~/.config/browser-sessions/`) держать вне репозитория и вне синкаемых папок, права 600. Содержимое дампа - секрет, эквивалент пароля (`rules/secrets-handling.md`).

## Шаг 9. Сторож простоя (по желанию)

Страховка на случай, если агент забудет погасить браузер. Логика та же, что в macOS-версии, отличается механика запуска (systemd timer) и способ увидеть соединения (`ss` вместо `netstat`):

```bash
sudo -u <USER> -H tee ~<USER>/bin/chrome-idle-guard >/dev/null <<'EOF'
#!/bin/bash
# Гасит агентский Chrome, если к порту CDP не обращались дольше IDLE_MAX секунд.
# Запуск раз в 20 секунд: короткое обращение видно и после закрытия, система
# держит его в TIME_WAIT (macOS около 30 секунд, Linux 60).
PORT=<CDP_PORT>
IDLE_MAX="${GUARD_IDLE_MAX:-3600}"
GAP_MAX=300     # сторож сам не работал дольше - машина спала, отсчет заново
# Состояние - в приватном runtime-каталоге пользователя (режим 0700), а не в /tmp:
# там предсказуемое имя может занять другой пользователь машины.
DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/chrome-idle-guard"
mkdir -p "$DIR" 2>/dev/null && chmod 700 "$DIR" || exit 0
SEEN="$DIR/seen"; TICK="$DIR/tick"
num() { local v; v=$(cat "$1" 2>/dev/null); case "$v" in ''|*[!0-9]*) echo 0;; *) echo "$v";; esac; }
pgrep -f -- "--remote-debugging-port=$PORT" >/dev/null 2>&1 || { rm -f "$SEEN" "$TICK"; exit 0; }
now=$(date +%s); seen=$(num "$SEEN"); tick=$(num "$TICK"); echo "$now" > "$TICK"
# Список соединений недоступен - не знаем, поэтому не гасим и считаем заново.
CONNS=$(ss -tanH "( sport = :$PORT or dport = :$PORT )") || { echo "$now" > "$SEEN"; exit 0; }
if [ "$seen" -eq 0 ] || [ $((now - tick)) -gt "$GAP_MAX" ] || 
   printf '%s\n' "$CONNS" | grep -v "^LISTEN" | grep -q .; then
  echo "$now" > "$SEEN"; exit 0
fi
[ $((now - seen)) -ge "$IDLE_MAX" ] || exit 0
echo "$(date '+%F %T') простой $((now - seen)) с, гашу"
# Остановка не удалась - отсчет сохраняем, следующий запуск повторит.
"$HOME/bin/chrome-ctl" stop && rm -f "$SEEN" "$TICK"
EOF
sudo chmod 755 ~<USER>/bin/chrome-idle-guard
```

Юнит и таймер:

```bash
sudo tee /etc/systemd/system/chrome-idle-guard.service >/dev/null <<'EOF'
[Unit]
Description=Idle guard for agent Chrome

[Service]
Type=oneshot
User=<USER>
ExecStart=<HOMEDIR>/bin/chrome-idle-guard
EOF

sudo tee /etc/systemd/system/chrome-idle-guard.timer >/dev/null <<'EOF'
[Unit]
Description=Run chrome-idle-guard periodically

[Timer]
OnBootSec=1min
OnUnitActiveSec=20s
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now chrome-idle-guard.timer
systemctl list-timers chrome-idle-guard.timer --no-pager
```

Порог - час без обращений, меняется строкой `IDLE_MAX`. Причина остановки пишется в журнал службы: `journalctl -u chrome-idle-guard`.

**Сторож опциональный.** Обращением он считает любое соединение с CDP, в том числе короткое. Пока владелец проходит вход в окне сам, обращений нет: если это может занять больше часа, подними порог. Между снимком соединений и `stop` остается короткий зазор: агент, подключившийся в этот момент, получит оборванную сессию.

Второе ограничение: runtime-каталог существует, пока у пользователя есть сессия. На машине без логина (или без `loginctl enable-linger <USER>`) каталога нет, и сторож штатно выходит, ничего не гася.

> Шаги 1-7 обкатаны живой установкой на Ubuntu 24.04. Шаги 8 и 9 собраны по аналогии с macOS-версией и вживую не проверялись - при первом прохождении сверяйтесь с результатом, а не только с текстом. Логика сторожа из шага 9 проверена имитацией, `ss` - коротким запросом на живой системе. После включения таймера проверить: `systemctl list-timers` показывает следующий запуск, а `journalctl -u chrome-idle-guard` - что прогон отработал без ошибок.

## Типовые проблемы (сверх общих из macOS-ранбука)

| Симптом | Причина и что делать |
|---|---|
| `start` отвечает `failed: CDP did not answer`, в логе Chrome про root | Chrome не запускается от root - запускать под `<USER>` (`sudo -u <USER> -H`) |
| `start-gui` не открывает окно | Нет `DISPLAY`/`XAUTHORITY` либо на машине нет графической сессии: `systemctl get-default` должен быть `graphical.target`, `loginctl list-sessions` - показывать сессию |
| Юнит `active`, но порта на сервере нет | Порт занят другой машиной - смотреть `journalctl -u agent-tunnel`, там будет `remote port forwarding failed`; вернуться к Шагу 0 и взять свободную пару |
| Туннель поднимается не тем ключом | Нет `IdentitiesOnly=yes`, ssh-агент подставил другой ключ |
| Сторож гасит браузер посреди работы | Стоит прежний сторож с опросом раз в 10 минут, он не видит коротких соединений. Поставить нынешний из шага 9, при долгих ручных паузах поднять `IDLE_MAX` |

## Таблица подстановки

| Заглушка | Что это | Пример |
|---|---|---|
| `<USER>` | Пользователь на Linux-машине, под которым живут Chrome и туннель | `dwl` |
| `<HOMEDIR>` | Фактический домашний каталог `<USER>` (`getent passwd <USER>`) - нужен там, где `~` не раскрывается: `authorized_keys`, systemd | `/home/dwl` |
| `<HOST>` | Короткое имя машины, попадает в имена ключей | `home` |
| `<CDP_PORT>` | Порт Chrome DevTools Protocol на сервере | `9222`, при занятости `9223` |
| `<CTL_PORT>` | Порт управляющего канала на сервере | `2222`, при занятости `2223` |
| `<SERVER_USER>` / `<SERVER_HOST>` | Логин и адрес сервера, куда идет туннель | `dwl` / `llm.example.ru` |
| `<SERVER>` | SSH-алиас сервера для команд из ранбука | `llm` |
