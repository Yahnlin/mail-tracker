"""Local Markdown drafts with editable YAML metadata and private reply context."""

import re
from datetime import datetime
from email.utils import parseaddr
from pathlib import Path
from uuid import uuid4

import yaml

from .config import MailConfig
from .io_utils import (
    YAML_DUMPER,
    YAML_LOADER,
    atomic_write_text,
    sanitize_filename,
    wrap_untrusted_text,
)
from .models import DraftMeta, EmailSummary, ParsedEmail, to_dict

REF_START_MARKER = "<!-- mail-tracker:ref-start -->"
REF_END_MARKER = "<!-- mail-tracker:ref-end -->"
FORWARD_NOTE_PLACEHOLDER = "<!-- Add a forwarding note here. -->"

_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.M | re.S)
_PREFIXES = {
    "re:": re.compile(r"^\s*(?:re|回复|答复)\s*[:：]", re.I),
    "fwd:": re.compile(r"^\s*(?:fwd?|转发)\s*[:：]", re.I),
}


def parse_draft_file(draft_path: Path) -> tuple[DraftMeta, str]:
    """Read a draft without normalizing newlines or trimming the Markdown body."""
    text = draft_path.read_bytes().decode("utf-8-sig")
    match = _FRONTMATTER.match(text)
    if not match:
        raise ValueError("Missing or unterminated YAML frontmatter (expected --- delimiters)")
    try:
        data = yaml.load(match[1], Loader=YAML_LOADER)
    except yaml.YAMLError as exc:
        raise ValueError("Malformed YAML in draft frontmatter") from exc
    if not isinstance(data, dict):
        raise ValueError("Draft frontmatter must be a YAML mapping")

    defaults = to_dict(DraftMeta())
    for key, value in data.items():
        if key not in defaults:
            raise ValueError(f"Unknown draft frontmatter field {key!r}")
        is_list = isinstance(defaults[key], list)
        if value is None:
            data[key] = [] if is_list else ""
        elif key == "draft_uid" and type(value) is int:
            data[key] = str(value)
        elif is_list:
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"Draft frontmatter field {key} must be a list of strings")
        elif not isinstance(value, str):
            raise ValueError(f"Draft frontmatter field {key} must be a string")
    return DraftMeta(**data), text[match.end() :]


def write_draft_file(draft_path: Path, meta: DraftMeta, body_markdown: str) -> Path:
    """Atomically write human-readable UTF-8 YAML followed by the exact body."""
    header = yaml.dump(to_dict(meta), Dumper=YAML_DUMPER, allow_unicode=True, sort_keys=False)
    atomic_write_text(draft_path, f"---\n{header}---\n{body_markdown}")
    return draft_path


def update_draft_uid(
    draft_path: Path,
    new_uid: str,
    new_nonce: str | None = None,
    new_message_id: str | None = None,
) -> None:
    """Record server UID, nonce, and Message-ID after a draft push or clear."""
    meta, body = parse_draft_file(draft_path)
    meta.draft_uid = str(new_uid)
    if new_nonce is not None:
        meta.draft_nonce = str(new_nonce)
    elif not new_uid:
        meta.draft_nonce = ""
    if new_message_id is not None:
        meta.draft_message_id = str(new_message_id)
    elif not new_uid:
        meta.draft_message_id = ""
    write_draft_file(draft_path, meta, body)


def extract_email_address(raw: str) -> str:
    """Return the mailbox without its display name."""
    return parseaddr(raw)[1].strip()


def build_reply_recipients(
    original: EmailSummary, my_emails: set[str], *, reply_all: bool = False
) -> tuple[list[str], list[str]]:
    """Choose recipients in header order, preserving each first display name."""
    mine = {extract_email_address(address).lower() for address in my_emails}
    seen: set[str] = set()

    def select(candidates: list[str], *, allow_self: bool = False) -> list[str]:
        result = []
        for raw in candidates:
            address = extract_email_address(raw).lower()
            if not address or address in seen or (address in mine and not allow_self):
                continue
            seen.add(address)
            result.append(raw)
        return result

    target = original.reply_to.strip() or original.sender
    to = select([target])
    if reply_all or not to:
        # A reply to our own sent message should continue with its addressees.
        to.extend(select(original.to))
    cc = select(original.cc) if reply_all else []
    if not to and not cc and extract_email_address(target).lower() in mine:
        to = select(original.to, allow_self=True)
    return to, cc


_DRAFT_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff_-]+")


def ensure_subject_prefix(subject: str, prefix: str) -> str:
    """Keep a single localized reply/forward prefix and collapse repeated leading prefixes."""
    pattern = _PREFIXES.get(prefix.lower())
    if pattern:
        rest = subject.lstrip()
        count = 0
        while True:
            match = pattern.match(rest)
            if not match:
                break
            count += 1
            rest = rest[match.end() :].lstrip()
        if count == 1:
            return subject
        if count > 1:
            return f"{prefix} {rest}".rstrip()
        return f"{prefix} {subject}".rstrip()
    if subject.lstrip().lower().startswith(prefix.lower()):
        return subject
    return f"{prefix} {subject}".rstrip()


def _draft_slug(subject: str, max_length: int = 32) -> str:
    """Create a compact, shell-safe filename slug free of punctuation and spaces."""
    cleaned = _DRAFT_SLUG_UNSAFE.sub("-", subject or "").strip("-_")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = cleaned[:max_length].rstrip("-_")
    return cleaned or "draft"


def _create(cfg: MailConfig, meta: DraftMeta, body: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = _draft_slug(meta.subject, max_length=32)
    path = cfg.drafts_dir / f"{stamp}-{slug}-{uuid4().hex[:8]}.md"
    return write_draft_file(path, meta, body)


def _reference(original: ParsedEmail) -> str:
    header = original.summary
    source = original.body_plain or original.snippet or original.body_markdown
    excerpt = " ".join(source.split())[:500]
    context = (
        f"From: {header.sender}\nDate: {header.date}\nSubject: {header.subject}\n\n{excerpt}"
    )
    # Neutralize the delimiters themselves. Deleting complete markers can join
    # attacker-controlled fragments into a new marker, including in headers.
    context = context.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    context = re.sub(r"mail-tracker:ref-", "mail-tracker:ref -", context, flags=re.I)
    marked, _ = wrap_untrusted_text(context)
    return f"{REF_START_MARKER}\n{marked}\n{REF_END_MARKER}\n"


def create_new_draft(
    cfg: MailConfig,
    *,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject: str = "",
    fmt: str = "html",
    signature: str = "zh",
) -> Path:
    meta = DraftMeta(
        to=to or [],
        cc=cc or [],
        bcc=bcc or [],
        subject=subject,
        format=fmt,
        signature=signature,
    )
    return _create(cfg, meta, "")


def create_reply_draft(
    cfg: MailConfig,
    original: ParsedEmail,
    *,
    reply_all: bool = False,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    signature: str = "zh",
    quote_html_path: str = "",
    quote_assets_dir: str = "",
) -> Path:
    header = original.summary
    auto_to, auto_cc = build_reply_recipients(header, cfg.all_my_emails, reply_all=reply_all)
    if to is not None:
        final_to = list(to)
        final_cc = list(cc) if cc is not None else []
    else:
        final_to = auto_to
        final_cc = list(cc) if cc is not None else auto_cc
    final_bcc = list(bcc) if bcc is not None else []
    references = dict.fromkeys([*header.references, header.msg_id])
    meta = DraftMeta(
        mode="reply_all" if reply_all else "reply",
        signature=signature,
        reply_to_msg_id=header.msg_id,
        references=[ref for ref in references if ref],
        quote_html=quote_html_path,
        quote_assets_dir=quote_assets_dir,
        to=final_to,
        cc=final_cc,
        bcc=final_bcc,
        subject=ensure_subject_prefix(header.subject, "Re:"),
    )
    return _create(cfg, meta, "\n\n" + _reference(original))


def create_pulled_draft(
    cfg: MailConfig,
    *,
    draft_uid: str,
    draft_nonce: str = "",
    draft_message_id: str = "",
    mode: str = "new",
    fmt: str = "html",
    signature: str = "none",
    reply_to_msg_id: str = "",
    references: list[str] | None = None,
    quote_html_path: str = "",
    quote_assets_dir: str = "",
    to: list[str] | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject: str = "",
    attachments: list[str] | None = None,
    body_markdown: str = "",
) -> Path:
    meta = DraftMeta(
        mode=mode,
        format=fmt,
        signature=signature,
        draft_uid=draft_uid,
        draft_nonce=draft_nonce,
        draft_message_id=draft_message_id,
        reply_to_msg_id=reply_to_msg_id,
        references=references or [],
        quote_html=quote_html_path,
        quote_assets_dir=quote_assets_dir,
        to=to or [],
        cc=cc or [],
        bcc=bcc or [],
        subject=subject,
        attachments=attachments or [],
    )
    return _create(cfg, meta, body_markdown)


def create_forward_draft(
    cfg: MailConfig,
    original: ParsedEmail,
    *,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    signature: str = "zh",
    quote_html_path: str = "",
    quote_assets_dir: str = "",
    attachments: list[str] | None = None,
) -> Path:
    meta = DraftMeta(
        mode="forward",
        signature=signature,
        quote_html=quote_html_path,
        quote_assets_dir=quote_assets_dir,
        to=to or [],
        cc=cc or [],
        bcc=bcc or [],
        subject=ensure_subject_prefix(original.summary.subject, "Fwd:"),
        attachments=attachments or [],
    )
    return _create(cfg, meta, f"{FORWARD_NOTE_PLACEHOLDER}\n\n{_reference(original)}")
