"""Shared data passed between the IMAP, MIME, draft and tracking layers."""

from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any


class SafeMailError(Exception):
    """A mail operation failed. Callers must supply a credential-free message."""


@dataclass
class FolderInfo:
    """An IMAP folder with both its display and wire names."""

    name: str
    raw_name: str
    flags: list[str]
    delimiter: str = "/"
    special_use: str | None = None


@dataclass
class ResolvedFolders:
    """Folder names selected by configuration or server discovery."""

    inbox: str = "INBOX"
    sent: str | None = None
    drafts: str | None = None
    trash: str | None = None


@dataclass
class AttachmentInfo:
    """Metadata for a MIME attachment or inline asset."""

    filename: str
    content_type: str
    size: int
    content_id: str | None = None
    is_inline: bool = False
    saved_path: str | None = None


@dataclass
class EmailSummary:
    """Message headers, flags and attachment names used for listing and matching."""

    uid: str
    msg_id: str
    folder: str
    date: str
    sender: str
    to: list[str]
    cc: list[str]
    subject: str
    seen: bool
    has_attachments: bool
    attachments: list[str]
    in_reply_to: str = ""
    references: list[str] = field(default_factory=list)
    reply_to: str = ""
    inline_image_count: int = 0
    snippet: str = ""


@dataclass
class BodySnippetPlan:
    """MIME section metadata from BODYSTRUCTURE for fast attachment-free snippet fetches."""

    plain_section: str = ""
    plain_charset: str | None = None
    plain_encoding: str | None = None
    html_section: str = ""
    html_charset: str | None = None
    html_encoding: str | None = None
    inline_image_count: int = 0


@dataclass
class ParsedEmail:
    """A decoded message with its original HTML for quoting."""

    summary: EmailSummary
    body_markdown: str
    body_plain: str
    raw_html: str | None
    attachments: list[AttachmentInfo]
    inline_assets: list[AttachmentInfo]
    snippet: str = ""


@dataclass
class DraftMeta:
    """YAML front matter for a local Markdown draft."""

    mode: str = "new"
    format: str = "html"
    signature: str = "zh"
    draft_uid: str = ""
    draft_nonce: str = ""
    draft_message_id: str = ""
    reply_to_msg_id: str = ""
    references: list[str] = field(default_factory=list)
    quote_html: str = ""
    quote_assets_dir: str = ""
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    subject: str = ""
    attachments: list[str] = field(default_factory=list)


@dataclass
class MatchResult:
    """Tracker candidates at level exact, heuristic, ambiguous or none."""

    level: str
    candidates: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""


@dataclass
class ScanItem:
    """One scanned message and its possible tracker associations."""

    email: EmailSummary
    direction: str
    match: MatchResult
    snippet: str = ""
    untrusted_token: str = ""


def to_dict(obj: Any) -> Any:
    """Convert nested models and paths to JSON values, omitting repr-hidden fields."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: to_dict(getattr(obj, f.name))
            for f in fields(obj)
            if f.repr
        }
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {to_dict(key): to_dict(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_dict(value) for value in obj]
    return obj
