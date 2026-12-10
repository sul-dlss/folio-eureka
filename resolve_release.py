#!/usr/bin/env python3
"""Resolve the FOLIO release a namespace runs into that namespace's lock file and descriptors.

    python resolve_release.py -n folio-dev

Reads <ns>/release.yaml, which names a release, and that release's releases/<id>.yaml. Writes
only that namespace's files:
  <ns>/release.lock.yaml        the modules the namespace deploys (its excludes applied), with
                                their versions, apps, tiers and chart versions; the Eureka
                                components; the Stripes chart; and the commits it all came from
  <ns>/descriptors/<app>.json   each app's descriptor minus the namespace's excludes; this is
                                what eureka_deployment_flow.py registers

releases/<id>.yaml is shared by every namespace on the release, but editing it deploys nothing:
each namespace picks up the change when it's resolved again, in its own pull request.
`--status` lists the namespaces that are behind their release file.

See "Releases and the lock file" in ApplicationSet Model for FOLIO:
https://docs.google.com/document/d/12-kTDDKl5Vm3-FO13JugdyuqIZ4YJEbY_Lf7VSfG4fI/edit

Descriptors come only from git, tried in this order:
  1. releases/descriptors/<app>-<version>.json, committed here (for apps with none upstream)
  2. application.lock.json at the app repo's v<version> tag
  3. application-descriptor.json at that tag (the Sunflower-era name)
The lock records each one's source and SHA-256, and a rerun fails if a tag's file has changed.

The generators, create_module_values.py and create_applications.py, read the lock through
load_namespace().
"""
import argparse
import copy
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
NAMESPACES = ["folio-dev", "folio-test", "folio-stage", "folio-prod"]
RAW = "https://raw.githubusercontent.com"
CHART_REPO_URL = "https://sul-dlss.github.io/folio-helm-v2"
CHART_GIT_REPO = "sul-dlss/folio-helm-v2"
DESCRIPTOR_FILES = ["application.lock.json", "application-descriptor.json"]
STRIPES_CHART = "platform-complete"
LOCK_FILE = "release.lock.yaml"


class ResolveError(Exception):
    pass


def fetch(url, accept=None):
    """GET a URL and return its text, or None on 404."""
    req = urllib.request.Request(url, headers={"User-Agent": "folio-eureka-resolve-release"})
    if accept:
        req.add_header("Accept", accept)
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise ResolveError(f"GET {url}: HTTP {e.code}") from e


def rel(path):
    return str(Path(path).resolve().relative_to(ROOT))


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def entry_id(m):
    """A module entry's id; some committed descriptors leave it out, so fall back to <name>-<version>."""
    return m.get("id") or f"{m['name']}-{m['version']}"


def version_key(v):
    """Sort key for X.Y.Z versions; None for pre-releases and anything unparseable."""
    if "-" in v or "+" in v:
        return None
    try:
        return tuple(int(p) for p in v.split("."))
    except ValueError:
        return None


# ---------------------------------------------------------------- namespace files

def uses_release_model(namespace):
    """A namespace is on the ApplicationSet model when it has a <ns>/release.yaml."""
    return (ROOT / namespace / "release.yaml").exists()


def namespace_settings(namespace):
    return yaml.safe_load((ROOT / namespace / "release.yaml").read_text()) or {}


def read_lock(namespace):
    path = ROOT / namespace / LOCK_FILE
    return yaml.safe_load(path.read_text()) if path.exists() else None


def resolved_settings(settings):
    """The parts of <ns>/release.yaml the resolver uses; the lock records them."""
    return {
        "release": str(settings.get("release")),
        "exclude": sorted(settings.get("exclude") or []),
        "excludeModules": sorted(settings.get("excludeModules") or []),
    }


def load_namespace(namespace):
    """Return (settings, lock) for a namespace on the ApplicationSet model. Used by the generators.

    Fails if <ns>/release.yaml changed its release or excludes since the lock was written, so
    the generators never run from a stale lock.
    """
    settings = namespace_settings(namespace)
    if settings.get("replicas") not in ("prod", "single"):
        raise SystemExit(f"{namespace}/release.yaml: replicas must be prod or single")
    lock = read_lock(namespace)
    if lock is None:
        raise SystemExit(f"{namespace}/{LOCK_FILE} not found; run: python resolve_release.py -n {namespace}")
    if {k: lock.get(k) for k in ("release", "exclude", "excludeModules")} != resolved_settings(settings):
        raise SystemExit(f"{namespace}/release.yaml changed since {namespace}/{LOCK_FILE} was written; "
                         f"run: python resolve_release.py -n {namespace}")
    return settings, lock


# ---------------------------------------------------------------- release inputs

def release_file(release_id):
    return ROOT / "releases" / f"{release_id}.yaml"


def load_release(release_id):
    """Return (release, sha256 of the file)."""
    path = release_file(release_id)
    if not path.exists():
        raise ResolveError(f"{rel(path)} not found")
    text = path.read_text()
    return yaml.safe_load(text) or {}, sha256(text)


def release_apps(release_id, release):
    """Return (apps, eureka_components, dependency_ranges, platform_ref).

    apps is an ordered list of {name, version, required}: required apps first.
    """
    ref = release.get("platformRef")
    if not ref:
        raise ResolveError(f"releases/{release_id}.yaml needs platformRef, a platform-lsp tag")
    url = f"{RAW}/folio-org/platform-lsp/{ref}/platform-descriptor.json"
    text = fetch(url)
    if text is None:
        raise ResolveError(f"{url} not found; does platform-lsp tag {ref} have a platform-descriptor.json?")
    pd = json.loads(text)
    required = pd["applications"]["required"]
    optional = {a["name"]: a for a in pd["applications"].get("optional", [])}
    wanted = release.get("optionalApps") or []
    unknown = [n for n in wanted if n not in optional]
    if unknown:
        raise ResolveError(f"optionalApps not in the {ref} platform-descriptor: {', '.join(unknown)}")

    apps = [{"name": a["name"], "version": str(a["version"]), "required": True} for a in required]
    apps += [{"name": n, "version": str(optional[n]["version"]), "required": False} for n in wanted]
    for extra in release.get("extraApps") or []:
        if "descriptor" in extra:
            raise ResolveError(f"extraApps: {extra['name']} has a descriptor: key; commit the file as "
                               f"releases/descriptors/{extra['name']}-{extra['version']}.json instead")
        if any(a["name"] == extra["name"] for a in apps):
            raise ResolveError(f"extraApps: {extra['name']} is already in the platform-descriptor")
        apps.append({"name": extra["name"], "version": str(extra["version"]), "required": False})
    components = {c["name"]: str(c["version"]) for c in pd.get("eureka-components", [])}
    return apps, components, dict(pd.get("dependencies") or {}), ref


def app_descriptor(name, version):
    """Return (descriptor, raw_text, source) for an app, from git only."""
    committed = ROOT / "releases" / "descriptors" / f"{name}-{version}.json"
    if committed.exists():
        text, source = committed.read_text(), f"committed:{rel(committed)}"
    else:
        text = source = None
        for filename in DESCRIPTOR_FILES:
            text = fetch(f"{RAW}/folio-org/{name}/v{version}/{filename}")
            if text is not None:
                source = f"github:folio-org/{name}@v{version}/{filename}"
                break
        if text is None:
            raise ResolveError(
                f"{name} v{version}: no {' or '.join(DESCRIPTOR_FILES)} at the tag; "
                f"commit one as {rel(committed)}")
    d = json.loads(text)
    if d.get("name") != name or str(d.get("version")) != version:
        raise ResolveError(f"{source} is {d.get('name')} {d.get('version')}, expected {name} {version}")
    return d, text, source


# ---------------------------------------------------------------- overrides

def apply_module_overrides(release, descriptors):
    """Patch overridden module versions into the app descriptors (in memory).

    overrides.modules maps a module to a version, or to {version, from}. `from` names an
    app release (e.g. app-platform-complete-2.5.19) whose descriptor in git carries that
    module version; its module entry and moduleDescriptor replace the old ones. Returns
    {module: source} for the lock.
    """
    applied = {}
    for module, spec in ((release.get("overrides") or {}).get("modules") or {}).items():
        spec = spec if isinstance(spec, dict) else {"version": spec}
        version = str(spec["version"])
        owners = [a for a, d in descriptors.items() if any(m["name"] == module for m in d["modules"])]
        if not owners:
            raise ResolveError(f"overrides.modules: {module} is in no app of this release")
        for app in owners:
            d = descriptors[app]
            entry = next(m for m in d["modules"] if m["name"] == module)
            if entry["version"] == version:
                applied[module] = "already in descriptor"
                continue
            source_app = spec.get("from")
            if not source_app:
                raise ResolveError(
                    f"overrides.modules: {module} {version} differs from {app}'s {entry['version']}; "
                    f"add `from: <app>-<version>`, an app release that ships {module} {version}")
            src_name, _, src_version = source_app.rpartition("-")
            src, _, src_source = app_descriptor(src_name, src_version)
            new_id = f"{module}-{version}"
            new_entry = next((m for m in src["modules"] if entry_id(m) == new_id), None)
            new_md = next((m for m in src.get("moduleDescriptors", []) if m["id"] == new_id), None)
            if not new_entry or not new_md:
                raise ResolveError(f"overrides.modules: {src_source} has no {new_id}")
            old_id = entry_id(entry)
            d["modules"] = [copy.deepcopy(new_entry) if entry_id(m) == old_id else m for m in d["modules"]]
            d["moduleDescriptors"] = [copy.deepcopy(new_md) if m["id"] == old_id else m
                                      for m in d.get("moduleDescriptors", [])]
            applied[module] = src_source
    return applied


def apply_component_overrides(release, components):
    """Apply overrides.eurekaComponents (e.g. a security patch newer than the release ships).

    Changes `components` in place and returns {name: "replaces <version>"} for the lock.
    """
    applied = {}
    for name, version in ((release.get("overrides") or {}).get("eurekaComponents") or {}).items():
        if name not in components:
            raise ResolveError(f"overrides.eurekaComponents: {name} is not an eureka component of this release")
        applied[name] = f"replaces {components[name]}"
        components[name] = str(version)
    return applied


# ---------------------------------------------------------------- chart versions

def charts_from_index(names, ref):
    """Latest released chart versions in the fork's gh-pages index.yaml at `ref` (a commit SHA)."""
    url = f"{RAW}/{CHART_GIT_REPO}/{ref}/index.yaml"
    text = fetch(url)
    if text is None:
        raise ResolveError(f"{url} not found")
    entries = (yaml.safe_load(text) or {}).get("entries", {})
    found, missing = {}, []
    for name in names:
        versions = [str(e["version"]) for e in entries.get(name, []) if version_key(str(e["version"]))]
        if not versions:
            missing.append(name)
        else:
            found[name] = max(versions, key=version_key)
    if missing:
        raise ResolveError(f"no chart in {CHART_GIT_REPO}@{ref} for: {', '.join(missing)}")
    return found


def gh_pages_sha(previous_lock, refresh, pins_lock):
    """The gh-pages commit to read charts at.

    Reruns reuse the namespace's own lock, so they're stable. --pins-from takes another
    namespace's commit, so a promotion gets exactly what that namespace runs. Only
    --refresh-charts reads the current head.
    """
    if pins_lock is not None:
        sha = (pins_lock.get("charts") or {}).get("ref")
        if not sha:
            raise ResolveError(f"{pins_lock.get('namespace')}'s lock has no gh-pages commit to reuse")
        return sha
    old = ((previous_lock or {}).get("charts") or {}).get("ref")
    if old and not refresh:
        return old
    sha = fetch(f"https://api.github.com/repos/{CHART_GIT_REPO}/commits/gh-pages",
                accept="application/vnd.github.sha")
    if not sha:
        raise ResolveError(f"could not read the gh-pages head of {CHART_GIT_REPO}")
    return sha.strip()


# ---------------------------------------------------------------- resolve one namespace

def trim(descriptor, exclude):
    """Drop excluded backend and UI modules, and their module descriptors, matched by name."""
    d = copy.deepcopy(descriptor)
    for list_key, md_key in (("modules", "moduleDescriptors"), ("uiModules", "uiModuleDescriptors")):
        if list_key not in d:
            continue
        dropped = {entry_id(m) for m in d[list_key] if m["name"] in exclude}
        d[list_key] = [m for m in d[list_key] if entry_id(m) not in dropped]
        if md_key in d:
            d[md_key] = [m for m in d[md_key] if m["id"] not in dropped]
    return d


def check_descriptor_unchanged(name, entry, previous_lock):
    """Fail if a descriptor at the same version and source has different content than the lock recorded."""
    before = ((previous_lock or {}).get("applications") or {}).get(name)
    if before and before.get("version") == entry["version"] and before.get("source") == entry["source"] \
            and before.get("sha256") != entry["sha256"]:
        raise ResolveError(f"{name} {entry['version']}: {entry['source']} has changed since the lock was "
                           f"written (SHA-256 {before.get('sha256')} -> {entry['sha256']}); check upstream "
                           f"before accepting it, then delete the app's entry from the lock and rerun")


def resolve(ns, refresh_charts=False, pins_from=None):
    if not uses_release_model(ns):
        raise ResolveError(f"{ns}/release.yaml not found")
    settings = resolved_settings(namespace_settings(ns))
    release_id = settings["release"]
    previous_lock = read_lock(ns)
    pins_lock = None
    if pins_from:
        if pins_from == ns:
            raise ResolveError("--pins-from names the namespace being resolved")
        pins_lock = read_lock(pins_from)
        if pins_lock is None:
            raise ResolveError(f"--pins-from: {pins_from}/{LOCK_FILE} not found")

    release, release_sha = load_release(release_id)
    apps, components, dependencies, platform_ref = release_apps(release_id, release)
    component_overrides = apply_component_overrides(release, components)

    exclude_apps, exclude_modules = set(settings["exclude"]), set(settings["excludeModules"])
    unknown_apps = exclude_apps - {a["name"] for a in apps}
    if unknown_apps:
        raise ResolveError(f"{ns}: exclude names apps not in {release_id}: {', '.join(sorted(unknown_apps))}")

    # 1. every app's descriptor, then the release's module overrides
    descriptors, app_lock = {}, {}
    for a in apps:
        d, text, source = app_descriptor(a["name"], a["version"])
        descriptors[a["name"]] = d
        app_lock[a["name"]] = {"version": a["version"], "id": d["id"], "required": a["required"],
                               "source": source, "sha256": sha256(text)}
        check_descriptor_unchanged(a["name"], app_lock[a["name"]], previous_lock)
    module_overrides = apply_module_overrides(release, descriptors)

    known_modules = {m["name"] for d in descriptors.values() for k in ("modules", "uiModules")
                     for m in d.get(k, [])}
    unknown_modules = exclude_modules - known_modules
    if unknown_modules:
        raise ResolveError(f"{ns}: excludeModules names modules not in {release_id}: "
                           f"{', '.join(sorted(unknown_modules))}")

    # 2. module versions over the whole release (a module in two apps must agree on its version),
    # then a map of only what this namespace deploys; the first app that ships a module owns it
    release_versions, modules, ui_modules = {}, {}, {}
    for a in apps:
        d = descriptors[a["name"]]
        for m in d["modules"]:
            name = m["name"]
            prev = release_versions.setdefault(name, (m["version"], a["name"]))
            if prev[0] != m["version"]:
                raise ResolveError(f"{name} is {prev[0]} in {prev[1]} but {m['version']} in {a['name']}")
            if a["name"] in exclude_apps or name in exclude_modules or name in modules:
                continue
            edge = name.startswith("edge-")
            modules[name] = {
                "version": m["version"], "app": a["name"], "appId": d["id"],
                "type": "edge" if edge else "module",
                "tier": "edge" if edge else ("required" if a["required"] else "optional"),
            }
            if name in module_overrides:
                modules[name]["override"] = module_overrides[name]
        if a["name"] not in exclude_apps:
            for m in d.get("uiModules", []):
                if m["name"] not in exclude_modules:
                    ui_modules.setdefault(m["name"], {"version": m["version"], "app": a["name"]})
    release_modules = set(release_versions)

    # 3. chart versions for the modules deployed here, the mgr-* components and Stripes
    mgr = sorted(c for c in components if c.startswith("mgr-"))
    sha = gh_pages_sha(previous_lock, refresh_charts, pins_lock)
    charts = charts_from_index(sorted(modules) + mgr + [STRIPES_CHART], sha)
    chart_overrides = {k: str(v) for k, v in ((release.get("overrides") or {}).get("charts") or {}).items()}
    unknown = set(chart_overrides) - release_modules - set(mgr) - {STRIPES_CHART}
    if unknown:
        raise ResolveError(f"overrides.charts: unknown charts {', '.join(sorted(unknown))}")
    charts.update({k: v for k, v in chart_overrides.items() if k in charts})
    for name, m in modules.items():
        m["chartVersion"] = charts[name]
    component_lock = {}
    for name, version in components.items():
        component_lock[name] = {"version": version}
        if name in component_overrides:
            component_lock[name]["override"] = component_overrides[name]
        if name in charts:
            component_lock[name]["chartVersion"] = charts[name]

    # 4. this namespace's descriptors, and the modules it would drop or add
    files = {f"{app}.json": json.dumps(trim(d, exclude_modules), indent=2, ensure_ascii=False) + "\n"
             for app, d in descriptors.items() if app not in exclude_apps}
    module_dir = ROOT / ns / "modules"
    existing = {p.name for p in module_dir.iterdir()
                if p.is_dir() and p.name.startswith(("mod-", "edge-"))} if module_dir.is_dir() else set()
    dropped, added = sorted(existing - set(modules)), sorted(set(modules) - existing)
    if added:
        print(f"{ns}: would ADD {len(added)} module(s): {', '.join(added)}")
    if dropped:
        raise ResolveError(
            f"{ns}: would DROP {len(dropped)} module(s): {', '.join(dropped)}\n"
            f"If that's intended, delete {ns}/modules/<module>/ for each one (a module that's still in "
            f"{release_id} also goes in excludeModules). Otherwise add the app that's missing.")
    if not added:
        print(f"{ns}: {len(modules)} modules, the same set as {ns}/modules/")

    # 5. write everything, only once every check has passed
    lock = {
        "namespace": ns,
        **settings,
        "releaseFile": {"path": rel(release_file(release_id)), "sha256": release_sha},
        "platformRef": platform_ref,
        "applications": {k: v for k, v in app_lock.items() if k not in exclude_apps},
        "modules": modules,
        "uiModules": ui_modules,
        "eurekaComponents": component_lock,
        "stripes": {"chart": STRIPES_CHART, "chartVersion": charts[STRIPES_CHART]},
        "dependencies": dependencies,
        "charts": {"repoURL": CHART_REPO_URL, "source": f"{CHART_GIT_REPO} gh-pages", "ref": sha},
    }
    header = (f"# Generated by resolve_release.py -n {ns} from {ns}/release.yaml and "
              f"releases/{release_id}.yaml. Don't edit.\n")
    (ROOT / ns / LOCK_FILE).write_text(header + yaml.safe_dump(lock, sort_keys=True, default_flow_style=False))
    print(f"wrote {ns}/{LOCK_FILE}: {release_id}, {len(modules)} modules")

    out = ROOT / ns / "descriptors"
    out.mkdir(exist_ok=True)
    for stale in out.glob("*.json"):
        if stale.name not in files:
            stale.unlink()
    for filename, text in files.items():
        (out / filename).write_text(text)
    print(f"wrote {ns}/descriptors/: {len(files)} apps")


# ---------------------------------------------------------------- status

def status():
    """Report, for every namespace on the model, whether its lock is current. Never fails."""
    pins = {}
    for ns in NAMESPACES:
        if not uses_release_model(ns):
            continue
        settings, lock = resolved_settings(namespace_settings(ns)), read_lock(ns)
        if lock is None:
            print(f"{ns}: not resolved; run resolve_release.py -n {ns}")
            continue
        if {k: lock.get(k) for k in settings} != settings:
            print(f"{ns}: {ns}/release.yaml changed since the lock was written; run resolve_release.py -n {ns}")
            continue
        path = release_file(settings["release"])
        current = sha256(path.read_text()) if path.exists() else None
        if current != (lock.get("releaseFile") or {}).get("sha256"):
            print(f"{ns}: behind releases/{settings['release']}.yaml; resolve it in its own pull request "
                  f"when it should get the change")
        else:
            print(f"{ns}: up to date with releases/{settings['release']}.yaml")
        pins.setdefault(settings["release"], {})[ns] = (lock.get("charts") or {}).get("ref")
    for release_id, by_ns in pins.items():
        if len(set(by_ns.values())) > 1:
            print(f"{release_id}: namespaces read charts at different gh-pages commits: "
                  + ", ".join(f"{ns} {(ref or '?')[:7]}" for ns, ref in by_ns.items()))


def main():
    parser = argparse.ArgumentParser(prog="resolve_release.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("-n", "--namespace", choices=NAMESPACES,
                        help="the namespace to resolve; only its files are written")
    target.add_argument("--status", action="store_true",
                        help="report which namespaces' locks are behind their release file, and write nothing")
    pins = parser.add_mutually_exclusive_group()
    pins.add_argument("--refresh-charts", action="store_true",
                      help="read charts at the fork's current gh-pages head instead of the commit in the lock")
    pins.add_argument("--pins-from", metavar="NAMESPACE", choices=NAMESPACES,
                      help="read charts at the gh-pages commit another namespace's lock uses (a promotion)")
    args = parser.parse_args()
    if args.status:
        if args.refresh_charts or args.pins_from:
            parser.error("--status writes nothing, so it takes no other options")
        status()
        return
    try:
        resolve(args.namespace, args.refresh_charts, args.pins_from)
    except ResolveError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
