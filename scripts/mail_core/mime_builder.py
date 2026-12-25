"""Compile a local Markdown draft into a MIME message without network access."""

import hashlib
import inspect
import json
import mimetypes
import re
import secrets
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from html import escape, unescape
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import css_inline
import markdown
from bs4 import BeautifulSoup, FeatureNotFound, Tag

from .config import MailConfig
from .drafts import (
    FORWARD_NOTE_PLACEHOLDER,
    REF_END_MARKER,
    REF_START_MARKER,
    extract_email_address,
    parse_draft_file,
)
from .models import DraftMeta, SafeMailError
from .mime_parser import QUOTE_HEADER_END_MARKER
from .signatures import resolve_signature

DEFAULT_EMAIL_CSS = """
body, p, table { font-family: Arial, "Microsoft YaHei", sans-serif; font-size: 14px;
                 color: #24292f; line-height: 1.6; }
p { margin: 0 0 12px; }
table { border-collapse: collapse; margin: 0 0 12px; }
th, td { border: 1px solid #d0d7de; padding: 6px 12px; text-align: left; }
th { background-color: #f6f8fa; font-weight: bold; }
blockquote { border-left: 3px solid #d0d7de; margin: 0 0 12px; padding-left: 12px; }
pre, code { font-family: Consolas, monospace; background-color: #f6f8fa; }
pre { padding: 12px; white-space: pre-wrap; }
code { padding: 2px 4px; }
img { max-width: 100%; height: auto; }
"""

_MB = 1024 * 1024
_LARGE_INLINE_WARNING_BYTES = 300 * 1024
_REF_TOKENS = re.compile(
    f"({re.escape(REF_START_MARKER)}|{re.escape(REF_END_MARKER)}"
    r"|=== UNTRUSTED_EMAIL_DATA_(?:START|END)_[0-9a-f]{8} ===)"
)
_IMAGE_EXTENSIONS = {
    ".apng", ".avif", ".bmp", ".gif", ".heic", ".heif", ".ico", ".jfif", ".jpe",
    ".jpeg", ".jpg", ".jxl", ".png", ".svg", ".tif", ".tiff", ".webp",
}
# A single leading letter and colon denote a Windows drive.
_URI_SCHEME = re.compile(r"^[a-zA-Z][\w+.-]+:")
_CID_URL = re.compile(
    r"""(?:\b(?:src|href|background|poster|data)\s*=\s*|url\(\s*)['"]?cid:([^'"\s)>]+)""",
    re.I,
)
# css-inline 1.0 replaced load_remote_stylesheets with explicit link handling.
_OFFLINE_CSS = (
    {"link_tags": "remove"}
    if "link_tags" in inspect.signature(css_inline.inline).parameters
    else {"load_remote_stylesheets": False}
)


class DraftBuildError(SafeMailError):
    """A draft cannot be compiled into a complete message."""


class AttachmentLimitError(DraftBuildError):
    """The total size of outgoing files exceeds the configured raw byte limit."""


def strip_ref_blocks(md_text: str) -> str:
    """Remove private editor context before rendering or resolving any images."""
    visible = []
    depth = 0
    boundary_end = ""
    for token in _REF_TOKENS.split(md_text):
        if boundary_end:
            # Older drafts may contain forged end/start pairs inside the
            # nonce-delimited excerpt. Only its matching boundary can end it.
            if token == boundary_end:
                boundary_end = ""
        elif token == REF_START_MARKER:
            depth += 1
        elif token == REF_END_MARKER:
            if not depth:
                raise DraftBuildError("Unmatched private reference marker in draft")
            depth -= 1
        elif not depth:
            visible.append(token)
        elif token.startswith("=== UNTRUSTED_EMAIL_DATA_START_"):
            boundary_end = token.replace("_START_", "_END_", 1)

    text = "".join(visible).replace(FORWARD_NOTE_PLACEHOLDER, "")
    # Also reject markers synthesized by joining the remaining public text.
    if depth or REF_START_MARKER in text or REF_END_MARKER in text:
        raise DraftBuildError("Unmatched private reference marker in draft")
    return text


def _local_path(raw: str, base: Path) -> Path:
    """Resolve a local filename, including drive letters and file URIs."""
    name = raw.replace("\\", "/")
    if name.lower().startswith("file:"):
        uri = urlsplit(name)
        name = unquote(uri.path).replace("\\", "/")
        if re.fullmatch(r"[a-zA-Z]:", uri.netloc):
            # Some Windows editors emit file://C:/path instead of file:///C:/path.
            name = uri.netloc + name
        elif uri.netloc.lower() not in ("", "localhost"):
            raise DraftBuildError("Only local file URIs are supported")
        name = re.sub(r"^/([a-zA-Z]:/)", r"\1", name)
    if name.startswith("//") or _URI_SCHEME.match(name):
        raise DraftBuildError("Expected a local file path")
    return base / Path(name).expanduser()


def _remove_styles(fragment: Tag) -> None:
    # Discard residual @media rules, scripts and external stylesheet links
    # before collecting CIDs or joining separately inlined fragments.
    for tag in fragment.find_all(["style", "script", "link"]):
        tag.decompose()


def _body(document: str, *, inline: bool) -> Tag:
    if inline:
        document = css_inline.inline(document, **_OFFLINE_CSS)
    try:
        parsed = BeautifulSoup(document, "lxml")
    except FeatureNotFound:
        parsed = BeautifulSoup(document, "html.parser")
    fragment = parsed.body or parsed
    _remove_styles(fragment)
    return fragment


def _markdown(text: str) -> BeautifulSoup:
    fragment = markdown.markdown(text, extensions=["tables", "fenced_code", "nl2br"])
    # Keep the fragment's own style tags until it is placed in the new document.
    return BeautifulSoup(fragment, "html.parser")


def _plain_text(fragment: Tag) -> str:
    """Break lines at block boundaries while keeping inline emphasis in its sentence."""
    text = copy(fragment)
    # A plain-format signature comes straight from Markdown without inlining.
    _remove_styles(text)
    for tag in text.find_all(["br", "p", "div", "li", "tr", "pre", "blockquote", "h1", "h2", "h3"]):
        if not (isinstance(tag.next_sibling, str) and tag.next_sibling.startswith("\n")):
            tag.insert_after("\n")
    for row in reversed(text.find_all("tr")):
        cells = row.find_all(["th", "td"], recursive=False)
        if cells:
            row.replace_with("\t".join(cell.get_text().strip() for cell in cells))
    return re.sub(r"\n{3,}", "\n\n", text.get_text()).strip()


@dataclass
class _Asset:
    path: Path
    size: int
    content_type: str
    cid: str = ""

    def attach(self, part: EmailMessage) -> None:
        data = self.path.read_bytes()
        if len(data) != self.size:
            raise DraftBuildError(f"File size changed during compilation: {self.path.name}")
        maintype, subtype = self.content_type.split("/", 1)
        if self.cid:
            part.add_related(
                data,
                maintype=maintype,
                subtype=subtype,
                filename=self.path.name,
                cid=f"<{self.cid}>",
                disposition="inline",
            )
        else:
            part.add_attachment(data, maintype=maintype, subtype=subtype, filename=self.path.name)


def _asset(path: Path, cid: str = "", content_type: str = "") -> _Asset:
    if not path.is_file():
        raise DraftBuildError(f"Missing attachment or inline file: {path}")
    media_type = content_type.partition(";")[0].strip()
    if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", media_type):
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return _Asset(path, path.stat().st_size, media_type, cid)


def _inline_image(
    path: Path, cid: str = "", content_type: str = "", *, quote_dir: Path | None = None
) -> _Asset:
    """Check both the supplied name and its target before reading any image bytes."""
    target = path.resolve()
    if quote_dir is not None and not target.is_relative_to(quote_dir.resolve()):
        raise DraftBuildError("Quoted asset outside its directory")

    # Extracted images can be named after the CID. Only the quote manifest
    # supplies an explicit type, which must be valid before relaxing the suffix.
    manifest_image = quote_dir is not None and bool(cid and content_type)
    if manifest_image:
        content_type = content_type.partition(";")[0].strip().lower()
        if not re.fullmatch(r"image/[\w.+-]+", content_type, re.ASCII):
            raise DraftBuildError(f"Expected an image MIME type for {path.name}")

    def allowed_name(candidate: Path) -> bool:
        return (
            not candidate.name.startswith(".")
            and ":" not in candidate.name
            and (manifest_image or candidate.suffix.lower() in _IMAGE_EXTENSIONS)
        )

    if not allowed_name(path) or not allowed_name(target):
        raise DraftBuildError(f"Unsafe or unsupported inline image filename: {path.name}")
    item = _asset(path, cid, content_type)
    if not item.content_type.lower().startswith("image/"):
        raise DraftBuildError(f"Expected an image MIME type for {path.name}")
    return item


def _check_size(files: list[_Asset], limit_mb: float) -> int:
    total = sum(item.size for item in files)
    if total > limit_mb * _MB:
        details = ", ".join(
            f"{item.path.name}: {item.size / _MB:.6f} MB ({item.size} bytes)" for item in files
        )
        raise AttachmentLimitError(
            f"Total {total / _MB} MB ({total} bytes) exceeds {limit_mb} MB limit. "
            f"Files: {details}"
        )
    return total


def _quoted_assets(
    directory: Path, cids: list[str], warnings: list[str]
) -> list[_Asset]:
    """Load only referenced parts. Never follow a file path supplied by quoted HTML."""
    manifest = directory / "cid_map.json"
    if manifest.is_file():
        mapping = json.loads(manifest.read_text(encoding="utf-8-sig"))
        if not isinstance(mapping, dict):
            raise DraftBuildError("Expected a CID mapping in cid_map.json")
    else:
        mapping = {}
        for path in directory.iterdir():
            if path.is_file():
                mapping[path.name] = {"filename": path.name}
                mapping.setdefault(path.stem, {"filename": path.name})

    files = []
    for cid in cids:
        entry = mapping.get(cid, mapping.get(f"<{cid}>"))
        if entry is None:
            warnings.append(f"No quoted asset for CID {cid}")
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            raise DraftBuildError("Invalid filename in cid_map.json")
        filename = entry["filename"]
        if not filename or any(char in filename for char in "/\\:"):
            raise DraftBuildError("Unsafe filename in cid_map.json")
        content_type = entry.get("content_type", "")
        if not isinstance(content_type, str):
            raise DraftBuildError("Invalid content type in cid_map.json")
        files.append(_inline_image(directory / filename, cid, content_type, quote_dir=directory))
    return files


def _embed_images(
    fragment: BeautifulSoup, base: Path, images: dict[str, _Asset], reserved: set[str]
) -> None:
    """Resolve images at their Markdown source, sharing one part per distinct payload."""
    by_path: dict[Path, str] = {}
    for img in fragment.find_all("img", src=True):
        src = str(img["src"]).strip()
        if not src or src.startswith(("#", "//", "\\\\")):
            continue
        is_file_uri = src.lower().startswith("file:")
        if _URI_SCHEME.match(src) and not is_file_uri:
            continue
        path = _local_path(src if is_file_uri else unquote(src), base)
        if path in by_path:
            img["src"] = by_path[path]
            continue
        item = _inline_image(path)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest not in images:
            # Quoted CIDs belong to the original message and must never be changed.
            candidate = digest
            while f"mt_{candidate[:12]}" in reserved:
                candidate = hashlib.sha256(candidate.encode("ascii")).hexdigest()
            item.cid = f"mt_{candidate[:12]}"
            reserved.add(item.cid)
            images[digest] = item
        by_path[path] = f"cid:{images[digest].cid}"
        img["src"] = by_path[path]


def _render(
    meta: DraftMeta, body: str, base: Path, cfg: MailConfig, warnings: list[str]
) -> tuple[str, str, list[_Asset], list[_Asset], str]:
    signature = None
    resolved_sig_key = ""
    sig_raw = (meta.signature or "").strip()
    if sig_raw and sig_raw.lower() != "none":
        try:
            sig_key, sig_path = resolve_signature(
                cfg, sig_raw, strict_missing_custom=False
            )
        except ValueError as exc:
            raise DraftBuildError(str(exc)) from exc
        if sig_key != "none":
            if sig_path is not None and sig_path.is_file():
                signature = _markdown(sig_path.read_text(encoding="utf-8-sig"))
                resolved_sig_key = sig_key
            else:
                missing_name = sig_path.name if sig_path is not None else sig_raw
                warnings.append(f"Missing signature template: {missing_name}")

    quote_header = None
    quote_body = None
    if meta.quote_html:
        raw = _local_path(meta.quote_html, base).read_text(encoding="utf-8-sig")
        header_part, sep, body_part = raw.partition(QUOTE_HEADER_END_MARKER)
        if sep:
            quote_header = _body(header_part, inline=False)
            quote_body = _body(
                body_part,
                inline=meta.format == "html" and bool(re.search(r"<style\b", body_part, re.I)),
            )
        else:
            quote_body = _body(
                raw,
                inline=meta.format == "html" and bool(re.search(r"<style\b", raw, re.I)),
            )

    if meta.format == "plain":
        sections = [body]
        for fragment in (signature, quote_header, quote_body):
            if fragment is not None:
                text_part = _plain_text(fragment)
                if text_part:
                    sections.append(text_part)
        return "\n\n".join(sections), "", [], [], resolved_sig_key

    quoted_body_html = quote_body.decode_contents() if quote_body is not None else ""
    quoted_header_html = quote_header.decode_contents() if quote_header is not None else ""
    quoted = (
        f"{quoted_header_html}\n{quoted_body_html}"
        if quoted_header_html
        else quoted_body_html
    )
    cids = list(dict.fromkeys(unquote(unescape(cid)) for cid in _CID_URL.findall(quoted_body_html)))
    inline = []
    if cids and meta.quote_assets_dir:
        inline = _quoted_assets(_local_path(meta.quote_assets_dir, base), cids, warnings)
    elif cids:
        warnings.append("Quoted content references CIDs without a quote assets directory")

    reserved = {cid.lower() for cid in cids}
    images: dict[str, _Asset] = {}
    content = _markdown(body)
    _embed_images(content, base, images, reserved)
    new_html = content.decode_contents()
    if signature is not None:
        _embed_images(signature, cfg.templates_dir, images, reserved)
        sig_attr = f' data-mt-sig="{escape(resolved_sig_key, quote=True)}"' if resolved_sig_key else ""
        new_html += (
            f'\n<!-- mail-tracker:sig-start -->\n<div class="mt-signature"{sig_attr}>'
            + signature.decode_contents()
            + "</div>"
        )
    new_doc = f"<html><head><style>{DEFAULT_EMAIL_CSS}</style></head><body>{new_html}</body></html>"
    new_body = _body(new_doc, inline=True)
    html = new_body.decode_contents()
    plain = _plain_text(new_body)
    if quote_header is not None or quote_body is not None:
        # Both parts are already styled. Running an inliner here would mix their CSS.
        html += f'\n<!-- mail-tracker:quote-start -->\n<div class="mt-quote-wrapper">{quoted}</div>'
        plain_parts = [plain]
        if quote_header is not None:
            header_txt = _plain_text(quote_header)
            if header_txt:
                plain_parts.append(header_txt)
        if quote_body is not None:
            body_txt = _plain_text(quote_body)
            if body_txt:
                plain_parts.append(body_txt)
        plain = "\n\n".join(plain_parts)
    own_images = list(images.values())
    return plain, f"<html><body>{html}</body></html>", [*own_images, *inline], own_images, resolved_sig_key


def _compile(
    meta: DraftMeta, body: str, base: Path, cfg: MailConfig
) -> tuple[EmailMessage, str, str, dict[str, Any]]:
    if meta.format not in ("plain", "html"):
        raise DraftBuildError("Draft format must be plain or html")
    warnings = []
    if not any(recipient.strip() for recipient in meta.to):
        warnings.append("To is empty. Add a recipient before sending.")
    attachments = [_asset(_local_path(name, base)) for name in meta.attachments]
    plain, html, inline, own_images, resolved_sig_key = _render(
        meta, strip_ref_blocks(body), base, cfg, warnings
    )
    total = _check_size(attachments + inline, cfg.max_attachment_mb)
    for item in own_images:
        if item.size > _LARGE_INLINE_WARNING_BYTES:
            warnings.append(
                f"Large inline image '{item.path.name}' ({item.size / 1024:.0f} KB); "
                "consider resizing to reduce email size."
            )

    sender = extract_email_address(cfg.my_email)
    domain = sender.partition("@")[2] or "local.invalid"
    message_id = f"<mt.{uuid4().hex}@{domain}>"
    nonce = secrets.token_hex(8)
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = cfg.my_email or cfg.mail_user
    for header, recipients in (("To", meta.to), ("Cc", meta.cc), ("Bcc", meta.bcc)):
        if recipients:
            msg[header] = ", ".join(recipients)
    msg["Subject"] = meta.subject
    msg["Date"] = format_datetime(datetime.now().astimezone())
    msg["Message-ID"] = message_id
    msg["X-Mail-Tracker-Nonce"] = nonce
    if resolved_sig_key:
        msg["X-Mail-Tracker-Signature"] = resolved_sig_key
    if meta.reply_to_msg_id:
        msg["In-Reply-To"] = meta.reply_to_msg_id
    if meta.references:
        msg["References"] = " ".join(meta.references)

    msg.set_content(plain)
    if meta.format == "html":
        msg.add_alternative(html, subtype="html")
        html_part = msg.get_body(preferencelist=("html",))
        for item in inline:
            item.attach(html_part)
    for item in attachments:
        item.attach(msg)
    summary = {
        "to": meta.to,
        "cc": meta.cc,
        "bcc": meta.bcc,
        "subject": meta.subject,
        "message_id": message_id,
        "nonce": nonce,
        "inline_count": len(inline),
        "attachment_count": len(attachments),
        "total_bytes": total,
        "warnings": warnings,
    }
    return msg, message_id, nonce, summary


def build_mime_message(
    draft_path: Path, cfg: MailConfig
) -> tuple[EmailMessage, str, str, dict[str, Any]]:
    """Build one fresh draft MIME tree and return its ID, nonce and JSON-ready summary."""
    try:
        meta, body = parse_draft_file(draft_path)
        return _compile(meta, body, draft_path.parent, cfg)
    except OSError as exc:
        raise DraftBuildError(f"Could not read draft file or asset: {exc.filename}") from exc
    except (ValueError, css_inline.InlineError) as exc:
        raise DraftBuildError(f"Invalid draft: {exc}") from exc
