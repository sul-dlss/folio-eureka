#!/usr/bin/env python3
"""Check the generated files of a namespace on the ApplicationSet model, and render its Applications.

    python check_namespace.py schema -n folio-dev
    python check_namespace.py render -n folio-dev --out render/folio-dev [--root <checkout>]
    python check_namespace.py checks -n folio-dev --rendered render/folio-dev
    python check_namespace.py diff --base render-base/folio-dev --head render/folio-dev

schema   Every module.yaml, component.yaml and dependency.yaml has the keys the ApplicationSet
         templates in <ns>/argocd/ use (they run with missingkey=error), a tier and type that
         RollingSync knows, and value files that exist. The root app and the three
         ApplicationSets exist, and they and every infrastructure Application carry Prune=false.
render   Renders each Application as Argo CD would: `helm template` with the Application's name
         as the release name and its value files in order, `kubectl kustomize` for a path with a
         kustomization.yaml, or the YAML files in a plain directory. Writes one file per
         Application, with its documents sorted, so two renders can be diffed.
checks   On the rendered output: no container has two env entries with the same name, and every
         module's sidecar is a native sidecar (a warning only). On the value files: no list-valued
         key is set in more than one of a module's value files, because Helm replaces lists whole.
diff     Compares two renders and writes a Markdown summary, plus the full diff to --out.

Exits 1 when a check fails. render needs helm and kubectl. Run in CI by the Regenerate workflow;
see "CI checks" in ApplicationSet Model for FOLIO:
https://docs.google.com/document/d/12-kTDDKl5Vm3-FO13JugdyuqIZ4YJEbY_Lf7VSfG4fI/edit
"""
import argparse
import difflib
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from resolve_release import CHART_REPO_URL, NAMESPACES

MODULE_KEYS = {"name", "moduleVersion", "chartVersion", "type", "tier", "folioApp", "folioAppVersion",
               "folioRelease", "valueFiles", "extraManifestsPath"}
COMPONENT_KEYS = {"name", "descriptorName", "version", "repoURL", "chart", "chartVersion", "skipCrds",
                  "folioRelease", "valueFiles", "extraManifestsPath"}
DEPENDENCY_KEYS = {"name", "descriptorName", "repoURL", "chart", "chartVersion", "skipCrds", "valueFiles",
                   "extraManifestsPath"}
KINDS = {"modules": ("module.yaml", MODULE_KEYS), "components": ("component.yaml", COMPONENT_KEYS),
         "dependencies": ("dependency.yaml", DEPENDENCY_KEYS)}
TIERS = {"required", "optional", "edge", "ui"}
TYPE_FOR_TIER = {"required": "module", "optional": "module", "edge": "edge", "ui": "ui"}
VALUES_PREFIX = "$values/"
REQUIRED_ARGOCD = ["root-app.yaml", "applications-appset.yaml", "components-appset.yaml", "dependencies-appset.yaml"]


class Errors:
    def __init__(self):
        self.errors, self.warnings = [], []

    def error(self, msg):
        self.errors.append(msg)
        print(f"error: {msg}")

    def warn(self, msg):
        self.warnings.append(msg)
        print(f"warning: {msg}")

    def exit(self):
        print(f"{len(self.errors)} error(s), {len(self.warnings)} warning(s)")
        sys.exit(1 if self.errors else 0)


def generated_files(root, ns):
    """Yield (kind, path, data) for every module.yaml, component.yaml and dependency.yaml."""
    for kind, (filename, _) in KINDS.items():
        for path in sorted((root / ns / kind).glob(f"*/{filename}")):
            yield kind, path, yaml.safe_load(path.read_text()) or {}


def value_file_path(root, entry):
    return root / entry[len(VALUES_PREFIX):]


# ---------------------------------------------------------------- schema

def schema(root, ns):
    errs = Errors()
    count = 0
    for kind, path, data in generated_files(root, ns):
        count += 1
        where = path.relative_to(root)
        keys = KINDS[kind][1]
        missing, extra = keys - set(data), set(data) - keys
        if missing:
            errs.error(f"{where}: missing {', '.join(sorted(missing))} (the ApplicationSet template fails "
                       f"on a missing key)")
        if extra:
            errs.warn(f"{where}: keys the ApplicationSet doesn't use: {', '.join(sorted(extra))}")
        for key in sorted(keys & set(data) - {"extraManifestsPath", "valueFiles", "skipCrds"}):
            if data[key] in (None, ""):
                errs.error(f"{where}: {key} is empty")
        if data.get("name") != path.parent.name:
            errs.error(f"{where}: name is {data.get('name')!r}, but the folder is {path.parent.name}")
        if "skipCrds" in keys and not isinstance(data.get("skipCrds"), bool):
            errs.error(f"{where}: skipCrds must be true or false")
        if kind == "modules":
            tier = data.get("tier")
            if tier not in TIERS:
                errs.error(f"{where}: tier {tier!r} isn't one of {', '.join(sorted(TIERS))}; RollingSync "
                           f"would never sync it")
            elif data.get("type") != TYPE_FOR_TIER[tier]:
                errs.error(f"{where}: type {data.get('type')!r} doesn't fit tier {tier} "
                           f"(expected {TYPE_FOR_TIER[tier]})")
        files = data.get("valueFiles")
        if not isinstance(files, list) or not files:
            errs.error(f"{where}: valueFiles must be a non-empty list")
            files = []
        for entry in files:
            if not isinstance(entry, str) or not entry.startswith(VALUES_PREFIX):
                errs.error(f"{where}: value file {entry!r} doesn't start with {VALUES_PREFIX}")
            elif not value_file_path(root, entry).is_file():
                errs.error(f"{where}: value file {entry} doesn't exist")
        extra_path = data.get("extraManifestsPath")
        if extra_path and not (root / extra_path / "kustomization.yaml").is_file():
            errs.error(f"{where}: extraManifestsPath {extra_path} has no kustomization.yaml")
    if not count:
        errs.error(f"{ns}: no module.yaml, component.yaml or dependency.yaml found")
    check_argocd(root, ns, errs)
    print(f"{ns}: checked {count} files")
    errs.exit()


def check_argocd(root, ns, errs):
    """The root app and the ApplicationSets exist, and nothing the root app manages can be pruned.

    A hand sync of the root app with Prune ticked would delete whatever is missing from git, so the
    root app, the sets and every infrastructure Application carry Prune=false.
    """
    argocd = root / ns / "argocd"
    required = [argocd / f for f in REQUIRED_ARGOCD]
    for path in required:
        if not path.is_file():
            errs.error(f"{path.relative_to(root)} is missing; the namespace's root app or an ApplicationSet "
                       f"would be lost (delete one on purpose with kubectl, as in the README)")
    for path in [p for p in required if p.is_file()] + sorted((argocd / "infrastructure").glob("*.yaml")):
        doc = yaml.safe_load(path.read_text()) or {}
        options = ((doc.get("metadata") or {}).get("annotations") or {}).get("argocd.argoproj.io/sync-options", "")
        if "Prune=false" not in [o.strip() for o in str(options).split(",")]:
            errs.error(f"{path.relative_to(root)}: needs the annotation argocd.argoproj.io/sync-options: "
                       f"Prune=false, so a root app sync with Prune ticked can't delete it")


# ---------------------------------------------------------------- render

def applications(root, ns):
    """Return {Application name: [source, ...]} for everything the namespace deploys from git.

    A source is {"helm": {repoURL, chart, version, valueFiles, skipCrds}} or {"path": <repo path>}.
    """
    apps = {}
    for kind, path, data in generated_files(root, ns):
        helm = {"repoURL": CHART_REPO_URL if kind == "modules" else data.get("repoURL"),
                "chart": data.get("name") if kind == "modules" else data.get("chart"),
                "version": str(data.get("chartVersion")),
                "valueFiles": data.get("valueFiles") or [],
                "skipCrds": bool(data.get("skipCrds", False))}
        sources = [{"helm": helm}]
        if data.get("extraManifestsPath"):
            sources.append({"path": data["extraManifestsPath"]})
        apps[data["name"]] = sources
    for path in sorted((root / ns / "argocd" / "infrastructure").glob("*.yaml")):
        app = yaml.safe_load(path.read_text())
        spec = app.get("spec", {})
        sources = []
        for s in spec.get("sources") or [spec.get("source")]:
            if s.get("chart"):
                h = s.get("helm") or {}
                sources.append({"helm": {"repoURL": s["repoURL"], "chart": s["chart"],
                                         "version": str(s["targetRevision"]),
                                         "valueFiles": h.get("valueFiles") or [],
                                         "skipCrds": bool(h.get("skipCrds", False))}})
            elif s.get("path"):
                sources.append({"path": s["path"]})
        apps[app["metadata"]["name"]] = sources
    return apps


class Helm:
    """helm with its own config and cache, so it never touches the user's helm repositories."""

    def __init__(self, home):
        self.env = dict(os.environ, HELM_CONFIG_HOME=str(home / "config"),
                        HELM_CACHE_HOME=str(home / "cache"), HELM_DATA_HOME=str(home / "data"))
        self.charts = home / "charts"
        self.repos = {}

    def run(self, args):
        return subprocess.run(["helm", *args], env=self.env, capture_output=True, text=True)

    def chart(self, repo, chart, version):
        """Return the path of the chart's .tgz, downloading it once."""
        alias = self.repos.get(repo)
        if alias is None:
            alias = "r" + hashlib.sha256(repo.encode()).hexdigest()[:10]
            r = self.run(["repo", "add", alias, repo])
            if r.returncode:
                raise RuntimeError(f"helm repo add {repo}: {r.stderr.strip()}")
            self.repos[repo] = alias
        dest = self.charts / alias
        tgz = dest / f"{chart}-{version}.tgz"
        if not tgz.exists():
            dest.mkdir(parents=True, exist_ok=True)
            r = self.run(["pull", f"{alias}/{chart}", "--version", version, "--destination", str(dest)])
            if r.returncode:
                raise RuntimeError(f"helm pull {chart} {version} from {repo}: {r.stderr.strip()}")
        return tgz

    def template(self, name, ns, tgz, value_files, skip_crds):
        args = ["template", name, str(tgz), "--namespace", ns]
        if not skip_crds:
            args.append("--include-crds")
        for f in value_files:
            args += ["-f", str(f)]
        r = self.run(args)
        if r.returncode:
            raise RuntimeError(r.stderr.strip())
        return r.stdout


def path_source(root, path):
    d = root / path
    if (d / "kustomization.yaml").is_file():
        r = subprocess.run(["kubectl", "kustomize", str(d)], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"kubectl kustomize {path}: {r.stderr.strip()}")
        return r.stdout
    if not d.is_dir():
        raise RuntimeError(f"{path} doesn't exist")
    files = sorted(p for p in d.iterdir() if p.suffix in (".yaml", ".yml", ".json"))
    return "\n---\n".join(p.read_text() for p in files)


def normalize(text):
    """Parse every document and write them back sorted, so renders compare cleanly."""
    docs = [d for d in yaml.safe_load_all(text) if d]
    docs.sort(key=lambda d: (d.get("kind", ""), (d.get("metadata") or {}).get("namespace", ""),
                             (d.get("metadata") or {}).get("name", "")))
    return "".join("---\n" + yaml.safe_dump(d, sort_keys=True, default_flow_style=False) for d in docs)


def render(root, ns, out):
    errs = Errors()
    out.mkdir(parents=True, exist_ok=True)
    apps = applications(root, ns)
    with tempfile.TemporaryDirectory() as home:
        helm = Helm(Path(home))
        for name, sources in sorted(apps.items()):
            try:
                parts = []
                for s in sources:
                    if "helm" in s:
                        h = s["helm"]
                        values = [value_file_path(root, f) for f in h["valueFiles"]]
                        tgz = helm.chart(h["repoURL"], h["chart"], h["version"])
                        parts.append(helm.template(name, ns, tgz, values, h["skipCrds"]))
                    else:
                        parts.append(path_source(root, s["path"]))
                (out / f"{name}.yaml").write_text(normalize("\n---\n".join(parts)))
            except (RuntimeError, yaml.YAMLError) as e:
                errs.error(f"{name}: {e}")
    print(f"{ns}: rendered {len(apps) - len(errs.errors)} of {len(apps)} Applications into {out}")
    errs.exit()


# ---------------------------------------------------------------- checks

def pod_specs(doc):
    kind, spec = doc.get("kind"), doc.get("spec") or {}
    if kind in ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job"):
        yield (spec.get("template") or {}).get("spec") or {}
    elif kind == "CronJob":
        yield ((spec.get("jobTemplate") or {}).get("spec", {}).get("template") or {}).get("spec") or {}
    elif kind == "Pod":
        yield spec


def list_paths(data, prefix=()):
    """Yield the key path of every list-valued key in a values file."""
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, list):
                yield prefix + (str(k),)
            else:
                yield from list_paths(v, prefix + (str(k),))


def checks(root, ns, rendered):
    errs = Errors()
    module_types = {data["name"]: data.get("type") for kind, _, data in generated_files(root, ns)
                    if kind == "modules"}
    for path in sorted(rendered.glob("*.yaml")):
        app = path.stem
        for doc in yaml.safe_load_all(path.read_text()):
            if not doc:
                continue
            where = f"{app}: {doc.get('kind')} {(doc.get('metadata') or {}).get('name')}"
            for ps in pod_specs(doc):
                for c in (ps.get("initContainers") or []) + (ps.get("containers") or []):
                    names = [e.get("name") for e in c.get("env") or []]
                    dups = sorted({n for n in names if names.count(n) > 1})
                    if dups:
                        errs.error(f"{where}, container {c.get('name')}: env {', '.join(dups)} set more "
                                   f"than once (server-side apply in Argo CD fails on this)")
                if doc.get("kind") == "Deployment" and module_types.get(app) == "module":
                    native = [c for c in ps.get("initContainers") or []
                              if c.get("name") == "sidecar" and c.get("restartPolicy") == "Always"]
                    if not native:
                        errs.warn(f"{where}: the sidecar isn't a native sidecar (an init container with "
                                  f"restartPolicy: Always); check sidecarContainers.eureka.native")
    for kind, path, data in generated_files(root, ns):
        if kind != "modules":
            continue
        owners = {}
        for entry in data.get("valueFiles") or []:
            f = value_file_path(root, entry)
            if not f.is_file():
                continue
            for key in list_paths(yaml.safe_load(f.read_text()) or {}):
                owners.setdefault(key, []).append(entry[len(VALUES_PREFIX):])
        for key, files in sorted(owners.items()):
            if len(files) > 1:
                errs.error(f"{data['name']}: list {'.'.join(key)} is set in {', '.join(files)}; Helm keeps "
                           f"only the last one, so the earlier entries are dropped. Set it in one file.")
    errs.exit()


# ---------------------------------------------------------------- diff

def diff(base, head, out, summary):
    names = sorted({p.stem for p in base.glob("*.yaml")} | {p.stem for p in head.glob("*.yaml")})
    rows, full = [], []
    for name in names:
        a, b = base / f"{name}.yaml", head / f"{name}.yaml"
        old = a.read_text().splitlines(keepends=True) if a.exists() else []
        new = b.read_text().splitlines(keepends=True) if b.exists() else []
        if old == new:
            continue
        lines = list(difflib.unified_diff(old, new, f"base/{name}.yaml", f"head/{name}.yaml"))
        full += lines
        added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
        state = "added" if not old else "removed" if not new else "changed"
        rows.append(f"| {name} | {state} | +{added} / -{removed} |")
    if full:  # no file when nothing changes, so there's nothing to upload
        out.write_text("".join(full))
    with open(summary, "a") as s:
        if not rows:
            s.write("The rendered output doesn't change.\n")
            return
        s.write(f"{len(rows)} Application(s) render differently. The full diff is in the run's artifacts.\n\n"
                "| Application | | Lines |\n|---|---|---|\n" + "\n".join(rows) + "\n\n")
        shown = "".join(full[:300])
        s.write(f"<details><summary>First {min(len(full), 300)} lines of the diff</summary>\n\n"
                f"```diff\n{shown}```\n</details>\n")


def main():
    parser = argparse.ArgumentParser(prog="check_namespace.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("schema", "render", "checks"):
        p = sub.add_parser(name)
        p.add_argument("-n", "--namespace", required=True, choices=NAMESPACES)
        p.add_argument("--root", type=Path, default=Path(__file__).resolve().parent,
                       help="the checkout to read (default: this one)")
        if name == "render":
            p.add_argument("--out", type=Path, required=True, help="the folder to write one file per Application to")
        if name == "checks":
            p.add_argument("--rendered", type=Path, required=True, help="the folder render wrote")
    p = sub.add_parser("diff")
    p.add_argument("--base", type=Path, required=True)
    p.add_argument("--head", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True, help="the file to write the full diff to")
    p.add_argument("--summary", required=True, help="the Markdown file to append the summary to")
    args = parser.parse_args()
    if args.command == "schema":
        schema(args.root.resolve(), args.namespace)
    elif args.command == "render":
        render(args.root.resolve(), args.namespace, args.out.resolve())
    elif args.command == "checks":
        checks(args.root.resolve(), args.namespace, args.rendered.resolve())
    else:
        diff(args.base, args.head, args.out, args.summary)


if __name__ == "__main__":
    main()
