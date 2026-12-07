"""Each community an account joins uses one slot of its zone limit."""
from __future__ import annotations

import json
import uuid
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import defer, sessionmaker
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.security import create_access_token
from app.database import Base, get_db
from app.main import app
from app.models import CommunalIdRegistry, Owner, Zone
from app.models.owner import AccountType, OwnerRole
from app.routers import zones as zones_router


@pytest.fixture(autouse=True)
def zones_without_geometry(monkeypatch):
    """SQLite has no SpatiaLite, so load community zones without the geometry column."""

    def _find(db, reference_id):
        rows = (
            db.query(Zone)
            .options(defer(Zone.geo_fence_polygon))
            .filter(Zone.active.is_(True))
            .order_by(Zone.id.asc())
            .all()
        )
        matched = []
        for zone in rows:
            config = (zone.parameters or {}).get("config") or {}
            if config.get("communal_id") == reference_id:
                set_committed_value(zone, "geo_fence_polygon", None)
                matched.append(zone)
        return matched

    monkeypatch.setattr(zones_router, "find_zones_by_communal_id", _find)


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
    original_total = settings.MAX_ZONES_ADMINISTRATOR
    original_primary = settings.MAX_ZONES_ADMINISTRATOR_PRIMARY
    settings.MAX_ZONES_ADMINISTRATOR = 3
    settings.MAX_ZONES_ADMINISTRATOR_PRIMARY = 2
    yield session
    settings.MAX_ZONES_ADMINISTRATOR = original_total
    settings.MAX_ZONES_ADMINISTRATOR_PRIMARY = original_primary
    app.dependency_overrides.clear()
    session.close()
    Base.metadata.drop_all(bind=engine)


def _owner(db, *, first, zone_id, account_type=AccountType.PRIVATE_PLUS, role=OwnerRole.ADMINISTRATOR):
    tag = uuid.uuid4().hex[:8]
    owner = Owner(
        email=f"{first.lower()}-{tag}@example.com",
        username=f"{first.lower()}{tag}",
        zone_id=zone_id,
        first_name=first,
        last_name="Test",
        hashed_password="unused",
        api_key=f"key-{tag}",
        address="Somewhere",
        role=role,
        account_type=account_type,
    )
    db.add(owner)
    db.commit()
    db.refresh(owner)
    return owner


def _zone(db, owner, *, name, is_primary=False, config=None):
    db.execute(
        text(
            "INSERT INTO zones (zone_id, owner_id, creator_id, zone_type, name, h3_cells, "
            "parameters, active, is_primary, created_at, updated_at) VALUES "
            "(:zone_id, :owner_id, :owner_id, 'GEOFENCE', :name, '[]', :parameters, 1, "
            ":is_primary, :now, :now)"
        ),
        {
            "zone_id": owner.zone_id,
            "owner_id": owner.id,
            "name": name,
            "parameters": json.dumps({"contractType": "geofence", "config": config or {}}),
            "is_primary": 1 if is_primary else 0,
            "now": datetime.utcnow().isoformat(sep=" "),
        },
    )
    db.commit()


def _communities(db, *names):
    """Register one community per name, each from its own network with one zone."""
    for name in names:
        creator = _owner(db, first=f"Creator{name}", zone_id=f"NET-{name}")
        db.add(
            CommunalIdRegistry(
                reference_id=f"COMM-{name}", creator_id=creator.id, network_id=f"NET-{name}"
            )
        )
        db.commit()
        _zone(db, creator, name=f"{name} hall", is_primary=True, config={"communal_id": f"COMM-{name}"})


def _auth(owner):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(owner.id)})}"}


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _join(client, owner, name):
    return await client.post(f"/zones/communal-ids/COMM-{name}/join", headers=_auth(owner))


async def _caps(client, owner):
    res = await client.get("/zones/capabilities", headers=_auth(owner))
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.asyncio
async def test_joined_community_uses_one_slot_and_full_limit_refuses_join(db):
    _communities(db, "ONE", "TWO")
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    _zone(db, admin, name="Home", is_primary=True)
    _zone(db, admin, name="Yard")

    async with _client() as client:
        first = await _join(client, admin, "ONE")
        caps = await _caps(client, admin)
        refused = await _join(client, admin, "TWO")
        repeat = await _join(client, admin, "ONE")

    assert first.status_code == 200, first.text
    assert caps["own_zone_count"] == 2
    assert caps["joined_community_count"] == 1
    assert caps["remaining_total"] == 0
    assert caps["can_create_zone"] is False
    assert "Each community you joined counts as 1 zone" in caps["reason"]
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_code"] == "COMMUNITY_JOIN_ZONE_LIMIT"
    assert repeat.status_code == 200
    assert repeat.json()["already_joined"] is True


@pytest.mark.asyncio
async def test_joined_community_blocks_creating_a_zone_past_the_limit(db):
    _communities(db, "ONE")
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    _zone(db, admin, name="Home", is_primary=True)
    _zone(db, admin, name="Yard")

    async with _client() as client:
        assert (await _join(client, admin, "ONE")).status_code == 200
        created = await client.post(
            "/zones/",
            headers=_auth(admin),
            json={"name": "Garage", "zone_type": "geofence", "geometry": {}, "config": {}},
        )

    assert created.status_code == 409, created.text
    assert created.json()["error_code"] == "ZONE_QUOTA_MAX_TOTAL_REACHED"


@pytest.mark.asyncio
async def test_solo_individual_first_community_is_primary_then_two_slots(db):
    _communities(db, "ONE", "TWO", "THREE", "FOUR")
    solo = _owner(db, first="Solo", zone_id="NET-SOLO", account_type=AccountType.EXCLUSIVE)

    async with _client() as client:
        joins = [await _join(client, solo, name) for name in ("ONE", "TWO", "THREE")]
        caps = await _caps(client, solo)
        refused = await _join(client, solo, "FOUR")
        listed = await client.get("/zones/joined-communities", headers=_auth(solo))

    assert [res.status_code for res in joins] == [200, 200, 200]
    assert caps["joined_community_count"] == 2
    assert caps["remaining_total"] == 0
    assert refused.status_code == 409
    rows = listed.json()
    assert [(row["communal_id"], row["counts_toward_limit"], row["is_primary_slot"]) for row in rows] == [
        ("COMM-ONE", False, True),
        ("COMM-TWO", True, False),
        ("COMM-THREE", True, False),
    ]
    assert rows[0]["zone_count"] == 1
    assert rows[0]["zones"][0]["name"] == "ONE hall"
    assert rows[0]["zones"][0]["shared_via_communal"] is True


@pytest.mark.asyncio
async def test_signup_primary_community_is_not_counted_twice(db):
    _communities(db, "ONE", "TWO")
    solo = _owner(db, first="Solo", zone_id="NET-SOLO", account_type=AccountType.EXCLUSIVE)
    solo.communal_id = "COMM-ONE"
    db.commit()
    _zone(
        db,
        solo,
        name="ONE hall",
        is_primary=True,
        config={"is_communal_primary": True, "sourced_from_communal_id": "COMM-ONE"},
    )

    async with _client() as client:
        joined = await _join(client, solo, "TWO")
        caps = await _caps(client, solo)
        listed = await client.get("/zones/joined-communities", headers=_auth(solo))

    assert joined.status_code == 200, joined.text
    assert caps["joined_community_count"] == 1
    assert caps["remaining_total"] == 1
    assert [row["communal_id"] for row in listed.json()] == ["COMM-TWO"]


@pytest.mark.asyncio
async def test_own_network_community_does_not_use_a_slot(db):
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    db.add(CommunalIdRegistry(reference_id="COMM-HOME", creator_id=admin.id, network_id="NET-HOME"))
    db.commit()
    for name in ("Home", "Yard", "Shed"):
        _zone(db, admin, name=name)

    async with _client() as client:
        joined = await client.post("/zones/communal-ids/COMM-HOME/join", headers=_auth(admin))
        caps = await _caps(client, admin)

    assert joined.status_code == 200, joined.text
    assert caps["joined_community_count"] == 0
    assert caps["own_zone_count"] == 3


async def _leave(client, owner, name):
    return await client.post(f"/zones/communal-ids/COMM-{name}/leave", headers=_auth(owner))


@pytest.mark.asyncio
async def test_leaving_frees_the_slot_so_another_community_can_be_joined(db):
    _communities(db, "ONE", "TWO")
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    _zone(db, admin, name="Home", is_primary=True)
    _zone(db, admin, name="Yard")

    async with _client() as client:
        assert (await _join(client, admin, "ONE")).status_code == 200
        assert (await _join(client, admin, "TWO")).status_code == 409
        left = await _leave(client, admin, "ONE")
        caps = await _caps(client, admin)
        joined_two = await _join(client, admin, "TWO")
        listed = await client.get("/zones/joined-communities", headers=_auth(admin))

    assert left.status_code == 200, left.text
    assert left.json() == {"communal_id": "COMM-ONE", "left": True}
    assert caps["joined_community_count"] == 0
    assert caps["remaining_total"] == 1
    assert joined_two.status_code == 200, joined_two.text
    assert [row["communal_id"] for row in listed.json()] == ["COMM-TWO"]


@pytest.mark.asyncio
async def test_leaving_main_community_hands_over_to_the_next_one(db):
    _communities(db, "ONE", "TWO")
    member = _owner(db, first="Member", zone_id="NET-HOME")

    async with _client() as client:
        await _join(client, member, "ONE")
        await _join(client, member, "TWO")
        await _leave(client, member, "ONE")
        again = await _leave(client, member, "ONE")
        members_one = await client.get("/zones/communal-ids/COMM-ONE/members", headers=_auth(member))

    db.refresh(member)
    assert member.communal_id == "COMM-TWO"
    assert again.json() == {"communal_id": "COMM-ONE", "left": False}
    assert [row["id"] for row in members_one.json()] == []


@pytest.mark.asyncio
async def test_signup_primary_community_cannot_be_left(db):
    _communities(db, "ONE")
    solo = _owner(db, first="Solo", zone_id="NET-SOLO", account_type=AccountType.EXCLUSIVE)
    solo.communal_id = "COMM-ONE"
    db.commit()
    _zone(
        db,
        solo,
        name="ONE hall",
        is_primary=True,
        config={"is_communal_primary": True, "sourced_from_communal_id": "COMM-ONE"},
    )

    async with _client() as client:
        refused = await _leave(client, solo, "ONE")

    db.refresh(solo)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_code"] == "COMMUNITY_IS_PRIMARY_ZONE"
    assert solo.communal_id == "COMM-ONE"
