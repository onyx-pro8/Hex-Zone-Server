"""Plan checkout emails a 4-digit code and refuses Stripe until it matches."""
from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.owner import AccountType, Owner, OwnerRole


@pytest.fixture()
def test_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def captured_codes(monkeypatch):
    sent: dict[str, str] = {}

    def _send(*, to_email: str, code: str):
        sent[to_email.strip().lower()] = code
        return {"sent": True, "delivery": "resend", "reason": None}

    monkeypatch.setattr(
        "app.services.checkout_verification_service.send_checkout_verification_email",
        _send,
    )
    return sent


def _owner(db) -> Owner:
    owner = Owner(
        email=f"upgrade-{uuid.uuid4().hex[:8]}@example.com",
        username=f"upgrade_{uuid.uuid4().hex[:8]}",
        zone_id=f"Network-{uuid.uuid4().hex[:6].upper()}",
        first_name="Avery",
        last_name="Stone",
        account_type=AccountType.EXCLUSIVE,
        role=OwnerRole.USER,
        hashed_password="hash:OldPassword1",
        api_key=uuid.uuid4().hex,
        address="101 Main St",
        active=True,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.add(owner)
    db.commit()
    return owner


def test_checkout_rejects_a_missing_code(test_db, captured_codes):
    from app.services.checkout_verification_service import assert_checkout_code

    owner = _owner(test_db)
    with pytest.raises(HTTPException) as exc:
        assert_checkout_code(test_db, owner, "")
    assert exc.value.status_code == 400
    assert "Verify your email" in exc.value.detail


def test_matching_code_is_accepted_and_then_consumed(test_db, captured_codes):
    from app.services.checkout_verification_service import (
        assert_checkout_code,
        consume_checkout_code,
        start_checkout_verification,
    )

    owner = _owner(test_db)
    started = start_checkout_verification(test_db, owner)
    assert started["sent"] is True
    assert started["email"] == owner.email
    code = captured_codes[owner.email.lower()]

    with pytest.raises(HTTPException) as wrong:
        assert_checkout_code(test_db, owner, "0000" if code != "0000" else "0001")
    assert wrong.value.status_code == 400

    assert_checkout_code(test_db, owner, code)
    consume_checkout_code(test_db, owner)
    test_db.commit()

    with pytest.raises(HTTPException) as again:
        assert_checkout_code(test_db, owner, code)
    assert again.value.status_code == 400


def test_checkout_session_requires_the_emailed_code(test_db, captured_codes, monkeypatch):
    from app.services.checkout_verification_service import start_checkout_verification
    from app.services.subscription_service import create_checkout_session

    owner = _owner(test_db)
    start_checkout_verification(test_db, owner)
    code = captured_codes[owner.email.lower()]

    class _Customer:
        @staticmethod
        def create(**_kwargs):
            return {"id": "cus_test"}

    class _Session:
        @staticmethod
        def create(**_kwargs):
            return {"id": "cs_test", "url": "https://checkout.stripe.test/pay"}

    class _Checkout:
        Session = _Session

    class _Stripe:
        Customer = _Customer
        checkout = _Checkout

    monkeypatch.setattr(
        "app.services.subscription_service._stripe_client",
        lambda: _Stripe(),
    )
    monkeypatch.setattr(
        "app.services.subscription_service._price_id_for_plan",
        lambda _key, _interval: "price_test",
    )

    with pytest.raises(HTTPException):
        create_checkout_session(
            test_db,
            caller=owner,
            plan_key="enhanced",
            verification_code="9999" if code != "9999" else "9998",
        )

    result = create_checkout_session(
        test_db,
        caller=owner,
        plan_key="enhanced",
        verification_code=code,
    )
    assert result["checkout_url"] == "https://checkout.stripe.test/pay"
    assert result["plan_key"] == "enhanced"
