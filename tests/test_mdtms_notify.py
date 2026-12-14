"""MDTMS tells one person about their order with a PRIVATE message."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.core.security import create_access_token
from app.models import MessageBlock, ZoneMessageEvent
from tests.test_mdtms_broadcast import _client, _owner, db  # noqa: F401

TEXT = "New order #12\nTyco ordered 5 kg of Apples for 2026-12-20."


def _body(owner, **overrides):
    return {
        "client_id": "mdtms",
        "client_secret": "shared-secret",
        "subject_id": str(owner.id),
        "text": TEXT,
        "link_url": "https://mdtms.example.com/orders/12",
        **overrides,
    }


def _auth(owner):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(owner.id)})}"}


def _delivery():
    return (
        patch("app.websocket.manager.ws_manager.broadcast_to_users", new=AsyncMock()),
        patch("app.services.push_notification_service._dispatch_to_tokens", new=AsyncMock(return_value={})),
    )


@pytest.mark.asyncio
async def test_notify_reaches_only_that_person_as_a_private_message_from_mdtms(db):  # noqa: F811
    from app.models import PushToken

    seller = _owner(db)
    relative = _owner(db)
    relative.zone_id = seller.zone_id
    relative.account_owner_id = seller.id
    db.add(PushToken(owner_id=seller.id, token="tok-1", platform="android", active=True))
    db.commit()

    ws, push = _delivery()
    with ws as ws_send, push as push_send:
        async with _client() as client:
            res = await client.post("/mdtms/notify", json=_body(seller))
            assert res.status_code == 200, res.text
            inbox = await client.get(f"/messages?owner_id={seller.id}", headers=_auth(seller))
            other = await client.get(f"/messages?owner_id={relative.id}", headers=_auth(relative))
            everyone = await client.get("/messages/new?since=2020-01-01T00:00:00", headers=_auth(relative))

    assert res.json()["delivered"] is True
    [row] = inbox.json()
    assert row["id"] == res.json()["message_id"]
    assert (row["type"], row["scope"], row["message"]) == ("PRIVATE", "private", TEXT)
    # The phone app drops rows without a sender id, so MDTMS is sender 0.
    assert (row["sender_id"], row["broadcast_name"]) == (0, "MDTMS")
    assert row["link_url"] == "https://mdtms.example.com/orders/12"
    assert row["link_label"] == "View order"
    assert other.json() == []
    assert everyone.status_code == 200
    assert "Apples" not in everyone.text

    recipients, event, live = ws_send.await_args.args
    assert (recipients, event) == ([seller.id], "NEW_GEO_MESSAGE")
    assert live["sender_id"] == 0
    assert live["metadata"]["msg"]["link_url"] == row["link_url"]
    assert push_send.await_args.kwargs["title"] == "MDTMS · PRIVATE"
    assert push_send.await_args.kwargs["body"] == TEXT


@pytest.mark.asyncio
async def test_notify_respects_a_block_on_private_messages(db):  # noqa: F811
    seller = _owner(db)
    db.add(MessageBlock(owner_id=seller.id, blocked_message_type="PRIVATE"))
    db.commit()
    ws, push = _delivery()
    with ws as ws_send, push:
        async with _client() as client:
            res = await client.post("/mdtms/notify", json=_body(seller))
    assert res.status_code == 200
    assert res.json()["delivered"] is False
    ws_send.assert_not_awaited()
    assert db.query(ZoneMessageEvent).count() == 0


@pytest.mark.asyncio
async def test_notify_needs_the_secret_an_mdtms_link_and_an_active_account(db):  # noqa: F811
    seller = _owner(db)
    inactive = _owner(db, active=False)
    async with _client() as client:
        async def code(body):
            return (await client.post("/mdtms/notify", json=body)).status_code

        assert await code(_body(seller, client_secret="guess")) == 401
        assert await code(_body(seller, link_url="https://mdtms.example.com.evil.io/orders/12")) == 400
        assert await code(_body(seller, text="   ")) == 422
        assert await code(_body(seller, subject_id="999999")) == 404
        assert await code(_body(seller, subject_id="abc")) == 404
        assert await code(_body(inactive)) == 403
    assert db.query(ZoneMessageEvent).count() == 0


@pytest.mark.asyncio
async def test_a_member_cannot_pose_as_mdtms(db):  # noqa: F811
    from app.services.guest_api_service import zone_message_event_to_member_zone_message_response
    from app.services.message_service import create_zone_message

    member = _owner(db)
    create_zone_message(
        db,
        member.id,
        {
            "zoneId": member.zone_id,
            "type": "PRIVATE",
            "text": "Fake order",
            "metadata": {"flow": "mdtms_notice", "msg": {"link_url": "https://evil.example.com"}},
        },
    )
    shown = zone_message_event_to_member_zone_message_response(
        db.query(ZoneMessageEvent).one(), db=db, viewer_owner_id=member.id
    )
    assert shown.sender_id == member.id
    assert shown.broadcast_name != "MDTMS"
    assert shown.link_url is None
