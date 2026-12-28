# Аддоны

Аддоны помогают собрать привычные инструменты разработчика в Jwu. Например,
можно вывести результаты CI на доску, добавить команду бота или найти
зависимости функции через [Graphify](../addons/graphify/README.md).

В поставку входят `telegram` для [уведомлений и команд](notifications.md)
и обязательный `claude-workers` для запуска Claude Remote Control по запросу.
Список зависит от окружения, в котором запущен Jwu:

```bash
jwu addons list
jwu addons list --json
```

## Установка

Устанавливайте только доверенные Python-пакеты: их код выполняется в процессе
Jwu. Для установки через pipx из локального каталога:

```bash
pipx inject jwu ./my-addon
jwu addons list
```

Если MCP запущен в другом окружении, поставьте пакет и туда. Переподключите
MCP. Если используете демон, перезапустите его через `jwu daemon install`
с прежним `--interval`. Для навыков и агентов аддона сначала проверьте список
файлов, затем обновите выбранный клиент:

```bash
jwu install --for opencode --preview
jwu install --for opencode
```

## Включение и диагностика

`jwu addons disable telegram` отключает обмен с Telegram для всех воркспейсов
этой установки. `jwu addons enable telegram` возвращает его. После смены
настройки перезапустите затронутые процессы. Пакет и уже установленные файлы
клиента остаются на месте.

| Состояние в `addons list --json` | Что проверить |
|---|---|
| `active` | Аддон загружен. Доступ к внешнему сервису проверяйте отдельно. |
| `disabled` | Имя записано в `addons.json` рядом с конфигурацией Jwu. Модуль не импортируется. |
| `broken` | Проверьте ошибку импорта, версию API или регистрацию команд и инструментов. |
| `blocked` | Проверьте зависимости `REQUIRES`, включая циклы. |

`jwu doctor` показывает диагностику аддонов. Даже с `--offline` Jwu вызывает
их обработчики `doctor`: например, настроенный Telegram проверяет связь с ботом.
Для просмотра списка без проверки доступов используйте `jwu addons list`.

Если от аддона зависят другие,
`disable` предупредит об этом. С `--force` зависимые аддоны перестанут
подключаться. Отключить `claude-workers` нельзя.

## Свой аддон: API 4

Зарегистрируйте модуль в `pyproject.toml` своего пакета:

```toml
[project.entry-points."jwu.addons"]
my-addon = "my_package.my_addon"
```

В `my_package/my_addon.py` добавьте команду `jwu my-workspace`, которая
покажет выбранный воркспейс:

```python
from jwu.addon_api import cli_read_state, workspace_slug

JWU_API = 4


def register_cli(app):
    @app.command("my-workspace")
    def my_workspace():
        with cli_read_state() as state:
            print(workspace_slug(state))
```

Ядро проверяет `JWU_API` после импорта. Не выполняйте сетевые запросы
и запись при импорте. Зависимости от других аддонов указывайте по имени
точки входа, например `REQUIRES = ["chat-source"]`.

Публичный интерфейс — [jwu.addon_api](../src/jwu/addon_api.py).
Получайте состояние на время одного вызова. Для MCP используйте
`with read_state(workspace) as state`. Правила записи и замены прежних
обработчиков — в [таблице перехода на API 4](local-operations.md#переход-на-api-4).

### Какие обработчики добавить

Все обработчики необязательны. [Сигнатуры и примеры возвращаемых значений](../src/jwu/core/addons.py).

| Задача | Обработчики |
|---|---|
| Команды, инструменты MCP, навыки и агенты | `register_cli`, `register_mcp`, `skills_dir`, `agents_dir`, `after_hints` |
| Команды и кнопки бота | `bot_text`, `bot_commands` / `bot_command`, `callback_prefixes` / `bot_callback`, `menu_buttons` / `menu_action`, `status_lines` |
| Доставка уведомлений и приём команд | `facades()` возвращает фабрики [отправителей](../src/jwu/core/notify.py) по имени. Jwu использует первый ненулевой результат. |
| Чтение комнат, сообщений и упоминаний | `chat_sources()` возвращает фабрики [источников](../src/jwu/core/chats.py); для ненастроенного источника фабрика возвращает `None` |
| Фоновые проверки | `daemon_tasks()` возвращает список `(имя, интервал_в_секундах, функция)`; функция получает `senders`, закрывайте каждый отправитель в `finally` |
| Диагностика | `doctor(state, workspace)` возвращает список `(название, статус, пояснение)`, статусы `ok`, `warn`, `fail` |

`config_sections()` объявляет секции настроек: например, `["demo"]`
открывает `cfg.addons["demo"]`. Для секрета объявите в `secret_slots()`
соответствие `{"demo.token": "DEMO_TOKEN"}`. В обработчике с доступом к слоту
используйте `config_slot(cfg, "demo.token")`. Непустая переменная окружения
имеет приоритет над сохранённым значением.

### Доска и PR

- `board_groups()` возвращает группы с `group`, `title` и функцией
  `items(state, workspace_id, login)`. У пункта есть `key`, `title`, `problems`,
  `job_id`, `revision`. Создавайте работу при выборе пункта:
  `take_locked(state, key, session)` возвращает `job_id` и `created` в словаре
  и выполняется внутри транзакции доски. Для служебных работ есть `hide_job(job)`.
- `pr_autotests(cfg, pr)` возвращает `None` или словарь с `state`:
  `not_started`, `queued`, `running`, `passed`, `failed`, `aborted`, `unknown`.
  Можно добавить `url`, `build_number`, `reason` и время в миллисекундах.
  Для запуска нужен единственный активный аддон, который и проверяет статус,
  и реализует `pr_autotests_run(cfg, pr, options)`. Перед запуском Jwu проверяет
  согласованный `expected_head`, открытый PR, CI и очередь.
- `pr_review_rounds(cfg, pr, comments)` разбирает комментарии бота в
  [историю ревью](review-history.md). Для каждого прогона верните `findings`
  с `level`, `text` и при наличии `file`, `line`. Уникальный `source_key`
  защищает от повторного импорта, `comment_ids` исключает разобранные
  комментарии из обсуждений людей.

[Все руководства](README.md)
