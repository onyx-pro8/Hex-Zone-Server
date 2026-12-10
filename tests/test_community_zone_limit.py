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
    assert caps["primary_slots_used"] == 2
    assert caps["can_join_community"] is False
    assert "Each community you joined counts as 1 primary zone (1 joined)." in caps["reason"]
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_code"] == "COMMUNITY_JOIN_PRIMARY_LIMIT"
    # With the total full too, a secondary zone would still use the slot.
    assert refused.json()["message"].endswith(
        "To join COMM-TWO, leave a community or delete one of your primary zones."
    )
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
async def test_joined_community_takes_a_primary_slot(db):
    _communities(db, "ONE", "TWO")
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    _zone(db, admin, name="Home", is_primary=True)

    async with _client() as client:
        assert (await _join(client, admin, "ONE")).status_code == 200
        caps = await _caps(client, admin)
        refused = await _join(client, admin, "TWO")
        primary = await client.post(
            "/zones/",
            headers=_auth(admin),
            json={
                "name": "Garage",
                "zone_type": "geofence",
                "geometry": {},
                "config": {},
                "is_primary": True,
            },
        )

    assert caps["admin_primary_count"] == 1
    assert caps["primary_slots_used"] == 2
    assert caps["remaining_total"] == 1
    assert caps["can_create_primary"] is False
    assert caps["next_zone_is_primary"] is False
    assert caps["can_create_secondary"] is True
    assert caps["can_join_community"] is False
    assert refused.status_code == 409, refused.text
    body = refused.json()
    assert body["error_code"] == "COMMUNITY_JOIN_PRIMARY_LIMIT"
    assert "2 of 2 primary zones are in use" in body["message"]
    assert body["message"].endswith(
        "To join COMM-TWO, leave a community or change one of your primary zones to secondary."
    )
    assert primary.status_code == 409, primary.text
    assert primary.json()["error_code"] == "ZONE_PRIMARY_QUOTA_REACHED"
    assert "Each community you joined counts as 1 primary zone (1 joined)." in primary.json()["message"]


@pytest.mark.asyncio
async def test_two_primary_zones_leave_no_slot_for_a_community(db):
    _communities(db, "ONE")
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    _zone(db, admin, name="Home", is_primary=True)
    _zone(db, admin, name="Park", is_primary=True)

    async with _client() as client:
        caps = await _caps(client, admin)
        refused = await _join(client, admin, "ONE")

    assert caps["remaining_total"] == 1
    assert caps["can_join_community"] is False
    assert refused.status_code == 409, refused.text
    body = refused.json()
    assert body["error_code"] == "COMMUNITY_JOIN_PRIMARY_LIMIT"
    assert body["message"].endswith(
        "To join COMM-ONE, change one of your primary zones to secondary."
    )


@pytest.mark.asyncio
async def test_joined_community_blocks_making_a_zone_primary(db):
    from fastapi import HTTPException

    from app.services.zone_policy import apply_zone_tier_on_update

    _communities(db, "ONE")
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    _zone(db, admin, name="Home", is_primary=True)
    _zone(db, admin, name="Yard")

    async with _client() as client:
        assert (await _join(client, admin, "ONE")).status_code == 200

    yard = (
        db.query(Zone)
        .options(defer(Zone.geo_fence_polygon))
        .filter(Zone.name == "Yard")
        .one()
    )
    with pytest.raises(HTTPException) as refused:
        apply_zone_tier_on_update(db, admin, yard, requested_is_primary=True)

    assert refused.value.status_code == 409
    assert refused.value.detail["error_code"] == "ZONE_PRIMARY_QUOTA_REACHED"
    assert yard.is_primary is False


@pytest.mark.asyncio
async def test_member_community_counts_with_the_network_primary_zones(db):
    _communities(db, "ONE", "TWO")
    admin = _owner(db, first="Admin", zone_id="NET-HOME")
    _zone(db, admin, name="Home", is_primary=True)
    member = _owner(db, first="Member", zone_id="NET-HOME", role=OwnerRole.USER)
    member.account_owner_id = admin.id
    db.commit()

    async with _client() as client:
        admin_joined = await _join(client, admin, "TWO")
        joined = await _join(client, member, "ONE")
        caps = await _caps(client, member)
        refused = await _join(client, member, "TWO")

    assert admin_joined.status_code == 200, admin_joined.text
    assert joined.status_code == 200, joined.text
    # 3 minus the network's 1 primary zone: the administrator's own joined
    # community is not shared with members, so it does not shrink their slots.
    assert caps["max_total"] == 2
    assert caps["primary_slots_used"] == 2
    assert caps["can_create_secondary"] is True
    assert caps["can_join_community"] is False
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_code"] == "COMMUNITY_JOIN_PRIMARY_LIMIT"


@pytest.mark.asyncio
async def test_solo_individual_holds_one_community_as_their_primary(db):
    _communities(db, "ONE", "TWO")
    solo = _owner(db, first="Solo", zone_id="NET-SOLO", account_type=AccountType.EXCLUSIVE)

    async with _client() as client:
        joined = await _join(client, solo, "ONE")
        caps = await _caps(client, solo)
        refused = await _join(client, solo, "TWO")
        listed = await client.get("/zones/joined-communities", headers=_auth(solo))

    assert joined.status_code == 200, joined.text
    assert caps["joined_community_count"] == 0
    assert caps["primary_slots_used"] == 1
    assert caps["max_primary"] == 1
    # The community is their primary, so both secondary zones stay free.
    assert caps["remaining_total"] == 2
    assert caps["can_join_community"] is False
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_code"] == "COMMUNITY_JOIN_PRIMARY_LIMIT"
    assert refused.json()["message"].endswith("To join COMM-TWO, leave a community.")
    rows = listed.json()
    assert [(row["communal_id"], row["counts_toward_limit"], row["is_primary_slot"]) for row in rows] == [
        ("COMM-ONE", False, True),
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
        caps = await _caps(client, solo)
        refused = await _join(client, solo, "TWO")
        listed = await client.get("/zones/joined-communities", headers=_auth(solo))

    # The sign-up community is their one primary zone, counted once.
    assert caps["primary_slots_used"] == 1
    assert caps["joined_community_count"] == 0
    assert caps["remaining_total"] == 2
    assert caps["can_join_community"] is False
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_code"] == "COMMUNITY_JOIN_PRIMARY_LIMIT"
    # It cannot be left, so the message does not suggest leaving.
    assert "To join" not in refused.json()["message"]
    assert listed.json() == []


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
