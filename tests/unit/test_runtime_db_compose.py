"""Resolve only synthetic settings. No Docker daemon or live .env is used."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_runtime_overlay_isolates_maintenance_credentials(tmp_path):
    environment = {"PATH": os.environ["PATH"], "HOME": str(Path.home())}
    if (
        not shutil.which("docker")
        or subprocess.run(
            ["docker", "compose", "version"],
            env=environment,
            capture_output=True,
        ).returncode
    ):
        pytest.skip("Compose CLI not installed")
    base = "docker-compose.yml"
    overlay = "docker-compose.runtime-db.yml"
    for filename in (base, overlay):
        shutil.copyfile(ROOT / filename, tmp_path / filename)
    (tmp_path / ".env").write_text(
        "POSTGRES_USER=synthetic_owner\nPOSTGRES_PASSWORD=synthetic_secret\n"
        "POSTGRES_DB=isolated_test\n"
    )

    def render(*files, password=None):
        env = environment.copy()
        if password:
            env["UMC_RUNTIME_PASSWORD"] = password
        args = ["docker", "compose", "-p", "runtime_test"]
        for file in files:
            args.extend(["-f", file])
        return subprocess.run(
            [*args, "config", "--format", "json"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )

    assert render(base, overlay).returncode != 0
    before = json.loads(render(base).stdout)["services"]
    result = render(base, overlay, password="synthetic_runtime")
    assert result.returncode == 0, result.stderr
    after = json.loads(result.stdout)["services"]
    for service in ("db", "migrate", "db_backup", "pgbouncer"):
        assert before[service] == after[service]
    assert not after["runtime_pool"].get("ports")
    for service, settings in before.items():
        if service in {"migrate", "db_backup", "pgbouncer"}:
            continue
        if "DATABASE_URL" not in settings.get("environment", {}):
            continue
        env = after[service]["environment"]
        assert env["UMC_REQUIRE_RUNTIME_ROLE"] == "1"
        assert "synthetic_secret" not in str(env)
        assert env["DATABASE_URL"] == (
            "postgresql+psycopg://ugc_runtime:synthetic_runtime"
            "@runtime_pool:6432/isolated_test"
        )
