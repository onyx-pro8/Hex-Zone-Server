"""MDTMS shares a seller's product listing as that seller's SERVICE message."""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import Owner
from app.models.owner import AccountType, OwnerRole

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
    settings.MDTMS_REDIRECT_URIS = REDIRECT
    yield session
    settings.MDTMS_CLIENT_ID, settings.MDTMS_CLIENT_SECRET, settings.MDTMS_REDIRECT_URIS = saved
    app.dependency_overrides.clear()
    session.close()
    Base.metadata.drop_all(bind=engine)


def _owner(db, *, active=True):
    tag = uuid.uuid4().hex[:8]
    owner = Owner(
        email=f"grower-{tag}@example.com",
        username=f"grower{tag}",
        zone_id=f"Z-{tag}",
        first_name="Gail",
        last_name="Grower",
        hashed_password="unused",
        api_key=f"key-{tag}",
        address="Farm Road",
        phone="555-0100",
        role=OwnerRole.ADMINISTRATOR,
        account_type=AccountType.PRIVATE_PLUS,
        active=active,
    )
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return owner


def _body(owner, **overrides):
    body = {
        "client_id": "mdtms",
        "client_secret": "shared-secret",
        "subject_id": str(owner.id),
        "subject": "Fresh strawberries",
        "subtopic": "fruits",
        "description": "Picked this morning. $4.50 per box.",
        "images": ["https://mdtms-api.example.com/api/products/7/images/1"],
        "link_url": "https://mdtms.example.com/p/7",
        "latitude": 43.65,
        "longitude": -79.38,
    }
    body.update(overrides)
    return body


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_broadcast_sends_a_products_service_message_from_the_seller(db):
    owner = _owner(db)
    sent = {}

    def fake_create(_db, sender, message):
        sent["sender"] = sender.id
        sent["message"] = message
        return {"id": "evt-1", "sender_id": sender.id, "delivered_owner_ids": [11, 12, 13], "type": "SERVICE"}

    with patch(
        "app.services.message_feature_service.create_geo_propagated_message", side_effect=fake_create
    ), patch("app.routers.message_feature._finalize_geo_propagation", new=AsyncMock()) as finalize:
        async with _client() as client:
            res = await client.post("/mdtms/broadcast", json=_body(owner))

    assert res.status_code == 200, res.text
    assert res.json() == {"message_id": "evt-1", "delivered_count": 3, "skipped": False, "reason": None}
    assert sent["sender"] == owner.id
    message = sent["message"]
    assert message.type.value == "SERVICE"
    assert message.msg["topic"] == "products"
    assert message.msg["subtopic"] == "fruits"
    assert message.msg["subject"] == "Fresh strawberries"
    assert message.msg["link_url"] == "https://mdtms.example.com/p/7"
    assert message.msg["link_label"] == "View product"
    assert message.position.latitude == pytest.approx(43.65)
    finalize.assert_awaited_once()


@pytest.mark.asyncio
async def test_broadcast_needs_the_secret_an_mdtms_link_and_a_known_subtopic(db):
    owner = _owner(db)
    with patch("app.services.message_feature_service.create_geo_propagated_message") as create:
        async with _client() as client:
            wrong_secret = await client.post("/mdtms/broadcast", json=_body(owner, client_secret="guess"))
            other_site = await client.post(
                "/mdtms/broadcast", json=_body(owner, link_url="https://evil.example.com/p/7")
            )
            lookalike = await client.post(
                "/mdtms/broadcast", json=_body(owner, link_url="https://mdtms.example.com.evil.io/p/7")
            )
            bad_subtopic = await client.post("/mdtms/broadcast", json=_body(owner, subtopic="cars"))
    assert wrong_secret.status_code == 401
    assert other_site.status_code == 400
    assert other_site.json()["error_code"] == "MDTMS_BAD_LINK"
    assert lookalike.status_code == 400
    assert bad_subtopic.status_code == 422
    create.assert_not_called()


@pytest.mark.asyncio
async def test_broadcast_refuses_unknown_or_inactive_sellers(db):
    inactive = _owner(db, active=False)
    with patch("app.services.message_feature_service.create_geo_propagated_message") as create:
        async with _client() as client:
            unknown = await client.post("/mdtms/broadcast", json={**_body(inactive), "subject_id": "999999"})
            not_a_number = await client.post("/mdtms/broadcast", json={**_body(inactive), "subject_id": "abc"})
            stopped = await client.post("/mdtms/broadcast", json=_body(inactive))
    assert unknown.status_code == 404
    assert not_a_number.status_code == 404
    assert stopped.status_code == 403
    create.assert_not_called()
