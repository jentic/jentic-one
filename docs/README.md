# Jentic One documentation

What Jentic One is and how it works: [repository README](../README.md).

## Where do I go?

- **Trying it out** → [README quickstart](../README.md#quickstart).
- **Installing and running it** (operator) → [Install](#install), then
  [Secure](#secure) for the security posture.
- **Keeping it healthy** (upgrades, backups, monitoring) → [Operate](#operate).
- **Using it** (connecting agents, brokering calls) → [Use](#use).
- **Understanding how it's built** (surfaces, processes, data model) →
  [Understand](#understand).
- **Developing on it** (spinning it up from source, extending the code) →
  [Develop](#develop).
- **You are an AI agent executing a task** → [agent runbooks](agent/README.md)
  and [`llms.txt`](../llms.txt).

## Install

- [Installation overview](installation/README.md) — artifacts, verification, air-gapped transfer
- [Platform support](installation/platform-support.md) — what runs on Linux / macOS / Windows / WSL2
- [Windows](installation/windows.md) — the WSL2 + native-CLI path, step by step
- [CLI binaries](installation/cli.md) — `jentic` / `jenticctl` download matrix and verification
- [Docker](installation/docker.md)
- [docker-compose](installation/docker-compose.md)
- [systemd](installation/systemd.md)
- [Helm](installation/helm.md)
- [AWS Marketplace](installation/aws-marketplace.md)
- Agent runbook: [install](agent/install.md) — the same install, written for an AI agent to execute

## Operate

- [Operating Jentic One](operations/README.md) — the day-2 map
- [Monitoring & logs](operations/monitoring.md) — health endpoints, log sinks, executions and the audit trail, metrics
- [Scaling & tuning](operations/scaling-and-tuning.md) — process topology, shared-state budgets, memory, connection pools
- [Upgrades](operations/upgrades.md) — the version/migration contract, per-install pointers
- [Upgrade notes](operations/upgrade-notes.md) — per-release breaking changes, required steps and rollback, newest first
- [Backup & restore](operations/backup-restore.md) — what a restorable backup must contain
- [Troubleshooting](operations/troubleshooting.md) — symptom index for humans, backed by the [agent failure catalogue](agent/troubleshoot.md)
- Agent runbook: [operate](agent/operate.md) — status/logs/upgrade/uninstall as executable steps

## Use

Get going:

- [First brokered call](guides/first-call.md) — the six-step route map

Connect agents:

- [Connect an agent](guides/connecting-agents.md) — the four integration paths
- [Serve MCP over HTTP](guides/mcp-http-endpoint.md) — the optional hosted `/mcp` endpoint

Operate the catalog:

- [Import APIs](guides/importing-apis.md) — from the public catalog or your own OpenAPI description; server URLs, revisions, troubleshooting
- [Fix a spec with an overlay](guides/overlays.md) — patching imported API descriptions
- [How credential resolution works](guides/credentials-and-toolkits.md) — how secrets stay server-side, encrypted, and audited

Integrate apps:

- [Register an OAuth client](guides/oauth-clients.md) — third-party apps authenticating users
- [Workload identity federation](guides/workload-identity-federation.md) — a dedicated OIDC issuer for short-lived per-user tokens exchanged for cloud credentials
- [CLI README](../cli/README.md) — the `jentic` / `jenticctl` overview: command groups, onboarding, local vs remote; every flag is in the [CLI reference](reference/cli.md)

Agent runbook: [use](agent/use.md) — discover → check access → execute, as executable steps.

## Secure

- [Deploying Jentic One securely](security/README.md) — threat model and the deployment-tier ladder
- [Same-host setups](security/same-host/README.md) — the threat model when an agent shares a machine with the instance, and the menu of isolation options
- Agent runbook: [harden](agent/harden.md) — posture checks as executable steps

## Understand

- [Architecture overview](architecture/README.md) — the five surfaces, two processes, three databases, one diagram
- [Surfaces and layering](architecture/surfaces-and-layering.md) — how the code is organized and the import rules that keep it that way
- [Composition and processes](architecture/composition-and-processes.md) — boot sequence, `JENTIC__APPS`, deployment topologies, background work
- [Broker execution](architecture/broker-execution.md) — the life of a brokered call: pipeline, resilience, egress, credential injection
- [Data model](architecture/data-model.md) — three databases, no cross-database foreign keys, immutable revisions
- [Identity and authorization](architecture/identity-and-authorization.md) — actors, tokens, permissions (and the OAuth2 scopes they travel as), and the default-deny chain

## Develop

- [development/README.md](development/README.md) — the folder index
- [Local development setup](development/local-setup.md) — prerequisites, running the stack, common failures
- [Testing](development/testing.md) — Python test tiers and generated-artifact drift checks
- [Extending Jentic One](development/extending-jentic-one.md)
- [Context and configuration](development/context-and-config.md)
- [Developing the CLI](development/cli.md) — building `jentic` / `jenticctl` from source, the MCP Inspector loop, package map, install-wizard internals
- [Releasing](development/releasing.md)
- [Product scope](development/product-scope.md) — the product-fit rubric the issue-intake harness scores against
- [deploy/README.md](../deploy/README.md) — build architecture: images, charts, Terraform, multi-arch
- [tools/README.md](../tools/README.md) — the CLI source installer and the generators behind the generated references
- [Helm charts & local cluster](../deploy/helm/README.md) — chart docs, kind workflow, smoke tests, observability stack
- [AWS Marketplace publishing](development/marketplace-publishing.md) — the seller/maintainer side of the listing

## Reference (generated — never hand-edit)

- [Configuration](reference/config.md) — every config key, default, and env var (`make config-reference`)
- [Endpoints & permissions](reference/endpoints.md) — every HTTP route and its required permission (`make endpoints`)
- [CLI](reference/cli.md) — every `jentic` / `jenticctl` command, flag, and example (`make cli-reference`)
- [reference/README.md](reference/README.md) — how the generated material works
