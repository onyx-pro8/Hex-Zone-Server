"""Zone quota (primary/secondary), naming, visibility, and edit/delete policy."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Owner, Zone
from app.services.access_policy import account_root_id
from app.services.account_type_policy import has_system_access

ZONE_NAME_MIN_LENGTH = 1
ZONE_NAME_MAX_LENGTH = 120

# Individual (exclusive) accounts: up to 2 secondary zones.
# Primary comes from a subscribed Communal ID (calculated at signup), not user-created.
INDIVIDUAL_SECONDARY_ZONE_LIMIT = 2
INDIVIDUAL_PRIMARY_ZONE_LIMIT = 1


@dataclass
class EvictedZoneInfo:
    id: int
    name: str
    creator_id: int
    zone_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "creator_id": self.creator_id,
            "zone_id": self.zone_id,
        }


@dataclass
class ZoneCapabilities:
    role: str
    can_create_zone: bool
    remaining_total: int
    remaining_for_role: int
    max_total: int
    reserved_for_standard_users: int
    reason: str | None = None
    admin_primary_count: int = 0
    max_primary: int = 2
    next_zone_is_primary: bool = False
    member_secondary_limit: int = 1
    can_create_primary: bool = False
    can_create_secondary: bool = False
    # Zones the user created, and the joined communities in the total, with the
    # zones they count as (one per zone a community adds to the user's view).
    own_zone_count: int = 0
    joined_community_count: int = 0
    joined_zone_count: int = 0
    # Primary zones in use: the account's primary zones plus each zone of the
    # joined communities, because only primary zones carry a Communal ID.
    primary_slots_used: int = 0
    remaining_primary: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "can_create_zone": self.can_create_zone,
            "remaining_total": self.remaining_total,
            "remaining_for_role": self.remaining_for_role,
            "max_total": self.max_total,
            "reserved_for_standard_users": self.reserved_for_standard_users,
            "reason": self.reason,
            "admin_primary_count": self.admin_primary_count,
            "max_primary": self.max_primary,
            "next_zone_is_primary": self.next_zone_is_primary,
            "member_secondary_limit": self.member_secondary_limit,
            "can_create_primary": self.can_create_primary,
            "can_create_secondary": self.can_create_secondary,
            "own_zone_count": self.own_zone_count,
            "joined_community_count": self.joined_community_count,
            "joined_zone_count": self.joined_zone_count,
            "primary_slots_used": self.primary_slots_used,
            "remaining_primary": self.remaining_primary,
        }


def max_admin_zones() -> int:
    """Total zones an administrator may create (primary + secondary)."""
    return max(1, int(settings.MAX_ZONES_ADMINISTRATOR))


def max_admin_primary_zones() -> int:
    """Administrators may mark at most this many of their zones as primary."""
    configured = getattr(settings, "MAX_ZONES_ADMINISTRATOR_PRIMARY", None)
    if configured is not None:
        return max(1, int(configured))
    # Default: up to 2 primary within the admin total (3 → 2 primary + 1 secondary).
    return min(2, max_admin_zones())


def member_secondary_limit_for_primary_count(admin_primary_count: int) -> int:
    """Per-member secondary quota shrinks as the admin claims primary slots.

    With admin total capacity 3: 1 primary → 2 secondary; 2 primary → 1 secondary.
    """
    return max(0, max_admin_zones() - max(0, int(admin_primary_count)))


def lock_account_for_zone_policy(db: Session, root_owner_id: int) -> list[int]:
    """Lock all owners in account scope (used for account-wide name uniqueness)."""
    rows = db.execute(
        select(Owner.id)
        .where((Owner.id == root_owner_id) | (Owner.account_owner_id == root_owner_id))
        .order_by(Owner.id.asc())
        .with_for_update()
    ).all()
    owner_ids = [row[0] for row in rows]
    if root_owner_id not in owner_ids:
        owner_ids.append(root_owner_id)
    return owner_ids


def lock_creator_for_zone_policy(db: Session, creator_id: int) -> int:
    """Lock the creator row to avoid per-user quota races on concurrent creates."""
    row = db.execute(
        select(Owner.id).where(Owner.id == creator_id).with_for_update()
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "OWNER_NOT_FOUND", "message": "Owner not found."},
        )
    return creator_id


def count_zones_for_creator(db: Session, creator_id: int) -> int:
    """Count active zones created by this user.

    Soft-deleted zones do not count toward create quota.
    """
    total = db.execute(
        select(func.count(Zone.id)).where(
            Zone.creator_id == creator_id,
            Zone.active.is_(True),
        )
    ).scalar()
    return int(total or 0)


def count_secondary_zones_for_creator(db: Session, creator_id: int) -> int:
    """Count active secondary zones created by this user (excludes primary)."""
    total = db.execute(
        select(func.count(Zone.id)).where(
            Zone.creator_id == creator_id,
            Zone.active.is_(True),
            Zone.is_primary.is_(False),
        )
    ).scalar()
    return int(total or 0)


def count_primary_zones_for_creators(db: Session, creator_ids: Sequence[int]) -> int:
    """Count active primary zones (used for member secondary caps / visibility tier)."""
    if not creator_ids:
        return 0
    total = db.execute(
        select(func.count(Zone.id)).where(
            Zone.creator_id.in_(tuple(creator_ids)),
            Zone.is_primary.is_(True),
            Zone.active.is_(True),
        )
    ).scalar()
    return int(total or 0)


def account_admin_owner(db: Session, owner: Owner) -> Owner | None:
    """Return the account administrator for this owner's network account."""
    if (owner.role.value or "").strip().lower() == "administrator":
        return owner
    root_id = account_root_id(owner)
    if root_id == owner.id:
        return owner
    return db.get(Owner, root_id)


def admin_primary_count_for_account(db: Session, owner: Owner) -> int:
    admin = account_admin_owner(db, owner)
    if admin is None:
        return 0
    return count_primary_zones_for_creators(db, [admin.id])


def next_zone_is_primary_for(owner: Owner, admin_primary_count: int) -> bool:
    if (owner.role.value or "").strip().lower() != "administrator":
        return False
    return admin_primary_count < max_admin_primary_zones()


def build_capabilities(
    role: str,
    *,
    total_zones: int,
    admin_primary_count: int,
    account_type: str | None = None,
    is_invited_member: bool = False,
    joined_communities: int = 0,
    joined_zones: int | None = None,
    joined_primary_zones: int | None = None,
) -> ZoneCapabilities:
    """Capabilities for ``total_zones`` own zones plus ``joined_communities``.

    Only primary zones carry a Communal ID, so each zone of a joined community
    is one primary zone. ``joined_zones`` (by default 1 per community) counts
    toward the same total as the zones the user created, and
    ``joined_primary_zones`` (by default ``joined_zones``) toward the primary
    limit.
    """
    joined = max(0, int(joined_communities))
    zones = joined if joined_zones is None else max(0, int(joined_zones))
    primary_zones = zones if joined_primary_zones is None else max(0, int(joined_primary_zones))
    caps = _build_capabilities_for_total(
        role,
        total_zones=total_zones + zones,
        admin_primary_count=admin_primary_count,
        account_type=account_type,
        is_invited_member=is_invited_member,
        joined_primary=primary_zones,
    )
    caps.own_zone_count = max(0, int(total_zones))
    caps.joined_community_count = joined
    caps.joined_zone_count = zones
    if caps.reason and joined:
        caps.reason = (
            f"{caps.reason} Each zone of a community you joined counts as 1 "
            f"primary zone ({zones} {'zone' if zones == 1 else 'zones'} in "
            f"{joined} joined {'community' if joined == 1 else 'communities'})."
        )
    return caps


def _build_capabilities_for_total(
    role: str,
    *,
    total_zones: int,
    admin_primary_count: int,
    account_type: str | None = None,
    is_invited_member: bool = False,
    joined_primary: int = 0,
) -> ZoneCapabilities:
    normalized = (role or "").strip().lower()
    account_key = str(account_type or "").strip().lower()
    # Primary zones this user has: the account's primary zones (an Individual's
    # own, or the administrator's, which members share) plus the zones of the
    # joined communities.
    primary_used = max(0, int(admin_primary_count)) + max(0, int(joined_primary))

    # Solo Individual = self sign-up OR provisioned by system admin (Private QR):
    # account root; optional Communal ID at signup may provision a primary;
    # up to 2 user-created secondary zones (never create primary themselves).
    # Invited Individual = invited by another account holder (Family/Organization):
    # linked under that admin; secondary quota follows the prior member workflow
    # (typically up to 2 when the admin has 1 primary).
    if account_key == "exclusive" and not is_invited_member:
        max_total = INDIVIDUAL_SECONDARY_ZONE_LIMIT
        remaining_total = max(0, max_total - total_zones)
        reason = None
        if remaining_total <= 0:
            reason = (
                f"Maximum of {max_total} secondary zones for Individual accounts reached."
            )
        return ZoneCapabilities(
            role=role,
            can_create_zone=remaining_total > 0,
            remaining_total=remaining_total,
            remaining_for_role=remaining_total,
            max_total=max_total,
            reserved_for_standard_users=0,
            reason=reason,
            # Communal-sourced primary exists; user cannot create another primary.
            admin_primary_count=max(0, int(admin_primary_count)),
            max_primary=INDIVIDUAL_PRIMARY_ZONE_LIMIT,
            next_zone_is_primary=False,
            member_secondary_limit=max_total,
            can_create_primary=False,
            can_create_secondary=remaining_total > 0,
            primary_slots_used=primary_used,
            # Their one primary is a community, so they hold one at a time.
            remaining_primary=max(0, INDIVIDUAL_PRIMARY_ZONE_LIMIT - primary_used),
        )

    max_primary = max_admin_primary_zones()
    member_limit = member_secondary_limit_for_primary_count(admin_primary_count)

    if normalized == "administrator":
        max_total = max_admin_zones()
        remaining_total = max(0, max_total - total_zones)
        can_primary = remaining_total > 0 and primary_used < max_primary
        can_secondary = remaining_total > 0
        next_is_primary = can_primary
        reason = None
        if remaining_total <= 0:
            reason = (
                f"Maximum of {max_total} zones for administrators reached "
                f"(up to {max_primary} primary)."
            )
        return ZoneCapabilities(
            role=role,
            can_create_zone=remaining_total > 0,
            remaining_total=remaining_total,
            remaining_for_role=remaining_total,
            max_total=max_total,
            reserved_for_standard_users=member_limit,
            reason=reason,
            admin_primary_count=admin_primary_count,
            max_primary=max_primary,
            next_zone_is_primary=next_is_primary,
            member_secondary_limit=member_limit,
            can_create_primary=can_primary,
            can_create_secondary=can_secondary,
            primary_slots_used=primary_used,
            remaining_primary=max(0, max_primary - primary_used),
        )

    max_total = member_limit
    remaining_total = max(0, max_total - total_zones)
    reason = None
    if remaining_total <= 0:
        if max_total <= 0:
            reason = (
                "No secondary zone slots are available while the administrator "
                "holds the maximum primary zones."
            )
        else:
            reason = (
                f"Maximum of {max_total} secondary zone"
                f"{'' if max_total == 1 else 's'} for members reached."
            )
    return ZoneCapabilities(
        role=role,
        can_create_zone=remaining_total > 0,
        remaining_total=remaining_total,
        remaining_for_role=remaining_total,
        max_total=max_total,
        reserved_for_standard_users=member_limit,
        reason=reason,
        admin_primary_count=admin_primary_count,
        max_primary=max_primary,
        next_zone_is_primary=False,
        member_secondary_limit=member_limit,
        can_create_primary=False,
        can_create_secondary=remaining_total > 0,
        primary_slots_used=primary_used,
        remaining_primary=max(0, max_primary - primary_used),
    )


def primary_quota_message(capabilities: ZoneCapabilities) -> str:
    """Why no primary slot is free, naming the joined community zones that use some."""
    message = (
        f"Maximum of {capabilities.max_primary} primary zones for administrators reached."
    )
    joined = max(0, capabilities.primary_slots_used - capabilities.admin_primary_count)
    if joined:
        message += (
            " Each zone of a community you joined counts as 1 primary zone "
            f"({joined} in use)."
        )
    return message


def enforce_can_create(capabilities: ZoneCapabilities) -> None:
    if capabilities.can_create_zone:
        return
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "error_code": "ZONE_QUOTA_MAX_TOTAL_REACHED",
            "message": capabilities.reason
            or "Maximum zone capacity has been reached for this user.",
        },
    )


def normalize_zone_name(name: str | None) -> str:
    if name is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "ZONE_NAME_REQUIRED", "message": "Zone name is required."},
        )
    normalized = name.strip()
    if len(normalized) < ZONE_NAME_MIN_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "ZONE_NAME_REQUIRED", "message": "Zone name is required."},
        )
    if len(normalized) > ZONE_NAME_MAX_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "ZONE_NAME_TOO_LONG",
                "message": f"Zone name must be between {ZONE_NAME_MIN_LENGTH} and {ZONE_NAME_MAX_LENGTH} characters.",
            },
        )
    return normalized


def ensure_unique_zone_name(
    db: Session,
    owner_ids: Sequence[int],
    normalized_name: str,
    exclude_zone_record_id: int | None = None,
) -> None:
    if not owner_ids:
        return
    query = select(Zone.id).where(
        Zone.owner_id.in_(tuple(owner_ids)),
        Zone.active.is_(True),
        func.lower(Zone.name) == normalized_name.lower(),
    )
    if exclude_zone_record_id is not None:
        query = query.where(Zone.id != exclude_zone_record_id)
    duplicate = db.execute(query).first()
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ZONE_NAME_DUPLICATE",
                "message": "Zone name must be unique within this account.",
            },
        )


def account_owner_ids_for_policy(db: Session, owner: Owner) -> list[int]:
    root_id = account_root_id(owner)
    return lock_account_for_zone_policy(db, root_id)


def owner_is_invited_member(owner: Owner) -> bool:
    """True for Invited Individuals (linked under another account holder).

    False for Solo Individuals: self sign-up or system-admin (Private) provisioning,
    where the owner is their own account root.
    """
    return int(account_root_id(owner)) != int(owner.id)


def prepare_create_zone_policy(db: Session, owner: Owner) -> ZoneCapabilities:
    """Lock account + creator and evaluate whether this user may create another zone."""
    root_id = account_root_id(owner)
    lock_account_for_zone_policy(db, root_id)
    lock_creator_for_zone_policy(db, owner.id)
    return capabilities_for_owner(db, owner)


def capabilities_for_owner(db: Session, owner: Owner) -> ZoneCapabilities:
    from app.services.communal_zone_service import list_joined_community_slots

    invited = owner_is_invited_member(owner)
    account_key = str(owner.account_type.value or "").strip().lower()
    # Solo Individuals: Communal-sourced primary does not consume secondary quota.
    if account_key == "exclusive" and not invited:
        total = count_secondary_zones_for_creator(db, owner.id)
    else:
        total = count_zones_for_creator(db, owner.id)
    admin_primary = admin_primary_count_for_account(db, owner)
    slots = list_joined_community_slots(db, owner)
    in_total = [slot for slot in slots if slot.counts_toward_limit]
    return build_capabilities(
        owner.role.value,
        total_zones=total,
        admin_primary_count=admin_primary,
        account_type=owner.account_type.value,
        is_invited_member=invited,
        joined_communities=len(in_total),
        joined_zones=sum(slot.zones_counted for slot in in_total),
        # Every joined community holds primary zones, including a Solo
        # Individual's first one, which uses no secondary slot.
        joined_primary_zones=sum(slot.zones_counted for slot in slots),
    )


def zone_is_primary(zone: Zone) -> bool:
    return bool(getattr(zone, "is_primary", False))


def caller_may_edit_zone(owner: Owner, zone: Zone) -> bool:
    if has_system_access(owner):
        return True
    if zone_is_primary(zone):
        return (owner.role.value or "").strip().lower() == "administrator"
    return int(zone.creator_id) == int(owner.id)


def caller_may_delete_zone(owner: Owner, zone: Zone) -> bool:
    return caller_may_edit_zone(owner, zone)


def zone_belongs_to_caller_account(db: Session, owner: Owner, zone: Zone) -> bool:
    """Universal access can reveal another network's primary zone. That stays view-only."""
    if has_system_access(owner):
        return True
    ids = {int(item) for item in account_owner_ids_for_policy(db, owner)}
    if int(zone.owner_id) in ids:
        return True
    if zone.creator_id is not None and int(zone.creator_id) in ids:
        return True
    return False


def ensure_zone_edit_allowed(owner: Owner, zone: Zone, db: Session | None = None) -> None:
    if db is not None and not zone_belongs_to_caller_account(db, owner, zone):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ZONE_EDIT_FORBIDDEN",
                "message": "This zone is view-only.",
            },
        )
    if caller_may_edit_zone(owner, zone):
        return
    if zone_is_primary(zone):
        message = "Only the account administrator can edit primary zones."
    else:
        message = "You can edit only secondary zones you created."
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"error_code": "ZONE_EDIT_FORBIDDEN", "message": message},
    )


def ensure_zone_delete_allowed(db: Session, owner: Owner, zone: Zone) -> None:
    if not zone_belongs_to_caller_account(db, owner, zone):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ZONE_DELETE_FORBIDDEN",
                "message": "This zone is view-only.",
            },
        )
    if caller_may_delete_zone(owner, zone):
        return
    if zone_is_primary(zone):
        message = "Only the account administrator can delete primary zones."
    else:
        message = "You can delete only secondary zones you created."
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"error_code": "ZONE_DELETE_FORBIDDEN", "message": message},
    )


def zone_visible_to_caller(owner: Owner, zone: Zone, *, account_owner_ids: Sequence[int]) -> bool:
    """Primary zones are account-visible; secondary zones are creator-only."""
    if has_system_access(owner):
        return True
    if int(zone.owner_id) not in {int(oid) for oid in account_owner_ids}:
        return False
    if zone_is_primary(zone):
        return True
    return int(zone.creator_id) == int(owner.id)


def list_zones_visibility_filter(owner: Owner):
    """SQLAlchemy filter: primary OR creator == caller. System admin: no filter."""
    if has_system_access(owner):
        return None
    return or_(Zone.is_primary.is_(True), Zone.creator_id == owner.id)


def soft_delete_zone(zone: Zone) -> None:
    """Mark a zone inactive. Create quota no longer counts this row."""
    zone.active = False


def evict_member_secondary_overflow(
    db: Session,
    *,
    account_owner_ids: Sequence[int],
    admin_id: int,
    new_primary_count: int,
) -> list[EvictedZoneInfo]:
    """When admin primary count rises, trim each member down to the new secondary max.

    Soft-deletes the member's most recently created active secondary when over quota.
    """
    new_limit = member_secondary_limit_for_primary_count(new_primary_count)
    evicted: list[EvictedZoneInfo] = []
    member_ids = [oid for oid in account_owner_ids if int(oid) != int(admin_id)]
    for member_id in member_ids:
        secondary_rows = (
            db.execute(
                select(Zone)
                .where(
                    Zone.creator_id == member_id,
                    Zone.is_primary.is_(False),
                    Zone.active.is_(True),
                )
                .order_by(Zone.created_at.desc(), Zone.id.desc())
            )
            .scalars()
            .all()
        )
        overflow = max(0, len(secondary_rows) - new_limit)
        for zone in secondary_rows[:overflow]:
            evicted.append(
                EvictedZoneInfo(
                    id=int(zone.id),
                    name=str(zone.name or ""),
                    creator_id=int(zone.creator_id),
                    zone_id=str(zone.zone_id or ""),
                )
            )
            soft_delete_zone(zone)
    if evicted:
        db.flush()
    return evicted


def prepare_zone_tier_on_create(
    db: Session,
    owner: Owner,
    *,
    capabilities: ZoneCapabilities | None = None,
    requested_is_primary: bool | None = None,
) -> tuple[bool, list[EvictedZoneInfo]]:
    """Decide is_primary for the new zone and evict member overflow if needed.

    Administrators may explicitly choose primary vs secondary when both slots
    remain. Members are always secondary. Returns ``(is_primary, evicted_zones)``.
    """
    caps = capabilities or prepare_create_zone_policy(db, owner)
    enforce_can_create(caps)

    account_key = str(owner.account_type.value or "").strip().lower()
    is_admin = (owner.role.value or "").strip().lower() == "administrator"
    invited = owner_is_invited_member(owner)
    # Individual roots and all non-admins (including invited Individual members)
    # are secondary-only.
    if not is_admin or (account_key == "exclusive" and not invited):
        if requested_is_primary is True:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "ZONE_PRIMARY_FORBIDDEN",
                    "message": (
                        "Individual accounts can create secondary zones only."
                        if account_key == "exclusive" and not invited
                        else "Members can create secondary zones only."
                    ),
                },
            )
        return False, []

    if requested_is_primary is None:
        will_be_primary = bool(caps.next_zone_is_primary)
    else:
        will_be_primary = bool(requested_is_primary)

    if will_be_primary and not caps.can_create_primary:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ZONE_PRIMARY_QUOTA_REACHED",
                "message": primary_quota_message(caps),
            },
        )
    if not will_be_primary and not caps.can_create_secondary:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ZONE_QUOTA_MAX_TOTAL_REACHED",
                "message": caps.reason
                or "Maximum zone capacity has been reached for this user.",
            },
        )

    evicted: list[EvictedZoneInfo] = []
    if will_be_primary:
        new_primary_count = caps.admin_primary_count + 1
        root_ids = account_owner_ids_for_policy(db, owner)
        evicted = evict_member_secondary_overflow(
            db,
            account_owner_ids=root_ids,
            admin_id=owner.id,
            new_primary_count=new_primary_count,
        )
    return will_be_primary, evicted


def apply_zone_tier_on_update(
    db: Session,
    caller: Owner,
    zone: Zone,
    *,
    requested_is_primary: bool,
) -> list[EvictedZoneInfo]:
    """Change an existing zone between primary and secondary.

    Account administrators and system administrators may switch the tier.
    Promoting checks the account primary cap. Demoting does not create a zone.
    """
    requested = bool(requested_is_primary)
    if zone_is_primary(zone) == requested:
        return []

    account_key = str(caller.account_type.value or "").strip().lower()
    is_admin = (caller.role.value or "").strip().lower() == "administrator"
    invited = owner_is_invited_member(caller)
    may_choose = has_system_access(caller) or (
        is_admin and not (account_key == "exclusive" and not invited)
    )
    if not may_choose:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ZONE_PRIMARY_FORBIDDEN",
                "message": "Only an account administrator can change the zone tier.",
            },
        )

    zone_owner = db.get(Owner, zone.owner_id) or caller
    caps = prepare_create_zone_policy(db, zone_owner)
    # Joined communities take primary slots too (primary_slots_used).
    if requested and caps.primary_slots_used >= caps.max_primary:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ZONE_PRIMARY_QUOTA_REACHED",
                "message": primary_quota_message(caps),
            },
        )

    zone.is_primary = requested
    new_primary_count = (
        caps.admin_primary_count + 1 if requested else max(0, caps.admin_primary_count - 1)
    )
    root_ids = account_owner_ids_for_policy(db, zone_owner)
    admin = account_admin_owner(db, zone_owner) or zone_owner
    return evict_member_secondary_overflow(
        db,
        account_owner_ids=root_ids,
        admin_id=int(admin.id),
        new_primary_count=new_primary_count,
    )
