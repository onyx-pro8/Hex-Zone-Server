"""Welcome text for a new network member: shown to the joiner only, never broadcast."""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from passlib.context import CryptContext
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core import security
from app.database import Base, get_db
from app.main import app
from app.services.member_join_welcome_service import render_member_join_welcome


TEST_DATABASE_URL = "sqlite:///:memory:"


@pytest.fixture(autouse=True)
def plain_password_hashing(monkeypatch):
    """Keep these tests independent of the installed bcrypt version."""
    monkeypatch.setattr(security, "pwd_context", CryptContext(schemes=["plaintext"]))


@pytest.fixture
def test_db():
    engine = create_engine(TEST_DATABASE_URL, echo=False)
    testing_session_maker = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    with testing_session_maker() as session:
        yield session
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def override_get_db(test_db):
    def _override_get_db():
        yield test_db

    app.dependency_overrides[get_db] = _override_get_db
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def no_broadcast():
    """Fail if a join pushes anything over the socket or to a smart home hub."""
    with (
        patch(
            "app.websocket.manager.ws_manager.broadcast_to_users", new_callable=AsyncMock
        ) as broadcast,
        patch(
            "app.services.smart_home_webhook_service.send_smart_home_webhooks",
            new_callable=AsyncMock,
            return_value={"webhook_owner_results": []},
        ) as send_webhooks,
    ):
        yield
    broadcast.assert_not_awaited()
    send_webhooks.assert_not_awaited()


async def _register_admin(client: AsyncClient, *, zone_id: str) -> tuple[int, str]:
    email = f"mjw-admin-{uuid.uuid4().hex[:10]}@example.com"
    response = await client.post(
        "/owners/register",
        json={
            "email": email,
            "zone_id": zone_id,
            "first_name": "Zone",
            "last_name": "Admin",
            "account_type": "private_plus",
            "password": "SecurePassword123",
            "registration_code": "FREE",
            "address": "Admin Address",
        },
    )
    assert response.status_code == 201, response.text
    assert response.json().get("joinWelcomeMessage") is None
    owner_id = response.json()["id"]
    login = await client.post("/owners/login", json={"email": email, "password": "SecurePassword123"})
    assert login.status_code == 200
    return owner_id, login.json()["access_token"]


async def _message_texts(client: AsyncClient, owner_id: int, token: str) -> list[str]:
    response = await client.get(
        f"/messages/?owner_id={owner_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    return [row["message"] for row in response.json()]


@pytest.mark.asyncio
async def test_qr_join_welcome_goes_to_joiner_only(test_db, override_get_db, no_broadcast):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        zone_id = f"zone-mjw-{uuid.uuid4().hex[:8]}"
        admin_id, admin_token = await _register_admin(client, zone_id=zone_id)

        generate = await client.post(
            "/utils/qr/generate",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"expires_in_hours": 24},
        )
        assert generate.status_code == 200
        token = generate.json()["token"]

        join = await client.post(
            "/utils/qr/join",
            json={
                "token": token,
                "email": f"mjw-user-{uuid.uuid4().hex[:8]}@example.com",
                "first_name": "New",
                "last_name": "Member",
                "password": "SecurePassword123",
                "address": "Member Address",
            },
        )
        assert join.status_code == 200, join.text
        expected = f"Welcome! New Member has joined the {zone_id}."
        assert join.json().get("joinWelcomeMessage") == expected

        # Nothing is posted to the network: not to the admin, not into the joiner's feed.
        assert expected not in await _message_texts(client, admin_id, admin_token)
        joined_login = await client.post(
            "/owners/login",
            json={"email": join.json()["email"], "password": "SecurePassword123"},
        )
        assert joined_login.status_code == 200
        joined_texts = await _message_texts(
            client, join.json()["id"], joined_login.json()["access_token"]
        )
        assert expected not in joined_texts


@pytest.mark.asyncio
async def test_member_register_welcome_goes_to_joiner_only(test_db, override_get_db, no_broadcast):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        zone_id = f"zone-mjw-reg-{uuid.uuid4().hex[:8]}"
        admin_id, admin_token = await _register_admin(client, zone_id=zone_id)

        # The admin's own wording is used as written; only placeholders are filled in.
        settings = await client.put(
            "/me/settings",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"memberJoinWelcome": "Hi {first_name}, welcome to {network_name}!"},
        )
        assert settings.status_code == 200, settings.text

        register = await client.post(
            "/owners/register",
            json={
                "email": f"mjw-reg-user-{uuid.uuid4().hex[:8]}@example.com",
                "zone_id": zone_id,
                "first_name": "Registered",
                "last_name": "User",
                # Replaced by the admin's member account type on signup.
                "account_type": "private_plus",
                "role": "user",
                "account_owner_id": admin_id,
                "password": "SecurePassword123",
                "address": "User Address",
            },
        )
        assert register.status_code == 201, register.text
        expected = f"Hi Registered, welcome to {zone_id}!"
        assert register.json().get("joinWelcomeMessage") == expected
        assert expected not in await _message_texts(client, admin_id, admin_token)


def test_render_member_join_welcome_default():
    class Stub:
        first_name = "Ada"
        last_name = "Lovelace"
        zone_id = "NET-1"

    assert render_member_join_welcome(Stub(), network_name="NET-1") == (
        "Welcome! Ada Lovelace has joined the NET-1."
    )
    assert render_member_join_welcome(
        Stub(),
        network_name="Family Net",
        template="Welcome! {member name} has joined the {network name}",
    ) == "Welcome! Ada Lovelace has joined the Family Net"
