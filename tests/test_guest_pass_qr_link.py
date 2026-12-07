"""Guest pass QR link: only valid, unused passes get a QR, and a dead QR is replaced."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import create_access_token
from app.database import Base, get_db
from app.main import app
from app.models import Owner
from app.models.guest_access_qr_token import GuestAccessQrToken
from app.models.guest_pass import GuestPass, GuestPassStatus
from app.models.owner import OwnerRole

ZONE = "GP-NET"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()

    def _get_db():
        yield session

    app.dependency_overrides[get_db] = _get_db
    yield session
    app.dependency_overrides.clear()
    session.close()
    Base.metadata.drop_all(bind=engine)


def _admin(db) -> Owner:
    tag = uuid.uuid4().hex[:8]
    owner = Owner(
        email=f"admin-{tag}@example.com",
        username=f"admin{tag}",
        zone_id=ZONE,
        first_name="Admin",
        last_name="Test",
        hashed_password="unused",
        api_key=f"key-{tag}",
        address="Somewhere",
        role=OwnerRole.ADMINISTRATOR,
    )
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return owner


def _pass(db, admin: Owner, **overrides) -> GuestPass:
    row = GuestPass(
        zone_id=ZONE,
        event_id=f"EVT-{uuid.uuid4().hex[:6]}",
        requested_by=admin.id,
        status=GuestPassStatus.ACCEPTED,
        expires_at=datetime.utcnow() + timedelta(days=7),
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _headers(owner: Owner) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token({'sub': str(owner.id)})}"}


def _gt(body: dict) -> str:
    path = body["data"]["path_with_query"]
    return parse_qs(urlparse(path).query)["gt"][0]


async def _qr_link(client, admin, pass_row):
    return await client.get(
        f"/api/access/guest-passes/{pass_row.id}/qr-link", headers=_headers(admin)
    )


@pytest.mark.asyncio
async def test_valid_pass_qr_previews_its_event_id(db):
    admin = _admin(db)
    pass_row = _pass(db, admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await _qr_link(client, admin, pass_row)
        assert res.status_code == 200, res.text
        preview = await client.get(
            "/api/access/qr-tokens/preview", params={"guest_qr_token": _gt(res.json())}
        )
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["event_id"] == pass_row.event_id


@pytest.mark.asyncio
async def test_used_up_qr_on_unused_pass_is_replaced(db):
    admin = _admin(db)
    pass_row = _pass(db, admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await _qr_link(client, admin, pass_row)
        old_gt = _gt(first.json())
        token = db.query(GuestAccessQrToken).filter(GuestAccessQrToken.token == old_gt).one()
        token.use_count = token.max_uses
        db.commit()

        second = await _qr_link(client, admin, pass_row)
        assert second.status_code == 200, second.text
        new_gt = _gt(second.json())
        preview = await client.get(
            "/api/access/qr-tokens/preview", params={"guest_qr_token": new_gt}
        )
    assert new_gt != old_gt
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["event_id"] == pass_row.event_id
    db.refresh(token)
    assert token.revoked_at is not None


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"used_by_guest_id": "guest-1"}, "PASS_USED"),
        ({"expires_at": datetime.utcnow() - timedelta(hours=1)}, "PASS_EXPIRED"),
        ({"status": GuestPassStatus.REVOKED}, "PASS_INACTIVE"),
        ({"status": GuestPassStatus.REJECTED}, "PASS_INACTIVE"),
    ],
)
@pytest.mark.asyncio
async def test_finished_pass_has_no_qr(db, overrides, code):
    admin = _admin(db)
    pass_row = _pass(db, admin, **overrides)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await _qr_link(client, admin, pass_row)
    assert res.status_code == 409, res.text
    assert code in json.dumps(res.json())
    assert db.query(GuestAccessQrToken).count() == 0
