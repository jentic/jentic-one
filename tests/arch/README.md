# Architecture tests

Executable rules. Each file pins one architectural or drift contract; if a
test here fails, the code (or doc) broke the contract — fix the code, not the
test. Run them all with:

```bash
uv run pytest tests/arch -q
```

`_rules_facts.py` supplies the shared facts the tests assert against, with a
vendored fallback under [`vendored/`](vendored/) guarded by
[`test_rules_facts_vendored.py`](test_rules_facts_vendored.py).

## Docs and generated-artifact drift

- [`test_docs_links.py`](test_docs_links.py) — every relative link in tracked markdown resolves; every `docs/**/*.md` is reachable from `docs/README.md`
- [`test_agent_docs_refs.py`](test_agent_docs_refs.py) — `llms.txt` / `AGENTS.md` links and counts stay true
- [`test_config_reference_conformance.py`](test_config_reference_conformance.py) — `docs/reference/config.md` is byte-equal to its generator's output
- [`test_config_schema_conformance.py`](test_config_schema_conformance.py) — the config JSON Schema (and the CLI's vendored copy) hasn't drifted
- [`test_endpoint_tree.py`](test_endpoint_tree.py) — the endpoint/permission reference matches the live route table
- [`test_openapi_conformance.py`](test_openapi_conformance.py) — OpenAPI specs are well-formed and (control) not drifted
- [`test_install_docs_conformance.py`](test_install_docs_conformance.py) — documented `brew`/`winget`/`scoop` install commands match `cli/.goreleaser.yaml`
- [`test_cosign_identity_pins.py`](test_cosign_identity_pins.py) — every `--certificate-identity` (docs, `install.sh`, the Go updater) names a workflow that exists
- [`test_skill_drift.py`](test_skill_drift.py) — the served skill set stays in lockstep across its copies
- [`test_permission_catalog.py`](test_permission_catalog.py) — the conceptual permission catalogue covers every permission in use
- [`test_revision_pin_regex_matches_spec.py`](test_revision_pin_regex_matches_spec.py) — the broker revision-pin regex matches the OpenAPI spec
- [`test_gateway_routes.py`](test_gateway_routes.py) — the split-deploy gateway (Docker + Helm) routes every backend path to a backend that serves it, carries no dead locations, and both configs share one map
- [`test_ci_pass_markers.py`](test_ci_pass_markers.py) — `tools/ci_pass_markers.py` hashes the same input globs the CI paths filter declares, and computes the marker ids the workflow reads back
- [`test_image_lock_install.py`](test_image_lock_install.py) — every Dockerfile that installs the wheel installs exactly `uv.lock` (hash-checked binary wheels, `--no-deps`, `pip check`)
- [`test_composition_public_api.py`](test_composition_public_api.py) — `jentic_one.composition` public entrypoints and signatures stay in lockstep with `jentic_one.__main__`
- [`test_testing_public_api.py`](test_testing_public_api.py) — the `jentic_one.testing` symbols the extending guide uses exist and are exported
- [`test_testing_introspect_api.py`](test_testing_introspect_api.py) — `jentic_one.testing.introspect` route and scoping introspection contract, scoping-table parity, and module boundary

## Module boundaries and layering

- [`test_module_boundaries.py`](test_module_boundaries.py) — surfaces never import each other; `shared/` imports no surface
- [`test_web_layer.py`](test_web_layer.py) — web layer rules (`web → services → repos → core`)
- [`test_route_auth_gate.py`](test_route_auth_gate.py) — every route on every built app shape (including `shared/web/` and container-installed routes) carries an auth dependency or a justified, non-stale public declaration (`PUBLIC_OPERATION_IDS`); classified from dependency trees, not source text
- [`test_web_links_absolute.py`](test_web_links_absolute.py) — routers build links through `build_link`, never by hand
- [`test_broker_runner_seam.py`](test_broker_runner_seam.py) — the broker execution path stays runner-shaped, not inlined
- [`test_worker_no_inline_dispatch.py`](test_worker_no_inline_dispatch.py) — the async worker holds no inline upstream dispatch
- [`test_no_process_local_state.py`](test_no_process_local_state.py) — no module-level mutable cache in the modules and packages holding cross-request state (it lives on `Context.state_backend` or in the database), and no `MemoryStateBackend` built outside the state factory; process-local exceptions are allowlisted with a reason
- [`test_search_encapsulation.py`](test_search_encapsulation.py) — services and web never import search strategy modules directly
- [`test_no_ml_in_core_surfaces.py`](test_no_ml_in_core_surfaces.py) — core surfaces never import ML embedding modules
- [`test_search_filter_contract.py`](test_search_filter_contract.py) — every built-in search strategy applies the shared pin/active-state/api filter instead of restating it
- [`test_mcp_handler_registration.py`](test_mcp_handler_registration.py) — no MCP handler is registered on the server after `build_mcp_server` returns
- [`test_actor_authority_single_source.py`](test_actor_authority_single_source.py) — only `PermissionResolver` builds an `ActorAuthority`, the user-management and grant guards take one, and only allowlisted modules read the permission-grant tables
- [`test_token_verifier_single_source.py`](test_token_verifier_single_source.py) — every control-plane process shape installs the same platform token-verifier chain
- [`test_no_blocking_dns_in_async_egress.py`](test_no_blocking_dns_in_async_egress.py) — async egress code uses the async URL validators, never a blocking DNS resolve
- [`test_error_handler_consistency.py`](test_error_handler_consistency.py) — MRO-walk error handling lives only in the shared module
- [`test_error_modules.py`](test_error_modules.py) — error modules are named `errors.py`, the broker's error module holds only exception classes, and each operation-discovery error is defined once
- [`test_admin_base_usage.py`](test_admin_base_usage.py), [`test_admin_secrets_isolation.py`](test_admin_secrets_isolation.py), [`test_admin_services_no_sqlalchemy.py`](test_admin_services_no_sqlalchemy.py), [`test_admin_services_style_a.py`](test_admin_services_style_a.py) — the admin surface's model base, secrets isolation, and service style

## Single-import-point facades

- [`test_encryption_facade.py`](test_encryption_facade.py) — only `shared/crypto/` imports `cryptography`
- [`test_metrics_facade.py`](test_metrics_facade.py) — only `shared/metrics.py` imports exporter packages
- [`test_tracing_facade.py`](test_tracing_facade.py) — OTel instrumentation lives only in `shared/tracing.py`
- [`test_no_import_time_otel_providers.py`](test_no_import_time_otel_providers.py) — no test module installs a global OTel provider at import time
- [`test_jwks_single_source.py`](test_jwks_single_source.py) — JWKS key operations consolidated in `shared/auth/jwks.py`
- [`test_no_stdlib_logging.py`](test_no_stdlib_logging.py) — no stdlib `logging.getLogger` in application code

## Database and ORM

- [`test_orm_conventions.py`](test_orm_conventions.py) — ORM model conventions
- [`test_no_backref.py`](test_no_backref.py) — no SQLAlchemy `backref`
- [`test_orm_utc_datetimes.py`](test_orm_utc_datetimes.py) — every ORM timestamp column reads back timezone-aware on every backend (`UTCDateTime`)
- [`test_no_sqlalchemy_tuple_shims.py`](test_no_sqlalchemy_tuple_shims.py) — no SQLAlchemy typed-tuple shims (`Result.tuples()`, `.t`, `Row._tuple()`, `._t`)
- [`test_repeated_failure_counter_threading.py`](test_repeated_failure_counter_threading.py) — every call site that runs repeated-failure detection passes the shared counter
- [`test_keyset_helper.py`](test_keyset_helper.py) — keyset pagination predicates come from `shared/db/keyset.py`, never hand-written
- [`test_advisory_lock_single_source.py`](test_advisory_lock_single_source.py) — transaction-scoped advisory locks go through `shared/db/locks.py`, never hand-rolled `pg_advisory_xact_lock` / `pg_advisory_lock` SQL
- [`test_no_direct_db.py`](test_no_direct_db.py) — model modules never import DB internals directly
- [`test_no_manual_commit.py`](test_no_manual_commit.py) — no production `session.commit()`/`rollback()`
- [`test_migration_single_head.py`](test_migration_single_head.py) — exactly one alembic head per migration tree
- [`test_no_db_mocking.py`](test_no_db_mocking.py) — tests never mock database internals
- [`test_scoping_boundary.py`](test_scoping_boundary.py), [`test_scoping_coverage.py`](test_scoping_coverage.py) — repos stay auth-agnostic, every scoped model is registered, identity is mandatory in scoped surfaces
- [`test_scoped_list_reads.py`](test_scoped_list_reads.py) — every admin/auth/control service list read takes and uses `identity`, or is allowlisted with a reason
- [`test_route_identity_scoping.py`](test_route_identity_scoping.py) — every admin/auth/control/registry authenticated route passes the caller's identity to a service call (not just a helper), or is allowlisted with a reason

## Security, secrets, and audit

- [`test_no_static_secret_defaults.py`](test_no_static_secret_defaults.py) — no config secret ships a static default
- [`test_secrets_are_secretstr.py`](test_secrets_are_secretstr.py) — secret-like config fields are `SecretStr`
- [`test_oauth_client_secret_coupling.py`](test_oauth_client_secret_coupling.py) — the OAuth-client none↔NULL-secret-hash coupling stays pinned
- [`test_oauth_app_registration_invariants.py`](test_oauth_app_registration_invariants.py) — `credentials.oauth_app_registration_id` is written only by the registration service or the connect-session flow
- [`test_no_system_actor.py`](test_no_system_actor.py) — the removed "system" actor never comes back
- [`test_origin_propagation.py`](test_origin_propagation.py) — every audit record carries an origin
- [`test_instance_id_stable.py`](test_instance_id_stable.py) — the telemetry instance id is never regenerated

## Telemetry

- [`test_telemetry_consent_gate.py`](test_telemetry_consent_gate.py) — telemetry never sends without explicit opt-in
- [`test_telemetry_no_pii.py`](test_telemetry_no_pii.py) — the telemetry wire payload can carry no PII by construction

## Conventions

- [`test_commit_convention.py`](test_commit_convention.py) — the conventional-commit contract the commit-msg hook enforces
- [`test_no_inline_imports.py`](test_no_inline_imports.py) — all imports at module level
- [`test_no_test_classes.py`](test_no_test_classes.py) — pytest-style tests only, no `class Test*`
- [`test_service_list_naming.py`](test_service_list_naming.py) — service-layer list naming
- [`test_openapi_metadata.py`](test_openapi_metadata.py) — every generated operation carries the spec metadata catalogue
