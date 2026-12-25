"""Load IMAP credentials and local paths without modifying the process environment."""

import math
import os
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from .models import to_dict

DEFAULT_OTP_KEYWORDS = ("验证码", "OTP", "verification code", "password reset", "密码重置")


class ConfigError(Exception):
    """A configuration error that can be reported without exposing credentials."""


def default_data_dir() -> Path:
    """Return the default core business data directory."""
    return Path.home() / "mail_tracker_data"


def default_temp_dir() -> Path:
    """Return the default local temp directory inside the system Temp folder."""
    if os.name == "nt":
        return Path.home() / "AppData" / "Local" / "Temp" / "mail_tracker_temp"
    return Path(tempfile.gettempdir()) / "mail_tracker_temp"


@dataclass(frozen=True)
class MailConfig:
    """Settings for IMAP, core mail tracker data and local temp storage."""

    imap_host: str = ""
    imap_port: int = 993
    imap_ssl: bool = True
    tls_reject_unauthorized: bool = True
    mail_user: str = ""
    mail_password: str = field(default="", repr=False)
    my_email: str = ""
    my_aliases: tuple[str, ...] = ()
    folder_inbox: str = "INBOX"
    folder_sent: str = ""
    folder_drafts: str = ""
    folder_trash: str = ""
    mail_tracker_data_dir: Path = field(default_factory=default_data_dir)
    mail_tracker_temp_dir: Path = field(default_factory=default_temp_dir)
    default_signature: str = ""
    max_attachment_mb: float = 15.0
    otp_skip_keywords: tuple[str, ...] = DEFAULT_OTP_KEYWORDS
    ignored_senders: tuple[str, ...] = ()
    ignored_domains: tuple[str, ...] = ()
    ignored_subject_keywords: tuple[str, ...] = ()
    fyi_subject_keywords: tuple[str, ...] = ()

    @property
    def all_my_emails(self) -> set[str]:
        addresses = (self.my_email, *self.my_aliases, self.mail_user)
        return {address.strip().lower() for address in addresses if address.strip()}

    @property
    def contacts_path(self) -> Path:
        return self.mail_tracker_data_dir / "contacts.yaml"

    @property
    def sync_state_path(self) -> Path:
        return self.mail_tracker_data_dir / "sync_state.yaml"

    @property
    def active_trackers_dir(self) -> Path:
        return self.mail_tracker_data_dir / "trackers" / "active"

    @property
    def templates_dir(self) -> Path:
        return self.mail_tracker_data_dir / "templates"

    @property
    def assets_dir(self) -> Path:
        return self.mail_tracker_data_dir / "assets"

    @property
    def drafts_dir(self) -> Path:
        return self.mail_tracker_temp_dir / "drafts"

    @property
    def downloads_dir(self) -> Path:
        return self.mail_tracker_temp_dir / "downloads"

    @property
    def locks_dir(self) -> Path:
        return self.mail_tracker_temp_dir / "locks"

    def redacted_summary(self) -> dict[str, Any]:
        """Return JSON-ready diagnostics without copying the password."""
        return {**to_dict(self), "has_password": bool(self.mail_password)}


def resolve_default_env_path() -> Path:
    """Resolve the default config path: ~/.config/mail-tracker/mail.env."""
    return Path.home() / ".config" / "mail-tracker" / "mail.env"


def resolve_env_path(env_path: Path | str | None = None) -> Path:
    """Resolve the effective env file path (explicit, MAIL_ENV_FILE, or default)."""
    if env_path is None:
        env_path = (os.environ.get("MAIL_ENV_FILE") or "").strip() or resolve_default_env_path()
    return Path(env_path).expanduser()


def load_config(env_path: Path | str | None = None, *, require_imap: bool = True) -> MailConfig:
    """Load the explicit file, MAIL_ENV_FILE, or ~/.config/mail-tracker/mail.env.

    Only keys absent from the selected file fall back to the process environment.
    Blank optional values use their defaults.
    Keep values literal so secrets containing dollar expressions stay intact.
    """
    try:
        path = resolve_env_path(env_path)
        values = (
            dotenv_values(path, encoding="utf-8-sig", interpolate=False)
            if path.is_file()
            else {}
        )
    except (OSError, RuntimeError, ValueError):
        raise ConfigError("Unable to read the mail environment file") from None

    def raw_value(key: str) -> str:
        raw = values.get(key) if key in values else os.environ.get(key)
        return (raw or "").strip()

    def value(key: str, default: str = "") -> str:
        val = raw_value(key)
        return val if val else default

    def flag(key: str, default: bool = True) -> bool:
        raw = raw_value(key).lower()
        if not raw:
            return default
        if raw in ("true", "1", "yes", "on"):
            return True
        if raw in ("false", "0", "no", "off"):
            return False
        raise ConfigError(f"Invalid boolean for {key}")

    def items(key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
        raw = raw_value(key)
        if not raw:
            return default
        parsed = tuple(item.strip() for item in raw.split(",") if item.strip())
        return parsed if parsed else default

    defaults = MailConfig()
    host = value("IMAP_HOST")
    user = value("MAIL_USER")
    # Quoted passwords can legitimately contain leading or trailing spaces.
    password = (
        values["MAIL_PASSWORD"]
        if "MAIL_PASSWORD" in values
        else os.environ.get("MAIL_PASSWORD")
    ) or ""
    data_dir_raw = value("MAIL_TRACKER_DATA_DIR", str(defaults.mail_tracker_data_dir))
    temp_dir_raw = value("MAIL_TRACKER_TEMP_DIR", str(defaults.mail_tracker_temp_dir))
    if require_imap:
        required = {"IMAP_HOST": host, "MAIL_USER": user, "MAIL_PASSWORD": password}
        missing = [name for name, setting in required.items() if not setting.strip()]
        if missing:
            file_state = "file exists" if path.is_file() else "file not found"
            raise ConfigError(
                f"Missing required settings {', '.join(missing)} (checked {path}, {file_state})"
            )

    try:
        port = int(value("IMAP_PORT", str(defaults.imap_port)))
    except ValueError:
        raise ConfigError("Invalid integer for IMAP_PORT") from None
    if not 1 <= port <= 65535:
        raise ConfigError("IMAP_PORT must be between 1 and 65535")

    try:
        max_mb = float(value("MAX_ATTACHMENT_MB", str(defaults.max_attachment_mb)))
    except ValueError:
        raise ConfigError("Invalid number for MAX_ATTACHMENT_MB") from None
    if not math.isfinite(max_mb) or max_mb <= 0:
        raise ConfigError("MAX_ATTACHMENT_MB must be finite and greater than zero")

    try:
        data_dir = Path(data_dir_raw).expanduser()
        temp_dir = Path(temp_dir_raw).expanduser()
    except (OSError, RuntimeError, ValueError):
        raise ConfigError("Unable to expand mail directory paths") from None

    return MailConfig(
        imap_host=host,
        imap_port=port,
        imap_ssl=flag("IMAP_SSL", defaults.imap_ssl),
        tls_reject_unauthorized=flag("TLS_REJECT_UNAUTHORIZED", defaults.tls_reject_unauthorized),
        mail_user=user,
        mail_password=password,
        my_email=value("MY_EMAIL") or user,
        my_aliases=items("MY_ALIASES"),
        folder_inbox=value("FOLDER_INBOX", defaults.folder_inbox),
        folder_sent=value("FOLDER_SENT", defaults.folder_sent),
        folder_drafts=value("FOLDER_DRAFTS", defaults.folder_drafts),
        folder_trash=value("FOLDER_TRASH", defaults.folder_trash),
        mail_tracker_data_dir=data_dir,
        mail_tracker_temp_dir=temp_dir,
        default_signature=value("DEFAULT_SIGNATURE", defaults.default_signature),
        max_attachment_mb=max_mb,
        otp_skip_keywords=items("OTP_SKIP_KEYWORDS", DEFAULT_OTP_KEYWORDS),
        ignored_senders=items("IGNORED_SENDERS"),
        ignored_domains=items("IGNORED_DOMAINS"),
        ignored_subject_keywords=items("IGNORED_SUBJECT_KEYWORDS"),
        fyi_subject_keywords=items("FYI_SUBJECT_KEYWORDS"),
    )


def configure_utf8_console() -> None:
    """Use UTF-8 on consoles that support reconfiguration."""
    for stream in (sys.stdout, sys.stderr):
        with suppress(AttributeError, OSError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")
