import http.client
import json
import os
import ssl
import subprocess
import time

from deploy import AGENT_HOST, entry, projects, values

LABEL = "alert"
CERT_DAYS = 14
RETRY_SECONDS = 30


def targets():
    for slug in projects():
        if values(slug).get("ENABLED") != "false":
            yield entry(slug)["host"], "/"
    yield AGENT_HOST, "/healthz"


def check(host, path):
    try:
        connection = http.client.HTTPSConnection(host, timeout=20, context=ssl.create_default_context())
        connection.request("GET", path, headers={"User-Agent": "project-graphite-uptime curl"})
        status = connection.getresponse().status
        certificate = connection.sock.getpeercert()
        connection.close()
    except (OSError, http.client.HTTPException) as error:
        return [f"is unreachable: {error}"]
    problems = [f"answered HTTP {status}"] if status >= 500 else []
    days = (ssl.cert_time_to_seconds(certificate["notAfter"]) - time.time()) / 86400
    if days < CERT_DAYS:
        problems.append(f"its certificate expires in {days:.0f} days")
    return problems


def gh(*args):
    return subprocess.run(["gh", *args], check=True, stdout=subprocess.PIPE, text=True).stdout


def main():
    results = {}
    for host, path in targets():
        problems = check(host, path)
        if problems:
            time.sleep(RETRY_SECONDS)
            problems = check(host, path)
        results[host] = problems
        print(f"{host}: {'; '.join(problems) or 'up'}")

    gh("label", "create", LABEL, "--color", "b60205", "--description", "Raised by Uptime or the console", "--force")
    issues = json.loads(gh("issue", "list", "--label", LABEL, "--limit", "100", "--json", "number,title"))
    numbers = {issue["title"]: str(issue["number"]) for issue in issues}
    run = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    for host, problems in results.items():
        title = f"Down: {host}"
        if problems and title not in numbers:
            body = f"`https://{host}` {' and '.join(problems)}, checked twice from GitHub Actions.\n\n{run}"
            gh("issue", "create", "--title", title, "--label", LABEL, "--body", body)
            print(f"Opened an issue for {host}.")
        elif not problems and title in numbers:
            gh("issue", "close", numbers[title], "--comment", f"Back up.\n\n{run}")
            print(f"Closed the issue for {host}.")


if __name__ == "__main__":
    main()
