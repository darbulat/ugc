#!/usr/bin/env python3
"""Small external monitor. Python stdlib only; never imports the UMC app.

Run on an independent host. Secrets come from systemd LoadCredential, not
configuration, command arguments, logs, or the production application's bot.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_BODY = 131072
MAX_BACKUP_AGE = 26 * 3600
MAX_RECOVERY_AGE = 7 * 3600
UPLOAD_GRACE = 15 * 60
S3_CAPACITY = 10_000_000_000  # Same limit as backup_recovery.py.
BACKUPS = {
    "logical": ("Логическая копия", MAX_BACKUP_AGE),
    "physical": ("Физическая копия", MAX_BACKUP_AGE),
    "recovery": ("Копия конфигурации", MAX_RECOVERY_AGE),
}
S3_ALERT_DELAY = 15 * 60
MAX_PEER_AGE = 90


@dataclass(frozen=True)
class Observation:
    name: str
    ok: bool
    detail: str
    notify_after: int = 0
    # None = channel only. Capacity has a separate threshold in the DM.
    private_ok: bool | None = None


@dataclass(frozen=True)
class Event:
    name: str
    recovered: bool
    detail: str


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect to login or a different site must not hide a failed probe.
        return None


def request_bytes(url: str, data: bytes | None = None) -> bytes:
    request = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": "UMC-External-Monitor/1.0"},
    )
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(request, timeout=8) as response:
        if response.status != 200:
            raise ValueError("unexpected_status")
        return response.read(MAX_BODY)


def check_page(probe: dict[str, str]) -> Observation:
    try:
        body = request_bytes(probe["url"]).decode("utf-8", errors="replace")
        if probe["contains"] not in body:
            return Observation(
                probe["name"],
                False,
                "Страница не содержит ожидаемого содержимого",
            )
        return Observation(probe["name"], True, "Страница доступна")
    except Exception:
        # Exception strings can contain URLs, credentials or response bodies.
        return Observation(probe["name"], False, "HTTPS-проверка не прошла")


def check_peer_heartbeat(probe: dict[str, str]) -> Observation:
    try:
        path = Path.home() / ".cache/umc-monitor/last-peer-query.json"
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError("oversized_peer_query")
        data = json.loads(raw)
        generated = data.get("generated_at")
        if (
            data.get("version") == 1
            and data.get("source_ip") == probe["host"]
            and isinstance(generated, (int, float))
            and -30 <= time.time() - generated <= MAX_PEER_AGE
        ):
            return Observation(
                probe["name"], True, "Получен свежий запрос от монитора"
            )
    except Exception:
        pass
    return Observation(
        probe["name"],
        False,
        "Нет подтверждённого запроса от Timeweb за последние 90 секунд",
    )


def backup_observation(
    kind: str, backup: dict[str, Any], now: float
) -> Observation | None:
    name, limit = BACKUPS[kind]
    checked = backup.get("checked_at", now)
    local = backup.get("local", {})
    confirmed = backup.get(kind)
    if kind in backup.get("failed_creations", ()):
        return Observation(
            name,
            False,
            "Задание создания копии базы завершилось ошибкой",
            private_ok=False,
        )
    # A cached pre-upload sample must never become proof of upload failure
    # just because the external poller's clock has moved past the grace period.
    if kind in local:
        created = local[kind]
        if created is None or not -30 <= checked - created <= limit:
            return Observation(
                name,
                False,
                f"Нет свежего архива на сервере за {limit // 3600} ч",
                private_ok=False,
            )
        if kind == "recovery":
            # config/recovery.cron runs at minute 20 every six hours UTC.
            slot = int(checked - UPLOAD_GRACE - 1200) // 21600 * 21600 + 1200
            if created < slot:
                return Observation(
                    name,
                    False,
                    "Плановая копия на сервере не создана",
                    private_ok=False,
                )
        if not backup.get("ok"):
            return None
        if confirmed != created:
            if checked - created < UPLOAD_GRACE:
                return None
            return Observation(
                name,
                False,
                "Архив создан, загрузка или целостность в S3 не подтверждена",
                private_ok=False,
            )
    elif kind == "recovery" or not backup.get("ok"):
        # Older reporters do not expose the recovery directory.
        return None
    valid = (
        isinstance(confirmed, (int, float))
        and -30 <= checked - confirmed <= limit
    )
    return Observation(
        name,
        valid,
        "Свежая копия подтверждена в S3"
        if valid
        else f"Нет подтверждённой копии в S3 за {limit // 3600} ч",
        private_ok=valid,
    )


def backup_observations(
    backup: dict[str, Any], now: float
) -> list[Observation]:
    observations = []
    if backup.get("ok") is True or backup.get("failures", 0) >= 3:
        observations.append(
            Observation(
                "Проверка S3",
                backup.get("ok") is True,
                "Не удалось проверить копии в S3",
                notify_after=S3_ALERT_DELAY,
            )
        )
    for kind in BACKUPS:
        item = backup_observation(kind, backup, now)
        if item is not None:
            observations.append(item)
    used = backup.get("used_bytes")
    if backup.get("ok") and type(used) is int and used >= 0:
        percent = used * 100 / S3_CAPACITY
        observations.append(
            Observation(
                "Место в S3",
                percent < 80,
                f"Занято {percent:.1f}% от лимита 10 ГБ",
                private_ok=percent < 95,
            )
        )
    return observations


def snapshot_observations(
    data: dict[str, Any], now: float
) -> list[Observation]:
    generated = data.get("generated_at")
    if (
        data.get("version") != 1
        or not isinstance(generated, (int, float))
        or not -30 <= now - generated <= 120
    ):
        raise ValueError("stale_or_invalid_snapshot")
    docker_ok = data.get("docker") is True
    observations = [
        Observation("Docker", docker_ok, "Проверка Docker на уровне ОС")
    ]
    if not docker_ok:
        return observations
    services = data.get("services", {})
    observations.extend(
        [
            Observation(
                "Реплики бота",
                any(services.get(x) == "healthy" for x in ("app", "app_2")),
                "Нет здоровой реплики приложения",
            ),
            Observation(
                "База и админка",
                data.get("database_ready") is True,
                "База не прошла внутреннюю проверку SELECT 1",
            ),
        ]
    )
    worker = services.get("db_backup")
    if worker in ("healthy", "unhealthy", "missing"):
        running = worker == "healthy"
        observations.append(
            Observation(
                "Сервис резервного копирования",
                running,
                "Копирование базы остановлено. Проверка S3 приостановлена",
                private_ok=running,
            )
        )
        if not running:
            return observations
    observations.extend(backup_observations(data.get("backup", {}), now))
    return observations


def check_snapshot(
    config: dict[str, str], credentials: Path
) -> list[Observation]:
    command = [
        "/usr/bin/ssh",
        "-T",
        "-n",
        "-o",
        "BatchMode=yes",
        "-F",
        "/dev/null",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UserKnownHostsFile=" + config["known_hosts"],
        "-i",
        str(credentials / "reporter_key"),
        config["user"] + "@" + config["host"],
        "umc-monitor-snapshot",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=28, check=True
        )
        if len(result.stdout) > 32768:
            raise ValueError("oversized_snapshot")
        observations = snapshot_observations(
            json.loads(result.stdout), time.time()
        )
        return [
            Observation("Сводка сервера", True, "Получена свежая сводка")
        ] + observations
    except Exception:
        return [
            Observation(
                "Сводка сервера",
                False,
                "Недоступна защищённая проверка Docker, БД и S3",
            )
        ]


def evaluate(
    state: dict[str, Any],
    observations: list[Observation],
    now: float,
    *,
    failures: int = 2,
    repeat_seconds: int = 14400,
) -> list[Event]:
    events = []
    checks = state.setdefault("checks", {})
    for observation in observations:
        entry = checks.setdefault(
            observation.name, {"bad": 0, "notified": False, "sent_at": 0}
        )
        entry["bad"] = 0 if observation.ok else min(entry["bad"] + 1, failures)
        delay_elapsed = True
        if observation.ok:
            entry.pop("failed_since", None)
        elif observation.notify_after and not entry["notified"]:
            failed_since = entry.get("failed_since")
            if not isinstance(failed_since, (int, float)) or failed_since > now:
                failed_since = entry["failed_since"] = now
            delay_elapsed = now - failed_since >= observation.notify_after
        if observation.ok and entry["notified"]:
            events.append(Event(observation.name, True, observation.detail))
        elif (
            not observation.ok
            and entry["bad"] >= failures
            and delay_elapsed
            and (
                not entry["notified"]
                or now - entry["sent_at"] >= repeat_seconds
            )
        ):
            events.append(Event(observation.name, False, observation.detail))
    return events


def acknowledge(state: dict[str, Any], events: list[Event], now: float) -> None:
    # Called only after Telegram explicitly confirms delivery acceptance.
    for event in events:
        state["checks"][event.name].update(
            notified=not event.recovered, sent_at=now
        )


def format_message(events: list[Event]) -> str:
    lines = ["UMC · внешний мониторинг"]
    for event in events:
        status = "ВОССТАНОВЛЕНО" if event.recovered else "ПРОБЛЕМА"
        detail = "Проверка снова проходит" if event.recovered else event.detail
        lines.append(f"{status}: {event.name} — {detail}")
    return "\n".join(lines)[:3900]


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"checks": {}}
    state = json.loads(path.read_text())
    validate_state(state)
    if "private" in state:
        validate_state(state["private"])
    return state


def validate_state(state: dict[str, Any]) -> None:
    if not isinstance(state.get("checks"), dict):
        raise ValueError("invalid_state")
    for entry in state["checks"].values():
        if not isinstance(entry, dict) or not isinstance(entry.get("bad"), int):
            raise ValueError("invalid_check_state")
        if not isinstance(entry.get("notified"), bool) or not isinstance(
            entry.get("sent_at"), (int, float)
        ):
            raise ValueError("invalid_check_state")


def validate_probe(probe: dict[str, str]) -> None:
    kind = probe.get("type", "https")
    if kind == "peer_heartbeat":
        ipaddress.ip_address(probe["host"])
    elif kind == "https":
        url = urllib.parse.urlsplit(probe["url"])
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("public_https_url_required")
        if not probe.get("contains"):
            raise ValueError("expected_page_content_required")
    else:
        raise ValueError("unknown_probe_type")
    if not 1 <= len(probe["name"]) <= 80:
        raise ValueError("invalid_probe")


def load_config(path: Path) -> dict[str, Any]:
    config = json.loads(path.read_text())
    probes = config.get("probes", [])
    if not 1 <= len(probes) <= 5:
        raise ValueError("one_to_five_probes_required")
    names = []
    for probe in probes:
        validate_probe(probe)
        names.append(probe["name"])
    if len(set(names)) != len(names):
        raise ValueError("duplicate_probe_names")
    username = config.get("bot_username", "")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,64}", username):
        raise ValueError("dedicated_bot_username_required")
    if not re.fullmatch(r"-100[0-9]{5,}", str(config.get("chat_id", ""))):
        raise ValueError("channel_or_supergroup_id_required")
    snapshot = config.get("snapshot")
    private = config.get("backup_private_chat_id")
    if private is not None and (
        not snapshot or not re.fullmatch(r"[1-9][0-9]{0,18}", str(private))
    ):
        raise ValueError("private_backup_recipient_requires_snapshot")
    if snapshot:
        ipaddress.ip_address(snapshot["host"])
        if not re.fullmatch(r"[a-z_][a-z0-9_-]*", snapshot["user"]):
            raise ValueError("invalid_reporter_user")
    return config


def telegram(
    token: str, method: str, payload: dict[str, Any]
) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("invalid_telegram_token")
    request = urllib.request.Request(
        "https://api.telegram.org/bot" + token + "/" + method,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        data = json.loads(response.read(65536))
    if data.get("ok") is not True:
        raise ValueError("telegram_request_not_accepted")
    return data["result"]


def bot_identity(token: str, expected_bot: str | None) -> dict[str, Any]:
    identity = telegram(token, "getMe", {})
    if identity.get("is_bot") is not True:
        raise ValueError("bot_identity_required")
    if (
        expected_bot
        and identity.get("username", "").lower() != expected_bot.lower()
    ):
        raise ValueError("unexpected_bot_identity")
    return identity


def validate_private(token: str, chat_id: str, expected_bot: str) -> None:
    bot_identity(token, expected_bot)
    chat = telegram(token, "getChat", {"chat_id": chat_id})
    if chat.get("type") != "private" or str(chat.get("id")) != chat_id:
        raise ValueError("unexpected_backup_recipient")


def validate_recipient(
    token: str, chat_id: str, expected_bot: str | None = None
) -> None:
    identity = bot_identity(token, expected_bot)
    chat = telegram(token, "getChat", {"chat_id": chat_id})
    if chat.get("type") not in ("channel", "supergroup"):
        raise ValueError("private_alert_channel_required")
    member = telegram(
        token, "getChatMember", {"chat_id": chat_id, "user_id": identity["id"]}
    )
    if member.get("status") not in ("administrator", "creator"):
        raise ValueError("bot_needs_publication_right")
    if (
        chat["type"] == "channel"
        and member.get("can_post_messages") is not True
    ):
        raise ValueError("bot_cannot_post_to_channel")


def collect(config: dict[str, Any], credentials: Path) -> list[Observation]:
    with ThreadPoolExecutor(max_workers=6) as pool:
        pages = [
            pool.submit(
                check_peer_heartbeat
                if probe.get("type") == "peer_heartbeat"
                else check_page,
                probe,
            )
            for probe in config["probes"]
        ]
        snapshot = (
            pool.submit(check_snapshot, config["snapshot"], credentials)
            if config.get("snapshot")
            else None
        )
        observations = [future.result() for future in pages]
        if snapshot is not None:
            observations.extend(snapshot.result())
    return observations


def deliver(
    state: dict[str, Any],
    observations: list[Observation],
    now: float,
    token: str,
    chat_id: str,
    username: str,
    *,
    private: bool = False,
) -> None:
    events = evaluate(state, observations, now)
    if not events:
        # A missing observation during a transient outage is not recovery.
        if set(state.get("retry_checks", ())) <= {o.name for o in observations}:
            state["retry_at"] = 0
            state.pop("retry_checks", None)
        return
    pending = set(state.get("retry_checks", ()))
    if now < state.get("retry_at", 0) and pending:
        events = [event for event in events if event.name not in pending]
    if not events:
        return
    try:
        if private:
            validate_private(token, chat_id, username)
        else:
            validate_recipient(token, chat_id, username)
        telegram(
            token,
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": format_message(events),
                "disable_web_page_preview": True,
            },
        )
    except Exception as error:
        state["retry_at"] = now + 300
        state["retry_checks"] = sorted(pending | {e.name for e in events})
        target = "private" if private else "channel"
        print(
            f"notification_failed:{target}:{type(error).__name__}", flush=True
        )
        return
    acknowledge(state, events, now)
    remaining = pending - {e.name for e in events}
    if remaining:
        state["retry_checks"] = sorted(remaining)
    else:
        state.pop("retry_checks", None)
        state["retry_at"] = 0


def dispatch(
    config: dict[str, Any],
    token: str,
    state: dict[str, Any],
    state_path: Path,
    observations: list[Observation],
    now: float,
) -> None:
    username = config["bot_username"]
    deliver(state, observations, now, token, str(config["chat_id"]), username)
    state["last_cycle"] = now
    # Persist the channel acknowledgement before attempting the optional DM.
    atomic_json(state_path, state)
    recipient = config.get("backup_private_chat_id")
    if recipient is None:
        return
    target = hashlib.sha256(str(recipient).encode()).hexdigest()
    if state.get("private", {}).get("target") != target:
        state["private"] = {"target": target, "checks": {}}
    private_items = [
        Observation(item.name, item.private_ok, item.detail)
        for item in observations
        if item.private_ok is not None
    ]
    deliver(
        state["private"],
        private_items,
        now,
        token,
        str(recipient),
        username,
        private=True,
    )
    atomic_json(state_path, state)


def run(config: dict[str, Any], credentials: Path, state_path: Path) -> None:
    token = (credentials / "telegram_token").read_text().strip()
    state = load_state(state_path)
    checked_at = float("-inf")
    while True:
        start = time.monotonic()
        observations = collect(config, credentials)
        now = time.time()
        if now - checked_at >= 300:
            # One inaccessible destination must not stop the other one.
            try:
                validate_recipient(
                    token, str(config["chat_id"]), config["bot_username"]
                )
            except Exception:
                print("recipient_validation_failed:channel", flush=True)
            if config.get("backup_private_chat_id") is not None:
                try:
                    validate_private(
                        token,
                        str(config["backup_private_chat_id"]),
                        config["bot_username"],
                    )
                except Exception:
                    print("recipient_validation_failed:private", flush=True)
            checked_at = now
        dispatch(config, token, state, state_path, observations, now)
        print(
            json.dumps(
                {
                    "checks": len(observations),
                    "failed": sum(not item.ok for item in observations),
                }
            ),
            flush=True,
        )
        time.sleep(max(1, 30 - (time.monotonic() - start)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only probes; no Telegram calls",
    )
    parser.add_argument(
        "--configure-token",
        action="store_true",
        help="Root-only interactive token input; no messages",
    )
    args = parser.parse_args()
    config = load_config(args.config)
    if args.configure_token:
        if os.geteuid() != 0:
            raise ValueError("root_required_for_credential_setup")
        token = getpass.getpass(
            "Токен отдельного бота оповещений (ввод скрыт): "
        ).strip()
        validate_recipient(
            token, str(config["chat_id"]), config["bot_username"]
        )
        if config.get("backup_private_chat_id") is not None:
            validate_private(
                token,
                str(config["backup_private_chat_id"]),
                config["bot_username"],
            )
        destination = args.config.parent / "telegram-token"
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(token)
        print(
            "Токен проверен и сохранён с правами 0600. "
            "Сообщения не отправлялись."
        )
        return
    credentials = Path(
        os.environ.get(
            "CREDENTIALS_DIRECTORY",
            "/run/credentials/umc-external-monitor.service",
        )
    )
    if args.check:
        print(
            json.dumps(
                [
                    {"name": item.name, "ok": item.ok, "detail": item.detail}
                    for item in collect(config, credentials)
                ],
                ensure_ascii=False,
            )
        )
        return
    run(
        config,
        credentials,
        Path(os.environ.get("STATE_DIRECTORY", "/var/lib/umc-external-monitor"))
        / "state.json",
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("monitor_stopped:" + type(error).__name__, flush=True)
        raise SystemExit(1) from None
