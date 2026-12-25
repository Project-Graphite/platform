#!/usr/bin/env python3
import contextlib
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = pathlib.Path("/srv/graphite")
ROUTES = BASE / "edge" / "routes"
ENV = pathlib.Path("/etc/graphite")
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
FILE = re.compile(r"(?:[a-z0-9][A-Za-z0-9._-]*/)?[a-z0-9][A-Za-z0-9._-]*")
HOST = re.compile(r"[a-z0-9.-]+")
HOSTS = re.compile(r"Host\(`([^`]+)`\)")
HOST_ACCESS = {"console", "edge", "backup"}
HOST_MOUNTS = {("maat", "worker"): {"/srv/maat-judge/run": True, "/srv/maat-judge/jobs": False}}
HOST_SETTINGS = (
    "privileged", "pid", "ipc", "uts", "userns_mode", "network_mode", "cgroup", "cgroup_parent",
    "cap_add", "devices", "device_cgroup_rules", "volumes_from", "sysctls", "ports", "build", "env_file",
)
HUB = "graphite-hub"
ROLLOUT_HEADER = "X-Graphite-Rollout"
SKEW = 300
MAX_BODY = 4 << 20
CLEAN = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
SERVING = len(sys.argv) == 1
SEEN = {}
SEEN_LOCK = threading.Lock()


def settings(path):
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return {name: value.strip("'") for name, _, value in (line.partition("=") for line in lines) if value}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def run(*command, timeout=600, capture=SERVING):
    result = subprocess.run(command, capture_output=capture, text=True, timeout=timeout, env=CLEAN)
    if result.returncode:
        raise RuntimeError(((result.stdout or "") + (result.stderr or ""))[-4000:].strip() or f"{command[0]} failed")
    return result


def query(*command):
    return run(*command, capture=True).stdout.strip()


def compose(name, *arguments, timeout=600):
    env_files = [path for path in (BASE / name / "values", ENV / f"{name}.env") if path.exists()]
    options = [option for path in env_files for option in ("--env-file", str(path))]
    result = run("docker", "compose", "-p", name, "-f", str(BASE / name / "compose.yaml"), *options, *arguments, timeout=timeout)
    return ((result.stdout or "") + (result.stderr or ""))[-4000:]


@contextlib.contextmanager
def locked():
    with open(BASE / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def inside(path):
    return isinstance(path, str) and path.startswith("./") and ".." not in pathlib.PurePosixPath(path).parts


def host_mount(name, service_name, volume):
    read_only = HOST_MOUNTS.get((name, service_name), {}).get(volume.get("source"))
    return read_only is not None and volume.get("target") == volume.get("source") and (volume.get("read_only") or not read_only)


def compose_problems(name, text):
    try:
        config = json.loads(text)
    except ValueError:
        return ["compose.yaml is not the JSON deploy.py renders"]
    problems = []
    for service_name, service in (config.get("services") or {}).items():
        where = f"services.{service_name}"
        problems.extend(f"{where}.{key}" for key in HOST_SETTINGS if service.get(key))
        if any(option != "no-new-privileges:true" for option in service.get("security_opt") or []):
            problems.append(f"{where}.security_opt")
        for volume in service.get("volumes") or []:
            if volume.get("type") not in ("volume", "bind", "tmpfs") or (
                volume.get("type") == "bind" and not inside(volume.get("source")) and not host_mount(name, service_name, volume)
            ):
                problems.append(f"{where}.volumes {volume.get('source')}")
    for key in ("configs", "secrets"):
        for entry_name, entry in (config.get(key) or {}).items():
            if entry.get("external") or entry.get("environment") or ("file" in entry and not inside(entry["file"])):
                problems.append(f"{key}.{entry_name}")
    for volume_name, volume in (config.get("volumes") or {}).items():
        if (
            volume.get("external") or volume.get("driver_opts") or volume.get("driver") not in (None, "local")
            or not str(volume.get("name", f"{name}_")).startswith(f"{name}_")
        ):
            problems.append(f"volumes.{volume_name}")
    for network_name, network in (config.get("networks") or {}).items():
        if network.get("driver_opts") or (network.get("external") and network.get("name", network_name) != "edge"):
            problems.append(f"networks.{network_name}")
    return problems


def route_problems(name, route):
    problems = []
    if not HOST.fullmatch(route["host"]) or not isinstance(route["port"], int):
        problems.append(f"route to {route['host']} port {route['port']}")
    for other in ROUTES.glob("*.yml"):
        if other.stem != name and route["host"] in HOSTS.findall(other.read_text(encoding="utf-8")):
            problems.append(f"{route['host']}, which belongs to {other.stem}")
    return problems


def publish(name, route, backend=None):
    middlewares = {f"{name}-retry": {"retry": {"attempts": 2, "initialInterval": "100ms"}}}
    if backend:
        middlewares[f"{name}-rollout"] = {"headers": {"customResponseHeaders": {ROLLOUT_HEADER: backend}}}
    balancer = {"servers": [{"url": f"http://{backend or name}:{route['port']}"}]}
    if route["health"]:
        balancer["healthCheck"] = {"path": route["health"], "interval": "5s", "timeout": "3s"}
    write(ROUTES / f"{name}.yml", json.dumps({
        "http": {
            "routers": {name: {
                "rule": f"Host(`{route['host']}`)", "entryPoints": ["websecure"], "service": name,
                "tls": {"certResolver": "letsencrypt"}, "middlewares": list(middlewares),
            }},
            "services": {name: {"loadBalancer": balancer}},
            "middlewares": middlewares,
        }
    }, indent=2))


def app_containers(name):
    filters = (f"label=com.docker.compose.project={name}", "label=com.docker.compose.service=app")
    return query("docker", "ps", "-a", "--format", "{{.Names}}", *(part for item in filters for part in ("--filter", item))).split()


def serving_app(name):
    path = ROUTES / f"{name}.yml"
    if not path.exists():
        return None
    server, = json.loads(path.read_text(encoding="utf-8"))["http"]["services"][name]["loadBalancer"]["servers"]
    backend = urllib.parse.urlsplit(server["url"]).hostname
    containers = app_containers(name)
    if backend == name and len(containers) == 1:
        return containers[0]
    return backend if backend in containers else None


def wait_healthy(container):
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        state = query("docker", "inspect", "-f", "{{if .State.Health}}{{.State.Health.Status}}{{end}}", container)
        if state == "healthy":
            return
        if not state:
            raise RuntimeError(f"{container} has no Docker health check")
        time.sleep(1)
    raise RuntimeError(f"{container} did not become healthy within 300 seconds")


def wait_route(route, backend):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        probe = subprocess.run(
            ["curl", "-q", "--noproxy", "*", "--silent", "--insecure", "--max-time", "2",
             "--connect-to", f"{route['host']}:443:localhost:443", "--output", "/dev/null",
             "--write-out", f"%{{http_code}} %header{{{ROLLOUT_HEADER}}}", f"https://{route['host']}{route['health']}"],
            capture_output=True, text=True, env=CLEAN,
        )
        if probe.stdout == f"200 {backend}":
            return
        time.sleep(1)
    raise RuntimeError(f"Traefik did not serve {route['host']}{route['health']} from {backend} within 30 seconds")


def remove(containers):
    if containers:
        query("docker", "stop", *containers)
        query("docker", "rm", *containers)


def overlap(name, route):
    active = serving_app(name)
    if not active:
        output = compose(name, "up", "-d", "--wait", "--wait-timeout", "300", "--scale", "app=1", "--remove-orphans")
        backend, = app_containers(name)
        publish(name, route, backend)
        wait_route(route, backend)
        return output

    remove([container for container in app_containers(name) if container != active])
    services = json.loads((BASE / name / "compose.yaml").read_text(encoding="utf-8"))["services"]
    output = ""
    if others := [service for service in services if service != "app"]:
        output += compose(name, "up", "-d", "--wait", "--wait-timeout", "300", "--remove-orphans", *others)

    previous = (ROUTES / f"{name}.yml").read_text(encoding="utf-8").replace(f"http://{name}:", f"http://{active}:")
    write(ROUTES / f"{name}.yml", previous)
    try:
        output += compose(name, "up", "-d", "--no-recreate", "--no-deps", "--scale", "app=2", "app")
        backend, = (container for container in app_containers(name) if container != active)
        wait_healthy(backend)
        publish(name, route, backend)
        wait_route(route, backend)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        write(ROUTES / f"{name}.yml", previous)
        time.sleep(5)
        remove([container for container in app_containers(name) if container != active])
        raise
    remove([active])
    return f"{output}{name}: Traefik switched to {backend}; stopped and removed {active}"


def health(host):
    started = time.monotonic()
    try:
        probe = urllib.request.Request(f"https://{host}/", headers={"User-Agent": "project-graphite-deploy-report"})
        with urllib.request.urlopen(probe, timeout=10) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
    except OSError:
        status = None
    return status, round((time.monotonic() - started) * 1000)


def signature(secret, stamp, body):
    return hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def report(name, started, ok):
    values = settings(BASE / name / "values")
    secret = settings(ENV / "agent.env").get("DEPLOY_REPORT_SECRET")
    hub = app_containers(HUB)
    if "HOST" not in values or not secret or not hub:
        print(f"{name}: nothing to report to the hub", file=sys.stderr)
        return
    address = query("docker", "inspect", "-f", '{{(index .NetworkSettings.Networks "edge").IPAddress}}', hub[0])
    status, milliseconds = health(values["HOST"])
    body = json.dumps({
        "project": name,
        "tag": values.get("IMAGE_TAG", "unknown"),
        "startedAt": started,
        "finishedAt": now(),
        "ok": ok,
        **({} if status is None else {"healthStatus": status}),
        "healthMs": milliseconds,
    }).encode()
    stamp = str(int(time.time()))
    request = urllib.request.Request(f"http://{address}:3000/internal/deploys", data=body, headers={
        "Content-Type": "application/json",
        "X-Graphite-Timestamp": stamp,
        "X-Graphite-Signature": signature(secret, stamp, body),
    })
    with urllib.request.urlopen(request, timeout=10) as response:
        print(f"{name}: reported to the hub ({response.status})", file=sys.stderr)


def now():
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def roll_out(name, route=None, overlapping=False):
    started, ok = now(), False
    try:
        if overlapping:
            output = overlap(name, route)
        else:
            output = compose(name, "up", "-d", "--wait", "--wait-timeout", "300", "--remove-orphans")
            if route:
                publish(name, route)
        ok = True
    finally:
        try:
            report(name, started, ok)
        except Exception as error:
            print(f"{name}: the rollout report failed: {error}", file=sys.stderr)
    (BASE / name / ".applied").touch()
    try:
        query("docker", "image", "prune", "-af", "--filter", "until=24h")
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"{name}: image prune failed: {error}", file=sys.stderr)
    return output


def deploy(name, request):
    files, route, overlapping = request["files"], request.get("route"), request["action"] == "overlap"
    problems = [f"file {file}" for file in files if not FILE.fullmatch(file)]
    if name not in HOST_ACCESS:
        problems += compose_problems(name, files["compose.yaml"])
    if route:
        problems += route_problems(name, route)
    if overlapping and (name in HOST_ACCESS or not route or not route["health"]):
        problems.append("overlap without a health path")
    if problems:
        raise ValueError(f"{name} may not use: {'; '.join(problems)}")
    if missing := sorted(set(request["require"]) - settings(ENV / f"{name}.env").keys()):
        raise ValueError(f"{name} is waiting on secrets: {', '.join(missing)}")
    for file, content in files.items():
        write(BASE / name / file, content)
    return roll_out(name, route, overlapping)


def take_down(name):
    (ROUTES / f"{name}.yml").unlink(missing_ok=True)
    if not (BASE / name / "compose.yaml").exists():
        return f"{name} is not deployed."
    return compose(name, "down", "--remove-orphans")


def signed(token, headers, body):
    stamp, given = headers.get("X-Graphite-Timestamp", ""), headers.get("X-Graphite-Signature", "")
    if not stamp.isdigit() or abs(time.time() - int(stamp)) > SKEW or not hmac.compare_digest(signature(token, stamp, body), given):
        return False
    with SEEN_LOCK:
        for seen in [seen for seen, until in SEEN.items() if until < time.time()]:
            del SEEN[seen]
        if given in SEEN:
            return False
        SEEN[given] = time.time() + 2 * SKEW
    return True


class Agent(BaseHTTPRequestHandler):
    timeout = 30

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200 if self.path == "/healthz" else 404, {"ok": self.path == "/healthz"})

    def do_POST(self):
        length = self.headers.get("Content-Length", "")
        if self.path != "/deploy":
            return self.reply(404, {"error": "not found"})
        if not length.isdigit() or int(length) > MAX_BODY:
            return self.reply(413, {"error": "the request is too large"})
        body = self.rfile.read(int(length))
        if not signed(self.server.token, self.headers, body):
            return self.reply(401, {"error": "unsigned, expired or repeated request"})
        request = json.loads(body)
        name, action = request.get("name", ""), request.get("action")
        if not NAME.fullmatch(name) or action not in ("up", "overlap", "down"):
            return self.reply(400, {"error": f"cannot {action} {name!r}"})
        try:
            with locked():
                output = take_down(name) if action == "down" else deploy(name, request)
        except ValueError as error:
            self.reply(400, {"error": str(error)})
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            self.reply(500, {"error": str(error)})
        else:
            self.reply(200, {"output": output})


def main():
    if SERVING:
        agent = settings(ENV / "agent.env")
        if not agent.get("DEPLOY_TOKEN"):
            sys.exit("DEPLOY_TOKEN is required")
        server = ThreadingHTTPServer((agent["BIND"], 9000), Agent)
        server.token = agent["DEPLOY_TOKEN"]
        server.serve_forever()
    if len(sys.argv) != 2 or not NAME.fullmatch(sys.argv[1]):
        sys.exit("usage: graphite-up <project>")
    try:
        with locked():
            roll_out(sys.argv[1])
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        sys.exit(f"graphite-up: {error}")


if __name__ == "__main__":
    main()
