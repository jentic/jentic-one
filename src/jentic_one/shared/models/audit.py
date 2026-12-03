"""Audit-related enums shared across modules."""

from enum import StrEnum


class AuditAction(StrEnum):
    """Actions that produce audit entries."""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    PROMOTE = "promote"
    DEMOTE = "demote"
    ENABLE = "enable"
    DISABLE = "disable"
    REVOKE = "revoke"
    GRANT = "grant"
    LOGIN = "login"
    LOGIN_FAILED = "login_failed"
    LOGOUT = "logout"
    APPROVE = "approve"
    DENY = "deny"
    WITHDRAW = "withdraw"
    EXPLAIN = "explain"
    EXPIRE = "expire"
    ARCHIVE = "archive"
    ROTATE = "rotate"
    REFRESH = "refresh"
    CONFIRM = "confirm"
    DEPRECATE = "deprecate"
    REGISTER = "register"
    CLAIM = "claim"
    READ = "read"
    LIST = "list"
    ACCESS_DENIED = "access_denied"


class AuditReason(StrEnum):
    """Structured reasons for audited credential operations."""

    API_KEY_ROTATED = "api_key_rotated"
    API_KEY_REVOKED = "api_key_revoked"
    CLIENT_SECRET_ROTATED = "client_secret_rotated"


class AuditTargetType(StrEnum):
    """Entity types that can be the target of an audited action."""

    REVISION = "revision"
    PERMISSION = "permission"
    USER = "user"
    CREDENTIAL = "credential"
    TOOLKIT = "toolkit"
    AGENT = "agent"
    JOB = "job"
    ORGANISATION = "organisation"
    INVITE_TOKEN = "invite_token"
    EVENT = "event"
    EXECUTION_RECORD = "execution_record"
    # Retired (theme-8 Phase 2): the service-account surface is gone. The
    # member stays for the same reason as ACCESS_REQUEST below — historical
    # rows carry it and ``/audit?target_type=service_account`` must keep
    # parsing. The only remaining writer is the SA→agent migration job's
    # per-account provenance rows (deleted with it in Phase 4).
    SERVICE_ACCOUNT = "service_account"
    TOKEN = "token"
    OVERLAY = "overlay"
    NOTE = "note"
    API = "api"
    # Retired (theme 7): the access-request flow is gone, so nothing writes
    # this target type any more. The member stays because historical audit
    # rows carry it and the admin ``/audit`` list endpoint parses its
    # ``target_type`` query filter through this enum — removing it would make
    # those rows unfilterable and the stored value unparseable.
    ACCESS_REQUEST = "access_request"
    TOOLKIT_KEY = "toolkit_key"
    CREDENTIAL_BINDING = "credential_binding"
    PERMISSION_RULE_SET = "permission_rule_set"
    SESSION = "session"
    PROVIDER_CONFIG = "provider_config"
    OAUTH_CLIENT = "oauth_client"
    OAUTH_GRANT = "oauth_grant"
    HELD_EXECUTION = "held_execution"
    OAUTH_APP_REGISTRATION = "oauth_app_registration"
    # A credential encryption key: the target of a `keys rotate` run, whose
    # target_id is the key id the run rewrote stored values to.
    ENCRYPTION_KEY = "encryption_key"
