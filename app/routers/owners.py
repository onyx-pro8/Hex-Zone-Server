"""Router for Owner/User endpoints."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.database import get_db
from app.schemas.schemas import (
    AccountTypeEnum,
    OwnerCreate,
    OwnerResponse,
    QRJoinOwnerResponse,
    OwnerUpdate,
    OwnerDetailResponse,
    OwnerListResponse,
    LoginRequest,
    TokenResponse,
    OwnerRoleEnum,
)
from app.crud import owner as owner_crud
from app.core.security import get_current_user, verify_password, create_access_token
from app.services.access_policy import (
    list_joinable_networks,
    messaging_visible_owner_ids,
    resolve_account_owner_id,
    visible_owner_ids,
)
from app.services.registration_code_service import (
    mint_registration_code,
    require_and_consume_admin_registration_code,
    resolve_organization_signup_tier_level,
)
from app.services.account_type_policy import (
    assert_account_type_allowed_for_public_registration,
    assert_account_type_change_allowed,
    assert_owner_may_edit_network_id,
    assert_role_change_allowed,
    coerce_individual_registration_role,
    is_individual_account_type,
    is_individual_pro_account_type,
    has_system_access,
    is_system_administrator,
)
from app.services.member_join_welcome_service import member_join_welcome_text
from app.services.avatar_upload_service import (
    avatar_bytes_and_media_type,
    prepare_avatar_image_bytes,
)
router = APIRouter(prefix="/owners", tags=["owners"])


def _normalize_owner_name(owner):
    if not owner.last_name:
        owner.last_name = owner.first_name or "User"
    return owner


@router.post(
    "/register",
    response_model=QRJoinOwnerResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register account",
    description=(
        "Create an administrator/user account from setup wizard inputs. "
        "Supports all account tiers and links user registrations to an account owner. "
        "Invited user members always receive Individual (Exclusive) features. "
        "Individual (exclusive) accounts always register as user role, use FREE "
        "registration, cannot invite members, and are their own account root. "
        "Administrators must include registration_code: echo GET /utils/registration-code "
        "(preferred) or GET /owners/registration-code, or use tier code FREE (stateless)."
    ),
    response_description="Registered account profile with API key",
    responses={
        status.HTTP_409_CONFLICT: {
            "description": "Email already registered.",
        },
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Registration validation failed (including invalid registration code rules).",
        },
    },
)
async def register_owner(
    owner: OwnerCreate,
    db: Session = Depends(get_db),
):
    """Register a new owner."""
    # Check if email already exists
    existing_owner = owner_crud.get_owner_by_email(db, owner.email)
    if existing_owner:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    # Individual accounts are always user-role account roots.
    from app.models import Owner as OwnerModel
    from app.models.owner import OwnerRole as ModelOwnerRole
    from app.services.account_type_policy import account_type_for_invited_member

    coerced_role = coerce_individual_registration_role(
        owner.account_type.value,
        ModelOwnerRole(owner.role.value),
    )
    owner.role = OwnerRoleEnum(coerced_role.value)
    assert_account_type_allowed_for_public_registration(
        owner.account_type.value,
        role=owner.role,
    )

    owner.zone_id = (owner.zone_id or "").strip()
    owner.account_owner_id = resolve_account_owner_id(
        db,
        role=owner.role.value,
        requested_account_owner_id=owner.account_owner_id,
        zone_id=owner.zone_id,
        account_type=owner.account_type.value,
        administrator_email=owner.administrator_email,
    )

    # Invited users inherit the Family or Organization account type and the
    # network ID of the administrator they joined.
    if owner.role == OwnerRoleEnum.USER and owner.account_owner_id is not None:
        administrator = db.get(OwnerModel, owner.account_owner_id)
        if administrator is not None:
            member_type = account_type_for_invited_member(administrator)
            owner.account_type = AccountTypeEnum(member_type.value)
            owner.role = OwnerRoleEnum.USER
            canonical = str(administrator.zone_id or "").strip()
            if canonical:
                owner.zone_id = canonical

    preallocated_api_key: str | None = None
    if owner.role == OwnerRoleEnum.ADMINISTRATOR:
        consumed = require_and_consume_admin_registration_code(
            db,
            owner.registration_code,
            registration_email=owner.email,
            account_type=owner.account_type.value,
        )
        preallocated_api_key = consumed.api_key
        if owner.account_type == AccountTypeEnum.ENHANCED_PLUS:
            owner.tier_level = resolve_organization_signup_tier_level(
                code_tier_level=consumed.tier_level,
                requested_tier_level=owner.tier_level,
            )
        else:
            owner.tier_level = None

    db_owner = owner_crud.create_owner(db, owner, api_key=preallocated_api_key)
    db.commit()

    from app.services.email_service import deliver_registration_welcome

    deliver_registration_welcome(
        to_email=str(db_owner.email or ""),
        first_name=str(db_owner.first_name or ""),
    )

    # Only the new member sees the welcome; nothing is broadcast to the network.
    welcome = member_join_welcome_text(db, db_owner) if owner.role == OwnerRoleEnum.USER else None

    return QRJoinOwnerResponse(
        **OwnerResponse.model_validate(_normalize_owner_name(db_owner)).model_dump(),
        join_welcome_message=welcome,
    )


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Login",
    description="Authenticate with email and password and return bearer token.",
    response_description="JWT access token and owner id",
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "Invalid email or password.",
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "Account is inactive or expired.",
        },
    },
)
async def login(
    credentials: LoginRequest,
    db: Session = Depends(get_db),
):
    """Login with email and password."""
    owner = owner_crud.get_owner_by_email(db, credentials.email)
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )
    
    if not verify_password(credentials.password, owner.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )
    
    if not owner.active or owner.expired:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive or expired",
        )
    
    access_token = create_access_token(data={"sub": str(owner.id)})
    
    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        owner_id=owner.id,
    )


@router.get(
    "/registration-code",
    summary="Issue registration code (owners alias)",
    description=(
        "Same as GET /utils/registration-code: public, unauthenticated, returns a single-use "
        "registration code for administrator signup. Prefer /utils/registration-code when available."
    ),
    deprecated=True,
    response_description="Single-use registration code payload.",
)
async def issue_owners_registration_code(db: Session = Depends(get_db)):
    code = mint_registration_code(db)
    db.commit()
    return {"registration_code": code}


class JoinableNetworkItem(BaseModel):
    network_id: str
    account_type: str = ""
    label: str = ""
    administrator_count: int = Field(ge=1)


@router.get(
    "/networks/public",
    response_model=list[JoinableNetworkItem],
    summary="List networks a new user can join",
    description=(
        "Unauthenticated list of Network IDs whose administrator can still accept "
        "a member. Pass account_type to return only administrators on that same plan. "
        "Does not include administrator emails."
    ),
)
async def list_public_joinable_networks(
    account_type: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    return [
        JoinableNetworkItem.model_validate(row)
        for row in list_joinable_networks(db, account_type=account_type)
    ]


@router.get(
    "/me",
    response_model=OwnerDetailResponse,
    summary="Get current owner profile",
    response_description="Authenticated owner with caller-visible zones and devices",
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "Authenticated owner was not found.",
        },
    },
)
async def get_current_owner(
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get current authenticated owner."""
    from app.services.avatar_upload_service import client_avatar_url

    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )
    from app.services.communal_zone_service import assign_owner_communal_id

    prior = getattr(owner, "communal_id", None)
    assign_owner_communal_id(db, owner)
    from app.services.username_service import ensure_owner_username

    prior_username = (getattr(owner, "username", None) or "").strip()
    ensure_owner_username(db, owner)
    if (
        getattr(owner, "communal_id", None) != prior
        or (getattr(owner, "username", None) or "").strip() != prior_username
    ):
        db.commit()
        db.refresh(owner)
    from app.services.communal_zone_service import list_joined_communal_ids

    payload = OwnerDetailResponse.model_validate(_normalize_owner_name(owner)).model_dump()
    payload["avatar_url"] = client_avatar_url(
        str(request.base_url), owner.id, getattr(owner, "avatar_url", None)
    )
    payload["joined_communal_ids"] = list_joined_communal_ids(db, owner)
    return OwnerDetailResponse(**payload)


@router.get(
    "/{owner_id}/avatar",
    summary="Get owner avatar image",
    description="Returns the owner's profile image bytes (or redirects to an external avatar URL).",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Avatar not found."},
        status.HTTP_403_FORBIDDEN: {"description": "Not authorized to view this avatar."},
    },
)
async def get_owner_avatar(
    owner_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Caller not found")
    # Authenticated members may load any profile avatar for inbox display.
    owner = owner_crud.get_owner(db, owner_id)
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    raw = (getattr(owner, "avatar_url", None) or "").strip()
    if not raw:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar not found")
    # Proxy external hosts (e.g. Catbox) so mobile auth-fetch gets image bytes
    # instead of relying on RN Image loading third-party URLs.
    if raw.startswith("http://") or raw.startswith("https://"):
        import httpx

        try:
            async with httpx.AsyncClient(
                timeout=20.0,
                follow_redirects=True,
                headers={"User-Agent": "SafeZonePatrol/1.0 (+avatar-fetch)"},
            ) as client:
                upstream = await client.get(raw)
                upstream.raise_for_status()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Avatar not found",
            ) from None
        data, media_type = prepare_avatar_image_bytes(upstream.content)
        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=60"},
        )
    decoded = avatar_bytes_and_media_type(raw)
    if not decoded:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar not found")
    data, media_type = decoded
    return Response(
        content=data,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=60"},
    )


@router.get(
    "/network-admins",
    response_model=list[OwnerListResponse],
    summary="List network administrators on every network",
    description=(
        "System administrator only. Returns every administrator who is not the "
        "system administrator, across family, Enhanced, and Organization networks."
    ),
)
async def list_network_admins(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Caller not found")
    if not has_system_access(caller):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the system administrator can list network administrators.",
        )
    from app.models.owner import Owner, OwnerRole

    rows = (
        db.query(Owner)
        .filter(Owner.role == OwnerRole.ADMINISTRATOR)
        .order_by(Owner.id.asc())
        .all()
    )
    visible = [row for row in rows if not is_system_administrator(row)]
    return [OwnerListResponse.model_validate(row) for row in visible]


class PlatformStaffRoleUpdate(BaseModel):
    """Grant or remove Technical Support. Only the system administrator may call this."""

    role: str = Field(..., description="technical_support or none")


@router.get(
    "/technical-support",
    response_model=list[OwnerListResponse],
    summary="List Technical Support accounts",
    description="System administrator only. Returns every account granted Technical Support.",
)
async def list_technical_support(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Caller not found")
    if not is_system_administrator(caller):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the system administrator can list Technical Support.",
        )
    from app.models.owner import Owner

    rows = (
        db.query(Owner)
        .filter(Owner.platform_staff_role == "technical_support")
        .order_by(Owner.id.asc())
        .all()
    )
    return [OwnerListResponse.model_validate(row) for row in rows]


@router.put(
    "/{owner_id}/platform-staff",
    response_model=OwnerListResponse,
    summary="Grant or remove Technical Support",
    description=(
        "System administrator only. technical_support makes the user a Private "
        "account on the system administrator's network id, with the same access "
        "and the role Technical Support. none restores the account from the grant."
    ),
)
async def set_platform_staff_role(
    owner_id: int,
    payload: PlatformStaffRoleUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.platform_staff_service import (
        grant_technical_support,
        revoke_technical_support,
    )

    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Caller not found")
    target = owner_crud.get_owner(db, owner_id)
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    requested = str(payload.role or "").strip().lower().replace("-", "_").replace(" ", "_")
    from app.services.account_type_policy import is_technical_support

    previous_permission = (
        "Technical Support" if is_technical_support(target) else "No extra permission"
    )
    if requested == "technical_support":
        updated = grant_technical_support(db, caller, target)
    elif requested == "none":
        updated = revoke_technical_support(db, caller, target)
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="role must be technical_support or none",
        )
    from app.services.account_type_policy import is_technical_support as _is_staff
    from app.services.settings_change_notice import notify_settings_change

    notify_settings_change(
        db,
        actor=caller,
        account=updated,
        area="Account settings · Permission",
        changes=[
            (
                "Permission",
                previous_permission,
                "Technical Support" if _is_staff(updated) else "No extra permission",
            )
        ],
    )
    return OwnerListResponse.model_validate(updated)


@router.get(
    "/{owner_id}",
    response_model=OwnerDetailResponse,
    summary="Get owner by id",
    description="Get a profile only if it is visible under caller account visibility rules.",
    responses={
        status.HTTP_403_FORBIDDEN: {
            "description": "Not authorized to view the requested owner.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Caller or requested owner was not found.",
        },
    },
    response_description="Requested owner profile.",
)
async def get_owner(
    owner_id: int,
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get an owner by ID (requires authentication)."""
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Caller not found",
        )
    allowed_ids = visible_owner_ids(db, caller, include_inactive=True)
    if owner_id not in allowed_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to view this owner",
        )

    owner = owner_crud.get_owner(db, owner_id)
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )
    from app.services.avatar_upload_service import client_avatar_url

    payload = OwnerDetailResponse.model_validate(_normalize_owner_name(owner)).model_dump()
    payload["avatar_url"] = client_avatar_url(
        str(request.base_url), owner.id, getattr(owner, "avatar_url", None)
    )
    return OwnerDetailResponse(**payload)


@router.get(
    "/",
    response_model=list[OwnerListResponse],
    summary="List visible owners",
    description=(
        "List owners visible to caller by account policy. Administrators see all "
        "owners in their account; users see only themselves."
    ),
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "Authenticated caller was not found.",
        },
    },
    response_description="Caller-visible owner list.",
)
async def list_owners(
    skip: int = 0,
    limit: int = 100,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List caller-visible owners."""
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Caller not found",
        )

    allowed_ids = messaging_visible_owner_ids(db, caller, include_inactive=True)
    owners = owner_crud.list_owners(db, skip=skip, limit=limit)
    owners = [owner for owner in owners if owner.id in allowed_ids]
    return [OwnerListResponse.model_validate(_normalize_owner_name(owner)) for owner in owners]


@router.patch(
    "/{owner_id}",
    response_model=OwnerResponse,
    summary="Update owner profile",
    description=(
        "Update owner profile fields. Administrators may update linked users, including "
        "active status toggles. Non-administrator callers may update only their own profile "
        "and cannot change active state."
    ),
    responses={
        status.HTTP_403_FORBIDDEN: {
            "description": "Not authorized to update the requested owner.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Caller or requested owner was not found.",
        },
    },
    response_description="Updated owner profile.",
)
async def update_owner(
    owner_id: int,
    owner_update: OwnerUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update an owner."""
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Caller not found",
        )

    is_admin = caller.role.value == "administrator"
    if not is_admin and current_user["user_id"] != owner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to update this owner",
        )

    if owner_update.active is not None and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can change active status",
        )

    if owner_update.email is not None:
        # Login email is private; only the account owner (or a system admin) may change it.
        if current_user["user_id"] != owner_id and not has_system_access(caller):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to change this owner's email",
            )
        normalized_email = str(owner_update.email).strip().lower()
        existing = owner_crud.get_owner_by_email(db, normalized_email)
        if existing and existing.id != owner_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email is already in use",
            )

    if owner_update.username is not None:
        from app.services.username_service import (
            USERNAME_INFO_MESSAGE,
            is_username_available,
            normalize_username,
            validate_username_format,
        )

        normalized_username = normalize_username(str(owner_update.username))
        format_error = validate_username_format(normalized_username)
        if format_error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=format_error or USERNAME_INFO_MESSAGE,
            )
        if not is_username_available(
            db, normalized_username, exclude_owner_id=owner_id
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Username is already taken",
            )
        owner_update.username = normalized_username

    if owner_update.role is not None and not has_system_access(caller):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only system administrators may change user roles",
        )

    if owner_update.role is not None or owner_update.account_type is not None:
        target = owner_crud.get_owner(db, owner_id)
        if not target:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Owner not found",
            )
        effective_type = (
            owner_update.account_type.value
            if owner_update.account_type is not None
            else target.account_type.value
        )
        assert_role_change_allowed(
            caller=caller,
            account_type=effective_type,
            new_role=owner_update.role,
        )
        if owner_update.role is None and is_individual_account_type(effective_type):
            # Changing into Individual forces user role.
            from app.models.owner import OwnerRole as ModelOwnerRole
            from app.schemas.schemas import OwnerRoleEnum as SchemaOwnerRole

            if target.role != ModelOwnerRole.USER:
                owner_update.role = SchemaOwnerRole.USER
        if owner_update.role is None and is_individual_pro_account_type(effective_type):
            # Changing into Individual Pro forces administrator role.
            from app.models.owner import OwnerRole as ModelOwnerRole
            from app.schemas.schemas import OwnerRoleEnum as SchemaOwnerRole

            if target.role != ModelOwnerRole.ADMINISTRATOR:
                owner_update.role = SchemaOwnerRole.ADMINISTRATOR

    if owner_update.account_type is not None:
        target = owner_crud.get_owner(db, owner_id)
        if not target:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Owner not found",
            )
        assert_account_type_change_allowed(
            db,
            caller,
            target,
            owner_update.account_type.value,
        )

    if owner_update.zone_id is not None:
        target = owner_crud.get_owner(db, owner_id)
        if not target:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Owner not found",
            )
        if current_user["user_id"] != owner_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to update this owner's network ID",
            )
        assert_owner_may_edit_network_id(target)

    if is_admin and current_user["user_id"] != owner_id:
        allowed_ids = visible_owner_ids(db, caller, include_inactive=True)
        if owner_id not in allowed_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to update this owner",
            )

    target = owner_crud.get_owner(db, owner_id)
    profile_fields = {
        "first_name": "First name",
        "last_name": "Last name",
        "email": "Email",
        "username": "Username",
    }
    sent = owner_update.model_dump(exclude_unset=True)
    before_profile = {
        key: getattr(target, key, None) if target is not None else None
        for key in profile_fields
        if key in sent
    }
    before_avatar = bool(str(getattr(target, "avatar_url", "") or "").strip()) if target else False
    updated_owner = owner_crud.update_owner(db, owner_id, owner_update)
    if not updated_owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )
    
    db.commit()
    profile_changes: list[tuple[str, object, object]] = [
        (label, before_profile.get(key), getattr(updated_owner, key, None))
        for key, label in profile_fields.items()
        if key in sent
    ]
    if "avatar_url" in sent:
        profile_changes.append(
            (
                "Profile photo",
                "Set" if before_avatar else "(empty)",
                "Set" if str(updated_owner.avatar_url or "").strip() else "(empty)",
            )
        )
    from app.services.settings_change_notice import notify_settings_change

    notify_settings_change(
        db,
        actor=caller,
        account=updated_owner,
        area="User settings · Profile",
        changes=profile_changes,
    )
    return OwnerResponse.model_validate(_normalize_owner_name(updated_owner))


@router.delete(
    "/{owner_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete owner account",
    description="Delete the caller-owned account record.",
    responses={
        status.HTTP_403_FORBIDDEN: {
            "description": "Not authorized to delete this owner.",
        },
        status.HTTP_404_NOT_FOUND: {
            "description": "Owner not found.",
        },
    },
    response_description="Owner deleted successfully.",
)
async def delete_owner(
    owner_id: int,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete an owner."""
    if current_user["user_id"] != owner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to delete this owner",
        )
    
    deleted = owner_crud.delete_owner(db, owner_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )
    
    db.commit()
