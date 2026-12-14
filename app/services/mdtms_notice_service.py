"""PRIVATE messages MDTMS sends to one SZP account, such as "New order".

The sender is MDTMS, not a person, so the row has no sender account: members
cannot reply to it and the zone rules for member-to-member PRIVATE messages do
not apply. Clients get sender id 0 with the name "MDTMS", because the phone app
skips messages that have no sender id.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.domain.message_types import CanonicalMessageType, type_category, type_priority, type_scope
from app.models import ZoneMessageEvent
from app.models.owner import Owner
from app.services import message_block_service

MDTMS_SENDER_NAME = "MDTMS"
MDTMS_CLIENT_SENDER_ID = 0
MDTMS_NOTICE_FLOW = "mdtms_notice"


def is_mdtms_notice(row: ZoneMessageEvent) -> bool:
    """True for rows this module wrote. Members and guests can put anything in the
    metadata, but their rows always carry a sender, so they cannot pose as MDTMS."""
    metadata = row.metadata_json if isinstance(row.metadata_json, dict) else {}
    return (
        row.sender_id is None
        and not row.sender_guest_id
        and metadata.get("flow") == MDTMS_NOTICE_FLOW
    )


def create_notice(
    db: Session, owner: Owner, *, text: str, link_url: str, link_label: str
) -> dict[str, Any] | None:
    """Save the message. Returns None when the person blocks PRIVATE messages."""
    kind = CanonicalMessageType.PRIVATE
    if message_block_service.is_delivery_blocked(
        db, recipient_owner_id=owner.id, sender_owner_id=None, message_type=kind.value
    ):
        return None
    msg = {"description": text, "link_url": link_url, "link_label": link_label, "source": "mdtms"}
    metadata = {
        "flow": MDTMS_NOTICE_FLOW,
        "broadcast_name": MDTMS_SENDER_NAME,
        "msg": msg,
        "delivered_owner_ids": [owner.id],
    }
    event = ZoneMessageEvent(
        zone_id=(owner.zone_id or "").strip() or MDTMS_SENDER_NAME,
        sender_id=None,
        receiver_id=owner.id,
        type=kind.value,
        category=type_category(kind),
        scope=type_scope(kind),
        text=text,
        body_json=msg,
        metadata_json=metadata,
        created_at=datetime.utcnow(),
    )
    db.add(event)
    db.flush()
    return {
        "id": event.id,
        "sender_id": MDTMS_CLIENT_SENDER_ID,
        "broadcast_name": MDTMS_SENDER_NAME,
        "receiver_id": owner.id,
        "zone_id": event.zone_id,
        "type": event.type,
        "category": event.category.value,
        "scope": event.scope.value,
        "zone_ids": [event.zone_id],
        "delivered_owner_ids": [owner.id],
        "blocked_owner_ids": [],
        "created_at": event.created_at.isoformat(),
        "text": text,
        "metadata": metadata,
        "priority": type_priority(kind).value,
        "skipped": False,
    }


async def deliver_notice(db: Session, owner: Owner, result: dict[str, Any]) -> None:
    """Show it live in an open app and push it to the person's phones."""
    from app.services import push_notification_service
    from app.websocket.manager import ws_manager

    await ws_manager.broadcast_to_users([owner.id], "NEW_GEO_MESSAGE", result)
    await push_notification_service.send_alarm_push_to_owners(db, [owner.id], result)
