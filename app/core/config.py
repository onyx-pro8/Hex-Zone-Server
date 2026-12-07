"""Configuration management for Zone Weaver backend."""
from typing import Optional
from urllib.parse import quote_plus

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url


class Settings(BaseSettings):
    """Application settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        # Environment variables always take precedence over .env file values,
        # which ensures the Railway-provided DATABASE_URL is used in production.
        extra="ignore",
    )

    # Database
    # Two ways to configure the connection:
    #   1. Set the full DATABASE_URL (port may be embedded as host:PORT/db).
    #   2. Set discrete DB_* components (DB_HOST takes precedence when present).
    # When DB_PORT is set in the environment it always defines/overrides the
    # connection port (even if DATABASE_URL embeds a different one). When left
    # unset, the URL's own port is kept, falling back to 5432. Read
    # `sqlalchemy_database_url` (not DATABASE_URL directly) to get the resolved
    # connection string.
    DATABASE_URL: str = "postgresql+psycopg2://zoneweaver_db_user:FJdjpGjfLn4Fa9VfM2FCRXSfX13jg2rk@dpg-d7bscjggjchc73fhscf0-a.oregon-postgres.render.com/zoneweaver_db_5isc"
    DB_DRIVER: str = "postgresql+psycopg2"
    DB_HOST: str = ""
    DB_PORT: Optional[int] = None
    DB_USER: str = ""
    DB_PASSWORD: str = ""
    DB_NAME: str = ""

    # JWT
    SECRET_KEY: str = "your-secret-key-change-in-production-minimum-32-chars-required"
    ALGORITHM: str = "HS256"
    # 7 days. Keeps members signed in between sessions so a momentary token
    # expiry (e.g. while composing a message) no longer forces a re-login.
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 10080

    # API
    API_TITLE: str = "Zone Weaver API"
    API_VERSION: str = "1.0.0"
    API_DESCRIPTION: str = "User-Defined Zone Message Distribution Platform"
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    MESSAGES_INBOX_MERGE_GUEST_ACCESS_CHAT: bool = Field(
        default=True,
        description=(
            "When **true**, **`GET /messages?owner_id=…`** merges Access-channel **`ZoneMessageEvent`** **`CHAT`** for thread parties "
            "with **`Message`** rows and **`PERMISSION`** audit lines (**OpenAPI**: **`messages` → GET /**). "
            "**false** disables only **CHAT** merge (guest **CHAT** remains on **`GET /api/guest/messages`** and on **`GET /messages`** when **`guest_id`** query scopes the Access thread)."
        ),
    )

    # Guest access QR: canonical SPA origin for `/access?zid=...` (no trailing slash).
    # Production/staging: set **GUEST_ACCESS_APP_BASE_URL** (e.g. https://app.example.com).
    # **PUBLIC_WEB_APP_URL** is a deprecated alias read when GUEST_ACCESS_APP_BASE_URL is empty.
    GUEST_ACCESS_APP_BASE_URL: str = ""
    PUBLIC_WEB_APP_URL: str = ""

    # Android App Links / iOS Universal Links (QR HTTPS host).
    ANDROID_PACKAGE_NAME: str = "com.safezonepatrol.mobile"
    # Comma-separated SHA-256 fingerprints (Play App Signing + upload/debug keys).
    ANDROID_SHA256_CERT_FINGERPRINTS: str = ""
    IOS_BUNDLE_ID: str = "com.neighbourhoodassistant.safe-zone-patrol"
    # Apple Developer Team ID (required for Universal Links verification).
    APPLE_TEAM_ID: str = ""
    APP_CUSTOM_SCHEME: str = "safezonepatrol"

    # Anonymous POST /api/access/permission: max requests per client IP per rolling minute.
    GUEST_ACCESS_PERMISSION_MAX_PER_MINUTE: int = 60

    # Approved-guest JWT exchange + token TTLs (see API.md).
    GUEST_ACCESS_EXCHANGE_TTL_MINUTES: int = 12
    GUEST_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    GUEST_ACCESS_GUEST_SESSION_MAX_PER_MINUTE: int = 30

    # MDTMS (Multi-Driver Transport Management System) sign-in with Safe Zone Patrol.
    # MDTMS_CLIENT_SECRET must match SZP_CLIENT_SECRET on the MDTMS server; when empty the
    # /mdtms endpoints answer 503. MDTMS_REDIRECT_URIS is a comma-separated allow-list of
    # exact callback URLs, e.g. https://mdtms.example.com/auth/szp/callback
    MDTMS_CLIENT_ID: str = "mdtms"
    MDTMS_CLIENT_SECRET: str = ""
    MDTMS_REDIRECT_URIS: str = ""
    MDTMS_CODE_TTL_SECONDS: int = 120

    # H3
    H3_DEFAULT_RESOLUTION: int = 13
    H3_MIN_RESOLUTION: int = 0
    H3_MAX_RESOLUTION: int = 15

    # Zone capacity policy:
    # - Administrators create up to MAX_ZONES_ADMINISTRATOR zones total (default 3).
    # - Of those, up to MAX_ZONES_ADMINISTRATOR_PRIMARY are primary (default 2); the rest secondary.
    # - Each invited member may create secondary zones only; their cap is
    #   (MAX_ZONES_ADMINISTRATOR - admin_primary_count), e.g. 1 primary → 2, 2 primary → 1.
    # - MAX_ZONES_USER is legacy and ignored for quota math (kept for old .env files).
    MAX_ZONES_ADMINISTRATOR: int = 3
    MAX_ZONES_ADMINISTRATOR_PRIMARY: int = 2
    MAX_ZONES_USER: int = 1
    # Legacy flat-cap names (ignored for quota math; kept so old .env files still load).
    MAX_ZONES_TOTAL: int | None = None
    RESERVED_FOR_STANDARD_USERS: int | None = None
    MAX_ZONES_PER_ACCOUNT: int | None = None
    MAX_ZONES_PER_USER: int | None = None
    REGISTRATION_CODE_EXPIRE_HOURS: int = 24

    @model_validator(mode="after")
    def _resolve_zone_capacity(self) -> "Settings":
        """Clamp primary max so it never exceeds administrator total capacity."""
        total = max(1, int(self.MAX_ZONES_ADMINISTRATOR))
        primary = max(1, int(self.MAX_ZONES_ADMINISTRATOR_PRIMARY))
        if primary > total:
            object.__setattr__(self, "MAX_ZONES_ADMINISTRATOR_PRIMARY", total)
        return self

    # Geocoding / area boundaries (OpenStreetMap Nominatim)
    GEOCODING_PROVIDER: str = "nominatim"
    BOUNDARY_LOOKUP_ENABLED: bool = True
    NOMINATIM_USER_AGENT: str = "HexZone/1.0 (https://hex-zone.local; area-boundary-lookup)"

    # Mobile push (optional). FCM legacy server key; leave empty to skip FCM sends.
    FCM_SERVER_KEY: str = ""
    APNS_HTTP_URL: str = ""
    APNS_AUTH_KEY: str = ""
    # Expo Push HTTP/2 access token (optional - only needed if your Expo project
    # enforces the "Enhanced Security for Push Notifications" setting).
    EXPO_ACCESS_TOKEN: str = ""

    # Optional Catbox account hash. Anonymous Catbox uploads are often blocked
    # from cloud hosts (412 Invalid uploader). When unset or Catbox fails,
    # avatars are stored as compressed data URLs on the owner row.
    CATBOX_USERHASH: str = ""

    # Devices marked online but without a heartbeat within this window are treated
    # as offline for session conflict checks and claim-session flows.
    DEVICE_PRESENCE_TIMEOUT_SECONDS: int = 1800

    UNKNOWN_MESSAGE_RATE_LIMIT_SECONDS: int = 10
    # SENSOR telemetry can be high-frequency; throttle repeat sends per sender.
    SENSOR_MESSAGE_RATE_LIMIT_SECONDS: int = 5

    # PANIC / NS_PANIC are MAX priority: keep re-sending the mobile push in the
    # background until every recipient token reports delivered (bounded).
    PANIC_PUSH_RETRY_MAX_ATTEMPTS: int = 4
    PANIC_PUSH_RETRY_DELAY_SECONDS: int = 15

    # WELLNESS_CHECK reminders: a background job re-pushes recipients who have
    # not acknowledged after the delay, up to a capped number of reminders.
    WELLNESS_REMINDER_ENABLED: bool = True
    WELLNESS_REMINDER_DELAY_SECONDS: int = 300
    WELLNESS_REMINDER_MAX: int = 3
    WELLNESS_REMINDER_SCAN_INTERVAL_SECONDS: int = 120
    WELLNESS_REMINDER_LOOKBACK_HOURS: int = 24

    # Outbound POST timeout when delivering alarms to owners.sn_webhook hubs.
    SMART_HOME_WEBHOOK_TIMEOUT_SECONDS: float = 5.0

    # Registration code HMAC + email delivery (administrator self-service signup).
    # When REGISTRATION_CODE_HMAC_SECRET is empty, the runtime falls back to SECRET_KEY.
    REGISTRATION_CODE_HMAC_SECRET: str = ""
    REGISTRATION_CODE_EMAIL_FROM_NAME: str = "Hex Zone"

    # Public-facing support contact, included in REG-CODE issuance emails / API response.
    SUPPORT_CONTACT_NAME: str = "Hex Zone Support"
    SUPPORT_CONTACT_EMAIL: str = "support@zoneweaver.com"
    SUPPORT_CONTACT_PHONE: str = "+1 (555) 010-0123"
    SUPPORT_CONTACT_WEBSITE: str = "https://zoneweaver.com"

    # Outbound SMTP (Resend.com is the reference provider; any SMTP server works).
    # Leave SMTP_HOST empty to disable real delivery — issuance still works and the
    # email payload is logged so the code can be retrieved during local development.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 465
    SMTP_USER: str = ""
    SMTP_PASS: str = ""
    SMTP_FROM: str = ""
    SMTP_USE_SSL: bool = True
    SMTP_TIMEOUT_SECONDS: int = 15

    # Resend.com — 4-digit code emailed when a public account is created.
    # Leave RESEND_API_KEY empty to skip delivery; the code is logged so local
    # signup can still be completed.
    RESEND_API_KEY: str = ""
    RESEND_FROM_EMAIL: str = "Hex Zone <onboarding@resend.dev>"
    SIGNUP_CODE_TTL_SECONDS: int = 600
    SIGNUP_CODE_RESEND_SECONDS: int = 60
    SIGNUP_CODE_MAX_ATTEMPTS: int = 5

    # LiveKit Cloud. Each connected call gets its own room token.
    # The API secret stays on the server.
    LIVEKIT_URL: str = ""
    LIVEKIT_API_KEY: str = ""
    LIVEKIT_API_SECRET: str = ""

    # Stripe billing (optional). When STRIPE_SECRET_KEY is empty, entitlements
    # still work; Checkout / Portal / webhooks return 503 until configured.
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    # {CHECKOUT_SESSION_ID} is replaced by Stripe on redirect.
    STRIPE_SUCCESS_URL: str = (
        "safezonepatrol://subscription?checkout=success&session_id={CHECKOUT_SESSION_ID}"
    )
    STRIPE_CANCEL_URL: str = "safezonepatrol://subscription?checkout=cancel"
    STRIPE_PORTAL_RETURN_URL: str = "safezonepatrol://subscription"
    MOBILE_SUBSCRIPTION_RETURN_URL: str = "safezonepatrol://subscription"
    # Comma-separated https origins allowed as Checkout/Portal return URLs from
    # web clients (e.g. marketing site). Empty = allow any https origin plus
    # localhost and the mobile deep-link scheme.
    STRIPE_ALLOWED_RETURN_ORIGINS: str = ""
    STRIPE_PRICE_ENHANCED_MONTHLY: str = ""
    STRIPE_PRICE_ENHANCED_ANNUAL: str = ""
    STRIPE_PRICE_PRIVATE_PLUS_MONTHLY: str = ""
    STRIPE_PRICE_PRIVATE_PLUS_ANNUAL: str = ""
    STRIPE_PRICE_ORG_1_MONTHLY: str = ""
    STRIPE_PRICE_ORG_1_ANNUAL: str = ""
    STRIPE_PRICE_ORG_2_MONTHLY: str = ""
    STRIPE_PRICE_ORG_2_ANNUAL: str = ""
    STRIPE_PRICE_ORG_3_MONTHLY: str = ""
    STRIPE_PRICE_ORG_3_ANNUAL: str = ""
    STRIPE_PRICE_ORG_4_MONTHLY: str = ""
    STRIPE_PRICE_ORG_4_ANNUAL: str = ""
    STRIPE_PRICE_ORG_5_MONTHLY: str = ""
    STRIPE_PRICE_ORG_5_ANNUAL: str = ""

    @property
    def sqlalchemy_database_url(self) -> str:
        """Resolved DB connection string with an explicit port.

        If discrete ``DB_HOST`` is set, the URL is built from the ``DB_*``
        components (``DB_PORT`` or 5432). Otherwise ``DATABASE_URL`` is used:
        when ``DB_PORT`` is provided it overrides any embedded port, and when
        it is unset the URL's own port is kept (falling back to 5432).
        """
        if self.DB_HOST:
            password = quote_plus(self.DB_PASSWORD)
            port = self.DB_PORT or 5432
            return (
                f"{self.DB_DRIVER}://{self.DB_USER}:{password}"
                f"@{self.DB_HOST}:{port}/{self.DB_NAME}"
            )

        url = make_url(self.DATABASE_URL)
        if self.DB_PORT is not None:
            url = url.set(port=self.DB_PORT)
        elif url.port is None:
            url = url.set(port=5432)
        return url.render_as_string(hide_password=False)


settings = Settings()
