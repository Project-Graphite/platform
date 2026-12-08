import json
import os
import pathlib
import sys
import urllib.request

import jsonschema
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
ORGANIZATION = "Project-Graphite"
PROJECT = jsonschema.Draft202012Validator(json.loads((ROOT / "schema" / "project.schema.json").read_text(encoding="utf-8")))
DEPLOYMENT = jsonschema.Draft202012Validator(json.loads((ROOT / "schema" / "deployment.schema.json").read_text(encoding="utf-8")))


def request(path, accept="application/vnd.github+json"):
    token = os.environ.get("GH_TOKEN")
    if not token:
        raise RuntimeError("GH_TOKEN is required")
    return urllib.request.Request(
        f"https://api.github.com{path}",
        headers={
            "Accept": accept,
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "project-graphite-registry-sync",
        },
    )


def paginate(path):
    page = 1
    while True:
        with urllib.request.urlopen(request(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")) as response:
            entries = json.load(response)
        yield from entries
        if len(entries) < 100:
            return
        page += 1


def members():
    return {member["login"].lower() for member in paginate(f"/orgs/{ORGANIZATION}/members")}


def load(directory):
    return [
        (path, yaml.safe_load(path.read_text(encoding="utf-8")))
        for path in sorted((ROOT / directory).glob("*.yml"))
    ]


def schema_problems(validator, path, entry):
    if not isinstance(entry, dict):
        yield f"{path}: file is empty or is not a YAML mapping"
        return

    for error in sorted(validator.iter_errors(entry), key=lambda e: list(e.path)):
        location = ".".join(str(part) for part in error.path) or "<root>"
        yield f"{path}: {location}: {error.message}"


def project_problems(path, project):
    yield from schema_problems(PROJECT, path.name, project)

    if isinstance(project, dict) and project.get("slug") and path.stem != project["slug"]:
        yield f"{path.name}: filename must be {project['slug']}.yml to match the slug"

    if not PROJECT.is_valid(project):
        return

    slug, repo = project["slug"], project["repo"]
    if not project.get("parent") and repo.split("/")[-1].lower() != slug:
        yield f"{path.name}: repo {repo} does not match slug {slug}"

    authors = {author.lower() for author in project["authors"]}
    for contribution in project.get("showcase", {}).get("contributions", []):
        if contribution["github"].lower() not in authors:
            yield f"{path.name}: showcase contributor {contribution['github']} is not listed in authors"

def uniqueness_problems(entries, value_of, label):
    claimed = {}
    for path, entry in entries:
        value = value_of(entry)
        if not value:
            continue
        key = str(value).lower()
        if key in claimed:
            yield f"{path.name}: {label} {value} is already claimed by {claimed[key]}"
        claimed[key] = path.name


def ownership_problems(projects, organisation):
    for path, project in projects:
        owner = project.get("owner") if isinstance(project, dict) else None
        if owner and isinstance(owner, str) and owner.lower() not in organisation:
            yield f"{path.name}: owner {owner} is not a member of {ORGANIZATION}"


def hierarchy_problems(projects):
    entries = {
        project["slug"]: (path, project)
        for path, project in projects
        if isinstance(project, dict) and isinstance(project.get("slug"), str)
    }
    for path, project in projects:
        parent_slug = project.get("parent") if isinstance(project, dict) else None
        if not parent_slug or not isinstance(parent_slug, str):
            continue
        if parent_slug == project.get("slug"):
            yield f"{path.name}: project cannot contain itself"
            continue
        if parent_slug not in entries:
            yield f"{path.name}: parent {parent_slug} has no project entry"
            continue
        _, parent = entries[parent_slug]
        if parent.get("parent"):
            yield f"{path.name}: parent {parent_slug} must be a top-level project"
        if parent.get("kind") != "epic":
            yield f"{path.name}: parent {parent_slug} must be an epic"
        if project.get("kind") != "project":
            yield f"{path.name}: an epic cannot belong to another epic"
        if project.get("repo") != parent.get("repo"):
            yield f"{path.name}: child project must use parent repository {parent.get('repo')}"


def registry_problems(projects, organisation):
    problems = [line for path, project in projects for line in project_problems(path, project)]
    problems.extend(ownership_problems(projects, organisation))
    problems.extend(hierarchy_problems(projects))
    problems.extend(
        uniqueness_problems(
            projects,
            lambda project: project["deploy"].get("host") if PROJECT.is_valid(project) else None,
            "host",
        )
    )
    return problems


def deployment_problems():
    for folder in sorted((ROOT / "deploy").iterdir()):
        if not folder.is_dir():
            continue
        path = folder / "deployment.yml"
        label = path.relative_to(ROOT).as_posix()
        if not path.is_file():
            yield f"{label}: missing deployment file"
            continue
        yield from schema_problems(DEPLOYMENT, label, yaml.safe_load(path.read_text(encoding="utf-8")))


def main():
    projects = load("projects")
    if not projects:
        print("No registry entries in projects/.", file=sys.stderr)
        return 1

    problems = registry_problems(projects, members())
    deployments = list(deployment_problems())
    for line in problems + deployments:
        print(f"error: {line}", file=sys.stderr)

    print(f"Checked {len(projects)} projects, found {len(problems)} problems.")
    print(f"Deployment validation found {len(deployments)} problems.")
    return 1 if problems or deployments else 0


if __name__ == "__main__":
    sys.exit(main())
