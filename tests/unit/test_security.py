import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from auth.rate_limit import retry_after_seconds
from auth.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    verify_password,
)
from core.config import Settings
from core.errors import UnauthorizedError
from db.models import Role


def test_password_hash_roundtrip() -> None:
    hashed = hash_password("correct horse battery")
    assert hashed.startswith("$argon2")
    assert verify_password("correct horse battery", hashed)
    assert not verify_password("wrong", hashed)
    assert not verify_password("anything", None)


def test_access_token_roundtrip(settings: Settings) -> None:
    uid, org = uuid.uuid4(), uuid.uuid4()
    claims = decode_access_token(settings, create_access_token(settings, user_id=uid, org_id=org,
                                                               role=Role.RECRUITER))
    assert (claims.user_id, claims.org_id, claims.role) == (uid, org, Role.RECRUITER)


def test_expired_token_rejected(settings: Settings) -> None:
    payload = {"sub": str(uuid.uuid4()), "org": str(uuid.uuid4()), "role": "ADMIN", "type": "access",
               "exp": datetime.now(UTC) - timedelta(seconds=1)}
    token = jwt.encode(payload, settings.jwt_secret.get_secret_value(), algorithm="HS256")
    with pytest.raises(UnauthorizedError, match="expired"):
        decode_access_token(settings, token)


def test_tampered_and_foreign_tokens_rejected(settings: Settings) -> None:
    token = create_access_token(settings, user_id=uuid.uuid4(), org_id=uuid.uuid4(), role=Role.HIRING_MANAGER)
    header, payload, sig = token.split(".")
    with pytest.raises(UnauthorizedError):
        decode_access_token(settings, f"{header}.{payload}.{sig[:-2]}xx")
    forged = jwt.encode({"sub": str(uuid.uuid4()), "org": str(uuid.uuid4()), "role": "ADMIN", "type": "access",
                         "exp": datetime.now(UTC) + timedelta(minutes=5)}, "attacker-secret-attacker-secret-123",
                        algorithm="HS256")
    with pytest.raises(UnauthorizedError):
        decode_access_token(settings, forged)


def test_alg_none_rejected(settings: Settings) -> None:
    token = jwt.encode({"sub": str(uuid.uuid4()), "org": str(uuid.uuid4()), "role": "ADMIN", "type": "access",
                        "exp": datetime.now(UTC) + timedelta(minutes=5)}, key=None, algorithm="none")
    with pytest.raises(UnauthorizedError):
        decode_access_token(settings, token)


def test_wrong_token_type_rejected(settings: Settings) -> None:
    token = jwt.encode({"sub": str(uuid.uuid4()), "org": str(uuid.uuid4()), "role": "ADMIN", "type": "refresh",
                        "exp": datetime.now(UTC) + timedelta(minutes=5)},
                       settings.jwt_secret.get_secret_value(), algorithm="HS256")
    with pytest.raises(UnauthorizedError, match="type"):
        decode_access_token(settings, token)


def test_refresh_tokens_are_random_and_only_hash_stored() -> None:
    a, b = new_refresh_token(), new_refresh_token()
    assert a != b
    assert len(a) >= 60
    assert hash_refresh_token(a) != a
    assert len(hash_refresh_token(a)) == 64


def test_retry_after_counts_down_to_window_end() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    assert retry_after_seconds(now - timedelta(seconds=100), 300, now) == 200
    assert retry_after_seconds(now - timedelta(seconds=299.5), 300, now) == 1
