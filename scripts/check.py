import json
import re
import sys

import jsonschema
import yaml

import deploy

SCHEMA = jsonschema.Draft202012Validator(json.loads(deploy.read(deploy.DEPLOY / "deployment.schema.json")))
REFERENCE = re.compile(r"(?<![$])[$][{]([^}]*)[}]")
SHAPE = re.compile(r"[A-Z_][A-Z0-9_]*(?::?[?].*|:-.*)")
DEFAULT = re.compile(r"(?<![$])[$][{]([A-Z_][A-Z0-9_]*):-([^}]*)[}]")
TAG = re.compile(r"sha-[0-9a-f]{7,40}")
UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def mebibytes(value):
    amount, unit = re.fullmatch(r"([0-9]+)([bkmg]?)b?", str(value).lower()).groups()
    return int(amount) * UNITS[unit] // 1024**2


def bare_references(path):
    for body in REFERENCE.findall(deploy.read(path)):
        if body not in ("PROJECT", "HOST") and not SHAPE.fullmatch(body):
            yield f"{path.relative_to(deploy.ROOT).as_posix()}: ${{{body}}} needs :? when it is required or :- with its default"


def deployment_problems(slug, hosts):
    label = f"deploy/{slug}/deployment.yml"
    if not (deploy.DEPLOY / slug / "deployment.yml").is_file():
        yield f"{label}: missing deployment file"
        return
    deployment = deploy.entry(slug)
    errors = list(SCHEMA.iter_errors(deployment))
    for error in errors:
        yield f"{label}: {'.'.join(map(str, error.path)) or '<root>'}: {error.message}"
    if not errors and (owner := hosts.setdefault(deployment["host"], slug)) != slug:
        yield f"{label}: host {deployment['host']} is already claimed by {owner}"


def pages_problems(slug):
    for name in deploy.values(slug).keys() - {"IMAGE_TAG", "ENABLED"}:
        yield f"deploy/{slug}/values: {name} is not used by a Pages site"


def compose_problems(slug, memory):
    template, config, _ = deploy.render(slug)
    deploy.route(slug, config)
    defaults = dict(DEFAULT.findall(json.dumps(template)))
    for name, value in deploy.values(slug).items():
        if defaults.get(name) == value:
            yield f"deploy/{slug}/values: {name}={value} repeats its default; remove the line"
    for service in template["services"].values():
        image = service["image"]
        if image.startswith("ghcr.io/") and not image.endswith(":${IMAGE_TAG:?}") and ":sha-" not in image:
            yield f"deploy/{slug}: {image} must be tagged ${{IMAGE_TAG:?}} or sha-"
    yield from bare_references(deploy.DEPLOY / slug / "compose.yaml")

    limit = reserve = 0
    for name, service in config["services"].items():
        resources = service.get("deploy", {}).get("resources", {})
        if not resources.get("limits", {}).get("memory"):
            yield f"deploy/{slug}: {name} has no memory limit"
        limit += mebibytes(resources.get("limits", {}).get("memory", 0))
        reserve += mebibytes(resources.get("reservations", {}).get("memory", 0))
    memory[slug] = limit, reserve


def memory_problems(memory):
    host = yaml.safe_load(deploy.read(deploy.DEPLOY / "host.yaml"))
    budget = mebibytes(host["memory"]) - mebibytes(host["system"])
    limit, reserve = map(sum, zip(*memory.values()))
    print(f"{'project':<24}{'limit':>8}{'reserve':>9}")
    for name, row in {**memory, "total": (limit, reserve)}.items():
        print(f"{name:<24}{row[0]:>7}M{row[1]:>8}M")
    print(f"budget {budget}M")
    if reserve > budget:
        yield f"reserved memory {reserve}M exceeds the {budget}M budget in deploy/host.yaml"


def project_problems(slug, hosts, memory):
    if problems := list(deployment_problems(slug, hosts)):
        return problems
    tag = deploy.values(slug).get("IMAGE_TAG")
    if tag is not None and not TAG.fullmatch(tag):
        problems.append(f"deploy/{slug}/values: IMAGE_TAG {tag} is not a sha- tag")
    pages = deploy.entry(slug)["kind"] == "pages"
    return problems + list(pages_problems(slug) if pages else compose_problems(slug, memory))


def main():
    problems, hosts, memory = [], {}, {}
    for path in sorted((deploy.ROOT / "shared").glob("*.yaml")):
        problems += bare_references(path)
    for name in [*deploy.SERVER, *deploy.projects()]:
        try:
            if name in deploy.SERVER:
                deploy.render(name)
            else:
                problems += project_problems(name, hosts, memory)
        except ValueError as error:
            problems.append(str(error))
    problems += memory_problems(memory)
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    print(f"Checked {len(deploy.projects())} projects, found {len(problems)} problems.")
    return bool(problems)


if __name__ == "__main__":
    sys.exit(main())
