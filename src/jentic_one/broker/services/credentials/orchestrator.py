"""Credential orchestration — the broker-side ``CredentialInjector``.

Extracts the resolve → refresh → inject sequence out of the web edge so the
**same** path is shared by the sync router and the async worker (via the shared
``CredentialInjector`` protocol — ``shared/jobs/`` never imports ``broker/``).

The service is transport-neutral in shape (it returns a shared ``InjectedAuth``)
but owns the credential-error → broker-domain-exception mapping so both
call-sites get identical problem+json semantics.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from jentic_one.broker.core.directives import (
    AgentDirective,
    ambiguous_credential_binding_directive,
    api_connect_hint,
    api_connect_parameters,
    connect_parameters,
    credential_binding_expired_directive,
    credential_server_variable_mismatch_directive,
    suggested_permission_rules,
)
from jentic_one.broker.core.encryption_errors import (
    encryption_access_denied_error,
    encryption_unavailable_error,
)
from jentic_one.broker.core.errors import (
    AmbiguousCredentialMatchError,
    CredentialBindingExpiredError,
    CredentialEncryptionUnavailableError,
    CredentialNeedsReconnectError,
    CredentialRefreshTransientError,
    CredentialUndecryptableError,
    InvalidCredentialNameError,
)
from jentic_one.broker.core.errors import (
    CredentialNotProvisionedError as DomainCredentialNotProvisionedError,
)
from jentic_one.broker.core.errors import (
    CredentialServerVariableMismatchError as DomainCredentialServerVariableMismatchError,
)
from jentic_one.broker.core.injection import inject_auth, injection_decrypts
from jentic_one.broker.repos.binding_use_repo import BindingUseRepository
from jentic_one.broker.services.credentials.connect_target import resolve_connect_target
from jentic_one.broker.services.credentials.errors import (
    AmbiguousCredentialError,
    CredentialIdNotFoundError,
    CredentialNameNotFoundError,
    CredentialNotProvisionedError,
    CredentialServerVariableMismatchError,
    RefreshInvalidGrantError,
    RefreshTransientError,
    RefreshUndecryptableError,
)
from jentic_one.broker.services.credentials.provisioning import open_session_provisioning_url
from jentic_one.broker.services.credentials.refresh import TokenRefresher
from jentic_one.broker.services.credentials.resolver import (
    CredentialCandidateFilter,
    CredentialResolver,
    ResolvedCredential,
)
from jentic_one.shared.access_guidance import ConnectTarget
from jentic_one.shared.auth.grant_policy import AfterExpiry
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.broker.protocols import ConnectableRegistrationSourceProtocol
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import (
    DecryptionError,
    EncryptionAccessDeniedError,
    EncryptionUnavailableError,
)
from jentic_one.shared.crypto.service import backend_name
from jentic_one.shared.db.bounded import transaction_within_deadline
from jentic_one.shared.deadline import within_encryption_deadline
from jentic_one.shared.events import (
    emit_credential_access,
    emit_event_best_effort,
    summary_label,
    valid_trace_id_or_none,
)
from jentic_one.shared.iso_duration import format_iso_duration
from jentic_one.shared.jobs.protocols import InjectedAuth
from jentic_one.shared.models import ActorType
from jentic_one.shared.models.api_identity import CredentialScope
from jentic_one.shared.models.credentials import CredentialType
from jentic_one.shared.models.events import ErrorSource, EventSeverity, EventTag, EventType
from jentic_one.shared.schemas import APIReference

logger = structlog.get_logger()

#: Shared-state namespace that throttles ``last_attempted_use_at`` writes per binding.
BINDING_USE_NAMESPACE = "binding-use"
#: How stale ``last_attempted_use_at`` may get before a use stamps it again. Idle
#: limits are at least a day, so an hour of drift never matters.
BINDING_USE_INTERVAL = timedelta(hours=1)
#: Shared-state namespace that marks a queued job's charge, so a retry of it spends nothing more.
BINDING_USE_JOB_NAMESPACE = "binding-use-job"
#: How long that marker outlives the charge: well past any retry window of a queued job.
BINDING_USE_JOB_TTL = timedelta(days=1)

_EMPTY = InjectedAuth(headers={}, query_params={}, cookies={})


class CredentialService:
    """Broker-side ``CredentialInjector``: resolve, refresh, decrypt, inject.

    Implements the shared ``CredentialInjector`` protocol so it can be injected
    into the async worker without ``shared/jobs/`` importing ``broker/``.
    """

    def __init__(
        self,
        ctx: Context,
        *,
        connect_registrations: ConnectableRegistrationSourceProtocol | None = None,
        candidate_scopes_out: dict[str, CredentialScope] | None = None,
    ) -> None:
        self._ctx = ctx
        # Shared OAuth-app registrations the 424 directive may suggest; ``None``
        # reads them from the control DB on the denial path.
        self._connect_registrations = connect_registrations
        self._candidate_scopes_out = candidate_scopes_out

    async def inject(
        self,
        *,
        api_vendor: str,
        api_name: str,
        api_version: str,
        identity: Identity,
        credential_name: str | None = None,
        credential_id: str | None = None,
        allowed_credential_ids: Collection[str] | None = None,
        trace_id: str | None = None,
        preresolved: ResolvedCredential | None = None,
        request_server_variables: Mapping[str, str] | None = None,
        server_variables_unresolved: bool = False,
    ) -> InjectedAuth:
        """Resolve + inject the credential for the API tuple.

        Returns an empty ``InjectedAuth`` when the API tuple has no vendor (no
        credential path). Credential failures are mapped to broker-domain
        exceptions (424/409/401/502) so both call-sites render identical
        problem+json.

        ``credential_id`` / ``allowed_credential_ids`` are the direct-binding
        path (theme-5 Phase 2): the allowed set is the **injection boundary**
        (Q-02 — only credentials the caller is bound to may resolve; ``None``
        keeps the legacy unfiltered behaviour, an empty set denies all), and the
        id is the authoritative ``Jentic-Credential-Id`` tie-breaker. When the
        boundary is active an ambiguity maps to ``ambiguous_credential_binding``
        (candidates are the caller's own bound credentials) instead of the
        legacy ``ambiguous_credential``.

        ``trace_id`` is stamped onto the ``CREDENTIAL_ACCESSED`` audit event so
        an operator inspecting an execution can join the credential-use record
        back to the specific execution that triggered it (#740). Optional so
        non-execution call-sites (e.g. bind-time probes) don't
        have to fabricate one. A malformed value degrades to an uncorrelated
        event rather than failing the injection (#903).

        Injecting stamps the attempt (:meth:`stamp_attempt`) but takes no use:
        the caller takes it with :meth:`take_use` once the upstream URL has
        passed the egress check, just before the call goes out.

        ``preresolved`` short-circuits resolution: the sync router's direct
        path already ran :meth:`select` (it needed the credential id for rule
        evaluation *before* any secret is decrypted), so injection reuses that
        result instead of resolving twice.
        """
        if not api_vendor:
            return _EMPTY

        api = APIReference(vendor=api_vendor, name=api_name or "", version=api_version or "")
        resolved = (
            preresolved
            if preresolved is not None
            else await self._resolve_mapped(
                api,
                identity,
                credential_name=credential_name,
                credential_id=credential_id,
                allowed_credential_ids=allowed_credential_ids,
                request_server_variables=request_server_variables,
                server_variables_unresolved=server_variables_unresolved,
            )
        )
        # Any call through a live binding keeps it from idling, whether or not it
        # then succeeds (a refresh or decryption failure below included), so the
        # attempt is stamped before anything below can fail. It spends no use:
        # that is taken once the call is about to go out (:meth:`take_use`).
        await self.stamp_attempt(identity=identity, credential_id=resolved.credential_id)
        try:
            try:
                access_token: str | None = None
                if resolved.wire_type == CredentialType.OAUTH2:
                    access_token = await TokenRefresher(self._ctx).ensure_fresh(
                        resolved=resolved, caller=identity.sub
                    )

                if injection_decrypts(resolved):
                    # Decrypting the secret columns waits on the encryption backend;
                    # bound it (the token read above bounds itself) by the deadline.
                    # Name the backend first: building it can fail, and the call to
                    # inject must not be created until it is about to be awaited.
                    backend = backend_name(self._ctx.encryption)
                    result = await within_encryption_deadline(
                        inject_auth(resolved, ctx=self._ctx, access_token=access_token),
                        backend=backend,
                    )
                else:
                    # Nothing to decrypt: never touch ctx.encryption, which a
                    # deployment without a keyset cannot build.
                    result = await inject_auth(resolved, ctx=self._ctx, access_token=access_token)
            except (DecryptionError, RefreshUndecryptableError) as exc:
                # A blob resolved by id/name but its ciphertext will not
                # decrypt: the encryption key that produced it is gone (a
                # reinstall regenerated it under the same key id, a hand
                # rotation dropped the retired entry, or a DB was restored
                # under a different key). The agent cannot self-recover —
                # only an operator can re-add the credential — so map to a
                # dedicated 424 with a prompt_human directive and flag the
                # event requires_action so it reaches the Action Inbox
                # (unlike not_provisioned/refresh_failed, no agent-side
                # reconnect can fix this). Redaction: carry the credential
                # id (opaque, not a secret) in extra; never ciphertext or
                # key material.
                await self._emit_credential_failure(
                    type=EventType.CREDENTIAL_UNDECRYPTABLE,
                    summary=(
                        f"Credential {summary_label(resolved.name, resolved.credential_id)} "
                        f"cannot be decrypted for '{api.vendor}'"
                    ),
                    identity=identity,
                    credential_owner=resolved.created_by,
                    requires_action=True,
                    data={"credential_id": resolved.credential_id, "api_vendor": api.vendor},
                )
                raise CredentialUndecryptableError(
                    detail=(
                        f"Credential '{resolved.credential_id}' for "
                        f"'{api.vendor}' cannot be decrypted with the "
                        "configured encryption keys"
                    ),
                    type="credential_undecryptable",
                    extra={
                        "credential_id": resolved.credential_id,
                        "api_vendor": api.vendor,
                    },
                    directive=AgentDirective(
                        strategy="prompt_human",
                        parameters={
                            "credential_id": resolved.credential_id,
                            "vendor": api.vendor,
                        },
                        human_readable_instruction=(
                            f"The stored credential for '{api.vendor}' can "
                            "no longer be decrypted. Ask an operator to "
                            "remove and re-add it; retrying will not fix "
                            "this."
                        ),
                    ),
                ) from exc
            except EncryptionUnavailableError as exc:
                # Transient backend failure: the stored value is intact and the
                # request was not dispatched, so the agent may retry.
                raise self._encryption_unavailable(resolved, api, exc) from None
            except EncryptionAccessDeniedError as exc:
                # The backend refused the key: only an operator can restore
                # access. Name the backend, never key material. This records the
                # failure against the credential but is not an inbox item: one
                # denied grant fails every request that needs it, and the
                # backend reports it once per window as encryption.access_denied
                # (Context.report_access_denied), which is.
                await self._emit_credential_failure(
                    type=EventType.CREDENTIAL_UNDECRYPTABLE,
                    summary=(
                        f"Credential {summary_label(resolved.name, resolved.credential_id)} "
                        f"for '{api.vendor}' cannot be read: encryption backend "
                        f"'{exc.backend}' denied access"
                    ),
                    identity=identity,
                    credential_owner=resolved.created_by,
                    requires_action=False,
                    data={
                        "credential_id": resolved.credential_id,
                        "api_vendor": api.vendor,
                        "reason": "encryption_access_denied",
                        "backend": exc.backend,
                    },
                )
                raise encryption_access_denied_error(
                    exc,
                    detail=(
                        f"The encryption backend '{exc.backend}' denied access to "
                        f"credential '{resolved.credential_id}' for '{api.vendor}'"
                    ),
                    extra={
                        "credential_id": resolved.credential_id,
                        "api_vendor": api.vendor,
                    },
                    parameters={
                        "credential_id": resolved.credential_id,
                        "vendor": api.vendor,
                    },
                ) from None

            async with transaction_within_deadline(self._ctx.admin_db) as session:
                await emit_credential_access(
                    session,
                    actor_id=identity.sub,
                    actor_type=identity.actor_type.value,
                    credential_id=resolved.credential_id,
                    provider=resolved.provider,
                    wire_type=resolved.wire_type.value,
                    api_vendor=api.vendor,
                    api_name=api.name,
                    api_version=api.version,
                    credential_owner=resolved.created_by,
                    credential_name=resolved.name,
                    # The resolver that authenticated this caller already read
                    # the agent row, so the summary can name the actor the way
                    # it names the credential (#1543); empty degrades to the id.
                    actor_name=identity.actor_name,
                    # Sanitised: emit_event raises on a malformed trace_id, and
                    # a 500 here would fail the whole execute request (#903).
                    trace_id=valid_trace_id_or_none(trace_id),
                )
            return InjectedAuth(
                headers=result.headers,
                query_params=result.query_params,
                cookies=result.cookies,
                server_variables=resolved.server_variables,
                credential_id=resolved.credential_id,
                credential_name=resolved.name,
                signing=result.signing,
            )
        except CredentialNotProvisionedError as exc:
            # Defensive: resolve-phase mapping lives in ``_resolve_mapped``; kept
            # here so a downstream raise (e.g. an unknown wire type surfacing
            # late) still renders the canonical 424 instead of a 500.
            await self._emit_credential_failure(
                type=EventType.CREDENTIAL_NOT_PROVISIONED,
                summary=f"No credential provisioned for '{api.vendor}'",
                identity=identity,
            )
            raise await self._not_provisioned(
                api, identity, connect=await self._connect_target(api)
            ) from exc
        except RefreshInvalidGrantError as exc:
            # Jentic-side auth failure: our OAuth refresh against the token
            # endpoint was rejected (invalid_grant). The auth source rides as a
            # tag on the single ``credential_refresh_failed`` event rather than a
            # separate ``auth_failure`` — the flat telemetry payload carries no
            # per-request correlation id, so two same-timestamp events would be
            # indistinguishable from two concurrent requests and permanently skew
            # the funnel (see #446 review, item 3). The upstream-rejected
            # (auth_thirdparty) half is not observable here — inject() prepares
            # auth but never makes the upstream call.
            await self._emit_credential_failure(
                type=EventType.CREDENTIAL_REFRESH_FAILED,
                summary=(
                    f"Credential {summary_label(resolved.name, resolved.credential_id)} "
                    f"refresh failed for '{api.vendor}'"
                ),
                identity=identity,
                credential_owner=resolved.created_by,
                tags={ErrorSource.AUTH_JENTIC},
            )
            raise CredentialNeedsReconnectError(
                detail=str(exc),
                type="credential_needs_reconnect",
                directive=AgentDirective(
                    strategy="prompt_human",
                    human_readable_instruction=(
                        "Your own access token is fine — do not re-authenticate and do not "
                        "retry this call as is. The stored credential this API uses was "
                        "revoked at the provider, so ask your operator to reconnect it in "
                        "the dashboard, then retry."
                    ),
                ),
            ) from exc
        except RefreshTransientError as exc:
            # ``str(exc)`` is the credential id + exception class only (the
            # refresher never forwards raw exception text); ``from None`` keeps
            # any chained provider/transport error out of rendered tracebacks.
            raise CredentialRefreshTransientError(
                detail=str(exc), type="refresh_transient_error"
            ) from None

    async def select(
        self,
        *,
        api_vendor: str,
        api_name: str,
        api_version: str,
        identity: Identity,
        credential_name: str | None = None,
        credential_id: str | None = None,
        allowed_credential_ids: Collection[str] | None = None,
        request_server_variables: Mapping[str, str] | None = None,
        server_variables_unresolved: bool = False,
        method: str = "",
        path: str = "",
        candidate_filter: CredentialCandidateFilter | None = None,
    ) -> ResolvedCredential | None:
        """Resolve-only credential selection — no refresh, decrypt, or audit.

        The direct-binding path (theme-5 Phase 2) must know *which* credential
        was selected **before** permission rules can be evaluated (rules are
        keyed on the ``(agent, credential)`` binding) — and enforcement must
        happen before any secret is touched or a ``CREDENTIAL_ACCESSED`` audit
        event fires. This runs the same resolution + error mapping as
        :meth:`inject` and returns the resolved metadata; pass it back to
        :meth:`inject` as ``preresolved`` to avoid resolving twice.

        ``method`` / ``path`` are the request's, for the 424 directive's
        ``suggested_rules``. ``candidate_filter`` narrows policy-applicable ties
        after credential-side applicability and specificity checks; explicit
        credential IDs bypass it.

        Returns ``None`` when the API tuple has no vendor (no credential path).
        """
        if not api_vendor:
            return None
        api = APIReference(vendor=api_vendor, name=api_name or "", version=api_version or "")
        return await self._resolve_mapped(
            api,
            identity,
            credential_name=credential_name,
            credential_id=credential_id,
            allowed_credential_ids=allowed_credential_ids,
            request_server_variables=request_server_variables,
            server_variables_unresolved=server_variables_unresolved,
            method=method,
            path=path,
            candidate_filter=candidate_filter,
        )

    async def _resolve_mapped(
        self,
        api: APIReference,
        identity: Identity,
        *,
        credential_name: str | None,
        credential_id: str | None,
        allowed_credential_ids: Collection[str] | None,
        request_server_variables: Mapping[str, str] | None = None,
        server_variables_unresolved: bool = False,
        method: str = "",
        path: str = "",
        candidate_filter: CredentialCandidateFilter | None = None,
    ) -> ResolvedCredential:
        """Resolve via ``CredentialResolver``, mapping errors to the broker taxonomy.

        Shared by :meth:`inject` and :meth:`select` so both surfaces render
        identical problem+json for the resolve-phase failures
        (424/400/409).
        """
        try:
            resolver = (
                CredentialResolver(self._ctx, candidate_scopes_out=self._candidate_scopes_out)
                if self._candidate_scopes_out is not None
                else CredentialResolver(self._ctx)
            )
            return await resolver.resolve(
                api=api,
                caller=identity.sub,
                credential_name=credential_name,
                credential_id=credential_id,
                allowed_credential_ids=allowed_credential_ids,
                request_server_variables=request_server_variables,
                server_variables_unresolved=server_variables_unresolved,
                candidate_filter=candidate_filter,
            )
        except CredentialServerVariableMismatchError as exc:
            # Ordered before the generic 424: a credential exists here, so the
            # connect-flow directive that one builds cannot fix the call.
            await self._emit_credential_failure(
                type=EventType.CREDENTIAL_NOT_PROVISIONED,
                summary=(
                    f"No credential scoped to this request's server variables for '{api.vendor}'"
                ),
                identity=identity,
            )
            raise self._server_variable_mismatch(api, exc) from exc
        except CredentialNotProvisionedError as exc:
            await self._emit_credential_failure(
                type=EventType.CREDENTIAL_NOT_PROVISIONED,
                summary=f"No credential provisioned for '{api.vendor}'",
                identity=identity,
            )
            raise await self._not_provisioned(
                api,
                identity,
                connect=await self._connect_target(api),
                suggested_rules=suggested_permission_rules(method=method, path=path),
            ) from exc
        except CredentialNameNotFoundError as exc:
            raise InvalidCredentialNameError(
                detail=str(exc),
                type="credential_name_not_found",
                extra={"candidates": [c.model_dump(mode="json") for c in exc.candidates]},
            ) from exc
        except CredentialIdNotFoundError as exc:
            # The Jentic-Credential-Id tie-breaker named a credential that is not
            # among the caller's covering candidates. Same class of caller error
            # as a bad Jentic-Credential-Name (fix the header value and retry) —
            # candidates carried so the caller can pick a valid id.
            raise InvalidCredentialNameError(
                detail=str(exc),
                type="credential_id_not_found",
                extra={"candidates": [c.model_dump(mode="json") for c in exc.candidates]},
            ) from exc
        except AmbiguousCredentialError as exc:
            # On the direct-binding path (allowed set present) the candidates are
            # the caller's own bound credentials — a *binding* ambiguity resolved
            # with the Jentic-Credential-Id header — so it gets the Phase-2 wire
            # type + directive. The legacy unfiltered path keeps its vocabulary.
            if allowed_credential_ids is not None:
                raise AmbiguousCredentialMatchError(
                    detail=str(exc),
                    type="ambiguous_credential_binding",
                    extra={"candidates": [c.model_dump(mode="json") for c in exc.candidates]},
                    directive=ambiguous_credential_binding_directive(
                        [c.id for c in exc.candidates]
                    ),
                ) from exc
            raise AmbiguousCredentialMatchError(
                detail=str(exc),
                type="ambiguous_credential",
                extra={"candidates": [c.model_dump(mode="json") for c in exc.candidates]},
            ) from exc

    async def stamp_attempt(self, *, identity: Identity, credential_id: str) -> None:
        """Record an attempted call through the agent's binding (restarts the idle clock).

        Any call through a live binding counts, including one its permission
        rules refuse, one held for approval, or one that fails on token
        refresh or decryption: it keeps the binding from idling. It takes no
        use from a use count; that is :meth:`take_use`. Every route that
        authorizes a call through a binding comes through here, so ``/execute``,
        MCP and queued or approved calls all count. A caller that is not an
        agent stamps nothing.

        ``last_attempted_use_at`` is written at most once per
        :data:`BINDING_USE_INTERVAL` per binding: a shared-state claim skips the
        write in between, and the UPDATE itself only fires on a stale value.
        (A binding with a use count stamps unthrottled when a use is taken.)
        """
        if identity.actor_type != ActorType.AGENT:
            return
        key = f"{BINDING_USE_NAMESPACE}:{identity.sub}:{credential_id}"
        try:
            stamp = await self._ctx.state_backend.set_if_absent(
                key, b"1", ttl_s=BINDING_USE_INTERVAL.total_seconds()
            )
        except Exception:  # the UPDATE's own staleness guard still applies
            stamp = True
        if not stamp:
            return
        async with transaction_within_deadline(self._ctx.admin_db) as session:
            await BindingUseRepository.record_use(
                session,
                agent_id=identity.sub,
                credential_id=credential_id,
                now=datetime.now(UTC),
                min_interval=BINDING_USE_INTERVAL,
            )

    async def take_use(
        self,
        *,
        identity: Identity,
        credential_id: str,
        api_vendor: str,
        api_name: str,
        api_version: str,
        use_key: str | None = None,
    ) -> None:
        """Take one use from the agent's binding, as the call is about to go out.

        Called after the credential is injected and the upstream URL has passed
        the egress check, so only a call handed to the transport uses a quota:
        a permission denial, a refresh or decryption failure or an egress
        refusal takes none, while whatever the upstream answers (or a timeout,
        refused connection, DNS or TLS failure) does. A binding without a use
        count (or a caller that is not an agent) takes nothing.

        The decrement is atomic, so two calls never both take the last use; with
        none left the call is refused as an ended binding
        (``_uses_exhausted_denial``). Taking a use also restarts the idle clock,
        unthrottled. With quota 1, two concurrent calls may both have refreshed a
        token before one loses here; that is accepted.

        With ``use_key`` (a queued job), the charge is once per key: a retry of
        the same job finds its marker and spends nothing more. The marker is
        set only after the charge succeeds, and a state backend that cannot
        be read or written fails open to charging.
        """
        if identity.actor_type != ActorType.AGENT:
            return
        api = APIReference(vendor=api_vendor, name=api_name or "", version=api_version or "")
        charged_key = f"{BINDING_USE_JOB_NAMESPACE}:{use_key}:{credential_id}" if use_key else None
        if charged_key is not None:
            # Fail open: a backend that cannot be read charges, never lets a call through free.
            with contextlib.suppress(Exception):
                if await self._ctx.state_backend.get(charged_key) is not None:
                    return
        async with transaction_within_deadline(self._ctx.admin_db) as session:
            taken = await BindingUseRepository.take_use(
                session,
                agent_id=identity.sub,
                credential_id=credential_id,
                now=datetime.now(UTC),
            )
        if not taken:
            async with self._ctx.admin_db.session() as session:
                terms = await BindingUseRepository.ended_terms(
                    session, agent_id=identity.sub, credential_id=credential_id
                )
            raise _uses_exhausted_denial(
                api,
                credential_id=credential_id,
                holds=terms is not None and terms.after_expiry == AfterExpiry.HOLD.value,
                renewal_period=terms.renewal_period if terms is not None else None,
            )
        if charged_key is not None:
            # Never fail the call over its marker: the next attempt would just charge again.
            with contextlib.suppress(Exception):
                await self._ctx.state_backend.set(
                    charged_key, b"1", ttl_s=BINDING_USE_JOB_TTL.total_seconds()
                )

    @staticmethod
    def _encryption_unavailable(
        resolved: ResolvedCredential, api: APIReference, exc: EncryptionUnavailableError
    ) -> CredentialEncryptionUnavailableError:
        """Build the retryable 503 for a transient encryption backend failure."""
        return encryption_unavailable_error(
            exc,
            detail=(
                f"The encryption backend '{exc.backend}' is temporarily unavailable; "
                f"credential '{resolved.credential_id}' for '{api.vendor}' could not be read"
            ),
            extra={"credential_id": resolved.credential_id, "api_vendor": api.vendor},
        )

    async def _emit_credential_failure(
        self,
        *,
        type: str,
        summary: str,
        identity: Identity,
        credential_owner: str | None = None,
        tags: set[EventTag] | None = None,
        requires_action: bool = False,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Emit a credential-health event on the admin DB (best-effort).

        ``actor_id`` is the identity whose request hit the failure. When the
        failure concerns a resolved credential, ``credential_owner`` names its
        owner as the event's ``created_by`` so the owner sees it under
        owner-scoped event reads; otherwise ``created_by`` is the actor.
        """
        try:
            async with transaction_within_deadline(self._ctx.admin_db) as session:
                await emit_event_best_effort(
                    session,
                    type=type,
                    severity=EventSeverity.WARNING,
                    summary=summary,
                    created_by=credential_owner or identity.sub,
                    actor_id=identity.sub,
                    actor_type=identity.actor_type.value,
                    tags=tags,
                    requires_action=requires_action,
                    data=data,
                )
        except Exception:
            logger.warning("telemetry_emit_failed", event_type=type, exc_info=True)

    async def _connect_target(self, api: APIReference) -> ConnectTarget | None:
        """The connect target the 424 suggests, resolved before the error is built."""
        return await resolve_connect_target(
            self._ctx, api, registrations=self._connect_registrations
        )

    @staticmethod
    def _server_variable_mismatch(
        api: APIReference, exc: CredentialServerVariableMismatchError
    ) -> DomainCredentialServerVariableMismatchError:
        """Build the 424 for a credential ruled out on its server-variable scope.

        The candidates are the caller's own bound credentials — the injection
        boundary (``allowed_credential_ids``) and the coverage check both ran
        before the server-variable filter — so reporting their scopes tells an
        operator the value that caused the refusal without disclosing anything
        the caller cannot already read through the control API.

        ``detail`` names only the **requested** values. A denied queued
        execution persists this body on its job result
        (``queued_authorization.py``), so the candidates ride as an extension
        member the caller reads deliberately rather than in the one-line
        summary.
        """
        scoped_values = [c.server_variables or {} for c in exc.candidates]
        if exc.unresolved:
            detail = (
                f"No credential for '{api.vendor}' applies because the request URL does not "
                f"determine its server-variable values"
            )
            problem_type = "credential_server_variables_unresolved"
        else:
            asked = ", ".join(f"{k}={v!r}" for k, v in sorted(exc.requested.items()))
            detail = f"No credential provisioned for '{api.vendor}' scoped to {asked}"
            problem_type = "credential_server_variable_mismatch"
        return DomainCredentialServerVariableMismatchError(
            detail=detail,
            type=problem_type,
            extra={
                "intent_id": f"intent_{uuid.uuid4().hex}",
                "server_variables": exc.requested,
                "conflicting_variables": exc.conflicting,
                "candidates": [c.model_dump(mode="json") for c in exc.candidates],
            },
            directive=credential_server_variable_mismatch_directive(
                vendor=api.vendor,
                requested=exc.requested,
                conflicting=exc.conflicting,
                scoped_values=scoped_values,
                unresolved=exc.unresolved,
            ),
        )

    async def _not_provisioned(
        self,
        api: APIReference,
        identity: Identity,
        *,
        connect: ConnectTarget | None,
        suggested_rules: list[dict[str, Any]] | None = None,
    ) -> DomainCredentialNotProvisionedError:
        """Build the 424 with a ``prompt_human`` directive enabling a human handoff.

        When the denied agent already has an open connect session for the API,
        the directive carries its owner deep link as ``provisioning_url`` and
        tells the agent to relay it rather than start another connect (no
        ``suggested_command`` / ``connect``). Otherwise, when a vendor-registry
        entry or a shared OAuth-app registration covers the API (``connect``),
        the provisioning leg is agent-initiable — the directive carries a
        runnable ``parameters.suggested_command`` (``jentic connect <key>``,
        the connect key, never the API identity), the structured
        ``parameters.connect`` and the prose teaches the relay loop. With no
        such target but ``control.connect.manual_flows_enabled`` on, the API
        itself is the target (``jentic connect --api …`` and
        ``parameters.connect.api``). Otherwise the ask stays with the
        operator (same pattern as the 403
        ``no_credential_binding`` directive); approval stays human either way.
        ``parameters.vendor`` is the API's vendor axis, not a connect key.
        """
        intent_id = f"intent_{uuid.uuid4().hex}"
        provisioning_url = await open_session_provisioning_url(
            self._ctx, identity=identity, api=api
        )
        params: dict[str, object] = {
            "intent_id": intent_id,
            "vendor": api.vendor,
            **connect_parameters(None if provisioning_url else connect, suggested_rules),
        }
        connect_command = connect.cli_command() if connect is not None else None
        # Off every connect target, the API itself is the connect target when
        # the deployment takes API connect requests (the control gate).
        connect_api = (
            connect is None
            and self._ctx.config.control.connect.manual_flows_enabled
            and bool(api.vendor and api.name and api.version)
        )
        if connect_api and not provisioning_url:
            params.update(
                api_connect_parameters(vendor=api.vendor, name=api.name, version=api.version)
            )

        if provisioning_url:
            params["provisioning_url"] = provisioning_url
            instruction = (
                f"No credential is connected for '{api.vendor}' yet, and your request to "
                "connect one is still waiting for your human operator. Do not start "
                f"another: relay {provisioning_url} to them to approve it, then retry once "
                "they confirm."
            )
        elif connect_command:
            instruction = (
                f"No credential is connected for '{api.vendor}'. Start connecting one "
                f"yourself: run `{connect_command}` (or call the "
                "request_connection tool) and relay the approval_url to your human "
                "operator — they approve it in the browser; you cannot. Once they "
                "confirm, verify the new binding with whoami and retry."
            )
        elif connect_api:
            hint = api_connect_hint(vendor=api.vendor, name=api.name, version=api.version)
            instruction = (
                f"No credential is connected for '{api.vendor}'. Start the request "
                f"yourself: {hint}, and relay the approval_url to your human operator — "
                "a human enters the credential in the browser, which can take a while, so "
                "end your turn and retry later."
            )
        else:
            instruction = (
                f"No credential is connected for '{api.vendor}'; "
                "ask the user to connect the account before retrying."
            )

        return DomainCredentialNotProvisionedError(
            detail=f"No credential provisioned for '{api.vendor}'.",
            type="credential_not_provisioned",
            extra={"intent_id": intent_id},
            directive=AgentDirective(
                strategy="prompt_human",
                parameters=params,
                human_readable_instruction=instruction,
            ),
        )


def _uses_exhausted_denial(
    api: APIReference, *, credential_id: str, holds: bool, renewal_period: int | None
) -> CredentialBindingExpiredError:
    """The 403 for a binding whose last use another call took first.

    It names the ended binding and whether the call is held for its renewal, so
    the execute route handles it like any other ended binding: with
    ``after_expiry`` ``hold`` the call is held for the owner, not refused.
    """
    error = CredentialBindingExpiredError(
        "The credential binding for this API has expired: its uses have run out",
        extra={
            "expired_reason": "uses",
            **(
                {"renewal_period": format_iso_duration(renewal_period)}
                if renewal_period is not None
                else {}
            ),
        },
        directive=credential_binding_expired_directive(
            vendor=api.vendor, name=api.name, version=api.version
        ),
    )
    error.ended_credential_id = credential_id
    error.holds_for_renewal = holds
    return error
