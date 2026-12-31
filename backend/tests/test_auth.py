import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import jwt
from conftest import ADMIN_EMAIL, ADMIN_PASSWORD, API, PASSWORD, TEST_JWT_SECRET, login
from sqlalchemy import select

from app.container import Container
from app.models import AuditLog, RefreshToken, User


async def register(
    client: httpx.AsyncClient, email: str, password: str = PASSWORD
) -> httpx.Response:
    return await client.post(f"{API}/auth/register", json={"email": email, "password": password})


async def test_register_creates_viewer_and_never_returns_password(
    client: httpx.AsyncClient, container: Container
) -> None:
    response = await register(client, "New.User@Example.com")
    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "new.user@example.com"
    assert body["role"] == "viewer"
    assert "password" not in response.text.lower()

    async with container.db.session() as session:
        user = (await session.execute(select(User).where(User.email == body["email"]))).scalar_one()
    assert user.password_hash.startswith("$argon2id$")
    assert PASSWORD not in user.password_hash


async def test_register_rejects_duplicates_weak_passwords_and_unknown_fields(
    client: httpx.AsyncClient,
) -> None:
    assert (await register(client, "dup@example.com")).status_code == 201
    assert (await register(client, "DUP@example.com")).status_code == 409
    assert (await register(client, "weak@example.com", "short")).status_code == 422
    assert (await register(client, "not-an-email")).status_code == 422
    # Mass assignment: a client cannot pick its own role.
    response = await client.post(
        f"{API}/auth/register",
        json={"email": "evil@example.com", "password": PASSWORD, "role": "admin"},
    )
    assert response.status_code == 422


async def test_validation_errors_do_not_echo_input(client: httpx.AsyncClient) -> None:
    response = await register(client, "echo@example.com", "hunter2")
    assert response.status_code == 422
    assert "hunter2" not in response.text
    assert response.json()["error"]["code"] == "validation_failed"


async def test_login_and_me(client: httpx.AsyncClient) -> None:
    headers = await login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    me = await client.get(f"{API}/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["role"] == "admin"
    assert "users:manage" in me.json()["permissions"]


async def test_login_failures_are_indistinguishable_and_audited(
    client: httpx.AsyncClient, container: Container
) -> None:
    wrong_password = await client.post(
        f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": "wrong-password-xx"}
    )
    unknown_user = await client.post(
        f"{API}/auth/login", json={"email": "nobody@example.com", "password": "wrong-password-xx"}
    )
    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json()["error"]["message"] == unknown_user.json()["error"]["message"]

    async with container.db.session() as session:
        failures = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "auth.login", AuditLog.outcome == "failure"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(failures) == 2
    assert "wrong-password" not in str([f.details for f in failures])


async def test_protected_routes_require_a_valid_token(client: httpx.AsyncClient) -> None:
    assert (await client.get(f"{API}/auth/me")).status_code == 401
    bad = await client.get(f"{API}/auth/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert bad.status_code == 401
    assert bad.headers["www-authenticate"] == "Bearer"


def _forge(**claims: object) -> dict[str, str]:
    now = datetime.now(UTC)
    payload = {
        "sub": "00000000-0000-0000-0000-000000000000",
        "typ": "access",
        "iss": "enterprise-mcp-gateway",
        "iat": now,
        "exp": now + timedelta(minutes=5),
    } | claims
    key = payload.pop("_key", TEST_JWT_SECRET)
    algorithm = payload.pop("_alg", "HS256")
    return {"Authorization": f"Bearer {jwt.encode(payload, key, algorithm=algorithm)}"}  # type: ignore[arg-type]


async def test_forged_and_malformed_tokens_are_rejected(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    me = (await client.get(f"{API}/auth/me", headers=admin)).json()
    real = {"sub": me["id"]}
    assert (await client.get(f"{API}/auth/me", headers=_forge(**real))).status_code == 200

    cases = {
        "wrong key": _forge(**real, _key="another-secret-key-of-sufficient-length-000"),
        "expired": _forge(**real, exp=datetime.now(UTC) - timedelta(seconds=1)),
        "wrong type": _forge(**real, typ="refresh"),
        "wrong issuer": _forge(**real, iss="someone-else"),
        "unknown user": _forge(),
        "other algorithm": _forge(**real, _alg="HS512"),
    }
    for name, headers in cases.items():
        assert (await client.get(f"{API}/auth/me", headers=headers)).status_code == 401, name

    # alg=none: an unsigned token claiming to be the admin.
    unsigned = jwt.encode({"sub": me["id"], "typ": "access"}, key="", algorithm="none")
    response = await client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {unsigned}"})
    assert response.status_code == 401


async def _tokens(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post(
        f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    return response.json()  # type: ignore[no-any-return]


async def test_refresh_rotates_and_stores_only_hashes(
    client: httpx.AsyncClient, container: Container
) -> None:
    first = await _tokens(client)
    rotated = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert rotated.status_code == 200
    second = rotated.json()
    assert second["refresh_token"] != first["refresh_token"]
    headers = {"Authorization": f"Bearer {second['access_token']}"}
    assert (await client.get(f"{API}/auth/me", headers=headers)).status_code == 200

    async with container.db.session() as session:
        stored = (await session.execute(select(RefreshToken.token_hash))).scalars().all()
    assert first["refresh_token"] not in stored and second["refresh_token"] not in stored
    assert all(len(h) == 64 for h in stored)


async def test_refresh_token_reuse_revokes_the_whole_family(client: httpx.AsyncClient) -> None:
    first = await _tokens(client)
    second = (
        await client.post(f"{API}/auth/refresh", json={"refresh_token": first["refresh_token"]})
    ).json()

    # The already-rotated token is presented again (theft or replay).
    replay = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert replay.status_code == 401
    # ...which also kills the legitimate successor.
    successor = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": second["refresh_token"]}
    )
    assert successor.status_code == 401


async def test_concurrent_refresh_yields_exactly_one_winner(client: httpx.AsyncClient) -> None:
    tokens = await _tokens(client)
    body = {"refresh_token": tokens["refresh_token"]}
    responses = await asyncio.gather(
        *(client.post(f"{API}/auth/refresh", json=body) for _ in range(5))
    )
    assert sorted(r.status_code for r in responses).count(200) == 1


async def test_logout_revokes_refresh_token(client: httpx.AsyncClient) -> None:
    tokens = await _tokens(client)
    body = {"refresh_token": tokens["refresh_token"]}
    assert (await client.post(f"{API}/auth/logout", json=body)).status_code == 204
    assert (await client.post(f"{API}/auth/refresh", json=body)).status_code == 401


async def test_refresh_rejects_garbage(client: httpx.AsyncClient) -> None:
    response = await client.post(f"{API}/auth/refresh", json={"refresh_token": "x" * 40})
    assert response.status_code == 401
