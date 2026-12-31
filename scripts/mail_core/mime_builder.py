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
body, p, table, ul, ol, li { font-family: Arial, "Microsoft YaHei", sans-serif; font-size: 14px;
                             color: #24292f; line-height: 1.6; }
p { margin: 0 0 12px; }
ul, ol { margin: 0 0 12px; padding-left: 24px; }
li { margin: 0 0 4px; }
li > ul, li > ol { margin: 4px 0; }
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
_CSS_CID_URL = re.compile(r"""url\(\s*(['"]?)cid:([^'"\s)>]+)\1\s*\)""", re.I)
_SKIP_CID_TAGS = frozenset({"script", "style", "link", "noscript", "template"})
_CID_TAG_ATTRS: dict[str, tuple[str, ...]] = {
    "img": ("src",),
    "input": ("src",),
    "source": ("src",),
    "video": ("poster",),
    "body": ("background",),
    "table": ("background",),
    "tr": ("background",),
    "td": ("background",),
    "th": ("background",),
    "div": ("background",),
}
_FENCE_OPEN = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_THEMATIC_BREAK = re.compile(r"^[ \t]*([*-_])(?:[ \t]*\1){2,}[ \t]*$")
_LIST_ITEM = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>(?:[-*+])|(?:\d+\.))[ \t]+(?=\S)")
_RAW_HTML_OPEN = re.compile(r"<\s*(pre|style|script)\b[^>]*>", re.I)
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


def _expand_indent(whitespace: str) -> int:
    col = 0
    for ch in whitespace:
        col = (col // 4 + 1) * 4 if ch == "\t" else col + 1
    return col


def _normalize_markdown_lists(text: str) -> str:
    """Normalize CommonMark/GFM-style lists so Python-Markdown never merges ul into ol."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    raw_html_tag = ""
    # Stack of (raw_indent, kind) where kind is "ul" or "ol".
    stack: list[tuple[int, str]] = []
    prev_kind = "blank"  # "blank" | "list" | "list_cont_blank" | "text"

    for line in lines:
        stripped = line.rstrip("\r\n")
        eol = line[len(stripped) :]

        if fence_char:
            out.append(line)
            if re.match(
                rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped
            ):
                fence_char = ""
                fence_len = 0
                prev_kind = "text"
            continue

        if raw_html_tag:
            out.append(line)
            if re.search(rf"</\s*{raw_html_tag}\s*>", stripped, re.I):
                raw_html_tag = ""
                prev_kind = "text"
            continue

        open_m = _FENCE_OPEN.match(stripped)
        if open_m:
            marker = open_m.group(1)
            if marker[0] == "~" or "`" not in stripped[open_m.end() :]:
                fence_char = marker[0]
                fence_len = len(marker)
                stack.clear()
                out.append(line)
                prev_kind = "text"
                continue

        html_m = _RAW_HTML_OPEN.search(stripped)
        if html_m:
            tag_name = html_m.group(1).lower()
            if not re.search(rf"</\s*{tag_name}\s*>", stripped[html_m.end() :], re.I):
                raw_html_tag = tag_name
            stack.clear()
            out.append(line)
            prev_kind = "text"
            continue

        if not stripped.strip():
            out.append(line)
            prev_kind = "blank"
            continue

        if stripped.lstrip().startswith(">") or _THEMATIC_BREAK.match(stripped):
            stack.clear()
            out.append(line)
            prev_kind = "text"
            continue

        match = _LIST_ITEM.match(stripped)
        if match:
            raw_indent = _expand_indent(match.group("indent"))
            marker_str = match.group("marker")
            kind = "ol" if marker_str.endswith(".") else "ul"
            rest = stripped[len(match.group("indent")) :]

            if not stack:
                # Top-level Markdown lists cannot be indented 4+ spaces (indented code).
                if raw_indent >= 4:
                    out.append(line)
                    prev_kind = "text"
                    continue
                if prev_kind == "text":
                    if kind == "ol" and marker_str != "1.":
                        out.append(line)
                        prev_kind = "text"
                        continue
                    out.append("\n")
                stack.append((raw_indent, kind))
                out.append(rest + eol)
                prev_kind = "list"
                continue

            while len(stack) > 1 and raw_indent < stack[-1][0]:
                stack.pop()

            top_indent, top_kind = stack[-1]
            if raw_indent > top_indent:
                # Normalize 2-space / 3-space / 4-space / tab nested sub-lists to 4 spaces/level.
                stack.append((raw_indent, kind))
            elif raw_indent == top_indent:
                if kind != top_kind or prev_kind == "list_cont_blank":
                    if prev_kind != "blank":
                        out.append("\n")
                    stack[-1] = (raw_indent, kind)
            else:
                stack = [(raw_indent, kind)]
                if (kind != top_kind or prev_kind == "list_cont_blank") and prev_kind != "blank":
                    out.append("\n")

            depth = len(stack) - 1
            out.append((" " * (depth * 4)) + rest + eol)
            prev_kind = "list"
            continue

        lead_ws = stripped[: len(stripped) - len(stripped.lstrip(" \t"))]
        raw_indent = _expand_indent(lead_ws)
        if stack and raw_indent > stack[0][0]:
            while len(stack) > 1 and raw_indent <= stack[-1][0]:
                stack.pop()
            depth = len(stack) - 1
            if prev_kind == "blank":
                target_indent = (depth + 1) * 4
                prev_kind = "list_cont_blank"
            else:
                target_indent = depth * 4
                prev_kind = "list"
            out.append((" " * target_indent) + stripped.lstrip(" \t") + eol)
        else:
            stack.clear()
            out.append(line)
            prev_kind = "text"

    return "".join(out)


def _markdown(text: str) -> BeautifulSoup:
    normalized = _normalize_markdown_lists(text)
    fragment = markdown.markdown(
        normalized, extensions=["tables", "fenced_code", "nl2br", "sane_lists"]
    )
    # Keep the fragment's own style tags until it is placed in the new document.
    return BeautifulSoup(fragment, "html.parser")


def _plain_text(fragment: Tag) -> str:
    """Break lines at block boundaries while keeping inline emphasis in its sentence."""
    text = copy(fragment)
    # A plain-format signature comes straight from Markdown without inlining.
    _remove_styles(text)
    for lst in text.find_all(["ul", "ol"]):
        for child in list(lst.contents):
            if isinstance(child, str) and not child.strip():
                child.extract()
        if not (isinstance(lst.previous_sibling, str) and lst.previous_sibling.endswith("\n")):
            lst.insert_before("\n")
        if lst.parent is None or lst.parent.name != "li":
            if not (isinstance(lst.next_sibling, str) and lst.next_sibling.startswith("\n")):
                lst.insert_after("\n")
        else:
            # Trim trailing whitespace text nodes inside <li> after a nested list.
            next_sib = lst.next_sibling
            while isinstance(next_sib, str) and not next_sib.strip():
                to_drop = next_sib
                next_sib = next_sib.next_sibling
                to_drop.extract()
        depth = sum(1 for parent in lst.parents if parent.name in ("ul", "ol"))
        indent = "  " * depth
        start_attr = str(lst.get("start") or "1").strip()
        start = int(start_attr) if lst.name == "ol" and start_attr.isdigit() else 1
        for idx, li in enumerate(lst.find_all("li", recursive=False), start=start):
            prefix = f"{indent}{idx}. " if lst.name == "ol" else f"{indent}- "
            li.insert(0, prefix)
    for tag in text.find_all(["br", "p", "div", "li", "tr", "pre", "blockquote", "h1", "h2", "h3"]):
        if (
            tag.name == "li"
            and tag.contents
            and isinstance(tag.contents[-1], Tag)
            and tag.contents[-1].name in ("ul", "ol")
        ):
            continue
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

    def attach(self, part: EmailMessage, *, filename: str | None = None) -> None:
        data = self.path.read_bytes()
        if len(data) != self.size:
            raise DraftBuildError(f"File size changed during compilation: {self.path.name}")
        maintype, subtype = self.content_type.split("/", 1)
        target_name = filename or self.path.name
        if self.cid:
            part.add_related(
                data,
                maintype=maintype,
                subtype=subtype,
                filename=target_name,
                cid=f"<{self.cid}>",
                disposition="inline",
                params={"name": target_name},
            )
        else:
            part.add_attachment(
                data,
                maintype=maintype,
                subtype=subtype,
                filename=target_name,
                params={"name": target_name},
            )


def _unique_inline_names(items: list[_Asset]) -> list[str]:
    """Ensure no two inline parts in multipart/related share the same filename."""
    used: set[str] = set()
    names: list[str] = []
    for item in items:
        base = Path(item.path.name)
        stem, suffix = base.stem, base.suffix
        candidate = base.name
        index = 1
        while candidate.casefold() in used:
            candidate = f"{stem}_{index}{suffix}"
            index += 1
        used.add(candidate.casefold())
        names.append(candidate)
    return names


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


def _load_quote_manifest(
    directory: Path,
) -> tuple[dict[str, tuple[str, Any]], dict[str, tuple[str, Any]]]:
    """Load cid_map.json (or scan directory) into exact and case-insensitive lookup maps."""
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

    exact: dict[str, tuple[str, Any]] = {}
    casefold_map: dict[str, tuple[str, Any]] = {}
    for raw_key, entry in mapping.items():
        if not isinstance(raw_key, str):
            continue
        bare = raw_key.strip("<> \t")
        if not bare:
            continue
        exact[bare] = (bare, entry)
        exact[f"<{bare}>"] = (bare, entry)
        casefold_map.setdefault(bare.lower(), (bare, entry))
    return exact, casefold_map


def _is_skipped_cid_tag(tag: Tag) -> bool:
    current: Any = tag
    while isinstance(current, Tag):
        name = (current.name or "").lower()
        if ":" in name or name in _SKIP_CID_TAGS:
            return True
        current = current.parent
    return False


def _collect_quoted_cids_and_assets(
    quote_body: Tag | None,
    quote_dir: Path | None,
    warnings: list[str],
) -> tuple[list[str], list[_Asset]]:
    """Collect CIDs strictly from live HTML DOM tags (never comments/VML) and normalize URLs."""
    if quote_body is None:
        return [], []

    exact_map: dict[str, tuple[str, Any]] = {}
    ci_map: dict[str, tuple[str, Any]] = {}
    if quote_dir is not None and quote_dir.is_dir():
        exact_map, ci_map = _load_quote_manifest(quote_dir)

    cids: list[str] = []
    seen_lower: set[str] = set()

    def _canonical_cid(raw_value: str) -> str:
        decoded = unquote(unescape(raw_value)).strip("<> \t")
        if not decoded:
            return ""
        hit = exact_map.get(decoded) or exact_map.get(f"<{decoded}>") or ci_map.get(decoded.lower())
        canonical = hit[0] if hit is not None else decoded
        key = canonical.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            cids.append(canonical)
        return canonical

    for tag in quote_body.find_all(True):
        if _is_skipped_cid_tag(tag):
            continue
        tag_name = (tag.name or "").lower()
        for attr in _CID_TAG_ATTRS.get(tag_name, ()):
            raw_attr = tag.get(attr)
            if not isinstance(raw_attr, str):
                continue
            stripped_attr = raw_attr.strip()
            if stripped_attr.lower().startswith("cid:"):
                canonical = _canonical_cid(stripped_attr[4:])
                if canonical:
                    tag[attr] = f"cid:{canonical}"
                    if tag_name == "img" and attr == "src":
                        # Outlook Mobile stamps id="<cid>" on quoted <img> tags; BeautifulSoup
                        # sorts attributes alphabetically (id before src), which causes clients
                        # like NetEase Mail Master to fail cid matching and demote inline images
                        # into regular attachments on re-save/send.
                        raw_id = tag.get("id")
                        if isinstance(raw_id, str):
                            norm_id = unquote(unescape(raw_id)).strip("<> \t")
                            if norm_id.lower().startswith("cid:"):
                                norm_id = norm_id[4:].strip("<> \t")
                            stripped_x = re.sub(r"^(?:x_)+", "", norm_id, flags=re.I)
                            if (
                                norm_id.lower() == canonical.lower()
                                or stripped_x.lower() == canonical.lower()
                                or "@" in norm_id
                            ):
                                tag.attrs.pop("id", None)
        raw_style = tag.get("style")
        if isinstance(raw_style, str) and "cid:" in raw_style.lower():
            def _replace_css_cid(match: re.Match[str]) -> str:
                quote_ch, raw_cid = match.group(1), match.group(2)
                canonical = _canonical_cid(raw_cid)
                return f"url({quote_ch}cid:{canonical}{quote_ch})" if canonical else match.group(0)

            tag["style"] = _CSS_CID_URL.sub(_replace_css_cid, raw_style)

    if not cids:
        return [], []
    if quote_dir is None:
        warnings.append("Quoted content references CIDs without a quote assets directory")
        return cids, []
    if not quote_dir.is_dir():
        raise DraftBuildError(f"Missing quote assets directory: {quote_dir}")

    files: list[_Asset] = []
    for cid in cids:
        hit = exact_map.get(cid) or exact_map.get(f"<{cid}>") or ci_map.get(cid.lower())
        if hit is None:
            warnings.append(f"No quoted asset for CID {cid}")
            continue
        canonical_cid, entry = hit
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            raise DraftBuildError("Invalid filename in cid_map.json")
        filename = entry["filename"]
        if not filename or any(char in filename for char in "/\\:"):
            raise DraftBuildError("Unsafe filename in cid_map.json")
        content_type = entry.get("content_type", "")
        if not isinstance(content_type, str):
            raise DraftBuildError("Invalid content type in cid_map.json")
        files.append(
            _inline_image(quote_dir / filename, canonical_cid, content_type, quote_dir=quote_dir)
        )
    return cids, files


def _embed_images(
    fragment: BeautifulSoup,
    base: Path,
    images: dict[str, _Asset],
    reserved: set[str],
    domain: str,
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
            cid = f"mt_{candidate[:12]}@{domain}"
            while cid.lower() in reserved:
                candidate = hashlib.sha256(candidate.encode("ascii")).hexdigest()
                cid = f"mt_{candidate[:12]}@{domain}"
            item.cid = cid
            reserved.add(cid.lower())
            images[digest] = item
        by_path[path] = f"cid:{images[digest].cid}"
        img["src"] = by_path[path]


def _render(
    meta: DraftMeta, body: str, base: Path, cfg: MailConfig, warnings: list[str], domain: str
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

    quote_assets_path = _local_path(meta.quote_assets_dir, base) if meta.quote_assets_dir else None
    cids, inline = _collect_quoted_cids_and_assets(quote_body, quote_assets_path, warnings)
    quoted_body_html = quote_body.decode_contents() if quote_body is not None else ""
    quoted_header_html = quote_header.decode_contents() if quote_header is not None else ""
    quoted = (
        f"{quoted_header_html}\n{quoted_body_html}"
        if quoted_header_html
        else quoted_body_html
    )

    reserved = {cid.lower() for cid in cids}
    images: dict[str, _Asset] = {}
    content = _markdown(body)
    _embed_images(content, base, images, reserved, domain)
    new_html = content.decode_contents()
    if signature is not None:
        _embed_images(signature, cfg.templates_dir, images, reserved, domain)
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
    sender = extract_email_address(cfg.my_email)
    domain = sender.partition("@")[2] or "local.invalid"
    attachments = [_asset(_local_path(name, base)) for name in meta.attachments]
    plain, html, inline, own_images, resolved_sig_key = _render(
        meta, strip_ref_blocks(body), base, cfg, warnings, domain
    )
    total = _check_size(attachments + inline, cfg.max_attachment_mb)
    for item in own_images:
        if item.size > _LARGE_INLINE_WARNING_BYTES:
            warnings.append(
                f"Large inline image '{item.path.name}' ({item.size / 1024:.0f} KB); "
                "consider resizing to reduce email size."
            )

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
        inline_names = _unique_inline_names(inline)
        for item, inline_name in zip(inline, inline_names, strict=True):
            item.attach(html_part, filename=inline_name)
        if inline:
            html_part.set_param("type", "text/html", header="Content-Type")
    for item in attachments:
        item.attach(msg)
    for part in msg.walk():
        if part is not msg and "MIME-Version" in part:
            del part["MIME-Version"]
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
