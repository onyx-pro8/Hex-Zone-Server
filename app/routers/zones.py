"""Router for Zone endpoints."""
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.h3_utils import has_h3_overlap, validate_h3_cell
from app.core.security import get_current_user
from app.crud import owner as owner_crud
from app.crud import zone as zone_crud
from app.database import get_db
from app.models.owner import Owner
from app.models.zone import Zone, ZoneType
from app.services.access_policy import visible_owner_ids, visible_zone_owner_ids
from app.services.account_type_policy import has_system_access
from app.services.communal_zone_service import (
    apply_communal_ids_to_config,
    assert_communal_ids_attachable,
    assert_may_generate_communal_id,
    assign_communal_id,
    extract_communal_ids_from_config,
    find_zones_by_communal_id,
    generate_communal_reference,
    is_valid_reference_format,
    list_public_communal_ids,
    list_public_defining_zones,
    list_zones_shared_into_network,
    normalize_reference_id,
    register_communal_id,
    add_communal_membership,
    community_is_held_as_primary_zone,
    community_join_cost,
    list_joined_community_slots,
    remove_communal_membership,
    registry_communal_id_taken,
    resolution_to_response_payload as communal_resolution_to_response_payload,
    resolve_communal_reference,
    zone_eligible_for_communal_assignment,
)
from app.services.geospatial_service import (
    DynamicZoneResolution,
    resolve_dynamic_zone_cluster,
)
from app.services.government_zone_service import (
    is_valid_local_code_format,
    normalize_local_area_code,
    resolution_to_response_payload as government_resolution_to_response_payload,
    resolve_government_local_code,
)
from app.services.zone_policy import (
    account_owner_ids_for_policy,
    capabilities_for_owner,
    ensure_unique_zone_name,
    ensure_zone_delete_allowed,
    ensure_zone_edit_allowed,
    list_zones_visibility_filter,
    lock_creator_for_zone_policy,
    normalize_zone_name,
    apply_zone_tier_on_update,
    prepare_create_zone_policy,
    prepare_zone_tier_on_create,
    soft_delete_zone,
    zone_is_primary,
)
from app.services.zone_service import notify_zone_evictions

router = APIRouter(prefix="/zones", tags=["zones"])

CANONICAL_ZONE_TYPES = {
    "geofence",
    "grid",
    "communal_id",
    "government_local_code",
    "object",
    "emergency",
    "warn",
    "alert",
    "restricted",
    "proximity",
    "dynamic",
    "custom_1",
    "custom_2",
}

ZONE_TYPE_ALIASES = {
    "polygon": "geofence",
    "circle": "proximity",
    "custom_1": "communal_id",
    "custom_2": "government_local_code",
    "local_code": "government_local_code",
    "gov_local_code": "government_local_code",
    "warn": "grid",
    "alert": "grid",
    "restricted": "proximity",
    "emergency": "dynamic",
}

CANONICAL_TO_MODEL_ZONE_TYPE = {
    "geofence": ZoneType.GEOFENCE,
    "grid": ZoneType.ALERT,
    "communal_id": ZoneType.CUSTOM_1,
    "government_local_code": ZoneType.CUSTOM_2,
    "object": ZoneType.CUSTOM_2,
    "emergency": ZoneType.EMERGENCY,
    "warn": ZoneType.WARN,
    "alert": ZoneType.ALERT,
    "restricted": ZoneType.RESTRICTED,
    "proximity": ZoneType.RESTRICTED,
    "dynamic": ZoneType.EMERGENCY,
    "custom_1": ZoneType.CUSTOM_1,
    "custom_2": ZoneType.CUSTOM_2,
}

MODEL_TO_CANONICAL_ZONE_TYPE = {
    ZoneType.GEOFENCE: "geofence",
    ZoneType.WARN: "grid",
    ZoneType.ALERT: "grid",
    ZoneType.RESTRICTED: "proximity",
    ZoneType.EMERGENCY: "dynamic",
    ZoneType.CUSTOM_1: "communal_id",
    ZoneType.CUSTOM_2: "government_local_code",
}


class ZoneContractCreate(BaseModel):
    """Create payload for aligned zone contract."""

    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={
            "examples": [
                {
                    "name": "create geofence",
                    "type": "geofence",
                    "geometry": {
                        "geo_fence_polygon": {
                            "type": "Polygon",
                            "coordinates": [[[106.8, -6.2], [106.9, -6.2], [106.9, -6.3], [106.8, -6.2]]],
                        }
                    },
                    "config": {"h3_cells": ["8928308280fffff"]},
                },
                {
                    "name": "create proximity with multi centers",
                    "type": "proximity",
                    "geometry": {
                        "center": {"latitude": -6.2001, "longitude": 106.8167},
                        "centers": [
                            {"latitude": -6.2001, "longitude": 106.8167},
                            {"latitude": -6.2020, "longitude": 106.8180},
                        ],
                    },
                    "config": {"radius_meters": 120},
                },
                {
                    "name": "create custom_1",
                    "type": "custom_1",
                    "geometry": {},
                    "config": {"communal_id": "COMM-77"},
                },
            ]
        },
    )

    name: str = Field(..., min_length=1, max_length=255)
    type: Optional[str] = None
    zone_type: Optional[str] = None
    geometry: Optional[dict[str, Any]] = None
    config: Optional[dict[str, Any]] = None
    h3_cells: Optional[list[str]] = None
    geo_fence_polygon: Optional[dict[str, Any]] = None
    zone_id: Optional[str] = None
    is_primary: Optional[bool] = Field(
        default=None,
        description=(
            "Administrators may choose primary vs secondary when both slots remain. "
            "Members must omit or set false (secondary only)."
        ),
    )


class ZoneContractUpdate(BaseModel):
    """Update payload for aligned zone contract."""

    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={
            "examples": [
                {
                    "type": "dynamic",
                    "geometry": {
                        "center": {"latitude": -6.2001, "longitude": 106.8167},
                        "centers": [
                            {"latitude": -6.2001, "longitude": 106.8167},
                            {"latitude": -6.2020, "longitude": 106.8180},
                        ],
                    },
                    "config": {"min_radius_meters": 50, "max_radius_meters": 250},
                }
            ]
        },
    )

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    type: Optional[str] = None
    zone_type: Optional[str] = None
    geometry: Optional[dict[str, Any]] = None
    config: Optional[dict[str, Any]] = None
    h3_cells: Optional[list[str]] = None
    geo_fence_polygon: Optional[dict[str, Any]] = None
    is_primary: Optional[bool] = Field(
        default=None,
        description="Administrators may switch an existing zone between primary and secondary.",
    )


class EvictedZoneInfoResponse(BaseModel):
    id: int
    name: str
    creator_id: int
    zone_id: str = ""


class ZoneContractResponse(BaseModel):
    """Canonical zone shape returned to frontend."""

    id: int
    zone_id: str
    owner_id: int
    creator_id: Optional[int] = None
    owner_name: Optional[str] = None
    name: str
    type: str
    geometry: dict[str, Any]
    config: dict[str, Any]
    is_primary: bool = False
    shared_via_communal: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    evicted_zones: Optional[list[EvictedZoneInfoResponse]] = None

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "id": 42,
                "zone_id": "ZONE-7A29",
                "owner_id": 9,
                "creator_id": 9,
                "owner_name": "Alex Rivera",
                "name": "Warehouse Perimeter",
                "type": "geofence",
                "is_primary": True,
                "geometry": {"geo_fence_polygon": {"type": "Polygon", "coordinates": [[[106.8, -6.2], [106.9, -6.2], [106.9, -6.3], [106.8, -6.2]]]}},
                "config": {"h3_cells": ["8928308280fffff"]},
                "created_at": "2026-04-23T09:00:00",
                "updated_at": "2026-04-23T09:10:00",
            }
        }
    )


class ZoneReferenceValidateRequest(BaseModel):
    zone_type: str = Field(description="communal_id (Type 2) or government_local_code (Type 3)")
    reference_id: Optional[str] = Field(
        default=None,
        max_length=128,
        description="Legacy short code, or auto-derived reference id for global addresses.",
    )
    address_mode: Optional[str] = Field(
        default=None,
        description="postal | street — global government local area (Type 3).",
    )
    postal_code: Optional[str] = Field(default=None, max_length=32)
    city: Optional[str] = Field(default=None, max_length=120)
    country: Optional[str] = Field(default=None, max_length=120)
    street: Optional[str] = Field(default=None, max_length=200)
    street_number: Optional[str] = Field(default=None, max_length=32)

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "zone_type": "communal_id",
                    "reference_id": "COMM-77",
                },
                {
                    "zone_type": "government_local_code",
                    "address_mode": "postal",
                    "postal_code": "M5H 2N2",
                    "city": "Toronto",
                    "country": "Canada",
                },
                {
                    "zone_type": "government_local_code",
                    "address_mode": "street",
                    "street": "Queen Street West",
                    "street_number": "100",
                    "postal_code": "M5H 2N2",
                    "city": "Toronto",
                    "country": "Canada",
                },
            ]
        }
    )


class CommunalZoneSummary(BaseModel):
    id: int
    zone_id: str
    name: str
    type: str
    owner_id: int
    owner_name: Optional[str] = None
    communal_id: Optional[str] = None
    is_public: bool = True


class ZoneReferenceValidateResponse(BaseModel):
    valid: bool
    zone_type: str
    reference_id: str
    display_name: Optional[str] = None
    geometry: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    h3_cells: list[str] = Field(default_factory=list)
    source: Optional[str] = None
    message: Optional[str] = None
    exists: Optional[bool] = None
    zones: list[CommunalZoneSummary] = Field(default_factory=list)


class CommunalIdListItem(BaseModel):
    reference_id: str
    creator_id: Optional[int] = None
    creator_name: Optional[str] = None
    creator_broadcast_name: Optional[str] = None
    network_id: str
    zone_count: int = 0
    created_at: Optional[str] = None


class ZoneReferenceGenerateRequest(BaseModel):
    zone_type: str = Field(default="communal_id")
    reference_id: Optional[str] = Field(
        default=None,
        max_length=32,
        description="Optional Communal ID to register. When omitted, a new unique ID is minted.",
    )
    persist: bool = Field(
        default=True,
        description=(
            "When true, register the ID for this admin's network. "
            "When false, only mint a unique candidate without saving."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"zone_type": "communal_id", "persist": True}
        }
    )


class AssignCommunalRequest(BaseModel):
    communal_id: str = Field(..., min_length=3, max_length=32)
    zone_ids: list[int] = Field(..., min_length=1, description="Zone DB record ids")
    is_public: Optional[bool] = True

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "communal_id": "COMM-ABC123",
                "zone_ids": [12, 15],
                "is_public": True,
            }
        }
    )


class AssignCommunalResponse(BaseModel):
    communal_id: str
    updated: list[ZoneContractResponse]
    message: str


class ZoneCapabilitiesResponse(BaseModel):
    role: str
    can_create_zone: bool
    remaining_total: int
    remaining_for_role: int
    max_total: int
    reserved_for_standard_users: int
    reason: Optional[str] = None
    admin_primary_count: int = 0
    max_primary: int = 2
    next_zone_is_primary: bool = False
    member_secondary_limit: int = 1
    can_create_primary: bool = False
    can_create_secondary: bool = False
    own_zone_count: int = 0
    joined_community_count: int = 0
    # Zones the joined communities count as in the total (1 per zone each has).
    joined_zone_count: int = 0
    # Primary zones in use and free; each zone of a joined community is 1.
    primary_slots_used: int = 0
    remaining_primary: int = 0


class _DynamicResolvedCenter(BaseModel):
    latitude: float
    longitude: float


class DynamicZonePreviewRequest(BaseModel):
    """Inputs for live dynamic-zone resolution.

    The server scans active members of the caller's `zone_id`, picks the
    tightest cluster of `target_user_count` nearest users whose smallest
    enclosing circle radius is `<= max_radius_meters`, clamps that radius into
    `[min_radius_meters, max_radius_meters]`, and returns the resolved center
    and matched users. No client-supplied center.
    """

    target_user_count: int = Field(..., ge=1, le=500)
    min_radius_meters: float = Field(..., gt=0)
    max_radius_meters: float = Field(..., gt=0)
    include_self: bool = Field(
        default=True,
        description="Include the caller's own location in the candidate population (default true).",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "target_user_count": 5,
                "min_radius_meters": 100,
                "max_radius_meters": 2000,
            }
        }
    )


class DynamicZonePreviewResponse(BaseModel):
    """Resolver output for live dynamic-zone preview.

    `infeasible=True` means no cluster meets the constraints; `reason` carries a
    user-facing message. `center` and `resolved_radius_meters` are populated
    when `infeasible=False`.
    """

    infeasible: bool
    reason: Optional[str] = None
    center: Optional[_DynamicResolvedCenter] = None
    resolved_radius_meters: Optional[float] = None
    tight_radius_meters: Optional[float] = None
    matched_user_count: int
    matched_owner_ids: list[int] = Field(default_factory=list)
    population_size: int
    target_user_count: int
    min_radius_meters: float
    max_radius_meters: float


def _normalize_zone_type(raw_type: Optional[str]) -> Optional[str]:
    if raw_type is None:
        return None
    normalized = str(raw_type).strip().lower()
    normalized = ZONE_TYPE_ALIASES.get(normalized, normalized)
    return normalized


def _extract_h3_cells(config: dict[str, Any]) -> list[str]:
    value = config.get("h3_cells")
    if value is None:
        value = config.get("h3Cells")
    if value is None:
        return []
    if not isinstance(value, list):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="config.h3_cells must be an array",
        )
    if any(not isinstance(cell, str) or not cell.strip() for cell in value):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="config.h3_cells must contain non-empty H3 strings",
        )
    return value


def _extract_geo_fence_polygon(geometry: dict[str, Any]) -> Optional[dict[str, Any]]:
    polygon = geometry.get("geo_fence_polygon")
    if polygon is not None and not isinstance(polygon, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="geometry.geo_fence_polygon must be an object",
        )
    return polygon


def _validate_zone_payload(zone_type: str, geometry: dict[str, Any], config: dict[str, Any]) -> None:
    h3_cells = _extract_h3_cells(config)
    if h3_cells:
        if any(not validate_h3_cell(cell) for cell in h3_cells):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid H3 cell id")
        if has_h3_overlap(h3_cells):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Overlapping H3 cells are not allowed across resolutions",
            )

    if zone_type in {"geofence", "grid", "warn", "alert", "restricted"}:
        polygon = _extract_geo_fence_polygon(geometry)
        if not polygon and not h3_cells:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "message": f"{zone_type} requires geometry.geo_fence_polygon or config.h3_cells",
                    "error_code": "ZONE_VALIDATION_FAILED",
                    "details": {"type": zone_type, "required_any_of": ["geometry.geo_fence_polygon", "config.h3_cells"]},
                },
            )
        return

    if zone_type == "proximity":
        center = geometry.get("center")
        if not isinstance(center, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="proximity requires geometry.center with latitude and longitude",
            )
        latitude = center.get("latitude")
        longitude = center.get("longitude")
        if not isinstance(latitude, (float, int)) or not isinstance(longitude, (float, int)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="proximity requires numeric geometry.center.latitude and geometry.center.longitude",
            )
        centers = geometry.get("centers")
        if centers is not None:
            if not isinstance(centers, list):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="proximity geometry.centers must be an array when provided",
                )
            for idx, item in enumerate(centers):
                if not isinstance(item, dict) or not isinstance(item.get("latitude"), (float, int)) or not isinstance(item.get("longitude"), (float, int)):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"proximity geometry.centers[{idx}] must include numeric latitude and longitude",
                    )
        radius = config.get("radius_meters")
        if not isinstance(radius, (float, int)) or radius <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="proximity requires config.radius_meters > 0",
            )
        return

    if zone_type == "dynamic":
        # Dynamic zones are described ENTIRELY by config: target_user_count,
        # min_radius_meters, max_radius_meters. Geometry is server-derived from
        # the zone's active members (see _resolve_and_apply_dynamic_cluster).
        min_radius = config.get("min_radius_meters")
        max_radius = config.get("max_radius_meters")
        target_user_count = config.get("target_user_count")
        if not isinstance(min_radius, (float, int)) or isinstance(min_radius, bool) or min_radius <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="dynamic requires config.min_radius_meters > 0",
            )
        if not isinstance(max_radius, (float, int)) or isinstance(max_radius, bool) or max_radius < min_radius:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="dynamic requires config.max_radius_meters >= config.min_radius_meters",
            )
        if (
            not isinstance(target_user_count, int)
            or isinstance(target_user_count, bool)
            or target_user_count < 1
            or target_user_count > 500
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="dynamic requires config.target_user_count between 1 and 500",
            )
        return

    if zone_type in {"communal_id", "custom_1"}:
        # Communal is validate/generate only — zone rows of this type are rejected.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Communal does not create a zone. Generate or validate a Communal ID, "
                "then attach it when creating a primary zone."
            ),
        )

    if zone_type in {"government_local_code", "custom_2"}:
        local_code = config.get("local_code")
        if not isinstance(local_code, str) or not local_code.strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="government_local_code requires non-empty config.local_code",
            )
        return

    if zone_type == "object":
        object_id = config.get("object_id")
        if not isinstance(object_id, str) or not object_id.strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="object requires non-empty config.object_id",
            )
        radius = config.get("radius_meters")
        if not isinstance(radius, (float, int)) or radius <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="object requires config.radius_meters > 0",
            )
        center = geometry.get("center")
        if not isinstance(center, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="object requires geometry.center with latitude and longitude",
            )
        latitude = center.get("latitude")
        longitude = center.get("longitude")
        if not isinstance(latitude, (float, int)) or not isinstance(longitude, (float, int)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="object requires numeric geometry.center.latitude and geometry.center.longitude",
            )
        return


def _normalize_payload(payload: dict[str, Any], partial: bool) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    if not partial or "name" in payload:
        name = payload.get("name")
        if not partial and not name:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="name is required")
        if name is not None:
            normalized["name"] = name

    incoming_type = payload.get("type") if payload.get("type") is not None else payload.get("zone_type")
    normalized_type = _normalize_zone_type(incoming_type)
    if normalized_type is not None:
        if normalized_type not in CANONICAL_ZONE_TYPES:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported zone type")
        normalized["type"] = normalized_type
    elif not partial:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="type or zone_type is required")

    geometry_supplied = "geometry" in payload or "geo_fence_polygon" in payload
    if geometry_supplied:
        geometry = payload.get("geometry")
        if geometry is None:
            geometry = {}
        if not isinstance(geometry, dict):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="geometry must be an object")
        if "geo_fence_polygon" in payload and "geo_fence_polygon" not in geometry:
            legacy_polygon = payload.get("geo_fence_polygon")
            if legacy_polygon is not None:
                if not isinstance(legacy_polygon, dict):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="geo_fence_polygon must be an object",
                    )
                geometry["geo_fence_polygon"] = legacy_polygon
        normalized["geometry"] = geometry
    elif not partial:
        normalized["geometry"] = {}

    config_supplied = "config" in payload or "h3_cells" in payload
    if config_supplied:
        config = payload.get("config")
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="config must be an object")
        if "h3Cells" in config and "h3_cells" not in config:
            config["h3_cells"] = config.get("h3Cells")
        if "h3_cells" in payload and "h3_cells" not in config:
            config["h3_cells"] = payload.get("h3_cells")
        normalized["config"] = config
    elif not partial:
        normalized["config"] = {}

    return normalized


def _owner_display_name(owner: Owner | None) -> str | None:
    if owner is None:
        return None
    label = (owner.message_display_name or "").strip()
    return label or None


def _merge_universal_primary_zones(db: Session, caller, zones: list) -> list:
    """Add primary zones shared with the caller through an approved universal access code."""
    from app.services.universal_access_service import universal_primary_zones

    already = {int(zone.id) for zone in zones}
    extra = universal_primary_zones(db, caller, already_ids=already)
    if not extra:
        return zones
    return [*zones, *extra]


def _owners_by_ids(db: Session, owner_ids: set[int]) -> dict[int, Owner]:
    ids = {int(oid) for oid in owner_ids if oid is not None}
    if not ids:
        return {}
    rows = db.query(Owner).filter(Owner.id.in_(tuple(ids))).all()
    return {int(row.id): row for row in rows}


def _serialize_zone(
    zone: Zone,
    *,
    db: Session | None = None,
    owners_by_id: dict[int, Owner] | None = None,
    shared_via_communal: bool = False,
) -> dict[str, Any]:
    params = zone.parameters if isinstance(zone.parameters, dict) else {}
    geometry = params.get("geometry") if isinstance(params.get("geometry"), dict) else {}
    config = params.get("config") if isinstance(params.get("config"), dict) else {}
    config = dict(config)

    if getattr(zone, "shared_via_universal", False):
        config["universal_access"] = True
    if "h3Cells" in config and "h3_cells" not in config:
        config["h3_cells"] = config["h3Cells"]
    if zone.h3_cells and "h3_cells" not in config:
        config["h3_cells"] = list(zone.h3_cells)

    polygon = zone.geo_fence_polygon if isinstance(zone.geo_fence_polygon, dict) else None
    if polygon and "geo_fence_polygon" not in geometry:
        geometry = dict(geometry)
        geometry["geo_fence_polygon"] = polygon

    zone_type = params.get("contractType")
    normalized_type = _normalize_zone_type(zone_type) if zone_type else None
    if not normalized_type:
        normalized_type = MODEL_TO_CANONICAL_ZONE_TYPE.get(zone.zone_type, "geofence")

    preferred_owner_id = (
        int(zone.creator_id) if zone.creator_id is not None else int(zone.owner_id)
    )
    names = owners_by_id
    if names is None and db is not None:
        lookup_ids = {int(zone.owner_id), preferred_owner_id}
        names = _owners_by_ids(db, lookup_ids)
    owner_name = _owner_display_name(names.get(preferred_owner_id)) if names else None

    return {
        "id": zone.id,
        "zone_id": zone.zone_id,
        "owner_id": zone.owner_id,
        "creator_id": zone.creator_id,
        "owner_name": owner_name,
        "name": zone.name,
        "type": normalized_type,
        "geometry": geometry if isinstance(geometry, dict) else {},
        "config": config if isinstance(config, dict) else {},
        "is_primary": zone_is_primary(zone),
        "shared_via_communal": bool(shared_via_communal),
        "created_at": zone.created_at.isoformat() if zone.created_at else None,
        "updated_at": zone.updated_at.isoformat() if zone.updated_at else None,
    }


def _serialize_zones(
    db: Session,
    zones: list[Zone],
    *,
    shared_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    owner_ids: set[int] = set()
    for zone in zones:
        owner_ids.add(int(zone.owner_id))
        if zone.creator_id is not None:
            owner_ids.add(int(zone.creator_id))
    owners = _owners_by_ids(db, owner_ids)
    marked = shared_ids or set()
    return [
        _serialize_zone(
            zone,
            owners_by_id=owners,
            shared_via_communal=int(zone.id) in marked,
        )
        for zone in zones
    ]


def _merge_communal_shared_zones(
    db: Session,
    caller: Owner,
    zones: list[Zone],
) -> tuple[list[Zone], set[int]]:
    """Append zones shared into this network via Communal IDs it owns."""
    if has_system_access(caller):
        return zones, set()
    shared = list_zones_shared_into_network(db, caller)
    if not shared:
        return zones, set()
    seen = {int(z.id) for z in zones}
    shared_ids: set[int] = set()
    merged = list(zones)
    for zone in shared:
        zid = int(zone.id)
        if zid in seen:
            # Already visible as a normal network zone — not "shared-in".
            continue
        seen.add(zid)
        shared_ids.add(zid)
        merged.append(zone)
    return merged, shared_ids


@router.post(
    "/",
    response_model=ZoneContractResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create zone",
    description="Create a canonical zone and accept legacy compatibility fields during transition.",
    responses={
        404: {
            "description": "Authenticated owner not found.",
        },
        403: {
            "description": "Forbidden create",
            "content": {
                "application/json": {
                    "example": {
                        "status": "error",
                        "message": "User can only configure Zone #2 and Zone #3",
                        "error_code": "HTTP_403",
                    }
                }
            },
        },
        422: {
            "description": "Validation failed",
            "content": {
                "application/json": {
                    "example": {
                        "status": "error",
                        "message": "proximity requires config.radius_meters > 0",
                        "error_code": "HTTP_422",
                    }
                }
            },
        },
        500: {
            "description": "Zone was created but could not be loaded for response.",
        },
    },
    response_description="Created zone in canonical response shape.",
)
async def create_zone(
    zone: ZoneContractCreate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new zone for the current owner."""
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )

    normalized = _normalize_payload(zone.model_dump(exclude_none=True), partial=False)

    capabilities = prepare_create_zone_policy(db, owner)
    is_primary, evicted = prepare_zone_tier_on_create(
        db,
        owner,
        capabilities=capabilities,
        requested_is_primary=zone.is_primary,
    )

    account_owner_ids = account_owner_ids_for_policy(db, owner)

    geometry = normalized.get("geometry", {})
    config = dict(normalized.get("config", {}) or {})
    zone_type = normalized["type"]

    requested_communal_ids = extract_communal_ids_from_config(config)
    validated_communal_ids = assert_communal_ids_attachable(
        db,
        owner,
        requested_communal_ids,
        is_primary=bool(is_primary),
    )
    config = apply_communal_ids_to_config(config, validated_communal_ids)

    normalized_name = normalize_zone_name(normalized["name"])
    ensure_unique_zone_name(db, account_owner_ids, normalized_name)
    _validate_zone_payload(zone_type, geometry, config)

    if zone_type == "dynamic":
        resolution = _resolve_dynamic_cluster_for_owner(
            db,
            owner,
            target_user_count=int(config["target_user_count"]),
            min_radius_meters=float(config["min_radius_meters"]),
            max_radius_meters=float(config["max_radius_meters"]),
            include_self=bool(config.get("include_self", True)),
        )
        _apply_dynamic_resolution_to_payload(geometry, config, resolution)

    model_zone_type = CANONICAL_TO_MODEL_ZONE_TYPE[zone_type]
    h3_cells = _extract_h3_cells(config)
    geo_fence_polygon = _extract_geo_fence_polygon(geometry)
    from app.services.zone_area import enforce_zone_area

    enforce_zone_area(
        db,
        owner,
        geometry=geometry,
        config=config,
        h3_cells=h3_cells,
    )

    # Defining zones are public by default so they can be shared via Communal IDs.
    if zone_type not in {"communal_id", "custom_1"}:
        if "is_public" not in config and "isPublic" not in config:
            config = dict(config)
            config["is_public"] = True

    db_zone = Zone(
        zone_id=zone.zone_id or owner.zone_id,
        owner_id=owner.id,
        creator_id=owner.id,
        zone_type=model_zone_type,
        name=normalized_name,
        is_primary=is_primary,
        parameters={
            "contractType": zone_type,
            "geometry": geometry,
            "config": config,
        },
        h3_cells=h3_cells,
        geo_fence_polygon=geo_fence_polygon,
    )
    db.add(db_zone)
    db.flush()
    db.commit()

    if evicted:
        await notify_zone_evictions(db, admin=owner, evicted=evicted)

    created_zone = zone_crud.get_zone_by_record_id_with_geojson(db, db_zone.id)
    if not created_zone:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to retrieve created zone")
    payload = _serialize_zone(created_zone, db=db)
    if evicted:
        payload["evicted_zones"] = [item.to_dict() for item in evicted]
    return ZoneContractResponse.model_validate(payload)


@router.get(
    "/",
    response_model=list[ZoneContractResponse],
    summary="List zones",
    description=(
        "List caller-visible zones in canonical shape. Network admins and members "
        "only receive zones in their own account (primary + own secondary). "
        "System administrators receive all zones."
    ),
    responses={
        403: {
            "description": "Forbidden access for requested owner_id.",
        },
        404: {
            "description": "Authenticated owner not found.",
        },
    },
    response_description="List of canonical zone objects visible to caller.",
)
async def list_zones(
    skip: int = Query(0, ge=0, description="Pagination offset."),
    limit: int = Query(100, ge=1, le=1000, description="Maximum number of zones to return."),
    owner_id: Optional[int] = Query(
        None,
        ge=1,
        description=(
            "Filter by owner record id. Allowed only when the requested owner is visible "
            "to the authenticated caller."
        ),
    ),
    zone_id: Optional[str] = Query(
        None,
        min_length=1,
        description=(
            "Filter by shared zone identifier (`zone.zone_id` string). "
            "When provided, returns all caller-visible entries with that shared id."
        ),
    ),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List zones, or all matching shared zone_id entries when provided."""
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )
    allowed_ids = set(visible_zone_owner_ids(db, caller))

    if zone_id is not None:
        zones = zone_crud.list_zones_by_zone_id_with_geojson(
            db,
            zone_id=zone_id,
            skip=skip,
            limit=limit,
        )
        zones = [zone for zone in zones if zone.owner_id in allowed_ids]
        visibility = list_zones_visibility_filter(caller)
        if visibility is not None:
            zones = [
                zone
                for zone in zones
                if zone_is_primary(zone) or int(zone.creator_id) == int(caller.id)
            ]
        zones, shared_ids = _merge_communal_shared_zones(db, caller, zones)
        zones = _merge_universal_primary_zones(db, caller, zones)
        return [
            ZoneContractResponse.model_validate(row)
            for row in _serialize_zones(db, zones, shared_ids=shared_ids)
        ]

    if owner_id is not None and owner_id not in allowed_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: cannot access another owner's zones",
        )

    target_owner_ids = [owner_id] if owner_id is not None else sorted(allowed_ids)
    zones = zone_crud.list_zones_with_geojson_for_owners(
        db,
        owner_ids=target_owner_ids,
        skip=skip,
        limit=limit,
    )
    visibility = list_zones_visibility_filter(caller)
    if visibility is not None:
        zones = [
            zone
            for zone in zones
            if zone_is_primary(zone) or int(zone.creator_id) == int(caller.id)
        ]

    # Network-scoped zones plus any zones shared into this network via Communal
    # IDs minted by this network's administrators (not counted toward quota).
    zones, shared_ids = _merge_communal_shared_zones(db, caller, zones)
    zones = _merge_universal_primary_zones(db, caller, zones)
    # System-admin compose already collapses communal copies of one zone.
    # The zones list used a wider query, so the same geometry appeared once
    # per subscriber. Use that compose set here too.
    if has_system_access(caller):
        from app.services.network_zone_propagation import dedupe_compose_zone_rows

        zones = dedupe_compose_zone_rows(zones)

    return [
        ZoneContractResponse.model_validate(row)
        for row in _serialize_zones(db, zones, shared_ids=shared_ids)
    ]


@router.get(
    "/capabilities",
    response_model=ZoneCapabilitiesResponse,
    summary="Get zone capabilities for caller",
    description="Expose role-aware zone creation capabilities for frontend UX decisions.",
)
async def get_zone_capabilities(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "Owner not found", "error_code": "OWNER_NOT_FOUND"},
        )
    return ZoneCapabilitiesResponse.model_validate(capabilities_for_owner(db, owner).to_dict())


class ZoneSizeLimitRule(BaseModel):
    account_type: str
    role: str
    each_zone_m2: Optional[float] = None
    each_unit: str = "km2"
    total_m2: Optional[float] = None
    total_unit: str = "km2"


class ZoneSizeLimitsUpdate(BaseModel):
    rules: list[ZoneSizeLimitRule]


@router.get("/area-budget", summary="Remaining zone area for this account")
async def get_zone_area_budget(
    exclude_zone_id: Optional[int] = Query(None, ge=1),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    from app.services.zone_area import budget_for

    payload = budget_for(db, owner, exclude_zone_id=exclude_zone_id)
    db.commit()
    return payload


@router.get("/area-limits", summary="Zone size limits for every account type and role")
async def get_zone_area_limits(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    from app.services.account_type_policy import has_system_access
    from app.services.zone_area import list_rules

    if not has_system_access(owner):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the system administrator can read zone size limits.",
        )
    payload = {"rules": list_rules(db)}
    db.commit()
    return payload


@router.put("/area-limits", summary="Set zone size limits per account type and role")
async def put_zone_area_limits(
    body: ZoneSizeLimitsUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    from app.services.zone_area import set_limits

    return set_limits(db, owner, rules=[rule.model_dump() for rule in body.rules])


def _resolve_dynamic_cluster_for_owner(
    db: Session,
    owner,
    *,
    target_user_count: int,
    min_radius_meters: float,
    max_radius_meters: float,
    include_self: bool,
) -> DynamicZoneResolution:
    """Run the cluster resolver against the active members of `owner.zone_id`."""
    exclude_ids: list[int] = [] if include_self else [owner.id]
    return resolve_dynamic_zone_cluster(
        db,
        zone_id=owner.zone_id,
        target_user_count=target_user_count,
        min_radius_meters=min_radius_meters,
        max_radius_meters=max_radius_meters,
        exclude_owner_ids=exclude_ids,
    )


def _apply_dynamic_resolution_to_payload(
    geometry: dict[str, Any],
    config: dict[str, Any],
    resolution: DynamicZoneResolution,
) -> None:
    """Stamp the resolved center/radius into the persisted payload.

    Geometry is fully overwritten so stale client values (centers[], circles[],
    etc.) never leak through. Config keeps the operator-supplied bounds and
    target count, plus mirrors the resolver outputs for downstream readers and
    point-in-zone checks that rely on `resolved_radius_meters`.
    """
    if resolution.infeasible or resolution.center_latitude is None or resolution.center_longitude is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": resolution.reason or "Dynamic zone cluster could not be resolved.",
                "error_code": "DYNAMIC_ZONE_INFEASIBLE",
                "details": {
                    "target_user_count": resolution.target_user_count,
                    "min_radius_meters": resolution.min_radius_meters,
                    "max_radius_meters": resolution.max_radius_meters,
                    "population_size": resolution.population_size,
                },
            },
        )
    geometry.clear()
    geometry["center"] = {
        "latitude": resolution.center_latitude,
        "longitude": resolution.center_longitude,
    }
    config["resolved_radius_meters"] = resolution.resolved_radius_meters
    config["tight_radius_meters"] = resolution.tight_radius_meters
    config["matched_owner_ids"] = list(resolution.matched_owner_ids)
    config["matched_user_count"] = len(resolution.matched_owner_ids)
    config["population_size"] = resolution.population_size


@router.post(
    "/dynamic/preview",
    response_model=DynamicZonePreviewResponse,
    summary="Preview dynamic zone resolution",
    description=(
        "Server picks the tightest cluster of `target_user_count` nearest active "
        "members of the caller's zone whose smallest enclosing circle fits within "
        "`[min_radius_meters, max_radius_meters]`. Returns the resolved center, "
        "radius, and matched users, or `infeasible=True` with a reason. Intended "
        "for live UI updates as the operator tunes the inputs."
    ),
)
async def preview_dynamic_zone(
    body: DynamicZonePreviewRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if body.max_radius_meters < body.min_radius_meters:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="max_radius_meters must be >= min_radius_meters",
        )

    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")

    resolution = _resolve_dynamic_cluster_for_owner(
        db,
        owner,
        target_user_count=body.target_user_count,
        min_radius_meters=body.min_radius_meters,
        max_radius_meters=body.max_radius_meters,
        include_self=body.include_self,
    )

    return DynamicZonePreviewResponse(
        infeasible=resolution.infeasible,
        reason=resolution.reason,
        center=(
            _DynamicResolvedCenter(
                latitude=resolution.center_latitude,
                longitude=resolution.center_longitude,
            )
            if resolution.center_latitude is not None and resolution.center_longitude is not None
            else None
        ),
        resolved_radius_meters=resolution.resolved_radius_meters,
        tight_radius_meters=resolution.tight_radius_meters,
        matched_user_count=len(resolution.matched_owner_ids),
        matched_owner_ids=resolution.matched_owner_ids,
        population_size=resolution.population_size,
        target_user_count=resolution.target_user_count,
        min_radius_meters=resolution.min_radius_meters,
        max_radius_meters=resolution.max_radius_meters,
    )


def _resolve_reference_zone_type(raw: str) -> str:
    normalized = _normalize_zone_type(raw)
    if normalized in {"communal_id", "custom_1"}:
        return "communal_id"
    if normalized in {"government_local_code", "custom_2"}:
        return "government_local_code"
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="zone_type must be communal_id or government_local_code",
    )


@router.post(
    "/validate-reference",
    response_model=ZoneReferenceValidateResponse,
    summary="Validate communal / government reference ID",
    description=(
        "Type 2–3: resolve a reference ID to zone geometry for map preview before save. "
        "Returns geo_fence_polygon and optional h3_cells."
    ),
)
async def validate_zone_reference(
    body: ZoneReferenceValidateRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")

    resolved_type = _resolve_reference_zone_type(body.zone_type)
    owner_ids = account_owner_ids_for_policy(db, owner)

    if resolved_type == "communal_id":
        reference_id = normalize_reference_id(body.reference_id or "")
        if not is_valid_reference_format(reference_id):
            return ZoneReferenceValidateResponse(
                valid=False,
                zone_type=resolved_type,
                reference_id=reference_id,
                exists=False,
                message="Reference ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
            )
        resolution = resolve_communal_reference(db, owner_ids, reference_id)
        if not resolution:
            return ZoneReferenceValidateResponse(
                valid=False,
                zone_type=resolved_type,
                reference_id=reference_id,
                exists=False,
                message="Communal ID not found. You can generate a new one.",
            )
        payload = communal_resolution_to_response_payload(resolution)
        matched_zones = resolution.get("zones") or []
        summaries: list[CommunalZoneSummary] = []
        if matched_zones:
            serialized = _serialize_zones(db, matched_zones)
            for row in serialized:
                cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
                summaries.append(
                    CommunalZoneSummary(
                        id=int(row["id"]),
                        zone_id=str(row["zone_id"]),
                        name=str(row["name"]),
                        type=str(row["type"]),
                        owner_id=int(row["owner_id"]),
                        owner_name=row.get("owner_name"),
                        communal_id=str(cfg.get("communal_id") or reference_id),
                        is_public=cfg.get("is_public", True) is not False,
                    )
                )
        payload["zones"] = [s.model_dump() for s in summaries]
        return ZoneReferenceValidateResponse.model_validate(payload)

    address_payload = {
        "address_mode": body.address_mode,
        "postal_code": body.postal_code,
        "city": body.city,
        "country": body.country,
        "street": body.street,
        "street_number": body.street_number,
    }
    has_global_address = bool(str(body.country or "").strip()) and (
        bool(str(body.postal_code or "").strip())
        or bool(str(body.city or "").strip())
        or bool(str(body.street or "").strip())
    )

    if has_global_address:
        from app.services.area_boundary_service import (
            boundary_lookup_status,
            parse_area_location_from_dict,
        )

        lookup_ok, lookup_reason = boundary_lookup_status()
        if not lookup_ok:
            return ZoneReferenceValidateResponse(
                valid=False,
                zone_type=resolved_type,
                reference_id="",
                message=(
                    "Area boundary lookup is disabled on the server. "
                    "Set BOUNDARY_LOOKUP_ENABLED=true and restart the API."
                ),
            )

        location = parse_area_location_from_dict(address_payload)
        ref_id = location.reference_id() if location else ""
        resolution = resolve_government_local_code(
            db,
            owner_ids,
            ref_id,
            address=address_payload,
        )
        if not resolution:
            from app.services.area_boundary_service import get_last_boundary_lookup_failure

            failure = get_last_boundary_lookup_failure()
            if failure == "boundary_lookup_disabled":
                detail = (
                    "Area boundary lookup is disabled on the server "
                    "(BOUNDARY_LOOKUP_ENABLED=false)."
                )
            elif failure.startswith("nominatim_unreachable") or failure.startswith(
                "photon_unreachable"
            ):
                detail = (
                    "The server could not reach geocoding services (OpenStreetMap/Photon). "
                    "Check outbound HTTPS from the API host or try again later."
                )
            elif failure.startswith("nominatim_http_"):
                detail = (
                    "OpenStreetMap rejected the boundary request (rate limit or blocked). "
                    "Wait a few seconds and try again."
                )
            else:
                detail = (
                    "Could not resolve this address to an area boundary. "
                    "Check postal code, city, and country (e.g. 00510, Helsinki, Finland)."
                )
            return ZoneReferenceValidateResponse(
                valid=False,
                zone_type=resolved_type,
                reference_id=ref_id,
                message=detail,
            )
        payload = government_resolution_to_response_payload(resolution)
        return ZoneReferenceValidateResponse.model_validate(payload)

    reference_raw = str(body.reference_id or "").strip()
    if not reference_raw:
        return ZoneReferenceValidateResponse(
            valid=False,
            zone_type=resolved_type,
            reference_id="",
            message=(
                "Provide postal code, city, and country — or street, postal code, "
                "city, and country."
            ),
        )

    local_code = normalize_local_area_code(reference_raw)
    if not is_valid_local_code_format(local_code):
        return ZoneReferenceValidateResponse(
            valid=False,
            zone_type=resolved_type,
            reference_id=local_code,
            message=(
                "Provide postal code, city, and country (global), "
                "or a legacy district code (e.g. ID-JK-3171)."
            ),
        )
    resolution = resolve_government_local_code(db, owner_ids, local_code)
    if not resolution:
        return ZoneReferenceValidateResponse(
            valid=False,
            zone_type=resolved_type,
            reference_id=local_code,
            message="Local area code could not be resolved.",
        )
    payload = government_resolution_to_response_payload(resolution)
    return ZoneReferenceValidateResponse.model_validate(payload)


@router.post(
    "/generate-reference",
    response_model=ZoneReferenceValidateResponse,
    summary="Generate or register a communal reference ID",
    description=(
        "Type 2: mint and/or register a public Communal ID for the admin's network. "
        "Use persist=false to preview a unique ID; Save with persist=true (or a "
        "reference_id) to register it."
    ),
)
async def generate_zone_reference(
    body: ZoneReferenceGenerateRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")

    resolved_type = _resolve_reference_zone_type(body.zone_type)
    if resolved_type != "communal_id":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Only communal_id generation is supported",
        )

    assert_may_generate_communal_id(owner)

    owner_ids = account_owner_ids_for_policy(db, owner)
    requested = normalize_reference_id(body.reference_id or "")
    if requested:
        if not is_valid_reference_format(requested):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Communal ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
            )
        registered = register_communal_id(db, owner, requested)
        db.commit()
        resolution = {
            "valid": True,
            "zone_type": "communal_id",
            "reference_id": registered,
            "display_name": registered,
            "geometry": {},
            "config": {"communal_id": registered, "communal_ids": [registered]},
            "h3_cells": [],
            "source": "generated",
            "exists": True,
            "message": f"Saved Communal ID {registered}.",
            "zones": [],
        }
        payload = communal_resolution_to_response_payload(resolution)
        payload["zones"] = []
        return ZoneReferenceValidateResponse.model_validate(payload)

    resolution = generate_communal_reference(db, owner_ids)
    reference_id = normalize_reference_id(resolution.get("reference_id") or "")
    if body.persist:
        registered = register_communal_id(db, owner, reference_id)
        db.commit()
        resolution["reference_id"] = registered
        resolution["config"] = {
            "communal_id": registered,
            "communal_ids": [registered],
        }
        resolution["exists"] = True
        resolution["message"] = f"Generated new Communal ID {registered}."
    else:
        resolution["exists"] = False
        resolution["message"] = (
            f"Candidate Communal ID {reference_id}. Tap Save to register it."
        )
    payload = communal_resolution_to_response_payload(resolution)
    payload["zones"] = []
    return ZoneReferenceValidateResponse.model_validate(payload)


@router.get(
    "/communal-ids/public",
    response_model=list[CommunalIdListItem],
    summary="List public Communal IDs (no auth)",
    description=(
        "Unauthenticated list of registered Communal IDs for Individual signup. "
        "Only IDs that already have at least one attached zone are returned."
    ),
)
async def list_communal_ids_public(db: Session = Depends(get_db)):
    rows = list_public_communal_ids(db, None)
    usable = [row for row in rows if int(row.get("zone_count") or 0) > 0]
    return [CommunalIdListItem.model_validate(row) for row in usable]


class CommunalPreviewMember(BaseModel):
    id: str
    name: str


class CommunalPreviewResponse(BaseModel):
    reference_id: str
    creator_id: Optional[int] = None
    creator_name: Optional[str] = None
    creator_broadcast_name: Optional[str] = None
    network_id: str = ""
    zone_count: int = 0
    zones: list[ZoneContractResponse]
    members: list[CommunalPreviewMember]


@router.get(
    "/communal-ids/{reference_id}/preview",
    response_model=CommunalPreviewResponse,
    summary="Public community preview",
    description=(
        "Unauthenticated view of a registered Communal ID: zone shapes and the "
        "creator's name. Member locations are not included."
    ),
)
async def preview_communal_id(
    reference_id: str = Path(..., min_length=3, max_length=32),
    db: Session = Depends(get_db),
):
    from app.services.member_service import list_communal_joined_members

    normalized = normalize_reference_id(reference_id)
    if not is_valid_reference_format(normalized):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Communal ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
        )
    registry = next(
        (
            row
            for row in list_public_communal_ids(db, None)
            if row.get("reference_id") == normalized
        ),
        None,
    )
    if registry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Communal ID {normalized} is not registered.",
        )
    matched = find_zones_by_communal_id(db, normalized)
    seen: set[int] = set()
    unique: list[Zone] = []
    for zone in matched:
        zid = int(zone.id)
        if zid in seen:
            continue
        seen.add(zid)
        unique.append(zone)
    members = [
        CommunalPreviewMember(id=str(row.get("id") or ""), name=str(row.get("name") or "Member"))
        for row in list_communal_joined_members(db, normalized)
        if str(row.get("id") or "").strip()
    ]
    return CommunalPreviewResponse(
        reference_id=normalized,
        creator_id=registry.get("creator_id"),
        creator_name=registry.get("creator_name"),
        creator_broadcast_name=registry.get("creator_broadcast_name"),
        network_id=str(registry.get("network_id") or ""),
        zone_count=int(registry.get("zone_count") or len(unique)),
        zones=[
            ZoneContractResponse.model_validate(row)
            for row in _serialize_zones(db, unique)
        ],
        members=members,
    )


@router.post(
    "/validate-reference/public",
    response_model=ZoneReferenceValidateResponse,
    summary="Validate Communal ID (no auth)",
    description="Unauthenticated Communal ID validation for Individual signup.",
)
async def validate_zone_reference_public(
    body: ZoneReferenceValidateRequest,
    db: Session = Depends(get_db),
):
    resolved_type = _resolve_reference_zone_type(body.zone_type)
    if resolved_type != "communal_id":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Public validation only supports communal_id",
        )
    reference_id = normalize_reference_id(body.reference_id or "")
    if not is_valid_reference_format(reference_id):
        return ZoneReferenceValidateResponse(
            valid=False,
            zone_type=resolved_type,
            reference_id=reference_id,
            exists=False,
            message="Reference ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
        )
    resolution = resolve_communal_reference(db, None, reference_id)
    if not resolution:
        return ZoneReferenceValidateResponse(
            valid=False,
            zone_type=resolved_type,
            reference_id=reference_id,
            exists=False,
            message="Communal ID not found.",
        )
    payload = communal_resolution_to_response_payload(resolution)
    matched_zones = resolution.get("zones") or []
    summaries: list[CommunalZoneSummary] = []
    if matched_zones:
        serialized = _serialize_zones(db, matched_zones)
        for row in serialized:
            cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
            summaries.append(
                CommunalZoneSummary(
                    id=int(row["id"]),
                    zone_id=str(row["zone_id"]),
                    name=str(row["name"]),
                    type=str(row["type"]),
                    owner_id=int(row["owner_id"]),
                    owner_name=row.get("owner_name"),
                    communal_id=str(cfg.get("communal_id") or reference_id),
                    is_public=cfg.get("is_public", True) is not False,
                )
            )
    payload["zones"] = [s.model_dump() for s in summaries]
    # Signup requires at least one zone under the ID.
    if not summaries:
        payload["valid"] = False
        payload["exists"] = bool(resolution.get("exists"))
        payload["message"] = (
            resolution.get("message")
            or "Communal ID has no zones yet. Choose one with zones attached."
        )
    return ZoneReferenceValidateResponse.model_validate(payload)


@router.get(
    "/communal-ids",
    response_model=list[CommunalIdListItem],
    summary="List all public Communal IDs",
    description=(
        "Returns every Communal ID in the public registry (all networks), "
        "including IDs that do not yet have any zones attached. "
        "Network administrators may attach any of these IDs to a primary zone."
    ),
)
async def list_communal_ids(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    rows = list_public_communal_ids(db, owner)
    return [CommunalIdListItem.model_validate(row) for row in rows]


@router.get(
    "/communal-ids/{reference_id}/zones",
    response_model=list[ZoneContractResponse],
    summary="List zones attached to a Communal ID",
    description=(
        "Returns every active zone tagged with this public Communal ID, "
        "including zones owned by other networks. The ID creator's network "
        "uses this to view and map shared-in zones."
    ),
)
async def list_zones_for_communal_id(
    reference_id: str = Path(..., min_length=3, max_length=32),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    normalized = normalize_reference_id(reference_id)
    if not is_valid_reference_format(normalized):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Communal ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
        )
    matched = find_zones_by_communal_id(db, normalized)
    # Deduplicate by record id while preserving order.
    seen: set[int] = set()
    unique: list[Zone] = []
    for zone in matched:
        zid = int(zone.id)
        if zid in seen:
            continue
        seen.add(zid)
        unique.append(zone)
    caller_network = str(getattr(owner, "zone_id", None) or "").strip()
    shared_ids = {
        int(zone.id)
        for zone in unique
        if str(getattr(zone, "zone_id", None) or "").strip() != caller_network
    }
    return [
        ZoneContractResponse.model_validate(row)
        for row in _serialize_zones(db, unique, shared_ids=shared_ids)
    ]


class CommunalMemberLocation(BaseModel):
    latitude: float
    longitude: float


class CommunalJoinedMemberResponse(BaseModel):
    id: str
    name: str
    broadcast_name: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    username: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    zone_id: Optional[str] = None
    role: Optional[str] = None
    account_type: Optional[str] = None
    active: bool = True
    online: bool = False
    avatar_url: Optional[str] = None
    communal_id: str
    location: Optional[CommunalMemberLocation] = None
    lastSeen: Optional[str] = None


@router.get(
    "/communal-ids/{reference_id}/members",
    response_model=list[CommunalJoinedMemberResponse],
    summary="List accounts that joined a Communal ID",
    description=(
        "Individuals that subscribed to this Communal ID at signup. "
        "`online` follows the live WebSocket presence used by MEMBER_PRESENCE."
    ),
)
async def list_members_for_communal_id(
    reference_id: str = Path(..., min_length=3, max_length=32),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    normalized = normalize_reference_id(reference_id)
    if not is_valid_reference_format(normalized):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Communal ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
        )
    from app.services.member_service import list_communal_joined_members

    return [
        CommunalJoinedMemberResponse.model_validate(row)
        for row in list_communal_joined_members(db, normalized)
    ]


class CommunalJoinResponse(BaseModel):
    communal_id: str
    already_joined: bool = False
    welcome_message: Optional[str] = None


def _communal_welcome_text(db: Session, owner: Owner, reference_id: str) -> str:
    from app.models import CommunalIdRegistry
    from app.services.member_join_welcome_service import render_member_join_welcome

    row = (
        db.query(CommunalIdRegistry)
        .filter(CommunalIdRegistry.reference_id == reference_id)
        .first()
    )
    template = None
    network = reference_id
    creator_id = int(getattr(row, "creator_id", 0) or 0) if row is not None else 0
    if creator_id:
        creator = db.get(Owner, creator_id)
        if creator is not None:
            configured = (getattr(creator, "member_join_welcome", None) or "").strip()
            template = configured or None
            network = (getattr(creator, "zone_id", None) or "").strip() or reference_id
    text = render_member_join_welcome(owner, network_name=network, template=template)
    broadcast = (getattr(owner, "broadcast_name", None) or "").strip()
    legal = f"{getattr(owner, 'first_name', '') or ''} {getattr(owner, 'last_name', '') or ''}".strip()
    if broadcast and legal and broadcast != legal:
        text = text.replace(legal, broadcast)
    return text


def _zones_text(count: int) -> str:
    return f"{count} zone{'' if count == 1 else 's'}"


def _community_join_refusal(
    caps, reference_id: str, primary_cost: int, total_cost: int
) -> dict[str, str] | None:
    """Which limit stops this join (primary zones or zone total), and what frees room.

    None when both limits have room for the community's zones.
    """
    total_short = total_cost > caps.remaining_total
    if primary_cost <= caps.remaining_primary:
        if not total_short:
            return None
        free = caps.remaining_total
        return {
            "error_code": "COMMUNITY_JOIN_ZONE_LIMIT",
            "message": (
                f"Zone limit reached: {reference_id} counts as {_zones_text(total_cost)}, "
                "1 for each of its zones not already on your Zones list, and "
                f"{free} of your {caps.max_total} zone slots {'is' if free == 1 else 'are'} "
                f"free. Delete a zone or leave a community to join {reference_id}."
            ),
        }
    free = caps.remaining_primary
    if caps.max_primary == 1:
        # An Individual's community becomes their one primary zone.
        message = (
            f"Primary zone limit reached: {reference_id} would be your primary zone, "
            "and your 1 primary zone is in use."
        )
    else:
        message = (
            f"Primary zone limit reached: {reference_id} counts as "
            f"{primary_cost} primary {'zone' if primary_cost == 1 else 'zones'}, "
            "1 for each of its zones not already on your Zones list, and "
            f"{free} of your {caps.max_primary} primary zones "
            f"{'is' if free == 1 else 'are'} free. Only primary zones carry a "
            "Communal ID."
        )
    steps: list[str] = []
    if caps.primary_slots_used > caps.admin_primary_count:
        steps.append("leave a community")
    is_network_admin = (caps.role or "").strip().lower() == "administrator" and caps.max_primary > 1
    if is_network_admin and caps.admin_primary_count:
        # A secondary zone still uses a zone slot, so when the total is short
        # too, only deleting a primary zone frees both.
        steps.append(
            "delete a primary zone" if total_short else "change a primary zone to secondary"
        )
    if steps:
        message += f" To make room, {' or '.join(steps)}."
    return {"error_code": "COMMUNITY_JOIN_PRIMARY_LIMIT", "message": message}


@router.post(
    "/communal-ids/{reference_id}/join",
    response_model=CommunalJoinResponse,
    summary="Join a public Communal ID",
    description=(
        "Subscribe the signed-in account to a registered Communal ID. "
        "Each Communal ID the account joins for the first time returns that "
        "community's welcome message, even when the account already belongs "
        "to other communities. Only primary zones carry a Communal ID, so a "
        "community from another network counts as 1 primary zone, and 1 zone "
        "of the total, for each of its zones. The join is refused (409) when "
        "too few primary slots are free (`COMMUNITY_JOIN_PRIMARY_LIMIT`) or "
        "too few zone slots are free (`COMMUNITY_JOIN_ZONE_LIMIT`)."
    ),
)
async def join_communal_id(
    reference_id: str = Path(..., min_length=3, max_length=32),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    normalized = normalize_reference_id(reference_id)
    if not is_valid_reference_format(normalized):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Communal ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
        )
    if not registry_communal_id_taken(db, normalized):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Communal ID {normalized} is not registered.",
        )
    cost = community_join_cost(db, owner, normalized)
    if cost is not None:
        lock_creator_for_zone_policy(db, int(owner.id))
        caps = capabilities_for_owner(db, owner)
        refusal = _community_join_refusal(caps, normalized, *cost)
        if refusal is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=refusal)
    is_new = add_communal_membership(db, owner, normalized)
    db.commit()
    db.refresh(owner)
    if not is_new:
        return CommunalJoinResponse(
            communal_id=normalized,
            already_joined=True,
            welcome_message=None,
        )
    # Joining a community does not join the account's own network, so the
    # welcome always comes from the community being joined: its creator's
    # template and network name. The network-join broadcast is not sent here.
    return CommunalJoinResponse(
        communal_id=normalized,
        already_joined=False,
        welcome_message=_communal_welcome_text(db, owner, normalized),
    )


class CommunalWelcomeResponse(BaseModel):
    communal_id: str
    joined: bool
    welcome_message: Optional[str] = None


@router.get(
    "/communal-ids/{reference_id}/welcome",
    response_model=CommunalWelcomeResponse,
    summary="The welcome message of a joined Communal ID",
    description=(
        "The same welcome message the join returned, so the website can show it "
        "each time the account picks this community, on any device. "
        "`welcome_message` is null when the account has not joined it."
    ),
)
async def communal_id_welcome(
    reference_id: str = Path(..., min_length=3, max_length=32),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.communal_zone_service import owner_has_joined_communal

    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    normalized = normalize_reference_id(reference_id)
    if not owner_has_joined_communal(db, owner, normalized):
        return CommunalWelcomeResponse(communal_id=normalized, joined=False)
    return CommunalWelcomeResponse(
        communal_id=normalized,
        joined=True,
        welcome_message=_communal_welcome_text(db, owner, normalized),
    )


class CommunalLeaveResponse(BaseModel):
    communal_id: str
    left: bool


@router.post(
    "/communal-ids/{reference_id}/leave",
    response_model=CommunalLeaveResponse,
    summary="Leave a joined Communal ID",
    description=(
        "Remove the signed-in account from a community it joined, which frees "
        "the primary zones and zone slots the community used. `left` is false "
        "when the account had not joined it. A community held as the account's calculated primary "
        "zone (chosen at sign-up) cannot be left here."
    ),
)
async def leave_communal_id(
    reference_id: str = Path(..., min_length=3, max_length=32),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    normalized = normalize_reference_id(reference_id)
    if not is_valid_reference_format(normalized):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Communal ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
        )
    if community_is_held_as_primary_zone(db, owner, normalized):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "COMMUNITY_IS_PRIMARY_ZONE",
                "message": (
                    f"{normalized} is your primary zone from sign-up, so it "
                    "cannot be left here."
                ),
            },
        )
    left = remove_communal_membership(db, owner, normalized)
    db.commit()
    return CommunalLeaveResponse(communal_id=normalized, left=left)


class JoinedCommunityResponse(BaseModel):
    communal_id: str
    counts_toward_limit: bool
    is_primary_slot: bool = False
    # Primary zones it counts as (and zones of the total when counts_toward_limit).
    counts_as_zones: int = 1
    network_id: Optional[str] = None
    creator_name: Optional[str] = None
    zone_count: int = 0
    zones: list[ZoneContractResponse] = Field(default_factory=list)


@router.get(
    "/joined-communities",
    response_model=list[JoinedCommunityResponse],
    summary="Communities the caller joined, with their zones",
    description=(
        "Only primary zones carry a Communal ID, so each community joined from "
        "another network counts as 1 primary zone for each zone it adds "
        "(`counts_as_zones`; 1 while it has no zones), and as many zones of "
        "the total when `counts_toward_limit`. `zones` lists the zones it adds, "
        "each zone once: a zone already on the caller's Zones list (its own, or "
        "shared into its network) or under an earlier community is not listed "
        "or counted again. `zone_count` is all the community's zones. A Solo "
        "Individual's community is their one primary zone; their first "
        "(`is_primary_slot`) uses no secondary slot. "
        "Communities from the caller's own network, and a community already "
        "held as the caller's calculated primary zone, are left out. "
        "Zones are view-only (`shared_via_communal`)."
    ),
)
async def list_joined_communities(
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.models import CommunalIdRegistry

    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    slots = list_joined_community_slots(db, owner)
    if not slots:
        return []
    registry = {
        normalize_reference_id(row.reference_id): row
        for row in db.query(CommunalIdRegistry)
        .filter(CommunalIdRegistry.reference_id.in_([slot.reference_id for slot in slots]))
        .all()
    }
    out: list[JoinedCommunityResponse] = []
    for slot in slots:
        # Each zone is listed once: under the first community that adds it, and
        # not at all when the caller already sees it (see list_joined_community_slots).
        adds = set(slot.zone_ids)
        seen: set[int] = set()
        zones: list[Zone] = []
        for zone in find_zones_by_communal_id(db, slot.reference_id):
            if int(zone.id) in seen:
                continue
            seen.add(int(zone.id))
            if int(zone.id) in adds:
                zones.append(zone)
        row = registry.get(slot.reference_id)
        creator = db.get(Owner, int(row.creator_id)) if row is not None else None
        creator_name = None
        if creator is not None:
            creator_name = (getattr(creator, "broadcast_name", None) or "").strip() or (
                f"{creator.first_name or ''} {creator.last_name or ''}".strip() or None
            )
        out.append(
            JoinedCommunityResponse(
                communal_id=slot.reference_id,
                counts_toward_limit=slot.counts_toward_limit,
                is_primary_slot=slot.is_primary_slot,
                counts_as_zones=slot.zones_counted,
                network_id=(row.network_id if row is not None else None),
                creator_name=creator_name,
                # All the community's zones; `zones` holds the ones it adds.
                zone_count=len(seen),
                zones=[
                    ZoneContractResponse.model_validate(item)
                    for item in _serialize_zones(
                        db, zones, shared_ids={int(zone.id) for zone in zones}
                    )
                ],
            )
        )
    return out


@router.get(
    "/public",
    response_model=list[ZoneContractResponse],
    summary="List network primary zones for Communal selection",
    description=(
        "List defining zones eligible for Communal ID assignment. "
        "Network admins and members receive only **primary** zones in their own "
        "network. Solo Individual accounts receive their own defining zones. "
        "System administrators receive all public defining zones. "
        "Not merged into GET /zones map/list."
    ),
)
async def list_public_zones(
    skip: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=500),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")
    zones = list_public_defining_zones(db, owner=owner, skip=skip, limit=limit)
    return [
        ZoneContractResponse.model_validate(row)
        for row in _serialize_zones(db, zones)
    ]


@router.post(
    "/assign-communal",
    response_model=AssignCommunalResponse,
    summary="Assign Communal ID to selected primary zones (admin)",
    description=(
        "Add a registered Communal ID onto one or more primary zones the admin "
        "may edit. Prefer attaching communal_ids when creating a primary zone."
    ),
)
async def assign_communal_to_zones(
    body: AssignCommunalRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Owner not found")

    assert_may_generate_communal_id(owner)
    reference_id = normalize_reference_id(body.communal_id)
    if not is_valid_reference_format(reference_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Communal ID must be 3–32 characters (letters, numbers, hyphen, underscore).",
        )
    assert_communal_ids_attachable(
        db, owner, [reference_id], is_primary=True
    )

    account_owner_ids = None
    if not has_system_access(owner):
        account_owner_ids = [int(oid) for oid in visible_zone_owner_ids(db, owner)]

    updated_rows: list[Zone] = []
    for record_id in body.zone_ids:
        target = zone_crud.get_zone_by_record_id_with_geojson(db, record_id)
        if not target:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Zone {record_id} not found",
            )
        if not zone_eligible_for_communal_assignment(
            owner, target, account_owner_ids=account_owner_ids
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "COMMUNAL_ZONE_FORBIDDEN",
                    "message": (
                        "Communal IDs can only be assigned to primary zones "
                        "in your network."
                    ),
                },
            )
        assign_communal_id(target, reference_id, is_public=body.is_public)
        updated_rows.append(target)

    db.flush()
    db.commit()

    refreshed: list[Zone] = []
    for zone in updated_rows:
        row = zone_crud.get_zone_by_record_id_with_geojson(db, zone.id)
        if row:
            refreshed.append(row)

    serialized = [
        ZoneContractResponse.model_validate(row)
        for row in _serialize_zones(db, refreshed)
    ]
    return AssignCommunalResponse(
        communal_id=reference_id,
        updated=serialized,
        message=f"Assigned {reference_id} to {len(serialized)} zone(s).",
    )


@router.get(
    "/{zone_id}",
    response_model=ZoneContractResponse,
    summary="Get zone by record ID",
    description="Return a single canonical zone by DB record id.",
    responses={
        403: {
            "description": "Forbidden access to requested zone.",
        },
        404: {
            "description": "Owner or zone not found.",
        },
        422: {
            "description": "Invalid zone id path parameter.",
        },
    },
    response_description="Canonical zone object for the requested DB record.",
)
async def get_zone(
    zone_id: int = Path(..., ge=1, description="Zone DB record id (`zone.id`)."),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get a single zone by DB record id for authenticated users."""
    caller = owner_crud.get_owner(db, current_user["user_id"])
    if not caller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )
    allowed_ids = set(visible_zone_owner_ids(db, caller))
    zone = zone_crud.get_zone_by_record_id_with_geojson(db, zone_id)
    if not zone:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "Zone not found", "error_code": "ZONE_NOT_FOUND"},
        )
    if zone.owner_id not in allowed_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"message": "Forbidden: cannot access this zone", "error_code": "ZONE_FORBIDDEN"},
        )
    return ZoneContractResponse.model_validate(_serialize_zone(zone, db=db))


@router.patch(
    "/{zone_id}",
    response_model=ZoneContractResponse,
    summary="Update zone",
    description="Patch canonical zone by DB record id.",
    responses={
        404: {
            "description": "Owner or zone not found.",
        },
        403: {
            "description": "Forbidden update",
            "content": {
                "application/json": {
                    "example": {
                        "status": "error",
                        "message": "Forbidden: users can edit only zones they created",
                        "error_code": "HTTP_403",
                    }
                }
            },
        },
        422: {
            "description": "Validation failed",
            "content": {
                "application/json": {
                    "example": {
                        "status": "error",
                        "message": "dynamic requires config.max_radius_meters >= config.min_radius_meters",
                        "error_code": "HTTP_422",
                    }
                }
            },
        },
        500: {
            "description": "Zone update was committed but could not be loaded for response.",
        },
    },
    response_description="Updated canonical zone object.",
)
async def update_zone(
    zone_update: ZoneContractUpdate,
    zone_id: int = Path(..., ge=1, description="Zone DB record id (`zone.id`)."),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update a zone by record id."""
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )

    target_zone = zone_crud.get_zone_by_record_id_with_geojson(db, zone_id)
    if not target_zone:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Zone not found",
        )

    ensure_zone_edit_allowed(owner, target_zone, db)

    provided = zone_update.model_dump(exclude_unset=True)
    if "is_primary" in provided:
        evicted = apply_zone_tier_on_update(
            db,
            owner,
            target_zone,
            requested_is_primary=bool(provided["is_primary"]),
        )
        if evicted:
            await notify_zone_evictions(db, admin=owner, evicted=evicted)

    normalized = _normalize_payload(zone_update.model_dump(exclude_none=True), partial=True)
    current = _serialize_zone(target_zone, db=db)
    merged = {
        "name": normalized.get("name", target_zone.name),
        "type": normalized.get("type", current["type"]),
        "geometry": normalized.get("geometry", current["geometry"]),
        "config": dict(normalized.get("config", current["config"]) or {}),
    }

    merged_primary = zone_is_primary(target_zone)
    requested_communal_ids = extract_communal_ids_from_config(merged["config"])
    config_patch = normalized.get("config") or {}
    if requested_communal_ids or "communal_id" in config_patch or "communal_ids" in config_patch:
        validated = assert_communal_ids_attachable(
            db,
            owner,
            requested_communal_ids,
            is_primary=bool(merged_primary),
        )
        merged["config"] = apply_communal_ids_to_config(merged["config"], validated)

    normalized_name = normalize_zone_name(merged["name"])
    zone_owner = owner_crud.get_owner(db, target_zone.owner_id)
    if zone_owner is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Zone owner not found",
        )
    owner_ids = account_owner_ids_for_policy(db, zone_owner)
    ensure_unique_zone_name(db, owner_ids, normalized_name, exclude_zone_record_id=target_zone.id)
    _validate_zone_payload(merged["type"], merged["geometry"], merged["config"])

    if merged["type"] == "dynamic":
        resolution = _resolve_dynamic_cluster_for_owner(
            db,
            owner,
            target_user_count=int(merged["config"]["target_user_count"]),
            min_radius_meters=float(merged["config"]["min_radius_meters"]),
            max_radius_meters=float(merged["config"]["max_radius_meters"]),
            include_self=bool(merged["config"].get("include_self", True)),
        )
        _apply_dynamic_resolution_to_payload(
            merged["geometry"], merged["config"], resolution
        )

    from app.services.zone_area import enforce_zone_area

    enforce_zone_area(
        db,
        zone_owner,
        geometry=merged["geometry"],
        config=merged["config"],
        h3_cells=_extract_h3_cells(merged["config"]),
        exclude_zone_id=target_zone.id,
    )

    target_zone.name = normalized_name
    target_zone.zone_type = CANONICAL_TO_MODEL_ZONE_TYPE[merged["type"]]
    target_zone.h3_cells = _extract_h3_cells(merged["config"])
    target_zone.geo_fence_polygon = _extract_geo_fence_polygon(merged["geometry"])
    target_zone.parameters = {
        "contractType": merged["type"],
        "geometry": merged["geometry"],
        "config": merged["config"],
    }

    db.flush()
    db.commit()
    updated_zone = zone_crud.get_zone_by_record_id_with_geojson(db, zone_id)
    if not updated_zone:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated zone",
        )
    return ZoneContractResponse.model_validate(_serialize_zone(updated_zone, db=db))


@router.delete(
    "/{zone_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete zone",
    description=(
        "Delete a zone by DB record id (`zone.id`). "
        "The zone owner may delete their zone; the account administrator may delete member zones."
    ),
    responses={
        403: {
            "description": "Caller is not allowed to delete this zone.",
        },
        404: {
            "description": "Owner or zone not found.",
        },
        422: {
            "description": "Invalid zone id path parameter.",
        },
    },
    response_description="Zone deleted successfully.",
)
async def delete_zone(
    zone_id: int = Path(..., ge=1, description="Zone DB record id (`zone.id`)."),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a zone by record id."""
    owner = owner_crud.get_owner(db, current_user["user_id"])
    if not owner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Owner not found",
        )

    target = zone_crud.get_zone_by_record_id_with_geojson(db, zone_id)
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Zone not found",
        )

    ensure_zone_delete_allowed(db, owner, target)
    if not bool(getattr(target, "active", True)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Zone not found",
        )
    soft_delete_zone(target)
    db.commit()
