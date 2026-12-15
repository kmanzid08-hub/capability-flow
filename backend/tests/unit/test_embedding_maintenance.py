from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.api.v1 import embedding_maintenance as maintenance


def test_maintenance_token_requires_trusted_signed_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    another_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        maintenance._JWKS, "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key=private_key.public_key()),
    )
    now = datetime.now(UTC)
    claims = {
        **maintenance.EXPECTED,
        "event_name": "push",
        "iss": maintenance.ISSUER,
        "aud": maintenance.AUDIENCE,
        "sub": "repo:kmanzid08-hub/capability-flow:ref:refs/heads/main",
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(minutes=5),
    }

    def token(**overrides: object) -> str:
        return jwt.encode({**claims, **overrides}, private_key, algorithm="RS256")

    assert maintenance.verify_maintenance_token(token())
    assert not maintenance.verify_maintenance_token(token(ref="refs/heads/feature"))
    assert not maintenance.verify_maintenance_token(token(repository_id="1"))
    assert not maintenance.verify_maintenance_token(token(repository_owner_id="1"))
    assert not maintenance.verify_maintenance_token(token(workflow_ref="other"))
    assert not maintenance.verify_maintenance_token(token(event_name="pull_request"))
    assert not maintenance.verify_maintenance_token(token(aud="different"))
    assert not maintenance.verify_maintenance_token(token(iss="https://example.com"))
    assert not maintenance.verify_maintenance_token(
        token(exp=now - timedelta(minutes=1))
    )
    assert not maintenance.verify_maintenance_token(
        jwt.encode(claims, another_key, algorithm="RS256")
    )
    assert not maintenance.verify_maintenance_token("malformed")
