"""Exercise the reporter and both Telegram routes without network I/O."""

import hashlib
import io
import json
import subprocess
from datetime import datetime, timezone
from unittest.mock import Mock

import boto3
import pytest

from scripts import external_monitor as monitor
from scripts import monitor_snapshot as reporter

NOW = int(datetime(2026, 1, 2, 1, 0, tzinfo=timezone.utc).timestamp())
CHANNEL = "-1001234567890"
DIRECT = "7654321"
CONFIG = {
    "chat_id": CHANNEL,
    "backup_private_chat_id": DIRECT,
    "bot_username": "synthetic_monitor",
}
AGE = b"age-encryption.org/v1\n" + b"encrypted" * 100


def healthy(now=NOW):
    times = dict.fromkeys(monitor.BACKUPS, now - 1200)
    return dict(
        ok=True, checked_at=now, local=times.copy(), used_bytes=1, **times
    )


def by_name(data, now=NOW):
    return {o.name: o for o in monitor.backup_observations(data, now)}


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    """Restart from disk for every poll. Accept only the expected API calls."""
    path = tmp_path / "state.json"
    messages = []
    offline = set()

    def transport(token, method, payload):
        if method == "getMe":
            return {
                "id": 11,
                "is_bot": True,
                "username": CONFIG["bot_username"],
            }
        chat = payload["chat_id"]
        assert chat in (CHANNEL, DIRECT)
        if method == "getChat":
            return {
                "id": int(chat),
                "type": "channel" if chat == CHANNEL else "private",
            }
        if method == "getChatMember":
            return {"status": "administrator", "can_post_messages": True}
        assert method == "sendMessage"
        if chat in offline:
            raise ConnectionError("synthetic transport failure")
        messages.append((chat, payload["text"]))
        return {}

    monkeypatch.setattr(monitor, "telegram", transport)

    def poll(data, seconds=0, config=CONFIG):
        now = NOW + seconds
        items = monitor.backup_observations(data, now)
        monitor.dispatch(
            config, "fake", monitor.load_state(path), path, items, now
        )
        assert DIRECT not in path.read_text()

    return poll, messages, offline


@pytest.mark.parametrize("kind", monitor.BACKUPS)
def test_missing_then_unconfirmed_then_verified_is_one_incident(kind, delivery):
    poll, messages, _ = delivery
    bad = healthy()
    bad["local"][kind] = None
    poll(bad)
    assert not messages
    poll(bad, 30)
    assert [i for i, _ in messages] == [CHANNEL, DIRECT]
    assert all("на сервере" in t for _, t in messages)
    bad = healthy()
    bad[kind] = None
    poll(bad, 60)
    # Unknown S3 status is neither recovery nor a new lost backup.
    poll(dict(bad, ok=False, failures=1), 120)
    assert len(messages) == 2
    poll(healthy(), 180)
    poll(healthy(), 210)
    assert [i for i, _ in messages] == [CHANNEL, DIRECT] * 2
    assert all("ВОССТАНОВЛЕНО" in t for _, t in messages[2:])


@pytest.mark.parametrize("offline_id", [CHANNEL, DIRECT])
def test_partial_delivery_retry_only_missing_recipient(offline_id, delivery):
    poll, messages, offline = delivery
    other = DIRECT if offline_id == CHANNEL else CHANNEL
    offline.add(offline_id)
    bad = dict(healthy(), logical=NOW - 7200, physical=None, recovery=None)
    poll(bad)
    poll(bad, 30)
    assert len(messages) == 1 and messages[0][0] == other
    assert messages[0][1].count("ПРОБЛЕМА") == 3
    assert "загрузка" in messages[0][1]
    offline.clear()
    poll(bad, 329)
    assert len(messages) == 1
    poll(bad, 330)
    poll(bad, 360)
    assert [i for i, _ in messages] == [other, offline_id]
    poll(healthy(), 390)
    assert len(messages) == 4
    assert {i for i, t in messages if "ВОССТАНОВЛЕНО" in t} == {DIRECT, CHANNEL}


def test_only_acknowledged_destination_gets_recovery(delivery):
    poll, messages, offline = delivery
    offline.add(DIRECT)
    bad = dict(healthy(), logical=None)
    poll(bad)
    poll(bad, 30)
    offline.clear()
    poll(healthy(), 60)
    poll(healthy(), 600)
    assert [i for i, _ in messages] == [CHANNEL, CHANNEL]
    assert "ВОССТАНОВЛЕНО" in messages[-1][1]


def test_unknown_snapshot_does_not_cancel_retry_delay(delivery):
    poll, messages, offline = delivery
    bad = dict(healthy(), recovery=None)
    offline.add(DIRECT)
    poll(bad)
    poll(bad, 30)
    offline.clear()
    poll(dict(bad, ok=False, failures=1), 60)
    poll(bad, 90)
    assert [i for i, _ in messages] == [CHANNEL]
    poll(bad, 330)
    assert [i for i, _ in messages] == [CHANNEL, DIRECT]


def test_reminders_are_independent_and_survive_restart(delivery):
    poll, messages, _ = delivery
    bad = dict(healthy(), physical=None)
    for sec in (0, 30, 3600, 14429):
        poll(bad, sec)
    assert len(messages) == 2
    poll(bad, 14430)
    assert [i for i, _ in messages] == [CHANNEL, DIRECT] * 2


def test_capacity_warning_escalation_and_recovery(delivery):
    poll, messages, _ = delivery
    for offset, used in enumerate([79, 80, 80, 94, 95, 95, 96, 94, 79, 79]):
        poll(dict(healthy(), used_bytes=used * 100_000_000), 30 * offset)
    assert [i for i, _ in messages] == [CHANNEL, DIRECT, DIRECT, CHANNEL]
    assert "80.0%" in messages[0][1] and "95.0%" in messages[1][1]
    assert all("ВОССТАНОВЛЕНО" in t for _, t in messages[2:])


def test_s3_unknown_only_alerts_channel_after_sustained_failure(delivery):
    poll, messages, _ = delivery
    bad = dict(healthy(), ok=False, failures=3, logical=None, used_bytes=10**10)
    for sec in (0, 30, 899, 900, 930):
        poll(bad, sec)
    assert len(messages) == 1 and messages[0][0] == CHANNEL
    assert "Проверка S3" in messages[0][1]
    assert messages[0][1].count("ПРОБЛЕМА") == 1
    poll(healthy(), 960)
    assert len(messages) == 2 and messages[-1][0] == CHANNEL


@pytest.mark.parametrize("kind", ["logical", "physical"])
def test_missed_db_backup_alert_and_recovery(kind, delivery):
    poll, messages, _ = delivery
    name = monitor.BACKUPS[kind][0]
    d = healthy()
    d[kind] = d["local"][kind] = NOW - 7 * 3600
    assert by_name(d)[name].ok
    # A cached sample still reflects the age at the last successful probe.
    assert by_name(d, NOW + 1)[name].ok
    d["checked_at"] = NOW + 1
    assert not by_name(d, NOW + 1)[name].ok
    poll(d, 1)
    assert not messages
    poll(d, 31)
    poll(d, 61)
    assert [chat for chat, _ in messages] == [CHANNEL, DIRECT]
    assert all(name in text and "7 ч" in text for _, text in messages)

    poll(healthy(NOW + 91), 91)
    assert [chat for chat, _ in messages[2:]] == [CHANNEL, DIRECT]
    assert all("ВОССТАНОВЛЕНО" in text for _, text in messages[2:])


def test_creation_and_upload_deadlines():
    d = healthy()
    # A previous copy is still < 7h old, but the 00:20 UTC job is missing.
    d["recovery"] = d["local"]["recovery"] = NOW - 6 * 3600
    assert "Плановая" in by_name(d)["Копия конфигурации"].detail
    d["recovery"] = d["local"]["recovery"] = NOW - 7 * 3600 - 1
    assert "7 ч" in by_name(d)["Копия конфигурации"].detail
    d["local"]["physical"] = NOW - 120
    assert "Физическая копия" not in by_name(d, NOW + 1200)
    d["checked_at"] = NOW + 1200
    assert "загрузка" in by_name(d, NOW + 1200)["Физическая копия"].detail


def test_old_reporter_and_config_remain_channel_only(delivery):
    poll, messages, _ = delivery
    old = {"logical": None, "physical": NOW, "ok": True}
    config = dict(CONFIG, backup_private_chat_id=None)
    poll(old, 0, config)
    poll(old, 30, config)
    assert len(messages) == 1 and messages[0][0] == CHANNEL
    assert "конфигурации" not in messages[0][1]


def test_channel_cannot_be_substituted_for_private_chat(monkeypatch, tmp_path):
    p = tmp_path / "config.json"
    cfg = dict(
        CONFIG,
        snapshot={"host": "192.0.2.1", "user": "monitor"},
        probes=[
            {"name": "web", "url": "https://example.org", "contains": "UMC"}
        ],
    )
    p.write_text(json.dumps(cfg))
    assert monitor.load_config(p)["backup_private_chat_id"] == DIRECT
    p.write_text(json.dumps(dict(cfg, backup_private_chat_id=CHANNEL)))
    with pytest.raises(ValueError):
        monitor.load_config(p)
    api = Mock(
        side_effect=[
            {"is_bot": True, "username": CONFIG["bot_username"]},
            {"type": "private", "id": 123},
        ]
    )
    monkeypatch.setattr(monitor, "telegram", api)
    with pytest.raises(ValueError):
        monitor.validate_private("fake", DIRECT, CONFIG["bot_username"])
    assert [c.args[1] for c in api.call_args_list] == ["getMe", "getChat"]


@pytest.mark.parametrize("broken", ["none", "absent", "length", "sha", "etag"])
def test_full_reporter_without_network(broken, tmp_path, monkeypatch, capsys):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(NOW, tz)

    monkeypatch.setattr("datetime.datetime", FixedDatetime)
    monkeypatch.setattr(reporter, "failed_creations", lambda *_: {})
    monkeypatch.setattr(reporter.time, "time", lambda: NOW)
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    name = "ugc-recovery-20260102T004000000000Z.tar.gz.age"
    (recovery / name).write_bytes(AGE)
    (recovery / "ugc-recovery-20990102T004000000000Z.tar.gz.age").write_bytes(
        AGE
    )
    (recovery / "ugc-recovery-20260102T005000000000Z.tar.gz.age").write_bytes(
        b"invalid"
    )
    (tmp_path / "base").mkdir()
    archives = {
        "backups/ugc_backup_20260102_004000.sql.gz": b"logical",
        "base_backups/ugc_basebackup_20260102_004000.tar.gz": b"physical",
    }
    for key, payload in archives.items():
        folder = tmp_path if key.startswith("backups/") else tmp_path / "base"
        (folder / key.split("/")[1]).write_bytes(payload)
    # Older, valid objects must not mask a missing newest upload.
    (tmp_path / "ugc_backup_20260102_004500.sql.gz").write_bytes(b"new")
    if broken != "absent":
        archives["recovery/" + name] = AGE
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "other/object", "Size": 12345}]},
        {"Contents": [{"Key": k, "Size": len(v)} for k, v in archives.items()]},
    ]

    def head(Bucket, Key):
        body = archives[Key]
        issue = broken if Key.startswith("recovery/") else "none"
        return {
            "ContentLength": len(body) + (issue == "length"),
            "ETag": "wrong"
            if issue == "etag"
            else hashlib.md5(body).hexdigest(),
            "Metadata": {
                "sha256": "wrong"
                if issue == "sha"
                else hashlib.sha256(body).hexdigest()
            },
        }

    client.head_object.side_effect = head
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: client)
    monkeypatch.setenv("UMC_MONITOR_BACKUP_ROOT", str(tmp_path))
    for k in (
        "S3_ENDPOINT_URL",
        "S3_BUCKET",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.setenv(k, "fake")
    monkeypatch.setattr(reporter, "RECOVERY_DIR", recovery)

    def execute(args, *, timeout, stdin):
        assert args[1:4] == ["exec", "-i", "ugc-db_backup-1"]
        assert timeout == 12 and name not in args[-1]
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin.decode()))
        exec(args[-1], {})
        return capsys.readouterr().out

    monkeypatch.setattr(reporter, "command", execute)
    result = reporter.backup_status(tmp_path / "status.json", NOW)
    assert result["ok"] and result["used_bytes"] == 12345 + sum(
        map(len, archives.values())
    )
    assert result["physical"] == NOW - 1200
    assert (
        result["logical"] == NOW - 1200
        and result["local"]["logical"] == NOW - 900
    )
    assert result["local"]["recovery"] == NOW - 1200
    assert (result["recovery"] == NOW - 1200) == (broken == "none")
    assert "загрузка" in by_name(result)["Логическая копия"].detail
    assert by_name(result)["Копия конфигурации"].ok == (broken == "none")
    for secret in (
        name,
        "fake",
        "other/object",
        hashlib.sha256(AGE).hexdigest(),
    ):
        assert secret not in json.dumps(result)
    client.get_object.assert_not_called()


@pytest.mark.parametrize("running", [True, False])
def test_stopped_backup_container_does_not_raise_secondary_s3_alerts(
    monkeypatch, tmp_path, running
):
    monkeypatch.setattr(reporter.time, "time", lambda: NOW)
    lines = b"/ugc-app-1 running healthy\n/ugc-db_backup-1 "
    lines += b"running\n" if running else b"exited\n"
    monkeypatch.setattr(
        reporter.subprocess, "run", Mock(return_value=Mock(stdout=lines))
    )
    monkeypatch.setattr(
        reporter, "command", Mock(return_value='{"ready":true}')
    )
    probe = Mock(return_value=healthy())
    monkeypatch.setattr(reporter, "backup_status", probe)
    data = reporter.snapshot(tmp_path / "cache")
    assert probe.call_count == int(running)
    items = monitor.snapshot_observations(data, data["generated_at"])
    problems = [item for item in items if not item.ok]
    assert len(problems) == int(not running)
    if not running:
        assert problems[0].private_ok is False
        assert problems[0].name == "Сервис резервного копирования"


def test_old_copy_does_not_mask_failed_dump(monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    start = NOW - 600
    log = Mock(
        stdout=b"unrelated private text",
        stderr=(
            b"2026-01-02T00:50:00.000000000Z Error creating base backup: test\n"
            b"2026-01-02T00:30:00Z Error creating backup: previous\n"
        ),
    )
    calls = Mock(return_value=log)
    monkeypatch.setattr(reporter.subprocess, "run", calls)
    monkeypatch.setattr(reporter, "run_backup_probe", healthy)
    d = reporter.backup_status(cache, NOW)
    assert d["failed_creations"] == {"physical": start}
    assert by_name(d)["Физическая копия"].private_ok is False
    assert by_name(d)["Логическая копия"].ok
    assert "test" not in cache.read_text()
    assert reporter.backup_status(cache, NOW + 30) == d
    assert calls.call_count == 1
    assert (
        reporter.failed_creations({"physical": start + 1, "logical": NOW}, d)
        == {}
    )
    calls.side_effect = subprocess.TimeoutExpired("synthetic", 1)
    assert reporter.failed_creations({}, {}) == {}
    assert reporter.backup_status(cache, NOW + 600)["failed_creations"] == {
        "physical": start
    }


def test_probe_timeout_and_log_rotation_cannot_clear_a_failed_dump(
    monkeypatch, tmp_path, delivery
):
    poll, messages, _ = delivery
    cache = tmp_path / "cache"
    monkeypatch.setattr(reporter, "syslog", Mock())
    logs = Mock(
        stdout=b"2026-01-02T00:50:00Z Error creating base backup: test",
        stderr=b"",
    )
    monkeypatch.setattr(reporter.subprocess, "run", Mock(return_value=logs))
    timeout = {"stage": "docker_exec", "error": "execution_timeout"}
    monkeypatch.setattr(
        reporter,
        "run_backup_probe",
        Mock(side_effect=[healthy(), timeout, healthy(), healthy(NOW + 1260)]),
    )

    poll(reporter.backup_status(cache, NOW))
    poll(reporter.backup_status(cache, NOW + 30), 30)
    assert len(messages) == 2
    logs.stdout = b""
    for offset in (600, 660, 690):
        poll(reporter.backup_status(cache, NOW + offset), offset)
    assert len(messages) == 2
    poll(reporter.backup_status(cache, NOW + 1260), 1260)
    assert len(messages) == 4
    assert all("ВОССТАНОВЛЕНО" in msg for _, msg in messages[2:])


def test_channel_unavailable_does_not_block_private_alert(
    monkeypatch, delivery
):
    poll, messages, _ = delivery
    monkeypatch.setattr(
        monitor, "validate_recipient", Mock(side_effect=ValueError())
    )
    bad = dict(healthy(), recovery=None)
    poll(bad)
    poll(bad, 30)
    assert len(messages) == 1 and messages[0][0] == DIRECT


def test_local_status_survives_s3_failure_without_exposing_payload(
    monkeypatch, tmp_path
):
    cache = tmp_path / "cache.json"
    monkeypatch.setattr(reporter, "syslog", Mock())
    monkeypatch.setattr(reporter, "failed_creations", lambda *_: {})
    monkeypatch.setattr(
        reporter,
        "run_backup_probe",
        lambda: {
            "stage": "list_objects",
            "error": "read_timeout",
            "extra": "hidden",
            "local": {
                "logical": NOW,
                "physical": NOW,
                "recovery": None,
                "private": "hidden",
            },
        },
    )
    data = reporter.backup_status(cache, NOW)
    assert "hidden" not in cache.read_text()
    assert not data["ok"]
    assert list(by_name(data)) == ["Копия конфигурации"]
    assert by_name(data)["Копия конфигурации"].private_ok is False
