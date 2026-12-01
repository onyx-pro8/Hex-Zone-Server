"""Settings changes email the system administrator with before and after values."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.owner import AccountType, Owner, OwnerRole


def _session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


def _owner(db, *, email: str, account_type: AccountType, role: OwnerRole) -> Owner:
    owner = Owner(
        email=email,
        username=f"user_{uuid.uuid4().hex[:8]}",
        zone_id=f"Network-{uuid.uuid4().hex[:6].upper()}",
        first_name="Avery",
        last_name="Stone",
        account_type=account_type,
        role=role,
        hashed_password="hash",
        api_key=uuid.uuid4().hex,
        address="101 Main St",
        active=True,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.add(owner)
    db.commit()
    return owner


def test_unchanged_values_are_not_emailed(monkeypatch):
    from app.services.settings_change_notice import notify_settings_change

    sent: list[str] = []
    monkeypatch.setattr(
        "app.services.settings_change_notice.send_settings_change_email",
        lambda **kwargs: sent.append(kwargs["plain"]) or {"sent": True, "delivery": "resend"},
    )
    db = _session()
    try:
        actor = _owner(
            db,
            email="member@example.com",
            account_type=AccountType.EXCLUSIVE,
            role=OwnerRole.USER,
        )
        _owner(
            db,
            email="admin@example.com",
            account_type=AccountType.PRIVATE,
            role=OwnerRole.ADMINISTRATOR,
        )
        notify_settings_change(
            db,
            actor=actor,
            area="User settings · Profile",
            changes=[("First name", "Avery", "Avery")],
        )
        assert sent == []
    finally:
        db.close()


def test_changed_setting_lists_before_and_after_for_the_system_admin(monkeypatch):
    from app.services.settings_change_notice import notify_settings_change

    sent: list[dict] = []

    def _send(**kwargs):
        sent.append(kwargs)
        return {"sent": True, "delivery": "resend"}

    monkeypatch.setattr(
        "app.services.settings_change_notice.send_settings_change_email",
        _send,
    )
    db = _session()
    try:
        actor = _owner(
            db,
            email="member@example.com",
            account_type=AccountType.EXCLUSIVE,
            role=OwnerRole.USER,
        )
        _owner(
            db,
            email="admin@example.com",
            account_type=AccountType.PRIVATE,
            role=OwnerRole.ADMINISTRATOR,
        )
        notify_settings_change(
            db,
            actor=actor,
            area="User settings · Profile",
            changes=[
                ("First name", "Avery", "Jordan"),
                ("Password", "Hidden", "Changed"),
            ],
        )
        assert len(sent) == 1
        assert sent[0]["to_email"] == "admin@example.com"
        assert "Before: Avery" in sent[0]["plain"]
        assert "After: Jordan" in sent[0]["plain"]
        assert "Password" in sent[0]["plain"]
        assert "Hidden" in sent[0]["plain"]
        assert "member@example.com" in sent[0]["plain"]
        assert "User settings · Profile" in sent[0]["plain"]
    finally:
        db.close()
