import hashlib
import hmac
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

import yaml

import cloudflare

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
SERVER = ("edge", "backup")
AGENT_HOST = "deploy.project-graphite.com"
CHANGE = re.compile(r"^(?:deploy/([a-z0-9-]+)|(edge|backup|shared))/")
REQUIRED = re.compile(r"(?<![$])[$][{]([A-Z_][A-Z0-9_]*):?[?]")
LINE = re.compile(r"^([A-Z_][A-Z0-9_]*)=(.*)$")


def read(path):
    return path.read_text(encoding="utf-8")


def folder(name):
    return ROOT / name if name in SERVER else DEPLOY / name


def projects():
    return sorted(path.name for path in DEPLOY.iterdir() if path.is_dir())


def entry(slug):
    return yaml.safe_load(read(DEPLOY / slug / "deployment.yml"))


def values(name):
    path = folder(name) / "values"
    found = {}
    for number, line in enumerate(read(path).splitlines() if path.exists() else [], 1):
        match = LINE.match(line)
        if not match:
            raise ValueError(f"deploy/{name}/values line {number} is not NAME=value")
        found[match[1]] = match[2]
    return found


def environment(name):
    return {} if name in SERVER else {**values(name), "PROJECT": name, "HOST": entry(name)["host"]}


def compose(name, *options, env=None):
    result = subprocess.run(
        ["docker", "compose", "-p", name, "-f", str(folder(name) / "compose.yaml"), "config", "--format", "json", *options],
        capture_output=True, encoding="utf-8", env={**os.environ, **(env or {})},
    )
    if result.returncode:
        raise ValueError(f"{name}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def render(name):
    env = environment(name)
    template = compose(name, "--no-interpolate", "--no-path-resolution")
    secrets = sorted(set(REQUIRED.findall(json.dumps(template))) - env.keys())
    return template, compose(name, env={**env, **dict.fromkeys(secrets, "stub")}), secrets


def route(slug, config):
    deployment = entry(slug)
    for name, service in config["services"].items():
        if slug in (((service.get("networks") or {}).get("edge") or {}).get("aliases") or []):
            if deployment.get("rollout") == "overlap" and (
                name != "app" or service.get("container_name") or not (service.get("healthcheck") or {}).get("test")
            ):
                raise ValueError(f"deploy/{slug}: overlap needs a health-checked app service without container_name")
            return {"host": deployment["host"], "port": int(service["expose"][0]), "health": deployment.get("health")}
    raise ValueError(f"deploy/{slug}: no service joins the edge network as {slug}")


def mounts_files(service):
    return service.get("configs") or any(str(volume.get("source")).startswith("./") for volume in service.get("volumes") or [])


def bundle(name, template):
    mounted = {
        path.relative_to(folder(name)).as_posix(): read(path)
        for path in sorted(folder(name).rglob("*"))
        if path.is_file() and path.name not in ("compose.yaml", "deployment.yml", "values")
    }
    digest = hashlib.sha256(json.dumps(mounted).encode()).hexdigest()
    for service in filter(mounts_files, template["services"].values()):
        service["labels"] = {**(service.get("labels") or {}), "graphite.files": digest}
    return {
        **mounted,
        "compose.yaml": json.dumps(template, indent=2),
        "values": "".join(f"{key}={value}\n" for key, value in environment(name).items()),
    }


def send(payload, attempts=6):
    body = json.dumps(payload).encode()
    for attempt in range(1, attempts + 1):
        stamp = str(int(time.time()))
        signature = hmac.new(os.environ["DEPLOY_TOKEN"].encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        request = urllib.request.Request(
            f"{os.environ['DEPLOY_URL']}/deploy",
            data=body,
            headers={"Content-Type": "application/json", "X-Graphite-Timestamp": stamp, "X-Graphite-Signature": signature},
        )
        try:
            with urllib.request.urlopen(request, timeout=900) as response:
                return json.load(response)["output"]
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"the deploy agent answered {error.code}: {error.read().decode()}") from error
        except (urllib.error.URLError, ConnectionError) as error:
            if attempt == attempts:
                raise RuntimeError(f"could not reach the deploy agent: {error}") from error
            print(f"The deploy agent is not reachable yet ({error}); retrying ({attempt}/{attempts}).", file=sys.stderr)
            time.sleep(10)


def deploy(name):
    if name == "edge":
        cloudflare.point_at_vps(AGENT_HOST)
    template, config, secrets = render(name)
    request = {"name": name, "action": "up", "files": bundle(name, template), "require": secrets}
    if name in SERVER:
        print(send(request))
        return
    deployment = entry(name)
    print(send({**request, "action": deployment.get("rollout", "up"), "route": route(name, config)}))
    cloudflare.point_at_vps(deployment["host"], values(name).get("PROXIED") == "true")
    print(f"Deployed {name} at https://{deployment['host']}.")


def take_down(name):
    print(send({"name": name, "action": "down"}))


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def chosen():
    everything = [*SERVER, *projects()]
    if project := os.environ.get("PROJECT"):
        return everything if project == "all" else [project]
    diff = git("diff", "--name-only", os.environ.get("BEFORE", ""), "HEAD")
    if diff.returncode:
        return everything
    changed = {match[1] or match[2] for path in diff.stdout.splitlines() if (match := CHANGE.match(path))}
    if "shared" in changed:
        changed.remove("shared")
        changed.update(slug for slug in projects() if (DEPLOY / slug / "compose.yaml").exists())
    return [name for name in everything if name in changed] + sorted(changed - set(everything))


def plan():
    steps = {"deploy": [], "down": [], "pages": []}
    for name in chosen():
        if not folder(name).is_dir() or values(name).get("ENABLED") == "false":
            steps["down"].append(name)
        elif name not in SERVER and entry(name)["kind"] == "pages":
            steps["pages"].append(name)
        else:
            steps["deploy"].append(name)
    return steps


def show_plan():
    for key, names in plan().items():
        print(f"{key}={json.dumps(names)}")


def apply():
    steps = plan()
    failed = False
    for name, step in [*((name, deploy) for name in steps["deploy"]), *((name, take_down) for name in steps["down"])]:
        print(f"::group::{name}")
        try:
            step(name)
        except (RuntimeError, ValueError, OSError) as error:
            print(f"::error::{name}: {error}")
            failed = True
        print("::endgroup::")
    return failed


def pages_info(slug):
    deployment = entry(slug)
    source = deployment["source"]
    tag = values(slug).get("IMAGE_TAG")
    if not tag:
        sys.exit(f"error: {slug} has no IMAGE_TAG in deploy/{slug}/values; push to its main branch")
    commit = subprocess.run(
        ["gh", "api", f"repos/{deployment['repo']}/commits/{tag.removeprefix('sha-')}", "--jq", ".sha"],
        check=True, stdout=subprocess.PIPE, text=True,
    ).stdout.strip()
    print(f"repository={deployment['repo']}")
    print(f"commit={commit}")
    print(f"directory={source['directory']}")
    print(f"output={source['directory']}/{source['output']}")
    print(f"command={source.get('command', 'npm run build')}")


def pages_site(slug):
    cloudflare.pages_site(slug, entry(slug)["host"])


COMMANDS = {"plan": show_plan, "apply": apply, "pages-info": pages_info, "pages-site": pages_site}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        sys.exit(f"usage: deploy.py {{{'|'.join(COMMANDS)}}} [project]")
    sys.exit(COMMANDS[sys.argv[1]](*sys.argv[2:]))
