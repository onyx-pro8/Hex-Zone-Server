"""Database connection and session management."""
import logging
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from app.core.config import settings

_db_url = settings.sqlalchemy_database_url
_engine_kwargs = {
    "echo": False,
    "future": True,
    "pool_pre_ping": True,
}

if _db_url.startswith("postgresql"):
    _engine_kwargs["connect_args"] = {"connect_timeout": 10}
    _engine_kwargs["pool_recycle"] = 270
    _engine_kwargs["pool_size"] = 5
    _engine_kwargs["max_overflow"] = 10

# Create sync engine
engine = create_engine(_db_url, **_engine_kwargs)

# Create session factory
session_maker = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)

# Base class for models
Base = declarative_base()
logger = logging.getLogger(__name__)


def get_db() -> Session:
    """Dependency: get database session."""
    db = session_maker()
    try:
        yield db
    finally:
        db.close()


def patch_owner_location_columns() -> None:
    """Ensure `owners.latitude / longitude / location_updated_at` exist.

    Runs in an isolated transaction so every Owner ORM query succeeds even when
    the longer `init_db()` migration block has not finished or failed part-way.
    Safe to call repeatedly (`IF NOT EXISTS`).

    A hard `lock_timeout` and `statement_timeout` protect the lifespan startup
    path: on rolling deploys the previous container can still hold a read lock
    on `owners`, which would block the `ACCESS EXCLUSIVE` lock required by
    `ALTER TABLE` indefinitely. With the timeout, the patch fails fast and is
    retried by the background `init_db()` worker once the old container exits.
    """
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        # Bound the worst case so we never block the FastAPI lifespan / Render
        # port-scan window. Postgres lock_timeout aborts the statement if we
        # cannot acquire the required lock within 5 s; statement_timeout caps
        # total runtime per statement at 8 s. Both are scoped to this
        # transaction via SET LOCAL.
        conn.execute(text("SET LOCAL lock_timeout = '5s';"))
        conn.execute(text("SET LOCAL statement_timeout = '8s';"))
        # On a fresh database `owners` does not exist yet; `create_all()` will
        # create it with these columns already present, so this patch (which only
        # back-fills columns onto an EXISTING table) has nothing to do.
        if conn.execute(text("SELECT to_regclass('public.owners')")).scalar() is None:
            return
        conn.execute(
            text("ALTER TABLE owners ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION;")
        )
        conn.execute(
            text("ALTER TABLE owners ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION;")
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS location_updated_at "
                "TIMESTAMP WITHOUT TIME ZONE;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS broadcast_name "
                "VARCHAR(255) NOT NULL DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS sn_webhook "
                "VARCHAR(255) NOT NULL DEFAULT '/alertname';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS sn_periodical_check_sec "
                "VARCHAR(32) NOT NULL DEFAULT '86400';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS sn_hid "
                "VARCHAR(255) NOT NULL DEFAULT '';"
            )
        )
        conn.execute(
            text("ALTER TABLE owners ADD COLUMN IF NOT EXISTS avatar_url TEXT;")
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS communal_id "
                "VARCHAR(32);"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS tier_level INTEGER;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS member_join_welcome "
                "TEXT NOT NULL DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS username "
                "VARCHAR(64) NOT NULL DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS platform_staff_role "
                "VARCHAR(32) NOT NULL DEFAULT 'none';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE owners ADD COLUMN IF NOT EXISTS platform_staff_prior TEXT;"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_owners_username_unique "
                "ON owners (username) "
                "WHERE username IS NOT NULL AND username <> '';"
            )
        )
        # Migrate any data from the now-removed owner_settings table into the
        # canonical owners columns, then drop it. Idempotent: the table is gone
        # after the first successful run.
        if conn.execute(text("SELECT to_regclass('public.owner_settings')")).scalar() is not None:
            conn.execute(
                text(
                    """
                    UPDATE owners o
                    SET broadcast_name = os.broadcast_name
                    FROM owner_settings os
                    WHERE o.id = os.owner_id
                      AND COALESCE(os.broadcast_name, '') <> ''
                      AND COALESCE(o.broadcast_name, '') = '';
                    """
                )
            )
            conn.execute(
                text(
                    """
                    UPDATE owners o
                    SET sn_webhook = COALESCE(NULLIF(os.sn_webhook, ''), o.sn_webhook),
                        sn_periodical_check_sec = COALESCE(
                            NULLIF(os.sn_periodical_check_sec, ''), o.sn_periodical_check_sec
                        )
                    FROM owner_settings os
                    WHERE o.id = os.owner_id;
                    """
                )
            )
            conn.execute(text("DROP TABLE IF EXISTS owner_settings;"))
        conn.execute(
            text(
                """
                UPDATE owners o
                SET latitude = ml.latitude,
                    longitude = ml.longitude,
                    location_updated_at = ml.updated_at
                FROM member_locations ml
                WHERE ml.owner_id = o.id
                  AND ml.latitude IS NOT NULL
                  AND ml.longitude IS NOT NULL
                  AND (o.latitude IS NULL OR o.longitude IS NULL);
                """
            )
        )
    logger.info("Owner location columns patch applied")


def patch_registration_code_email_columns() -> None:
    """Ensure `registration_codes.email/pricing_tier/tier_level/api_key` exist.

    Runs in an isolated transaction so the new POST /utils/registration-code/issue
    endpoint cannot 500 with `UndefinedColumn` while the long `init_db()` migration
    block is still running (or has rolled back due to an unrelated failure earlier
    in the block). Idempotent.
    """
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '5s';"))
        conn.execute(text("SET LOCAL statement_timeout = '8s';"))
        # Fresh database: `registration_codes` is created by `create_all()` with
        # these columns already present, so there is nothing to back-fill.
        if conn.execute(text("SELECT to_regclass('public.registration_codes')")).scalar() is None:
            return
        conn.execute(
            text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS email VARCHAR(255);")
        )
        conn.execute(
            text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS pricing_tier VARCHAR(32);")
        )
        conn.execute(
            text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS tier_level INTEGER;")
        )
        conn.execute(
            text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS api_key VARCHAR(255);")
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_registration_codes_email "
                "ON registration_codes (email);"
            )
        )
    logger.info("Registration code email/tier columns patch applied")


def patch_qr_registration_expires_nullable() -> None:
    """Allow never-expiring member-invite QR tokens on existing databases."""
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '5s';"))
        conn.execute(text("SET LOCAL statement_timeout = '8s';"))
        if conn.execute(text("SELECT to_regclass('public.qr_registrations')")).scalar() is None:
            return
        conn.execute(
            text("ALTER TABLE qr_registrations ALTER COLUMN expires_at DROP NOT NULL;")
        )
    logger.info("qr_registrations.expires_at nullable patch applied")


def patch_universal_access_zone_share_columns() -> None:
    """Allow zone-based universal access shares on existing databases."""
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '5s';"))
        conn.execute(text("SET LOCAL statement_timeout = '8s';"))
        if conn.execute(text("SELECT to_regclass('public.universal_access_requests')")).scalar() is None:
            return
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ADD COLUMN IF NOT EXISTS business_document TEXT NOT NULL DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ADD COLUMN IF NOT EXISTS zone_ids JSON NOT NULL DEFAULT '[]'::json;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ADD COLUMN IF NOT EXISTS request_kind VARCHAR(32) NOT NULL DEFAULT 'invite';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ALTER COLUMN photo_id SET DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ALTER COLUMN address SET DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ALTER COLUMN country SET DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ALTER COLUMN region SET DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_requests "
                "ALTER COLUMN city SET DEFAULT '';"
            )
        )
        if conn.execute(text("SELECT to_regclass('public.universal_access_credentials')")).scalar() is None:
            return
        conn.execute(
            text(
                "ALTER TABLE universal_access_credentials "
                "ADD COLUMN IF NOT EXISTS zone_ids JSON NOT NULL DEFAULT '[]'::json;"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_credentials "
                "ALTER COLUMN country SET DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_credentials "
                "ALTER COLUMN region SET DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_credentials "
                "ALTER COLUMN city SET DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE universal_access_credentials "
                "ADD COLUMN IF NOT EXISTS key_type VARCHAR(16) NOT NULL DEFAULT 'private';"
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS universal_access_activations (
                    id SERIAL PRIMARY KEY,
                    credential_id INTEGER NOT NULL
                        REFERENCES universal_access_credentials(id) ON DELETE CASCADE,
                    owner_id INTEGER NOT NULL REFERENCES owners(id) ON DELETE CASCADE,
                    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
                    CONSTRAINT uq_universal_access_activation UNIQUE (credential_id, owner_id)
                );
                """
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_universal_access_activations_credential_id "
                "ON universal_access_activations (credential_id);"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_universal_access_activations_owner_id "
                "ON universal_access_activations (owner_id);"
            )
        )
        # Private keys granted before selection existed stay on the member's zone list.
        conn.execute(
            text(
                """
                INSERT INTO universal_access_activations (credential_id, owner_id, created_at)
                SELECT c.id, c.member_id, NOW()
                FROM universal_access_credentials c
                WHERE c.enabled IS TRUE
                  AND (c.key_type = 'private' OR c.key_type IS NULL)
                  AND NOT EXISTS (
                    SELECT 1
                    FROM universal_access_activations a
                    WHERE a.credential_id = c.id
                      AND a.owner_id = c.member_id
                  );
                """
            )
        )
    logger.info("Universal access zone share columns patch applied")


def patch_qr_registration_communal_id_column() -> None:
    """Add pre-issued Communal ID column on member-invite QR tokens."""
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '5s';"))
        conn.execute(text("SET LOCAL statement_timeout = '8s';"))
        if conn.execute(text("SELECT to_regclass('public.qr_registrations')")).scalar() is None:
            return
        conn.execute(
            text(
                "ALTER TABLE qr_registrations ADD COLUMN IF NOT EXISTS communal_id "
                "VARCHAR(32);"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_qr_registrations_communal_id "
                "ON qr_registrations (communal_id);"
            )
        )
    logger.info("qr_registrations.communal_id column patch applied")


def patch_device_smart_home_columns() -> None:
    """Add per-device webhook, poll interval, and linked zone ids.

    Copies a legacy account webhook onto the hub that settings had selected,
    then links that hub to the owner's active zones so existing alarms keep
    flowing until the user edits the device.
    """
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '5s';"))
        conn.execute(text("SET LOCAL statement_timeout = '8s';"))
        if conn.execute(text("SELECT to_regclass('public.devices')")).scalar() is None:
            return
        conn.execute(
            text(
                "ALTER TABLE devices ADD COLUMN IF NOT EXISTS webhook "
                "TEXT NOT NULL DEFAULT '';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE devices ADD COLUMN IF NOT EXISTS periodical_check_sec "
                "VARCHAR(32) NOT NULL DEFAULT '86400';"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE devices ADD COLUMN IF NOT EXISTS zone_ids "
                "JSON NOT NULL DEFAULT '[]'::json;"
            )
        )
        conn.execute(
            text(
                """
                UPDATE devices d
                SET webhook = btrim(o.sn_webhook),
                    periodical_check_sec = COALESCE(
                        NULLIF(btrim(o.sn_periodical_check_sec), ''),
                        '86400'
                    )
                FROM owners o
                WHERE d.owner_id = o.id
                  AND upper(d.hid) LIKE 'DEV-%'
                  AND upper(d.hid) = upper(btrim(o.sn_hid))
                  AND btrim(COALESCE(d.webhook, '')) = ''
                  AND btrim(COALESCE(o.sn_webhook, '')) <> ''
                  AND btrim(o.sn_webhook) <> '/alertname';
                """
            )
        )
        conn.execute(
            text(
                """
                UPDATE devices d
                SET zone_ids = sub.ids
                FROM (
                    SELECT owner_id, json_agg(id) AS ids
                    FROM zones
                    WHERE active IS TRUE
                    GROUP BY owner_id
                ) sub
                WHERE d.owner_id = sub.owner_id
                  AND upper(d.hid) LIKE 'DEV-%'
                  AND btrim(COALESCE(d.webhook, '')) <> ''
                  AND (
                    d.zone_ids IS NULL
                    OR d.zone_ids::text IN ('[]', 'null')
                  );
                """
            )
        )
    logger.info("Device smart-home columns patch applied")


def init_db():
    """Initialize database tables."""
    import app.models  # noqa: F401

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis;"))
    # Critical: Owner ORM maps latitude/longitude; patch before any request path runs.
    patch_owner_location_columns()
    try:
        patch_device_smart_home_columns()
    except Exception as exc:
        logger.exception("Device smart-home columns patch failed: %s", exc)
    Base.metadata.create_all(bind=engine)
    try:
        patch_device_smart_home_columns()
    except Exception as exc:
        logger.exception("Device smart-home columns patch failed: %s", exc)
    try:
        patch_qr_registration_expires_nullable()
    except Exception as exc:
        logger.exception("QR registration expires_at nullable patch failed: %s", exc)
    try:
        patch_qr_registration_communal_id_column()
    except Exception as exc:
        logger.exception("QR registration communal_id column patch failed: %s", exc)
    try:
        patch_universal_access_zone_share_columns()
    except Exception as exc:
        logger.exception("Universal access zone share columns patch failed: %s", exc)

    if engine.dialect.name == "postgresql":
        # Quick-alert templates live in `messages` flagged with is_template.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS is_template "
                    "BOOLEAN NOT NULL DEFAULT FALSE;"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_messages_is_template "
                    "ON messages (is_template);"
                )
            )
        # Guest arrival copy: tiny transaction so ORM never hits UndefinedColumn if a later patch fails.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE guest_access_sessions ADD COLUMN IF NOT EXISTS arrival_guest_message_snapshot VARCHAR(500);"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS guest_access_zone_messages (
                        id SERIAL PRIMARY KEY,
                        zone_id VARCHAR(100) NOT NULL UNIQUE,
                        expected_arrival_message VARCHAR(500),
                        unexpected_arrival_message VARCHAR(500),
                        guest_pass_verified_message VARCHAR(500),
                        updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
                        updated_by_owner_id INTEGER REFERENCES owners(id) ON DELETE SET NULL
                    );
                    """
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_zone_messages_updated_by_owner_id "
                    "ON guest_access_zone_messages (updated_by_owner_id);"
                )
            )

        # Run critical compatibility patches in an isolated transaction first.
        # The broader migration block below can fail on legacy enum/type drift;
        # this ensures core columns used by active request paths still exist.
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE messages ADD COLUMN IF NOT EXISTS scope VARCHAR(16);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_messages_scope ON messages (scope);"))
            conn.execute(text("ALTER TABLE zone_message_events ADD COLUMN IF NOT EXISTS scope VARCHAR(16);"))
            conn.execute(text("ALTER TABLE zone_message_events ADD COLUMN IF NOT EXISTS receiver_id INTEGER;"))
            conn.execute(text("ALTER TABLE zone_message_events ADD COLUMN IF NOT EXISTS category VARCHAR(16);"))
            conn.execute(
                text(
                    "ALTER TABLE zone_message_events ADD COLUMN IF NOT EXISTS body JSONB DEFAULT '{}'::jsonb;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_sessions ADD COLUMN IF NOT EXISTS qr_token_id INTEGER;"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_sessions_qr_token_id ON guest_access_sessions (qr_token_id);"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_sessions ADD COLUMN IF NOT EXISTS access_revoked_at TIMESTAMP;"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_sessions_access_revoked_at "
                    "ON guest_access_sessions (access_revoked_at);"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_sessions ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_qr_tokens "
                    "ADD COLUMN IF NOT EXISTS is_primary BOOLEAN NOT NULL DEFAULT FALSE;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_qr_tokens "
                    "ADD COLUMN IF NOT EXISTS use_count INTEGER NOT NULL DEFAULT 0;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_qr_tokens "
                    "ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW();"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_qr_tokens "
                    "ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMP WITHOUT TIME ZONE;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_qr_tokens "
                    "ALTER COLUMN expires_at DROP NOT NULL;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_qr_tokens "
                    "ADD COLUMN IF NOT EXISTS is_network_access BOOLEAN NOT NULL DEFAULT FALSE;"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_qr_tokens_is_network_access "
                    "ON guest_access_qr_tokens (is_network_access);"
                )
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_guest_access_qr_tokens_active_network_access "
                    "ON guest_access_qr_tokens (zone_id) "
                    "WHERE revoked_at IS NULL AND is_network_access IS TRUE;"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_qr_tokens_is_primary "
                    "ON guest_access_qr_tokens (is_primary);"
                )
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_guest_access_qr_tokens_active_primary_zone "
                    "ON guest_access_qr_tokens (zone_id) "
                    "WHERE revoked_at IS NULL AND is_primary IS TRUE;"
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS guest_access_qr_token_audits (
                        id SERIAL PRIMARY KEY,
                        token_id INTEGER NOT NULL REFERENCES guest_access_qr_tokens(id) ON DELETE CASCADE,
                        zone_id VARCHAR(100) NOT NULL,
                        action VARCHAR(32) NOT NULL,
                        actor_owner_id INTEGER NULL REFERENCES owners(id) ON DELETE SET NULL,
                        reason VARCHAR(255) NULL,
                        metadata_json JSONB NULL,
                        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
                    );
                    """
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_qr_token_audits_token_id "
                    "ON guest_access_qr_token_audits (token_id);"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_qr_token_audits_zone_id "
                    "ON guest_access_qr_token_audits (zone_id);"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_qr_token_audits_action "
                    "ON guest_access_qr_token_audits (action);"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_qr_token_audits_actor_owner_id "
                    "ON guest_access_qr_token_audits (actor_owner_id);"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_access_qr_token_audits_created_at "
                    "ON guest_access_qr_token_audits (created_at);"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_sessions ADD COLUMN IF NOT EXISTS exchange_code VARCHAR(36);"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_sessions ADD COLUMN IF NOT EXISTS exchange_expires_at TIMESTAMP;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_access_sessions ADD COLUMN IF NOT EXISTS exchange_consumed_at TIMESTAMP;"
                )
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_guest_access_sessions_exchange_code "
                    "ON guest_access_sessions (exchange_code) WHERE exchange_code IS NOT NULL;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE zone_message_events ADD COLUMN IF NOT EXISTS sender_guest_id VARCHAR(36);"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_zone_message_events_sender_guest_id "
                    "ON zone_message_events (sender_guest_id);"
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE zone_message_events
                    ADD COLUMN IF NOT EXISTS guest_access_session_id INTEGER
                    REFERENCES guest_access_sessions(id) ON DELETE SET NULL;
                    """
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_zone_message_events_guest_access_session_id "
                    "ON zone_message_events (guest_access_session_id);"
                )
            )

        with engine.begin() as conn:
            # Backward-compatible schema patch for older deployments missing owners.zone_id.
            conn.execute(text("ALTER TABLE owners ADD COLUMN IF NOT EXISTS zone_id VARCHAR(100);"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_owner_zone_id ON owners (zone_id);"))
            conn.execute(
                text(
                    """
                    UPDATE owners
                    SET zone_id = CONCAT('owner-', id::text)
                    WHERE zone_id IS NULL OR zone_id = '';
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_messages_message_type ON messages (message_type);"))
            conn.execute(
                text(
                    """
                    UPDATE messages
                    SET message_type = CASE
                        WHEN message_type = 'NORMAL' THEN 'SERVICE'
                        WHEN message_type = 'PANIC' THEN 'PANIC'
                        WHEN message_type = 'NS_PANIC' THEN 'NS_PANIC'
                        WHEN message_type = 'SENSOR' THEN 'SENSOR'
                        ELSE COALESCE(message_type, 'SERVICE')
                    END;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    UPDATE messages
                    SET scope = CASE
                        WHEN message_type IN ('PRIVATE', 'PERMISSION', 'CHAT') THEN 'private'
                        ELSE 'public'
                    END::messagescope
                    WHERE scope IS NULL OR scope::text = '';
                    """
                )
            )
            try:
                conn.execute(
                    text(
                        "UPDATE messages SET visibility = scope::text::messagevisibility "
                        "WHERE visibility IS DISTINCT FROM scope::text::messagevisibility;"
                    )
                )
            except Exception as exc:
                logger.warning("Skipping legacy visibility backfill: %s", exc)
            conn.execute(
                text(
                    """
                    UPDATE zone_message_events
                    SET type = CASE WHEN type::text = 'NORMAL' THEN 'SERVICE' ELSE type::text END::text;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    UPDATE zone_message_events
                    SET category = CASE
                        WHEN type::text IN ('SENSOR','PANIC','NS_PANIC','UNKNOWN') THEN 'Alarm'
                        WHEN type::text IN ('PRIVATE','PA','SERVICE','WELLNESS_CHECK') THEN 'Alert'
                        WHEN type::text IN ('PERMISSION','CHAT') THEN 'Access'
                        ELSE 'Alert'
                    END::messagecategory
                    WHERE category IS NULL OR category::text = '';
                    """
                )
            )
            conn.execute(
                text(
                    """
                    UPDATE zone_message_events
                    SET scope = CASE
                        WHEN type::text IN ('PRIVATE','PERMISSION','CHAT') THEN 'private'
                        ELSE 'public'
                    END::messagescope
                    WHERE scope IS NULL OR scope::text = '';
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_zone_message_events_type ON zone_message_events (type);"))
            conn.execute(
                text(
                    """
                    UPDATE owners
                    SET last_name = COALESCE(NULLIF(first_name, ''), 'User')
                    WHERE last_name IS NULL OR last_name = '';
                    """
                )
            )
            conn.execute(text("ALTER TABLE owners ALTER COLUMN zone_id SET NOT NULL;"))
            conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (SELECT 1 FROM pg_type WHERE typname = 'accounttype') THEN
                            ALTER TYPE accounttype ADD VALUE IF NOT EXISTS 'private_plus';
                            ALTER TYPE accounttype ADD VALUE IF NOT EXISTS 'enhanced';
                            ALTER TYPE accounttype ADD VALUE IF NOT EXISTS 'enhanced_plus';
                        END IF;
                    END$$;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'ownerrole') THEN
                            CREATE TYPE ownerrole AS ENUM ('ADMINISTRATOR', 'USER');
                        END IF;

                        IF EXISTS (SELECT 1 FROM pg_type WHERE typname = 'ownerrole') THEN
                            IF EXISTS (
                                SELECT 1
                                FROM pg_enum e
                                JOIN pg_type t ON t.oid = e.enumtypid
                                WHERE t.typname = 'ownerrole' AND e.enumlabel = 'administrator'
                            ) AND NOT EXISTS (
                                SELECT 1
                                FROM pg_enum e
                                JOIN pg_type t ON t.oid = e.enumtypid
                                WHERE t.typname = 'ownerrole' AND e.enumlabel = 'ADMINISTRATOR'
                            ) THEN
                                ALTER TYPE ownerrole RENAME VALUE 'administrator' TO 'ADMINISTRATOR';
                            END IF;

                            IF EXISTS (
                                SELECT 1
                                FROM pg_enum e
                                JOIN pg_type t ON t.oid = e.enumtypid
                                WHERE t.typname = 'ownerrole' AND e.enumlabel = 'user'
                            ) AND NOT EXISTS (
                                SELECT 1
                                FROM pg_enum e
                                JOIN pg_type t ON t.oid = e.enumtypid
                                WHERE t.typname = 'ownerrole' AND e.enumlabel = 'USER'
                            ) THEN
                                ALTER TYPE ownerrole RENAME VALUE 'user' TO 'USER';
                            END IF;

                            ALTER TYPE ownerrole ADD VALUE IF NOT EXISTS 'ADMINISTRATOR';
                            ALTER TYPE ownerrole ADD VALUE IF NOT EXISTS 'USER';
                        END IF;
                    END$$;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE owners
                    ADD COLUMN IF NOT EXISTS role ownerrole;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE owners
                    ADD COLUMN IF NOT EXISTS account_owner_id INTEGER;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    UPDATE owners
                    SET role = 'ADMINISTRATOR'::ownerrole
                    WHERE role IS NULL;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    UPDATE owners
                    SET account_owner_id = id
                    WHERE account_owner_id IS NULL;
                    """
                )
            )
            conn.execute(text("ALTER TABLE owners ALTER COLUMN role SET NOT NULL;"))
            conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1
                            FROM pg_constraint
                            WHERE conname = 'fk_owners_account_owner'
                        ) THEN
                            ALTER TABLE owners
                            ADD CONSTRAINT fk_owners_account_owner
                            FOREIGN KEY (account_owner_id) REFERENCES owners(id) ON DELETE SET NULL;
                        END IF;
                    END$$;
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_owner_account_owner_id ON owners (account_owner_id);"))

            # Allow duplicate zone_id values across different owners.
            conn.execute(text("ALTER TABLE zones DROP CONSTRAINT IF EXISTS zones_zone_id_key;"))
            conn.execute(text("DROP INDEX IF EXISTS zones_zone_id_key;"))
            conn.execute(text("DROP INDEX IF EXISTS ix_zones_zone_id;"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_zones_zone_id ON zones (zone_id);"))
            conn.execute(text("ALTER TABLE zones ADD COLUMN IF NOT EXISTS creator_id INTEGER;"))
            conn.execute(
                text(
                    """
                    UPDATE zones
                    SET creator_id = owner_id
                    WHERE creator_id IS NULL;
                    """
                )
            )
            conn.execute(text("ALTER TABLE zones ALTER COLUMN creator_id SET NOT NULL;"))
            conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1
                            FROM pg_constraint
                            WHERE conname = 'fk_zones_creator_owner'
                        ) THEN
                            ALTER TABLE zones
                            ADD CONSTRAINT fk_zones_creator_owner
                            FOREIGN KEY (creator_id) REFERENCES owners(id) ON DELETE CASCADE;
                        END IF;
                    END$$;
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_zone_creator_id ON zones (creator_id);"))
            is_primary_column_is_new = (
                conn.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'zones' AND column_name = 'is_primary'"
                    )
                ).first()
                is None
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE zones
                    ADD COLUMN IF NOT EXISTS is_primary BOOLEAN NOT NULL DEFAULT FALSE;
                    """
                )
            )
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_zones_is_primary ON zones (is_primary);"))
            # Backfill, only when the column is first added: for each account
            # administrator, mark their earliest MAX_ZONES_ADMINISTRATOR_PRIMARY (2)
            # zones as primary; all others secondary. After that the tier is the
            # administrator's choice. Running this at every start made zones they
            # had kept secondary primary again, past the limit of 2 primary zones.
            if is_primary_column_is_new:
                conn.execute(
                    text(
                        """
                        WITH admin_zones AS (
                            SELECT
                                z.id AS zone_id,
                                ROW_NUMBER() OVER (
                                    PARTITION BY z.creator_id
                                    ORDER BY z.created_at ASC NULLS LAST, z.id ASC
                                ) AS rn
                            FROM zones z
                            INNER JOIN owners o ON o.id = z.creator_id
                            WHERE lower(o.role::text) = 'administrator'
                        )
                        UPDATE zones
                        SET is_primary = TRUE
                        WHERE id IN (
                            SELECT zone_id FROM admin_zones WHERE rn <= 2
                        )
                        AND is_primary IS DISTINCT FROM TRUE;
                        """
                    )
                )
            conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (SELECT 1 FROM pg_type WHERE typname = 'contractmessagetype') THEN
                            ALTER TYPE contractmessagetype ADD VALUE IF NOT EXISTS 'UNKNOWN';
                            ALTER TYPE contractmessagetype ADD VALUE IF NOT EXISTS 'PRIVATE';
                            ALTER TYPE contractmessagetype ADD VALUE IF NOT EXISTS 'PA';
                            ALTER TYPE contractmessagetype ADD VALUE IF NOT EXISTS 'SERVICE';
                            ALTER TYPE contractmessagetype ADD VALUE IF NOT EXISTS 'WELLNESS_CHECK';
                            ALTER TYPE contractmessagetype ADD VALUE IF NOT EXISTS 'PERMISSION';
                            ALTER TYPE contractmessagetype ADD VALUE IF NOT EXISTS 'CHAT';
                        END IF;
                    END$$;
                    """
                )
            )

            # Backward-compatible schema patch for older deployments missing member location fields.
            conn.execute(
                text(
                    """
                    ALTER TABLE member_locations
                    ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE member_locations
                    ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE member_locations
                    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW();
                    """
                )
            )

            # Guest pass pre-registration table
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS guest_passes (
                        id VARCHAR(36) PRIMARY KEY,
                        zone_id VARCHAR(100) NOT NULL,
                        event_id VARCHAR(100) NOT NULL,
                        requested_by INTEGER NOT NULL REFERENCES owners(id) ON DELETE SET NULL,
                        guest_name VARCHAR(255),
                        notes VARCHAR(1000),
                        status VARCHAR(16) NOT NULL DEFAULT 'ACCEPTED',
                        reviewed_by INTEGER REFERENCES owners(id) ON DELETE SET NULL,
                        used_by_guest_id VARCHAR(36),
                        expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
                        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
                        CONSTRAINT uq_guest_passes_zone_event UNIQUE (zone_id, event_id)
                    );
                    """
                )
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_zone_id ON guest_passes (zone_id);")
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_event_id ON guest_passes (event_id);")
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_status ON guest_passes (status);")
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_requested_by ON guest_passes (requested_by);")
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_zone_event ON guest_passes (zone_id, event_id);")
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_zone_status ON guest_passes (zone_id, status);")
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_used_by_guest_id ON guest_passes (used_by_guest_id);")
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_guest_passes_created_at ON guest_passes (created_at);")
            )
            conn.execute(
                text(
                    "ALTER TABLE guest_passes ADD COLUMN IF NOT EXISTS qr_token_id INTEGER "
                    "REFERENCES guest_access_qr_tokens(id) ON DELETE SET NULL;"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_guest_passes_qr_token_id "
                    "ON guest_passes (qr_token_id);"
                )
            )

            # Access schedule approval workflow (PENDING → ACCEPTED / REJECTED / REVOKED)
            conn.execute(
                text(
                    """
                    ALTER TABLE access_schedules
                    ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'PENDING';
                    """
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE access_schedules
                    ADD COLUMN IF NOT EXISTS reviewed_by INTEGER;
                    """
                )
            )
            conn.execute(
                text(
                    """
                    ALTER TABLE access_schedules
                    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW();
                    """
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_access_schedules_status ON access_schedules (status);"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_access_schedules_zone_status "
                    "ON access_schedules (zone_id, status);"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_access_schedules_reviewed_by "
                    "ON access_schedules (reviewed_by);"
                )
            )
            # Legacy rows that were already live stay accepted; everything else stays pending.
            conn.execute(
                text(
                    """
                    UPDATE access_schedules
                    SET status = 'ACCEPTED'
                    WHERE active IS TRUE
                      AND status = 'PENDING';
                    """
                )
            )
            conn.execute(
                text(
                    """
                    UPDATE access_schedules
                    SET active = FALSE
                    WHERE status <> 'ACCEPTED' AND active IS TRUE;
                    """
                )
            )

        # Registration code email + pricing tier columns. Run in their own isolated
        # transaction so an unrelated failure earlier in the migration block can never
        # roll these critical patches back — the new POST /utils/registration-code/issue
        # endpoint would 500 with `UndefinedColumn` until the next process restart.
        try:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS email VARCHAR(255);")
                )
                conn.execute(
                    text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS pricing_tier VARCHAR(32);")
                )
                conn.execute(
                    text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS tier_level INTEGER;")
                )
                conn.execute(
                    text("ALTER TABLE registration_codes ADD COLUMN IF NOT EXISTS api_key VARCHAR(255);")
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_registration_codes_email "
                        "ON registration_codes (email);"
                    )
                )
        except Exception as exc:
            logger.exception("Registration code schema patch failed: %s", exc)

    try:
        from app.services.system_admin_seed import ensure_system_admin
        from app.services.account_type_policy import migrate_invited_member_account_types

        with session_maker() as db:
            ensure_system_admin(db)
            try:
                migrated = migrate_invited_member_account_types(db)
                if migrated:
                    logger.info(
                        "Migrated %s invited Family/Organization member account type(s)",
                        migrated,
                    )
            except Exception as migrate_exc:
                logger.exception(
                    "Invited member account-type migration failed: %s",
                    migrate_exc,
                )
    except Exception as exc:
        logger.exception("System administrator seed failed: %s", exc)


def drop_db():
    """Drop all database tables."""
    Base.metadata.drop_all(bind=engine)
