"""Shared credential protocols (cross-surface DI seams) and placement helpers."""

from jentic_one.shared.credentials.placement import api_key_placement
from jentic_one.shared.credentials.protocols import CredentialCreatorLookupProtocol

__all__ = ["CredentialCreatorLookupProtocol", "api_key_placement"]
