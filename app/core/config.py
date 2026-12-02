"""Typed application configuration, sourced from environment variables.

Access exclusively via get_settings() (never instantiate Settings()
directly) -- it is the only path that keeps the lru_cache and its per-test
reset fixture (see tests/conftest.py) in sync.

Tier 1 (boot-critical, validated in _validate_tier1 below): APP_ENVIRONMENT,
CORS_ORIGINS, DATABASE_URL, SECRET_KEY. _validate_values then refuses a
wildcard CORS origin, an unknown APP_TIMEZONE and, on qa and production, a
missing VALKEY_PASSWORD.

Tier 2 (optional, defaults applied, numeric values bounded by their Field):
session/JWT lifetimes, mail sender identity, registration/mail-kill-switch
tuning, default Performance location/conductor, Valkey connection details for
the arq job queue -- sane defaults so a deployment that never touches these
features still boots.

Tier 3 (feature-required, no default -- checked at first actual use via
require_setting(), not at boot): SMTP_HOST/SMTP_PORT, GOOGLE_CLIENT_ID,
FRONTEND_VERIFY_EMAIL_URL, FRONTEND_RESET_PASSWORD_URL, KOOFR_USER,
KOOFR_PASSWORD. A deployment that never sends email, never enables Google
Login, or never runs the Koofr backup job must not be forced to configure
these just to boot; the first actual attempt to use the feature raises a
normal RuntimeError instead of exiting the process.
"""

import sys
import uuid
from functools import lru_cache
from typing import Literal, NoReturn
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_VALID_ENVIRONMENTS = frozenset({"development", "test", "qa", "production"})

# The template value of SECRET_KEY in the example env files used to be a
# 49-character placeholder, which passes the length check: a copied template
# must never boot with a publicly known signing key.
_TEMPLATE_PLACEHOLDER_MARKER = "changeme"

# Stages whose Valkey sidecar always runs with a password: a missing
# VALKEY_PASSWORD there is a deployment mistake, not an unauthenticated setup.
_VALKEY_PASSWORD_REQUIRED = frozenset({"qa", "production"})


def _fail(message: str) -> NoReturn:
    sys.stderr.write(f"FATAL: {message} Aborting.\n")
    sys.stderr.flush()
    sys.exit(1)


class Settings(BaseSettings):
    # env_ignore_empty: a blank value in an environment file behaves like an
    # unset one everywhere (a blank SMTP_PORT would otherwise fail integer
    # parsing, and a blank GOOGLE_CLIENT_ID or KOOFR_USER would count as set).
    model_config = SettingsConfigDict(extra="ignore", env_ignore_empty=True)

    app_environment: str | None = Field(
        default=None, validation_alias="APP_ENVIRONMENT"
    )
    cors_origins: str | None = Field(default=None, validation_alias="CORS_ORIGINS")
    # Credentials are SecretStr so that repr(), logging or an error report that
    # includes the settings object never prints them; read the value with
    # get_secret_value() at the single place that needs it.
    database_url: SecretStr | None = Field(
        default=None, validation_alias="DATABASE_URL"
    )
    secret_key: SecretStr | None = Field(default=None, validation_alias="SECRET_KEY")

    # Tier 2 -- optional with defaults, no boot-time validation.
    # No endpoint accepts uploads, so 1 MiB is far above any legitimate request.
    max_request_body_bytes: int = Field(
        default=1_048_576, ge=1, validation_alias="MAX_REQUEST_BODY_BYTES"
    )
    # SameSite attribute of the refresh cookie. The frontend and /api share one
    # site in every deployment, where "strict" keeps the browser from attaching
    # the cookie to any cross-site request; only a frontend and an API on
    # different registrable domains need "none" (the origin check on /refresh
    # stays as the second layer either way).
    refresh_cookie_samesite: Literal["strict", "lax", "none"] = Field(
        default="strict", validation_alias="REFRESH_COOKIE_SAMESITE"
    )
    # bcrypt work factor for new password hashes (stored hashes keep their
    # own). Production never hashes below 12, whatever is configured (see
    # app.core.security); the test suite runs at the minimum of 4.
    bcrypt_rounds: int = Field(
        default=12, ge=4, le=16, validation_alias="BCRYPT_ROUNDS"
    )
    session_lifetime_minutes: int = Field(
        default=15, ge=1, le=1440, validation_alias="SESSION_LIFETIME_MINUTES"
    )
    session_idle_timeout_minutes: int = Field(
        default=120, ge=1, validation_alias="SESSION_IDLE_TIMEOUT_MINUTES"
    )
    refresh_token_lifetime_days: int = Field(
        default=7, ge=1, le=90, validation_alias="REFRESH_TOKEN_LIFETIME_DAYS"
    )
    # Single source of truth for interpreting/comparing naive wall-clock
    # columns like Performance.schedule (see
    # app.core.datetime_utils.local_now()). Not a Tier 1 setting: a sane
    # default keeps the app bootable, but stays a real setting (not a
    # hardcoded literal) so a future multi-timezone deployment is a config
    # change, not a code change.
    app_timezone: str = Field(default="Europe/Vienna", validation_alias="APP_TIMEZONE")
    # Bare hostname of the dedicated short-URL redirect subdomain. A real
    # setting (not a literal) so a development hostname vs. the production
    # "go.hochamt.at" is a config difference only -- see
    # app.services.shorturl_service and the dedicated go.-domain Caddy vhost
    # that actually routes traffic there.
    shorturl_domain: str = Field(
        default="go.hochamt.at", validation_alias="SHORTURL_DOMAIN"
    )
    # Tier 2 -- used by performance_service.get_available_data() to pre-fill
    # a brand-new Performance's Ort/Dirigent fields. UUID primary keys are generated at
    # row-creation time, not predictable literals, so there is no sane
    # built-in default here (unlike the other Tier 2 settings above) --
    # each deployment configures its own row's id via the env var once one
    # is chosen. `None` (no pre-fill) is the correct default absent that.
    # See get_available_data()'s existence check for what happens if the
    # configured row is ever deleted or loses its conductor flag.
    performance_default_location_id: uuid.UUID | None = Field(
        default=None, validation_alias="PERFORMANCE_DEFAULT_LOCATION_ID"
    )
    performance_default_conductor_artist_id: uuid.UUID | None = Field(
        default=None, validation_alias="PERFORMANCE_DEFAULT_CONDUCTOR_ARTIST_ID"
    )

    # Tier 2 (mail) -- sane defaults, overridable per deployment.
    smtp_from_email: str = Field(
        default="no-reply@hochamt.at", validation_alias="SMTP_FROM_EMAIL"
    )
    smtp_from_name: str = Field(
        default="Kirchenmusik St. Augustin", validation_alias="SMTP_FROM_NAME"
    )
    # Unset (or blank, see env_ignore_empty) means the SMTP server needs no
    # authentication; the mailer logs in only when both values are present, and
    # _validate_values refuses a configuration that sets just one of them.
    smtp_user: str | None = Field(default=None, validation_alias="SMTP_USER")
    smtp_password: SecretStr | None = Field(
        default=None, validation_alias="SMTP_PASSWORD"
    )
    mail_disponent: str = Field(
        default="einteilung@hochamt.at", validation_alias="MAIL_DISPONENT"
    )
    # Operating alarms: a failed backup or a failed job on the host (see
    # app.services.alert_service). Comma-separated; by default the mailbox
    # that is read every day anyway.
    alert_email: str = Field(
        default="einteilung@hochamt.at", validation_alias="ALERT_EMAIL"
    )
    mail_kill_switch_period_days: int = Field(
        default=30, ge=1, validation_alias="MAIL_KILL_SWITCH_PERIOD_DAYS"
    )
    mail_kill_switch_threshold: int = Field(
        default=950, ge=1, validation_alias="MAIL_KILL_SWITCH_THRESHOLD"
    )
    email_verification_ttl_minutes: int = Field(
        default=60, ge=1, validation_alias="EMAIL_VERIFICATION_TTL_MINUTES"
    )
    password_reset_ttl_minutes: int = Field(
        default=60, ge=1, validation_alias="PASSWORD_RESET_TTL_MINUTES"
    )

    # Tier 2 (Koofr WebDAV backup target + retention, default 4 weeks). Do
    # not change koofr_base_uri/koofr_backup_path without also migrating the
    # existing Koofr-stored backups, or the restore no longer finds them.
    koofr_base_uri: str = Field(
        default="https://app.koofr.net/dav/", validation_alias="KOOFR_BASE_URI"
    )
    koofr_backup_path: str = Field(
        default="Koofr/Backups/osa-db", validation_alias="KOOFR_BACKUP_PATH"
    )
    koofr_backup_retention_days: int = Field(
        default=28, ge=1, validation_alias="KOOFR_BACKUP_RETENTION_DAYS"
    )
    # Job-registration gate (app.worker.cron_config.build_cron_catalog()) -- two
    # independent conditions (APP_ENVIRONMENT == "production" AND this
    # flag), not this flag alone: unlike a per-stage-isolated storage
    # bucket, OSA's Koofr path is ONE shared destination across every
    # stage, so a single settings toggle must not be enough to make a
    # dev/qa process write into it.
    backup_enabled: bool = Field(default=True, validation_alias="BACKUP_ENABLED")
    # Nighttime slot, Europe/Vienna wall-clock via Settings.app_timezone
    # (see app.worker.cron_config.build_cron_catalog()).
    backup_hour: int = Field(default=3, ge=0, le=23, validation_alias="BACKUP_HOUR")
    backup_minute: int = Field(default=0, ge=0, le=59, validation_alias="BACKUP_MINUTE")

    # Tier 2 (arq/Valkey job queue) -- pod-internal only (see osa-deploy's
    # osa-backend-valkey quadlet, no PublishPort=), so 127.0.0.1 is always
    # correct in every real deployment; only the password genuinely varies
    # per stage. None means "no password" -- valid for an unauthenticated
    # local-dev Valkey that never sets VALKEY_PASSWORD at all, refused on qa
    # and production (see _validate_tier1).
    valkey_host: str = Field(default="127.0.0.1", validation_alias="VALKEY_HOST")
    valkey_port: int = Field(
        default=6379, ge=1, le=65535, validation_alias="VALKEY_PORT"
    )
    valkey_password: SecretStr | None = Field(
        default=None, validation_alias="VALKEY_PASSWORD"
    )
    valkey_database: int = Field(default=0, validation_alias="VALKEY_DATABASE")

    # Tier 3 -- feature-required, no default, checked at first use via
    # require_setting() below.
    smtp_host: str | None = Field(default=None, validation_alias="SMTP_HOST")
    smtp_port: int | None = Field(default=None, validation_alias="SMTP_PORT")
    google_client_id: str | None = Field(
        default=None, validation_alias="GOOGLE_CLIENT_ID"
    )
    frontend_verify_email_url: str | None = Field(
        default=None, validation_alias="FRONTEND_VERIFY_EMAIL_URL"
    )
    frontend_reset_password_url: str | None = Field(
        default=None, validation_alias="FRONTEND_RESET_PASSWORD_URL"
    )
    koofr_user: str | None = Field(default=None, validation_alias="KOOFR_USER")
    koofr_password: SecretStr | None = Field(
        default=None, validation_alias="KOOFR_PASSWORD"
    )

    @model_validator(mode="after")
    def _validate_tier1(self) -> Settings:
        if not self.app_environment or self.app_environment not in _VALID_ENVIRONMENTS:
            _fail(
                f"APP_ENVIRONMENT='{self.app_environment}' invalid or unset. "
                f"Valid values: {sorted(_VALID_ENVIRONMENTS)}."
            )
        if not self.cors_origins_list:
            _fail("CORS_ORIGINS is not set or contains no valid origins.")
        if not self.database_url:
            _fail("DATABASE_URL is not set.")
        if not self.secret_key:
            _fail("SECRET_KEY is not set.")
        secret_key = self.secret_key.get_secret_value()
        if len(secret_key) < 32:
            _fail("SECRET_KEY must be at least 32 characters long.")
        if _TEMPLATE_PLACEHOLDER_MARKER in secret_key.lower():
            _fail("SECRET_KEY still contains the template placeholder.")
        return self

    @model_validator(mode="after")
    def _validate_values(self) -> Settings:
        if "*" in self.cors_origins_list:
            _fail(
                "CORS_ORIGINS must list explicit origins: a wildcard combined "
                "with credentials makes the CORS middleware reflect any origin."
            )
        try:
            ZoneInfo(self.app_timezone)
        except ZoneInfoNotFoundError, ValueError:
            _fail(f"APP_TIMEZONE='{self.app_timezone}' is not a known IANA zone.")
        if (
            self.app_environment in _VALKEY_PASSWORD_REQUIRED
            and not self.valkey_password
        ):
            _fail("VALKEY_PASSWORD is required on qa and production.")
        if not self.alert_email_list:
            _fail("ALERT_EMAIL contains no address.")
        if (self.smtp_user is None) != (self.smtp_password is None):
            _fail(
                "SMTP_USER and SMTP_PASSWORD must be set together or both left "
                "unset: a single one would silently send without authentication."
            )
        return self

    @property
    def cors_origins_list(self) -> list[str]:
        return [
            origin.strip()
            for origin in (self.cors_origins or "").split(",")
            if origin.strip()
        ]

    @property
    def alert_email_list(self) -> list[str]:
        return [
            address.strip()
            for address in self.alert_email.split(",")
            if address.strip()
        ]


@lru_cache
def get_settings() -> Settings:
    return Settings()


def require_setting[T](value: T | None, env_var: str) -> T:
    """Raise for a Tier 3 (feature-required) setting that is unset.

    Unlike Tier 1's _fail() (which aborts the process at boot), this raises
    a normal exception at first use -- the process itself must stay up even
    if one feature (e.g. email, Google Login) is unconfigured.
    """
    if value is None:
        msg = f"{env_var} is not set."
        raise RuntimeError(msg)
    return value
