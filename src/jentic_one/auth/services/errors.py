"""Domain exception hierarchy for the auth module."""

from __future__ import annotations


class AuthServiceError(Exception):
    """Base for all auth service errors."""


class InvalidTransitionError(AuthServiceError):
    """Raised when a lifecycle verb is invalid for the current state."""

    def __init__(self, resource_id: str, current_status: str, verb: str) -> None:
        super().__init__(
            f"Cannot apply '{verb}' to resource '{resource_id}' in status '{current_status}'"
        )
        self.resource_id = resource_id
        self.current_status = current_status
        self.verb = verb


class ActorNotFoundError(AuthServiceError):
    """Raised when an actor resource does not exist."""

    def __init__(self, actor_id: str) -> None:
        super().__init__(f"Actor '{actor_id}' not found")
        self.actor_id = actor_id


class CredentialBindingConflictError(AuthServiceError):
    """Raised when a direct agent↔credential binding already exists."""

    def __init__(self, agent_id: str, credential_id: str) -> None:
        super().__init__(f"Agent '{agent_id}' is already bound to credential '{credential_id}'")
        self.agent_id = agent_id
        self.credential_id = credential_id


class CredentialBindingNotFoundError(AuthServiceError):
    """Raised when a direct agent↔credential binding does not exist."""

    def __init__(self, agent_id: str, credential_id: str) -> None:
        super().__init__(f"Agent '{agent_id}' has no binding to credential '{credential_id}'")
        self.agent_id = agent_id
        self.credential_id = credential_id


class CredentialNotBindableError(AuthServiceError):
    """Raised when the bind target is a credential an extension manages.

    A managed credential is used only by the extension that manages it, so
    no agent may be bound to it.
    """

    def __init__(self, credential_id: str) -> None:
        super().__init__(
            f"Credential '{credential_id}' is managed by an extension and cannot be "
            "bound to an agent"
        )
        self.credential_id = credential_id


class CredentialBindingSelfRenewalError(AuthServiceError):
    """Raised when an agent tries to renew or edit its own binding.

    Only a human operator grants an agent access, so the answer is a 403 that
    tells the agent to ask its operator (``prompt_human``).
    """

    def __init__(self, agent_id: str, credential_id: str) -> None:
        super().__init__(
            f"Agent '{agent_id}' cannot renew or edit its own binding to credential "
            f"'{credential_id}': ask your operator to"
        )
        self.agent_id = agent_id
        self.credential_id = credential_id
        self.problem_extensions: dict[str, object] = {
            "agent_directive": {
                "strategy": "prompt_human",
                "parameters": {"agent_id": agent_id, "credential_id": credential_id},
                "human_readable_instruction": (
                    "Only your operator can renew or change your access to this credential. "
                    "Ask them to renew it (POST "
                    f"/agents/{agent_id}/credentials/{credential_id}:renew); do not try to "
                    "renew it yourself."
                ),
            }
        }


class CredentialBindingStillExpiredError(AuthServiceError):
    """Raised when a change would leave an ended binding ended.

    The body is valid; the binding's state is what conflicts (409), and
    ``expired_reason`` names the limit still reached.
    """

    def __init__(self, agent_id: str, credential_id: str, expired_reason: str) -> None:
        super().__init__(
            f"The binding of agent '{agent_id}' to credential '{credential_id}' would still be "
            f"ended by its {_REASON_LABELS.get(expired_reason, expired_reason)}: change that "
            "limit too, or renew the binding with POST …:renew"
        )
        self.agent_id = agent_id
        self.credential_id = credential_id
        self.expired_reason = expired_reason
        self.problem_extensions: dict[str, object] = {"expired_reason": expired_reason}


class CredentialBindingNoRenewalPeriodError(AuthServiceError):
    """Raised when ``:renew`` meets a passed end date and the binding has no renewal period."""

    def __init__(self, agent_id: str, credential_id: str) -> None:
        super().__init__(
            f"The binding of agent '{agent_id}' to credential '{credential_id}' has no "
            "renewal_period to renew its passed end date by: set `expires_at` or "
            "`renewal_period` with PATCH"
        )
        self.agent_id = agent_id
        self.credential_id = credential_id


class CredentialBindingSuspendedForRenewalError(AuthServiceError):
    """Raised when ``:renew`` meets a suspended binding: renewing does not resume it."""

    def __init__(self, agent_id: str, credential_id: str) -> None:
        super().__init__(
            f"The binding of agent '{agent_id}' to credential '{credential_id}' is suspended: "
            "renewing does not resume it. Use POST …:resume"
        )
        self.agent_id = agent_id
        self.credential_id = credential_id


_REASON_LABELS = {"end_date": "end date", "idle": "idle limit", "uses": "use count"}


class CredentialBindingCutOffError(AuthServiceError):
    """Raised when an agent binds itself over its own suspended or expired binding.

    The agent holds a binding that is suspended or has expired to a
    credential serving an API the new credential also serves. Binding the new
    one would hand the agent that access again beside it, routing around the
    cut-off; only the operator may lift it (resume, renew or remove the
    binding). Raised as one of the two subclasses, one wire type each.
    """

    reason = "cut-off"

    def __init__(self, agent_id: str) -> None:
        super().__init__(
            f"Agent '{agent_id}' has a {self.reason} credential binding for this API; "
            "only an operator can lift it"
        )
        self.agent_id = agent_id


class SelfBindOverSuspendedBindingError(CredentialBindingCutOffError):
    """:class:`CredentialBindingCutOffError` for a suspended binding (reported first)."""

    reason = "suspended"


class SelfBindOverExpiredBindingError(CredentialBindingCutOffError):
    """:class:`CredentialBindingCutOffError` for an expired binding."""

    reason = "expired"


class CredentialNotVisibleError(AuthServiceError):
    """Raised when the bind target credential does not exist or is not visible.

    One error for both cases so the response does not leak whether a
    credential id exists outside the caller's visibility.
    """

    def __init__(self, credential_id: str) -> None:
        super().__init__(f"Credential '{credential_id}' not found")
        self.credential_id = credential_id


class InvalidGrantError(AuthServiceError):
    """Raised when a token grant is invalid (expired, consumed, or not found).

    ``oauth_error_code`` is the RFC 6749 §5.2 error code the token endpoint's
    dialect reshaping (``_TokenRoute`` in ``auth/web/routers/oauth.py``) emits
    as the top-level ``error`` member. It defaults to ``invalid_grant``; raise
    sites whose condition §5.2 names differently (``invalid_request`` for
    malformed/missing parameters, ``invalid_client``,
    ``unsupported_grant_type``) override it. The platform Problem Details
    handler ignores it (every subclass instance still maps to
    ``type=invalid_grant`` there).
    """

    def __init__(
        self, reason: str = "invalid_grant", *, oauth_error_code: str = "invalid_grant"
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.oauth_error_code = oauth_error_code


class UserNotAdmittedError(AuthServiceError):
    """Raised when a verified external-IdP login is not admitted by the policy.

    The IdP authenticated the user, but the deployment's admission policy declined
    to provision a brand-new account for them (e.g. invite-only or domain-gated
    deployments). Distinct from ``InvalidGrantError`` so callers/tests can tell an
    authentication failure from a policy rejection.
    """

    def __init__(self, reason: str = "user_not_admitted") -> None:
        super().__init__(reason)
        self.reason = reason


class RegistrationAccessDeniedError(AuthServiceError):
    """Raised when a registration access token is invalid or expired."""

    def __init__(self, reason: str = "registration_access_denied") -> None:
        super().__init__(reason)
        self.reason = reason


class OperationNotSupportedError(AuthServiceError):
    """Raised when a client management operation is not supported."""

    def __init__(self, reason: str = "operation_not_supported") -> None:
        super().__init__(reason)
        self.reason = reason


class NoApiKeyError(AuthServiceError):
    """Raised when attempting to revoke an API key that does not exist."""

    def __init__(self, actor_id: str) -> None:
        super().__init__(f"Actor '{actor_id}' has no API key to revoke")
        self.actor_id = actor_id


class InvalidOwnerError(AuthServiceError):
    """Raised when an owner_id references a non-existent user."""

    def __init__(self, owner_id: str) -> None:
        super().__init__(f"User '{owner_id}' does not exist")
        self.owner_id = owner_id


class UnknownPermissionError(AuthServiceError):
    """Raised when a permission to grant to an agent is not in the permission catalogue."""

    def __init__(self, permission: str) -> None:
        super().__init__(f"Permission '{permission}' is not a known permission")
        self.permission = permission


class PermissionNotGrantableError(AuthServiceError):
    """Raised when the caller may not grant a permission to an agent.

    A caller without ``org:admin`` may only grant permissions it holds itself (plus
    the default agent baseline), and never ``org:admin`` or ``agents:write``.
    """

    def __init__(self, permission: str) -> None:
        super().__init__(f"Permission '{permission}' cannot be granted by the caller")
        self.permission = permission


class AgentPermissionExceedsOwnerError(AuthServiceError):
    """Raised when a permission to grant to an agent exceeds its owner's permission ceiling."""

    def __init__(self, permission: str) -> None:
        super().__init__(
            f"Permission '{permission}' cannot be granted to this agent because "
            "its owner does not hold it"
        )
        self.permission = permission


class OwnerTransferForbiddenError(AuthServiceError):
    """Raised when a caller without ``org:admin`` tries to change an agent's owner."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"Changing the owner of agent '{agent_id}' requires org:admin")
        self.agent_id = agent_id


class ClaimTokenInvalidError(AuthServiceError):
    """Raised when an agent-ownership claim token is missing, wrong, or expired."""

    def __init__(self, reason: str = "invalid_claim_token") -> None:
        super().__init__(reason)
        self.reason = reason


class AgentAlreadyOwnedError(AuthServiceError):
    """Raised when claiming an agent that already has an owner."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"Agent '{agent_id}' already has an owner")
        self.agent_id = agent_id


class ClaimActorNotAllowedError(AuthServiceError):
    """Raised when a non-user actor tries to claim agent ownership.

    ``Agent.owner_id`` is a FK to ``users.id``, so only a human user can own an
    agent. An authenticated agent presenting the claim
    token is rejected here rather than being allowed to write a non-user id into
    the users-FK column (which would fail as an unhandled integrity error).
    """

    def __init__(self, actor_type: str) -> None:
        super().__init__(f"Actor type '{actor_type}' cannot claim agent ownership")
        self.actor_type = actor_type


class AgentCreatorNotAllowedError(AuthServiceError):
    """Raised when the caller cannot create or adopt an agent.

    A new agent is owned by the calling user, or by the calling agent's owner
    (ownerless if that agent is ownerless). An agent that is not active, or
    whose owner is inactive or deleted, holds no authority, so it may neither
    create an agent nor adopt one by approving it.
    """

    def __init__(self, actor_id: str) -> None:
        super().__init__(f"Actor '{actor_id}' may not create or adopt agents")
        self.actor_id = actor_id


class RateLimitExceededError(AuthServiceError):
    """Raised when a pre-auth rate limit is exceeded (429)."""

    def __init__(self, retry_after: int = 1) -> None:
        super().__init__("Too many requests")
        self.retry_after = retry_after


class ConsentAgentNotEligibleError(AuthServiceError):
    """Raised when the mint-time re-check refuses a consent→agent grant.

    ``OAuthGrantService.create_grant`` locks the agent row (``FOR UPDATE``)
    and re-checks the consent predicate — exists, ``active``, owned by the
    consenting user — INSIDE the mint transaction, closing the TOCTOU where
    an ownership transfer commits between the consent screen's unlocked
    validation read and the grant write. The consent flow maps this to the
    same human error page as a failed picker validation (never an OAuth
    redirect carrying a code, never a 500).
    """

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"Agent '{agent_id}' is not eligible for a consent grant")
        self.agent_id = agent_id


class OAuthGrantNotFoundError(AuthServiceError):
    """Raised when an oauth_client_grants row does not exist."""

    def __init__(self, grant_id: str) -> None:
        super().__init__(f"OAuth grant '{grant_id}' not found")
        self.grant_id = grant_id


class OAuthGrantAccessDeniedError(AuthServiceError):
    """Raised when a caller may not operate on an OAuth grant.

    Grant ``:revoke`` is owner-or-admin: the consenting user
    owns the grant; anyone else needs the admin permission. Raised only to a
    caller who can see the grant without being allowed to revoke it; a grant
    the caller cannot see raises ``OAuthGrantNotFoundError`` instead.

    ``resource_id`` is the denied grant id.
    """

    def __init__(self, resource_id: str) -> None:
        super().__init__(f"Not permitted to operate on OAuth grant '{resource_id}'")
        self.resource_id = resource_id


class InvalidClientMetadataError(AuthServiceError):
    """Raised when anonymous DCR client metadata is rejected (RFC 7591 §3.2.2).

    Maps to 400 ``invalid_client_metadata`` — the RFC 7591 error code for a
    registration request whose metadata is invalid or unsupported (e.g. a
    confidential ``token_endpoint_auth_method``, an unsupported grant type, or
    a malformed redirect URI). The DCR front door only mints public clients.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidRevocationRequestError(AuthServiceError):
    """Raised when an RFC 7009 revocation request is malformed (G11).

    Maps to 400 ``invalid_request`` (RFC 7009 §2.2.1 via RFC 6749 §5.2) — the
    ONLY error arm of the revocation endpoint's form-encoded path: a request
    missing the required ``token`` parameter. Invalid, unknown, foreign, and
    already-revoked tokens are deliberately NOT errors (200 no-op, no oracle).
    """

    def __init__(self, reason: str = "token is required") -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidIntrospectionRequestError(AuthServiceError):
    """Raised when an RFC 7662 introspection request body is malformed.

    Maps to 400 ``invalid_request`` (RFC 7662 §2.1: a request missing the
    required ``token`` parameter answers 400) on both the form-encoded and
    JSON arms of ``POST /oauth/introspect``. Whether the *token* is invalid,
    unknown, or expired is never an error — that verdict is the RFC 7662 §2.2
    ``{"active": false}`` response body.
    """

    def __init__(self, reason: str = "token is required") -> None:
        super().__init__(reason)
        self.reason = reason
