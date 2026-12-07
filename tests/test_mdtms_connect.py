"""Signing in to MDTMS with a Safe Zone Patrol account (connect + exchange)."""
from __future__ import annotations

import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.security import create_access_token
from app.database import Base, get_db
from app.main import app
from app.models import Owner
from app.models.owner import AccountType, OwnerRole
from app.routers import mdtms as mdtms_router

REDIRECT = "https://mdtms.example.com/auth/szp/callback"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()

    def _get_db():
        yield session

    app.dependency_overrides[get_db] = _get_db
    saved = (settings.MDTMS_CLIENT_ID, settings.MDTMS_CLIENT_SECRET, settings.MDTMS_REDIRECT_URIS)
    settings.MDTMS_CLIENT_ID = "mdtms"
    settings.MDTMS_CLIENT_SECRET = "shared-secret"
    settings.MDTMS_REDIRECT_URIS = f"{REDIRECT}, https://other.example.com/cb"
    mdtms_router._used_codes.clear()
    yield session
    settings.MDTMS_CLIENT_ID, settings.MDTMS_CLIENT_SECRET, settings.MDTMS_REDIRECT_URIS = saved
    app.dependency_overrides.clear()
    session.close()
    Base.metadata.drop_all(bind=engine)


def _owner(db, *, first="Alice", active=True):
    tag = uuid.uuid4().hex[:8]
    owner = Owner(
        email=f"{first.lower()}-{tag}@example.com",
        username=f"{first.lower()}{tag}",
        zone_id=f"Z-{tag}",
        first_name=first,
        last_name="Grower",
        hashed_password="unused",
        api_key=f"key-{tag}",
        address="Somewhere",
        phone="555-0100",
        role=OwnerRole.ADMINISTRATOR,
        account_type=AccountType.PRIVATE_PLUS,
        active=active,
    )
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return owner


def _auth(owner):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(owner.id)})}"}


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _connect(client, owner, redirect=REDIRECT, client_id="mdtms"):
    return await client.post(
        "/mdtms/connect",
        json={"client_id": client_id, "redirect_uri": redirect, "state": "state-12345"},
        headers=_auth(owner),
    )


def _code_from(res):
    query = parse_qs(urlparse(res.json()["redirect_url"]).query)
    assert query["state"] == ["state-12345"]
    return query["code"][0]


async def _exchange(client, code, secret="shared-secret", redirect=REDIRECT):
    return await client.post(
        "/mdtms/exchange",
        json={"client_id": "mdtms", "client_secret": secret, "code": code, "redirect_uri": redirect},
    )


@pytest.mark.asyncio
async def test_connect_then_exchange_returns_profile_once(db):
    owner = _owner(db)
    async with _client() as client:
        res = await _connect(client, owner)
        assert res.status_code == 200, res.text
        assert res.json()["redirect_url"].startswith(REDIRECT + "?code=")
        code = _code_from(res)

        profile = await _exchange(client, code)
        assert profile.status_code == 200, profile.text
        body = profile.json()
        assert body["subject_id"] == str(owner.id)
        assert body["email"] == owner.email
        assert body["full_name"] == "Alice Grower"
        assert body["phone"] == "555-0100"

        again = await _exchange(client, code)
        assert again.status_code == 400
        assert again.json()["error_code"] == "MDTMS_BAD_CODE"


@pytest.mark.asyncio
async def test_exchange_needs_the_client_secret_and_same_redirect(db):
    owner = _owner(db)
    async with _client() as client:
        code = _code_from(await _connect(client, owner))
        wrong_secret = await _exchange(client, code, secret="guess")
        assert wrong_secret.status_code == 401
        wrong_redirect = await _exchange(client, code, redirect="https://other.example.com/cb")
        assert wrong_redirect.status_code == 400


@pytest.mark.asyncio
async def test_connect_refuses_unknown_client_and_redirect(db):
    owner = _owner(db)
    async with _client() as client:
        bad_redirect = await _connect(client, owner, redirect="https://evil.example.com/cb")
        assert bad_redirect.status_code == 400
        assert bad_redirect.json()["error_code"] == "MDTMS_BAD_REDIRECT"
        bad_client = await _connect(client, owner, client_id="someone-else")
        assert bad_client.status_code == 401


@pytest.mark.asyncio
async def test_connect_requires_sign_in(db):
    async with _client() as client:
        res = await client.post(
            "/mdtms/connect",
            json={"client_id": "mdtms", "redirect_uri": REDIRECT, "state": "state-12345"},
        )
        assert res.status_code in (401, 403)


@pytest.mark.asyncio
async def test_code_is_not_a_session_token(db):
    owner = _owner(db)
    async with _client() as client:
        code = _code_from(await _connect(client, owner))
        me = await client.get("/owners/me", headers={"Authorization": f"Bearer {code}"})
        assert me.status_code == 401


@pytest.mark.asyncio
async def test_disabled_when_secret_not_set(db):
    owner = _owner(db)
    settings.MDTMS_CLIENT_SECRET = ""
    async with _client() as client:
        res = await _connect(client, owner)
        assert res.status_code == 503


@pytest.mark.asyncio
async def test_client_check_for_approval_screen(db):
    async with _client() as client:
        ok = await client.get("/mdtms/client", params={"client_id": "mdtms", "redirect_uri": REDIRECT})
        assert ok.status_code == 200
        assert ok.json()["valid"] is True
        bad = await client.get("/mdtms/client", params={"client_id": "mdtms", "redirect_uri": "https://x.example/cb"})
        assert bad.status_code == 400
