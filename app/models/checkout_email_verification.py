"""Short-lived email codes required before a Stripe plan checkout."""
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String

from app.database import Base


class CheckoutEmailVerification(Base):
    """One active checkout code per account. The code is stored as a hash."""

    __tablename__ = "checkout_email_verifications"

    id = Column(Integer, primary_key=True)
    # unique=True creates the unique index. Do not also set index=True.
    owner_id = Column(Integer, ForeignKey("owners.id", ondelete="CASCADE"), unique=True, nullable=False)
    email = Column(String(255), nullable=False)
    code_hash = Column(String(128), nullable=False, default="")
    expires_at = Column(DateTime, nullable=False)
    last_sent_at = Column(DateTime, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self) -> str:
        return f"<CheckoutEmailVerification(id={self.id}, owner_id={self.owner_id})>"
