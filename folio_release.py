"""Shared helpers for namespaces that use the ApplicationSet model.

A namespace uses the model when it has a <ns>/release.yaml. Its inputs are then all in git:
the release it runs (<ns>/release.yaml), that release's lock (releases/<id>/release.lock.yaml)
and the trimmed descriptors resolve_release.py wrote (<ns>/descriptors/*.json).

See ApplicationSet Model for FOLIO:
https://docs.google.com/document/d/12-kTDDKl5Vm3-FO13JugdyuqIZ4YJEbY_Lf7VSfG4fI/edit
"""
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent


def uses_release_model(namespace):
    return (ROOT / namespace / "release.yaml").exists()


def load(namespace):
    """Return (settings, lock) for a namespace on the ApplicationSet model."""
    settings = yaml.safe_load((ROOT / namespace / "release.yaml").read_text()) or {}
    release = settings.get("release")
    lock_path = ROOT / "releases" / str(release) / "release.lock.yaml"
    if not lock_path.exists():
        raise SystemExit(f"{lock_path.relative_to(ROOT)} not found; run: python resolve_release.py {release}")
    if settings.get("replicas") not in ("prod", "single"):
        raise SystemExit(f"{namespace}/release.yaml: replicas must be prod or single")
    return settings, yaml.safe_load(lock_path.read_text())


def deployed_modules(namespace, lock):
    """The backend and edge modules a namespace deploys, from its trimmed descriptors.

    Returns {name: lock entry}, checking each descriptor's version against the lock so a stale
    <ns>/descriptors/ (resolver not rerun after a release change) fails loudly.
    """
    modules = {}
    for path in sorted((ROOT / namespace / "descriptors").glob("*.json")):
        descriptor = json.loads(path.read_text())
        for m in descriptor["modules"]:
            entry = lock["modules"].get(m["name"])
            if not entry or entry["version"] != m["version"]:
                raise SystemExit(f"{path.relative_to(ROOT)}: {m['name']} {m['version']} doesn't match the "
                                 f"{lock['release']} lock; rerun resolve_release.py {lock['release']}")
            modules[m["name"]] = entry
    if not modules:
        raise SystemExit(f"{namespace}/descriptors/ is empty; run resolve_release.py")
    return modules
