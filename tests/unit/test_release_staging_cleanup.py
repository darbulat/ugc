"""Only verified duplicate delivery files are eligible for removal."""

import hashlib
import json
import os
import time
import zipfile
from types import SimpleNamespace

import pytest

from ops import cleanup_release_staging as cleaner
from scripts import production_release


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    staging = tmp_path / "temporary"
    releases = tmp_path / "history"
    monkeypatch.setattr(cleaner, "STAGING", staging)
    monkeypatch.setattr(cleaner, "RELEASES", releases)
    monkeypatch.setattr(cleaner, "referenced", lambda p: False)
    revision = "ab" * 20
    folder = staging / f"umc-pr12-{revision[:12]}-987"
    folder.mkdir(mode=0o700, parents=True)
    saved = releases / revision / "attempt-123"
    saved.mkdir(parents=True)
    manifest = {
        "revision": revision,
        "image_id": "sha256:" + "1" * 64,
        "registry_reference": "ghcr.io/darbulat/ugc/app:" + revision,
        "archive_sha256": hashlib.sha256(b"image").hexdigest(),
        "source_archive_sha256": hashlib.sha256(b"source").hexdigest(),
    }
    for path in (saved, folder):
        (path / "manifest.json").write_text(json.dumps(manifest))
        (path / "source.tar.gz").write_bytes(b"source")
    (saved / "verified.json").write_text(json.dumps({"revision": revision}))
    (folder / "image.tar.gz").write_bytes(b"image")
    (folder / "notes").write_bytes(b"retain")
    with zipfile.ZipFile(folder / "artifact.zip", "w") as archive:
        for name in (*cleaner.ARCHIVES, cleaner.MANIFEST):
            archive.write(folder / name, name)
        archive.writestr(
            "image-reference.txt", manifest["registry_reference"] + "\n"
        )
    for path in [folder, *folder.iterdir()]:
        os.utime(path, (1, 1))
    release = SimpleNamespace(
        verify_archive=production_release.verify_archive,
        loaded_ci_image=lambda path, metadata: None,
    )
    return folder, saved, release


def run(folder, release, **options):
    return cleaner.clean(folder, release, time.time() - cleaner.AGE, **options)


def test_dry_run_and_apply_keep_originals_and_sidecars(delivery):
    folder, saved, release = delivery
    expected = sum(
        (folder / name).stat().st_size
        for name in (*cleaner.ARCHIVES, cleaner.ZIP)
    )
    assert run(folder, release) == expected
    assert run(folder, release, apply=True) == expected
    assert sorted(p.name for p in folder.iterdir()) == [
        "manifest.json",
        "notes",
    ]
    assert (saved / "verified.json").exists()
    assert (saved / "source.tar.gz").read_bytes() == b"source"


@pytest.mark.parametrize(
    "problem",
    [
        "fresh",
        "mounted",
        "unverified",
        "wrong_hash",
        "bad_zip",
        "foreign",
        "symlink",
        "not_private",
        "wrong_name",
        "wrong_revision",
        "missing_image",
        "replaced",
        "hardlink",
    ],
)
def test_preserve_entire_set_on_uncertainty(delivery, monkeypatch, problem):
    folder, saved, release = delivery
    image = folder / "image.tar.gz"
    if problem == "fresh":
        os.utime(image)
    if problem == "mounted":
        monkeypatch.setattr(cleaner, "referenced", lambda p: True)
    if problem == "unverified":
        (saved / "verified.json").unlink()
    if problem == "wrong_hash":
        (saved / "source.tar.gz").write_bytes(b"wrong")
    if problem == "bad_zip":
        path = folder / "artifact.zip"
        with zipfile.ZipFile(path, "a") as z:
            z.writestr("unique", b"private")
        os.utime(path, (1, 1))
    if problem == "foreign":
        monkeypatch.setattr(cleaner.os, "getuid", lambda: -1)
    if problem == "symlink":
        image.unlink()
        image.symlink_to(saved / "source.tar.gz")
        os.utime(folder, (1, 1))
    if problem == "hardlink":
        os.link(image, saved / "other")
    if problem == "not_private":
        folder.chmod(0o755)
    if problem == "wrong_name":
        folder = folder.rename(folder.with_name("ugc-old"))
    if problem == "wrong_revision":
        folder = folder.rename(folder.with_name("umc-pr12-ffffffffffff-987"))
    simulate_image_change(release, problem)
    with pytest.raises((ValueError, RuntimeError)):
        run(folder, release, apply=True)
    for name in (*cleaner.ARCHIVES, cleaner.ZIP, cleaner.MANIFEST, "notes"):
        assert (folder / name).exists()


def simulate_image_change(release, problem):
    if problem == "missing_image":

        def unavailable(*args):
            raise RuntimeError("no image")

        release.loaded_ci_image = unavailable
    if problem == "replaced":

        def changed(path, metadata):
            (path / "image.tar.gz").write_bytes(b"changed")

        release.loaded_ci_image = changed
