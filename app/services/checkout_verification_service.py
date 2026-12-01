"""Email a 4-digit code before Stripe Checkout can start."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.checkout_email_verification import CheckoutEmailVerification
from app.models.owner import Owner
from app.services.email_service import send_checkout_verification_email


def _now() -> datetime:
    return datetime.utcnow()


def _code_secret() -> bytes:
    raw = (settings.SECRET_KEY or "").strip()
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Verification secret is not configured",
        )
    return raw.encode("utf-8")


def _hash_code(email: str, code: str) -> str:
    payload = f"checkout:{email.strip().lower()}:{code}".encode("utf-8")
    return hmac.new(_code_secret(), payload, hashlib.sha256).hexdigest()


def _new_code() -> str:
    return f"{secrets.randbelow(10000):04d}"


def _lookup(db: Session, owner_id: int) -> CheckoutEmailVerification | None:
    return (
        db.query(CheckoutEmailVerification)
        .filter(CheckoutEmailVerification.owner_id == owner_id)
        .first()
    )


def _cooldown_remaining(row: CheckoutEmailVerification, now: datetime) -> int:
    elapsed = (now - row.last_sent_at).total_seconds()
    return max(0, int(settings.SIGNUP_CODE_RESEND_SECONDS - elapsed))


def _status(
    row: CheckoutEmailVerification,
    *,
    sent: bool,
    delivery: str,
    display_email: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or _now()
    expires_in = max(0, int((row.expires_at - current).total_seconds()))
    return {
        "email": display_email,
        "expires_in_seconds": expires_in,
        "resend_after_seconds": _cooldown_remaining(row, current),
        "sent": sent,
        "delivery": delivery,
    }


def _assert_may_verify(db: Session, owner: Owner) -> None:
    from app.services.subscription_service import caller_may_manage_billing

    if caller_may_manage_billing(db, owner):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "Only the account holder can manage billing. "
            "Invited members cannot upgrade the network plan. "
            "System administrator (Private) accounts have no subscription."
        ),
    )


def _issue_code(row: CheckoutEmailVerification, *, now: datetime) -> str:
    code = _new_code()
    row.code_hash = _hash_code(row.email, code)
    row.expires_at = now + timedelta(seconds=int(settings.SIGNUP_CODE_TTL_SECONDS))
    row.last_sent_at = now
    row.attempts = 0
    return code


def _deliver(
    row: CheckoutEmailVerification,
    code: str,
    *,
    to_email: str,
    display_email: str,
) -> dict[str, Any]:
    result = send_checkout_verification_email(to_email=to_email, code=code)
    sent = bool(result.get("sent"))
    delivery = str(result.get("delivery") or "failed")
    if not sent and delivery != "logged":
        row.last_sent_at = _now() - timedelta(seconds=int(settings.SIGNUP_CODE_RESEND_SECONDS))
    return _status(row, sent=sent, delivery=delivery, display_email=display_email)


def start_checkout_verification(db: Session, owner: Owner) -> dict[str, Any]:
    """Email a code to the signed-in account before Stripe Checkout."""
    _assert_may_verify(db, owner)
    email = str(owner.email or "").strip()
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Add an email address to this account before upgrading.",
        )
    email_key = email.lower()
    now = _now()
    row = _lookup(db, int(owner.id))
    if row is None:
        row = CheckoutEmailVerification(
            owner_id=int(owner.id),
            email=email_key,
            code_hash="",
            expires_at=now,
            last_sent_at=now,
            attempts=0,
            created_at=now,
        )
        db.add(row)
    else:
        row.email = email_key
        if row.code_hash and row.expires_at > now and _cooldown_remaining(row, now) > 0:
            db.flush()
            return _status(row, sent=False, delivery="cooldown", display_email=email, now=now)

    code = _issue_code(row, now=now)
    db.flush()
    return _deliver(row, code, to_email=email, display_email=email)


def resend_checkout_verification(db: Session, owner: Owner) -> dict[str, Any]:
    _assert_may_verify(db, owner)
    row = _lookup(db, int(owner.id))
    if row is None or not row.code_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request a verification code before resending.",
        )
    now = _now()
    display_email = str(owner.email or row.email).strip()
    if row.expires_at > now and _cooldown_remaining(row, now) > 0:
        return _status(row, sent=False, delivery="cooldown", display_email=display_email, now=now)
    row.email = display_email.lower()
    code = _issue_code(row, now=now)
    db.flush()
    return _deliver(row, code, to_email=display_email, display_email=display_email)


def assert_checkout_code(db: Session, owner: Owner, code: str) -> None:
    """Reject checkout until the emailed code matches. Does not consume it."""
    row = _lookup(db, int(owner.id))
    if row is None or not row.code_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verify your email before continuing to payment.",
        )
    now = _now()
    if row.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That code has expired. Request a new one.",
        )
    if row.attempts >= int(settings.SIGNUP_CODE_MAX_ATTEMPTS):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Request a new code.",
        )

    submitted = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(submitted) != 4 or not hmac.compare_digest(
        _hash_code(row.email, submitted),
        row.code_hash,
    ):
        row.attempts += 1
        db.commit()
        remaining = max(0, int(settings.SIGNUP_CODE_MAX_ATTEMPTS) - row.attempts)
        if remaining == 0:
            detail = "Too many attempts. Request a new code."
            code_status = status.HTTP_429_TOO_MANY_REQUESTS
        else:
            detail = f"Incorrect code. {remaining} attempts left."
            code_status = status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code_status, detail=detail)


def consume_checkout_code(db: Session, owner: Owner) -> None:
    """Drop the code after Stripe Checkout has been created."""
    row = _lookup(db, int(owner.id))
    if row is None:
        return
    row.code_hash = ""
    row.attempts = 0
