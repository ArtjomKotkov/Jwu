# Интеграции: Confluence, Zephyr Scale и SSH

Из Jwu можно обновить документацию задачи, подобрать тест-кейсы и посмотреть
логи стенда. В примерах `demo` — воркспейс проекта. Замените его, адреса
и идентификаторы своими. Для отправки изменений кода см. [политику Git](git.md).

## Confluence

Jwu использует настройки входа Jira, включая прокси. Укажите адрес
**доверенного** сервера Confluence и пространство по умолчанию. Найдите
страницу по CQL и проверьте её содержимое и версию:

```bash
jwu -W demo confluence setup --url https://wiki.example.org --space APP
jwu -W demo confluence search 'space = APP and title ~ "Оплата"'
jwu -W demo confluence children 123456
jwu -W demo confluence page 123457 --body
```

Для новой страницы подготовьте `page.html` в формате Confluence storage
(XHTML). Для вики-разметки добавьте `--format wiki`. Эти команды показывают
превью **без записи**:

```bash
jwu -W demo confluence create --title "Возврат оплаты" --parent 123456 -F page.html --json
jwu -W demo confluence update 123457 -F page.html -m "Уточнены сроки возврата" --json
```

- `create` берёт пространство у родителя. Без `--parent` укажите `--space`
  или задайте его в `setup`. Занятый заголовок в том же пространстве
  блокирует создание.
- `update` заменяет **весь текст** из `-F`. Для переименования достаточно
  `--title`. Превью показывает версию и размер текста; сверяйте сам файл
  с текущей страницей отдельно.
- Без `--json` и `--yes` терминал запросит подтверждение и при согласии
  выполнит запись. Для согласованной записи без запроса добавьте `--yes`,
  а для `update` также `--expected-version` со значением `version` из превью.
  Если версия изменилась, перечитайте страницу и повторите согласование.

Через MCP сначала используйте `jwu_confluence_create_preview` или
`jwu_confluence_update_preview`. Удаление страниц не поддерживается.

## Zephyr Scale

Нужен воркспейс с Jira Server или Data Center и доступом к Zephyr Scale.
Проект тест-кейсов может отличаться от проекта задачи. Начните с уже
привязанных кейсов: `for-issue` подскажет подходящие папки.

```bash
jwu -W demo zephyr projects
jwu -W demo zephyr setup --project QA
jwu -W demo zephyr for-issue APP-123
jwu -W demo zephyr case QA-T1
jwu -W demo zephyr search 'projectKey = "QA" AND folder = "/smoke"'
jwu -W demo zephyr fields
jwu -W demo zephyr folders
```

Пример `case.json` для создания кейса:

```json
{
  "name": "Возврат оплаты",
  "precondition": "Есть оплаченный заказ",
  "steps": [
    {"step": "Подтвердить возврат", "expected": "Статус заказа изменился на «Возвращён»"}
  ]
}
```

Следующие команды меняют Zephyr. Каждая запросит подтверждение, если
не передан `--yes`. Для привязки и правки подставьте ключ созданного кейса.
В `patch.json` включите только изменяемые поля; `steps` заменяет список шагов.

```bash
jwu -W demo zephyr create case.json
jwu -W demo zephyr link QA-T2 APP-123
jwu -W demo zephyr update QA-T2 patch.json
jwu -W demo zephyr folder-create /payments
```

`link` добавляет связи к существующим. Удаление кейсов не поддерживается.
Для подготовки кейсов агентом загрузите регламент командой
`jwu -W demo zephyr rules test-case-rules.md`. Он сохранится как инструкция
`zephyr-testcase-rules`. Своего агента можно указать в `setup` через `--agent`.
В MCP `jwu_zephyr_context` одним запросом собирает кейсы задачи, папки,
поля проекта, имя агента и ссылку на регламент, если он загружен.

## SSH-стенды

В основном MCP инструмент `jwu_ssh_servers` показывает стенды и права,
`jwu_ssh` читает статус и логи конкретного юнита systemd или контейнера
Docker. Для логов можно задать `lines` от 1 до 1000 (по умолчанию 100).
Воркспейс должен совпадать с папкой сессии или `JWU_WORKSPACE` процесса MCP.

Сверьте ключ сервера в `known_hosts`. Встроенный OpenSSH использует ключ
или `ssh-agent`, без интерактивного ввода пароля. Для ключа с парольной
фразой загрузите его в агент и используйте `--agent`. Настройте доступ
в своём терминале. `ssh add` перезаписывает одноимённый стенд.

```bash
jwu -W demo ssh list
jwu -W demo ssh add test --host test.example.org --user reader --agent
jwu -W demo ssh policy test status systemd api.service allow
jwu -W demo ssh policy test logs systemd api.service ask
jwu -W demo ssh policy test logs docker api grant
jwu -W demo ssh policy test
```

Правило привязано к стенду, действию, типу и точному имени цели.
По умолчанию действует `deny`. При `allow` запрос выполняется сразу,
при `ask` требуется подтверждение в чате. Для `grant` проверьте параметры
в своём терминале: например, `jwu -W demo ssh grant 42` выдаёт разовый
допуск на 10 минут после подтверждения. Для отказа добавьте `--deny`.
Повторите исходный запрос с тем же `grant_id`.

Jwu также проверяет списки разрешённых и запрещённых команд стенда.
После изменения адреса, способа входа или списков настройте правила заново.
Они действуют только в `jwu_ssh`. Прямой SSH и запись в БД через shell
ограничивайте отдельно в клиенте.

### Отдельный ssh-mcp для Claude Code

Для пароля и SFTP предусмотрена отдельная интеграция. **ssh-mcp не проверяет
ключ сервера.** У него свои ограничения: `ssh add --policy readonly`
задаёт набор команд просмотра, `--allow` и `--deny` меняют списки,
`--policy none` снимает стандартные ограничения. Конфигурация может содержать
пароль и парольную фразу в открытом виде; Jwu сохраняет её с правами `0600`.

`jwu -W demo ssh install --dry-run` показывает план установки. Для установки
уберите `--dry-run`. `ssh config` обновляет файл, `ssh uninstall` снимает
регистрацию в клиенте, сохраняя файл и стенды. `ssh rm test` удаляет
запись стенда из воркспейса.

[Все руководства](README.md)
