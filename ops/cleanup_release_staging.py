"""Remove only verified, redundant production delivery archives from staging."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path

STAGING = Path("/tmp")
DELIVERY = Path("/opt/myapp/ugc-release-staging")
RELEASES = Path("/opt/myapp/ugc-releases")
LOCK = "/tmp/ugc-production-deploy.lock"
AGE = 14 * 86400
NAME = re.compile(r"umc-pr[0-9]+-([a-f0-9]{12})-[0-9]+")
ARCHIVES = ("image.tar.gz", "source.tar.gz")
MANIFEST = "manifest.json"
ZIP = "artifact.zip"
FIELDS = (
    "revision",
    "image_id",
    "registry_reference",
    "archive_sha256",
    "source_archive_sha256",
)


def sha(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def require(condition):
    if not condition:
        raise ValueError("Unverified staging copy")


def identity(path, cutoff, *, folder=False):
    st = path.lstat()
    require(st.st_uid == os.getuid() and st.st_mtime < cutoff)
    if folder:
        require(stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o077)
    else:
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    return st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns


def preserved_source(manifest):
    rev = manifest["revision"]
    require(re.fullmatch("[a-f0-9]{40}", rev))
    parent = RELEASES / rev
    require(parent.resolve(strict=True) == parent)
    for verified in parent.glob("attempt-*/verified.json"):
        attempt = verified.parent
        source = attempt / "source.tar.gz"
        saved = attempt / MANIFEST
        if not saved.is_file() or not source.is_file():
            continue
        if json.loads(verified.read_bytes()).get("revision") != rev:
            continue
        metadata = json.loads(saved.read_bytes())
        if not all(metadata.get(k) == manifest[k] for k in FIELDS):
            continue
        require(source.resolve(strict=True) == source)
        with source.open("rb") as stream:
            require(sha(stream) == manifest["source_archive_sha256"])
        return True
    return False


def verify_zip(folder, manifest):
    expected = {
        "image.tar.gz": manifest["archive_sha256"],
        "source.tar.gz": manifest["source_archive_sha256"],
        MANIFEST: hashlib.sha256((folder / MANIFEST).read_bytes()).hexdigest(),
        "image-reference.txt": hashlib.sha256(
            (manifest["registry_reference"] + "\n").encode()
        ).hexdigest(),
    }
    with zipfile.ZipFile(folder / ZIP) as z:
        require(sorted(z.namelist()) == sorted(expected))
        for name, digest in expected.items():
            with z.open(name) as stream:
                require(sha(stream) == digest)


def referenced(folder):
    ids = subprocess.check_output(
        ["docker", "ps", "-aq", "--no-trunc"], timeout=20
    ).split()
    require(ids)
    raw = subprocess.check_output(["docker", "inspect", *ids], timeout=30)
    if bytes(folder) in raw:
        return True
    for container in json.loads(raw):
        for mount in container.get("Mounts", []):
            root = Path(mount["Source"]).resolve()
            if root == Path("/") and not mount["RW"]:
                continue
            if (
                root == folder
                or root in folder.parents
                or folder in root.parents
            ):
                return True
    return False


def delivery_revision(folder):
    """Require the exact delivery layout, including the modern PR folders."""
    if folder.parent == DELIVERY:
        if re.fullmatch("[a-f0-9]{40}", folder.name):
            return folder.name
        if re.fullmatch(r"pr[0-9]+-[a-zA-Z0-9]{8}", folder.name):
            return ""
    elif folder.parent == STAGING and (match := NAME.fullmatch(folder.name)):
        return match[1]
    return None


def copy_identity(folder, cutoff):
    directory = identity(folder, cutoff, folder=True)
    names = [*ARCHIVES, MANIFEST]
    if (folder / ZIP).exists():
        names.append(ZIP)
    return directory, {folder / n: identity(folder / n, cutoff) for n in names}


def clean(folder, release, cutoff, *, apply=False, legacy=False, expected=None):
    require(type(apply) is bool)
    # The timer only recognizes exact UMC staging names. Legacy directories
    # require an explicit one-off opt-in and retain every sidecar.
    prefix = delivery_revision(folder)
    require(folder.resolve(strict=True) == folder)
    if prefix is None:
        require(legacy and folder.parent == STAGING)
        require(re.fullmatch(r"ugc[\w.-]+", folder.name))
    directory, files = copy_identity(folder, cutoff)
    require(expected is None or expected == (directory, files))
    require(not referenced(folder))
    manifest = release.verify_archive(folder)
    if prefix:
        require(manifest["revision"].startswith(prefix))
    require(preserved_source(manifest))
    # Check the installed image identity, including containerd manifest IDs.
    release.loaded_ci_image(folder, manifest)
    if folder / ZIP in files:
        verify_zip(folder, manifest)
    targets = [p for p in files if p.name != MANIFEST]
    require(directory == identity(folder, cutoff, folder=True))
    require(all(identity(p, cutoff) == saved for p, saved in files.items()))
    total = sum(p.stat().st_size for p in targets)
    if apply:
        require(not referenced(folder))
        require(copy_identity(folder, cutoff) == (directory, files))
        for path in targets:
            require(identity(path, cutoff) == files[path])
            path.unlink()
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--legacy", action="store_true")
    args = parser.parse_args()
    # Use the same reviewed validation and locking as production deployments.
    sys.path.insert(0, "/opt/myapp/ugc-ops")
    import production_release as release

    cutoff = time.time() - AGE
    count = total = skipped = 0
    for folder in STAGING.iterdir():
        if not NAME.fullmatch(folder.name) and not (
            args.legacy and folder.name.startswith("ugc")
        ):
            continue
        try:
            info = folder.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or not (folder / "image.tar.gz").is_file()
            ):
                continue
            with release.open_lock(LOCK) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                total += clean(
                    folder,
                    release,
                    cutoff,
                    apply=args.apply,
                    legacy=args.legacy,
                )
                count += 1
        except BlockingIOError:
            print("Deployment in progress, cleanup deferred")
            break
        except (
            OSError,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
            zipfile.BadZipFile,
        ) as exc:
            skipped += 1
            print("Skipped staging copy:", type(exc).__name__)
    print(
        "Applied",
        args.apply,
        "verified",
        count,
        "bytes",
        total,
        "skipped",
        skipped,
    )


if __name__ == "__main__":
    main()
