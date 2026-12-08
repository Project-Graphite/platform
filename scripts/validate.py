import json
import pathlib
import sys

import jsonschema
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPLOYMENT = jsonschema.Draft202012Validator(json.loads((ROOT / "schema" / "deployment.schema.json").read_text(encoding="utf-8")))


def deployment_problems():
    hosts = {}
    for folder in sorted((ROOT / "deploy").iterdir()):
        if not folder.is_dir():
            continue
        path = folder / "deployment.yml"
        label = path.relative_to(ROOT).as_posix()
        if not path.is_file():
            yield f"{label}: missing deployment file"
            continue
        deployment = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(deployment, dict):
            yield f"{label}: file is empty or is not a YAML mapping"
            continue
        for error in sorted(DEPLOYMENT.iter_errors(deployment), key=lambda e: list(e.path)):
            location = ".".join(str(part) for part in error.path) or "<root>"
            yield f"{label}: {location}: {error.message}"
        host = str(deployment.get("host", "")).lower()
        if host in hosts:
            yield f"{label}: host {host} is already claimed by {hosts[host]}"
        elif host:
            hosts[host] = label


def main():
    problems = list(deployment_problems())
    for line in problems:
        print(f"error: {line}", file=sys.stderr)
    print(f"Deployment validation found {len(problems)} problems.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
