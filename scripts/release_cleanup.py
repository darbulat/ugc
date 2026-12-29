"""Plan retention under the production deploy lock. The CLI only reports."""

import argparse
import collections
import fcntl
import json
import math
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path

if __package__:
    from ops import cleanup_release_staging as staging
    from scripts import production_release as release
else:
    # All three reviewed files live together in the private operations folder.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import cleanup_release_staging as staging
        import production_release as release
    finally:
        sys.path.pop(0)

REPOSITORY = "ghcr.io/darbulat/ugc/app:"
REV = re.compile("[a-f0-9]{40}")
DIGEST = re.compile("sha256:[a-f0-9]{64}")
MIN_AGE = 48 * 3600
PREVIOUS = 2
OPERATIONS = Path("/opt/myapp/ugc-ops")
# Compose snapshots can also contain intentionally exited one-off jobs.
REQUIRED_RUNNING = set(release.PORTS) | {
    "scheduler",
    "kafka_consumer",
    "outbox_processor",
    "instagram_stats_scheduler",
    "instagram_stats_collector_scheduler",
    "instagram_discovery_scheduler",
    "meta_token_monitor",
}


def require(condition):
    if not condition:
        raise ValueError("Inconsistent release inventory")


def read(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid())
    require(not info.st_mode & 0o077 and path.resolve(strict=True) == path)
    return json.loads(path.read_bytes())


def automatic_cleanup():
    """Only the installed hook can opt in via private host metadata."""
    if Path(__file__).absolute().parent != OPERATIONS:
        return False
    record = OPERATIONS / "installed.json"
    try:
        info = OPERATIONS.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid())
        require(not info.st_mode & 0o077 and record.lstat().st_nlink == 1)
        policy = read(record)["release_cleanup"]
        mode = policy["mode"]
        require(mode in ("apply", "dry-run"))
        return mode == "apply"
    except (OSError, KeyError, TypeError, ValueError):
        print("Invalid cleanup policy, using dry-run", flush=True)
        return False


def images(path):
    services = read(path)["services"]
    result = {name: cfg["image"] for name, cfg in services.items()}
    require(result and all(DIGEST.fullmatch(i) for i in result.values()))
    return result


def current_release(expected=None):
    root = release.RELEASE_ROOT
    pointer = root / "current"
    require(pointer.is_symlink())
    path = pointer.resolve(strict=True)
    require(path.parent.parent == root and REV.fullmatch(path.parent.name))
    require(expected is None or path == expected)
    require(read(path / "verified.json")["revision"] == path.parent.name)
    return path


def verified_history():
    """Order by verification time, never by commit, tag or container age."""
    snapshots = []
    for folder in release.RELEASE_ROOT.iterdir():
        if not REV.fullmatch(folder.name):
            continue
        require(not folder.is_symlink())
        for path in folder.iterdir():
            require(not path.is_symlink())
            marker = path / "verified.json"
            if not marker.exists():
                continue
            verified = read(marker)
            require(verified["revision"] == folder.name)
            compose = path / "compose.json"
            if not compose.exists() and path.name.startswith(
                "attempt-migration-"
            ):
                require({"before", "after"} <= verified.keys())
                continue
            at = verified.get("verified_at", 0)
            require(math.isfinite(at) and at >= 0)
            snapshots.append((at, path, images(compose)))
    require(snapshots)
    return sorted(snapshots, reverse=True)


def inventory():
    ids = release.checked(["docker", "ps", "-aq", "--no-trunc"]).split()
    require(ids)
    containers = json.loads(release.checked(["docker", "inspect", *ids]))
    require({c["Id"] for c in containers} == set(ids))
    ids = set(
        release.checked(["docker", "image", "ls", "-aq", "--no-trunc"]).split()
    )
    require(ids and all(DIGEST.fullmatch(i) for i in ids))
    return containers, ids


def protect_containers(containers, current):
    """Include stopped and foreign containers, plus pinned rollback configs."""
    pinned = set(current.values())
    verified = set()
    for c in containers:
        pinned.update((c["Image"], c["Config"]["Image"]))
        labels = c["Config"].get("Labels") or {}
        if labels.get("com.docker.compose.project") != release.PROJECT:
            continue
        if labels.get("com.docker.compose.oneoff", "").lower() == "true":
            continue
        service = labels["com.docker.compose.service"]
        state = c["State"]
        if state["Running"]:
            require(current[service] == c["Image"])
            require(state["Status"] == "running")
            require(
                state.get("Health", {}).get("Status", "healthy") == "healthy"
            )
            verified.add(service)
        elif release.is_paused_collector(service, c):
            require(current.get(service) == c["Image"])
            verified.add(service)
        for config in labels["com.docker.compose.project.config_files"].split(
            ","
        ):
            path = Path(config)
            if path.is_relative_to(release.RELEASE_ROOT):
                pinned.update(images(path).values())
                pinned.update(rollback_images(path.parent))
    return pinned, verified


def rollback_images(path):
    for name in ("previous-compose.json", "before-workers.json"):
        if (path / name).exists():
            yield from images(path / name).values()


def protect_history(history, current, local):
    """Protect the first two distinct predecessors AND two available locally.

    A release for an unrelated service repeats unchanged image IDs. Missing
    archived images must never push a usable local fallback out of retention.
    """
    sequences = collections.defaultdict(dict)
    keep = set(current.values())
    for verified_at, _, snapshot in history:
        if not verified_at:
            keep.update(snapshot.values())
        for name, image in snapshot.items():
            if image != current.get(name):
                sequences[name][image] = None
    for sequence in sequences.values():
        keep.update(list(sequence)[:PREVIOUS])
        keep.update([i for i in sequence if i in local][:PREVIOUS])
    return keep


def trusted_revision(path, snapshot, image):
    """Only images deployed by our CI, with their original source retained."""
    metadata = read(path / "manifest.json")
    rev = path.parent.name
    require(metadata["revision"] == rev)
    require(metadata["registry_reference"] == REPOSITORY + rev)
    require(any(snapshot[s] == image for s in metadata["services"]))
    require(DIGEST.fullmatch(metadata["image_id"]))
    source = path / "source.tar.gz"
    require(source.resolve(strict=True) == source)
    with source.open("rb") as stream:
        require(staging.sha(stream) == metadata["source_archive_sha256"])


def image_matches(rev, image):
    tag = REPOSITORY + rev
    info = release.inspect(tag, "image")
    labels = info["Config"].get("Labels") or {}
    return (
        info["Id"] == image
        and info["RepoTags"] == [tag]
        and labels.get("org.opencontainers.image.revision") == rev
    )


def verified_sources(history, cutoff):
    sources = collections.defaultdict(list)
    for at, path, snapshot in history:
        if at and at < cutoff and (path / "manifest.json").is_file():
            sources[path.parent.name].append((path, snapshot))
    return sources


def candidates(history, local, pinned, cutoff):
    # Repeated rollouts of one image restart its grace period.
    recent = set()
    for at, _, snapshot in history:
        if at >= cutoff:
            recent.update(snapshot.values())
    listing = release.checked(
        [
            "docker",
            "image",
            "ls",
            "--no-trunc",
            "--format",
            "{{.ID}} {{.Repository}}:{{.Tag}}",
        ]
    )
    sources = verified_sources(history, cutoff)
    blocked = pinned | recent
    result = {}
    for line in listing.splitlines():
        image, tag = line.split()
        if image not in local or image in blocked or tag in pinned:
            continue
        if not tag.startswith(REPOSITORY):
            continue
        rev = tag.removeprefix(REPOSITORY)
        if not REV.fullmatch(rev) or not image_matches(rev, image):
            continue
        for path, snapshot in sources[rev]:
            if (
                image in snapshot.values()
                and (path / "source.tar.gz").is_file()
            ):
                trusted_revision(path, snapshot, image)
                result[rev] = image
                break
    return result


def delivery_folders():
    for base in (staging.STAGING, staging.DELIVERY):
        if base.is_dir():
            for folder in base.iterdir():
                if (
                    staging.delivery_revision(folder) is not None
                    and (folder / "image.tar.gz").is_file()
                ):
                    yield folder


def reserve_staged_tags(pinned):
    # Until a copy is removed its image is needed to verify that copy.
    for folder in delivery_folders():
        if folder.is_symlink() or folder.stat().st_uid != os.getuid():
            continue
        manifest = read(folder / staging.MANIFEST)
        rev = manifest["revision"]
        require(REV.fullmatch(rev))
        pinned.add(REPOSITORY + rev)


def plan(expected):
    anchor = current_release(expected)
    current = images(anchor / "compose.json")
    require((anchor / "previous-compose.json").is_file())
    history = verified_history()
    require(any(path == anchor and at for at, path, _ in history))
    containers, local = inventory()
    pinned, verified = protect_containers(containers, current)
    manifest = read(anchor / "manifest.json")
    require(manifest["revision"] == anchor.parent.name)
    require(manifest["services"] and set(manifest["services"]) <= verified)
    require(REQUIRED_RUNNING.intersection(current) <= verified)
    require(all(current[s] in local for s in verified))
    pinned.update(images(anchor / "previous-compose.json").values())
    pinned.update(protect_history(history, current, local))
    for file in OPERATIONS.glob("*image-id"):
        pinned.add(file.read_text().strip())
    reserve_staged_tags(pinned)
    result = candidates(history, local, pinned, time.time() - MIN_AGE)
    return result, pinned & local


def delivery_plan(anchor, delivery):
    result = {}
    now = time.time()
    for folder in delivery_folders():
        try:
            cutoff = now if folder == delivery else now - staging.AGE
            identity = staging.copy_identity(folder, cutoff)
            if folder == delivery:
                rev = read(folder / staging.MANIFEST)["revision"]
                require(rev == anchor.parent.name)
            size = staging.clean(folder, release, cutoff, expected=identity)
            result[folder] = (cutoff, size, identity)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            print("Skipping unverified staging copy")
    return result


def run_locked(expected, delivery=None, *, apply=False):
    """Caller owns the exclusive deployment lock through the final checks."""
    require(type(apply) is bool)
    before = shutil.disk_usage(release.RELEASE_ROOT).free
    targets, protected = plan(expected)
    copies = delivery_plan(expected, delivery)
    print(
        "Cleanup",
        "apply" if apply else "dry-run",
        "free_bytes",
        before,
        "protected_images",
        len(protected),
        "image_candidates",
        len(targets),
        "staging_candidates",
        len(copies),
        flush=True,
    )
    for rev in sorted(targets):
        print("Image candidate", rev)
    for folder, (_, size, _) in copies.items():
        print("Staging candidate", folder.name, "archive_bytes", size)
    if not apply or not (targets or copies):
        print("Cleanup completed, no files or images removed", flush=True)
        return
    require(plan(expected) == (targets, protected))
    for folder, (cutoff, _, identity) in copies.items():
        current_release(expected)
        staging.clean(folder, release, cutoff, apply=True, expected=identity)
    for rev, image in sorted(targets.items()):
        current_release(expected)
        require(image_matches(rev, image))
        require(
            not release.checked(
                ["docker", "ps", "-aq", "--filter", "ancestor=" + image]
            ).strip()
        )
        # Use the immutable ID so a concurrent retag cannot redirect removal.
        release.checked(["docker", "image", "rm", "--no-prune", image])
        print("Removed CI image", rev, flush=True)
    _, remaining = inventory()
    require(protected <= remaining)
    after = shutil.disk_usage(release.RELEASE_ROOT).free
    print(
        "Cleanup completed", "free_bytes", after, "delta_bytes", after - before
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", required=True)
    parser.parse_args()
    # Do not even create a lock file during an audit.
    fd = os.open(staging.LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run_locked(current_release())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("Cleanup stopped: " + type(exc).__name__)
