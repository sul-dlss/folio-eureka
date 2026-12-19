import argparse
import json
import os
import yaml

from pathlib import Path

import resolve_release

parser = argparse.ArgumentParser(
                    prog="CreateApplications",
                    description="Create ArgoCD applications for FOLIO using application descriptors",
                    epilog="-------")

parser.add_argument("filename", nargs="*", help="The application descriptor JSON file or files to process. If not provided, all JSON files in the namespace directory will be processed.")
parser.add_argument("-m", "--modules", help="a list of modules to install, each with -m flag", nargs="+", action="extend")
parser.add_argument("-n", "--namespace", required=True, help="the Kubernetes namespace for the applications")
parser.add_argument("-p", "--prod_replicasets", action="store_true", default=False, help="use production-level replicaset counts, else replicaCount=1")
parser.add_argument("-r", "--helm_repo", default="folio-helm-v2-dlss", help="the Helm repository to use for the applications (folio-helm-v2-dlss by default)")
parser.add_argument("-v", "--values_branch", default="main", help="the branch in the values repository to use for the applications (main by default)")
parser.add_argument("-x", "--execute", required=False, default="dry-run", choices=["apply", "dry-run"], help="whether to apply the applications to ArgoCD or just do a dry-run (dry-run by default)")
parser.add_argument("--no_generate", required=False, default=False, action="store_true", help="whether to skip generating the applications")

args = parser.parse_args()

if args.no_generate and args.execute == "dry-run":
    parser.error("--no_generate is set, but --execute is 'dry-run'. No applications will be generated or applied.")

def application_manifest(name, version, namespace, application, module_type, repo_url, values_files):
    data = {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {
                "application": application,
                "type": module_type,
            }
        },
        "spec": {
            "project": namespace,
            "destination": {
                "server": "https://kubernetes.default.svc",
                "namespace": namespace,
            },
            "sources": [
                {
                    "repoURL": repo_url,
                    "targetRevision": version,
                    "chart": name,
                    "helm": {
                        "valueFiles": values_files
                    }
                },
                {
                    "ref": "values",
                    "repoURL": "https://github.com/sul-dlss/folio-eureka",
                    "targetRevision": args.values_branch,
                }
            ]
        }
    }

    # Deploy any extra k8s manifests the chart can't render (e.g. the mod-erm-usage-harvester Hazelcast headless Service)
    if Path(f"{namespace}/modules/{name}/manifests/kustomization.yaml").exists():
        data["spec"]["sources"].append({
            "path": f"{namespace}/modules/{name}/manifests",
            "repoURL": "https://github.com/sul-dlss/folio-eureka",
            "targetRevision": args.values_branch,
        })

    return yaml.dump(data)


def uses_db(module_name):
    overrides = Path(f"{args.namespace}/modules/{module_name}/overrides.yaml")
    if not overrides.exists():
        return False
    values = yaml.safe_load(overrides.read_text()) or {}
    db = (values.get("integrations") or {}).get("db") or {}
    return bool(db.get("enabled"))

def create_applications(filename):
    with open(filename, "r") as file:
        data = json.load(file)
        application = data["id"]

    modules = data["modules"]
    if args.modules:
        modules = [obj for obj in data["modules"] if obj["name"] in args.modules]

    for module in modules:
        module_name = module["name"]
        module_type = "module" if module_name.startswith("mod-") else "edge"
        dir = Path(f"{args.namespace}/modules/{module_name}")
        dir.mkdir(parents=True, exist_ok=True)
        values_files = []
        values_files.append(f"$values/{args.namespace}/modules/{module_name}/overrides.yaml")
        
        if Path(f"{args.namespace}/modules/{module_name}/resources.yaml").exists():
            values_files.append(f"$values/{args.namespace}/modules/{module_name}/resources.yaml")
        else:
            values_files.append(f"$values/{args.namespace}/common/resources.yaml")

        if Path(f"{args.namespace}/modules/{module_name}/sidecar.yaml").exists():
            values_files.append(f"$values/{args.namespace}/modules/{module_name}/sidecar.yaml")
        elif not module_name.startswith("edge-"):
                values_files.append(f"$values/{args.namespace}/common/sidecar.yaml")

        if Path(f"{args.namespace}/modules/{module_name}/probes.yaml").exists():
            values_files.append(f"$values/{args.namespace}/modules/{module_name}/probes.yaml")
        else:
            values_files.append(f"$values/{args.namespace}/common/probes.yaml")

        if uses_db(module_name):
            values_files.append(f"$values/{args.namespace}/common/db_check.yaml")

        if args.prod_replicasets and Path(f"{args.namespace}/modules/{module_name}/replicas.yaml").exists():
            values_files.append(f"$values/{args.namespace}/modules/{module_name}/replicas.yaml")

        if Path(f"{args.namespace}/modules/{module_name}/service.yaml").exists():
            values_files.append(f"$values/{args.namespace}/modules/{module_name}/service.yaml")
        
        if Path(f"{args.namespace}/modules/{module_name}/java_opts.yaml").exists():
            values_files.append(f"$values/{args.namespace}/modules/{module_name}/java_opts.yaml")
        else:
            values_files.append(f"$values/{args.namespace}/common/java_opts.yaml")
        
        if Path(f"{args.namespace}/modules/{module_name}/extra_env.yaml").exists():
            values_files.append(f"$values/{args.namespace}/modules/{module_name}/extra_env.yaml")
        
        chart_version = os.popen(f"helm show chart {args.helm_repo}/{module_name} | grep \"^version\" | awk '{{print $2}}'").read().strip()
        
        repo_url = os.popen(f"helm repo list | grep {args.helm_repo} | awk '{{print $2}}'").read().strip()

        app_file = f"{args.namespace}/modules/{module_name}/application.yaml"
        
        if not args.no_generate:
            with open(app_file, "w") as file:
                file.write(application_manifest(
                    name=module_name,
                    version=chart_version,
                    namespace=args.namespace,
                    application=application,
                    module_type=module_type,
                    repo_url=repo_url,
                    values_files=values_files
                ))

            print(f"Generated application manifest for {module_name}")

        if args.execute == "apply":
            kubectl_command = f"kubectl -n {args.namespace} apply -f {app_file}"
            print(f"Applying application manifest for {module_name}")
            os.system(kubectl_command)


# ---------------------------------------------------------------- ApplicationSet model
# For a namespace with a release.yaml, this writes the files the ApplicationSets in
# <ns>/argocd/ generate Applications from, instead of Application manifests:
#   modules/<m>/module.yaml               backend, edge and UI (Stripes) modules
#   components/<c>/component.yaml          kong, keycloak, mgr-*
#   components/<c>/version.yaml            each component's image tag, from <ns>/release.lock.yaml
#   common/sidecar_version.yaml            the module sidecar's image tag, from <ns>/release.lock.yaml
# Every input is in git (<ns>/release.lock.yaml, <ns>/release.yaml and the values files), so
# rerunning gives the same files. See ApplicationSet Model for FOLIO:
# https://docs.google.com/document/d/12-kTDDKl5Vm3-FO13JugdyuqIZ4YJEbY_Lf7VSfG4fI/edit

FORK_CHART_REPO = "https://sul-dlss.github.io/folio-helm-v2"
BITNAMI = "https://charts.bitnami.com/bitnami"
GENERATED = "# Generated by create_applications.py from the release lock. Don't edit.\n"

# Eureka components. Third-party chart versions are pinned here (the same in every namespace);
# the fork's mgr-* chart versions and every image tag come from the release lock.
COMPONENTS = {
    "kong": {"descriptorName": "folio-kong", "repoURL": BITNAMI, "chart": "kong",
             "chartVersion": "12.0.11", "skipCrds": True, "dbCheck": False},
    "keycloak": {"descriptorName": "folio-keycloak", "repoURL": BITNAMI, "chart": "keycloak",
                 "chartVersion": "24.7.4", "skipCrds": False, "dbCheck": False},
    "mgr-applications": {"descriptorName": "mgr-applications", "repoURL": FORK_CHART_REPO,
                         "chart": "mgr-applications", "chartVersion": None, "skipCrds": False, "dbCheck": True},
    "mgr-tenants": {"descriptorName": "mgr-tenants", "repoURL": FORK_CHART_REPO,
                    "chart": "mgr-tenants", "chartVersion": None, "skipCrds": False, "dbCheck": True},
    "mgr-tenant-entitlements": {"descriptorName": "mgr-tenant-entitlements", "repoURL": FORK_CHART_REPO,
                                "chart": "mgr-tenant-entitlements", "chartVersion": None, "skipCrds": False,
                                "dbCheck": True},
}


def write_generated(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(GENERATED + yaml.safe_dump(data, sort_keys=False, default_flow_style=False))


def module_value_files(ns, name, replicas):
    """Value files for a module, in order.

    Map-valued files (resources, sidecar, probes) layer: common first, then the module's file,
    which needs only the keys it changes. A list-valued key must be set in only one file per
    module, because Helm replaces lists whole; java_opts is a single list, so a module's
    java_opts.yaml replaces common's.
    """
    mod = Path(f"{ns}/modules/{name}")
    files = [f"{ns}/modules/{name}/overrides.yaml", f"{ns}/common/resources.yaml"]
    if (mod / "resources.yaml").exists():
        files.append(f"{ns}/modules/{name}/resources.yaml")
    if not name.startswith("edge-"):
        files += [f"{ns}/common/sidecar.yaml", f"{ns}/common/sidecar_version.yaml"]
        if (mod / "sidecar.yaml").exists():
            files.append(f"{ns}/modules/{name}/sidecar.yaml")
    files.append(f"{ns}/common/probes.yaml")
    if (mod / "probes.yaml").exists():
        files.append(f"{ns}/modules/{name}/probes.yaml")
    if uses_db(name):
        files.append(f"{ns}/common/db_check.yaml")
    if replicas == "prod" and (mod / "replicas.yaml").exists():
        files.append(f"{ns}/modules/{name}/replicas.yaml")
    if (mod / "service.yaml").exists():
        files.append(f"{ns}/modules/{name}/service.yaml")
    if (mod / "java_opts.yaml").exists():
        files.append(f"{ns}/modules/{name}/java_opts.yaml")
    else:
        files.append(f"{ns}/common/java_opts.yaml")
    if (mod / "extra_env.yaml").exists():
        files.append(f"{ns}/modules/{name}/extra_env.yaml")
    return [f"$values/{f}" for f in files]


def extra_manifests_path(ns, name):
    path = f"{ns}/modules/{name}/manifests"
    return path if Path(path, "kustomization.yaml").exists() else ""


def create_release_files():
    ns = args.namespace
    settings, lock = resolve_release.load_namespace(ns)
    release = lock["release"]

    # backend and edge modules
    modules = lock["modules"]
    for name, entry in modules.items():
        if not Path(f"{ns}/modules/{name}/overrides.yaml").exists():
            raise SystemExit(f"{ns}/modules/{name}/overrides.yaml is missing; run create_module_values.py -n {ns} first")
        write_generated(f"{ns}/modules/{name}/module.yaml", {
            "name": name,
            "moduleVersion": entry["version"],
            "chartVersion": entry["chartVersion"],
            "type": entry["type"],
            "tier": entry["tier"],
            "folioApp": entry["app"],
            "folioAppVersion": entry["appId"],
            "folioRelease": release,
            "valueFiles": module_value_files(ns, name, settings["replicas"]),
            "extraManifestsPath": extra_manifests_path(ns, name),
        })
    print(f"Generated module.yaml for {len(modules)} modules")

    # Stripes: the platform-complete chart, in the last RollingSync step. Its image tag is
    # pinned per namespace in stripes.yaml, because each environment has its own fork build.
    stripes_values = Path(f"{ns}/modules/platform-complete/stripes.yaml")
    if not lock.get("stripes"):
        raise SystemExit(f"{ns}/release.lock.yaml has no Stripes chart; rerun resolve_release.py -n {ns}")
    tag = str((yaml.safe_load(stripes_values.read_text()) or {})["image"]["tag"])
    platform_complete = next(a for a in lock["applications"].values() if a["id"].startswith("app-platform-complete-"))
    write_generated(f"{ns}/modules/platform-complete/module.yaml", {
        "name": "platform-complete",
        "moduleVersion": tag,
        "chartVersion": lock["stripes"]["chartVersion"],
        "type": "ui",
        "tier": "ui",
        "folioApp": "app-platform-complete",
        "folioAppVersion": platform_complete["id"],
        "folioRelease": release,
        "valueFiles": [f"$values/{stripes_values}"],
        "extraManifestsPath": "",
    })
    print("Generated module.yaml for platform-complete (Stripes)")

    # Eureka components
    by_descriptor = lock["eurekaComponents"]
    for name, c in COMPONENTS.items():
        locked = by_descriptor.get(c["descriptorName"])
        if not locked:
            raise SystemExit(f"{ns}/release.lock.yaml has no eureka component {c['descriptorName']}")
        chart_version = c["chartVersion"] or locked.get("chartVersion")
        if not chart_version:
            raise SystemExit(f"{ns}/release.lock.yaml has no chart version for {name}")
        if not Path(f"{ns}/components/{name}/values.yaml").exists():
            raise SystemExit(f"{ns}/components/{name}/values.yaml is missing")
        write_generated(f"{ns}/components/{name}/version.yaml", {"image": {"tag": locked["version"]}})
        value_files = [f"{ns}/components/{name}/values.yaml"]
        if c["dbCheck"]:
            value_files.append(f"{ns}/common/db_check.yaml")
        value_files.append(f"{ns}/components/{name}/version.yaml")
        write_generated(f"{ns}/components/{name}/component.yaml", {
            "name": name,
            "descriptorName": c["descriptorName"],
            "version": locked["version"],
            "repoURL": c["repoURL"],
            "chart": c["chart"],
            "chartVersion": chart_version,
            "skipCrds": c["skipCrds"],
            "folioRelease": release,
            "valueFiles": [f"$values/{f}" for f in value_files],
            "extraManifestsPath": "",
        })
    print(f"Generated component.yaml for {', '.join(COMPONENTS)}")

    sidecar = by_descriptor["folio-module-sidecar"]["version"]
    write_generated(f"{ns}/common/sidecar_version.yaml",
                    {"sidecarContainers": {"eureka": {"image": {"tag": sidecar}}}})
    print(f"Generated common/sidecar_version.yaml (folio-module-sidecar {sidecar})")


if resolve_release.uses_release_model(args.namespace):
    unsupported = [flag for flag, used in [
        ("descriptor files", bool(args.filename)), ("-m", bool(args.modules)),
        ("-p", args.prod_replicasets), ("-r", args.helm_repo != "folio-helm-v2-dlss"),
        ("-v", args.values_branch != "main"), ("-x apply", args.execute == "apply"),
        ("--no_generate", args.no_generate)] if used]
    if unsupported:
        parser.error(f"{args.namespace} has a release.yaml: its settings come from git and Argo CD "
                     f"applies the result, so {', '.join(unsupported)} can't be used")
    create_release_files()
elif args.filename:
    for file in args.filename:
        create_applications(file)
else:
    descriptor_files = Path(args.namespace).glob('*.json')
    for file in descriptor_files:
        create_applications(file)
