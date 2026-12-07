"""Business logic for guest pass pre-registration lifecycle."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.domain.event_id import canonical_event_id, event_id_lowercase_sql_in_values

from app.domain.message_types import CanonicalMessageType, type_category, type_scope
from app.domain.permission_visibility import PERMISSION_VISIBILITY_DIRECT
from app.models import GuestAccessSession, ZoneMessageEvent
from app.models.guest_access_qr_token import GuestAccessQrToken
from app.models.guest_pass import GuestPass, GuestPassStatus
from app.models.owner import Owner, OwnerRole
from app.services import guest_access_qr, guest_access_qr_token_service
from app.services.guest_access_service import pick_co_owner_for_direct_permission, zone_exists

logger = logging.getLogger(__name__)


def _owner_display_name(owner: Owner) -> str:
    parts = [owner.first_name or "", owner.last_name or ""]
    full = " ".join(p for p in parts if p).strip()
    return full or f"Owner #{owner.id}"


def _is_zone_member(owner: Owner, zone_id: str) -> bool:
    return owner.zone_id == zone_id and owner.active


def _is_zone_admin(owner: Owner, zone_id: str) -> bool:
    return _is_zone_member(owner, zone_id) and owner.role == OwnerRole.ADMINISTRATOR


def _pass_qr_urls(token_row: GuestAccessQrToken | None) -> tuple[str | None, str | None]:
    """Public pass QR URLs intentionally omit eid (event id stays on the token row)."""
    if token_row is None or not (token_row.token or "").strip():
        return None, None
    path = guest_access_qr.guest_access_path_with_guest_token(
        token_row.token,
        zone_id=token_row.zone_id,
        event_id=None,
    )
    url = guest_access_qr.guest_access_absolute_url_with_guest_token(
        token_row.token,
        zone_id=token_row.zone_id,
        event_id=None,
    )
    return path, url


def _mint_pass_qr_token(
    db: Session,
    *,
    owner: Owner,
    pass_row: GuestPass,
) -> GuestAccessQrToken | None:
    created = guest_access_qr_token_service.create_pass_bound_guest_qr_token(
        db,
        owner,
        zone_id=pass_row.zone_id,
        event_id=pass_row.event_id,
        expires_at=pass_row.expires_at,
        label=f"Pass {pass_row.event_id}",
        max_uses=1,
    )
    if created.get("error"):
        logger.warning(
            "guest_pass_qr_mint_failed pass_id=%s error=%s",
            pass_row.id,
            created.get("error"),
        )
        return None
    token_row = created["row"]
    pass_row.qr_token_id = token_row.id
    db.flush()
    return token_row


def _revoke_linked_pass_qr(
    db: Session,
    *,
    pass_row: GuestPass,
    actor_owner_id: int | None,
    reason: str,
) -> None:
    token_id = getattr(pass_row, "qr_token_id", None)
    if not token_id:
        return
    token_row = db.get(GuestAccessQrToken, token_id)
    guest_access_qr_token_service.revoke_guest_qr_token_row(
        db,
        token_row,
        actor_owner_id=actor_owner_id,
        reason=reason,
    )


def create_guest_pass(
    db: Session,
    *,
    owner: Owner,
    zone_id: str,
    event_id: str,
    guest_name: str | None,
    notes: str | None,
    expires_at: datetime,
) -> dict:
    zid = zone_id.strip()
    eid = event_id.strip()

    if not _is_zone_member(owner, zid):
        return {"error": "FORBIDDEN", "message": "You are not a member of this zone.", "http_status": 403}

    if not zone_exists(db, zid):
        return {"error": "INVALID_ZONE", "message": "Unknown or inactive zone.", "http_status": 404}

    now = datetime.utcnow()
    exp = expires_at.replace(tzinfo=None) if expires_at.tzinfo else expires_at
    if exp <= now:
        return {"error": "INVALID_EXPIRY", "message": "expires_at must be in the future.", "http_status": 422}

    c_new = canonical_event_id(eid)
    if c_new:
        dup = (
            db.query(GuestPass.id)
            .filter(
                GuestPass.zone_id == zid,
                func.lower(GuestPass.event_id).in_(event_id_lowercase_sql_in_values(c_new)),
            )
            .first()
        )
        if dup:
            return {"error": "DUPLICATE_EVENT_ID", "message": f"event_id '{eid}' already exists for this zone.", "http_status": 409}

    row = GuestPass(
        zone_id=zid,
        event_id=eid,
        requested_by=owner.id,
        guest_name=(guest_name or "").strip() or None,
        notes=(notes or "").strip() or None,
        status=GuestPassStatus.ACCEPTED,
        expires_at=exp,
    )
    db.add(row)
    db.flush()

    token_row = _mint_pass_qr_token(db, owner=owner, pass_row=row)

    logger.info(
        "guest_pass_created id=%s zone_id=%s event_id=%s qr_token_id=%s by=%d",
        row.id,
        zid,
        eid,
        getattr(token_row, "id", None),
        owner.id,
    )

    _record_guest_pass_permission_zone_event(db, guest_pass=row, code="GUEST_PASS_CREATED")

    is_admin = _is_zone_admin(owner, zid)
    path, url = _pass_qr_urls(token_row) if is_admin else (None, None)

    return {
        "ok": True,
        "row": row,
        "requester_name": _owner_display_name(owner),
        "is_admin": is_admin,
        "has_qr": bool(token_row),
        "path_with_query": path if is_admin else None,
        "url": url if is_admin else None,
    }


def list_guest_passes(
    db: Session,
    *,
    owner: Owner,
    zone_id: str,
    status_filter: str | None = None,
) -> dict:
    zid = zone_id.strip()

    if not _is_zone_member(owner, zid):
        return {"error": "FORBIDDEN", "message": "You are not a member of this zone.", "http_status": 403}

    is_admin = _is_zone_admin(owner, zid)
    q = db.query(GuestPass).filter(GuestPass.zone_id == zid)
    # Members only see Event IDs they created; admins see the whole network.
    if not is_admin:
        q = q.filter(GuestPass.requested_by == owner.id)

    if status_filter and status_filter.upper() != "ALL":
        sf = status_filter.upper()
        if sf in ("PENDING", "ACCEPTED", "REJECTED", "REVOKED"):
            q = q.filter(GuestPass.status == sf)

    rows = q.order_by(GuestPass.created_at.desc()).all()

    owner_ids = {r.requested_by for r in rows}
    owners_map: dict[int, str] = {}
    if owner_ids:
        for o in db.query(Owner).filter(Owner.id.in_(owner_ids)).all():
            owners_map[o.id] = _owner_display_name(o)

    now = datetime.utcnow()
    items = []
    for r in rows:
        item = {
            "id": r.id,
            "zone_id": r.zone_id,
            "event_id": r.event_id,
            "guest_name": r.guest_name,
            "notes": r.notes,
            "status": r.status.value if isinstance(r.status, GuestPassStatus) else r.status,
            "requested_by": r.requested_by,
            "requested_by_name": owners_map.get(r.requested_by, f"Owner #{r.requested_by}"),
            "reviewed_by": r.reviewed_by,
            "used_by_guest_id": r.used_by_guest_id,
            "expires_at": r.expires_at,
            "created_at": r.created_at,
            "updated_at": r.updated_at,
            "is_expired": now > r.expires_at if r.expires_at else False,
            # QR metadata is admin-only; members never receive has_qr/url fields.
            "has_qr": bool(getattr(r, "qr_token_id", None)) if is_admin else False,
        }
        items.append(item)

    return {"ok": True, "items": items, "is_admin": is_admin}


def get_guest_pass_qr_link(
    db: Session,
    *,
    owner: Owner,
    pass_id: str,
) -> dict:
    """Network admin only: resolve (or lazily mint) the pass QR without embedding eid."""
    row = db.query(GuestPass).filter(GuestPass.id == pass_id).first()
    if not row:
        return {"error": "NOT_FOUND", "message": "Guest pass not found.", "http_status": 404}

    if not _is_zone_admin(owner, row.zone_id):
        return {
            "error": "FORBIDDEN",
            "message": "Only the network administrator can view guest pass QR codes.",
            "http_status": 403,
        }

    # A pass admits one guest. Once it is used, ended or expired there is no QR to
    # share, so say why instead of handing out a code that guests cannot use.
    status_value = str(getattr(row.status, "value", row.status) or "").upper()
    if status_value in (GuestPassStatus.REVOKED.value, GuestPassStatus.REJECTED.value):
        return {
            "error": "PASS_INACTIVE",
            "message": f"This guest pass was {status_value.lower()}, so it has no QR code.",
            "http_status": 409,
        }
    if row.used_by_guest_id:
        return {
            "error": "PASS_USED",
            "message": "This guest pass has already been used. Create a new guest pass for the next visit.",
            "http_status": 409,
        }
    if row.expires_at is not None and datetime.utcnow() > row.expires_at:
        return {
            "error": "PASS_EXPIRED",
            "message": "This guest pass has expired. Create a new guest pass for the next visit.",
            "http_status": 409,
        }

    token_row: GuestAccessQrToken | None = None
    token_id = getattr(row, "qr_token_id", None)
    if token_id:
        token_row = db.get(GuestAccessQrToken, token_id)

    # The pass is still valid, so replace a QR that guests can no longer use (for
    # example one used up by a check-in that did not consume the pass).
    if token_row is not None and (token_row.is_expired() or token_row.is_depleted()):
        _revoke_linked_pass_qr(
            db,
            pass_row=row,
            actor_owner_id=int(owner.id),
            reason="pass_qr_replaced",
        )
        token_row = None

    if token_row is None or token_row.revoked_at is not None:
        token_row = _mint_pass_qr_token(db, owner=owner, pass_row=row)
        if token_row is None:
            return {
                "error": "QR_MINT_FAILED",
                "message": "Could not create a QR code for this guest pass.",
                "http_status": 500,
            }

    path, url = _pass_qr_urls(token_row)
    if not path:
        return {
            "error": "QR_UNAVAILABLE",
            "message": "Could not build the guest pass QR link.",
            "http_status": 500,
        }

    return {
        "ok": True,
        "id": row.id,
        "zone_id": row.zone_id,
        "event_id": row.event_id,
        "path_with_query": path,
        "url": url,
        "token_suffix": token_row.token[-6:] if len(token_row.token) >= 6 else token_row.token,
    }


def accept_guest_pass(db: Session, *, owner: Owner, pass_id: str) -> dict:
    row = db.query(GuestPass).filter(GuestPass.id == pass_id).first()
    if not row:
        return {"error": "NOT_FOUND", "message": "Guest pass not found.", "http_status": 404}

    if not _is_zone_admin(owner, row.zone_id):
        return {"error": "FORBIDDEN", "message": "Administrator role is required for this zone.", "http_status": 403}

    now = datetime.utcnow()
    if row.expires_at and now >= row.expires_at:
        return {"error": "EXPIRED", "message": "Guest pass has expired.", "http_status": 400}

    status_val = row.status.value if isinstance(row.status, GuestPassStatus) else row.status
    if status_val != GuestPassStatus.PENDING.value:
        return {"error": "INVALID_STATE", "message": f"Guest pass is already {status_val}.", "http_status": 409}

    row.status = GuestPassStatus.ACCEPTED
    row.reviewed_by = owner.id
    row.updated_at = now
    db.flush()

    logger.info("guest_pass_accepted id=%s by=%d", pass_id, owner.id)
    _record_guest_pass_permission_zone_event(db, guest_pass=row, code="GUEST_PASS_ACCEPTED")
    return {"ok": True, "row": row}


def reject_guest_pass(db: Session, *, owner: Owner, pass_id: str) -> dict:
    row = db.query(GuestPass).filter(GuestPass.id == pass_id).first()
    if not row:
        return {"error": "NOT_FOUND", "message": "Guest pass not found.", "http_status": 404}

    if not _is_zone_admin(owner, row.zone_id):
        return {"error": "FORBIDDEN", "message": "Administrator role is required for this zone.", "http_status": 403}

    now = datetime.utcnow()
    if row.expires_at and now >= row.expires_at:
        return {"error": "EXPIRED", "message": "Guest pass has expired.", "http_status": 400}

    status_val = row.status.value if isinstance(row.status, GuestPassStatus) else row.status
    if status_val != GuestPassStatus.PENDING.value:
        return {"error": "INVALID_STATE", "message": f"Guest pass is already {status_val}.", "http_status": 409}

    row.status = GuestPassStatus.REJECTED
    row.reviewed_by = owner.id
    row.updated_at = now
    db.flush()

    logger.info("guest_pass_rejected id=%s by=%d", pass_id, owner.id)
    _record_guest_pass_permission_zone_event(db, guest_pass=row, code="GUEST_PASS_REJECTED")
    return {"ok": True, "row": row}


def revoke_guest_pass(db: Session, *, owner: Owner, pass_id: str) -> dict:
    row = db.query(GuestPass).filter(GuestPass.id == pass_id).first()
    if not row:
        return {"error": "NOT_FOUND", "message": "Guest pass not found.", "http_status": 404}

    if not _is_zone_admin(owner, row.zone_id):
        return {"error": "FORBIDDEN", "message": "Administrator role is required for this zone.", "http_status": 403}

    status_val = row.status.value if isinstance(row.status, GuestPassStatus) else row.status
    if status_val != GuestPassStatus.ACCEPTED.value:
        return {"error": "INVALID_STATE", "message": "Only ACCEPTED guest passes can be revoked.", "http_status": 409}

    now = datetime.utcnow()
    if row.expires_at and now >= row.expires_at:
        return {"error": "EXPIRED", "message": "Guest pass has expired.", "http_status": 400}

    row.status = GuestPassStatus.REVOKED
    row.updated_at = now
    db.flush()

    _revoke_linked_pass_qr(
        db,
        pass_row=row,
        actor_owner_id=owner.id,
        reason="guest_pass_revoked",
    )

    gid = (row.used_by_guest_id or "").strip()
    if gid:
        sess = (
            db.query(GuestAccessSession)
            .filter(GuestAccessSession.guest_id == gid, GuestAccessSession.zone_id == row.zone_id)
            .first()
        )
        if sess is not None:
            sess.access_revoked_at = now
            db.flush()

    logger.info("guest_pass_revoked id=%s by=%d", pass_id, owner.id)
    _record_guest_pass_permission_zone_event(
        db, guest_pass=row, code="GUEST_PASS_REVOKED", acting_owner_id=owner.id,
    )
    return {"ok": True, "row": row}


def _can_delete_guest_pass(owner: Owner, row: GuestPass) -> bool:
    if _is_zone_admin(owner, row.zone_id):
        return True
    return _is_zone_member(owner, row.zone_id) and row.requested_by == owner.id


def delete_guest_pass(db: Session, *, owner: Owner, pass_id: str) -> dict:
    """Permanently remove an expired guest pass (frees the zone event_id)."""
    row = db.query(GuestPass).filter(GuestPass.id == pass_id).first()
    if not row:
        return {"error": "NOT_FOUND", "message": "Guest pass not found.", "http_status": 404}

    if not _can_delete_guest_pass(owner, row):
        return {
            "error": "FORBIDDEN",
            "message": "Administrator role or ownership of this pass is required.",
            "http_status": 403,
        }

    now = datetime.utcnow()
    if not row.expires_at or now < row.expires_at:
        return {
            "error": "NOT_EXPIRED",
            "message": "Only expired guest passes can be deleted. Revoke an active pass instead.",
            "http_status": 409,
        }

    pass_id_out = row.id
    zone_id_out = row.zone_id
    event_id_out = row.event_id
    _revoke_linked_pass_qr(
        db,
        pass_row=row,
        actor_owner_id=owner.id,
        reason="guest_pass_deleted",
    )
    db.delete(row)
    db.flush()
    logger.info(
        "guest_pass_deleted id=%s zone_id=%s event_id=%s by=%d",
        pass_id_out,
        zone_id_out,
        event_id_out,
        owner.id,
    )
    return {
        "ok": True,
        "id": pass_id_out,
        "zone_id": zone_id_out,
        "event_id": event_id_out,
    }


def delete_expired_guest_passes(db: Session, *, owner: Owner, zone_id: str) -> dict:
    """Delete all expired guest passes in a zone the caller may manage."""
    zid = zone_id.strip()
    if not _is_zone_member(owner, zid):
        return {"error": "FORBIDDEN", "message": "You are not a member of this zone.", "http_status": 403}

    now = datetime.utcnow()
    q = db.query(GuestPass).filter(GuestPass.zone_id == zid, GuestPass.expires_at <= now)
    if not _is_zone_admin(owner, zid):
        q = q.filter(GuestPass.requested_by == owner.id)

    rows = q.all()
    deleted_ids = [r.id for r in rows]
    for row in rows:
        _revoke_linked_pass_qr(
            db,
            pass_row=row,
            actor_owner_id=owner.id,
            reason="guest_pass_expired_cleared",
        )
        db.delete(row)
    if rows:
        db.flush()
    logger.info(
        "guest_passes_expired_cleared zone_id=%s count=%d by=%d",
        zid,
        len(deleted_ids),
        owner.id,
    )
    return {"ok": True, "deleted_ids": deleted_ids, "deleted_count": len(deleted_ids)}


def find_accepted_guest_pass_for_event(
    db: Session,
    *,
    zone_id: str,
    event_id: str,
) -> GuestPass | None:
    """Look up a valid accepted guest pass for event_id (canonical match; see **app.domain.event_id**)."""
    now = datetime.utcnow()
    canon = canonical_event_id(event_id)
    if not canon:
        return None
    variants = event_id_lowercase_sql_in_values(canon)
    return (
        db.query(GuestPass)
        .filter(
            GuestPass.zone_id == zone_id,
            func.lower(GuestPass.event_id).in_(variants),
            GuestPass.status == GuestPassStatus.ACCEPTED,
            GuestPass.expires_at > now,
            GuestPass.used_by_guest_id.is_(None),
        )
        .first()
    )


def guest_pass_permission_direct_recipient_ids(
    db: Session,
    *,
    guest_pass: GuestPass,
    code: str,
    acting_owner_id: int | None = None,
) -> list[int]:
    """**`owners.id`** list for **`PERMISSION_MESSAGE`** WebSocket (aligned with merged-inbox direct pairing)."""

    zid = guest_pass.zone_id
    if code == "GUEST_PASS_CREATED":
        s, r = guest_pass.requested_by, pick_co_owner_for_direct_permission(db, zid, guest_pass.requested_by)
    elif code in ("GUEST_PASS_ACCEPTED", "GUEST_PASS_REJECTED"):
        s, r = guest_pass.reviewed_by, guest_pass.requested_by
    elif code == "GUEST_PASS_REVOKED":
        s = acting_owner_id or guest_pass.reviewed_by or guest_pass.requested_by
        r = guest_pass.requested_by
    else:
        s = guest_pass.reviewed_by or guest_pass.requested_by
        r = pick_co_owner_for_direct_permission(db, zid, s)
    out = {x for x in (s, r) if x is not None}
    return sorted(out)


def consume_guest_pass(db: Session, guest_pass: GuestPass, guest_id: str) -> None:
    """Mark a guest pass as consumed by setting used_by_guest_id."""
    guest_pass.used_by_guest_id = guest_id
    guest_pass.updated_at = datetime.utcnow()
    db.flush()
    logger.info("guest_pass_consumed id=%s guest_id=%s", guest_pass.id, guest_id)


def build_guest_pass_ws_payload(
    db: Session,
    *,
    guest_pass: GuestPass,
    code: str,
    zone_id: str,
    acting_owner_id: int | None = None,
) -> dict:
    """Build a PERMISSION_MESSAGE WebSocket payload for guest pass lifecycle events."""
    requester = db.query(Owner).filter(Owner.id == guest_pass.requested_by).first()
    requester_name = _owner_display_name(requester) if requester else f"Owner #{guest_pass.requested_by}"
    guest_name_raw = (guest_pass.guest_name or "").strip()
    event_id = guest_pass.event_id
    status_val = guest_pass.status.value if isinstance(guest_pass.status, GuestPassStatus) else guest_pass.status

    expires_label = ""
    if guest_pass.expires_at:
        expires_label = guest_pass.expires_at.strftime("%b %d, %Y %H:%M UTC")

    for_guest = f" for {guest_name_raw}" if guest_name_raw else ""

    if code == "GUEST_PASS_CREATED":
        decision = "EXPECTED_GUEST"
        schedule_match = True
        sender_text = f"Guest pass {event_id} is active. Share this Event ID with your guest."
        member_text = (
            f"{requester_name} created a guest pass (Event ID: {event_id}){for_guest}. "
            f"Guests with this Event ID will be auto-approved until {expires_label}."
        )
    elif code == "GUEST_PASS_ACCEPTED":
        decision = "EXPECTED_GUEST"
        schedule_match = True
        sender_text = f"Guest pass {event_id} has been approved."
        member_text = (
            f"Admin approved guest pass (Event ID: {event_id}){for_guest}. "
            f"Guests with this Event ID will be auto-approved until {expires_label}."
        )
    elif code == "GUEST_PASS_REJECTED":
        decision = "NOT_EXPECTED_GUEST"
        schedule_match = False
        sender_text = f"Guest pass {event_id} has been rejected."
        member_text = f"Admin rejected guest pass (Event ID: {event_id}){for_guest}."
    elif code == "GUEST_PASS_REVOKED":
        decision = "NOT_EXPECTED_GUEST"
        schedule_match = False
        sender_text = f"Guest pass {event_id} has been revoked."
        member_text = (
            f"Admin revoked guest pass (Event ID: {event_id}){for_guest}. "
            f"This Event ID will no longer auto-approve guests."
        )
    else:
        decision = "NOT_EXPECTED_GUEST"
        schedule_match = False
        sender_text = f"Guest pass ({event_id}) status changed."
        member_text = f"Guest pass {event_id} status changed."

    member_ids = guest_pass_permission_direct_recipient_ids(
        db, guest_pass=guest_pass, code=code, acting_owner_id=acting_owner_id,
    )

    return {
        "type": "PERMISSION_MESSAGE",
        "data": {
            "decision": decision,
            "schedule_match": schedule_match,
            "sender_message": {"code": code, "text": sender_text},
            "member_message": {"code": code, "text": member_text},
            "delivered_owner_ids": member_ids,
            "guest_pass": {
                "id": guest_pass.id,
                "event_id": event_id,
                "guest_name": guest_pass.guest_name,
                "status": status_val,
                "requested_by": guest_pass.requested_by,
                "requested_by_name": requester_name,
                "expires_at": guest_pass.expires_at.isoformat() + "Z" if guest_pass.expires_at else None,
            },
        },
    }


def _record_guest_pass_permission_zone_event(
    db: Session,
    *,
    guest_pass: GuestPass,
    code: str,
    acting_owner_id: int | None = None,
) -> None:
    """Persist a PERMISSION zone row so guest pass lifecycle appears in merged message feeds."""
    payload = build_guest_pass_ws_payload(
        db,
        guest_pass=guest_pass,
        code=code,
        zone_id=guest_pass.zone_id,
        acting_owner_id=acting_owner_id,
    )
    member_text = payload["data"]["member_message"]["text"]
    status_val = guest_pass.status.value if isinstance(guest_pass.status, GuestPassStatus) else guest_pass.status

    if code == "GUEST_PASS_CREATED":
        sender_id = guest_pass.requested_by
    elif code in ("GUEST_PASS_ACCEPTED", "GUEST_PASS_REJECTED"):
        sender_id = guest_pass.reviewed_by
    elif code == "GUEST_PASS_REVOKED":
        sender_id = acting_owner_id or guest_pass.reviewed_by or guest_pass.requested_by
    else:
        sender_id = guest_pass.reviewed_by or guest_pass.requested_by

    direct_ids = guest_pass_permission_direct_recipient_ids(
        db, guest_pass=guest_pass, code=code, acting_owner_id=acting_owner_id,
    )
    receiver_id = next((oid for oid in direct_ids if oid != sender_id), sender_id)

    body: dict = {
        "guest_pass_id": guest_pass.id,
        "event_id": guest_pass.event_id,
        "code": code,
        "status": status_val,
        "requested_by": guest_pass.requested_by,
        "guest_name": guest_pass.guest_name,
        "zone_id": guest_pass.zone_id,
        "expires_at": guest_pass.expires_at.isoformat() + "Z" if guest_pass.expires_at else None,
    }
    if guest_pass.reviewed_by is not None:
        body["reviewed_by"] = guest_pass.reviewed_by
    if code == "GUEST_PASS_REVOKED" and acting_owner_id is not None:
        body["revoked_by"] = acting_owner_id

    perm = ZoneMessageEvent(
        zone_id=guest_pass.zone_id,
        sender_id=sender_id,
        receiver_id=receiver_id,
        guest_access_session_id=None,
        type=CanonicalMessageType.PERMISSION.value,
        category=type_category(CanonicalMessageType.PERMISSION),
        scope=type_scope(CanonicalMessageType.PERMISSION),
        text=member_text,
        body_json=body,
        metadata_json={
            "flow": "guest_pass_lifecycle",
            "domain_event": code,
            "permission_visibility": PERMISSION_VISIBILITY_DIRECT,
        },
    )
    db.add(perm)
    db.flush()
