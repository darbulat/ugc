"""Exercise retention with synthetic releases and a fake Docker inventory."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import production_release as release
from scripts import release_cleanup as cleanup


def digest(number):
    return f"sha256:{number:064x}"


def save(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def snapshot(root, number, worker=9):
    rev = f"{number:040x}"
    image = digest(number)
    folder = root / rev / "attempt-test"
    folder.mkdir(parents=True, mode=0o700)
    save(folder / "verified.json", {"revision": rev, "verified_at": number})
    save(
        folder / "compose.json",
        {
            "services": {
                "app": {"image": image},
                "scheduler": {"image": digest(worker)},
            }
        },
    )
    save(
        folder / "manifest.json",
        {
            "revision": rev,
            "services": ["app"],
            "registry_reference": cleanup.REPOSITORY + rev,
            "image_id": image,
            "source_archive_sha256": hashlib.sha256(b"source").hexdigest(),
        },
    )
    (folder / "source.tar.gz").write_bytes(b"source")
    return folder


def container(name, image):
    return {
        "Id": name,
        "Image": image,
        "Config": {
            "Image": image,
            "Labels": {
                "com.docker.compose.project": "ugc",
                "com.docker.compose.service": name,
                "com.docker.compose.project.config_files": "/outside",
            },
        },
        "State": {"Running": True, "Status": "running"},
    }


@pytest.fixture
def history(tmp_path, monkeypatch):
    root = tmp_path / "releases"
    dirs = {n: snapshot(root, n) for n in range(1, 5)}
    anchor = dirs[4]
    save(
        anchor / "previous-compose.json",
        {"services": {"app": {"image": digest(3)}}},
    )
    (root / "current").symlink_to(anchor)
    monkeypatch.setattr(release, "RELEASE_ROOT", root)
    monkeypatch.setattr(cleanup.staging, "RELEASES", root)
    monkeypatch.setattr(cleanup.staging, "DELIVERY", tmp_path / "delivery")
    monkeypatch.setattr(cleanup.staging, "STAGING", tmp_path / "old")
    local = {digest(i) for i in [1, 2, 3, 4, 9]}
    containers = [
        container("app", digest(4)),
        container("scheduler", digest(9)),
    ]
    rev = dirs[1].parent.name
    tag = cleanup.REPOSITORY + rev
    info = {
        "Id": digest(1),
        "RepoTags": [tag],
        "Config": {"Labels": {"org.opencontainers.image.revision": rev}},
    }
    mutations = []

    def checked(cmd):
        if cmd[1:3] == ["image", "ls"]:
            if "--format" in cmd:
                return digest(1) + " " + tag
            return " ".join(local)
        if cmd[1] == "inspect":
            return json.dumps(containers)
        if cmd[1] == "ps":
            if "--filter" in cmd:
                return ""
            return " ".join(c["Id"] for c in containers)
        if cmd[1:3] == ["image", "rm"]:
            mutations.append(cmd)
            local.remove(cmd[-1])
            return ""
        raise AssertionError(cmd[:3])

    monkeypatch.setattr(release, "checked", checked)
    monkeypatch.setattr(release, "inspect", lambda name, kind: info)
    return SimpleNamespace(**locals())


def test_independent_history_repeats_and_missing_local_images():
    snapshots = [
        (10, None, dict(app="current", job="live")),
        (9, None, dict(app="a", job="live")),
        (8, None, dict(app="a", job="x")),
        (7, None, dict(app="b", job="x")),
        (6, None, dict(app="c", job="y")),
        (5, None, dict(app="d", job="z")),
        (0, None, dict(legacy="old")),
    ]
    assert cleanup.protect_history(
        snapshots, snapshots[0][2], {"a", "c", "d", "x", "y", "z"}
    ) == {"current", "live", "a", "b", "c", "x", "y", "old"}


def test_plan_and_opt_in_apply_do_not_prune(history, capsys):
    env = history
    cleanup.run_locked(env.anchor)
    assert env.mutations == []
    assert env.rev in capsys.readouterr().out
    cleanup.run_locked(env.anchor, apply=True)
    assert env.mutations == [["docker", "image", "rm", "--no-prune", digest(1)]]
    assert env.local == {digest(i) for i in (2, 3, 4, 9)}
    assert (env.dirs[1] / "source.tar.gz").is_file()


def test_stopped_or_external_container_holds_image(history):
    extra = container("other", digest(1))
    extra["Config"]["Labels"] = {}
    extra["State"]["Running"] = False
    history.containers.append(extra)
    cleanup.run_locked(history.anchor, apply=True)
    assert not history.mutations


@pytest.fixture
def paused_collector(history):
    name = "instagram_stats_collector_scheduler"
    path = history.anchor / "compose.json"
    snapshot = json.loads(path.read_text())
    snapshot["services"][name] = {"image": digest(5)}
    save(path, snapshot)
    history.local.add(digest(5))
    worker = container(name, digest(5))
    worker["Config"]["Env"] = ["INSTAGRAM_STATS_COLLECTOR_ENABLED=true"]
    worker["State"].update(Running=False, Status="exited", ExitCode=0)
    history.containers.append(worker)
    return worker


@pytest.mark.parametrize("in_manifest", [False, True])
def test_cleanup_allows_paused_collector_and_pins_rollback(
    history, paused_collector, in_manifest
):
    if in_manifest:
        path = history.anchor / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["services"] = ["instagram_stats_collector_scheduler"]
        save(path, manifest)
    cleanup.run_locked(history.anchor, apply=True)
    assert history.mutations == [
        ["docker", "image", "rm", "--no-prune", digest(1)]
    ]
    assert paused_collector["Image"] in history.local
    assert digest(3) in history.local


@pytest.mark.parametrize("problem", ["failed", "enabled", "drift", "missing"])
def test_cleanup_refuses_unexpected_collector_stop(
    history, paused_collector, problem
):
    if problem == "failed":
        paused_collector["State"]["ExitCode"] = 1
    elif problem == "enabled":
        paused_collector["Config"]["Env"] = [
            "SCRAPECREATORS_COLLECTOR_ENABLED=true"
        ]
    elif problem == "drift":
        paused_collector["Image"] = digest(2)
    else:
        history.containers.remove(paused_collector)
    with pytest.raises(ValueError, match="Inconsistent release inventory"):
        cleanup.run_locked(history.anchor, apply=True)
    assert not history.mutations


@pytest.mark.parametrize(
    "reason", ["alias", "revision", "different-id", "recent", "shared"]
)
def test_uncertain_or_recent_image_never_removed(history, reason):
    env = history
    if reason == "alias":
        env.info["RepoTags"].append("elsewhere:tag")
    if reason == "revision":
        env.info["Config"]["Labels"].clear()
    if reason == "different-id":
        env.info["Id"] = digest(2)
    if reason == "recent":
        save(
            env.dirs[1] / "verified.json",
            dict(revision=env.rev, verified_at=time.time()),
        )
    if reason == "shared":
        cfg = env.dirs[2] / "compose.json"
        data = json.loads(cfg.read_text())
        data["services"]["scheduler"]["image"] = digest(1)
        save(cfg, data)
    cleanup.run_locked(env.anchor, apply=True)
    assert not env.mutations


@pytest.mark.parametrize(
    "reason",
    [
        "wrong-current",
        "no-marker",
        "drift",
        "unhealthy",
        "stopped-worker",
        "source",
        "symlink",
        "missing-snapshot",
    ],
)
def test_inconsistent_release_cancels_apply(history, reason):
    env = history
    if reason == "wrong-current":
        env.anchor = env.dirs[2]
    if reason == "no-marker":
        (env.anchor / "verified.json").unlink()
    if reason == "drift":
        env.containers[0]["Image"] = digest(2)
    if reason == "unhealthy":
        env.containers[0]["State"]["Health"] = {"Status": "unhealthy"}
    if reason == "stopped-worker":
        env.containers[1]["State"] = {"Running": False, "Status": "exited"}
    if reason == "source":
        (env.dirs[1] / "source.tar.gz").write_bytes(b"modified")
    if reason == "symlink":
        cfg = env.dirs[2] / "compose.json"
        cfg.unlink()
        cfg.symlink_to(env.dirs[3] / "compose.json")
    if reason == "missing-snapshot":
        (env.dirs[3] / "compose.json").unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        cleanup.run_locked(env.anchor, apply=True)
    assert not env.mutations


def test_non_boolean_cannot_enable_apply(history):
    with pytest.raises(ValueError):
        cleanup.run_locked(history.anchor, apply="false")
    assert not history.mutations


def test_recheck_before_apply(history, monkeypatch):
    plans = Mock(side_effect=[({history.rev: digest(1)}, set()), ({}, set())])
    monkeypatch.setattr(cleanup, "plan", plans)
    with pytest.raises(ValueError):
        cleanup.run_locked(history.anchor, apply=True)
    assert not history.mutations


def test_cli_cannot_apply_or_race_deployment(history, installed, monkeypatch):
    lock = history.root / "lock"
    monkeypatch.setattr(cleanup.staging, "LOCK", str(lock))
    monkeypatch.setattr(sys, "argv", ["cleanup", "--dry-run"])
    with lock.open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            cleanup.main()
    cleanup.main()
    monkeypatch.setattr(sys, "argv", ["cleanup", "--dry-run", "--apply"])
    with pytest.raises(SystemExit):
        cleanup.main()
    assert not history.mutations


@pytest.fixture
def installed(history, monkeypatch):
    ops = history.tmp_path / "ops"
    ops.mkdir(mode=0o700)
    monkeypatch.setattr(cleanup, "OPERATIONS", ops)
    monkeypatch.setattr(cleanup, "__file__", str(ops / "release_cleanup.py"))
    record = ops / "installed.json"
    save(record, {"release_cleanup": {"mode": "apply"}})
    return record


@pytest.mark.parametrize(
    "issue",
    [
        "dry-run",
        "invalid",
        "boolean",
        "missing",
        "malformed",
        "public",
        "parent",
        "link",
        "symlink",
        "other-directory",
    ],
)
def test_unsafe_policy_only_reports(
    installed, history, monkeypatch, issue, capsys
):
    if issue in {"dry-run", "invalid", "boolean"}:
        mode = True if issue == "boolean" else issue
        save(installed, {"release_cleanup": {"mode": mode}})
    elif issue == "missing":
        installed.unlink()
    elif issue == "malformed":
        installed.write_text("invalid private record")
    elif issue == "public":
        installed.chmod(0o644)
    elif issue == "parent":
        installed.parent.chmod(0o755)
    elif issue == "link":
        installed.with_suffix(".other").hardlink_to(installed)
    elif issue == "symlink":
        installed.symlink_to(installed.rename(installed.with_suffix(".other")))
    elif issue == "other-directory":
        monkeypatch.setattr(cleanup, "__file__", str(history.root / "other.py"))
    release.post_release_cleanup(history.anchor, None)
    out = capsys.readouterr().out
    assert "Cleanup dry-run" in out and "invalid private record" not in out
    assert not history.mutations


def test_persistent_setting_and_one_off_override(installed, history, capsys):
    release.post_release_cleanup(history.anchor, None, apply=False)
    assert "Cleanup dry-run" in capsys.readouterr().out
    assert not history.mutations
    release.post_release_cleanup(history.anchor, None)
    assert "Cleanup apply" in capsys.readouterr().out
    assert history.mutations == [
        ["docker", "image", "rm", "--no-prune", digest(1)]
    ]
    assert {digest(i) for i in (2, 3, 4)} <= history.local
    save(installed, {"release_cleanup": {"mode": "dry-run"}})
    release.post_release_cleanup(history.anchor, None)
    assert "Cleanup dry-run" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        (None, None),
        ("--apply-cleanup", True),
        ("--dry-run-cleanup", False),
        ("--check-only", None),
    ],
)
def test_cli_policy_selection(installed, history, monkeypatch, flag, expected):
    directory = history.root
    deploy, check = Mock(), Mock()
    monkeypatch.setattr(release, "release", deploy)
    monkeypatch.setattr(release, "check_release", check)
    monkeypatch.setattr(release, "load_snapshot_environment", Mock())
    monkeypatch.setattr(
        release, "open_lock", lambda _: (directory / "lock").open("w")
    )
    argv = ["production_release.py", str(directory), "app"]
    monkeypatch.setattr(sys, "argv", argv + ([flag] if flag else []))
    previous = os.umask(0o077)
    try:
        release.main()
    finally:
        os.umask(previous)
    if flag == "--check-only":
        check.assert_called_once_with(directory, ["app"])
        deploy.assert_not_called()
    else:
        check.assert_not_called()
        deploy.assert_called_once_with(
            directory, ["app"], apply_cleanup=expected
        )
    assert not history.mutations


@pytest.mark.parametrize("fail", [False, True])
def test_hook_only_after_switch_and_cleanup_error_is_isolated(
    history, installed, monkeypatch, fail, capsys
):
    delivery = history.tmp_path / "new"
    delivery.mkdir()
    (delivery / "image.tar.gz").write_bytes(b"synthetic")
    rev = "f" * 40
    monkeypatch.setattr(release, "verify_archive", lambda d: dict(revision=rev))
    monkeypatch.setattr(
        release.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(returncode=0)),
    )
    monkeypatch.setattr(
        release, "loaded_ci_image", lambda *_: {"Id": digest(5)}
    )
    monkeypatch.setattr(release, "live_containers", lambda: history.containers)
    monkeypatch.setattr(release, "runtime_signature", lambda c: ())
    monkeypatch.setattr(release, "wait_ready", Mock())
    monkeypatch.setattr(release, "public_smoke", Mock())
    monkeypatch.setattr(
        release,
        "live_snapshot",
        lambda _: {
            "services": {"app": {"image": digest(4), "healthcheck": {}}}
        },
    )
    monkeypatch.setattr(release, "write_snapshot", save)
    deploy = Mock(side_effect=RuntimeError if fail else None)
    monkeypatch.setattr(release, "deploy_services", deploy)
    hook = Mock(side_effect=RuntimeError("private diagnostic"))
    monkeypatch.setattr(cleanup, "run_locked", hook)
    if fail:
        with pytest.raises(RuntimeError):
            release.release(delivery, ["app"])
        hook.assert_not_called()
        assert cleanup.current_release() == history.anchor
    else:
        release.release(delivery, ["app"])
        target = cleanup.current_release()
        assert target.parent.name == rev
        hook.assert_called_once_with(target, delivery, apply=True)
        out = capsys.readouterr().out
        assert "Cleanup stopped" in out and "private diagnostic" not in out


@pytest.mark.parametrize("replaced", [False, True])
def test_modern_delivery_checked_without_touching_other_files(
    history, monkeypatch, replaced
):
    staging = cleanup.staging
    folder = staging.DELIVERY / "pr404-aBC123de"
    folder.mkdir(mode=0o700, parents=True)
    metadata = json.loads((history.anchor / "manifest.json").read_text())
    metadata["archive_sha256"] = hashlib.sha256(b"image").hexdigest()
    save(history.anchor / "manifest.json", metadata)
    save(folder / "manifest.json", metadata)
    (folder / "source.tar.gz").write_bytes(b"source")
    (folder / "image.tar.gz").write_bytes(b"image")
    (folder / "notes").write_bytes(b"operator")
    monkeypatch.setattr(staging, "referenced", lambda _: False)
    monkeypatch.setattr(release, "loaded_ci_image", Mock())
    assert not cleanup.delivery_plan(history.anchor, None)
    assert folder in cleanup.delivery_plan(history.anchor, folder)
    cleanup.run_locked(history.anchor, folder)
    assert (folder / "image.tar.gz").is_file()
    if replaced:
        original = cleanup.delivery_plan

        def replace_copy(*args):
            plan = original(*args)
            assert folder in plan
            archive = folder / "image.tar.gz"
            # Same content, size and mtime, but no longer the inspected copy.
            replacement = history.root / "replacement"
            shutil.copy2(archive, replacement)
            stat = folder.stat()
            replacement.replace(archive)
            os.utime(folder, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            return plan

        monkeypatch.setattr(cleanup, "delivery_plan", replace_copy)
        with pytest.raises(ValueError):
            cleanup.run_locked(history.anchor, folder, apply=True)
        assert all((folder / name).is_file() for name in staging.ARCHIVES)
        assert not history.mutations
        return
    cleanup.run_locked(history.anchor, folder, apply=True)
    assert {p.name for p in folder.iterdir()} == {"notes", "manifest.json"}
    assert (history.anchor / "source.tar.gz").exists()


@pytest.mark.parametrize(
    "name", ["pr12-abc", "tmp", "pr5-12345678-more", "bad" * 12]
)
def test_foreign_staging_names_ignored(history, name):
    assert (
        cleanup.staging.delivery_revision(cleanup.staging.DELIVERY / name)
        is None
    )


def test_unexpired_copy_keeps_its_image(history):
    folder = cleanup.staging.DELIVERY / history.rev
    folder.mkdir(mode=0o700, parents=True)
    save(folder / "manifest.json", {"revision": history.rev})
    (folder / "image.tar.gz").write_bytes(b"synthetic")
    cleanup.run_locked(history.anchor, apply=True)
    assert not history.mutations
    assert (folder / "image.tar.gz").read_bytes() == b"synthetic"


def test_recheck_refuses_new_container(history, monkeypatch):
    original = history.checked

    def race(cmd):
        if "--filter" in cmd:
            return "container"
        return original(cmd)

    monkeypatch.setattr(release, "checked", race)
    with pytest.raises(ValueError):
        cleanup.run_locked(history.anchor, apply=True)
    assert not history.mutations


def test_foreign_tags(history, monkeypatch):
    original = history.checked

    def listing(cmd):
        if "--format" in cmd:
            return digest(1) + " example.invalid/app:" + history.rev
        return original(cmd)

    monkeypatch.setattr(release, "checked", listing)
    cleanup.run_locked(history.anchor, apply=True)
    assert not history.mutations


def test_check_only_incompatible_with_opt_in(history, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "production_release.py",
            str(history.root),
            "app",
            "--apply-cleanup",
            "--check-only",
        ],
    )
    with pytest.raises(SystemExit):
        release.main()
    assert not history.mutations


def test_installed_isolated_hook_imports_private_companions(tmp_path):
    for module in (release, cleanup, cleanup.staging):
        shutil.copyfile(module.__file__, tmp_path / Path(module.__file__).name)
    program = """
import runpy
import sys
import types
from pathlib import Path
from unittest.mock import patch
m = runpy.run_path(sys.argv[1])
d = Path(sys.argv[1]).parent
sys.modules['production_release'] = types.SimpleNamespace(
    RELEASE_ROOT=d, PORTS={}
)
with patch('subprocess.run',side_effect=AssertionError):
    m['post_release_cleanup'](d,d)
assert 'release_cleanup' in sys.modules
# Missing current must abort before Docker.
staging = sys.modules['release_cleanup'].staging
assert staging.DELIVERY.name == 'ugc-release-staging'
"""
    result = subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            program,
            str(tmp_path / "production_release.py"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Cleanup stopped: ValueError" in result.stdout
