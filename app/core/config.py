import csv
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


#: Avisos acumulados durante a leitura da configuracao.
#:
#: `load_app_config()` roda **antes** de `configure_logging()` — o nivel de log vem da
#: propria configuracao. Um WARNING emitido aqui nao teria handler nenhum e sumiria, que
#: e exatamente o defeito que este modulo passou a evitar. Entao os avisos ficam
#: guardados e `app/main.py` os drena assim que o logger existe.
_CONFIG_WARNINGS: List[str] = []


def _warn_config(message: str) -> None:
    _CONFIG_WARNINGS.append(message)


def drain_config_warnings() -> List[str]:
    """Devolve os avisos acumulados e esvazia o buffer."""
    drained = list(_CONFIG_WARNINGS)
    _CONFIG_WARNINGS.clear()
    return drained


@dataclass
class DefaultConfig:
    interval_seconds: int
    timeout_seconds: float
    user_agent: str


@dataclass
class RuleConfig:
    kind: str
    value: str


@dataclass
class ModuleConfig:
    slug: str
    url: str
    interval_seconds: int
    timeout_seconds: float
    user_agent: str
    rule: RuleConfig
    service_filter: List[str]
    enabled: bool


@dataclass
class AppConfig:
    modules: List[ModuleConfig]
    defaults: DefaultConfig
    log_level: str
    notifications: "NotificationConfig"
    # `json` (one object per line, for machines) or `pretty` (for `kubectl logs`), #125.
    log_format: str = "json"
    # Cadence of the status board in the log; 0 keeps only startup and change boards.
    status_board_minutes: int = 15
    # File the Kubernetes probe reads (#134); None turns it off.
    liveness_path: Optional[str] = None


@dataclass
class TelegramConfig:
    enabled: bool
    bot_token: Optional[str]
    chat_ids: List[str]
    api_url: str
    timestamp_format: str
    timestamp_zone: str
    # `per_event` aqui e `daily_summary` no loader de env (issue #100): quem constrói o
    # dataclass na mão — os testes do contrato — continua descrevendo o modo de sempre.
    mode: str = "per_event"
    summary_timezone: str = "America/Sao_Paulo"


TELEGRAM_MODES = ("daily_summary", "per_event")
LOG_FORMATS = ("json", "pretty")
ALERT_SEVERITIES = ("critical", "warning", "info")

LIVENESS_PATH_ENV = "SERVICE_MONITOR_LIVENESS_PATH"
LIVENESS_PATH_DEFAULT = "/tmp/service-checker-alive"


def liveness_path_from_env() -> Optional[str]:
    """Unset means the default; set and empty means off. Shared with `app.healthcheck`."""
    value = os.getenv(LIVENESS_PATH_ENV)
    if value is None:
        return LIVENESS_PATH_DEFAULT
    return value.strip() or None


@dataclass
class WebhookConfig:
    enabled: bool
    url: Optional[str]
    token: Optional[str]
    header_name: str


@dataclass
class GoogleChatConfig:
    enabled: bool
    # The whole URL is a credential: it carries `key` and `token` in the query
    # string. Never log it.
    webhook_url: Optional[str]
    # A Chat space accepts one request per second, shared by every webhook in it.
    min_interval_seconds: float
    # Group an alert and its recovery into one conversation, keyed on check_id.
    thread_by_check: bool
    # IANA zone every time on a card is written in (#142).
    timezone: str = "America/Sao_Paulo"


@dataclass
class AlertmanagerConfig:
    enabled: bool
    # Base URL, e.g. http://alertmanager:9093 — the channel appends /api/v2/alerts.
    url: Optional[str]
    token: Optional[str]
    header_name: str
    # How far ahead `endsAt` is placed on a firing alert. 0 means derive it from the
    # repeat window and the check interval, which is what keeps the alert from
    # expiring between two sends. See the channel README.
    resolve_after_seconds: float
    # Static labels merged into every alert, so Alertmanager can route.
    extra_labels: Dict[str, str]
    # Mirrored from NotificationConfig so the channel can size `endsAt`.
    repeat_minutes: int = 10
    # Severity of a service incident per module slug; a module not listed is `warning`.
    severity_by_module: Dict[str, str] = field(default_factory=dict)


@dataclass
class NotificationConfig:
    telegram: TelegramConfig
    webhook: WebhookConfig
    repeat_minutes: int
    error_threshold: int = 3
    # Successful checks in a row that end a *notified* monitoring failure. One success
    # in the middle of a burst of errors is not a recovery: announcing it turns a
    # flapping upstream into a failure/restored pair per flap (issue #87).
    recovery_threshold: int = 3
    google_chat: Optional["GoogleChatConfig"] = None
    alertmanager: Optional["AlertmanagerConfig"] = None
    # Where pending alerts are kept so a restart does not swallow the all-clear.
    # Empty means in-memory only, which is the previous behaviour.
    state_path: Optional[str] = None
    state_max_age_minutes: int = 1440
    # Connectivity loss of the checker itself (#106): when this fraction of the loaded
    # modules is failing at once, the failure is the checker's network, not N providers.
    connectivity_quorum: float = 0.7
    # A loss shorter than this is only logged; 0 notifies every loss.
    connectivity_tolerance_minutes: int = 10
    # Expected-loss windows as (start, end) minutes of the day, in `connectivity_timezone`.
    # A loss that starts inside one and ends before its end never notifies.
    connectivity_windows: Tuple[Tuple[int, int], ...] = ()
    connectivity_timezone: str = "America/Sao_Paulo"
    # A streak made only of anti-bot challenges is announced only once it lasts this
    # long (#112); 0 announces it at the threshold like any other failure.
    challenge_tolerance_minutes: int = 60
    # Status reports to the human channels (#124). The startup announcement waits for
    # every module's first result, but never longer than the timeout.
    startup_announce: bool = True
    startup_timeout_seconds: int = 120
    # Daily heartbeat, as minutes of the day in `heartbeat_timezone`; None is off.
    # Off by default here so a hand-built config (the tests) never schedules one.
    heartbeat_minute: Optional[int] = None
    heartbeat_timezone: str = "America/Sao_Paulo"


def load_app_config() -> AppConfig:
    defaults = DefaultConfig(
        interval_seconds=_get_int("SERVICE_MONITOR_DEFAULT_INTERVAL_SECONDS", 60),
        timeout_seconds=_get_float("SERVICE_MONITOR_DEFAULT_TIMEOUT_SECONDS", 10.0),
        user_agent=os.getenv("SERVICE_MONITOR_DEFAULT_USER_AGENT", "service-checker/1.0"),
    )

    module_slugs = _get_module_slugs()
    modules = [_load_module_config(slug, defaults) for slug in module_slugs]

    log_level = os.getenv("SERVICE_MONITOR_LOG_LEVEL", "INFO").upper()
    log_format = (os.getenv("SERVICE_MONITOR_LOG_FORMAT") or "json").strip().lower()
    if log_format not in LOG_FORMATS:
        _warn_config(
            f"SERVICE_MONITOR_LOG_FORMAT={log_format!r} is not one of "
            f"{', '.join(LOG_FORMATS)}; using json"
        )
        log_format = "json"
    status_board_minutes = _get_int("SERVICE_MONITOR_STATUS_BOARD_MINUTES", 15)
    if status_board_minutes < 0:
        _warn_config(
            f"SERVICE_MONITOR_STATUS_BOARD_MINUTES={status_board_minutes!r} is negative; "
            "using the default 15"
        )
        status_board_minutes = 15

    notifications = _load_notification_config()

    return AppConfig(
        modules=modules,
        defaults=defaults,
        log_level=log_level,
        notifications=notifications,
        log_format=log_format,
        status_board_minutes=status_board_minutes,
        liveness_path=liveness_path_from_env(),
    )


def _get_module_slugs() -> List[str]:
    raw = os.getenv("SERVICE_MONITOR_MODULES")
    if raw is None or not raw.strip():
        return ["steam"]
    return [slug.strip().lower() for slug in raw.split(",") if slug.strip()]


def _load_module_config(slug: str, defaults: DefaultConfig) -> ModuleConfig:
    prefix = slug.upper()
    url = os.getenv(f"{prefix}_URL", _default_url(slug))
    interval_seconds = _get_int(f"{prefix}_INTERVAL_SECONDS", defaults.interval_seconds)
    timeout_seconds = _get_float(f"{prefix}_TIMEOUT_SECONDS", defaults.timeout_seconds)
    user_agent = os.getenv(f"{prefix}_USER_AGENT", defaults.user_agent)
    rule_kind = os.getenv(f"{prefix}_RULE_KIND", "status").lower()
    rule_value = os.getenv(f"{prefix}_RULE_VALUE", "major,minor")
    service_filter = _get_service_filter(f"{prefix}_SERVICE_FILTER")
    enabled = _get_bool(f"{prefix}_ENABLED", True)

    return ModuleConfig(
        slug=slug,
        url=url,
        interval_seconds=interval_seconds,
        timeout_seconds=timeout_seconds,
        user_agent=user_agent,
        rule=RuleConfig(kind=rule_kind, value=rule_value),
        service_filter=service_filter,
        enabled=enabled,
    )


def _default_url(slug: str) -> str:
    if slug.lower() == "steam":
        return "https://steamstat.us/"
    if slug.lower() == "openai":
        return "https://status.openai.com/api/v2/summary.json"
    if slug.lower() == "claude":
        return "https://status.claude.com/api/v2/summary.json"
    if slug.lower() == "rockstar":
        return "https://support.rockstargames.com/servicestatus"
    if slug.lower() == "oci":
        return "https://ocistatus.oraclecloud.com/api/v2/incident-summary.rss"
    if slug.lower() == "aws":
        return "https://health.aws.amazon.com/public/currentevents"
    if slug.lower() == "gcp":
        return "https://status.cloud.google.com/incidents.json"
    if slug.lower() == "github":
        return "https://www.githubstatus.com/api/v2/summary.json"
    if slug.lower() == "bitbucket":
        return "https://bitbucket.status.atlassian.com/api/v2/summary.json"
    if slug.lower() == "cloudflare":
        return "https://www.cloudflarestatus.com/api/v2/summary.json"
    if slug.lower() == "retell":
        return "https://status.retellai.com/api/v2/summary.json"
    if slug.lower() == "elevenlabs":
        return "https://status.elevenlabs.io/api/v2/summary.json"
    return f"https://{slug}.example.com/"


def _get_int(env_name: str, default: int) -> int:
    raw = os.getenv(env_name)
    # Ausente ou vazio e configuracao, nao erro: nada a avisar.
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        # Um typo — `6O` com a letra O — era aceito para sempre, e o operador seguia
        # acreditando que tinha configurado o que digitou.
        _warn_config(
            f"{env_name}={raw!r} is not a whole number; using the default {default}"
        )
        return default


def _get_float(env_name: str, default: float) -> float:
    raw = os.getenv(env_name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        _warn_config(f"{env_name}={raw!r} is not a number; using the default {default}")
        return default


def _get_service_filter(env_name: str) -> List[str]:
    """Parse a comma-separated component filter, honouring quotes.

    A plain `split(",")` cannot express a component whose *name* contains a comma — and
    every Cloudflare point of presence does: `Arica, Chile - (ARI)`. Asking for one used
    to produce two entries, `arica` and `chile - (ari)`, neither of which exists, and the
    monitor went to ERROR with "no target components matched filter".

    `csv.reader` is the whole fix. It is stdlib, it is the convention every operator
    already recognises, and it is backward compatible: no existing filter uses quotes, so
    every one of them parses exactly as before.
    """
    raw = os.getenv(env_name, "")
    if not raw.strip():
        return []
    try:
        # One "row", so the parsed line is the list of entries. `skipinitialspace` lets
        # `a, "b, c"` work as well as `a,"b, c"`.
        rows = list(csv.reader([raw], skipinitialspace=True))
    except csv.Error as exc:
        _warn_config(
            f"{env_name}={raw!r} could not be parsed as a quoted list ({exc}); "
            "falling back to a plain comma split"
        )
        rows = []
    items = rows[0] if rows else raw.split(",")
    return [item.strip().lower() for item in items if item.strip()]


def _get_bool(env_name: str, default: bool) -> bool:
    raw = os.getenv(env_name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def _load_notification_config() -> NotificationConfig:
    chat_ids_env = os.getenv("TELEGRAM_CHAT_IDS")
    if chat_ids_env:
        chat_ids = [cid.strip() for cid in chat_ids_env.split(",") if cid.strip()]
    else:
        single_chat = os.getenv("TELEGRAM_CHAT_ID")
        chat_ids = [single_chat] if single_chat else []

    telegram = TelegramConfig(
        enabled=_get_bool("TELEGRAM_ENABLED", False),
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN"),
        chat_ids=chat_ids,
        api_url=os.getenv("TELEGRAM_API_URL", "https://api.telegram.org"),
        timestamp_format=os.getenv(
            "TELEGRAM_TIMESTAMP_FORMAT", "%Y-%m-%d %H:%M:%S %Z"
        ),
        timestamp_zone=os.getenv("TELEGRAM_TIMESTAMP_ZONE", "UTC"),
        mode=_get_telegram_mode(),
        summary_timezone=_get_summary_timezone(),
    )
    webhook = WebhookConfig(
        enabled=_get_bool("WEBHOOK_ENABLED", False),
        url=os.getenv("WEBHOOK_URL"),
        token=os.getenv("WEBHOOK_TOKEN"),
        header_name=os.getenv("WEBHOOK_HEADER_NAME", "Authorization"),
    )
    repeat_minutes = _get_int("NOTIFICATION_REPEAT_MINUTES", 10)
    if repeat_minutes < 1:
        repeat_minutes = 1
    error_threshold = _get_int("NOTIFICATION_ERROR_THRESHOLD", 3)
    if error_threshold < 1:
        error_threshold = 1
    recovery_threshold = _get_int("NOTIFICATION_RECOVERY_THRESHOLD", 3)
    if recovery_threshold < 1:
        recovery_threshold = 1
    google_chat = GoogleChatConfig(
        enabled=_get_bool("GOOGLE_CHAT_ENABLED", False),
        webhook_url=os.getenv("GOOGLE_CHAT_WEBHOOK_URL"),
        min_interval_seconds=max(
            _get_float("GOOGLE_CHAT_MIN_INTERVAL_SECONDS", 1.1), 0.0
        ),
        thread_by_check=_get_bool("GOOGLE_CHAT_THREAD_BY_CHECK", True),
        timezone=_get_timezone("GOOGLE_CHAT_TIMEZONE"),
    )
    alertmanager = AlertmanagerConfig(
        enabled=_get_bool("ALERTMANAGER_ENABLED", False),
        url=os.getenv("ALERTMANAGER_URL"),
        token=os.getenv("ALERTMANAGER_TOKEN"),
        header_name=os.getenv("ALERTMANAGER_HEADER_NAME", "Authorization"),
        resolve_after_seconds=max(
            _get_float("ALERTMANAGER_RESOLVE_AFTER_SECONDS", 0.0), 0.0
        ),
        extra_labels=_get_label_map("ALERTMANAGER_EXTRA_LABELS"),
        repeat_minutes=repeat_minutes,
        severity_by_module=_get_severity_by_module(
            "ALERTMANAGER_SEVERITY_BY_MODULE", _get_module_slugs()
        ),
    )
    state_path = (os.getenv("NOTIFICATION_STATE_PATH") or "").strip() or None
    state_max_age_minutes = max(_get_int("NOTIFICATION_STATE_MAX_AGE_MINUTES", 1440), 0)
    connectivity_quorum = _get_float("NOTIFICATION_CONNECTIVITY_QUORUM", 0.7)
    if not 0 < connectivity_quorum <= 1:
        _warn_config(
            f"NOTIFICATION_CONNECTIVITY_QUORUM={connectivity_quorum!r} is outside (0, 1]; "
            "using the default 0.7"
        )
        connectivity_quorum = 0.7
    connectivity_tolerance_minutes = _get_int("NOTIFICATION_CONNECTIVITY_TOLERANCE_MINUTES", 10)
    if connectivity_tolerance_minutes < 0:
        _warn_config(
            "NOTIFICATION_CONNECTIVITY_TOLERANCE_MINUTES="
            f"{connectivity_tolerance_minutes!r} is negative; using the default 10"
        )
        connectivity_tolerance_minutes = 10
    startup_timeout_seconds = _get_int("NOTIFICATION_STARTUP_TIMEOUT_SECONDS", 120)
    if startup_timeout_seconds < 1:
        _warn_config(
            "NOTIFICATION_STARTUP_TIMEOUT_SECONDS="
            f"{startup_timeout_seconds!r} is below 1; using the default 120"
        )
        startup_timeout_seconds = 120
    challenge_tolerance_minutes = _get_int("NOTIFICATION_CHALLENGE_TOLERANCE_MINUTES", 60)
    if challenge_tolerance_minutes < 0:
        _warn_config(
            "NOTIFICATION_CHALLENGE_TOLERANCE_MINUTES="
            f"{challenge_tolerance_minutes!r} is negative; using the default 60"
        )
        challenge_tolerance_minutes = 60
    return NotificationConfig(
        telegram=telegram,
        webhook=webhook,
        repeat_minutes=repeat_minutes,
        error_threshold=error_threshold,
        recovery_threshold=recovery_threshold,
        state_path=state_path,
        state_max_age_minutes=state_max_age_minutes,
        connectivity_quorum=connectivity_quorum,
        connectivity_tolerance_minutes=connectivity_tolerance_minutes,
        connectivity_windows=_get_time_windows("NOTIFICATION_CONNECTIVITY_WINDOWS"),
        connectivity_timezone=_get_timezone("NOTIFICATION_CONNECTIVITY_TIMEZONE"),
        challenge_tolerance_minutes=challenge_tolerance_minutes,
        startup_announce=_get_bool("NOTIFICATION_STARTUP_ANNOUNCE", True),
        startup_timeout_seconds=startup_timeout_seconds,
        heartbeat_minute=_get_heartbeat_minute(),
        heartbeat_timezone=_get_timezone("NOTIFICATION_HEARTBEAT_TIMEZONE"),
        google_chat=google_chat,
        alertmanager=alertmanager,
    )


def _get_telegram_mode() -> str:
    raw = (os.getenv("TELEGRAM_MODE") or "daily_summary").strip().lower()
    if raw in TELEGRAM_MODES:
        return raw
    _warn_config(
        f"TELEGRAM_MODE={raw!r} is not one of {', '.join(TELEGRAM_MODES)}; "
        "using daily_summary"
    )
    return "daily_summary"


def _get_summary_timezone() -> str:
    """IANA zone that decides where a summary day starts. Invalid falls back loudly."""
    return _get_timezone("TELEGRAM_SUMMARY_TIMEZONE")


def _get_timezone(env_name: str, default: str = "America/Sao_Paulo") -> str:
    """An IANA zone from the environment. Invalid falls back loudly."""
    from zoneinfo import ZoneInfo

    raw = (os.getenv(env_name) or default).strip()
    try:
        ZoneInfo(raw)
    except Exception as exc:  # noqa: BLE001
        _warn_config(
            f"{env_name}={raw!r} is not a known IANA zone "
            f"({type(exc).__name__}); using {default}"
        )
        return default
    return raw


def _get_heartbeat_minute() -> Optional[int]:
    """`NOTIFICATION_HEARTBEAT_TIME` as minutes of the day (#124).

    Unset means the default 09:00; set and empty means the heartbeat is off. A value
    that is not `HH:MM` falls back to the default loudly: switching the heartbeat off
    because of a typo would silence the one signal that says the checker is alive.
    """
    raw = os.getenv("NOTIFICATION_HEARTBEAT_TIME")
    if raw is None:
        return _HEARTBEAT_DEFAULT_MINUTE
    if not raw.strip():
        return None
    try:
        return _parse_clock(raw)
    except ValueError:
        _warn_config(f"NOTIFICATION_HEARTBEAT_TIME={raw!r} is not HH:MM; using 09:00")
        return _HEARTBEAT_DEFAULT_MINUTE


_HEARTBEAT_DEFAULT_MINUTE = 9 * 60


def _parse_clock(text: str) -> int:
    """`HH:MM` into minutes of the day; ValueError when it is not a valid time."""
    hours, sep, minutes = text.strip().partition(":")
    if not sep or len(minutes) != 2 or not hours.isdigit() or not minutes.isdigit():
        raise ValueError(text)
    value = int(hours) * 60 + int(minutes)
    if int(hours) > 23 or int(minutes) > 59:
        raise ValueError(text)
    return value


def _get_time_windows(env_name: str) -> Tuple[Tuple[int, int], ...]:
    """`HH:MM-HH:MM,...` into (start, end) minutes. A bad item is skipped with a warning.

    One typo must not discard the windows typed correctly next to it, and must not stop
    the pod: the operator sees the warning at startup and the rest keeps working.
    """
    windows = []
    for item in (os.getenv(env_name) or "").split(","):
        if not item.strip():
            continue
        start, sep, end = item.partition("-")
        try:
            if not sep:
                raise ValueError(item)
            window = (_parse_clock(start), _parse_clock(end))
        except ValueError:
            _warn_config(f"{env_name} item {item.strip()!r} is not HH:MM-HH:MM; ignoring it")
            continue
        if window[0] == window[1]:
            _warn_config(f"{env_name} item {item.strip()!r} is empty; ignoring it")
            continue
        windows.append(window)
    return tuple(windows)


def _get_severity_by_module(env_name: str, module_slugs: List[str]) -> Dict[str, str]:
    """Parse `module=severity,module=severity`, warning about every entry it ignores.

    Unlike `_get_label_map`, nothing is dropped in silence: an ignored entry leaves the
    module at `warning`, and the operator who asked for `critical` would only find out
    during the incident that was supposed to page.
    """
    severities: Dict[str, str] = {}
    for entry in os.getenv(env_name, "").split(","):
        if not entry.strip():
            continue
        module, separator, severity = (part.strip().lower() for part in entry.partition("="))
        if not separator or not module or not severity:
            _warn_config(f"{env_name} item {entry.strip()!r} is not module=severity; ignoring it")
        elif severity not in ALERT_SEVERITIES:
            _warn_config(
                f"{env_name} item {entry.strip()!r}: severity is not one of "
                f"{', '.join(ALERT_SEVERITIES)}; ignoring it"
            )
        elif module not in module_slugs:
            _warn_config(
                f"{env_name} item {entry.strip()!r}: module is not in "
                "SERVICE_MONITOR_MODULES; ignoring it"
            )
        else:
            if severities.get(module, severity) != severity:
                _warn_config(
                    f"{env_name} lists {module!r} more than once; "
                    f"using {severity!r} instead of {severities[module]!r}"
                )
            severities[module] = severity
    return severities


def _get_label_map(env_name: str) -> Dict[str, str]:
    """Parse `k=v,k=v` into a dict, skipping anything malformed.

    A typo in a routing label must not stop the service from starting; the pairs
    that do parse are still useful, and the ones that do not are simply absent.
    """
    raw = os.getenv(env_name, "")
    labels: Dict[str, str] = {}
    for pair in raw.split(","):
        key, separator, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        if separator and key and value:
            labels[key] = value
    return labels
