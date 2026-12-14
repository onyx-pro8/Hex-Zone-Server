"""Sign in to MDTMS (Multi-Driver Transport Management System) with a Safe Zone Patrol account.

Flow (like an OAuth authorization code, without sharing the SZP password):

1. MDTMS sends the browser to the SZP website's connect page with ``client_id``,
   ``redirect_uri`` and ``state``.
2. The signed-in user approves; the website calls ``POST /mdtms/connect`` and the
   browser is sent to ``redirect_uri?code=...&state=...``.
3. The MDTMS server calls ``POST /mdtms/exchange`` with the code and its client
   secret and receives the user's SZP id, name, email and phone.

Sellers also share MDTMS product listings with nearby SZP users: the MDTMS server
calls ``POST /mdtms/broadcast`` with its client secret and the seller's SZP id, and
the listing goes out as that seller's SERVICE message (topic Products), carrying a
"View product" link back to MDTMS.

The MDTMS server also tells one person about their order: it calls
``POST /mdtms/notify`` with its client secret and that person's SZP id, and SZP
delivers a PRIVATE message from "MDTMS" to that account only.

Codes are short-lived, single-use, bound to the redirect URI and signed with a key
derived from ``SECRET_KEY`` so they can never be used as SZP session tokens.
"""
from __future__ import annotations

import hashlib
import hmac
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from jose import JWTError, jwt
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database import get_db
from app.middleware.auth import require_auth
from app.models.owner import Owner
from app.domain.service_pa_topics import SERVICE_PA_TOPICS, ServicePaValidationError
from app.schemas.message_feature import MessageFeatureType, PropagationMessageCreate
from app.services import mdtms_notice_service, message_feature_service

router = APIRouter(prefix="/mdtms", tags=["mdtms"])

_CODE_AUDIENCE = "mdtms-code"
_used_codes: dict[str, float] = {}
_used_codes_lock = threading.Lock()


def _code_key() -> str:
    return hashlib.sha256(f"{settings.SECRET_KEY}:mdtms-code".encode("utf-8")).hexdigest()


def _allowed_redirect_uris() -> set[str]:
    return {uri.strip() for uri in (settings.MDTMS_REDIRECT_URIS or "").split(",") if uri.strip()}


def _require_configured() -> None:
    if not (settings.MDTMS_CLIENT_SECRET or "").strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "MDTMS_NOT_CONFIGURED", "message": "MDTMS sign-in is not set up on this server."},
        )


def _check_client(client_id: str, client_secret: str | None = None) -> None:
    _require_configured()
    if not hmac.compare_digest(client_id or "", settings.MDTMS_CLIENT_ID or ""):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "MDTMS_UNKNOWN_CLIENT", "message": "Unknown MDTMS client."},
        )
    if client_secret is not None and not hmac.compare_digest(client_secret, settings.MDTMS_CLIENT_SECRET):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "MDTMS_BAD_SECRET", "message": "MDTMS client secret is wrong."},
        )


def _check_redirect_uri(redirect_uri: str) -> None:
    if redirect_uri not in _allowed_redirect_uris():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error_code": "MDTMS_BAD_REDIRECT", "message": "This MDTMS return address is not allowed."},
        )


def _mark_code_used(jti: str, expires_at: float) -> bool:
    """Record a code as used. Returns False when it was already used."""
    now = time.time()
    with _used_codes_lock:
        for key in [k for k, exp in _used_codes.items() if exp < now]:
            _used_codes.pop(key, None)
        if jti in _used_codes:
            return False
        _used_codes[jti] = expires_at
        return True


def _display_name(owner: Owner) -> str:
    name = f"{(owner.first_name or '').strip()} {(owner.last_name or '').strip()}".strip()
    return name or (owner.username or "").strip() or owner.email.split("@")[0]


class MdtmsConnectRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)
    redirect_uri: str = Field(min_length=8, max_length=500)
    state: str = Field(min_length=8, max_length=200)


class MdtmsConnectResponse(BaseModel):
    redirect_url: str
    expires_in: int


class MdtmsExchangeRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)
    client_secret: str = Field(min_length=1, max_length=500)
    code: str = Field(min_length=10, max_length=4096)
    redirect_uri: str = Field(min_length=8, max_length=500)


class MdtmsProfileResponse(BaseModel):
    subject_id: str
    full_name: str
    email: str
    phone: str
    username: str


@router.get("/client", summary="Check an MDTMS sign-in request before showing the approval screen")
async def mdtms_client_info(client_id: str, redirect_uri: str):
    _check_client(client_id)
    _check_redirect_uri(redirect_uri)
    return {"client_id": client_id, "name": "Multi-Driver Transport Management System", "valid": True}


@router.post(
    "/connect",
    response_model=MdtmsConnectResponse,
    summary="Approve MDTMS sign-in for the current Safe Zone Patrol user",
)
async def mdtms_connect(payload: MdtmsConnectRequest, owner: Owner = Depends(require_auth)):
    _check_client(payload.client_id)
    _check_redirect_uri(payload.redirect_uri)
    ttl = max(30, int(settings.MDTMS_CODE_TTL_SECONDS or 120))
    expires = datetime.now(timezone.utc) + timedelta(seconds=ttl)
    code = jwt.encode(
        {
            "sub": str(owner.id),
            "aud": _CODE_AUDIENCE,
            "redirect_uri": payload.redirect_uri,
            "jti": uuid.uuid4().hex,
            "exp": expires,
        },
        _code_key(),
        algorithm="HS256",
    )
    separator = "&" if "?" in payload.redirect_uri else "?"
    from urllib.parse import urlencode

    redirect_url = f"{payload.redirect_uri}{separator}{urlencode({'code': code, 'state': payload.state})}"
    return MdtmsConnectResponse(redirect_url=redirect_url, expires_in=ttl)


@router.post(
    "/exchange",
    response_model=MdtmsProfileResponse,
    summary="MDTMS server: swap a one-time sign-in code for the user's profile",
)
async def mdtms_exchange(payload: MdtmsExchangeRequest, db: Session = Depends(get_db)):
    _check_client(payload.client_id, payload.client_secret)
    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"error_code": "MDTMS_BAD_CODE", "message": "This sign-in code is invalid, expired or already used."},
    )
    try:
        claims = jwt.decode(payload.code, _code_key(), algorithms=["HS256"], audience=_CODE_AUDIENCE)
    except JWTError as exc:
        raise invalid from exc
    if claims.get("redirect_uri") != payload.redirect_uri:
        raise invalid
    jti = str(claims.get("jti") or "")
    if not jti or not _mark_code_used(jti, float(claims.get("exp") or time.time() + 300)):
        raise invalid
    try:
        owner_id = int(claims.get("sub"))
    except (TypeError, ValueError) as exc:
        raise invalid from exc
    owner = db.get(Owner, owner_id)
    if not owner or not owner.active or owner.expired:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "MDTMS_ACCOUNT_INACTIVE", "message": "This Safe Zone Patrol account is not active."},
        )
    return MdtmsProfileResponse(
        subject_id=str(owner.id),
        full_name=_display_name(owner),
        email=owner.email,
        phone=(owner.phone or "").strip(),
        username=(owner.username or "").strip(),
    )


_PRODUCT_SUBTOPICS = {sub.id for topic in SERVICE_PA_TOPICS if topic.id == "products" for sub in topic.subtopics}


def _allowed_link_origins() -> set[str]:
    """Product links may only point at the MDTMS sites allowed to sign in."""
    from urllib.parse import urlparse

    origins: set[str] = set()
    for uri in _allowed_redirect_uris():
        parsed = urlparse(uri)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            origins.add(f"{parsed.scheme}://{parsed.netloc}")
    return origins


def _check_link(link: str) -> None:
    if not any(link == origin or link.startswith(origin + "/") for origin in _allowed_link_origins()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error_code": "MDTMS_BAD_LINK", "message": "The link must point at MDTMS."},
        )


def _active_subject(db: Session, subject_id: str) -> Owner:
    """The SZP account MDTMS names, refused when unknown or not active."""
    try:
        owner = db.get(Owner, int(subject_id))
    except ValueError:
        owner = None
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "MDTMS_UNKNOWN_SUBJECT", "message": "No Safe Zone Patrol account has this id."},
        )
    if not owner.active or owner.expired:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "MDTMS_ACCOUNT_INACTIVE", "message": "This Safe Zone Patrol account is not active."},
        )
    return owner


class MdtmsBroadcastRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)
    client_secret: str = Field(min_length=1, max_length=500)
    subject_id: str = Field(min_length=1, max_length=64, description="The seller's SZP account id.")
    subject: str = Field(min_length=1, max_length=200, description="Message subject, usually the product name.")
    subtopic: str = Field(min_length=1, max_length=40, description="Products subtopic, such as fruits.")
    description: str = Field(min_length=1, max_length=2000)
    images: list[str] = Field(default_factory=list, max_length=5)
    link_url: str = Field(min_length=8, max_length=500)
    link_label: str = Field(default="View product", min_length=1, max_length=40)
    latitude: float = Field(ge=-90, le=90, description="Where the product is picked up.")
    longitude: float = Field(ge=-180, le=180)


class MdtmsBroadcastResponse(BaseModel):
    message_id: str | None
    delivered_count: int
    skipped: bool
    reason: str | None = None


@router.post(
    "/broadcast",
    response_model=MdtmsBroadcastResponse,
    summary="MDTMS server: share a product listing as the seller's SERVICE message",
)
async def mdtms_broadcast(payload: MdtmsBroadcastRequest, db: Session = Depends(get_db)):
    _check_client(payload.client_id, payload.client_secret)

    link = payload.link_url.strip()
    _check_link(link)
    if payload.subtopic not in _PRODUCT_SUBTOPICS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "MDTMS_BAD_SUBTOPIC", "message": "Unknown Products subtopic."},
        )
    owner = _active_subject(db, payload.subject_id)

    message = PropagationMessageCreate(
        type=MessageFeatureType.SERVICE,
        hid="mdtms",
        msg={
            "subject": payload.subject.strip(),
            "topic": "products",
            "subtopic": payload.subtopic,
            "description": payload.description.strip(),
            "images": [image.strip() for image in payload.images if image.strip()],
            "link_url": link,
            "link_label": payload.link_label.strip(),
            "source": "mdtms",
        },
        position={"latitude": payload.latitude, "longitude": payload.longitude},
    )
    try:
        result = message_feature_service.create_geo_propagated_message(db, owner, message)
    except message_feature_service.GeoMessageSkipped as skipped:
        detail = skipped.detail if isinstance(skipped.detail, dict) else {}
        return MdtmsBroadcastResponse(
            message_id=None, delivered_count=0, skipped=True, reason=str(detail.get("message") or "Not sent")
        )
    except (ServicePaValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "MDTMS_BAD_BROADCAST", "message": str(exc) or "The message was refused."},
        ) from exc
    db.commit()

    # Push, WebSocket and webhook delivery, the same as a SERVICE message sent in the app.
    from app.routers.message_feature import _finalize_geo_propagation

    await _finalize_geo_propagation(db, result)
    delivered = result.get("delivered_owner_ids") or []
    return MdtmsBroadcastResponse(
        message_id=str(result.get("id")) if result.get("id") is not None else None,
        delivered_count=len(delivered),
        skipped=bool(result.get("skipped")),
        reason=None if delivered else "Nobody is in a zone around the pickup location yet.",
    )


class MdtmsNotifyRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)
    client_secret: str = Field(min_length=1, max_length=500)
    subject_id: str = Field(min_length=1, max_length=64, description="The SZP account id of the person to tell.")
    text: str = Field(min_length=1, max_length=2000)
    link_url: str = Field(min_length=8, max_length=500)
    link_label: str = Field(default="View order", min_length=1, max_length=40)


class MdtmsNotifyResponse(BaseModel):
    message_id: str | None
    delivered: bool
    reason: str | None = None


@router.post(
    "/notify",
    response_model=MdtmsNotifyResponse,
    summary="MDTMS server: send one person a PRIVATE message from MDTMS, such as a new order",
)
async def mdtms_notify(payload: MdtmsNotifyRequest, db: Session = Depends(get_db)):
    _check_client(payload.client_id, payload.client_secret)
    link = payload.link_url.strip()
    _check_link(link)
    text = payload.text.strip()
    if not text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "MDTMS_EMPTY_TEXT", "message": "The message has no text."},
        )
    owner = _active_subject(db, payload.subject_id)

    result = mdtms_notice_service.create_notice(
        db, owner, text=text, link_url=link, link_label=payload.link_label.strip() or "View order"
    )
    if result is None:
        return MdtmsNotifyResponse(
            message_id=None, delivered=False, reason="This person has blocked PRIVATE messages."
        )
    db.commit()
    await mdtms_notice_service.deliver_notice(db, owner, result)
    return MdtmsNotifyResponse(message_id=str(result["id"]), delivered=True)
