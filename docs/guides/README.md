# Guides

Task-scoped guides for using a running Jentic One instance. Install and
day-2 operations live in [`../installation/`](../installation/README.md) and
[`../operations/`](../operations/README.md); the full documentation map is
[`../README.md`](../README.md).

Get going:

- [First brokered call](first-call.md) — the six steps from a running instance
  to a real API response, each linking deeper.

Connect agents:

- [Connect an agent](connecting-agents.md) — the four integration paths
  (skill, MCP stdio, MCP over HTTP, plain HTTP), and how self-hosted differs
  from the Jentic cloud platform.
- [Serve MCP over HTTP](mcp-http-endpoint.md) — the optional hosted `/mcp`
  endpoint.
- [Executions requiring approval](executions-requiring-approval.md) — Ask
  rules: holding an agent's call until a human approves or denies it.

Operate the catalog:

- [Import APIs](importing-apis.md) — from the public catalog (UI, CLI, MCP,
  HTTP) or your own OpenAPI description; server-URL resolution, revisions
  and promote, and import troubleshooting.
- [Fix a spec with an overlay](overlays.md) — patching an imported API
  description without forking it.
- [How credential resolution works](credentials-and-toolkits.md) — how
  secrets stay server-side: encrypted storage, providers, injection, audit.

Integrate apps:

- [Register an OAuth client](oauth-clients.md) — third-party apps
  authenticating users through Jentic One.
- [Workload identity federation](workload-identity-federation.md) — a
  dedicated OIDC issuer whose short-lived per-user tokens an extension
  exchanges for cloud credentials (for example AWS STS), with no static
  cloud keys stored.
