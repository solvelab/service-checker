"""Tests for the Alertmanager channel.

The hazard here is not transport, it is semantics. Alertmanager expects firing alerts to
be retransmitted, and resolves them on its own once `endsAt` elapses. The Service Checker
suppresses repeats inside `NOTIFICATION_REPEAT_MINUTES`, and does so before any channel is
called. Get the margin wrong and the alert flaps: self-resolved at the timeout, recreated
at the next send, forever.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import (
    AlertmanagerConfig,
    ModuleConfig,
    NotificationConfig,
    RuleConfig,
    TelegramConfig,
    WebhookConfig,
    drain_config_warnings,
    load_app_config,
)
from app.core.notifications import NotificationManager
from app.core.types import NOTIFIER_METHODS, MonitorResult, MonitorStatus, Notifier
from app.notifications.alertmanager.notifier import (
    ALERTNAME_MONITORING,
    ALERTNAME_SERVICE,
    RESERVED_LABELS,
    AlertmanagerNotifier,
)

_NOW = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)$")


def _config(*, url="http://alertmanager:9093", token=None, resolve_after=0.0,
            extra=None, repeat_minutes=10, enabled=True, severity=None):
    return AlertmanagerConfig(
        enabled=enabled,
        url=url,
        token=token,
        header_name="Authorization",
        resolve_after_seconds=resolve_after,
        extra_labels=extra or {},
        repeat_minutes=repeat_minutes,
        severity_by_module=severity or {},
    )


def _client(status=200, text="{}", raises=None):
    response = MagicMock()
    response.status_code = status
    response.text = text
    client = MagicMock()
    client.post = AsyncMock(side_effect=raises) if raises else AsyncMock(return_value=response)
    return client


def _result(items=None, payload=None, reason="API: major_outage", message="github status degraded"):
    return MonitorResult(
        status=MonitorStatus.ALERT,
        message=message,
        reason=reason,
        duration_ms=100.0,
        payload=payload,
        reason_items=items,
    )


def _send(notifier, method="send_alert", *, result=None, client=None, logger=None,
          module_id="github", interval=60, when=None):
    client = client or _client()
    logger = logger or MagicMock(spec=logging.Logger)
    asyncio.run(
        getattr(notifier, method)(
            module_id=module_id,
            result=result if result is not None else _result(),
            interval_seconds=interval,
            level_name="WARNING",
            event_name="service_alert",
            event_time=when or _NOW,
            http_client=client,
            logger=logger,
        )
    )
    return client, logger


def _alert(client):
    return client.post.call_args[1]["json"][0]


def _seconds_ahead(alert):
    starts = datetime.fromisoformat(alert["startsAt"])
    ends = datetime.fromisoformat(alert["endsAt"])
    return (ends - starts).total_seconds()


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------

def test_the_body_is_an_array_even_for_one_alert():
    client, _ = _send(AlertmanagerNotifier(_config()))
    body = client.post.call_args[1]["json"]
    assert isinstance(body, list)
    assert len(body) == 1


def test_it_posts_to_the_v2_alerts_endpoint():
    client, _ = _send(AlertmanagerNotifier(_config()))
    assert client.post.call_args[0][0] == "http://alertmanager:9093/api/v2/alerts"


def test_a_trailing_slash_in_the_base_url_does_not_double_up():
    client, _ = _send(AlertmanagerNotifier(_config(url="http://alertmanager:9093/")))
    assert client.post.call_args[0][0] == "http://alertmanager:9093/api/v2/alerts"


def test_alertname_is_always_present():
    client, _ = _send(AlertmanagerNotifier(_config()))
    assert _alert(client)["labels"]["alertname"] == ALERTNAME_SERVICE


def test_the_token_is_sent_in_the_configured_header():
    client, _ = _send(AlertmanagerNotifier(_config(token="Bearer abc")))
    assert client.post.call_args[1]["headers"]["Authorization"] == "Bearer abc"


def test_no_auth_header_when_no_token():
    client, _ = _send(AlertmanagerNotifier(_config()))
    assert client.post.call_args[1]["headers"] == {}


@pytest.mark.parametrize("field", ["startsAt", "endsAt"])
def test_timestamps_are_rfc3339_with_an_offset(field):
    client, _ = _send(AlertmanagerNotifier(_config()))
    assert _RFC3339.match(_alert(client)[field]), _alert(client)[field]


# ---------------------------------------------------------------------------
# Firing vs resolved
# ---------------------------------------------------------------------------

def test_a_firing_alert_ends_in_the_future():
    client, _ = _send(AlertmanagerNotifier(_config()))
    assert _seconds_ahead(_alert(client)) > 0


@pytest.mark.parametrize("method", ["send_recovery", "send_monitor_recovered"])
def test_a_recovery_ends_no_later_than_the_event(method):
    """Resolvido é `endsAt` já no passado — não `endsAt` antes de `startsAt`.

    A versão anterior deste teste exigia `endsAt - startsAt < 0`, que é exatamente o
    corpo que o Alertmanager recusa com `400 "start time must be before end time"`.
    Passou com 62 testes verdes e o canal nunca resolveu nada em produção: foi
    verificado o modelo mental do autor, não o contrato do servidor.
    """
    client, _ = _send(AlertmanagerNotifier(_config()), method)
    alert = _alert(client)
    assert datetime.fromisoformat(alert["endsAt"]) <= _NOW


@pytest.mark.parametrize("method", ["send_alert", "send_recovery", "send_monitor_error",
                                    "send_monitor_recovered"])
def test_starts_at_always_precedes_ends_at(method):
    """A invariante que o servidor valida, em todos os métodos e nos dois estados."""
    client, _ = _send(AlertmanagerNotifier(_config()), method)
    assert _seconds_ahead(_alert(client)) > 0


@pytest.mark.parametrize("interval", [1, 30, 60, 3600, 86400])
@pytest.mark.parametrize("repeat", [1, 10, 120])
def test_the_invariant_holds_across_every_window(interval, repeat):
    for method in ("send_alert", "send_recovery"):
        client, _ = _send(
            AlertmanagerNotifier(_config(repeat_minutes=repeat)), method,
            interval=interval,
        )
        assert _seconds_ahead(_alert(client)) > 0, (method, interval, repeat)


def test_the_margin_exceeds_the_real_gap_between_two_sends():
    """The resend lands on the first cycle at or after the repeat window elapses."""
    repeat_minutes, interval = 10, 60
    client, _ = _send(
        AlertmanagerNotifier(_config(repeat_minutes=repeat_minutes)), interval=interval
    )
    worst_case_gap = repeat_minutes * 60 + interval
    assert _seconds_ahead(_alert(client)) > worst_case_gap


@pytest.mark.parametrize("repeat_minutes,interval", [(1, 60), (10, 60), (30, 300), (60, 900)])
def test_no_flapping_across_plausible_configurations(repeat_minutes, interval):
    client, _ = _send(
        AlertmanagerNotifier(_config(repeat_minutes=repeat_minutes)), interval=interval
    )
    assert _seconds_ahead(_alert(client)) > repeat_minutes * 60 + interval


def test_the_margin_never_drops_below_the_alertmanager_default_timeout():
    """Alertmanager's own resolve_timeout defaults to 5 minutes."""
    client, _ = _send(AlertmanagerNotifier(_config(repeat_minutes=1)), interval=1)
    assert _seconds_ahead(_alert(client)) >= 300


def test_an_explicit_margin_overrides_the_derived_one():
    client, _ = _send(AlertmanagerNotifier(_config(resolve_after=4242.0)))
    assert _seconds_ahead(_alert(client)) == 4242.0


def test_a_longer_repeat_window_widens_the_margin():
    short, _ = _send(AlertmanagerNotifier(_config(repeat_minutes=10)))
    long, _ = _send(AlertmanagerNotifier(_config(repeat_minutes=60)))
    assert _seconds_ahead(_alert(long)) > _seconds_ahead(_alert(short))


# ---------------------------------------------------------------------------
# Identity: stable, distinct, deduplicable
# ---------------------------------------------------------------------------

def test_labels_are_identical_across_two_cycles_of_the_same_incident():
    """A varying label set would create a new alert each cycle instead of deduplicating."""
    notifier = AlertmanagerNotifier(_config())
    payload = [{"id": "api", "name": "API"}]
    first, _ = _send(notifier, result=_result(payload=payload), when=_NOW)
    second, _ = _send(
        notifier, result=_result(payload=payload), when=_NOW + timedelta(minutes=10)
    )
    assert _alert(first)["labels"] == _alert(second)["labels"]


def test_two_components_produce_two_distinct_label_sets():
    notifier = AlertmanagerNotifier(_config())
    api, _ = _send(notifier, result=_result(payload=[{"id": "api"}]))
    actions, _ = _send(notifier, result=_result(payload=[{"id": "actions"}]))
    assert _alert(api)["labels"] != _alert(actions)["labels"]
    assert _alert(api)["labels"]["check_id"] == "github:api"
    assert _alert(actions)["labels"]["check_id"] == "github:actions"


def test_alertname_does_not_vary_with_the_incident():
    notifier = AlertmanagerNotifier(_config())
    api, _ = _send(notifier, result=_result(payload=[{"id": "api"}]))
    actions, _ = _send(notifier, result=_result(payload=[{"id": "actions"}]))
    assert _alert(api)["labels"]["alertname"] == _alert(actions)["labels"]["alertname"]


def test_a_module_level_alert_keys_on_the_module():
    client, _ = _send(AlertmanagerNotifier(_config()), module_id="rockstar",
                      result=_result(payload={"hero": "x"}))
    labels = _alert(client)["labels"]
    assert labels["check_id"] == "rockstar"
    assert "component" not in labels


def test_monitoring_failure_is_distinguishable_by_label():
    notifier = AlertmanagerNotifier(_config())
    service, _ = _send(notifier, "send_alert")
    monitoring, _ = _send(notifier, "send_monitor_error")
    assert _alert(service)["labels"]["alertname"] == ALERTNAME_SERVICE
    assert _alert(monitoring)["labels"]["alertname"] == ALERTNAME_MONITORING
    assert _alert(monitoring)["labels"]["severity"] == "critical"


def test_every_alert_is_attributable_to_this_source():
    client, _ = _send(AlertmanagerNotifier(_config()))
    assert _alert(client)["labels"]["source"] == "service-checker"


# ---------------------------------------------------------------------------
# Cardinality: free text stays out of labels
# ---------------------------------------------------------------------------

def test_the_reason_is_an_annotation_not_a_label():
    reason = "Frankfurt / AWS Direct Connect: Increased Packet loss"
    client, _ = _send(AlertmanagerNotifier(_config()), result=_result(reason=reason))
    alert = _alert(client)
    assert alert["annotations"]["summary"] == reason
    assert reason not in alert["labels"].values()


def test_the_message_is_an_annotation_not_a_label():
    client, _ = _send(AlertmanagerNotifier(_config()), result=_result(message="a long message"))
    alert = _alert(client)
    assert alert["annotations"]["description"] == "a long message"
    assert "a long message" not in alert["labels"].values()


def test_the_incident_list_travels_as_an_annotation():
    items = ["API: major_outage", "Actions: partial_outage"]
    client, _ = _send(AlertmanagerNotifier(_config()), result=_result(items=items))
    assert _alert(client)["annotations"]["incidents"] == "API: major_outage\nActions: partial_outage"


def test_label_values_stay_short_and_bounded():
    """Long free text in a label is the classic cardinality blowout."""
    client, _ = _send(
        AlertmanagerNotifier(_config()), result=_result(reason="x" * 500, message="y" * 500)
    )
    assert all(len(value) < 100 for value in _alert(client)["labels"].values())


# ---------------------------------------------------------------------------
# Static routing labels
# ---------------------------------------------------------------------------

def test_static_labels_are_merged_into_every_alert():
    client, _ = _send(
        AlertmanagerNotifier(_config(extra={"env": "prod", "cluster": "main"}))
    )
    labels = _alert(client)["labels"]
    assert labels["env"] == "prod"
    assert labels["cluster"] == "main"


@pytest.mark.parametrize("reserved", sorted(RESERVED_LABELS))
def test_static_labels_cannot_hijack_the_alert_identity(reserved):
    client, _ = _send(
        AlertmanagerNotifier(_config(extra={reserved: "hijacked"})),
        result=_result(payload=[{"id": "api"}]),
    )
    assert _alert(client)["labels"].get(reserved) != "hijacked"


def test_no_static_labels_configured_is_fine():
    client, _ = _send(AlertmanagerNotifier(_config(extra={})))
    assert _alert(client)["labels"]["alertname"] == ALERTNAME_SERVICE


# ---------------------------------------------------------------------------
# Severity per module (#156)
# ---------------------------------------------------------------------------

def test_a_listed_module_takes_its_severity_and_the_others_stay_at_warning():
    notifier = AlertmanagerNotifier(_config(severity={"openai": "critical"}))
    openai, _ = _send(notifier, module_id="openai")
    retell, _ = _send(notifier, module_id="retell")
    assert _alert(openai)["labels"]["severity"] == "critical"
    assert _alert(retell)["labels"]["severity"] == "warning"


def test_the_recovery_carries_the_same_labels_as_the_incident():
    """A different severity would be a different alert, and nothing would be resolved."""
    notifier = AlertmanagerNotifier(_config(severity={"openai": "critical"}))
    result = _result(payload=[{"id": "01JMX", "name": "Images"}])
    firing, _ = _send(notifier, "send_alert", module_id="openai", result=result)
    resolved, _ = _send(notifier, "send_recovery", module_id="openai", result=result)
    assert _alert(firing)["labels"] == _alert(resolved)["labels"]


@pytest.mark.asyncio
async def test_a_component_keeps_the_module_severity_from_alert_to_recovery():
    """Through the manager: the severity is looked up by module, not by `check_id`."""
    config = _notification_config(True)
    config.alertmanager = _config(severity={"openai": "critical"})
    config.recovery_threshold = 1
    manager = NotificationManager(config)
    client = _client()
    down = _result(payload=[{"id": "01JMX", "name": "Images", "status": "degraded_performance"}])
    up = MonitorResult(status=MonitorStatus.OK, message="ok", reason=None, duration_ms=1.0, payload=[])
    for minutes, result in ((0, down), (10, down), (11, up)):
        await manager.handle_result(
            module_id="openai",
            result=result,
            module_config=ModuleConfig(
                "openai", "http://x", 60, 10.0, "ua",
                RuleConfig("status", "degraded_performance"), [], True,
            ),
            level_name="WARNING",
            event_name="service_alert",
            event_time=_NOW + timedelta(minutes=minutes),
            http_client=client,
            logger=MagicMock(spec=logging.Logger),
        )
    labels = [call[1]["json"][0]["labels"] for call in client.post.call_args_list]
    assert [(item["check_id"], item["severity"]) for item in labels] == [
        ("openai:01JMX", "critical")
    ] * 3


@pytest.mark.parametrize("method", ["send_monitor_error", "send_monitor_recovered"])
def test_a_monitoring_failure_stays_critical_whatever_the_module_says(method):
    notifier = AlertmanagerNotifier(_config(severity={"openai": "info"}))
    client, _ = _send(notifier, method, module_id="openai")
    assert _alert(client)["labels"]["severity"] == "critical"


def _severity_from_env(monkeypatch, raw):
    monkeypatch.setenv("SERVICE_MONITOR_MODULES", "openai,retell,aws")
    if raw is None:
        monkeypatch.delenv("ALERTMANAGER_SEVERITY_BY_MODULE", raising=False)
    else:
        monkeypatch.setenv("ALERTMANAGER_SEVERITY_BY_MODULE", raw)
    drain_config_warnings()
    severities = load_app_config().notifications.alertmanager.severity_by_module
    warnings = [w for w in drain_config_warnings() if "ALERTMANAGER_SEVERITY_BY_MODULE" in w]
    return severities, warnings


@pytest.mark.parametrize("raw, expected", [
    (None, {}),
    ("", {}),
    ("openai=critical", {"openai": "critical"}),
    (" OpenAI = Critical , aws=info,", {"openai": "critical", "aws": "info"}),
])
def test_valid_severities_are_read_without_a_warning(monkeypatch, raw, expected):
    assert _severity_from_env(monkeypatch, raw) == (expected, [])


@pytest.mark.parametrize("bad, quoted", [
    ("retell=urgent", "retell=urgent"),
    ("retell:critical", "retell:critical"),
    ("retell=", "retell="),
    ("=critical", "=critical"),
    ("github=critical", "github=critical"),
])
def test_an_invalid_entry_is_reported_and_the_valid_one_survives(monkeypatch, bad, quoted):
    severities, warnings = _severity_from_env(monkeypatch, f"{bad},openai=critical")
    assert severities == {"openai": "critical"}
    assert len(warnings) == 1
    assert quoted in warnings[0]


@pytest.mark.parametrize("severity", ["critical", "warning", "info"])
def test_every_documented_severity_is_accepted(monkeypatch, severity):
    assert _severity_from_env(monkeypatch, f"openai={severity}") == ({"openai": severity}, [])


@pytest.mark.parametrize("severity", ["error", "none", "page"])
def test_any_other_severity_is_refused_by_name(monkeypatch, severity):
    severities, warnings = _severity_from_env(monkeypatch, f"openai={severity}")
    assert severities == {}
    assert "severity is not one of" in warnings[0]


def test_a_module_listed_twice_says_which_severity_lost(monkeypatch):
    severities, warnings = _severity_from_env(monkeypatch, "openai=critical,aws=info,openai=info")
    assert severities == {"openai": "info", "aws": "info"}
    assert len(warnings) == 1
    assert "openai" in warnings[0] and "critical" in warnings[0]


def test_an_ignored_severity_reaches_the_startup_log(monkeypatch, capsys):
    from app import main

    monkeypatch.setenv("SERVICE_MONITOR_MODULES", "openai,retell")
    monkeypatch.setenv("ALERTMANAGER_SEVERITY_BY_MODULE", "openai=critical,retell=urgent")
    monkeypatch.setattr(main, "load_monitors", lambda *args, **kwargs: [])
    drain_config_warnings()
    asyncio.run(main.run_monitor_service())
    lines = [line for line in capsys.readouterr().out.splitlines() if "retell=urgent" in line]
    assert len(lines) == 1
    assert json.loads(lines[0])["level"] == "WARNING"


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
def test_an_error_response_is_logged_without_raising(status):
    client = _client(status=status, text="rejected")
    _, logger = _send(AlertmanagerNotifier(_config()), client=client)
    assert logger.error.call_count == 1
    assert str(status) in str(logger.error.call_args)


def test_a_network_failure_does_not_raise():
    client = _client(raises=OSError("connection refused"))
    _, logger = _send(AlertmanagerNotifier(_config()), client=client)
    assert logger.error.call_count == 1
    assert "connection refused" in str(logger.error.call_args)


def test_a_missing_url_skips_without_posting():
    client = _client()
    _, logger = _send(AlertmanagerNotifier(_config(url=None)), client=client)
    client.post.assert_not_called()
    logger.warning.assert_called_once()


def test_the_token_never_reaches_a_log_line():
    client = _client(status=500, text="boom")
    _, logger = _send(AlertmanagerNotifier(_config(token="Bearer SUPERSECRET")), client=client)
    text = " ".join(
        str(call)
        for method in ("debug", "info", "warning", "error")
        for call in getattr(logger, method).call_args_list
    )
    assert "SUPERSECRET" not in text


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------

def _notification_config(enabled, repeat_minutes=10):
    return NotificationConfig(
        telegram=TelegramConfig(False, None, [], "", "", "UTC"),
        webhook=WebhookConfig(False, None, None, "Authorization"),
        repeat_minutes=repeat_minutes,
        error_threshold=3,
        alertmanager=_config(enabled=enabled, repeat_minutes=repeat_minutes),
    )


def test_the_channel_satisfies_the_notifier_protocol():
    notifier = AlertmanagerNotifier(_config())
    assert isinstance(notifier, Notifier)
    for method in NOTIFIER_METHODS:
        assert callable(getattr(notifier, method))


def test_the_manager_registers_it_when_enabled():
    manager = NotificationManager(_notification_config(True))
    assert "alertmanager" in manager._notifiers


def test_the_manager_skips_it_when_disabled():
    manager = NotificationManager(_notification_config(False))
    assert "alertmanager" not in manager._notifiers


@pytest.mark.asyncio
async def test_the_channel_receives_an_event_through_the_manager():
    manager = NotificationManager(_notification_config(True))
    client = _client()
    await manager.handle_result(
        module_id="github",
        result=_result(payload=[{"id": "api", "name": "API"}]),
        module_config=ModuleConfig(
            "github", "http://x", 60, 10.0, "ua", RuleConfig("status", "major_outage"), [], True
        ),
        level_name="WARNING",
        event_name="service_alert",
        event_time=_NOW,
        http_client=client,
        logger=MagicMock(spec=logging.Logger),
    )
    assert client.post.call_count == 1
    assert _alert(client)["labels"]["check_id"] == "github:api"


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _clear(monkeypatch):
    for key in (
        "ALERTMANAGER_ENABLED",
        "ALERTMANAGER_URL",
        "ALERTMANAGER_TOKEN",
        "ALERTMANAGER_HEADER_NAME",
        "ALERTMANAGER_RESOLVE_AFTER_SECONDS",
        "ALERTMANAGER_EXTRA_LABELS",
    ):
        monkeypatch.delenv(key, raising=False)


def test_the_channel_is_disabled_by_default(monkeypatch):
    _clear(monkeypatch)
    alertmanager = load_app_config().notifications.alertmanager
    assert alertmanager.enabled is False
    assert alertmanager.url is None


def test_the_repeat_window_is_mirrored_into_the_channel(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("NOTIFICATION_REPEAT_MINUTES", "25")
    notifications = load_app_config().notifications
    assert notifications.alertmanager.repeat_minutes == notifications.repeat_minutes == 25


def test_extra_labels_are_parsed(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("ALERTMANAGER_EXTRA_LABELS", "env=prod,cluster=main")
    assert load_app_config().notifications.alertmanager.extra_labels == {
        "env": "prod",
        "cluster": "main",
    }


def test_extra_labels_tolerate_whitespace(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("ALERTMANAGER_EXTRA_LABELS", " env = prod , cluster = main ")
    assert load_app_config().notifications.alertmanager.extra_labels == {
        "env": "prod",
        "cluster": "main",
    }


@pytest.mark.parametrize("raw", ["", "novalue", "=orphan", "k=", ",,,"])
def test_malformed_extra_labels_do_not_break_startup(monkeypatch, raw):
    """A typo in a routing label must not stop the service from starting."""
    _clear(monkeypatch)
    monkeypatch.setenv("ALERTMANAGER_EXTRA_LABELS", raw)
    assert load_app_config().notifications.alertmanager.extra_labels == {}


def test_valid_pairs_survive_alongside_malformed_ones(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("ALERTMANAGER_EXTRA_LABELS", "env=prod,garbage,cluster=main")
    assert load_app_config().notifications.alertmanager.extra_labels == {
        "env": "prod",
        "cluster": "main",
    }


def test_a_negative_margin_is_clamped_to_auto(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("ALERTMANAGER_RESOLVE_AFTER_SECONDS", "-10")
    assert load_app_config().notifications.alertmanager.resolve_after_seconds == 0.0


def test_the_alert_body_is_json_serialisable():
    client, _ = _send(AlertmanagerNotifier(_config(extra={"env": "prod"})))
    json.dumps(client.post.call_args[1]["json"])
