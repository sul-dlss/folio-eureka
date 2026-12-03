#!/usr/bin/env python3
"""Resolve a FOLIO release into a lock file and per-namespace descriptors.

Reads releases/<id>/release.yaml and writes:
  releases/<id>/release.lock.yaml   every module's version, app, tier and chart version
  releases/<id>/descriptors/*.json  each app's descriptor as fetched from its GitHub tag
  <ns>/descriptors/<app>.json       for each namespace whose <ns>/release.yaml names this
                                    release: the descriptor minus that namespace's excludes

See "Releases and the lock file" in ApplicationSet Model for FOLIO:
https://docs.google.com/document/d/12-kTDDKl5Vm3-FO13JugdyuqIZ4YJEbY_Lf7VSfG4fI/edit

Descriptors come only from files checked into git, tried in this order:
  1. a committed file named by the app's `descriptor:` key in release.yaml
  2. application.lock.json at the app repo's v<version> tag
  3. application-descriptor.json at that tag (the Sunflower-era name)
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


# ---------------------------------------------------------------- release inputs

def load_release(release_id):
    path = ROOT / "releases" / release_id / "release.yaml"
    if not path.exists():
        raise ResolveError(f"{rel(path)} not found")
    return yaml.safe_load(path.read_text()) or {}


def release_apps(release_id, release):
    """Return (apps, eureka_components, dependency_ranges, platform_ref).

    apps is an ordered list of {name, version, required, descriptor}: required apps first.
    """
    ref = release.get("platformRef")
    if not ref:
        apps = [
            {"name": a["name"], "version": str(a["version"]), "required": bool(a.get("required")),
             "descriptor": a.get("descriptor")}
            for a in release.get("apps") or []
        ]
        if not apps:
            raise ResolveError(f"{release_id}: release.yaml needs platformRef or apps")
        components = {k: str(v) for k, v in (release.get("eurekaComponents") or {}).items()}
        return apps, components, {}, None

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

    apps = [{"name": a["name"], "version": str(a["version"]), "required": True, "descriptor": None}
            for a in required]
    apps += [{"name": n, "version": str(optional[n]["version"]), "required": False, "descriptor": None}
             for n in wanted]
    for extra in release.get("extraApps") or []:
        if any(a["name"] == extra["name"] for a in apps):
            raise ResolveError(f"extraApps: {extra['name']} is already in the platform-descriptor")
        apps.append({"name": extra["name"], "version": str(extra["version"]), "required": False,
                     "descriptor": extra.get("descriptor")})
    components = {c["name"]: str(c["version"]) for c in pd.get("eureka-components", [])}
    return apps, components, dict(pd.get("dependencies") or {}), ref


def app_descriptor(name, version, committed=None):
    """Return (descriptor, raw_text, source) for an app, from git only."""
    if committed:
        path = ROOT / committed
        if not path.exists():
            raise ResolveError(f"{name}: descriptor {committed} not found")
        text, source = path.read_text(), f"committed:{committed}"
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
                f"commit one and point the app's `descriptor:` key at it")
    d = json.loads(text)
    if d.get("name") != name or str(d.get("version")) != version:
        raise ResolveError(f"{source} is {d.get('name')} {d.get('version')}, expected {name} {version}")
    return d, text, source


# ---------------------------------------------------------------- module overrides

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

def charts_from_applications(names):
    """Chart versions from today's <ns>/modules/<m>/application.yaml files.

    Used only by releases with chartsFromApplications (R1-2025-csp-7), whose lock lets a
    namespace adopt the ApplicationSet model at what it already runs. The lock is shared by
    every namespace on the release and holds one chartVersion per module, so the namespaces
    must agree: if two ran different chart versions, the lock could match only one of them,
    and adopting the other would change its chart and roll the module out. When they
    disagree, align them (or give that namespace its own release) before adopting.
    """
    found = {}
    for name in names:
        seen = {}
        for ns in NAMESPACES:
            path = ROOT / ns / "modules" / name / "application.yaml"
            if not path.exists():
                continue
            spec = (yaml.safe_load(path.read_text()) or {}).get("spec", {})
            sources = spec.get("sources") or [spec.get("source") or {}]
            charts = [s for s in sources if s.get("chart") == name]
            if charts:
                seen[ns] = str(charts[0]["targetRevision"])
        if not seen:
            raise ResolveError(f"{name}: no application.yaml with a {name} chart in any namespace")
        if len(set(seen.values())) > 1:
            raise ResolveError(f"{name}: namespaces disagree on the chart version: {seen}")
        found[name] = next(iter(seen.values()))
    return found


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


def gh_pages_sha(previous_lock, refresh):
    """Reuse the lock's gh-pages SHA so reruns are stable; look up the branch head only on refresh."""
    old = (previous_lock or {}).get("charts", {}).get("ref")
    if old and not refresh:
        return old
    sha = fetch(f"https://api.github.com/repos/{CHART_GIT_REPO}/commits/gh-pages",
                accept="application/vnd.github.sha")
    if not sha:
        raise ResolveError(f"could not read the gh-pages head of {CHART_GIT_REPO}")
    return sha.strip()


# ---------------------------------------------------------------- namespaces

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


def plan_namespace(ns, settings, descriptors, allow_drop):
    """Return ({filename: json text}, report lines, errors) for one namespace."""
    errors, report = [], []
    exclude_apps = set(settings.get("exclude") or [])
    exclude_modules = set(settings.get("excludeModules") or [])
    unknown_apps = exclude_apps - set(descriptors)
    if unknown_apps:
        errors.append(f"{ns}: exclude names apps not in the release: {', '.join(sorted(unknown_apps))}")
    known_modules = {m["name"] for d in descriptors.values() for k in ("modules", "uiModules")
                     for m in d.get(k, [])}
    unknown_modules = exclude_modules - known_modules
    if unknown_modules:
        errors.append(f"{ns}: excludeModules names modules not in the release: "
                      f"{', '.join(sorted(unknown_modules))}")

    files, deployed = {}, set()
    for app, d in descriptors.items():
        if app in exclude_apps:
            continue
        t = trim(d, exclude_modules)
        deployed |= {m["name"] for m in t["modules"]}
        files[f"{app}.json"] = json.dumps(t, indent=2, ensure_ascii=False) + "\n"

    existing = {p.name for p in (ROOT / ns / "modules").iterdir()
                if p.is_dir() and p.name.startswith(("mod-", "edge-"))}
    dropped, added = sorted(existing - deployed), sorted(deployed - existing)
    if dropped:
        report.append(f"{ns}: would DROP {len(dropped)} module(s): {', '.join(dropped)}")
        if not allow_drop:
            errors.append(f"{ns}: modules would be dropped (pass --allow-drop if that's intended)")
    if added:
        report.append(f"{ns}: would ADD {len(added)} module(s): {', '.join(added)}")
    if not dropped and not added:
        report.append(f"{ns}: {len(deployed)} modules, same set as {ns}/modules/")
    return files, report, errors


# ---------------------------------------------------------------- main

def resolve(release_id, allow_drop=False, refresh_charts=False):
    release_dir = ROOT / "releases" / release_id
    lock_path = release_dir / "release.lock.yaml"
    previous_lock = yaml.safe_load(lock_path.read_text()) if lock_path.exists() else None
    release = load_release(release_id)
    apps, components, dependencies, platform_ref = release_apps(release_id, release)
    component_overrides = apply_component_overrides(release, components)

    # 1. descriptors
    descriptors, raw, app_lock = {}, {}, {}
    for a in apps:
        d, text, source = app_descriptor(a["name"], a["version"], a["descriptor"])
        descriptors[a["name"]], raw[a["name"]] = d, text
        stored = a["descriptor"] or rel(release_dir / "descriptors" / f"{a['name']}.json")
        app_lock[a["name"]] = {
            "version": a["version"], "id": d["id"], "required": a["required"], "source": source,
            "descriptor": stored, "sha256": hashlib.sha256(text.encode()).hexdigest(),
        }

    # 2. overrides, then a flat module map; a module in two apps must agree on its version
    module_overrides = apply_module_overrides(release, descriptors)
    modules, ui_modules = {}, {}
    for a in apps:
        d = descriptors[a["name"]]
        for m in d["modules"]:
            prev = modules.get(m["name"])
            if prev and prev["version"] != m["version"]:
                raise ResolveError(f"{m['name']} is {prev['version']} in {prev['app']} "
                                   f"but {m['version']} in {a['name']}")
            if prev:
                continue
            name = m["name"]
            edge = name.startswith("edge-")
            modules[name] = {
                "version": m["version"], "app": a["name"], "appId": d["id"],
                "type": "edge" if edge else "module",
                "tier": "edge" if edge else ("required" if a["required"] else "optional"),
            }
            if name in module_overrides:
                modules[name]["override"] = module_overrides[name]
        for m in d.get("uiModules", []):
            ui_modules.setdefault(m["name"], {"version": m["version"], "app": a["name"]})

    # 3. chart versions, for modules, the mgr-* components and Stripes (all from the fork).
    # With chartsFromApplications there's no Stripes chart: it isn't a module application.yaml,
    # and the namespaces don't agree on it (stage runs an older platform-complete chart).
    chart_names = sorted(modules) + sorted(c for c in components if c.startswith("mgr-"))
    if release.get("chartsFromApplications"):
        charts = charts_from_applications(chart_names)
        charts_meta = {"repoURL": CHART_REPO_URL, "source": "application.yaml"}
    else:
        sha = gh_pages_sha(previous_lock, refresh_charts)
        charts = charts_from_index(chart_names + [STRIPES_CHART], sha)
        charts_meta = {"repoURL": CHART_REPO_URL, "source": f"{CHART_GIT_REPO} gh-pages", "ref": sha}
    chart_overrides = (release.get("overrides") or {}).get("charts") or {}
    unknown = set(chart_overrides) - set(charts)
    if unknown:
        raise ResolveError(f"overrides.charts: unknown charts {', '.join(sorted(unknown))}")
    charts.update({k: str(v) for k, v in chart_overrides.items()})
    for name, m in modules.items():
        m["chartVersion"] = charts[name]
    component_lock = {}
    for name, version in components.items():
        component_lock[name] = {"version": version}
        if name in component_overrides:
            component_lock[name]["override"] = component_overrides[name]
        if name in charts:
            component_lock[name]["chartVersion"] = charts[name]
    stripes = {"chart": STRIPES_CHART, "chartVersion": charts[STRIPES_CHART]} if STRIPES_CHART in charts else None

    # 4. namespaces that run this release
    ns_plans, report, errors = {}, [], []
    for ns in NAMESPACES:
        path = ROOT / ns / "release.yaml"
        if not path.exists():
            continue
        settings = yaml.safe_load(path.read_text()) or {}
        if settings.get("release") != release_id:
            continue
        files, ns_report, ns_errors = plan_namespace(ns, settings, descriptors, allow_drop)
        ns_plans[ns] = files
        report += ns_report
        errors += ns_errors
    for line in report:
        print(line)
    if errors:
        raise ResolveError("\n".join(errors))

    # 5. write everything, only once every check has passed
    (release_dir / "descriptors").mkdir(parents=True, exist_ok=True)
    for a in apps:
        if not a["descriptor"]:
            (release_dir / "descriptors" / f"{a['name']}.json").write_text(raw[a["name"]])
    lock = {
        "release": release_id,
        "platformRef": platform_ref,
        "applications": app_lock,
        "modules": modules,
        "uiModules": ui_modules,
        "eurekaComponents": component_lock,
        "stripes": stripes,
        "dependencies": dependencies,
        "charts": charts_meta,
    }
    header = f"# Generated by resolve_release.py from releases/{release_id}/release.yaml. Don't edit.\n"
    lock_path.write_text(header + yaml.safe_dump(lock, sort_keys=True, default_flow_style=False))
    print(f"wrote {rel(lock_path)}: {len(apps)} apps, {len(modules)} modules")

    for ns, files in ns_plans.items():
        out = ROOT / ns / "descriptors"
        out.mkdir(exist_ok=True)
        for stale in out.glob("*.json"):
            if stale.name not in files:
                stale.unlink()
        for filename, text in files.items():
            (out / filename).write_text(text)
        print(f"wrote {ns}/descriptors/: {len(files)} apps")


def main():
    parser = argparse.ArgumentParser(prog="resolve_release.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("release", help="release id, a directory under releases/ (e.g. R1-2025-csp-11)")
    parser.add_argument("--allow-drop", action="store_true",
                        help="allow a namespace to lose modules it deploys today")
    parser.add_argument("--refresh-charts", action="store_true",
                        help="re-read the fork's gh-pages head instead of the SHA in the existing lock")
    args = parser.parse_args()
    try:
        resolve(args.release, args.allow_drop, args.refresh_charts)
    except ResolveError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
