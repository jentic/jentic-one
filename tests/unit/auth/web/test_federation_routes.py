"""Unit tests for the federation issuer routes and the ``federation-documents`` command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from jentic_one.__main__ import main
from jentic_one.auth.web import app as auth_app
from jentic_one.shared.auth.federation.documents import federation_documents
from jentic_one.shared.config import FederationConfig, load_config
from jentic_one.shared.context import Context
from tests.harness.federation import federation_config, p256_keypair, with_federation

_BASE_CONFIG = Path(__file__).resolve().parents[4] / "config" / "local-sqlite.yaml"
_ISSUER = "https://id.example.com/federation/aws"
_DISCOVERY = "/federation/aws/.well-known/openid-configuration"
_JWKS = "/federation/aws/jwks.json"
_NOT_FOUND = {"detail": "Not Found"}


def _app(federation: FederationConfig) -> FastAPI:
    app = FastAPI()
    # The real auth-surface router set, so the registration itself is covered.
    for router, prefix, _tags in auth_app.get_routers():
        app.include_router(router, prefix=prefix)
    app.state.ctx = Context(with_federation(load_config(_BASE_CONFIG), federation))
    return app


def _client(federation: FederationConfig) -> TestClient:
    return TestClient(_app(federation))


def _published_only() -> tuple[FederationConfig, str]:
    _, public_pem = p256_keypair()
    config = federation_config(
        issuer=_ISSUER,
        serve_discovery=True,
        published=[{"kid": "fed-1", "public_pem": public_pem}],
    )
    return config, public_pem


@pytest.mark.parametrize(
    "federation",
    [
        FederationConfig(),
        # Enabled but not serving (static hosting).
        federation_config(issuer=_ISSUER),
        # Serving but disabled.
        FederationConfig(issuer=_ISSUER, serve_discovery=True),
    ],
)
@pytest.mark.parametrize("path", [_DISCOVERY, _JWKS])
def test_plain_404_when_not_served(federation: FederationConfig, path: str) -> None:
    response = _client(federation).get(path)
    assert response.status_code == 404
    assert response.json() == _NOT_FOUND
    assert "cache-control" not in response.headers


@pytest.mark.parametrize(
    "path", ["/federation/other/.well-known/openid-configuration", "/federation/other/jwks.json"]
)
def test_wrong_name_is_plain_404(path: str) -> None:
    config, _ = _published_only()
    response = _client(config).get(path)
    assert response.status_code == 404
    assert response.json() == _NOT_FOUND


def test_discovery_document_golden() -> None:
    config, _ = _published_only()
    response = _client(config).get(_DISCOVERY)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "public, max-age=300"
    assert response.content == (
        b"{\n"
        b'  "issuer": "https://id.example.com/federation/aws",\n'
        b'  "jwks_uri": "https://id.example.com/federation/aws/jwks.json",\n'
        b'  "response_types_supported": [\n    "id_token"\n  ],\n'
        b'  "subject_types_supported": [\n    "public"\n  ],\n'
        b'  "id_token_signing_alg_values_supported": [\n    "ES256"\n  ],\n'
        b'  "claims_supported": [\n    "iss",\n    "sub",\n    "aud",\n    "iat",\n'
        b'    "nbf",\n    "exp",\n    "jti",\n    "act"\n  ]\n'
        b"}\n"
    )


def test_jwks_served_without_any_private_key() -> None:
    config, _ = _published_only()
    assert config.signing == []
    response = _client(config).get(_JWKS)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=300"
    (key,) = response.json()["keys"]
    assert key["kid"] == "fed-1"
    assert set(key) == {"kty", "crv", "use", "alg", "kid", "x", "y"}


def test_routes_are_schema_hidden() -> None:
    config, _ = _published_only()
    paths = _app(config).openapi()["paths"]
    assert not [p for p in paths if p.startswith("/federation")]


def test_root_documents_unaffected_by_federation() -> None:
    config, _ = _published_only()
    on = _client(config)
    off = _client(FederationConfig())
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/jwks.json"):
        assert on.get(path).content == off.get(path).content


def test_cli_writes_the_bytes_the_routes_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, public_pem = p256_keypair()
    private_pem, _ = p256_keypair()
    monkeypatch.setenv("JENTIC_CONFIG_FILE", str(_BASE_CONFIG))
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ENABLED", "true")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ISSUER", _ISSUER)
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__SERVE_DISCOVERY", "true")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__PUBLISHED__0__KID", "fed-1")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__PUBLISHED__0__PUBLIC_PEM", public_pem)
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__SIGNING__0__KID", "fed-2")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__SIGNING__0__PRIVATE_KEY_PEM", private_pem)
    out = tmp_path / "dist"
    assert main(["federation-documents", "--out", str(out)]) == 0

    federation = load_config().auth.federation
    client = _client(federation)
    assert (out / ".well-known" / "openid-configuration").read_bytes() == client.get(
        _DISCOVERY
    ).content
    jwks_bytes = (out / "jwks.json").read_bytes()
    assert jwks_bytes == client.get(_JWKS).content
    assert [k["kid"] for k in json.loads(jwks_bytes)["keys"]] == ["fed-1", "fed-2"]
    assert b"PRIVATE" not in jwks_bytes
    assert sorted(p.name for p in out.rglob("*") if p.is_file()) == [
        "jwks.json",
        "openid-configuration",
    ]


def test_cli_static_issuer_with_any_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, public_pem = p256_keypair()
    monkeypatch.setenv("JENTIC_CONFIG_FILE", str(_BASE_CONFIG))
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ISSUER", "https://static.example.com/oidc/v1")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__PUBLISHED__0__KID", "fed-1")
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__PUBLISHED__0__PUBLIC_PEM", public_pem)
    assert main(["federation-documents", "--out", str(tmp_path)]) == 0
    doc = json.loads((tmp_path / ".well-known" / "openid-configuration").read_bytes())
    assert doc["jwks_uri"] == "https://static.example.com/oidc/v1/jwks.json"


def test_cli_refuses_without_issuer_or_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("JENTIC_CONFIG_FILE", str(_BASE_CONFIG))
    assert main(["federation-documents", "--out", str(tmp_path)]) == 1
    assert "issuer is not set" in capsys.readouterr().err
    monkeypatch.setenv("JENTIC__AUTH__FEDERATION__ISSUER", _ISSUER)
    assert main(["federation-documents", "--out", str(tmp_path)]) == 1
    assert "no keys" in capsys.readouterr().err
    assert not any(tmp_path.iterdir())


def test_documents_cached_per_key_set() -> None:
    config, _ = _published_only()
    assert federation_documents(config) is federation_documents(config.model_copy())
    other, _ = _published_only()
    assert federation_documents(other).jwks != federation_documents(config).jwks
