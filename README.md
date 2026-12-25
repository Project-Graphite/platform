<p align="center"><img src=".images/icon.png" width="96" alt="platform"></p>

<h1 align="center">platform</h1>

<p align="center">Every Project Graphite deployment happens from this repository.<br>A deploy is a merge, and a rollback is one line.</p>

I started on a hosting dashboard. It worked, but I was clicking around without understanding my own production. After 26
days I wiped the server and wrote the deploy path myself, and this is it. The pull request said, in bold, that nothing
had been run against the real server yet. I merged it anyway and found out. It has done the deploying ever since.

It has no page of its own to look at. It says which projects exist, where each one runs and how it gets there, and a
small agent on the server does the rest.

## What it does

- Lists every deployment as a folder in `deploy/<slug>/`: its repository, host, health path and settings.
- Runs each project on one VPS with Docker Compose, behind Traefik, using shared hardened service
  fragments from `shared/`.
- Publishes static sites to Cloudflare Pages.
- Creates the Cloudflare DNS record for each host.
- Backs up databases and volumes every night, verifies them and copies them off the VPS, encrypted.
- Watches every host from a scheduled GitHub workflow, and every one except `duet` from a Cloudflare Worker too.

## How it works

```mermaid
flowchart LR
    repo["Project repository<br/>CI builds and publishes the image"] -->|"commits IMAGE_TAG<br/>to deploy/slug/values"| platform["platform (this repo)<br/>deployment.yml, compose.yaml, values"]
    platform -->|"push to main runs Deploy"| gha["GitHub Actions<br/>scripts/deploy.py"]
    gha -->|"signed request"| agent["Deploy agent on the VPS<br/>deploy.project-graphite.com"]
    agent -->|"docker compose up"| vps["Project containers<br/>behind Traefik"]
    gha -->|"wrangler pages deploy"| pages["Cloudflare Pages<br/>static sites"]
    gha -->|"DNS records"| cf["Cloudflare DNS"]
    cf --> vps
    cf --> pages
    monitor["graphite-monitor Worker<br/>and Uptime workflow"] -.->|"probe each host"| vps
    vps -->|"nightly encrypted copy"| r2["Cloudflare R2"]
```

A project's CI publishes `ghcr.io/project-graphite/<repo>/<service>:sha-<short>` and commits
`IMAGE_TAG=sha-<short>` into `deploy/<slug>/values`. That push runs the **Deploy** workflow, which
also runs on any push to `main` under `deploy/`, `shared/`, `edge/` or `backup/`.

For a compose project, `deploy.py` renders `compose.yaml` with `docker compose config` and sends the
result, the values, the mounted files and the host, port and health path to the deploy agent, signed
with `DEPLOY_TOKEN`. The agent verifies the signature, refuses a compose file that asks for host access,
waits if `/etc/graphite/<slug>.env` lacks a required secret, then runs `docker compose up -d --wait`
and writes the Traefik route. A deployment with `rollout: overlap` first updates every service other
than `app`, then starts the new `app` container beside the old one and switches only after it is
healthy; every compose project except `console` and `duet` uses it. Deploy then points the
host at the VPS in Cloudflare DNS, proxied when the values set `PROXIED=true`. Services that mount
files carry a digest of them as a label, so a changed file restarts them.

A static site (`kind: pages`, only `digital-to-physical`) is built from its repository on Node 24
and uploaded with `wrangler pages deploy`.

Setting `ENABLED=false` in a project's values, or removing its folder, takes it down. Its volumes
stay. Secret values never live here: they are entered in the console and reach the VPS as
`/etc/graphite/<slug>.env`, and a compose file names them as `${NAME:?}`.

## Projects

| Slug | Repository | Host | Kind |
| :--- | :--- | :--- | :--- |
| `graphite-hub` | `graphite-hub` | project-graphite.com | compose |
| `console` | `console` | console.project-graphite.com | compose |
| `strata` | `strata` | strata.project-graphite.com | compose |
| `graphite-tracker` | `graphite-tracker` | graphite-tracker.project-graphite.com | compose |
| `maat` | `Maat` | maat.project-graphite.com | compose |
| `pixelpocket` | `pixelpocket` | pixelpocket.project-graphite.com | compose |
| `duet` | `duet` | duet.project-graphite.com | compose |
| `digital-to-physical` | `digital-to-physical` | digital-to-physical.project-graphite.com | pages |

A project folder looks like this:

```
deploy/strata/
  deployment.yml  repository, kind, host, health path (deploy/deployment.schema.json)
  compose.yaml    what runs, extending shared/
  values          IMAGE_TAG and only the settings that differ from a default
  files/          scripts its services mount, if any
```

The smallest `compose.yaml` is one service extending `shared/app.yaml`, which sets the restart
policy, logging, health check, memory and CPU limits and the `edge` network:

```yaml
services:
  app:
    extends: {file: ../../shared/app.yaml, service: app}
    image: ghcr.io/project-graphite/<repo>/app:${IMAGE_TAG:?}
    healthcheck:
      test: [CMD, wget, -qO-, http://127.0.0.1:3000/health]

networks:
  edge: {external: true}
```

`shared/postgres.yaml`, `shared/redis.yaml`, `shared/redis-password.yaml`, `shared/mongo.yaml` and
`shared/minio.yaml` add PostgreSQL, Redis, MongoDB and MinIO the same way. A compose file may not use `privileged`, `pid`, `ports`, `build`, `env_file`,
host paths or external volumes. Every service needs a memory limit, and the reservations must fit
the budget in `deploy/host.yaml`. The **PR** workflow enforces these rules.

## Edge, backups and monitoring

- `edge/` runs Traefik on ports 80 and 443, with certificates from Let's Encrypt through a Cloudflare
  DNS challenge. It compresses text responses that an app sends uncompressed.
- `backup/backup.py` runs daily at 03:00 UTC (or on the console's schedule). It dumps every container
  labelled `graphite.backup.postgres`, packs the volumes listed in `graphite.backup.volumes`,
  verifies each archive and keeps it 14 days. A verified archive is also encrypted with AES-256-GCM
  and copied to a Cloudflare R2 bucket, where copies older than 30 days are deleted. Keep a copy of
  `BACKUP_ENCRYPTION_KEY` off the VPS; without it the copies cannot be read.
- `monitor/` is `graphite-monitor`, a Cloudflare Worker that probes the hosts in its `TARGETS`
  every minute and emails `ALERTS_EMAIL` after two misses in a row, and again on recovery.
- The **Uptime** workflow probes every enabled host from GitHub every 10 minutes and opens or closes
  a `Down: <host>` issue.

## Repository settings

The `production` environment deploys only from `main`.

| Name | Kind | Value |
| :--- | :--- | :--- |
| `DEPLOY_TOKEN` | secret | the deploy agent's token |
| `CLOUDFLARE_API_TOKEN` | secret | Zone → DNS → Edit and Account → Cloudflare Pages → Edit |
| `DEPLOY_URL` | variable | `https://deploy.project-graphite.com` |
| `VPS_IPV4` | variable | the VPS address the DNS records point at |
| `CLOUDFLARE_ACCOUNT_ID` | variable | the account that holds the Pages projects |
| `CLOUDFLARE_ZONE_ID` | variable | the `project-graphite.com` zone |

Deploy skips the VPS when `DEPLOY_URL` is empty and static sites when `CLOUDFLARE_ACCOUNT_ID` is empty.

## Set up the VPS

The VPS needs Docker with the Compose plugin and `python3`.

```sh
curl -fsSLO https://raw.githubusercontent.com/project-graphite/platform/main/host/bootstrap.sh
sudo DEPLOY_TOKEN=<token> CF_DNS_API_TOKEN=<certificate token> sh bootstrap.sh
```

The script writes both tokens under `/etc/graphite`, creates the `edge` network, installs the deploy
agent as `graphite-agent.service` and starts the edge. It also keeps apps out of swap
(`vm.swappiness = 10`) and turns off the system services a VPS has no use for. Files in `host/` reach
the VPS only this way, so run it again, without the tokens, after a change to them. It never touches a
token it finds.

The agent is one file, `host/agent.py`. As a service it applies the signed requests; called as
`/srv/graphite/bin/graphite-up <slug>` it applies again what is already on the VPS, which is what the
console's Redeploy does. Either way it reports the rollout to the Hub.

## Run the checks

```sh
pip install pyyaml jsonschema
python scripts/check.py
```

It needs Docker.
To deploy by hand, run Actions → **Deploy** → Run workflow with a project slug, `edge`, `backup` or
`all`.

## Project layout

| Folder | Holds |
| :--- | :--- |
| `deploy/` | one folder per project, `host.yaml` (the VPS memory budget) and the JSON schema for `deployment.yml` |
| `shared/` | service fragments every project extends |
| `edge/` | Traefik, copied as it is to `/srv/graphite/edge` |
| `backup/` | the backup service, copied as it is to `/srv/graphite/backup` |
| `host/` | VPS bootstrap and the deploy agent |
| `monitor/` | the uptime Worker |
| `scripts/` | what the workflows run: `deploy.py`, `check.py`, `uptime.py` |

Part of [Project Graphite](https://project-graphite.com).
