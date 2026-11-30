"""Accounts that have joined a public Communal ID."""
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint

from app.database import Base


class CommunalMembership(Base):
    """One row per account per Communal ID the account has joined.

    ``owners.communal_id`` still stores a single signup subscription. Extra
    joins live here so one account can belong to several communities.
    """

    __tablename__ = "communal_memberships"

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(
        Integer,
        ForeignKey("owners.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reference_id = Column(String(32), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "reference_id",
            name="uq_communal_membership_owner_ref",
        ),
    )
