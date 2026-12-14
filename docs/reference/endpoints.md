<!--
GENERATED FILE — DO NOT EDIT.

This endpoint + permission reference is generated from code by `make endpoints`
(tools/endpoint_tree.py). Editing it by hand will be overwritten and will fail
the drift-guard test.

How to update (humans & agents)
-------------------------------
- The permission of a route is read from its
  `get_current_identity(required_permissions=[...])` dependency. To make a route's
  permission appear here, add that argument upstream.
- For routes whose permission is enforced in the service layer, edit the curated
  map `PATH_PERMISSION_OVERRIDES` / `ACTOR_TYPE_OVERRIDES` in
  `src/jentic_one/shared/web/endpoint_permissions.py`.
- Then run `make endpoints` (regenerates this file + endpoints.json) and
  `make openapi` (regenerates the specs), and commit code + artifacts together.

Agents: treat `src/jentic_one/shared/web/endpoint_permissions.py` as the editable
source of truth, never this file.
-->

# Endpoint & permission reference

> **Generated file — do not edit by hand.** Produced by `make endpoints` from code. To correct an entry, edit `src/jentic_one/shared/web/endpoint_permissions.py` and regenerate (see [docs/reference/README.md](README.md)).

Every API endpoint grouped by its **typical caller**, then by surface, annotated with the **permission(s)** it requires.

> The grouping and the _Typical caller_ column are an **advisory hint** at who usually calls a route, inferred from the permission family. They are **not** an enforced restriction: access is gated by the **permission**, not the actor kind, so any actor holding the required permission can call the endpoint.

_Total endpoints: **181**._


## Agent-facing (typically an agent) (32)


### `apis`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/apis` | `apis:read` | agent | List registered APIs |
| GET | `/apis/{vendor}/{name}/{version}` | `apis:read` | agent | Get an API |
| GET | `/apis/{vendor}/{name}/{version}/openapi` | `apis:read` | agent | Get an API's OpenAPI document |
| GET | `/apis/{vendor}/{name}/{version}/operations` | `apis:read` | agent | List the operations an API currently serves |
| GET | `/apis/{vendor}/{name}/{version}/overlays` | `apis:read` | agent | List an API's overlays |
| GET | `/apis/{vendor}/{name}/{version}/overlays/{overlay_id}` | `apis:read` | agent | Get an overlay |
| GET | `/apis/{vendor}/{name}/{version}/revisions` | `apis:read` | agent | List an API's revisions |
| GET | `/apis/{vendor}/{name}/{version}/revisions/{revision_id}` | `apis:read` | agent | Get an API revision |
| GET | `/apis/{vendor}/{name}/{version}/revisions/{revision_id}/openapi` | `apis:read` | agent | Download an API revision's OpenAPI document |
| GET | `/apis/{vendor}/{name}/{version}/revisions/{revision_id}/operations` | `apis:read` | agent | List the operations in an API revision |
| GET | `/apis/{vendor}/{name}/{version}/security-schemes` | `apis:read` | agent | List security schemes for an API |

### `broker`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| DELETE | `/{upstream_url}` | `capabilities:execute` | agent | Execute an upstream API operation |
| GET | `/{upstream_url}` | `capabilities:execute` | agent | Execute an upstream API operation |
| PATCH | `/{upstream_url}` | `capabilities:execute` | agent | Execute an upstream API operation |
| POST | `/{upstream_url}` | `capabilities:execute` | agent | Execute an upstream API operation |
| PUT | `/{upstream_url}` | `capabilities:execute` | agent | Execute an upstream API operation |

### `catalog`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/catalog` | `capabilities:read` | agent | List catalog entries |
| GET | `/catalog/{api_id}` | `capabilities:read` | agent | Get a catalog entry |
| GET | `/catalog/{api_id}/operations` | `capabilities:read` | agent | Preview a catalog entry's operations |
| POST | `/catalog/{api_id}:import` | `catalog:import` | agent | Import a catalog entry |

### `events`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/events` | `events:read` | agent | List events |
| GET | `/events/stream` | `events:read` | agent | Stream events over SSE |
| GET | `/events/{event_id}` | `events:read` | agent | Get an event |

### `executions`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/executions` | `executions:read` | agent | List executions |
| GET | `/executions/{execution_id}` | `executions:read` | agent | Get an execution |

### `inspect`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/inspect` | `apis:read` | agent | Inspect operation |

### `jobs`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/jobs` | `jobs:read` | agent | List jobs |
| GET | `/jobs/{job_id}` | `jobs:read` | agent | Get a job |
| GET | `/jobs/{job_id}/result` | `jobs:read` | agent | Get a job's result |

### `search`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/search` | `apis:read` | agent | Search operations |

### `vendors`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/vendors` | `capabilities:read` | agent | List verified vendors |
| GET | `/vendors/{vendor_key}/auth-capabilities` | `capabilities:read` | agent | Get a vendor's OAuth flows and scopes |

## Operator-facing (typically a human operator / admin) (48)


### `actors`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/actors` | `users:read` | operator | List users and agents |

### `agents`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/agents` | `agents:read` | operator | List visible agents |
| POST | `/agents` | `agents:write` | operator | Create an agent |
| GET | `/agents/credentials:ending-soon` | `agents:read` | operator | List credential bindings ending soon |
| DELETE | `/agents/{agent_id}` | `agents:write` | operator | Archive an agent |
| PATCH | `/agents/{agent_id}` | `agents:write` | operator | Update an agent |
| GET | `/agents/{agent_id}/api-key` | `agents:read` | operator | Get an agent's API key metadata |
| GET | `/agents/{agent_id}/api-key/history` | `agents:read` | operator | Get an agent's API key history |
| POST | `/agents/{agent_id}/credentials` | `agents:write` | operator | Bind a credential to an agent |
| DELETE | `/agents/{agent_id}/credentials/{credential_id}` | `agents:write` | operator | Suspend or remove a credential binding |
| PATCH | `/agents/{agent_id}/credentials/{credential_id}` | `agents:write` | operator | Edit a credential binding's limits |
| POST | `/agents/{agent_id}/credentials/{credential_id}:renew` | `agents:write` | operator | Renew a credential binding |
| POST | `/agents/{agent_id}/credentials/{credential_id}:resume` | `agents:write` | operator | Resume a suspended credential binding |
| PUT | `/agents/{agent_id}/jwks` | `agents:write` | operator | Replace an agent's JWKS |
| GET | `/agents/{agent_id}/permissions` | `agents:read` | operator | List an agent's permissions |
| PUT | `/agents/{agent_id}/permissions` | `agents:write` | operator | Replace an agent's permissions |
| POST | `/agents/{agent_id}:approve` | `agents:write` | operator | Approve an agent |
| POST | `/agents/{agent_id}:claim` | _any authenticated_ | operator | Claim an agent |
| POST | `/agents/{agent_id}:deny` | `agents:write` | operator | Deny an agent |
| POST | `/agents/{agent_id}:disable` | `agents:write` | operator | Disable an agent |
| POST | `/agents/{agent_id}:enable` | `agents:write` | operator | Enable an agent |
| POST | `/agents/{agent_id}:generate-api-key` | `agents:write` | operator | Generate an agent's API key |
| POST | `/agents/{agent_id}:revoke-api-key` | `agents:write` | operator | Revoke an agent's API key |

### `apis`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/apis/{vendor}/{name}/{version}/overlays/{overlay_id}:confirm` | `overlays:confirm` | operator | Confirm an overlay and apply it to the served spec |
| POST | `/apis/{vendor}/{name}/{version}/overlays/{overlay_id}:rollback` | `overlays:confirm` | operator | Roll back a confirmed overlay |

### `audit`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/audit` | `audit:read` | operator | List audit entries |
| GET | `/audit/{audit_id}` | `audit:read` | operator | Get an audit entry |

### `auth`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/auth/refresh` | _any authenticated_ | operator | Refresh session token |

### `catalog`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/catalog/{api_id}:snooze` | `events:write` | operator | Snooze a catalog entry's update notice |
| POST | `/catalog/{api_id}:unsnooze` | `events:write` | operator | Clear a catalog entry's snooze |

### `catalog:refresh`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/catalog:refresh` | `org:admin` | operator | Refresh the catalog cache |

### `monitoring`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/monitoring/executions` | `org:admin` | operator | Get execution statistics |
| GET | `/monitoring/usage` | `org:admin` | operator | Get usage statistics |

### `oauth-app-registrations`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/oauth-app-registrations` | `org:admin` | operator | List OAuth app registrations |
| POST | `/oauth-app-registrations` | `org:admin` | operator | Register a shared OAuth application |
| DELETE | `/oauth-app-registrations/{id}` | `org:admin` | operator | Delete an OAuth app registration |
| GET | `/oauth-app-registrations/{id}` | `org:admin` | operator | Get an OAuth app registration |
| PATCH | `/oauth-app-registrations/{id}` | `org:admin` | operator | Update an OAuth app registration |
| POST | `/oauth-app-registrations/{id}:rotate-secret` | `org:admin` | operator | Rotate an OAuth app registration's secret |

### `users`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/users` | `users:read` | operator | List users |
| POST | `/users` | `users:write` | operator | Create a user and issue an invite |
| DELETE | `/users/{user_id}` | `users:write` | operator | Delete a user |
| GET | `/users/{user_id}` | `users:read` | operator | Get a user |
| PATCH | `/users/{user_id}` | `users:write` | operator | Update a user |
| PUT | `/users/{user_id}/permissions` | `users:write` | operator | Set a user's permissions |
| POST | `/users/{user_id}:disable` | `users:write` | operator | Disable a user |
| POST | `/users/{user_id}:enable` | `users:write` | operator | Enable a user |
| POST | `/users/{user_id}:reissue-invite` | `users:write` | operator | Reissue a user's invite |

## Any authenticated actor (86)


### `actors`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/actors/lookup` | _any authenticated_ | any | Resolve actor names by ID |

### `admin`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/admin/config/providers` | `config:read` | any | List credential provider configs |
| GET | `/admin/config/providers/{name}` | `config:read` | any | Get a credential provider config |
| PUT | `/admin/config/providers/{name}` | `config:write` | any | Set a credential provider config |
| GET | `/admin/oauth-clients` | `oauth-clients:read` | any | List OAuth clients |
| POST | `/admin/oauth-clients` | `oauth-clients:write` | any | Register OAuth client |
| DELETE | `/admin/oauth-clients/{id}` | `oauth-clients:write` | any | Disable OAuth client |
| GET | `/admin/oauth-clients/{id}` | `oauth-clients:read` | any | Get OAuth client |
| PATCH | `/admin/oauth-clients/{id}` | `oauth-clients:write` | any | Update OAuth client |
| POST | `/admin/oauth-clients/{id}/rotate-secret` | `oauth-clients:write` | any | Rotate client secret |
| POST | `/admin/oauth-clients/{id}:approve` | `oauth-clients:write` | any | Approve OAuth client |
| POST | `/admin/oauth-clients/{id}:delete` | `oauth-clients:write` | any | Delete OAuth client |
| POST | `/admin/oauth-clients/{id}:deny` | `oauth-clients:write` | any | Deny OAuth client |
| GET | `/admin/oauth-grants` | `oauth-clients:read` | any | List OAuth grants |

### `agents`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/agents/credentials:policy` | _any authenticated_ | any | Get the org's grant defaults and maximums |
| GET | `/agents/{agent_id}` | _any authenticated_ | any | Get an agent |
| GET | `/agents/{agent_id}/credentials` | _any authenticated_ | any | List an agent's credential bindings |
| GET | `/agents/{agent_id}/oauth-grants` | _any authenticated_ | any | List an agent's connected OAuth clients |

### `apis`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/apis` | `apis:write` | any | Import OpenAPI or Arazzo specs |
| DELETE | `/apis/{vendor}/{name}/{version}` | `apis:write` | any | Delete an API |
| PATCH | `/apis/{vendor}/{name}/{version}` | `apis:write` | any | Update an API |
| POST | `/apis/{vendor}/{name}/{version}/overlays` | `apis:write` | any | Submit an OpenAPI overlay |
| DELETE | `/apis/{vendor}/{name}/{version}/overlays/{overlay_id}` | `apis:write` | any | Deprecate an overlay |
| PATCH | `/apis/{vendor}/{name}/{version}/overlays/{overlay_id}` | `apis:write` | any | Edit an overlay |
| DELETE | `/apis/{vendor}/{name}/{version}/revisions/{revision_id}` | `apis:write` | any | Delete an archived API revision |
| POST | `/apis/{vendor}/{name}/{version}/revisions/{revision_id}:archive` | `apis:write` | any | Archive an API revision |
| POST | `/apis/{vendor}/{name}/{version}/revisions/{revision_id}:promote` | `apis:write` | any | Promote an API revision |

### `connect-sessions`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/connect-sessions` | `credentials:read`, `owner:credentials:read` | any | List connect sessions |
| GET | `/connect-sessions/{session_id}` | `credentials:write` | any | Get review data for a connect session |
| GET | `/connect-sessions/{session_id}/revisions` | `credentials:write` | any | List a connect session's revisions |
| GET | `/connect-sessions/{session_id}/status` | `credentials:connect`, `credentials:write` | any | Poll a connect session's status |
| POST | `/connect-sessions/{session_id}:amend` | `credentials:connect`, `credentials:write` | any | Amend an open connect session's request |
| POST | `/connect-sessions/{session_id}:cancel` | `credentials:connect`, `credentials:write` | any | Cancel an in-flight connect session |
| POST | `/connect-sessions/{session_id}:confirm` | `credentials:write` | any | Confirm a connect session |
| POST | `/connect-sessions/{session_id}:rebase` | `credentials:connect`, `credentials:write` | any | Resolve an open edit against the binding as it is now |
| POST | `/connect-sessions/{session_id}:reject` | `credentials:write` | any | Reject an agent's connect request |

### `credentials`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/credentials` | `credentials:read`, `owner:credentials:read` | any | List credentials |
| POST | `/credentials` | `credentials:write` | any | Create credential |
| GET | `/credentials/providers` | `credentials:read`, `owner:credentials:read` | any | List credential providers |
| DELETE | `/credentials/{credential_id}` | `credentials:write` | any | Delete credential |
| GET | `/credentials/{credential_id}` | `credentials:read`, `owner:credentials:read` | any | Get credential |
| PATCH | `/credentials/{credential_id}` | `credentials:write` | any | Update or rotate credential |
| GET | `/credentials/{credential_id}/agents` | `credentials:read`, `owner:credentials:read` | any | List agents bound to credential |
| GET | `/credentials/{credential_id}/agents/{agent_id}/permissions` | `credentials:read`, `owner:credentials:read` | any | List binding permission rules |
| PATCH | `/credentials/{credential_id}/agents/{agent_id}/permissions` | `credentials:write` | any | Patch binding permission rules |
| PUT | `/credentials/{credential_id}/agents/{agent_id}/permissions` | `credentials:write` | any | Replace binding permission rules |
| POST | `/credentials/{credential_id}/agents/{agent_id}/permissions:test` | `credentials:read`, `owner:credentials:read` | any | Dry-run permission evaluation |
| DELETE | `/credentials/{credential_id}/agents/{agent_id}/rule-set` | `credentials:write` | any | Detach rule set from binding |
| PUT | `/credentials/{credential_id}/agents/{agent_id}/rule-set` | `credentials:write` | any | Attach rule set to binding |
| POST | `/credentials/{credential_id}/connect` | `credentials:write` | any | Begin OAuth connect flow |
| GET | `/credentials/{credential_id}/connect/{flow_id}/status` | `credentials:read`, `owner:credentials:read` | any | Read OAuth connect flow status |

### `executions`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/executions/holds` | _any authenticated_ | any | List held executions |
| GET | `/executions/holds/{held_execution_id}` | _any authenticated_ | any | Get a held execution |
| GET | `/executions/holds/{held_execution_id}/result` | _any authenticated_ | any | Get a held execution's result |
| POST | `/executions/holds/{held_execution_id}:decide` | _any authenticated_ | any | Approve or deny a held execution |
| POST | `/executions/holds/{held_execution_id}:explain` | _any authenticated_ | any | Explain a held execution |
| POST | `/executions/holds/{held_execution_id}:withdraw` | _any authenticated_ | any | Withdraw a held execution |

### `governed-hosts`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/governed-hosts` | `credentials:read`, `owner:credentials:read` | any | Get the caller's governed host set |

### `integrations`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/integrations/{vendor}/{name}/{version}/connect-options` | `credentials:connect`, `credentials:write` | any | How a connection to an API would be made |

### `integrations:connect`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/integrations:connect` | `credentials:connect`, `credentials:write` | any | Start an integration connect session |

### `integrations:edit-connection`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/integrations:edit-connection` | `credentials:connect`, `credentials:write` | any | Ask to change a credential binding |

### `jobs`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/jobs/{job_id}:cancel` | `jobs:write` | any | Cancel a job |

### `mcp`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/mcp/config-registrations` | _any authenticated_ | any | Report MCP config registration |

### `me`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/me` | _any authenticated_ | any | Get the caller's identity |

### `notes`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/notes` | _any authenticated_ | any | List notes |
| POST | `/notes` | _any authenticated_ | any | Create a note |
| DELETE | `/notes/{note_id}` | _any authenticated_ | any | Delete a note |
| GET | `/notes/{note_id}` | _any authenticated_ | any | Get a note |
| PATCH | `/notes/{note_id}` | _any authenticated_ | any | Update a note |

### `oauth`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/oauth/approval/decision` | `oauth-clients:write` | any | Approve or deny a pending client inline (approval-pending page) |
| POST | `/oauth/introspect` | _any authenticated_ | any | Introspect an OAuth token |
| POST | `/oauth/revoke` | _any authenticated_ | any | Revoke an OAuth token _(Dual-arm (RFC 7009): form-encoded requests authenticate by OAuth client_id lineage binding (public clients, auth method 'none' — the token is revoked only if it was issued to the supplied client_id); JSON requests keep the platform bearer-token contract.)_ |

### `oauth-grants`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/oauth-grants/{grant_id}:revoke` | _any authenticated_ | any | Revoke OAuth grant |

### `permission-rule-sets`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/permission-rule-sets` | `credentials:read`, `owner:credentials:read` | any | List permission rule sets |
| POST | `/permission-rule-sets` | `credentials:write` | any | Create permission rule set |
| DELETE | `/permission-rule-sets/{rule_set_id}` | `credentials:write` | any | Delete permission rule set |
| GET | `/permission-rule-sets/{rule_set_id}` | `credentials:read`, `owner:credentials:read` | any | Get permission rule set |
| PATCH | `/permission-rule-sets/{rule_set_id}` | `credentials:write` | any | Rename or re-describe a permission rule set |
| PUT | `/permission-rule-sets/{rule_set_id}/rules` | `credentials:write` | any | Replace all rules in a permission rule set |

### `permissions`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/permissions` | _any authenticated_ | any | List the permission catalogue |

### `register`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| DELETE | `/register/{agent_id}` | _any authenticated_ | any | Delete a client registration (unsupported) |
| GET | `/register/{agent_id}` | _any authenticated_ | any | Poll an agent registration's status _(Authenticated with the Registration-Access-Token issued at registration (RFC 7592), not a platform bearer token.)_ |
| PUT | `/register/{agent_id}` | _any authenticated_ | any | Update a client registration (unsupported) |

### `system`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/system/version` | _any authenticated_ | any | Running and latest-available app version |

### `users`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/users/me` | _any authenticated_ | any | Get current user |
| POST | `/users/me:change-password` | _any authenticated_ | any | Change own password |

## Public (unauthenticated) (15)


### `admin`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/admin/health` | _public — no auth_ | — | Admin health and first-run status |

### `auth`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/auth/idp` | _public — no auth_ | — | External IdP login descriptor |
| POST | `/auth/login` | _public — no auth_ | — | Log in |

### `error`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/error` | _public — no auth_ | — | Get a browser authorization error |

### `health`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/health` | _public — no auth_ | — | Liveness probe |

### `instance`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/instance` | _public — no auth_ | — | Backend identity |

### `oauth`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/oauth/approval/status` | _public — no auth_ | — | Poll client approval status (approval-pending page) |
| POST | `/oauth/consent/agent` | _public — no auth_ | — | Create the consenting user's first agent inline (consent page) |
| GET | `/oauth/consent/agent/status` | _public — no auth_ | — | Poll pending-agent approval status (consent awaiting page) |
| POST | `/oauth/token` | _public — no auth_ | — | Exchange a grant for OAuth tokens |

### `oauth-clients`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/oauth-clients` | _public — no auth_ | — | Register OAuth client (anonymous DCR) |

### `ready`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| GET | `/ready` | _public — no auth_ | — | Broker readiness (saturation-aware) |

### `register`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/register` | _public — no auth_ | — | Register an agent client |

### `users:create-admin`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/users:create-admin` | _public — no auth_ | — | Create first admin (one-time setup) |

### `users:redeem-invite`

| Method | Path | Permission(s) | Typical caller | Summary |
|---|---|---|---|---|
| POST | `/users:redeem-invite` | _public — no auth_ | — | Redeem invite |
