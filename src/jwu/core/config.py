"""Конфиг и секреты.

Конфиг читается из ``~/.config/jwu/config.toml`` (с уважением к XDG_CONFIG_HOME).
Файла может не быть — тогда используются разумные дефолты под jira.example.com / git.example.com.
Токены берутся из macOS keychain (``security``) с фолбэком на переменные окружения.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import tomli_w

from . import secrets

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 — внешний бэкпорт tomli
    import tomli as tomllib  # type: ignore[no-redef]


DEFAULT_VIEWS: dict[str, str] = {
    "mine": (
        "assignee = currentUser() AND resolution = Unresolved "
        "ORDER BY updated DESC"
    ),
    # «Ждут моего ревью» здесь — это PR в Bitbucket (см. `prs --view review`),
    # а не задачи Jira: на инстансе нет поля reviewer. Для Jira-задач вью review не задаём.
    # На Jira Server нет чистого JQL под @mentions — берём задачи, где я фигурирую,
    # и комменты потом сканируются локально в service-слое.
    "mentions": (
        "(comment ~ currentUser() OR watcher = currentUser()) "
        "AND updated >= -14d ORDER BY updated DESC"
    ),
}


@dataclass
class JiraConfig:
    base_url: str = "https://jira.example.com"
    project: str = "PROJ"
    username: str = ""  # для локального матчинга упоминаний; пусто => берём из /myself
    views: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_VIEWS))
    token_account: str = "jira"
    token_service: str = "jira-pat"
    token_env: str = "JIRA_TOKEN"
    # nginx Basic-гейт перед Jira (если есть): keychain service, account=логин, -w=пароль
    proxy_basic_service: str = "jira-proxy-basic"
    # сессионный логин в Jira (когда гейт занимает заголовок Authorization):
    # keychain service, account=логин Jira, -w=пароль Jira
    login_service: str = "jira-login"
    proxy_basic_user: str = ""  # логин nginx-гейта (account для секрета proxy_basic)


@dataclass
class SupportConfig:
    """Второй Jira-инстанс (Support) — тот же REST API, но отдельный хост и СВОИ секреты.

    Креды могут совпадать с основной Jira, но лежат под отдельными keyring-сервисами
    (``support-*``), чтобы их можно было ротировать/сносить независимо. Инстанс считается
    подключённым, только когда заданы ``base_url`` и ``project`` (см. ``support_enabled``);
    иначе jwu ведёт себя как раньше, будто Support нет. Задачи резолвятся в этот инстанс
    по префиксу ключа, совпадающему с ``project`` (напр. ``SUP-7``).
    """

    base_url: str = ""
    project: str = ""  # префикс ключей этого инстанса (Support); пусто => инстанс выключен
    username: str = ""  # логин для login/proxy-секретов; пусто => берётся из session_login
    token_account: str = "support"
    token_service: str = "support-pat"
    token_env: str = "SUPPORT_TOKEN"
    proxy_basic_service: str = "support-proxy-basic"
    login_service: str = "support-login"
    proxy_basic_user: str = ""


@dataclass
class BitbucketConfig:
    base_url: str = "https://git.example.com"
    project: str = "PROJ"
    repo: str = "repo"
    token_account: str = "bitbucket"
    token_service: str = "bitbucket-pat"
    token_env: str = "BITBUCKET_TOKEN"
    username: str = ""  # непустой логин явно выбирает HTTP Basic вместо PAT


DEFAULT_GITHUB_VIEWS: dict[str, str] = {
    # Синтаксис поиска GitHub. ``@me`` он раскрывает сам — логин знать не обязательно.
    "mine": "is:issue is:open assignee:@me",
    # Кандидаты в упоминания; какие именно комментарии меня упомянули, разбирается
    # локально (как и в Jira), потому что поиск отдаёт задачи, а не комментарии.
    "mentions": "is:issue mentions:@me",
}


@dataclass
class GitHubConfig:
    """GitHub как ЕДИНСТВЕННЫЙ провайдер контура: задачи (Issues), PR и сборки (Actions).

    ``owner`` — организация или пользователь, чьи репозитории считаются «своими»
    (в ключах задач и PR он опускается: ``demo#42``). ``repos`` сужает выборку до
    перечисленных репозиториев — иначе в списки попадёт всё, что найдёт поиск по ``@me``.

    Хост отдельно для API и для веба: у github.com они разные (api.github.com), а у
    GitHub Enterprise — общий (``https://ghe.example.com/api/v3`` и ``https://ghe.example.com``).
    """

    api_url: str = "https://api.github.com"
    web_url: str = "https://github.com"
    owner: str = ""
    repos: str = ""       # через запятую; пусто => все репозитории owner'а
    username: str = ""    # логин; пусто => берётся из /user при первом обращении
    views: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_GITHUB_VIEWS))
    token_account: str = "github"
    token_service: str = "github-pat"
    token_env: str = "GITHUB_TOKEN"

    @property
    def repo_list(self) -> list[str]:
        """Репозитории из ``repos`` списком (пустые элементы отбрасываются)."""
        return [r.strip() for r in (self.repos or "").split(",") if r.strip()]


@dataclass
class JenkinsConfig:
    """CI Jenkins: глубокие детали сборок (тест-репорт, консоль) поверх статусов из Bitbucket.

    Авторизация — HTTP basic ``username:apiToken`` (API-токен из профиля Jenkins).
    Сборки jwu видит и без Jenkins (через build-status API Bitbucket); токен нужен только
    чтобы вытащить причину падения (упавшие кейсы, лог). Без него `jwu build` деградирует
    до списка статусов.
    """

    base_url: str = "https://jenkins.example.com"
    username: str = ""  # логин Jenkins = account для basic-auth и для секрета токена
    token_service: str = "jenkins-pat"
    token_env: str = "JENKINS_TOKEN"


@dataclass
class TelegramConfig:
    """Уведомления в Telegram после синка: бот (токен — секрет ``telegram.token``) и чат.

    ``chat_id`` — куда слать: id личного чата с ботом или группы (отрицательный).
    Пусто — уведомления выключены; ни одного лишнего запроса при синке не будет.
    """

    chat_id: str = ""
    token_service: str = "jwu-telegram"
    token_env: str = "TELEGRAM_BOT_TOKEN"


@dataclass
class StorageConfig:
    db_path: str = ""  # пусто => дефолт data_dir()/state.db; переопределяется env JWU_DB_PATH


@dataclass
class Config:
    jira: JiraConfig = field(default_factory=JiraConfig)
    support: SupportConfig = field(default_factory=SupportConfig)
    bitbucket: BitbucketConfig = field(default_factory=BitbucketConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    jenkins: JenkinsConfig = field(default_factory=JenkinsConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    # Откуда берутся секреты. По умолчанию — системный keyring (как исторически);
    # для конфига воркспейса подставляется secrets.DbSecrets (см. workspaces.config_for_workspace).
    secrets: "secrets.SecretSource" = field(default_factory=secrets.KeyringSecrets)
    # Секции аддонов (хук ``config_sections``): {"chat": {"host": …}} — из config.toml
    # и настроек воркспейса; ядро их не разбирает, только хранит и сохраняет.
    addons: dict = field(default_factory=dict)


# Слот секрета -> где он лежал в keyring: (service, account). Пара вычисляется из конфига,
# потому что account — это логин/имя аккаунта из соответствующей секции.
def slot_keyring_ref(cfg: Config, slot: str) -> tuple[str, str] | None:
    section, _, kind = slot.partition(".")
    if section in ("jira", "support"):
        sec = cfg.jira if section == "jira" else cfg.support
        pairs = {
            "token": (sec.token_service, sec.token_account),
            "password": (sec.login_service, sec.username),
            "gate_password": (sec.proxy_basic_service, sec.proxy_basic_user),
        }
    elif section == "bitbucket":
        pairs = {"token": (cfg.bitbucket.token_service, cfg.bitbucket.token_account),
                 "password": (f"bitbucket-login:{cfg.bitbucket.base_url}", cfg.bitbucket.username)}
    elif section == "github":
        pairs = {"token": (cfg.github.token_service, cfg.github.token_account)}
    elif section == "jenkins":
        pairs = {"token": (cfg.jenkins.token_service, cfg.jenkins.username)}
    elif section == "telegram":
        pairs = {"token": (cfg.telegram.token_service, "bot"),
                 "backup_token": (cfg.telegram.token_service, "backup-bot")}
    else:
        return None
    ref = pairs.get(kind)
    return ref if ref and all(ref) else None


def get_slot(cfg: Config, slot: str) -> str | None:
    """Значение секрета по слоту из настроенного источника (env → источник → keyring)."""
    env_var = secrets.slot_env(slot)
    if slot == "bitbucket.password":
        if not cfg.bitbucket.username:
            return None
        # Общая переменная процесса не должна подменять пароль другого контура.
        if (os.getenv("JWU_BITBUCKET_URL", "").rstrip("/") != cfg.bitbucket.base_url
                or os.getenv("JWU_BITBUCKET_USER") != cfg.bitbucket.username):
            env_var = None
    return cfg.secrets.get(
        slot, env_var=env_var, keyring_ref=slot_keyring_ref(cfg, slot)
    )


def set_slot(cfg: Config, slot: str, value: str) -> None:
    """Записать секрет по слоту в настроенный источник."""
    cfg.secrets.set(slot, value, keyring_ref=slot_keyring_ref(cfg, slot))


def addon_sections() -> list[str]:
    """Секции конфига, которые объявили аддоны (хук ``config_sections``)."""
    from . import addons

    out: list[str] = []
    for addon in addons.active():
        out += [str(n) for n in addon.call("config_sections", default=[]) or [] if str(n) not in out]
    return out


class ConfigError(RuntimeError):
    """Проблема с конфигом или отсутствующим токеном."""


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "jwu" / "config.toml"


def data_root() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "jwu"


def data_dir() -> Path:
    d = data_root()
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path(cfg: "Config | None" = None) -> Path:
    """Путь до БД: env JWU_DB_PATH → [storage].db_path → дефолт data_dir()/state.db."""
    env = os.environ.get("JWU_DB_PATH")
    if env:
        return Path(env).expanduser()
    cfg = cfg or load_config()
    if cfg.storage.db_path:
        return Path(cfg.storage.db_path).expanduser()
    return data_dir() / "state.db"


def load_config(path: Path | None = None) -> Config:
    """Прочитать конфиг; при отсутствии файла вернуть дефолты."""
    path = path or config_path()
    cfg = Config()
    if not path.exists():
        return cfg
    if tomllib is None:  # pragma: no cover
        raise ConfigError("tomllib недоступен — нужен Python 3.11+ для чтения config.toml")
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    return _apply_raw(cfg, raw)


def _apply_raw(cfg: Config, raw: dict) -> Config:
    """Наложить разобранный TOML (dict) на Config. Общая логика load_config и read_bundle."""
    j = raw.get("jira", {}) or {}
    cfg.jira.base_url = j.get("base_url", cfg.jira.base_url).rstrip("/")
    cfg.jira.project = j.get("project", cfg.jira.project)
    cfg.jira.username = j.get("username", cfg.jira.username)
    cfg.jira.token_account = j.get("token_account", cfg.jira.token_account)
    cfg.jira.token_service = j.get("token_service", cfg.jira.token_service)
    cfg.jira.token_env = j.get("token_env", cfg.jira.token_env)
    cfg.jira.proxy_basic_service = j.get("proxy_basic_service", cfg.jira.proxy_basic_service)
    cfg.jira.proxy_basic_user = j.get("proxy_basic_user", cfg.jira.proxy_basic_user)
    cfg.jira.login_service = j.get("login_service", cfg.jira.login_service)
    views = j.get("views") or {}
    if views:
        cfg.jira.views = {**DEFAULT_VIEWS, **views}

    sd = raw.get("support", {}) or {}
    cfg.support.base_url = sd.get("base_url", cfg.support.base_url).rstrip("/")
    cfg.support.project = sd.get("project", cfg.support.project)
    cfg.support.username = sd.get("username", cfg.support.username)
    cfg.support.token_account = sd.get("token_account", cfg.support.token_account)
    cfg.support.token_service = sd.get("token_service", cfg.support.token_service)
    cfg.support.token_env = sd.get("token_env", cfg.support.token_env)
    cfg.support.proxy_basic_service = sd.get("proxy_basic_service", cfg.support.proxy_basic_service)
    cfg.support.proxy_basic_user = sd.get("proxy_basic_user", cfg.support.proxy_basic_user)
    cfg.support.login_service = sd.get("login_service", cfg.support.login_service)

    b = raw.get("bitbucket", {}) or {}
    cfg.bitbucket.base_url = b.get("base_url", cfg.bitbucket.base_url).rstrip("/")
    cfg.bitbucket.project = b.get("project", cfg.bitbucket.project)
    cfg.bitbucket.repo = b.get("repo", cfg.bitbucket.repo)
    cfg.bitbucket.username = b.get("username", cfg.bitbucket.username)
    cfg.bitbucket.token_account = b.get("token_account", cfg.bitbucket.token_account)
    cfg.bitbucket.token_service = b.get("token_service", cfg.bitbucket.token_service)
    cfg.bitbucket.token_env = b.get("token_env", cfg.bitbucket.token_env)

    g = raw.get("github", {}) or {}
    cfg.github.api_url = g.get("api_url", cfg.github.api_url).rstrip("/")
    cfg.github.web_url = g.get("web_url", cfg.github.web_url).rstrip("/")
    cfg.github.owner = g.get("owner", cfg.github.owner)
    cfg.github.repos = g.get("repos", cfg.github.repos)
    cfg.github.username = g.get("username", cfg.github.username)
    cfg.github.token_account = g.get("token_account", cfg.github.token_account)
    cfg.github.token_service = g.get("token_service", cfg.github.token_service)
    cfg.github.token_env = g.get("token_env", cfg.github.token_env)
    gviews = g.get("views") or {}
    if gviews:
        cfg.github.views = {**DEFAULT_GITHUB_VIEWS, **gviews}

    k = raw.get("jenkins", {}) or {}
    cfg.jenkins.base_url = k.get("base_url", cfg.jenkins.base_url).rstrip("/")
    cfg.jenkins.username = k.get("username", cfg.jenkins.username)
    cfg.jenkins.token_service = k.get("token_service", cfg.jenkins.token_service)
    cfg.jenkins.token_env = k.get("token_env", cfg.jenkins.token_env)

    t = raw.get("telegram", {}) or {}
    cfg.telegram.chat_id = str(t.get("chat_id", cfg.telegram.chat_id) or "")
    cfg.telegram.token_env = t.get("token_env", cfg.telegram.token_env)

    for name in addon_sections():
        section = raw.get(name)
        if isinstance(section, dict):
            cfg.addons[name] = {**cfg.addons.get(name, {}), **{k: str(v) for k, v in section.items()}}

    s = raw.get("storage", {}) or {}
    cfg.storage.db_path = s.get("db_path", cfg.storage.db_path)
    return cfg


# Несекретные настройки контура из окружения: JWU_<СЕКЦИЯ>_<ПОЛЕ> → (секция, атрибут).
# Вместе со слотами секретов (JIRA_TOKEN, BITBUCKET_TOKEN, …, см. secrets.SLOT_ENV) этого
# хватает, чтобы поднять jwu без БД с настройками, keyring и визарда — «безголовый» старт.
ENV_SETTINGS: dict[str, tuple[str, str]] = {
    "JWU_JIRA_URL": ("jira", "base_url"),
    "JWU_JIRA_USER": ("jira", "username"),
    "JWU_JIRA_PROJECT": ("jira", "project"),
    "JWU_JIRA_GATE_USER": ("jira", "proxy_basic_user"),
    "JWU_SUPPORT_URL": ("support", "base_url"),
    "JWU_SUPPORT_PROJECT": ("support", "project"),
    "JWU_SUPPORT_USER": ("support", "username"),
    "JWU_SUPPORT_GATE_USER": ("support", "proxy_basic_user"),
    "JWU_BITBUCKET_URL": ("bitbucket", "base_url"),
    "JWU_BITBUCKET_USER": ("bitbucket", "username"),
    "JWU_BITBUCKET_PROJECT": ("bitbucket", "project"),
    "JWU_BITBUCKET_REPO": ("bitbucket", "repo"),
    "JWU_GITHUB_API": ("github", "api_url"),
    "JWU_GITHUB_WEB": ("github", "web_url"),
    "JWU_GITHUB_OWNER": ("github", "owner"),
    "JWU_GITHUB_REPOS": ("github", "repos"),
    "JWU_GITHUB_USER": ("github", "username"),
    "JWU_JENKINS_URL": ("jenkins", "base_url"),
    "JWU_JENKINS_USER": ("jenkins", "username"),
    "JWU_TELEGRAM_CHAT": ("telegram", "chat_id"),
}


def apply_env_overrides(cfg: Config) -> list[str]:
    """Наложить JWU_* из окружения поверх конфига. Возвращает имена применённых переменных."""
    applied: list[str] = []
    for env_name, (section, attr) in ENV_SETTINGS.items():
        value = os.environ.get(env_name)
        if value is None or value == "":
            continue
        if attr in ("base_url", "api_url", "web_url"):
            value = value.rstrip("/")
        setattr(getattr(cfg, section), attr, value)
        applied.append(env_name)
    return applied


def save_config(cfg: Config, path: Path | None = None) -> Path:
    """Записать несекретные поля в config.toml, сохранив прочие ключи и views.

    Секреты сюда НЕ пишутся (они в keyring). Каталог создаётся при необходимости.
    """
    path = path or config_path()
    raw: dict = {}
    if path.exists() and tomllib is not None:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)

    jira = raw.setdefault("jira", {})
    jira["base_url"] = cfg.jira.base_url
    jira["username"] = cfg.jira.username
    jira["project"] = cfg.jira.project
    if cfg.jira.proxy_basic_user:
        jira["proxy_basic_user"] = cfg.jira.proxy_basic_user

    # Support пишем, только если инстанс подключён — иначе не засоряем конфиг пустой секцией.
    if support_enabled(cfg):
        sd = raw.setdefault("support", {})
        sd["base_url"] = cfg.support.base_url
        sd["project"] = cfg.support.project
        sd["username"] = cfg.support.username
        if cfg.support.proxy_basic_user:
            sd["proxy_basic_user"] = cfg.support.proxy_basic_user

    bb = raw.setdefault("bitbucket", {})
    bb["base_url"] = cfg.bitbucket.base_url
    bb["project"] = cfg.bitbucket.project
    bb["repo"] = cfg.bitbucket.repo
    bb["username"] = cfg.bitbucket.username

    # GitHub пишем, только если контур им пользуется — иначе не засоряем конфиг.
    if github_enabled(cfg):
        gh = raw.setdefault("github", {})
        gh["api_url"] = cfg.github.api_url
        gh["web_url"] = cfg.github.web_url
        gh["owner"] = cfg.github.owner
        gh["repos"] = cfg.github.repos
        gh["username"] = cfg.github.username

    if cfg.jenkins.username or cfg.jenkins.base_url != JenkinsConfig().base_url:
        jk = raw.setdefault("jenkins", {})
        jk["base_url"] = cfg.jenkins.base_url
        jk["username"] = cfg.jenkins.username

    if cfg.storage.db_path:
        raw.setdefault("storage", {})["db_path"] = cfg.storage.db_path

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        tomli_w.dump(raw, fh)
    return path


def _require_slot(cfg: Config, slot: str) -> str:
    val = get_slot(cfg, slot)
    if not val:
        env_var = secrets.slot_env(slot) or ""
        hint = f" или задай переменную окружения {env_var}" if env_var else ""
        raise ConfigError(
            f"Секрет не найден ({slot}). Запусти `jwu configure`{hint}."
        )
    return val


def support_enabled(cfg: Config) -> bool:
    """Подключён ли второй Jira-инстанс (Support): заданы и хост, и project-префикс."""
    return bool(cfg.support.base_url and cfg.support.project)


def github_enabled(cfg: Config) -> bool:
    """Настроен ли GitHub: указан owner (репозитории можно и не сужать)."""
    return bool(cfg.github.owner)


def github_token(cfg: Config) -> str:
    return _require_slot(cfg, "github.token")


# --- секреты Jira-подобного инстанса (Jira / Support) ------------------------- #
# Обе секции (JiraConfig / SupportConfig) устроены одинаково, поэтому логика доступа
# общая и параметризуется префиксом слота ("jira" | "support").


def _section_login(cfg: Config, prefix: str) -> tuple[str, str] | None:
    """Сессионный логин (username из секции, пароль из хранилища) или None."""
    section = cfg.jira if prefix == "jira" else cfg.support
    if not section.username:
        return None
    pw = get_slot(cfg, f"{prefix}.password")
    return (section.username, pw) if pw else None


def _section_proxy_basic(cfg: Config, prefix: str) -> tuple[str, str] | None:
    """Креды nginx-гейта (proxy_basic_user из секции, пароль из хранилища) или None."""
    section = cfg.jira if prefix == "jira" else cfg.support
    if not section.proxy_basic_user:
        return None
    pw = get_slot(cfg, f"{prefix}.gate_password")
    return (section.proxy_basic_user, pw) if pw else None


def jira_token(cfg: Config) -> str:
    return _require_slot(cfg, "jira.token")


def support_token(cfg: Config) -> str:
    return _require_slot(cfg, "support.token")


def bitbucket_token(cfg: Config) -> str:
    return _require_slot(cfg, "bitbucket.token")


def bitbucket_login(cfg: Config) -> tuple[str, str] | None:
    """Не подставлять PAT или пароль Jira вместо отсутствующего пароля Bitbucket."""
    if not cfg.bitbucket.username:
        return None
    pw = get_slot(cfg, "bitbucket.password")
    if not pw:
        raise ConfigError("Нет пароля Bitbucket для этого хоста и логина. "
                          "Используй jwu configure --bitbucket-password '?' или укажи "
                          "JWU_BITBUCKET_URL, JWU_BITBUCKET_USER и BITBUCKET_PASSWORD вместе.")
    return cfg.bitbucket.username, pw


def telegram_token(cfg: Config) -> str:
    """Токен бота Telegram (пусто — не настроен). Не бросает: уведомления опциональны."""
    return get_slot(cfg, "telegram.token") or ""


def telegram_backup_token(cfg: Config) -> str:
    """Токен резервного бота: основной не отвечает — шлём через него (пусто — резерва нет)."""
    return get_slot(cfg, "telegram.backup_token") or ""


def jenkins_auth(cfg: Config) -> tuple[str, str] | None:
    """Basic-auth (username, apiToken) для Jenkins или None, если токен/логин не заданы.

    Возвращает None мягко (не бросает): Jenkins опционален — без него jwu всё равно
    показывает статусы сборок через Bitbucket, просто без детализации причины падения.
    """
    if not cfg.jenkins.username:
        return None
    token = get_slot(cfg, "jenkins.token")
    return (cfg.jenkins.username, token) if token else None


def jira_login(cfg: Config) -> tuple[str, str] | None:
    """Сессионный логин Jira (username из конфига, пароль из хранилища) или None."""
    return _section_login(cfg, "jira")


def jira_proxy_basic(cfg: Config) -> tuple[str, str] | None:
    """Креды nginx-гейта Jira (proxy_basic_user из конфига, пароль из хранилища) или None."""
    return _section_proxy_basic(cfg, "jira")


def support_login(cfg: Config) -> tuple[str, str] | None:
    """Сессионный логин Support (username из конфига, пароль из хранилища) или None."""
    return _section_login(cfg, "support")


def support_proxy_basic(cfg: Config) -> tuple[str, str] | None:
    """Креды nginx-гейта Support (proxy_basic_user из конфига, пароль из хранилища) или None."""
    return _section_proxy_basic(cfg, "support")


def export_bundle(cfg: Config, path: Path) -> int:
    """Записать переносимый бандл: несекретные поля + СЕКРЕТЫ (плайнтекст).

    Секреты берутся из источника, настроенного в ``cfg`` (БД воркспейса либо keyring),
    и пишутся слотами — так бандл не зависит от того, где они лежали на этой машине.
    Возвращает число выгруженных секретов. Файл содержит пароли в открытом виде —
    предназначен для переноса между машинами, хранить безопасно.
    """
    raw: dict = {
        "jira": {
            "base_url": cfg.jira.base_url,
            "username": cfg.jira.username,
            "project": cfg.jira.project,
        },
        "bitbucket": {
            "base_url": cfg.bitbucket.base_url,
            "username": cfg.bitbucket.username,
            "project": cfg.bitbucket.project,
            "repo": cfg.bitbucket.repo,
        },
        "storage": {"db_path": cfg.storage.db_path},
    }
    if cfg.jira.proxy_basic_user:
        raw["jira"]["proxy_basic_user"] = cfg.jira.proxy_basic_user
    if support_enabled(cfg):
        raw["support"] = {
            "base_url": cfg.support.base_url,
            "project": cfg.support.project,
            "username": cfg.support.username,
        }
        if cfg.support.proxy_basic_user:
            raw["support"]["proxy_basic_user"] = cfg.support.proxy_basic_user
    if github_enabled(cfg):
        raw["github"] = {
            "api_url": cfg.github.api_url,
            "web_url": cfg.github.web_url,
            "owner": cfg.github.owner,
            "repos": cfg.github.repos,
            "username": cfg.github.username,
        }
    if cfg.jenkins.username:
        raw["jenkins"] = {"base_url": cfg.jenkins.base_url, "username": cfg.jenkins.username}
    if cfg.telegram.chat_id:
        raw["telegram"] = {"chat_id": cfg.telegram.chat_id}
    for name, section in cfg.addons.items():
        if section:
            raw[name] = dict(section)

    sec_list: list[dict] = []
    for slot in secrets.all_slots():
        val = get_slot(cfg, slot)
        if val:
            sec_list.append({"slot": slot, "value": val})
    raw["secrets"] = sec_list

    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        tomli_w.dump(raw, fh)
    return len(sec_list)


def read_bundle(path: Path) -> tuple[Config, dict[str, str]]:
    """Прочитать бандл: вернуть (конфиг, секреты по слотам). Ничего никуда не пишет.

    Понимает и старый формат, где секреты были записаны парой (service, account):
    такие записи разворачиваются в слоты по тому же конфигу.
    """
    path = Path(path).expanduser()
    if not path.exists():
        raise ConfigError(f"Файл бандла не найден: {path}")
    if tomllib is None:  # pragma: no cover
        raise ConfigError("tomllib недоступен — нужен Python 3.11+ для чтения бандла")
    with path.open("rb") as fh:
        raw = tomllib.load(fh)

    cfg = _apply_raw(Config(), raw)
    by_ref = {slot_keyring_ref(cfg, slot): slot for slot in secrets.all_slots()}
    values: dict[str, str] = {}
    for entry in raw.get("secrets", []) or []:
        value = entry.get("value")
        if not value:
            continue
        slot = entry.get("slot")
        if not slot:  # старый формат: (service, account)
            slot = by_ref.get((entry.get("service"), entry.get("account")))
        if slot:
            values[slot] = value
    if "bitbucket.password" in values and not cfg.bitbucket.username:
        raise ConfigError("В бандле есть пароль Bitbucket без логина")
    return cfg, values
