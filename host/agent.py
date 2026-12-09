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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = pathlib.Path(os.environ.get("GRAPHITE_HOME", "/srv/graphite"))
TOKEN = os.environ.get("DEPLOY_TOKEN")
ENV = pathlib.Path("/etc/graphite")
NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
FILES = re.compile(r"^(compose\.yaml|traefik\.yml|values|files/[A-Za-z0-9._-]+)$")
HOST_ACCESS = {"console", "edge", "backup"}
HOST_MOUNTS = {("maat", "worker"): {"/srv/maat-judge/run": True, "/srv/maat-judge/jobs": False}}
HOST_SETTINGS = (
    "privileged", "pid", "ipc", "uts", "userns_mode", "network_mode", "cgroup", "cgroup_parent",
    "cap_add", "devices", "device_cgroup_rules", "volumes_from", "sysctls", "ports", "build", "env_file",
)
RULE = re.compile(r"^Host\(`[a-z0-9.-]+`\)(?: \|\| Host\(`[a-z0-9.-]+`\))*$")
HOSTS = re.compile(r"Host\(`([^`]+)`\)")
BACKEND = re.compile(r"^http://([a-z0-9-]+):([0-9]+)$")
ROLLOUT_HEADER = "X-Graphite-Rollout"
SKEW = 300
MAX_BODY = 4 << 20
CLEAN = {"PATH": os.environ.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin"), "HOME": os.environ.get("HOME", "/root")}
LOCK = threading.Lock()
SEEN_LOCK = threading.Lock()
SEEN = {}


class Refused(Exception):
    pass


def signed(stamp, signature, body):
    if not TOKEN or not stamp.isdigit() or abs(time.time() - int(stamp)) > SKEW:
        return False
    expected = hmac.new(TOKEN.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return False
    now = time.time()
    with SEEN_LOCK:
        for seen, until in list(SEEN.items()):
            if until < now:
                del SEEN[seen]
        if signature in SEEN:
            return False
        SEEN[signature] = now + 2 * SKEW
    return True


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".new")
    temporary.write_text(text, encoding="utf-8")
    temporary.chmod(0o644)
    temporary.replace(path)


def run(*command, stdin=None, timeout=600, stdout_only=False):
    result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout, env=CLEAN)
    output = (result.stdout + result.stderr)[-4000:]
    if result.returncode:
        raise RuntimeError(output.strip() or f"{command[0]} failed")
    return result.stdout if stdout_only else output


def env_file(name):
    path = ENV / f"{name}.env"
    return path if path.exists() else BASE / name / "secrets.env"


def keys(path):
    if not path.exists():
        return set()
    return {line.split("=", 1)[0] for line in path.read_text(encoding="utf-8").splitlines() if "=" in line}


def compose_options(name):
    values = BASE / name / "values"
    return [*(["--env-file", str(values)] if values.exists() else []), "--env-file", str(env_file(name))]


def inside(path):
    return isinstance(path, str) and path.startswith("./") and ".." not in pathlib.PurePosixPath(path).parts


def host_mount(name, service_name, volume):
    read_only = HOST_MOUNTS.get((name, service_name), {}).get(volume.get("source"))
    return read_only is not None and volume.get("target") == volume.get("source") and (volume.get("read_only") or not read_only)


def compose_problems(name, text):
    try:
        compose = json.loads(text)
    except ValueError:
        return ["compose.yaml is not the JSON deploy.py renders"]
    problems = []
    for service_name, service in (compose.get("services") or {}).items():
        where = f"services.{service_name}"
        problems.extend(f"{where}.{key}" for key in HOST_SETTINGS if service.get(key))
        if any(option != "no-new-privileges:true" for option in service.get("security_opt") or []):
            problems.append(f"{where}.security_opt")
        for volume in service.get("volumes") or []:
            if volume.get("type") not in ("volume", "bind", "tmpfs") or (volume.get("type") == "bind" and not inside(volume.get("source")) and not host_mount(name, service_name, volume)):
                problems.append(f"{where}.volumes {volume.get('source')}")
    for key in ("configs", "secrets"):
        for entry_name, entry in (compose.get(key) or {}).items():
            if entry.get("external") or entry.get("environment") or ("file" in entry and not inside(entry["file"])):
                problems.append(f"{key}.{entry_name}")
    for volume_name, volume in (compose.get("volumes") or {}).items():
        if volume.get("external") or volume.get("driver_opts") or volume.get("driver") not in (None, "local") or not str(volume.get("name", f"{name}_")).startswith(f"{name}_"):
            problems.append(f"volumes.{volume_name}")
    for network_name, network in (compose.get("networks") or {}).items():
        if network.get("driver_opts") or (network.get("external") and network.get("name", network_name) != "edge"):
            problems.append(f"networks.{network_name}")
    return problems


def route_problems(name, text, backend=None):
    try:
        http = json.loads(text)["http"]
    except (ValueError, KeyError, TypeError):
        return ["the route is not the JSON deploy.py renders"]
    problems = [f"route {key}" for key in http if key not in ("routers", "services", "middlewares")]
    retry = f"{name}-retry"
    known = {retry: {"retry": {"attempts": 2, "initialInterval": "100ms"}}}
    chains = ([], [retry])
    middlewares = http.get("middlewares", {})
    if not isinstance(middlewares, dict):
        return [*problems, "route middlewares"]
    if backend:
        marker = f"{name}-rollout"
        known[marker] = {"headers": {"customResponseHeaders": {ROLLOUT_HEADER: backend}}}
        chains = ([marker], [retry, marker])
        if marker not in middlewares:
            problems.append("route rollout marker")
    if any(key not in known or value != known[key] for key, value in middlewares.items()):
        problems.append("route middlewares")
    for router_name, router in http.get("routers", {}).items():
        if (
            set(router) - {"rule", "entryPoints", "service", "tls", "middlewares"}
            or not RULE.match(router.get("rule", ""))
            or router.get("middlewares", []) not in chains
        ):
            problems.append(f"router {router_name}")
    for service_name, service in http.get("services", {}).items():
        for server in service.get("loadBalancer", {}).get("servers", []):
            target = BACKEND.fullmatch(server.get("url", ""))
            if not target or not (target[1] == name or target[1].startswith(f"{name}-")):
                problems.append(f"service {service_name} sends traffic to {server.get('url')}")
    claimed = set(HOSTS.findall(text))
    for other in (BASE / "edge" / "routes").glob("*.yml"):
        taken = claimed & set(HOSTS.findall(other.read_text(encoding="utf-8")))
        if other.stem != name and taken:
            problems.append(f"{', '.join(sorted(taken))} already belongs to {other.stem}")
    return problems


def app_route(name, text):
    http = json.loads(text)["http"]
    balancer = http["services"][name]["loadBalancer"]
    server, = balancer["servers"]
    target = BACKEND.fullmatch(server["url"])
    if not target:
        raise ValueError(f"{name}: overlap needs a single local HTTP backend")
    return http, balancer, target


def pin_route(name, text, backend):
    http, balancer, target = app_route(name, text)
    balancer["servers"][0]["url"] = f"http://{backend}:{target[2]}"
    middleware = f"{name}-rollout"
    http.setdefault("middlewares", {})[middleware] = {"headers": {"customResponseHeaders": {ROLLOUT_HEADER: backend}}}
    http["routers"][name]["middlewares"] = list(http["middlewares"])
    result = json.dumps({"http": http}, indent=2)
    if problems := route_problems(name, result, backend):
        raise ValueError(f"{name}: {'; '.join(problems)}")
    return result


def wait_route(host, endpoint, backend):
    deadline = time.monotonic() + 30
    while (remaining := deadline - time.monotonic()) > 0:
        probe = subprocess.run(
            ["curl", "-q", "--noproxy", "*", "--silent", "--max-time", str(min(2, remaining)),
             "--connect-to", f"{host}:443:localhost:443", "--dump-header", "-", "--output", "/dev/null",
             "--write-out", "%{http_code}", "--url", f"https://{host}{endpoint}"],
            capture_output=True, text=True, env=CLEAN,
        )
        lines = probe.stdout.splitlines()
        if probe.returncode == 0 and lines[-1:] == ["200"] and any(
            line.lower() == f"{ROLLOUT_HEADER}: {backend}".lower() for line in lines[:-1]
        ):
            return
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise RuntimeError(f"Traefik did not serve {host}{endpoint} from {backend} within 30 seconds")


def app_containers(compose):
    ids = run(*compose, "ps", "-aq", "app", timeout=10, stdout_only=True).split()
    if not ids:
        return {}
    names = run("docker", "inspect", "-f", "{{slice .Name 1}}", *ids, timeout=10, stdout_only=True).split()
    return dict(zip(names, ids, strict=True))


def wait_app(container):
    deadline = time.monotonic() + 300
    while (remaining := deadline - time.monotonic()) > 0:
        state = run("docker", "inspect", "-f", "{{if .State.Health}}{{.State.Health.Status}}{{end}}",
                    container, timeout=min(5, remaining), stdout_only=True).strip()
        if state == "healthy":
            return
        if not state:
            raise RuntimeError(f"{container} has no Docker health check")
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise RuntimeError(f"{container} did not become healthy within 300 seconds")


def remove_apps(containers):
    if containers:
        run("docker", "stop", *containers, timeout=30)
        run("docker", "rm", *containers, timeout=10)


def overlap(name, text):
    compose = ("docker", "compose", "--project-directory", str(BASE / name), "-p", name, *compose_options(name))
    route = BASE / "edge" / "routes" / f"{name}.yml"
    http, balancer, _ = app_route(name, text)
    host, = HOSTS.findall(http["routers"][name]["rule"])
    endpoint = balancer["healthCheck"]["path"]
    containers = app_containers(compose)
    if not containers or not route.exists():
        print(run(*compose, "up", "-d", "--wait", "--wait-timeout", "300", "--scale", "app=1", "--remove-orphans"))
        backend, = app_containers(compose)
        write(route, pin_route(name, text, backend))
        wait_route(host, endpoint, backend)
        return

    current = route.read_text(encoding="utf-8")
    _, _, target = app_route(name, current)
    if target[1] == name:
        if len(containers) != 1:
            raise RuntimeError(f"{name}: cannot identify the serving app behind the shared alias")
        active, = containers
    else:
        active = target[1]
        if active not in containers:
            raise RuntimeError(f"{name}: the route points to missing container {active}")
    previous = pin_route(name, current, active)
    if previous != current:
        write(route, previous)
    try:
        wait_route(host, endpoint, active)
    except RuntimeError:
        if previous != current:
            write(route, current)
        raise
    if len(containers) > 1:
        remove_apps([container for backend, container in containers.items() if backend != active])
    if others := [service for service in run(*compose, "config", "--services", timeout=10, stdout_only=True).split() if service != "app"]:
        print(run(*compose, "up", "-d", "--wait", "--wait-timeout", "300", "--remove-orphans", *others, timeout=330))

    switched = False
    try:
        print(run(*compose, "up", "-d", "--no-recreate", "--no-deps", "--scale", "app=2", "app", timeout=160))
        backend, = (backend for backend in app_containers(compose) if backend != active)
        wait_app(backend)
        write(route, pin_route(name, text, backend))
        switched = True
        wait_route(host, endpoint, backend)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        if switched:
            try:
                write(route, previous)
                wait_route(host, endpoint, active)
            except (OSError, RuntimeError) as rollback:
                raise RuntimeError(f"{error}. Rollback could not be confirmed; both apps retained: {rollback}") from error
        remove_apps([container for backend, container in app_containers(compose).items() if backend != active])
        raise

    remove_apps([containers[active]])
    print(f"{name}: Traefik switched to {backend}; stopped and removed {active}")


def up(name, request):
    folder = BASE / name
    unknown = sorted(file for file in request.get("files", {}) if not FILES.match(file))
    if unknown:
        raise ValueError(f"{', '.join(unknown)} is not a file the agent writes")
    overlap_requested = request.get("action") == "overlap"
    if overlap_requested and (name in HOST_ACCESS or not request.get("route")):
        raise ValueError(f"{name}: invalid overlap rollout request")
    if name not in HOST_ACCESS:
        problems = compose_problems(name, request.get("files", {}).get("compose.yaml") or "")
        if request.get("route") is not None:
            problems += route_problems(name, request["route"])
        if problems:
            raise Refused(f"{name} may not use: {'; '.join(problems)}")
    missing = sorted(set(request.get("require", [])) - keys(env_file(name)))
    if missing:
        raise LookupError(f"{name} is waiting on secrets: {', '.join(missing)}")
    for file, content in request.get("files", {}).items():
        if content is None:
            (folder / file).unlink(missing_ok=True)
        else:
            write(folder / file, content)
    if overlap_requested:
        return run(str(BASE / "bin" / "graphite-up"), name, "overlap", stdin=request["route"], timeout=840)
    output = run(str(BASE / "bin" / "graphite-up"), name)
    if "route" in request:
        route = BASE / "edge" / "routes" / f"{name}.yml"
        if request["route"] is None:
            route.unlink(missing_ok=True)
        else:
            write(route, request["route"])
    return output


def down(name):
    folder = BASE / name
    (BASE / "edge" / "routes" / f"{name}.yml").unlink(missing_ok=True)
    if not (folder / "compose.yaml").exists():
        return f"{name} is not deployed."
    return run("docker", "compose", "--project-directory", str(folder), "-p", name, *compose_options(name), "down", "--remove-orphans")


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
        if self.path != "/deploy" or not length.isdigit() or int(length) > MAX_BODY:
            self.reply(404 if self.path != "/deploy" else 413, {"error": "not found" if self.path != "/deploy" else "the request is too large"})
            return
        body = self.rfile.read(int(length))
        if not signed(self.headers.get("X-Graphite-Timestamp", ""), self.headers.get("X-Graphite-Signature", ""), body):
            self.reply(401, {"error": "unsigned, expired or repeated request"})
            return
        request = json.loads(body)
        name, action = request.get("name", ""), request.get("action")
        if not NAME.match(name):
            self.reply(400, {"error": f"{name!r} is not a project name"})
            return
        try:
            with LOCK:
                if action in ("up", "overlap"):
                    output = up(name, request)
                elif action == "down":
                    output = down(name)
                else:
                    self.reply(400, {"error": f"unknown action {action!r}"})
                    return
        except Refused as error:
            self.reply(403, {"error": str(error)})
        except LookupError as error:
            self.reply(409, {"error": str(error)})
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            self.reply(500, {"error": str(error)})
        else:
            self.reply(200, {"output": output})


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "overlap" and NAME.fullmatch(sys.argv[2]):
        try:
            overlap(sys.argv[2], sys.stdin.read())
        except (KeyError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            sys.exit(f"graphite-up: {error}")
    else:
        if not TOKEN:
            sys.exit("DEPLOY_TOKEN is required")
        ThreadingHTTPServer((os.environ.get("BIND", "172.17.0.1"), 9000), Agent).serve_forever()
