import argparse
import json
import os
import yaml

from pathlib import Path

import folio_release

parser = argparse.ArgumentParser(
                    prog='CreateModuleValues',
                    description='Create FOLIO Eureka module values using application descriptors',
                    epilog='-------')

parser.add_argument('filename', nargs='*', help='The application descriptor JSON file or files to process. If not provided, all JSON files in the namespace directory will be processed. Not used for a namespace with a release.yaml, whose modules come from <ns>/descriptors/.')
parser.add_argument('-m', '--modules', help='a list of modules to install, each with -m flag', nargs="+", action='extend')
parser.add_argument('-n', '--namespace', required=True, help='the Kubernetes namespace for the applications.')

args = parser.parse_args()

S3_MODULES = [
    "mod-bulk-operations",
    "mod-data-export",
    "mod-data-export-worker",
    "mod-data-import",
    "mod-entities-links",
    "mod-lists",
    "mod-marc-migrations",
    "mod-oai-pmh",
    "mod-users",
]

# Modules with no database schema; they get integrations.db.enabled: false
NO_DB_MODULES = [
    "mod-circulation",
    "mod-ebsconet",
    "mod-finance",
    "mod-gobi",
    "mod-graphql",
    "mod-inventory-update",
    "mod-ncip",
    "mod-organizations",
    "mod-patron",
    "mod-rtac",
    "mod-sender",
    "mod-user-import",
    "mod-users-bl",
    "mod-z3950",
]

def replica_count(dir):
    replicas_file = Path(f"{dir}/replicas.yaml")
    if replicas_file.exists():
        with open(replicas_file, 'r') as file:
            return (yaml.safe_load(file) or {}).get('replicaCount', 1)
    return 1


def base_override(name, version, replicas):
    data = {
        "image": {"repository": f"folioorg/{name}", "tag": f"{version}"},
        "podSecurityContext": {"fsGroup": 2000},
        "securityContext":{"capabilities": {"drop": ['ALL']},
            "runAsNonRoot": True,
            "runAsUser": 1000,
            "allowPrivilegeEscalation": False
        },
        "eureka": {
            "enabled": True,
        },
        "integrations": {
            "db": {"enabled": True, "existingSecret": "db-credentials"},
            "kafka": {"enabled": True, "existingSecret": "kafka-credentials"},
            "okapi": {"enabled": False},
            "systemuser": {"enabled": False},
        },
        "deploymentStrategy": "RollingUpdate"
    }
    
    # A PDB on zero or one replica either blocks drains or does nothing, so skip it
    if replicas > 1:
        data['pdb'] = {"enabled": True, "maxUnavailable": 1}
    if name in S3_MODULES:
        data['integrations']['s3'] = {"enabled": True, "existingSecret": "s3-credentials"}
    if name in NO_DB_MODULES:
        data['integrations']['db'] = {"enabled": False}
    if not name.startswith('mod-pubsub'):
        data['eureka']['extraEnvVars'] = [
            {"name": "FOLIO_SYSTEM_USER_ENABLED", "value": "false"},
            {"name": "SYSTEM_USER_CREATED", "value": "false"},
            {"name": "SYSTEM_USER_ENABLED", "value": "true" if name.startswith('mod-erm-usage-harvester') else "false"},
        ]
    if name.startswith('edge-'):
        del data['integrations']['db']
        del data['integrations']['kafka']
        data['integrations']['eureka-edge'] = {"enabled": False}
    
    return yaml.dump(data)


def create_module_values(filename):
    with open(filename, 'r') as file:
        data = json.load(file)

    modules = data['modules']

    if args.modules:
        modules = [obj for obj in data['modules'] if obj['name'] in args.modules]
            
    for module in modules:
        print (f"Creating values for module {module['name']} version {module['version']}")
        name = module['name']
        version = module['version']
        dir = Path(f"{args.namespace}/modules/{name}")
        dir.mkdir(parents=True, exist_ok=True)
        
        filename = f"{dir}/overrides.yaml"
        with open(filename, 'w') as file:
            file.write(base_override(name, version, replica_count(dir)))


def create_release_module_values():
    """ApplicationSet model: write overrides.yaml for every module the namespace deploys,
    with versions from the release lock (see folio_release.py)."""
    _, lock = folio_release.load(args.namespace)
    for name, entry in folio_release.deployed_modules(args.namespace, lock).items():
        if args.modules and name not in args.modules:
            continue
        print(f"Creating values for module {name} version {entry['version']}")
        dir = Path(f"{args.namespace}/modules/{name}")
        dir.mkdir(parents=True, exist_ok=True)
        with open(f"{dir}/overrides.yaml", 'w') as file:
            file.write(base_override(name, entry['version'], replica_count(dir)))


if folio_release.uses_release_model(args.namespace):
    if args.filename:
        parser.error(f"{args.namespace} has a release.yaml; its modules come from {args.namespace}/descriptors/, so don't pass descriptor files")
    create_release_module_values()
elif args.filename:
    for file in args.filename:
        create_module_values(file)
else:
    descriptor_files = Path(args.namespace).glob('*.json')
    for file in descriptor_files:
        create_module_values(file)
