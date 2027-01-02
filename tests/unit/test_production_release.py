"""Protect operational settings and peers during a CI image rollout."""

import copy
import fcntl
import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def release_module():
    source = (
        Path(__file__).resolve().parents[2] / "scripts/production_release.py"
    )
    return runpy.run_path(str(source))


@pytest.fixture
def live_restore_module():
    source = (
        Path(__file__).resolve().parents[2]
        / "scripts/configure_live_restore.py"
    )
    return runpy.run_path(str(source))


def test_interpolation_preserves_passwords_and_shell_variables(release_module):
    escape = release_module["escape_interpolation"]
    settings = {
        "environment": {"TOKEN": "a$b${HOME}$$"},
        "command": ["sh", "-c", "echo $READY"],
        "replicas": 2,
    }
    original = copy.deepcopy(settings)
    encoded = escape(settings)
    assert encoded["environment"]["TOKEN"] == "a$$b$${HOME}$$$$"
    assert encoded["command"][2] == "echo $$READY"
    assert encoded["replicas"] == 2
    assert settings == original


def test_compose_serialized_settings_preserve_literal_dollars(
    release_module,
):
    decoded = release_module["unescape_interpolation"](
        {
            "entrypoint": None,
            "command": ["sh", "-c", "echo $$READY $$$$"],
            "environment": {"TOKEN": "literal$$$$value"},
            "healthcheck": {"test": ["CMD-SHELL", "test $$READY"]},
        }
    )
    assert decoded["entrypoint"] is None
    assert decoded["command"] == ["sh", "-c", "echo $READY $$"]
    assert decoded["healthcheck"]["test"] == ["CMD-SHELL", "test $READY"]
    assert decoded["environment"]["TOKEN"] == "literal$$value"


def test_only_service_defaults_are_removed_during_normalization(release_module):
    model = {
        "services": {
            "app": {
                "entrypoint": None,
                "environment": {"command": None},
            }
        }
    }
    result = release_module["normalized_services"](model)
    assert "entrypoint" not in result["app"]
    assert result["app"]["environment"] == {"command": None}


def test_private_configuration_is_exclusive_and_owner_only(
    release_module, tmp_path
):
    target = tmp_path / "compose.json"
    release_module["private_json"](
        target, {"environment": {"TOKEN": "private"}}
    )
    assert target.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        release_module["private_json"](target, {})


def test_existing_read_only_lock_preserves_inode_and_coordinates_users(
    release_module, tmp_path
):
    path = tmp_path / "deployment.lock"
    path.write_text("")
    path.chmod(0o444)
    original = path.stat().st_ino
    with release_module["open_lock"](path) as first:
        fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (
            release_module["open_lock"](path) as second,
            pytest.raises(BlockingIOError),
        ):
            fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert path.stat().st_ino == original
    assert path.stat().st_mode & 0o777 == 0o444


def test_archive_verification_detects_tampering(release_module, tmp_path):
    archive = tmp_path / "image.tar.gz"
    archive.write_bytes(b"verified CI artifact")
    manifest = {
        "revision": "a" * 40,
        "image_id": "sha256:" + "b" * 64,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    verify = release_module["verify_archive"]
    assert verify(tmp_path) == manifest
    archive.write_bytes(b"changed artifact")
    with pytest.raises(ValueError, match="checksum"):
        verify(tmp_path)


@pytest.mark.parametrize(
    "field,value", [("revision", "main"), ("image_id", "latest")]
)
def test_archive_requires_immutable_identifiers(
    release_module, tmp_path, field, value
):
    manifest = {"revision": "a" * 40, "image_id": "sha256:" + "b" * 64}
    manifest[field] = value
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Invalid"):
        release_module["verify_archive"](tmp_path)


def test_source_archive_checksum_is_verified(release_module, tmp_path):
    image = tmp_path / "image.tar.gz"
    source = tmp_path / "source.tar.gz"
    image.write_bytes(b"image")
    source.write_bytes(b"source")
    manifest = {
        "revision": "a" * 40,
        "image_id": "sha256:" + "b" * 64,
        "archive_sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
        "source_archive_sha256": hashlib.sha256(
            source.read_bytes()
        ).hexdigest(),
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert release_module["verify_archive"](tmp_path) == manifest
    source.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="source checksum"):
        release_module["verify_archive"](tmp_path)


@pytest.fixture
def exported_ci_image(tmp_path, release_module, monkeypatch):
    config = b'{"architecture":"amd64","os":"linux"}'
    config_id = "sha256:" + hashlib.sha256(config).hexdigest()
    descriptor = json.dumps({"config": {"digest": config_id}}).encode()
    manifest_id = "sha256:" + hashlib.sha256(descriptor).hexdigest()
    entries = {
        "index.json": json.dumps(
            {"manifests": [{"digest": manifest_id}]}
        ).encode(),
        "blobs/sha256/" + manifest_id.split(":")[1]: descriptor,
        "blobs/sha256/" + config_id.split(":")[1]: config,
    }

    def write_archive():
        with tarfile.open(tmp_path / "image.tar.gz", "w:gz") as archive:
            for name, payload in entries.items():
                item = tarfile.TarInfo(name)
                item.size = len(payload)
                archive.addfile(item, io.BytesIO(payload))

    write_archive()
    manifest = {
        "revision": "a" * 40,
        "image_id": config_id,
        "registry_reference": "ghcr.io/darbulat/ugc/app:" + "a" * 40,
    }
    image = {
        "Id": manifest_id,
        "Config": {"Labels": {"org.opencontainers.image.revision": "a" * 40}},
    }
    load = release_module["loaded_ci_image"]
    monkeypatch.setitem(load.__globals__, "inspect", lambda *a: image)
    return load, tmp_path, manifest, image, entries, write_archive


def test_containerd_manifest_id_is_bound_to_ci_config_digest(exported_ci_image):
    load, directory, manifest, image, _, _ = exported_ci_image
    assert image["Id"] != manifest["image_id"]
    assert load(directory, manifest) == image


def test_classic_image_store_keeps_config_id(exported_ci_image):
    load, directory, manifest, image, _, _ = exported_ci_image
    image["Id"] = manifest["image_id"]
    (directory / "image.tar.gz").unlink()
    assert load(directory, manifest) == image


def test_exported_image_with_different_ci_config_is_rejected(exported_ci_image):
    load, directory, manifest, _, _, _ = exported_ci_image
    manifest["image_id"] = "sha256:" + "f" * 64
    with pytest.raises(RuntimeError, match="identity mismatch"):
        load(directory, manifest)


@pytest.mark.parametrize("part", ["manifest", "config"])
def test_exported_image_rejects_corrupt_blobs(exported_ci_image, part):
    load, directory, manifest, image, entries, write = exported_ci_image
    digest = image["Id"] if part == "manifest" else manifest["image_id"]
    entries["blobs/sha256/" + digest.split(":")[1]] += b" "
    write()
    with pytest.raises(ValueError, match="checksum mismatch"):
        load(directory, manifest)


def test_matching_export_still_requires_expected_revision(exported_ci_image):
    load, directory, manifest, image, _, _ = exported_ci_image
    image["Config"]["Labels"] = {}
    with pytest.raises(RuntimeError, match="revision mismatch"):
        load(directory, manifest)


def test_release_cannot_lookup_an_unrelated_tag(exported_ci_image):
    load, directory, manifest, _, _, _ = exported_ci_image
    manifest["registry_reference"] = "untrusted:latest"
    with pytest.raises(ValueError, match="reference"):
        load(directory, manifest)


@pytest.mark.parametrize("service", ["app", "app_2"])
def test_webhook_check_allows_cold_import_and_bounds_its_child(
    release_module, monkeypatch, service
):
    probe = release_module["webhook_on_peer"]

    def cold_exec(command, **kwargs):
        # Production needs 25 seconds to import, before the 12-second API
        # deadline starts. Model that work without slowing every CI run.
        if kwargs["timeout"] < 40:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        assert command[3] == f"ugc-{service}-1"
        assert kwargs["timeout"] <= 120
        program = kwargs["input"]
        assert program.index("signal.alarm(75)") < program.index("from aiogram")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", cold_exec)
    probe(service)


def test_snapshot_validation_precedes_writing_secrets(
    release_module, tmp_path, monkeypatch
):
    write = release_module["write_snapshot"]
    monkeypatch.setitem(
        write.__globals__, "checked", lambda *a, **kw: '{"services":{}}'
    )
    with pytest.raises(RuntimeError, match="round-trip"):
        write(
            tmp_path / "compose.json",
            {"services": {"app": {"image": "sha256:old"}}},
        )
    assert list(tmp_path.iterdir()) == []


def test_live_restore_preserves_existing_settings_and_reloads(
    live_restore_module, tmp_path, monkeypatch
):
    configure = live_restore_module["configure"]
    path = tmp_path / "daemon.json"
    settings = {
        "log-driver": "local",
        "features": {"containerd-snapshotter": True},
    }
    path.write_text(json.dumps(settings))
    validated = []

    def validate(command, **kwargs):
        pending = Path(command[-1])
        validated.append(json.loads(pending.read_text()))
        return SimpleNamespace(returncode=0)

    signals = []
    monkeypatch.setattr(configure.__globals__["subprocess"], "run", validate)
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append((pid, sig)))
    assert configure(path, Path("dockerd"), 1234) is True
    assert validated == [settings | {"live-restore": True}]
    assert json.loads(path.read_text()) == validated[0]
    assert len(signals) == 1 and signals[0][0] == 1234
    assert path.stat().st_mode & 0o777 == 0o600
    backup = path.with_name("daemon.json.before-live-restore")
    assert json.loads(backup.read_text()) == settings
    assert set(tmp_path.iterdir()) == {path, backup}


def test_live_restore_validation_failure_preserves_file(
    live_restore_module, tmp_path, monkeypatch
):
    configure = live_restore_module["configure"]
    path = tmp_path / "daemon.json"
    previous = b'{"log-driver":"local"}\n'
    path.write_bytes(previous)
    monkeypatch.setattr(
        configure.__globals__["subprocess"],
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1),
    )
    with pytest.raises(RuntimeError, match="validation"):
        configure(path, Path("dockerd"), 1234)
    assert path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("exists", [False, True])
def test_live_restore_restores_file_if_signal_fails(
    live_restore_module, tmp_path, monkeypatch, exists
):
    configure = live_restore_module["configure"]
    path = tmp_path / "daemon.json"
    previous = b'{"log-driver":"local"}\n'
    if exists:
        path.write_bytes(previous)
    monkeypatch.setattr(
        configure.__globals__["subprocess"],
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0),
    )

    def denied(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "kill", denied)
    with pytest.raises(PermissionError):
        configure(path, Path("dockerd"), 1234)
    assert path.exists() == exists
    if exists:
        assert path.read_bytes() == previous


def test_live_restore_refuses_concurrent_changes(
    live_restore_module, tmp_path, monkeypatch
):
    configure = live_restore_module["configure"]
    path = tmp_path / "daemon.json"
    path.write_text("{}")

    def validate(*args, **kwargs):
        path.write_text('{"log-driver":"local"}')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(configure.__globals__["subprocess"], "run", validate)
    with pytest.raises(RuntimeError, match="changed"):
        configure(path, Path("dockerd"), 1234)
    assert json.loads(path.read_text()) == {"log-driver": "local"}


def test_live_restore_reloads_existing_configuration(
    live_restore_module, tmp_path, monkeypatch
):
    path = tmp_path / "daemon.json"
    path.write_text('{"live-restore":true}')
    configure = live_restore_module["configure"]
    signals = []
    monkeypatch.setattr(
        configure.__globals__["subprocess"],
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(os, "kill", lambda *args: signals.append(args))
    assert configure(path, Path("dockerd"), 1234) is False
    assert len(signals) == 1
    assert path.read_text() == '{"live-restore":true}'


@pytest.mark.parametrize("as_list", [False, True])
def test_old_rollout_placeholders_preserve_live_values(
    release_module, tmp_path, as_list
):
    source = tmp_path / "old-compose.json"
    placeholder = "${UGC_ROLLOUT_SECRET_17:?required}"
    source.write_text(placeholder)
    values = {"PRIVATE_KEY": placeholder, "INTERVAL": 24, "OPTIONAL": None}
    if as_list:
        values = ["PRIVATE_KEY=" + placeholder, "OPTIONAL"]
    model = {"services": {"app": {"environment": values}}}
    result = release_module["rollout_environment"](
        model, "app", [source], {"PRIVATE_KEY": "literal$private"}
    )
    assert result["UGC_ROLLOUT_SECRET_17"] == "literal$private"


def test_old_rollout_unresolved_placeholder_blocks_release(
    release_module, tmp_path
):
    source = tmp_path / "old-compose.json"
    source.write_text("${UGC_ROLLOUT_MISSING:?required}")
    model = {"services": {"app": {"environment": {}}}}
    with pytest.raises(RuntimeError, match="Unresolved"):
        release_module["rollout_environment"](model, "app", [source], {})


@pytest.fixture
def network_snapshots(release_module, tmp_path, monkeypatch):
    snapshot = release_module["live_snapshot"]
    models, containers, inspected = {}, [], []
    identities = {"ugc_default": "network-1", "other_default": "network-2"}
    for service, definition in (
        ("app", {"name": "ugc_default", "driver": "bridge", "ipam": {}}),
        ("worker", {"name": "ugc_default", "external": True, "ipam": {}}),
    ):
        source = tmp_path / (service + ".json")
        source.write_text("{}")
        models[str(source)] = {
            "services": {
                service: {
                    "image": "unchanged-" + service,
                    "networks": {"default": {"aliases": [service + "-alias"]}},
                }
            },
            "networks": {"default": definition},
        }
        containers.append(
            {
                "Config": {
                    "Env": [],
                    "Labels": {
                        "com.docker.compose.service": service,
                        "com.docker.compose.project.config_files": str(source),
                    },
                },
                "NetworkSettings": {
                    "Networks": {"ugc_default": {"NetworkID": "network-1"}}
                },
            }
        )

    def inspect_network(name, kind):
        assert kind == "network"
        inspected.append(name)
        return {"Name": name, "Id": identities[name]}

    monkeypatch.setitem(snapshot.__globals__, "inspect", inspect_network)
    monkeypatch.setitem(
        snapshot.__globals__,
        "checked",
        lambda command, **kwargs: json.dumps(
            models[command[command.index("-f") + 1]]
        ),
    )
    monkeypatch.setitem(
        snapshot.__globals__, "pin_runtime", lambda settings, _: settings
    )
    return snapshot, containers, models, inspected


def test_mixed_network_descriptions_pin_the_same_existing_identity(
    network_snapshots,
):
    snapshot, containers, models, inspected = network_snapshots
    original = copy.deepcopy(models)
    result = snapshot(containers)
    assert result["networks"] == {
        "default": {"name": "ugc_default", "external": True}
    }
    assert result["services"]["worker"]["networks"]["default"]["aliases"] == [
        "worker-alias"
    ]
    assert inspected == ["ugc_default"]
    assert models == original


def test_unused_network_definitions_do_not_block_or_create_resources(
    network_snapshots,
):
    snapshot, containers, models, inspected = network_snapshots
    for index, model in enumerate(models.values()):
        model["networks"]["unused"] = {"name": f"missing-{index}"}
    assert set(snapshot(containers)["networks"]) == {"default"}
    assert inspected == ["ugc_default"]


@pytest.mark.parametrize(
    "failure", ["wrong_id", "missing", "extra", "different"]
)
def test_genuine_network_identity_conflicts_still_block_release(
    network_snapshots, failure
):
    snapshot, containers, models, _ = network_snapshots
    attached = containers[1]["NetworkSettings"]["Networks"]
    worker = list(models.values())[1]
    if failure == "wrong_id":
        attached["ugc_default"]["NetworkID"] = "recreated-network"
    elif failure == "missing":
        attached.clear()
    elif failure == "extra":
        attached["unexpected"] = {"NetworkID": "extra-network"}
    else:
        worker["networks"]["default"]["name"] = "other_default"
        attached.clear()
        attached["other_default"] = {"NetworkID": "network-2"}
    with pytest.raises(RuntimeError, match="[Nn]etwork"):
        snapshot(containers)


def test_other_shared_resource_conflicts_are_not_normalized(network_snapshots):
    snapshot, containers, models, _ = network_snapshots
    for index, model in enumerate(models.values()):
        model["volumes"] = {"data": {"name": f"different-{index}"}}
    with pytest.raises(RuntimeError, match="Conflicting volumes"):
        snapshot(containers)


def test_duplicate_service_identity_is_rejected(network_snapshots):
    snapshot, containers, _, _ = network_snapshots
    with pytest.raises(RuntimeError, match="Ambiguous live service"):
        snapshot([containers[0], containers[0]])


@pytest.mark.parametrize("mode", ["host", "none"])
def test_network_mode_does_not_import_unused_bridge_definitions(
    network_snapshots, mode
):
    snapshot, containers, models, inspected = network_snapshots
    model = next(iter(models.values()))
    settings = model["services"]["app"]
    settings.pop("networks")
    settings["network_mode"] = mode
    result = snapshot([containers[0]])
    assert result["services"]["app"]["network_mode"] == mode
    assert not result.get("networks")
    assert inspected == []


def test_snapshot_environment_loads_only_host_reconstruction_parameters(
    release_module, tmp_path, monkeypatch
):
    source = tmp_path / "snapshot-environment.json"
    source.write_text(
        json.dumps({"META_TOKEN_MONITOR_IMAGE": "verified:image"})
    )
    source.chmod(0o600)
    load = release_module["load_snapshot_environment"]
    monkeypatch.setitem(load.__globals__, "SNAPSHOT_ENVIRONMENT", source)
    monkeypatch.setenv("META_TOKEN_MONITOR_IMAGE", "old")
    monkeypatch.delenv("META_TOKEN_MONITOR_IMAGE")
    monkeypatch.setenv("BOT_TOKEN", "unchanged")
    load()
    assert os.environ["META_TOKEN_MONITOR_IMAGE"] == "verified:image"
    assert os.environ["BOT_TOKEN"] == "unchanged"
    monkeypatch.delenv("META_TOKEN_MONITOR_IMAGE")
    load(source)
    assert os.environ["META_TOKEN_MONITOR_IMAGE"] == "verified:image"


@pytest.mark.parametrize(
    "values", [{"BOT_TOKEN": "private"}, [], {"META_TOKEN_MONITOR_UID": 1000}]
)
def test_invalid_reconstruction_parameters_are_rejected_without_values(
    release_module, tmp_path, values
):
    source = tmp_path / "snapshot-environment.json"
    source.write_text(json.dumps(values))
    source.chmod(0o600)
    with pytest.raises(
        ValueError, match="Unexpected snapshot environment"
    ) as exc:
        release_module["load_snapshot_environment"](source)
    assert "private" not in str(exc.value)


def test_snapshot_environment_requires_private_permissions(
    release_module, tmp_path
):
    source = tmp_path / "snapshot-environment.json"
    source.write_text("{}")
    source.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        release_module["load_snapshot_environment"](source)


def test_default_snapshot_parameters_are_optional_but_explicit_path_is_required(
    release_module, tmp_path, monkeypatch
):
    load = release_module["load_snapshot_environment"]
    source = tmp_path / "missing.json"
    monkeypatch.setitem(load.__globals__, "SNAPSHOT_ENVIRONMENT", source)
    load()
    with pytest.raises(FileNotFoundError):
        load(source)


def test_malformed_snapshot_parameters_do_not_expose_contents(
    release_module, tmp_path
):
    source = tmp_path / "snapshot-environment.json"
    source.write_text('{"META_TOKEN_MONITOR_IMAGE":"private"')
    source.chmod(0o600)
    with pytest.raises(ValueError, match="Could not read") as exc:
        release_module["load_snapshot_environment"](source)
    assert "private" not in str(exc.value)


def test_check_only_validates_and_removes_its_private_snapshot(
    release_module, tmp_path, monkeypatch
):
    check = release_module["check_release"]
    globals_ = check.__globals__
    snapshot = {"services": {"app": {"image": "unchanged"}}}
    commands, files, readiness = [], [], []
    monkeypatch.setitem(globals_, "verify_archive", lambda _: {})
    monkeypatch.setitem(globals_, "live_containers", lambda: [])
    monkeypatch.setitem(globals_, "live_snapshot", lambda _: snapshot)
    monkeypatch.setitem(
        globals_, "wait_ready", lambda *args: readiness.append(args)
    )

    def checked(command, **kwargs):
        commands.append(command)
        return json.dumps(snapshot)

    write = globals_["write_snapshot"]

    def record_write(path, settings):
        write(path, settings)
        files.append(path)
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700

    monkeypatch.setitem(globals_, "checked", checked)
    monkeypatch.setitem(globals_, "write_snapshot", record_write)
    check(tmp_path, ["app"])
    assert readiness == [("app", "unchanged")]
    assert len(commands) == 1 and "config" in commands[0]
    assert files and not files[0].parent.exists()


def test_check_only_cli_loads_parameters_without_running_release(
    release_module, tmp_path, monkeypatch
):
    main = release_module["main"]
    calls = []
    source = tmp_path / "parameters.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "production_release.py",
            str(tmp_path),
            "app",
            "--check-only",
            "--snapshot-environment",
            str(source),
        ],
    )
    monkeypatch.setitem(
        main.__globals__,
        "load_snapshot_environment",
        lambda path: calls.append(("parameters", path)),
    )
    monkeypatch.setitem(
        main.__globals__,
        "check_release",
        lambda directory, services: calls.append(
            ("check", directory, services)
        ),
    )
    monkeypatch.setitem(
        main.__globals__, "open_lock", lambda _: (tmp_path / "lock").open("w+")
    )
    monkeypatch.setattr(os, "umask", lambda _: 0)

    def unexpected_release(*args):
        raise AssertionError("Check-only must not release")

    monkeypatch.setitem(main.__globals__, "release", unexpected_release)
    main()
    assert calls == [
        ("parameters", source),
        ("check", tmp_path.resolve(), ["app"]),
    ]


def test_runtime_signature_detects_same_name_network_replacement(
    release_module,
):
    first = fake_container("app")
    first["NetworkSettings"]["Networks"]["ugc_default"]["NetworkID"] = (
        "network-1"
    )
    second = copy.deepcopy(first)
    second["NetworkSettings"]["Networks"]["ugc_default"]["NetworkID"] = (
        "network-2"
    )
    assert release_module["runtime_signature"](first) != release_module[
        "runtime_signature"
    ](second)


def test_readiness_uses_the_same_project_as_snapshot_discovery(
    release_module, monkeypatch
):
    wait = release_module["wait_ready"]
    monkeypatch.setitem(wait.__globals__, "PROJECT", "isolated-fixture")

    def inspect_container(name):
        assert name == "isolated-fixture-app-1"
        return {
            "Image": "verified",
            "State": {"Status": "running", "Health": {"Status": "healthy"}},
        }

    monkeypatch.setitem(wait.__globals__, "inspect", inspect_container)
    wait("app", "verified")


@pytest.fixture
def probes(release_module, monkeypatch):
    """Run the actual retry loop without waiting or making network calls."""
    state = SimpleNamespace(now=0.0, calls=[], replies=[], default=b"200")

    def advance(seconds):
        state.now += seconds

    def curl(command, *, timeout, stdout, stderr):
        assert command[:2] == ["curl", "--disable"]
        assert stdout == subprocess.PIPE and stderr == subprocess.DEVNULL
        path = "/" + command[-1].split("/", 3)[-1]
        state.calls.append((path, state.now, timeout))
        reply = state.replies.pop(0) if state.replies else state.default
        if reply is None:
            advance(timeout)
            raise subprocess.TimeoutExpired(command, timeout, b"private")
        code = 0
        if isinstance(reply, tuple):
            code, reply = reply
        return subprocess.CompletedProcess(command, code, reply, b"private")

    monkeypatch.setitem(
        release_module["public_smoke"].__globals__,
        "time",
        SimpleNamespace(monotonic=lambda: state.now, sleep=advance),
    )
    monkeypatch.setattr(subprocess, "run", curl)
    return state


def test_preflight_still_checks_once_and_fails_fast(release_module, probes):
    smoke = release_module["public_smoke"]
    smoke()
    assert [c[0] for c in probes.calls] == ["/miniapp/app.html", "/admin/login"]
    probes.replies = [b"200", b"502"]
    with pytest.raises(RuntimeError, match="/admin/login"):
        smoke()
    assert len(probes.calls) == 4 and probes.now == 0


@pytest.mark.parametrize("failure", [b"502", (56, b"200"), (7, b"private")])
def test_reload_needs_two_complete_consecutive_passes(
    release_module, probes, failure, capsys
):
    probes.replies = [b"200", b"200", b"200", failure]
    release_module["public_smoke"](after_reload=True)
    assert [c[0] for c in probes.calls] == [
        "/miniapp/app.html",
        "/admin/login",
    ] * 4
    assert probes.now == 6
    output = capsys.readouterr().out
    assert "private" not in output
    assert "HTTPS probe 2 /admin/login" in output
    assert "elapsed=" in output
    if isinstance(failure, tuple):
        assert f"curl={failure[0]}" in output
    else:
        assert "http=502" in output


def test_slow_probes_share_one_deadline(release_module, probes, capsys):
    probes.replies = [None, b"200", None]
    with pytest.raises(RuntimeError, match="30 seconds"):
        release_module["public_smoke"](after_reload=True)
    assert probes.now == 30
    assert probes.calls[-1] == ("/admin/login", 17, 13)
    output = capsys.readouterr().out
    assert "process-timeout http=000 elapsed=13.000s" in output
    assert "private" not in output


def test_late_second_success_cannot_extend_deadline(
    release_module, probes, monkeypatch
):
    smoke = release_module["public_smoke"]

    def delayed_probe(path, timeout, attempt):
        if attempt == 2 and path == "/admin/login":
            probes.now = 30.1
        return True

    monkeypatch.setitem(smoke.__globals__, "_public_probe", delayed_probe)
    with pytest.raises(RuntimeError, match="30 seconds"):
        smoke(after_reload=True)


def fake_container(service, image="old"):
    return {
        "Id": "container-" + service,
        "Image": image,
        "Config": {"Env": ["SECRET=unchanged"]},
        "HostConfig": {},
        "Mounts": [],
        "NetworkSettings": {"Networks": {"ugc_default": {}}},
    }


@pytest.mark.parametrize("recovery", ["transient", "rollback", "unavailable"])
def test_admin_rollout_and_rollback_verify_https(
    release_module, probes, tmp_path, monkeypatch, recovery
):
    deploy = release_module["deploy_services"]
    current = fake_container("admin")
    previous = {
        "admin": {
            "image_id": "old",
            "container_id": current["Id"],
            "signature": release_module["runtime_signature"](current),
        }
    }
    events = []

    def compose(command, **kwargs):
        assert command[-1] == "admin"
        rollback = str(tmp_path / "previous-compose.json") in command
        current["Image"] = "old" if rollback else "new"
        events.append(current["Image"])
        if rollback and recovery == "rollback":
            probes.default = b"200"
            probes.replies = [(52, b"000")]

    def ready(service, image):
        assert service == "admin" and current["Image"] == image
        events.append("ready")

    scope = deploy.__globals__
    monkeypatch.setitem(scope, "inspect", lambda name: current)
    monkeypatch.setitem(scope, "checked", compose)
    monkeypatch.setitem(scope, "wait_ready", ready)
    monkeypatch.setitem(scope, "reload_nginx", lambda: events.append("reload"))
    if recovery == "transient":
        probes.replies = [(52, b"000")]
        deploy(tmp_path, ["admin"], previous, "new")
        assert events == ["new", "ready", "reload"]
        assert probes.now == 4 and len(probes.calls) == 5
        return

    probes.default = b"502"
    expected = "30 seconds" if recovery == "rollback" else "Rollback.*HTTPS"
    with pytest.raises(RuntimeError, match=expected):
        deploy(tmp_path, ["admin"], previous, "new")
    assert events == ["new", "ready", "reload", "old", "ready", "reload"]
    assert current["Image"] == "old"
    assert probes.now == (34 if recovery == "rollback" else 60)


def test_failed_https_does_not_hide_failed_container_restore(
    release_module, probes, tmp_path, monkeypatch
):
    rollback = release_module["rollback_services"]

    def unavailable(*args):
        raise RuntimeError("Not ready")

    scope = rollback.__globals__
    monkeypatch.setitem(scope, "checked", lambda *args, **kwargs: None)
    monkeypatch.setitem(scope, "wait_ready", unavailable)
    monkeypatch.setitem(scope, "reload_nginx", lambda: None)
    probes.default = b"503"
    with pytest.raises(RuntimeError, match="Rollback.*admin, HTTPS"):
        rollback(tmp_path, ["admin"], {"admin": {"image_id": "old"}})
    assert probes.now == 30


def test_partial_rollout_failure_restores_every_attempted_service(
    release_module, tmp_path, monkeypatch
):
    deploy = release_module["deploy_services"]
    state = {name: fake_container(name) for name in ("app", "app_2")}
    signature = release_module["runtime_signature"]
    previous = {
        service: {
            "image_id": item["Image"],
            "container_id": item["Id"],
            "signature": signature(item),
        }
        for service, item in state.items()
    }
    commands = []

    def checked(command, **kwargs):
        service = command[-1]
        commands.append(service)
        old = "previous-compose.json" in " ".join(command)
        state[service] = fake_container(service, "old" if old else "new")

    def wait_ready(service, image_id, **kwargs):
        if service == "app_2" and image_id == "new":
            raise RuntimeError("New replica unavailable")

    globals_ = deploy.__globals__
    monkeypatch.setitem(globals_, "inspect", lambda name: state[name[4:-2]])
    monkeypatch.setitem(globals_, "checked", checked)
    monkeypatch.setitem(globals_, "wait_ready", wait_ready)
    monkeypatch.setitem(globals_, "webhook_on_peer", lambda service: None)
    monkeypatch.setitem(globals_, "reload_nginx", lambda: None)
    monkeypatch.setitem(globals_, "public_smoke", lambda **kwargs: None)
    with pytest.raises(RuntimeError, match="New replica"):
        deploy(tmp_path, ["app", "app_2"], previous, "new")
    assert commands == ["app", "app_2", "app_2", "app"]
    assert all(item["Image"] == "old" for item in state.values())


def test_unhealthy_peer_prevents_container_replacement(
    release_module, tmp_path, monkeypatch
):
    deploy = release_module["deploy_services"]
    globals_ = deploy.__globals__
    current = fake_container("app")
    monkeypatch.setitem(globals_, "inspect", lambda name: current)
    operations = []
    monkeypatch.setitem(
        globals_, "checked", lambda *a, **kw: operations.append(a)
    )

    def unhealthy(*args):
        raise RuntimeError("Peer unavailable")

    monkeypatch.setitem(globals_, "wait_ready", unhealthy)
    with pytest.raises(RuntimeError, match="Peer unavailable"):
        deploy(
            tmp_path, ["app"], {"app": {"container_id": current["Id"]}}, "new"
        )
    assert operations == []
