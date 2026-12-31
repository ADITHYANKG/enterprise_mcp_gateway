import httpx
from conftest import ADMIN_EMAIL, API, PASSWORD, UserFactory, login


async def test_roles_and_permissions_are_seeded(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    roles = {r["name"]: r for r in (await client.get(f"{API}/roles", headers=admin)).json()}
    assert set(roles) == {"admin", "developer", "viewer"}
    assert "tools:execute" in roles["developer"]["permissions"]
    assert "tools:execute" not in roles["viewer"]["permissions"]
    assert "servers:manage" not in roles["developer"]["permissions"]
    # Viewer is read-only: nothing that mutates or executes.
    assert all(p.endswith(":read") for p in roles["viewer"]["permissions"])


async def test_only_admins_manage_users(
    client: httpx.AsyncClient, admin: dict[str, str], make_user: UserFactory
) -> None:
    for role in ("developer", "viewer"):
        headers, user = await make_user(role)
        assert (await client.get(f"{API}/users", headers=headers)).status_code == 403
        create = await client.post(
            f"{API}/users",
            json={"email": f"x-{role}@example.com", "password": PASSWORD, "role": "admin"},
            headers=headers,
        )
        assert create.status_code == 403
        # ...including promoting themselves.
        promote = await client.patch(
            f"{API}/users/{user['id']}", json={"role": "admin"}, headers=headers
        )
        assert promote.status_code == 403

    listing = await client.get(f"{API}/users", headers=admin)
    assert listing.status_code == 200
    assert listing.json()["total"] == 3
    assert "password" not in listing.text


async def test_role_change_applies_to_tokens_already_issued(
    client: httpx.AsyncClient, admin: dict[str, str], make_user: UserFactory
) -> None:
    headers, user = await make_user("viewer")
    assert (await client.get(f"{API}/users", headers=headers)).status_code == 403

    promoted = await client.patch(
        f"{API}/users/{user['id']}", json={"role": "admin"}, headers=admin
    )
    assert promoted.status_code == 200 and promoted.json()["role"] == "admin"
    # Same access token, new permissions: nothing is cached in the JWT.
    assert (await client.get(f"{API}/users", headers=headers)).status_code == 200

    await client.patch(f"{API}/users/{user['id']}", json={"role": "viewer"}, headers=admin)
    assert (await client.get(f"{API}/users", headers=headers)).status_code == 403


async def test_deactivation_cuts_access_immediately(
    client: httpx.AsyncClient, admin: dict[str, str], make_user: UserFactory
) -> None:
    _, user = await make_user("developer")
    tokens = (
        await client.post(f"{API}/auth/login", json={"email": user["email"], "password": PASSWORD})
    ).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get(f"{API}/auth/me", headers=headers)).status_code == 200

    response = await client.patch(
        f"{API}/users/{user['id']}", json={"is_active": False}, headers=admin
    )
    assert response.status_code == 200

    assert (await client.get(f"{API}/auth/me", headers=headers)).status_code == 401
    refresh = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refresh.status_code == 401
    relogin = await client.post(
        f"{API}/auth/login", json={"email": user["email"], "password": PASSWORD}
    )
    assert relogin.status_code == 401


async def test_admin_cannot_lock_the_system_out(
    client: httpx.AsyncClient, admin: dict[str, str], make_user: UserFactory
) -> None:
    me = (await client.get(f"{API}/auth/me", headers=admin)).json()
    demote = await client.patch(f"{API}/users/{me['id']}", json={"role": "viewer"}, headers=admin)
    assert demote.status_code == 409
    deactivate = await client.patch(
        f"{API}/users/{me['id']}", json={"is_active": False}, headers=admin
    )
    assert deactivate.status_code == 409

    # A second admin still cannot remove the last *other* admin... until there are two.
    other_headers, other = await make_user("admin")
    assert (
        await client.patch(
            f"{API}/users/{me['id']}", json={"role": "viewer"}, headers=other_headers
        )
    ).status_code == 200
    # Now `other` is the only admin left and is protected.
    assert (
        await client.patch(
            f"{API}/users/{other['id']}",
            json={"is_active": False},
            headers=await login(client, ADMIN_EMAIL, "admin-password-123"),
        )
    ).status_code == 403


async def test_grant_lifecycle(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, str],
) -> None:
    dev_headers, dev = await make_user("developer")
    tools = (await client.get(f"{API}/tools", headers=admin)).json()["items"]
    tool = next(t for t in tools if t["name"] == "add")
    base = f"{API}/users/{dev['id']}"

    # Only admins grant, and not to themselves by another route.
    forbidden = await client.put(
        f"{base}/servers/{mock_server['id']}", json={"access_level": "manage"}, headers=dev_headers
    )
    assert forbidden.status_code == 403

    assert (
        await client.put(
            f"{base}/servers/{mock_server['id']}", json={"access_level": "use"}, headers=admin
        )
    ).status_code == 204
    assert (
        await client.put(f"{base}/tools/{tool['id']}", json={"effect": "allow"}, headers=admin)
    ).status_code == 204
    # Idempotent upsert that changes the level.
    assert (
        await client.put(
            f"{base}/servers/{mock_server['id']}", json={"access_level": "manage"}, headers=admin
        )
    ).status_code == 204

    grants = (await client.get(f"{base}/permissions", headers=admin)).json()
    assert grants["servers"] == [
        {"server_id": mock_server["id"], "server_name": "mock", "access_level": "manage"}
    ]
    assert grants["tools"][0]["tool_name"] == "add" and grants["tools"][0]["effect"] == "allow"

    assert (
        await client.put(f"{base}/tools/{tool['id']}", json={"effect": "maybe"}, headers=admin)
    ).status_code == 422
    unknown = "00000000-0000-0000-0000-000000000000"
    assert (
        await client.put(f"{base}/tools/{unknown}", json={"effect": "allow"}, headers=admin)
    ).status_code == 404

    assert (await client.delete(f"{base}/tools/{tool['id']}", headers=admin)).status_code == 204
    assert (await client.delete(f"{base}/tools/{tool['id']}", headers=admin)).status_code == 404
    assert (
        await client.delete(f"{base}/servers/{mock_server['id']}", headers=admin)
    ).status_code == 204
    assert (await client.get(f"{base}/permissions", headers=admin)).json() == {
        "servers": [],
        "tools": [],
    }
