"""CLI entry point for jentic-one."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import os
import sys
from collections import Counter
from getpass import getpass
from pathlib import Path

import structlog
import uvicorn
from fastapi import FastAPI

from jentic_one.admin.services._support.passwords import MIN_PASSWORD_LENGTH
from jentic_one.admin.services.auth_service import AuthService
from jentic_one.admin.services.errors import (
    AdminServiceError,
    SetupAlreadyCompleteError,
    UserEmailNotFoundError,
)
from jentic_one.control.services.credential_identity_repair import (
    CredentialIdentityRepairService,
)
from jentic_one.control.services.rule_base_path_rewrite import RuleBasePathRewriteService
from jentic_one.control.services.toolkit_export import ToolkitExportError, ToolkitExportService
from jentic_one.control.services.toolkit_flattening import Finding, ToolkitFlatteningService
from jentic_one.registry.services.api_path_shapes import RegistryApiPathShapeReader
from jentic_one.shared.audit import record_audit
from jentic_one.shared.auth.federation.documents import federation_documents
from jentic_one.shared.config import (
    AppConfig,
    broker_links_root_on_broker,
    check_public_url_consistency,
    has_spa_platform_client,
    load_config,
    oneshot_config_source_active,
    resolved_auth_base_url,
)
from jentic_one.shared.context import Context
from jentic_one.shared.crypto.errors import EncryptionBackendError
from jentic_one.shared.crypto.rotation_run import (
    KeyRotationOutcome,
    inventory_key_usage,
    outcome_as_dict,
    run_key_rotation,
)
from jentic_one.shared.logging import configure_logging
from jentic_one.shared.metrics import configure_metrics
from jentic_one.shared.models import Origin
from jentic_one.shared.models.audit import AuditAction, AuditTargetType
from jentic_one.shared.models.credential_identity_repair import IdentityRepairBackupError
from jentic_one.shared.tracing import configure_tracing
from jentic_one.shared.url import is_loopback_host
from jentic_one.shared.web.app_factory import (
    SURFACE_MODULES,
    _include_extra_routers,
    create_combined_app,
    install_platform_token_verifier,
)
from jentic_one.shared.web.container import AppContainer
from jentic_one.wiring import build_default_container
from jentic_one.wiring import install_broker_registry_resolver as _install_broker_registry_resolver
from jentic_one.wiring import (
    install_control_catalog_auto_importer as _install_control_catalog_auto_importer,
)
from jentic_one.wiring import (
    install_control_security_schemes_lookup as _install_control_security_schemes_lookup,
)

SURFACE_DB_DEPS: dict[str, set[str]] = {
    # Auth reaches the control DB to resolve credential names for the /me
    # whoami response (issue #686) — the binding row lives in the admin DB but
    # the credential name lives in the control DB — and to delete the
    # agent-keyed control rows when a binding or an agent is purged.
    "auth": {"admin", "control"},
    "broker": {"admin", "control", "registry"},
    # Every standalone surface in SURFACES_NEEDING_AUTH verifies callers locally
    # via the platform token verifier (install_platform_token_verifier), whose
    # ApiKeyResolver and PermissionService resolve API keys / permissions against
    # the admin DB.
    # Without this, a standalone control/registry process crashes at boot with
    # "Access to 'admin' database is not allowed in this context" — the failure
    # mode behind the parts-mode Helm smoke timeouts.
    "control": {"admin"},
    # Registry additionally reads the control DB: GET /governed-hosts derives
    # the caller's credential scopes from control's credentials table, keyed by
    # the identity's admin agent_credential_bindings (issue #1278), and
    # ApiService's binding reconciliation touches it opportunistically. Without
    # it, a standalone registry surface (parts-mode deploy) answers
    # /governed-hosts with a 500.
    "registry": {"admin", "control"},
}

SURFACES_NEEDING_AUTH: set[str] = {"admin", "control", "registry", "broker"}

# Surfaces that resolve credential providers through ``Context.providers``
# (control's connect flows, the broker's token refresh), so their process must
# merge the DB-backed provider configs at boot. Admin writes those configs and
# refreshes explicitly after each write; registry and auth never resolve a
# provider. Booting the refresh anywhere else is wasted work at best, and on a
# surface that is not handed the credential keyset (standalone registry) it
# cannot decrypt the stored client secrets at all.
PROVIDER_REGISTRY_SURFACES: frozenset[str] = frozenset({"control", "broker"})


def _expand_allowed_dbs(apps: list[str], config: AppConfig) -> set[str]:
    """Expand surface list into the full set of required DB names."""
    allowed = set(apps)
    for surface in apps:
        allowed |= SURFACE_DB_DEPS.get(surface, set())
    # The /mcp mount's search/inspect/catalog tools call the registry services
    # in-process, so a control-plane process serving the
    # mount needs the registry DB even when the registry surface itself is
    # deployed elsewhere. Gated on the flag: with MCP off nothing widens.
    if "control" in apps and config.server.mcp.enabled:
        allowed.add("registry")
    return allowed


def _build_context(config: AppConfig, apps: list[str]) -> Context:
    """The serving process's Context: DB access and boot work scoped to ``apps``."""
    return Context(
        config,
        allowed_dbs=_expand_allowed_dbs(apps, config),
        surfaces=frozenset(apps),
        refresh_providers_on_boot=not PROVIDER_REGISTRY_SURFACES.isdisjoint(apps),
    )


def _build_app(
    ctx: Context,
    apps: list[str],
    *,
    container: AppContainer | None = None,
) -> FastAPI:
    """Build the appropriate FastAPI application based on enabled surfaces.

    ``container`` is the integrator's composition seam: when omitted the
    process's default container (:func:`jentic_one.wiring.build_default_container`)
    is used. A caller that passes its own (for example one carrying extra
    routers or an injected ``Broker``) gets it on the combined app and on every
    standalone surface whose factory accepts one (control, auth, broker), with
    the same post-build wiring (the broker's registry resolver) the default
    path installs. On a standalone surface whose factory takes only ``ctx``
    (registry, admin), the container's extra routers and installers are
    mounted on the default app.
    """
    if "broker" in apps and len(apps) > 1:
        raise RuntimeError("broker must run as the sole surface; do not bundle it with others")
    if container is None:
        container = build_default_container(ctx, apps=apps)
    if len(apps) == 1:
        surface = apps[0]
        mod = importlib.import_module(SURFACE_MODULES[surface])
        # Thread the container into every standalone surface factory that
        # accepts it (control, auth, broker); on surfaces whose factory takes
        # only ``ctx``, mount container extra routers and installers directly.
        if "container" in inspect.signature(mod.create_app).parameters:
            app: FastAPI = mod.create_app(ctx, container=container)
        else:
            app = mod.create_app(ctx)
            _include_extra_routers(app, container.extra_routers)
            for installer in container.extra_installers:
                installer(app, ctx)
        # Safety net: create_surface_app installs the platform verifier on every
        # control-plane surface (the broker installs its own), so this only fires
        # for a factory that installs neither.
        if surface in SURFACES_NEEDING_AUTH:
            install_platform_token_verifier(app, ctx, replace=False)
        if surface == "broker" and ctx.is_db_allowed("registry"):
            _install_broker_registry_resolver(app, ctx)
        # Standalone control: enable catalog auto-import only when the process
        # has registry-DB access (MCP-enabled configs widen the DB deps). A
        # process without registry DB can't reach the catalog manifest anyway.
        if surface == "control" and ctx.is_db_allowed("registry"):
            _install_control_catalog_auto_importer(app, ctx)
            _install_control_security_schemes_lookup(app, ctx)
        return app
    app = create_combined_app(ctx, apps, container=container)
    if "broker" in apps and ctx.is_db_allowed("registry"):
        _install_broker_registry_resolver(app, ctx)
    # Combined shape: install the auto-importer whenever control ships in the
    # same process as the registry, so a connect finishing in this process can
    # kick off an import in the same process too.
    if "control" in apps and ctx.is_db_allowed("registry"):
        _install_control_catalog_auto_importer(app, ctx)
        _install_control_security_schemes_lookup(app, ctx)
    return app


def _service_name() -> str:
    return os.getenv("OTEL_SERVICE_NAME", "jentic-one")


def create_app() -> FastAPI:
    """Factory entry point for uvicorn (used with `factory=True` for reload mode).

    Loads configuration from the environment on each invocation so reload
    workers pick up the same settings as the parent process.
    """
    config = load_config()
    configure_logging(config)
    configure_tracing(_service_name(), config.observability.tracing)
    configure_metrics(_service_name(), config.observability.metrics)
    apps = config.apps
    ctx = _build_context(config, apps)
    return _build_app(ctx, apps)


def _serve() -> None:
    """Load config, build context, and run the server."""
    config = load_config()
    # Configure logging up front so any startup warnings below (URL-consistency,
    # SQLite-reload) are emitted in the standard structured format. The reload
    # branch re-execs into uvicorn factory workers that configure their own
    # logging; the single-process path skips re-configuring since it's done here.
    configure_logging(config)
    logger = structlog.get_logger(__name__)

    # Warn (never fail) when an explicitly configured public URL's origin does
    # not match the serving origin — the classic "OAuth redirect points at the
    # wrong port" misconfiguration (issue #818). Unset URLs self-derive and are
    # skipped. Behind a reverse proxy the operator sets server.public_base_url,
    # which then becomes the expected origin — no false positive.
    for mismatch in check_public_url_consistency(config):
        logger.warning(
            "public_url_origin_mismatch",
            field=mismatch.field,
            configured=mismatch.configured,
            expected=mismatch.expected,
            detail=(
                "configured public URL origin does not match the serving origin; "
                "links/callbacks built from it may be unreachable. Set "
                "server.public_base_url to the deployment's public origin, or "
                "align this field with it."
            ),
        )

    # A standalone broker answers held and async calls with links into the
    # admin app (review page, /jobs, approvals). Unpinned, they follow the
    # broker's own origin and lead nowhere. Name the fix.
    if broker_links_root_on_broker(config):
        logger.warning(
            "broker_jobs_api_base_url_unset",
            detail=(
                "this broker runs without the admin app and broker.jobs_api_base_url "
                "is unset, so a held call's review_url and the _links of held and "
                "async executions point at the broker, which does not serve them. Set "
                "broker.jobs_api_base_url (JENTIC__BROKER__JOBS_API_BASE_URL) to the "
                "admin API and web UI origin."
            ),
        )

    # The SPA platform client is synthesized from the resolved origin when
    # config omits it; a plain-http non-loopback origin can't host one, and
    # SPA login then fails with a generic redirect_uri error. Name the fix.
    if "auth" in config.apps and not has_spa_platform_client(config):
        logger.warning(
            "spa_platform_client_unavailable",
            origin=resolved_auth_base_url(config),
            detail=(
                "no 'jentic-one-spa' platform client could be registered for this "
                "origin (platform redirect URIs must be https or loopback), so SPA "
                "login will fail. Set server.public_base_url to the https origin "
                "the browser uses, or declare auth.platform_clients explicitly."
            ),
        )

    # With no configured public origin on a non-loopback bind, request-scoped
    # URLs (OAuth connect callback, discovery issuer) follow the request's Host
    # header. Say so once, so an operator behind a proxy knows to pin it.
    if (
        not config.server.public_base_url
        and not config.auth.canonical_base_url
        and not is_loopback_host(config.server.host)
    ):
        logger.info(
            "public_base_url_derived_from_request",
            detail=(
                "server.public_base_url is unset on a non-loopback bind; public "
                "URLs derive from each request's Host header. Pin "
                "server.public_base_url behind a reverse proxy or TLS terminator."
            ),
        )

    # Reload mode spawns multiple uvicorn worker processes. A SQLite admin DB is a
    # single file that does not support concurrent writer processes, so reload
    # against it reintroduces the `database is locked` contention this fix targets
    # (see issue #648). Honour reload only when the admin DB is not SQLite. The
    # guard intentionally inspects only the *admin* backend — that is #648's
    # token-mint path; a SQLite registry/control DB under reload would still
    # contend, but that is out of scope here.
    reload_enabled = config.server.reload
    if reload_enabled and config.databases.admin.backend == "sqlite":
        logger.warning(
            "reload_disabled_sqlite_admin_db",
            detail=(
                "server.reload ignored: a SQLite admin DB does not support multiple "
                "writer processes; running a single worker instead."
            ),
        )
        reload_enabled = False
    if reload_enabled and oneshot_config_source_active():
        # The reload worker is a separate process that re-loads config from the
        # environment (see create_app); a one-shot source (pipe / /dev/fd) is
        # already drained in this process and would hang or fail the worker's
        # read. Degrade to a single process instead of hanging boot.
        logger.warning(
            "reload_disabled_oneshot_config_source",
            detail=(
                "server.reload ignored: the config came from a one-shot source "
                "(pipe / /dev/fd) that a reload worker process cannot re-read; "
                "running a single worker instead."
            ),
        )
        reload_enabled = False

    if reload_enabled:
        uvicorn.run(
            "jentic_one.__main__:create_app",
            host=config.server.host,
            port=config.server.port,
            reload=True,
            factory=True,
        )
        return

    configure_tracing(_service_name(), config.observability.tracing)
    configure_metrics(_service_name(), config.observability.metrics)
    apps = config.apps
    ctx = _build_context(config, apps)
    app = _build_app(ctx, apps)
    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
    )


async def _create_admin(
    *,
    email: str | None,
    first_name: str,
    last_name: str,
    password: str | None,
) -> int:
    """Create the first admin user (one-time first-run setup).

    Prompts interactively for any missing field. Password may also be supplied
    on stdin (when not a TTY) so operator wrappers like ``jenticctl setup`` can
    pipe it without it landing in shell history or the process table.
    """
    config = load_config()
    configure_logging(config)

    if email is None:
        email = input("Admin email: ").strip()
    if not email:
        print("error: email is required", file=sys.stderr)
        return 2

    if password is None:
        if sys.stdin.isatty():
            password = getpass(f"Admin password (min {MIN_PASSWORD_LENGTH} chars): ")
            confirm = getpass("Confirm password: ")
            if password != confirm:
                print("error: passwords do not match", file=sys.stderr)
                return 2
        else:
            password = sys.stdin.readline().rstrip("\n")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(
            f"error: password must be at least {MIN_PASSWORD_LENGTH} characters",
            file=sys.stderr,
        )
        return 2

    async with Context(config, allowed_dbs={"admin"}, start_encryption=False) as ctx:
        auth_svc = AuthService(ctx)
        try:
            await auth_svc.bootstrap_admin(
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
            )
        except SetupAlreadyCompleteError:
            print(
                "error: setup already complete — an admin account already exists. "
                "Use the admin UI to manage users.",
                file=sys.stderr,
            )
            return 3
        except AdminServiceError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    print(f"==> Admin account created for {email}. You can now sign in.", flush=True)
    return 0


async def _reset_password(
    *,
    email: str | None,
    password: str | None,
) -> int:
    """Operator-initiated password reset for an existing user.

    Sets a temporary password and forces the user to change it at next login
    (``must_change_password``). The operator never learns the user's standing
    password. Password may be supplied on stdin (when not a TTY) so wrappers like
    ``jenticctl reset-password`` can pipe it without it landing in shell history
    or the process table.
    """
    config = load_config()
    configure_logging(config)

    if email is None:
        email = input("User email: ").strip()
    if not email:
        print("error: email is required", file=sys.stderr)
        return 2

    if password is None:
        if sys.stdin.isatty():
            password = getpass(f"Temporary password (min {MIN_PASSWORD_LENGTH} chars): ")
            confirm = getpass("Confirm password: ")
            if password != confirm:
                print("error: passwords do not match", file=sys.stderr)
                return 2
        else:
            password = sys.stdin.readline().rstrip("\n")
    if len(password) < MIN_PASSWORD_LENGTH:
        print(
            f"error: password must be at least {MIN_PASSWORD_LENGTH} characters",
            file=sys.stderr,
        )
        return 2

    async with Context(config, allowed_dbs={"admin"}, start_encryption=False) as ctx:
        auth_svc = AuthService(ctx)
        try:
            await auth_svc.reset_password(email=email, temporary_password=password)
        except UserEmailNotFoundError:
            print(f"error: no user found with email {email}", file=sys.stderr)
            return 3
        except AdminServiceError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    print(
        f"==> Temporary password set for {email}. They must change it at next sign-in.",
        flush=True,
    )
    return 0


def _write_report(findings: list[Finding], report_path: str | None) -> None:
    """Emit one JSON line per finding, to ``report_path`` or stdout."""
    if report_path is None:
        for finding in findings:
            print(json.dumps(finding.as_dict()), flush=True)
        return
    with open(report_path, "w", encoding="utf-8") as fh:
        for finding in findings:
            fh.write(json.dumps(finding.as_dict()) + "\n")


async def _flatten_toolkits(
    *,
    diff_only: bool,
    report_path: str | None,
    verify: bool,
    acknowledge: bool,
) -> int:
    """Run the theme-5 Phase 6a flattening job (or its verify mode).

    Default mode derives direct agent↔credential bindings from the toolkit
    graph (idempotent — re-run and confirm zero creations, the
    double-run-and-diff check). ``--verify`` runs the R-02 queries instead;
    ``--verify --acknowledge`` additionally writes the sentinel row Phase
    6b's drop migrations require. One JSONL report line per finding.
    """
    config = load_config()
    configure_logging(config)

    async with Context(config, allowed_dbs={"admin", "control"}, start_encryption=False) as ctx:
        svc = ToolkitFlatteningService(ctx)
        if verify:
            result = await svc.verify(acknowledge=acknowledge)
            _write_report(result.findings, report_path)
            print(
                f"==> verify {'PASSED' if result.passed else 'FAILED'}: "
                f"{result.legacy_pair_count} legacy pair(s), "
                f"{result.direct_binding_count} direct binding(s), "
                f"{result.missing_pair_count} missing, "
                f"{result.unbackfilled_execution_name_count} execution name(s) unbackfilled, "
                f"{result.live_unmigrated_key_count} live unmigrated toolkit key(s), "
                f"{len(result.findings)} report line(s).",
                file=sys.stderr,
                flush=True,
            )
            if acknowledge:
                print(
                    "==> acknowledgement recorded — Phase 6b drops are unblocked."
                    if result.acknowledged
                    else "==> acknowledgement REFUSED: verification failed; resolve "
                    "the verify_* report lines (run flatten-toolkits for missing pairs "
                    "or names; retire or revoke live toolkit keys), then re-verify.",
                    file=sys.stderr,
                    flush=True,
                )
            return 0 if result.passed else 1

        run = await svc.run(diff_only=diff_only)
        _write_report(run.findings, report_path)
        verb = "would create" if diff_only else "created"
        print(
            f"==> {run.pairs_total} legacy pair(s): {verb} {run.created} binding(s), "
            f"{run.already_present} already present, "
            f"{run.backfilled_execution_names} execution name(s) backfilled, "
            f"{len(run.findings)} report line(s).",
            file=sys.stderr,
            flush=True,
        )
        if not diff_only:
            print(
                "==> Re-run this command and confirm it reports zero creations "
                "(double-run-and-diff), then run with --verify.",
                file=sys.stderr,
                flush=True,
            )
    return 0


async def _rewrite_rule_base_paths(*, diff_only: bool, report_path: str | None) -> int:
    """Rewrite binding rules that carry an API's server base path (#1424).

    Rules are enforced on the spec-relative path; a ``prefix``/``exact`` rule
    written as ``/eu/widgets`` for a server ``http://host/{region}`` matches
    nothing. This rewrites each such rule to its spec-relative form when that
    is unambiguous and reports the rest. One JSONL report line per finding.
    """
    config = load_config()
    configure_logging(config)

    async with Context(
        config, allowed_dbs={"admin", "control", "registry"}, start_encryption=False
    ) as ctx:
        svc = RuleBasePathRewriteService(ctx, shapes=RegistryApiPathShapeReader(ctx))
        run = await svc.run(diff_only=diff_only)
    lines = [json.dumps(f.as_dict()) for f in run.findings]
    if report_path is None:
        for line in lines:
            print(line, flush=True)
    else:
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.writelines(line + "\n" for line in lines)
    verb = "would rewrite" if diff_only else "rewrote"
    print(
        f"==> {run.rules_scanned} path rule(s) scanned: {verb} {run.rewritten}, "
        f"{run.skipped} need manual review (see the 'skipped'/'conflict' report lines).",
        file=sys.stderr,
        flush=True,
    )
    # Non-zero while anything needs a human, so automation can't mistake a
    # partial run for done.
    return 1 if run.skipped else 0


async def _export_toolkits(*, out_path: str | None, import_path: str | None) -> int:
    """Export the five legacy toolkit tables, or re-import an export file."""
    config = load_config()
    configure_logging(config)

    async with Context(config, allowed_dbs={"admin", "control"}, start_encryption=False) as ctx:
        svc = ToolkitExportService(ctx)
        if import_path is not None:
            try:
                with open(import_path, encoding="utf-8") as fh:
                    document = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                print(f"error: cannot read {import_path}: {exc}", file=sys.stderr)
                return 2
            try:
                outcome = await svc.import_document(document)
            except ToolkitExportError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            for table in sorted(outcome.inserted):
                print(
                    f"==> {table}: {outcome.inserted[table]} inserted, "
                    f"{outcome.skipped_existing[table]} already present.",
                    file=sys.stderr,
                    flush=True,
                )
            return 0

        document = await svc.export()
        assert out_path is not None  # argparse enforces the either/or
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(document, fh)
            fh.write("\n")
        counts = ", ".join(
            f"{table}={body['row_count']}" for table, body in document["tables"].items()
        )
        print(
            f"==> exported to {out_path} ({counts}). The file embeds key hash "
            "digests — store it like a secrets backup.",
            file=sys.stderr,
            flush=True,
        )
    return 0


async def _repair_credential_identities(
    *,
    dry_run: bool,
    report_path: str | None,
    backup_out: str | None,
    restore_path: str | None,
) -> int:
    """Analyse, repair, back up, or restore vendor-doubled (#1079) and path-derived (#1388) rows."""
    config = load_config()
    configure_logging(config)

    async with Context(
        config,
        allowed_dbs={"admin", "control", "registry"},
        refresh_providers_on_boot=False,
        start_encryption=False,
    ) as ctx:
        svc = CredentialIdentityRepairService(ctx)
        if restore_path is not None:
            try:
                with open(restore_path, encoding="utf-8") as fh:
                    document = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                print(f"error: cannot read {restore_path}: {exc}", file=sys.stderr)
                return 2
            try:
                restored = await svc.restore_backup(document, dry_run=dry_run)
            except IdentityRepairBackupError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            verb = "would restore" if dry_run else "restored"
            print(
                f"==> {verb} apis={restored.restored_apis}, "
                f"credentials={restored.restored_credentials}, "
                f"connect_sessions={restored.restored_connect_sessions} "
                f"({restored.already_restored} already at pre-repair state).",
                file=sys.stderr,
                flush=True,
            )
            return 0

        if backup_out is not None and not dry_run:
            # Capture and persist the pre-mutation backup before applying any DB writes.
            preview = await svc.run(dry_run=True)
            with open(backup_out, "w", encoding="utf-8") as fh:
                json.dump(preview.backup, fh)
                fh.write("\n")

        run = await svc.run(dry_run=dry_run)
        if backup_out is not None:
            with open(backup_out, "w", encoding="utf-8") as fh:
                json.dump(run.backup, fh)
                fh.write("\n")

    lines = [json.dumps(f.as_dict()) for f in run.findings]
    if report_path is None:
        for line in lines:
            print(line, flush=True)
    else:
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.writelines(line + "\n" for line in lines)

    verb = "would repair" if dry_run else "repaired"
    print(
        f"==> scanned {run.apis_scanned} API(s) and {run.credentials_scanned} credential(s): "
        f"{verb} apis={run.repaired_apis}, credentials={run.repaired_credentials}, "
        f"connect_sessions={run.repaired_connect_sessions}; "
        f"unresolvable={run.unresolvable_count}, conflicts={run.conflict_count}.",
        file=sys.stderr,
        flush=True,
    )
    return 1 if (run.failed_closed or run.unresolvable_count > 0) else 0


def _federation_documents(out_dir: str) -> int:
    """Write the federation issuer's discovery document and JWKS under ``out_dir``.

    Reads ``auth.federation`` from the usual config sources and writes public
    material only (``published`` and the public halves of any
    ``signing``); it opens no database. Upload the directory's contents
    under the issuer URL's path for static hosting.
    """
    config = load_config().auth.federation
    if not config.issuer:
        print("auth.federation.issuer is not set", file=sys.stderr)
        return 1
    if not config.published and not config.signing:
        print(
            "auth.federation has no keys to publish (set published or signing)",
            file=sys.stderr,
        )
        return 1
    root = Path(out_dir)
    for relative, body in federation_documents(config).by_path().items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        print(target)
    return 0


async def _rotate_encryption_keys(
    *,
    dry_run: bool,
    retire_key_id: str | None,
    batch_size: int,
    max_batches: int | None,
    report_path: str | None,
) -> int:
    """Re-encrypt every stored credential value with the active key, then verify.

    Run after adding a key to ``credentials.encryption.entries``, pointing
    ``active_id`` at it, and restarting every process. Resumable and
    idempotent: values already on their write key are skipped.

    Deprecated in favour of ``keys rotate`` and ``keys verify-retired``; its
    flags, behaviour and exit codes are unchanged.
    """
    print(
        "warning: `rotate-encryption-keys` is deprecated; use `keys rotate`, "
        "`keys verify-retired` and `keys status` instead.",
        file=sys.stderr,
        flush=True,
    )
    config = load_config()
    configure_logging(config)

    try:
        async with Context(
            config, allowed_dbs={"admin", "control"}, refresh_providers_on_boot=False
        ) as ctx:
            if not ctx.encryption_enabled:
                print(
                    "error: no encryption keyset is configured (credentials.encryption.entries)",
                    file=sys.stderr,
                )
                return 2
            outcome = await run_key_rotation(
                ctx.encryption,
                control_db=ctx.control_db,
                admin_db=ctx.admin_db,
                dry_run=dry_run,
                retire_key_id=retire_key_id,
                batch_size=batch_size,
                max_batches=max_batches,
            )
    except EncryptionBackendError as exc:
        # The backend failed outside a single value (startup check, or a write key
        # for a rewrite). Batches already committed stay rewritten; a re-run resumes.
        print(
            f"error: encryption backend {exc.backend!r} failed ({exc.code}): {exc}. "
            "Batches already written are kept; run the command again to continue.",
            file=sys.stderr,
        )
        return 1

    _write_rotation_outcome(outcome, report_path)
    return 0 if outcome.verified else 1


def _write_rotation_outcome(outcome: KeyRotationOutcome, report_path: str | None) -> None:
    """Write the JSON report (stdout or *report_path*) and the summary lines on stderr."""
    document = outcome_as_dict(outcome)
    if report_path is None:
        print(json.dumps(document), flush=True)
    else:
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(document, fh, indent=2)
            fh.write("\n")

    if outcome.rotation is not None:
        rotation = outcome.rotation
        print(
            f"==> rewrote {rotation.rotated_values} value(s) in {rotation.rotated_rows} row(s) "
            f"to key '{rotation.active_key_id}' ({rotation.batches_executed} batch(es), "
            f"{len(rotation.failures)} failure(s)).",
            file=sys.stderr,
            flush=True,
        )
    if outcome.inventory is not None:
        inventory = outcome.inventory
        counts = ", ".join(
            f"{key}={count}" for key, count in sorted(inventory.counts_by_key_after.items())
        )
        print(
            f"==> {inventory.scanned_values} stored value(s) by key: {counts or 'none'}; "
            f"{inventory.remaining_non_active_values} still to rewrite, "
            f"{len(inventory.failures)} failure(s).",
            file=sys.stderr,
            flush=True,
        )
    if outcome.aborted:
        status = "STOPPED"
    elif outcome.verified:
        status = "PASSED"
    else:
        status = "PARTIAL" if outcome.partial else "FAILED"
    print(f"==> {status}: {outcome.detail}", file=sys.stderr, flush=True)


#: Exit codes of the ``keys`` commands. ``2`` stays argparse's usage error.
_KEYS_EXIT_OK = 0
_KEYS_EXIT_FAILED = 1
_KEYS_EXIT_BACKEND = 3
_KEYS_EXIT_PARTIAL = 4
#: The actor of a ``keys rotate`` audit row: an operator command, not an
#: authenticated actor (``tests/arch/test_no_system_actor.py`` forbids a bare
#: "system"; ``system:job`` is the precedent for job-written rows).
_KEYS_AUDIT_ACTOR_TYPE = "system:cli"
_KEYS_DEFAULT_ACTOR = "keys-cli"


def _keys_exit_code(outcome: KeyRotationOutcome) -> int:
    if outcome.aborted:
        return _KEYS_EXIT_BACKEND
    if outcome.partial:
        return _KEYS_EXIT_PARTIAL
    return _KEYS_EXIT_OK if outcome.verified else _KEYS_EXIT_FAILED


async def _record_rotation_audit(ctx: Context, outcome: KeyRotationOutcome, actor: str) -> None:
    """One ``rotate`` / ``encryption_key`` audit row for a ``keys rotate`` run.

    Key ids and counts only, never ciphertext.
    """
    rotation = outcome.rotation
    final = outcome.inventory or rotation
    target = rotation.active_key_id if rotation is not None else ctx.encryption.active_key_id
    failures = final.failures if final is not None else []
    async with ctx.admin_db.transaction() as session:
        await record_audit(
            session,
            action=AuditAction.ROTATE,
            target_type=AuditTargetType.ENCRYPTION_KEY,
            target_id=target,
            actor_type=_KEYS_AUDIT_ACTOR_TYPE,
            actor_id=actor,
            origin=Origin.CLI,
            before={
                "counts_by_key": dict(rotation.counts_by_key_before) if rotation else {},
            },
            after={
                "counts_by_key": dict(final.counts_by_key_after) if final else {},
                "rotated_values": rotation.rotated_values if rotation else 0,
                "failures_by_kind": dict(sorted(Counter(f.kind for f in failures).items())),
                "verified": outcome.verified,
                "partial": outcome.partial,
                "aborted": outcome.aborted,
                "abort_cause": outcome.abort_cause,
                "backend": getattr(ctx.encryption, "backend", None),
                "max_rps": outcome.max_rps,
            },
        )


async def _keys_command(args: argparse.Namespace) -> int:
    """Run ``keys status``, ``keys rotate`` or ``keys verify-retired``.

    Starts encryption in strict mode: a backend key that is not ready stops the
    command before it scans (exit 3). A backend failure during the scan stops
    the run too (exit 3); batches already written are kept.
    """
    config = load_config()
    configure_logging(config)
    command = args.keys_command
    actor = getattr(args, "actor", None) or os.environ.get("JENTIC_OPERATOR") or _KEYS_DEFAULT_ACTOR
    audit_error: Exception | None = None
    try:
        async with Context(
            config,
            allowed_dbs={"admin", "control"},
            refresh_providers_on_boot=False,
            require_encryption_ready=True,
        ) as ctx:
            if not ctx.encryption_enabled:
                print(
                    "error: no encryption keyset is configured (credentials.encryption.entries)",
                    file=sys.stderr,
                )
                return 2
            if command == "status":
                outcome = await inventory_key_usage(
                    ctx.encryption,
                    control_db=ctx.control_db,
                    admin_db=ctx.admin_db,
                    batch_size=args.batch_size,
                    max_rps=args.max_rps,
                )
            elif command == "verify-retired":
                outcome = await run_key_rotation(
                    ctx.encryption,
                    control_db=ctx.control_db,
                    admin_db=ctx.admin_db,
                    dry_run=True,
                    retire_key_id=args.key_id,
                    batch_size=args.batch_size,
                    max_rps=args.max_rps,
                )
            else:
                outcome = await run_key_rotation(
                    ctx.encryption,
                    control_db=ctx.control_db,
                    admin_db=ctx.admin_db,
                    dry_run=args.dry_run,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    max_rps=args.max_rps,
                )
                if not args.dry_run:
                    try:
                        await _record_rotation_audit(ctx, outcome, actor)
                    except Exception as exc:
                        audit_error = exc
    except EncryptionBackendError as exc:
        # Strict startup: a key the backend serves is not ready, so nothing was scanned.
        print(
            f"error: encryption backend {exc.backend!r} is not ready ({exc.code}): {exc}. "
            "Nothing was scanned; restore access to the key and run the command again.",
            file=sys.stderr,
        )
        return _KEYS_EXIT_BACKEND

    _write_rotation_outcome(outcome, args.report)
    code = _keys_exit_code(outcome)
    if audit_error is not None:
        # An audit gap must never look like a clean run. Rewritten rows are kept;
        # a re-run (which resumes) records the row.
        print(
            f"error: the rotation audit row could not be written ({type(audit_error).__name__}); "
            "run the command again to record it.",
            file=sys.stderr,
        )
        return code or _KEYS_EXIT_FAILED
    return code


def main(argv: list[str] | None = None) -> int:
    """Dispatch CLI subcommands. With no subcommand, run the server."""
    parser = argparse.ArgumentParser(prog="jentic_one", description="jentic-one service CLI.")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="Run the HTTP server (default).")

    create_admin = sub.add_parser(
        "create-admin",
        help="Create the first admin user (one-time first-run setup).",
    )
    create_admin.add_argument("--email", help="Admin email (prompted if omitted).")
    create_admin.add_argument(
        "--password",
        help="Admin password (prompted, or read from stdin when non-interactive, if omitted).",
    )
    create_admin.add_argument("--first-name", default="Admin", help="First name (default: Admin).")
    create_admin.add_argument("--last-name", default="User", help="Last name (default: User).")

    reset_password = sub.add_parser(
        "reset-password",
        help="Set a temporary password for an existing user (forces change at next sign-in).",
    )
    reset_password.add_argument("--email", help="User email (prompted if omitted).")
    reset_password.add_argument(
        "--password",
        help="Temporary password (prompted, or read from stdin when non-interactive, if omitted).",
    )

    flatten = sub.add_parser(
        "flatten-toolkits",
        help=(
            "Derive direct agent-credential bindings from the toolkit graph "
            "(theme-5 Phase 6a; idempotent, operator-invoked)."
        ),
    )
    flatten.add_argument(
        "--diff-only",
        action="store_true",
        help="Report what a run would create without writing anything.",
    )
    flatten.add_argument(
        "--report",
        metavar="PATH",
        help="Write the JSONL report here instead of stdout.",
    )
    flatten.add_argument(
        "--verify",
        action="store_true",
        help=(
            "Run the verification queries instead of flattening: every legacy "
            "(agent, credential) pair must exist as a direct binding."
        ),
    )
    flatten.add_argument(
        "--acknowledge",
        action="store_true",
        help=(
            "With --verify: record the operator acknowledgement that gates the "
            "Phase-6b drop migrations. Refused unless the verification passes "
            "in this same invocation."
        ),
    )

    rewrite_rules = sub.add_parser(
        "rewrite-rule-base-paths",
        help=(
            "Rewrite binding permission rules written against the full upstream "
            "path (server base included) to their spec-relative form "
            "(idempotent, operator-invoked). Exits 1 when any rule needs manual review."
        ),
    )
    rewrite_rules.add_argument(
        "--diff-only",
        action="store_true",
        help="Report what a run would rewrite without writing anything.",
    )
    rewrite_rules.add_argument(
        "--report",
        metavar="PATH",
        help="Write the JSONL report here instead of stdout.",
    )

    export_toolkits = sub.add_parser(
        "export-toolkits",
        help=(
            "Export the five legacy toolkit tables to a re-importable JSON file "
            "(theme-5 Phase 6a; the only row-restoring rollback after Phase 6b)."
        ),
    )
    export_group = export_toolkits.add_mutually_exclusive_group(required=True)
    export_group.add_argument("--out", metavar="PATH", help="Write the export file here.")
    export_group.add_argument(
        "--import",
        dest="import_path",
        metavar="PATH",
        help="Re-import a previously exported file (idempotent by row id).",
    )

    repair_identities = sub.add_parser(
        "repair-credential-identities",
        help=(
            "Repair vendor-doubled (#1079) and path-derived (#1388) API and credential "
            "identities across registry and control DBs (idempotent; fails closed on "
            "collisions or ambiguous matches)."
        ),
    )
    repair_identities.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Inventory and report planned repairs, conflicts, and unresolvable "
            "rows without writing."
        ),
    )
    repair_identities.add_argument(
        "--report",
        metavar="PATH",
        help="Write the JSONL findings report here instead of stdout.",
    )
    repair_backup_group = repair_identities.add_mutually_exclusive_group()
    repair_backup_group.add_argument(
        "--backup-out",
        metavar="PATH",
        help="Write a reversible JSON backup snapshot of affected rows to PATH.",
    )
    repair_backup_group.add_argument(
        "--restore",
        dest="restore_path",
        metavar="PATH",
        help="Roll back a prior repair run from its backup JSON file.",
    )

    federation_docs = sub.add_parser(
        "federation-documents",
        help=(
            "Write the workload identity federation issuer's discovery document "
            "and JWKS for static hosting (public keys only; no database)."
        ),
    )
    federation_docs.add_argument(
        "--out",
        required=True,
        metavar="DIR",
        help=(
            "Directory to write .well-known/openid-configuration and jwks.json "
            "into; upload its contents under the issuer URL's path."
        ),
    )

    rotate_keys = sub.add_parser(
        "rotate-encryption-keys",
        help=(
            "Re-encrypt every stored credential value with the active encryption key, "
            "then verify (resumable, idempotent). Exits 1 until verification passes."
        ),
    )
    rotate_keys.add_argument(
        "--dry-run",
        action="store_true",
        help="Inventory stored values by key and verify, without rewriting anything.",
    )
    rotate_keys.add_argument(
        "--retire",
        dest="retire_key_id",
        metavar="KEY_ID",
        help=(
            "Verify that no stored value still references KEY_ID, so it can be "
            "removed from the keyset (default: verify every value is on its write key)."
        ),
    )
    rotate_keys.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Rows per page and per write transaction (default: 100).",
    )
    rotate_keys.add_argument(
        "--max-batches",
        type=int,
        metavar="N",
        help="Stop after N write batches; run again to continue.",
    )
    rotate_keys.add_argument(
        "--report",
        metavar="PATH",
        help="Write the JSON report here instead of stdout.",
    )

    keys = sub.add_parser(
        "keys",
        help="Inspect, rotate and retire credential encryption keys.",
        description=(
            "status and verify-retired only read; rotate rewrites stored values in "
            "resumable batches. Exit codes: 0 done, 1 failed or not verified, "
            "2 usage, 3 encryption backend not ready or failed, 4 partial."
        ),
    )
    keys_sub = keys.add_subparsers(dest="keys_command", required=True)

    def _keys_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--batch-size",
            type=int,
            default=100,
            help="Rows per page and per write transaction (default: 100).",
        )
        p.add_argument(
            "--max-rps",
            type=float,
            metavar="N",
            help="Hold encryption backend calls to N per second (default: no limit).",
        )
        p.add_argument("--report", metavar="PATH", help="Write the JSON report here.")

    keys_status = keys_sub.add_parser(
        "status", help="Count stored values by key and family; writes nothing."
    )
    _keys_common(keys_status)
    keys_rotate = keys_sub.add_parser(
        "rotate",
        help="Rewrite stored values to their write keys, then verify; records an audit row.",
    )
    _keys_common(keys_rotate)
    keys_rotate.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and give the verdict without rewriting anything or recording an audit row.",
    )
    keys_rotate.add_argument(
        "--max-batches",
        type=int,
        metavar="N",
        help="Stop after N write batches (exit 4); run again to continue.",
    )
    keys_rotate.add_argument(
        "--actor",
        help=(
            "Who ran the rotation, for the audit row (default: $JENTIC_OPERATOR, else keys-cli)."
        ),
    )
    keys_verify = keys_sub.add_parser(
        "verify-retired",
        help="Certify that no stored value references KEY_ID; writes nothing.",
    )
    keys_verify.add_argument("key_id", metavar="KEY_ID")
    _keys_common(keys_verify)

    args = parser.parse_args(argv)

    if args.command == "federation-documents":
        return _federation_documents(args.out)

    if args.command == "create-admin":
        return asyncio.run(
            _create_admin(
                email=args.email,
                first_name=args.first_name,
                last_name=args.last_name,
                password=args.password,
            )
        )

    if args.command == "reset-password":
        return asyncio.run(
            _reset_password(
                email=args.email,
                password=args.password,
            )
        )

    if args.command == "flatten-toolkits":
        if args.acknowledge and not args.verify:
            flatten.error("--acknowledge requires --verify (it records a passed verification)")
        if args.diff_only and args.verify:
            flatten.error("--diff-only and --verify are mutually exclusive")
        return asyncio.run(
            _flatten_toolkits(
                diff_only=args.diff_only,
                report_path=args.report,
                verify=args.verify,
                acknowledge=args.acknowledge,
            )
        )

    if args.command == "rewrite-rule-base-paths":
        return asyncio.run(
            _rewrite_rule_base_paths(diff_only=args.diff_only, report_path=args.report)
        )

    if args.command == "export-toolkits":
        return asyncio.run(_export_toolkits(out_path=args.out, import_path=args.import_path))

    if args.command == "repair-credential-identities":
        return asyncio.run(
            _repair_credential_identities(
                dry_run=args.dry_run,
                report_path=args.report,
                backup_out=args.backup_out,
                restore_path=args.restore_path,
            )
        )

    if args.command == "keys":
        sub_parser = {"status": keys_status, "rotate": keys_rotate}.get(
            args.keys_command, keys_verify
        )
        if args.batch_size < 1:
            sub_parser.error("--batch-size must be at least 1")
        if args.max_rps is not None and args.max_rps <= 0:
            sub_parser.error("--max-rps must be positive")
        if args.keys_command == "rotate":
            if args.max_batches is not None and args.max_batches < 1:
                sub_parser.error("--max-batches must be at least 1")
            if args.dry_run and args.max_batches is not None:
                sub_parser.error("--max-batches has no effect with --dry-run")
        return asyncio.run(_keys_command(args))

    if args.command == "rotate-encryption-keys":
        if args.batch_size < 1:
            rotate_keys.error("--batch-size must be at least 1")
        if args.max_batches is not None and args.max_batches < 1:
            rotate_keys.error("--max-batches must be at least 1")
        if args.dry_run and args.max_batches is not None:
            rotate_keys.error("--max-batches has no effect with --dry-run")
        return asyncio.run(
            _rotate_encryption_keys(
                dry_run=args.dry_run,
                retire_key_id=args.retire_key_id,
                batch_size=args.batch_size,
                max_batches=args.max_batches,
                report_path=args.report,
            )
        )

    _serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
