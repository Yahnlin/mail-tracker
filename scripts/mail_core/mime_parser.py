"""Decode untrusted mail and keep the original MIME data separate from its preview."""

import base64
import email
import json
import quopri
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.errors import HeaderParseError
from email.header import decode_header
from email.headerregistry import Address
from email.message import Message
from email.utils import formataddr, getaddresses, parsedate_to_datetime
from html import escape, unescape
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import unquote, unquote_to_bytes

import html2text
from bs4 import BeautifulSoup
from imap_tools.imap_utf7 import utf7_decode

from .io_utils import (
    atomic_write_text,
    make_fallback_msg_id,
    sanitize_filename,
    wrap_untrusted_text,
)
from .models import AttachmentInfo, BodySnippetPlan, EmailSummary, ParsedEmail, SafeMailError

QUOTE_HEADER_END_MARKER = "<!-- mail-tracker:quote-header-end -->"
SIG_START_MARKER = "<!-- mail-tracker:sig-start -->"
QUOTE_START_MARKER = "<!-- mail-tracker:quote-start -->"


def decode_bytes_safe(data: bytes, charset: str | None = None) -> str:
    """Handle mislabeled GBK/GB2312 mail, unknown encodings and partial characters."""
    encoding = (charset or "").strip().lower()
    if encoding not in ("gb2312", "gbk"):
        for candidate in (encoding, "utf-8"):
            if candidate:
                try:
                    return data.decode(candidate)
                except (LookupError, ValueError, TypeError):
                    pass
    return data.decode("gb18030", errors="replace")


def _header_part(part: str | bytes, charset: str | None) -> str:
    if isinstance(part, str):
        return part
    if not charset or charset.lower() == "unknown-8bit":
        return decode_bytes_safe(part)
    if charset.lower() not in ("gb2312", "gbk"):
        try:
            return part.decode(charset)
        except (LookupError, ValueError, TypeError):
            pass
    return part.decode("gb18030", errors="replace")


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        # compat32 stores unencoded 8-bit headers as ASCII with surrogate escapes.
        if isinstance(value, str) and re.search(r"[\udc80-\udcff]", value):
            value = decode_bytes_safe(value.encode("utf-8", "surrogateescape"))
        decoded = "".join(_header_part(part, charset) for part, charset in decode_header(value))
    except Exception:
        # Some broken encoded words cannot even be split by decode_header.
        decoded = str(value)
    return re.sub(r"[\r\n]+[ \t]*", " ", decoded).strip()


def decode_imap_utf7(name: str) -> str:
    """Decode only complete modified UTF-7 runs, leaving malformed ones intact."""

    def decode(match: re.Match[str]) -> str:
        try:
            return utf7_decode(match[0].encode("ascii"))
        except ValueError:
            return match[0]

    return re.sub(r"&[A-Za-z0-9+,]*-", decode, name)


def _tiny_dimension(value: str, style: str, key: str) -> bool:
    if re.fullmatch(r"[01](?:px)?", value.strip(), re.I):
        return True
    pattern = rf"(?:^|;)\s*{key}\s*:\s*[01](?:px)?\s*(?:!important\s*)?(?:;|$)"
    return bool(re.search(pattern, style, re.I))


def _clean_html(html: str) -> BeautifulSoup:
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    for tag in reversed(soup.find_all(["script", "style", "noscript", "head"])):
        tag.decompose()
    for image in soup.find_all("img"):
        style = image.get("style", "")
        if all(
            _tiny_dimension(image.get(key, ""), style, key) for key in ("width", "height")
        ):
            image.decompose()
    return soup


def _markdown(soup: BeautifulSoup) -> str:
    converter = html2text.HTML2Text()
    converter.body_width = 0
    converter.ignore_links = False
    converter.bypass_tables = False
    try:
        text = converter.handle(str(soup))
    except Exception:
        # Preserve readable content even when html2text rejects a malformed tag.
        text = soup.get_text(" ", strip=True)
    return re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", text).strip()


def html_to_markdown(html: str) -> str:
    return _markdown(_clean_html(html))


def _addresses(values: list[str]) -> list[str]:
    # Parse before decoding, since an encoded display name can contain commas.
    addresses = []
    try:
        pairs = getaddresses(values)
    except (ValueError, TypeError, IndexError, RecursionError):
        return []
    for name, address in pairs:
        if not address:
            continue
        decoded_name = decode_mime_header(name)
        try:
            if decoded_name.isascii():
                addresses.append(formataddr((decoded_name, address)))
            else:
                # formataddr would re-encode Unicode as RFC 2047. Address keeps
                # the display name readable and still quotes embedded commas.
                addresses.append(str(Address(display_name=decoded_name, addr_spec=address)))
        except (HeaderParseError, ValueError, TypeError, IndexError, RecursionError):
            continue
    return addresses


_ID = re.compile(r"<[^<>\s]+>")


def normalize_message_id(value: str) -> str:
    match = _ID.search(value)
    if match:
        return match[0]
    bare = value.strip("<> \t")
    return f"<{bare}>" if bare else ""


@dataclass
class _Parts:
    plain: list[str] = field(default_factory=list)
    html: list[str] = field(default_factory=list)
    files: list[tuple[AttachmentInfo, bytes]] = field(default_factory=list)


def _leaf_parts(message: Message, root: bool = True) -> Iterator[tuple[Message, bool]]:
    # An attached .eml is a single file. Its body must not enter the outer quote.
    if message.is_multipart() and message.get_content_maintype() == "multipart":
        related = message.get_content_type() == "multipart/related"
        raw_start = message.get_param("start") if related else None
        start = decode_mime_header(raw_start).strip("<> \t") if isinstance(raw_start, str) else ""
        for index, child in enumerate(message.get_payload()):
            # multipart/related can identify the main HTML itself by Content-ID.
            child_cid = decode_mime_header(child.get("Content-ID")).strip("<> \t")
            is_root = (child_cid == start) if start else (index == 0)
            yield from _leaf_parts(child, root=related and is_root)
    else:
        yield message, root


def _parse(raw: bytes) -> tuple[Message, _Parts]:
    try:
        message = email.message_from_bytes(raw, policy=policy.compat32)
    except Exception:
        # Even malformed MIME boundaries should leave a readable message.
        message = email.message_from_bytes(b"\n" + raw, policy=policy.compat32)
    parts = _Parts()
    for part, root in _leaf_parts(message):
        content_type = part.get_content_type()
        disposition = part.get_content_disposition()
        cid = decode_mime_header(part.get("Content-ID")).strip("<> \t") or None
        try:
            filename = decode_mime_header(part.get_filename())
        except (ValueError, TypeError, LookupError, IndexError):
            filename = ""
        if part.get_content_maintype() == "message":
            is_status = content_type == "message/delivery-status"
            filename = filename or ("delivery-status.txt" if is_status else "attachment.eml")
            payload = part.get_payload()
            if isinstance(payload, list):
                # DSNs have a message-level block followed by one per recipient.
                # Joining the children also handles a missing attached message.
                blocks = (child.as_bytes() for child in payload if isinstance(child, Message))
                if is_status:
                    data = b"\n\n".join(block.rstrip(b"\r\n") for block in blocks)
                else:
                    data = b"\n".join(blocks)
            elif isinstance(payload, (str, bytes)):
                data = part.get_payload(decode=True) or b""
            else:
                data = b""
        else:
            data = part.get_payload(decode=True) or b""
        is_body = content_type in ("text/plain", "text/html") and disposition != "attachment"
        if is_body and not filename and (not cid or root):
            try:
                charset = part.get_content_charset()
            except (ValueError, TypeError, LookupError, IndexError):
                charset = None
            target = parts.html if content_type == "text/html" else parts.plain
            target.append(decode_bytes_safe(data, charset))
            continue
        inline = bool(cid) or (disposition == "inline" and content_type.startswith("image/"))
        info = AttachmentInfo(
            filename=filename or cid or "attachment",
            content_type=content_type,
            size=len(data),
            content_id=cid,
            is_inline=inline,
        )
        parts.files.append((info, data))
    return message, parts


def _save_file(info: AttachmentInfo, data: bytes, directory: Path, *, quote: bool = False) -> str:
    """Use exclusive creation so collisions, including concurrent saves, never overwrite."""
    name = Path(sanitize_filename(info.filename))
    for index in count():
        filename = name.name if not index else f"{name.stem}_{index}{name.suffix}"
        if quote and filename.casefold() == "cid_map.json":
            continue
        path = directory / filename
        # Directories can raise PermissionError on Windows. A dangling symlink
        # also occupies the name even though its target does not exist.
        if path.exists() or path.is_symlink():
            continue
        try:
            stream = path.open("xb")
        except FileExistsError:
            continue
        with stream:
            stream.write(data)
        info.filename = filename
        info.saved_path = str(path.resolve())
        return info.saved_path


def _save_files(
    files: Iterable[tuple[AttachmentInfo, bytes]], directory: Path, *, quote: bool = False
) -> list[str]:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        return [_save_file(info, data, directory, quote=quote) for info, data in files]
    except OSError as exc:
        error_type = type(exc).__name__
    # Keep sender-provided paths out of both the message and the exception chain.
    raise SafeMailError(
        f"Failed to save attachment to local downloads directory ({error_type})"
    ) from None


def _extract_summary_from_message(
    message: Message,
    *,
    uid: str = "",
    folder: str = "INBOX",
    seen: bool = False,
    attachments: list[str] | None = None,
    inline_image_count: int = 0,
    fallback_date: str = "",
) -> EmailSummary:
    headers: dict[str, list[str]] = {}
    for key, value in message.raw_items():
        headers.setdefault(key.lower(), []).append(value)

    def header(name: str) -> str:
        for raw_val in headers.get(name, []):
            decoded = decode_mime_header(raw_val)
            if decoded:
                return decoded
        return ""

    sender = ", ".join(_addresses(headers.get("from", [])))
    subject = header("subject")
    date_str = ""
    first_raw_date = ""
    for raw_date in headers.get("date", []):
        decoded_date = decode_mime_header(raw_date)
        if not decoded_date:
            continue
        if not first_raw_date:
            first_raw_date = decoded_date
        try:
            date_str = parsedate_to_datetime(decoded_date).isoformat()
            break
        except (ValueError, TypeError, OverflowError, IndexError):
            continue
    if not date_str:
        date_str = fallback_date or first_raw_date
    msg_id = normalize_message_id(header("message-id")) or make_fallback_msg_id(
        sender, date_str, subject
    )
    att_list = list(attachments or [])
    return EmailSummary(
        uid=uid,
        msg_id=msg_id,
        folder=folder,
        date=date_str,
        sender=sender,
        to=_addresses(headers.get("to", [])),
        cc=_addresses(headers.get("cc", [])),
        subject=subject,
        seen=seen,
        has_attachments=bool(att_list),
        attachments=att_list,
        in_reply_to=normalize_message_id(header("in-reply-to")),
        references=_ID.findall(" ".join(headers.get("references", []))),
        reply_to=", ".join(_addresses(headers.get("reply-to", []))),
        inline_image_count=inline_image_count,
    )


def parse_header_bytes(
    header_bytes: bytes,
    *,
    uid: str = "",
    folder: str = "INBOX",
    seen: bool = False,
    attachments: list[str] | None = None,
    inline_image_count: int = 0,
    fallback_date: str = "",
) -> EmailSummary:
    """Parse raw RFC 5322 header bytes into an EmailSummary without body parsing."""
    try:
        message = email.message_from_bytes(header_bytes, policy=policy.compat32)
    except Exception:
        message = email.message_from_bytes(b"\n" + header_bytes, policy=policy.compat32)
    return _extract_summary_from_message(
        message,
        uid=uid,
        folder=folder,
        seen=seen,
        attachments=attachments,
        inline_image_count=inline_image_count,
        fallback_date=fallback_date,
    )


def _tokenize_imap_segments(segments: list[tuple[bytes, bytes | None]]) -> list[Any]:
    """Tokenize imaplib FETCH segments into strings, raw bytes literals, and parens."""
    tokens: list[Any] = []
    for text, literal in segments:
        pos = 0
        length = len(text)
        while pos < length:
            byte = text[pos]
            if byte in b" \t\r\n":
                pos += 1
                continue
            if byte == ord("("):
                tokens.append("(")
                pos += 1
                continue
            if byte == ord(")"):
                tokens.append(")")
                pos += 1
                continue
            if byte == ord('"'):
                pos += 1
                buf = bytearray()
                while pos < length:
                    ch = text[pos]
                    if ch == ord("\\") and pos + 1 < length:
                        buf.append(text[pos + 1])
                        pos += 2
                        continue
                    if ch == ord('"'):
                        pos += 1
                        break
                    buf.append(ch)
                    pos += 1
                tokens.append(bytes(buf))
                continue
            if byte == ord("{"):
                close = text.find(b"}", pos + 1)
                if close != -1 and text[pos + 1 : close].isdigit():
                    after = close + 1
                    if literal is not None and text[after:].strip() == b"":
                        tokens.append(literal)
                        literal = None
                        pos = length
                        continue
                    size = int(text[pos + 1 : close])
                    if text[after : after + 2] == b"\r\n":
                        start = after + 2
                    elif text[after : after + 1] == b"\n":
                        start = after + 1
                    else:
                        start = after
                    tokens.append(text[start : start + size])
                    pos = start + size
                    continue
            # Atom (including BODY[HEADER.FIELDS (...)]<0> or BODY[1.1]<0>)
            start = pos
            in_brackets = False
            in_quotes = False
            while pos < length:
                ch = text[pos]
                if in_brackets:
                    if in_quotes:
                        if ch == ord("\\") and pos + 1 < length:
                            pos += 2
                            continue
                        if ch == ord('"'):
                            in_quotes = False
                    else:
                        if ch == ord('"'):
                            in_quotes = True
                        elif ch == ord("]"):
                            in_brackets = False
                    pos += 1
                    continue
                if ch == ord("["):
                    in_brackets = True
                    pos += 1
                    continue
                if ch in b" \t\r\n()\"":
                    break
                pos += 1
            atom = text[start:pos].decode("latin-1")
            tokens.append(("ATOM", atom))
        if literal is not None:
            tokens.append(literal)
    return tokens


def _parse_sexp_tokens(tokens: list[Any]) -> list[Any]:
    """Build nested Python lists from IMAP tokens."""
    root: list[Any] = []
    stack: list[list[Any]] = [root]
    for tok in tokens:
        if tok == "(":
            if len(stack) > 64:
                raise ValueError("IMAP response nesting too deep")
            node: list[Any] = []
            stack[-1].append(node)
            stack.append(node)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        elif isinstance(tok, tuple) and tok[0] == "ATOM":
            atom = tok[1]
            if atom.upper() == "NIL":
                stack[-1].append(None)
            elif atom.isdigit():
                stack[-1].append(int(atom))
            else:
                stack[-1].append(atom)
        else:
            stack[-1].append(tok)
    return root


def parse_imap_fetch_records(rows: list[Any]) -> list[dict[str, Any]]:
    """Parse batched imaplib UID FETCH rows into per-message attribute dicts."""
    segments: list[tuple[bytes, bytes | None]] = []
    for row in rows:
        if isinstance(row, tuple) and len(row) >= 2:
            head = row[0] if isinstance(row[0], bytes) else b""
            lit = row[1] if isinstance(row[1], bytes) else b""
            segments.append((head, lit))
        elif isinstance(row, bytes) and row.strip():
            segments.append((row, None))
    if not segments:
        return []

    parsed = _parse_sexp_tokens(_tokenize_imap_segments(segments))
    records: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, list):
            continue
        record: dict[str, Any] = {}
        idx = 0
        while idx + 1 < len(item):
            key = item[idx]
            val = item[idx + 1]
            if isinstance(key, bytes):
                key = key.decode("latin-1")
            if isinstance(key, str):
                record[key.upper()] = val
            idx += 2
        if record:
            records.append(record)
    return records


def _sexp_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return decode_bytes_safe(val, "utf-8")
    return str(val)


def _kv_params(node: Any) -> dict[str, bytes | str]:
    if not isinstance(node, list):
        return {}
    result: dict[str, bytes | str] = {}
    idx = 0
    while idx + 1 < len(node):
        key = _sexp_str(node[idx]).strip().lower()
        val = node[idx + 1]
        if key and val is not None:
            result[key] = val if isinstance(val, (bytes, str)) else str(val)
        idx += 2
    return result


def _decode_param_filename(params: dict[str, bytes | str], base_key: str) -> str:
    """Decode RFC 2047 or RFC 2231 (plain, *, *0/*1 continuations) parameter values."""
    if base_key in params:
        raw = params[base_key]
        text = raw.decode("latin-1") if isinstance(raw, bytes) else raw
        decoded = decode_mime_header(text)
        if decoded:
            return decoded

    star_key = f"{base_key}*"
    if star_key in params:
        raw = params[star_key]
        text = raw.decode("latin-1") if isinstance(raw, bytes) else raw
        charset, _, rest = text.partition("'")
        _, _, encoded = rest.partition("'")
        if encoded:
            return decode_bytes_safe(unquote_to_bytes(encoded), charset or "utf-8").strip()
        return decode_mime_header(text)

    # RFC 2231 continuations: filename*0 / filename*0* / filename*1 / filename*1*
    prefix = f"{base_key}*"
    parts: list[tuple[int, bool, str]] = []
    for key, val in params.items():
        if not key.startswith(prefix) or key == star_key:
            continue
        suffix = key[len(prefix) :]
        extended = suffix.endswith("*")
        num_str = suffix[:-1] if extended else suffix
        if num_str.isdigit():
            text = val.decode("latin-1") if isinstance(val, bytes) else val
            parts.append((int(num_str), extended, text))
    if not parts:
        return ""
    parts.sort(key=lambda item: item[0])
    charset = "utf-8"
    combined = bytearray()
    any_extended = any(ext for _, ext, _ in parts)
    for index, (_, extended, text) in enumerate(parts):
        if extended:
            if index == 0 and "'" in text:
                cs, _, rest = text.partition("'")
                _, _, encoded = rest.partition("'")
                charset = cs or "utf-8"
                combined.extend(unquote_to_bytes(encoded))
            else:
                combined.extend(unquote_to_bytes(text))
        else:
            combined.extend(text.encode("latin-1", "replace"))
    if any_extended:
        return decode_bytes_safe(bytes(combined), charset).strip()
    return decode_mime_header(bytes(combined).decode("latin-1", "replace"))


def parse_bodystructure_tree(tree: Any) -> tuple[list[str], BodySnippetPlan]:
    """Inspect a parsed IMAP BODYSTRUCTURE S-expression without downloading body/attachments."""
    attachments: list[str] = []
    plan = BodySnippetPlan()

    def _child_cid(child: Any) -> str:
        if isinstance(child, list) and len(child) >= 4 and not isinstance(child[0], list):
            return _sexp_str(child[3]).strip()
        return ""

    def _walk(node: Any, prefix: str = "", is_related_root: bool = True) -> None:
        if not isinstance(node, list) or not node:
            return
        if isinstance(node[0], list):
            # Multipart: leading list elements are child parts, followed by subtype string.
            children: list[Any] = []
            idx = 0
            while idx < len(node) and isinstance(node[idx], list):
                children.append(node[idx])
                idx += 1
            subtype = _sexp_str(node[idx]).strip().lower() if idx < len(node) else ""
            mp_params = _kv_params(node[idx + 1]) if idx + 1 < len(node) else {}
            related = subtype == "related"
            start_cid = _sexp_str(mp_params.get("start")).strip("<> \t") if related else ""
            for child_idx, child in enumerate(children, start=1):
                section = f"{prefix}.{child_idx}" if prefix else str(child_idx)
                is_root = related and (
                    (_child_cid(child).strip("<> \t") == start_cid) if start_cid else (child_idx == 1)
                )
                _walk(child, section, is_related_root=is_root)
            return

        if len(node) < 7:
            return
        section = prefix or "1"
        maintype = _sexp_str(node[0]).strip().lower()
        subtype = _sexp_str(node[1]).strip().lower()
        content_type = f"{maintype}/{subtype}"
        params = _kv_params(node[2])
        cid = decode_mime_header(_sexp_str(node[3])).strip("<> \t") or None
        encoding = _sexp_str(node[5]).strip().lower()

        if maintype == "text":
            disp_idx = 9
        elif maintype == "message" and subtype == "rfc822":
            disp_idx = 11
        else:
            disp_idx = 8

        disp_type = ""
        disp_params: dict[str, bytes | str] = {}
        if len(node) > disp_idx and isinstance(node[disp_idx], list) and node[disp_idx]:
            disp_type = _sexp_str(node[disp_idx][0]).strip().lower()
            if len(node[disp_idx]) > 1:
                disp_params = _kv_params(node[disp_idx][1])

        filename = _decode_param_filename(disp_params, "filename") or _decode_param_filename(
            params, "name"
        )
        if maintype == "message":
            is_status = content_type == "message/delivery-status"
            filename = filename or ("delivery-status.txt" if is_status else "attachment.eml")
            attachments.append(filename)
            return

        is_body = (
            content_type in ("text/plain", "text/html")
            and disp_type != "attachment"
            and not filename
            and (not cid or is_related_root)
        )
        if is_body:
            charset = _sexp_str(params.get("charset")).strip() or None
            if content_type == "text/plain" and not plan.plain_section:
                plan.plain_section = section
                plan.plain_charset = charset
                plan.plain_encoding = encoding
            elif content_type == "text/html" and not plan.html_section:
                plan.html_section = section
                plan.html_charset = charset
                plan.html_encoding = encoding
            return

        inline = bool(cid) or (disp_type == "inline" and content_type.startswith("image/"))
        if inline:
            if content_type.startswith("image/"):
                plan.inline_image_count += 1
        else:
            attachments.append(filename or cid or "attachment")

    _walk(tree)
    return attachments, plan


def parse_bodystructure(raw_bs: bytes | str) -> tuple[list[str], BodySnippetPlan]:
    """Parse a raw IMAP BODYSTRUCTURE string/bytes into attachments and snippet plan."""
    data = raw_bs.encode("latin-1") if isinstance(raw_bs, str) else raw_bs
    parsed = _parse_sexp_tokens(_tokenize_imap_segments([(data, None)]))
    if not parsed:
        return [], BodySnippetPlan()
    return parse_bodystructure_tree(parsed[0])


def decode_partial_body_snippet(
    raw_fragment: bytes,
    *,
    content_type: str = "text/plain",
    charset: str | None = None,
    encoding: str | None = None,
) -> str:
    """Decode a truncated BODY.PEEK[section]<0.N> payload into a clean 200-char snippet."""
    if not raw_fragment:
        return ""
    enc = (encoding or "").strip().lower()
    if enc == "base64":
        cleaned = re.sub(rb"[^A-Za-z0-9+/=]", b"", raw_fragment)
        usable = len(cleaned) - (len(cleaned) % 4)
        if usable <= 0:
            return ""
        try:
            decoded_bytes = base64.b64decode(cleaned[:usable], validate=False)
        except Exception:
            return ""
    elif enc in ("quoted-printable", "quoted_printable"):
        trimmed = raw_fragment
        if trimmed.endswith(b"="):
            trimmed = trimmed[:-1]
        elif len(trimmed) >= 2 and trimmed[-2:-1] == b"=":
            trimmed = trimmed[:-2]
        try:
            decoded_bytes = quopri.decodestring(trimmed)
        except Exception:
            decoded_bytes = trimmed
    else:
        decoded_bytes = raw_fragment

    text = decode_bytes_safe(decoded_bytes, charset)
    if content_type.lower() == "text/html":
        # Drop an incomplete trailing tag caused by byte-offset truncation.
        last_lt = text.rfind("<")
        if last_lt > text.rfind(">"):
            text = text[:last_lt]
        text = _clean_html(text).get_text(" ", strip=True)
    return " ".join(text.split())[:200]


def _format_quote_date(date_str: str) -> str:
    text = (date_str or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
        except (ValueError, TypeError, OverflowError, IndexError):
            return text
    if dt.tzinfo is not None:
        offset = dt.strftime("%z")
        tz_label = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
        return f"{dt.strftime('%Y-%m-%d %H:%M')} ({tz_label})" if tz_label else dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d %H:%M")


def build_quote_header_html(summary: EmailSummary, *, mode: str = "reply") -> str:
    """Render a NetEase Mail Master style header card with strictly inline styles."""
    title = "---- Forwarded Message ----" if mode == "forward" else "---- Replied Message ----"
    rows: list[tuple[str, str]] = [
        ("From", summary.sender),
        ("Date", _format_quote_date(summary.date)),
        ("To", ", ".join(summary.to)),
    ]
    if summary.cc:
        rows.append(("Cc", ", ".join(summary.cc)))
    rows.append(("Subject", summary.subject))

    tr_html = "".join(
        "<tr>"
        '<td style="border: none; padding: 1px 10px 1px 0; color: #7f8792; '
        'white-space: nowrap; vertical-align: top; width: 56px; font-weight: normal;">'
        f"{escape(label, quote=True)}</td>"
        '<td style="border: none; padding: 1px 0; color: #24292f; word-break: break-word;">'
        f"{escape(val, quote=True)}</td>"
        "</tr>"
        for label, val in rows
    )
    return (
        '<div class="mt-quote-header" style="margin: 16px 0 12px 0; '
        "font-family: Arial, 'Microsoft YaHei', sans-serif; font-size: 12px; "
        'line-height: 1.6; color: #595959;">'
        f'<div style="margin-bottom: 8px; color: #7f8792; font-size: 12px;">{title}</div>'
        '<div style="background-color: #f5f6f7; border-radius: 6px; padding: 10px 14px; color: #24292f;">'
        '<table role="presentation" style="border: none; border-collapse: collapse; width: 100%; '
        'margin: 0; font-size: 12px; line-height: 1.6; color: #24292f;">'
        f"{tr_html}"
        "</table>"
        "</div>"
        "</div>"
    )


def parse_raw_email(
    raw_bytes: bytes,
    *,
    uid: str = "",
    folder: str = "INBOX",
    seen: bool = False,
    save_attachments_dir: Path | None = None,
    fallback_date: str = "",
) -> ParsedEmail:
    message, parts = _parse(raw_bytes)
    attachments, inline_assets = [], []
    if save_attachments_dir is not None:
        _save_files(parts.files, save_attachments_dir)
    for info, _ in parts.files:
        (inline_assets if info.is_inline else attachments).append(info)

    inline_image_count = sum(
        1 for info in inline_assets if info.content_type.lower().startswith("image/")
    )
    summary = _extract_summary_from_message(
        message,
        uid=uid,
        folder=folder,
        seen=seen,
        attachments=[info.filename for info in attachments],
        inline_image_count=inline_image_count,
        fallback_date=fallback_date,
    )
    plain = "\n".join(parts.plain)
    raw_html = "\n".join(parts.html) if parts.html else None
    markdown = snippet = plain
    if raw_html is not None:
        soup = _clean_html(raw_html)
        markdown = _markdown(soup)
        if not plain.strip():
            snippet = soup.get_text(" ", strip=True)
    return ParsedEmail(
        summary=summary,
        body_markdown=markdown,
        body_plain=plain,
        raw_html=raw_html,
        attachments=attachments,
        inline_assets=inline_assets,
        snippet=" ".join(snippet.split())[:200],
    )


def extract_quote_bundle(
    raw_bytes: bytes,
    quote_html_path: Path,
    quote_assets_dir: Path,
    *,
    quote_mode: str | None = None,
) -> tuple[str, str, list[AttachmentInfo]]:
    message, parts = _parse(raw_bytes)
    html_content = "\n".join(parts.html)
    if not parts.html:
        plain = escape("\n".join(parts.plain))
        html_content = f"<div><pre>{plain}</pre></div>"
    if quote_mode is not None:
        summary = _extract_summary_from_message(message)
        header_card = build_quote_header_html(summary, mode=quote_mode)
        html_content = f"{header_card}\n{QUOTE_HEADER_END_MARKER}\n{html_content}"
    atomic_write_text(quote_html_path, html_content)
    inline_files = [(info, data) for info, data in parts.files if info.is_inline]
    _save_files(inline_files, quote_assets_dir, quote=True)
    assets = [info for info, _ in inline_files]
    cid_map = {
        info.content_id: {"filename": info.filename, "content_type": info.content_type}
        for info in assets if info.content_id
    }
    atomic_write_text(
        quote_assets_dir / "cid_map.json", json.dumps(cid_map, ensure_ascii=False, indent=2)
    )
    return str(quote_html_path), str(quote_assets_dir), assets


def save_regular_attachments(raw_bytes: bytes, dest_dir: Path) -> list[str]:
    _, parts = _parse(raw_bytes)
    regular = ((info, data) for info, data in parts.files if not info.is_inline)
    return _save_files(regular, dest_dir)


def _split_html_quote_for_pull(full_html: str) -> tuple[str, str]:
    """Separate editable draft content from an existing quoted thread block."""
    if QUOTE_START_MARKER in full_html:
        before, _, after = full_html.partition(QUOTE_START_MARKER)
        try:
            soup = BeautifulSoup(after, "lxml")
        except Exception:
            soup = BeautifulSoup(after, "html.parser")
        wrapper = soup.select_one(".mt-quote-wrapper")
        quote_html = wrapper.decode_contents() if wrapper is not None else after.strip()
        return before, quote_html

    try:
        soup = BeautifulSoup(full_html, "lxml")
    except Exception:
        soup = BeautifulSoup(full_html, "html.parser")
    root = soup.body or soup

    # 1. Whole quote wrapper preserved by client
    for selector in (
        ".mt-quote-wrapper",
        "#netease_mail_quote",
        ".netease_mail_quote",
        "#divRplyFwdMsg",
        ".foxmail_quote",
    ):
        node = root.select_one(selector)
        if node is not None:
            quote_html = node.decode_contents() if selector == ".mt-quote-wrapper" else str(node)
            node.decompose()
            return root.decode_contents(), quote_html

    # 2. Client unwrapped .mt-quote-wrapper but kept .mt-quote-header or divider line
    marker_node = root.select_one(".mt-quote-header")
    if marker_node is None:
        for candidate in root.find_all(["div", "p"]):
            txt = " ".join(candidate.get_text(" ", strip=True).split())
            if txt in ("---- Replied Message ----", "---- Forwarded Message ----"):
                parent = candidate.parent
                if parent is not None and parent is not root and len(list(parent.children)) <= 6:
                    marker_node = parent
                else:
                    marker_node = candidate
                break

    if marker_node is not None:
        collected = [str(marker_node)]
        for sib in list(marker_node.find_next_siblings()):
            collected.append(str(sib))
            sib.extract()
        marker_node.extract()
        return root.decode_contents(), "\n".join(collected)

    return full_html, ""


def _html_body_to_editable_markdown(
    html_fragment: str, cid_to_rel: dict[str, str]
) -> str:
    """Convert editable draft HTML to Markdown, rewriting CIDs and keeping sized <img> tags."""
    soup = _clean_html(html_fragment)
    img_placeholders: dict[str, str] = {}
    for idx, img in enumerate(soup.find_all("img", src=True)):
        raw_src = str(img["src"]).strip()
        if raw_src.lower().startswith("cid:"):
            cid_key = unquote(unescape(raw_src[4:])).strip("<> \t").lower()
            mapped = cid_to_rel.get(cid_key)
            if mapped:
                img["src"] = mapped
        width = str(img.get("width") or "").strip()
        height = str(img.get("height") or "").strip()
        if width or height:
            src_val = escape(str(img["src"]), quote=True)
            alt_val = escape(str(img.get("alt") or ""), quote=True)
            attrs = [f'src="{src_val}"']
            if width:
                attrs.append(f'width="{escape(width, quote=True)}"')
            if height:
                attrs.append(f'height="{escape(height, quote=True)}"')
            if alt_val:
                attrs.append(f'alt="{alt_val}"')
            token = f"MTIMGPLACEHOLDER{idx}END"
            img_placeholders[token] = f"<img {' '.join(attrs)} />"
            img.replace_with(token)

    md = _markdown(soup)
    for token, html_tag in img_placeholders.items():
        md = md.replace(token, html_tag)
    return md


def extract_draft_for_edit(
    raw_bytes: bytes,
    *,
    uid: str,
    folder: str,
    quote_html_path: Path,
    quote_assets_dir: Path,
    quote_html_rel: str,
    quote_assets_rel: str,
    attachments_dir: Path,
    fallback_date: str = "",
    resolve_signature_hint: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Reconstruct an editable local Markdown draft from a server IMAP Drafts message."""
    message, parts = _parse(raw_bytes)
    headers: dict[str, list[str]] = {}
    for key, value in message.raw_items():
        headers.setdefault(key.lower(), []).append(value)

    def first_header(name: str) -> str:
        for val in headers.get(name, []):
            decoded = decode_mime_header(val)
            if decoded:
                return decoded
        return ""

    summary = _extract_summary_from_message(
        message, uid=uid, folder=folder, fallback_date=fallback_date
    )
    bcc = _addresses(headers.get("bcc", []))
    draft_nonce = first_header("x-mail-tracker-nonce")
    sig_hint = first_header("x-mail-tracker-signature")
    raw_msg_id = normalize_message_id(first_header("message-id"))

    warnings: list[str] = []
    regular_files = [(info, data) for info, data in parts.files if not info.is_inline]
    attachment_paths = _save_files(regular_files, attachments_dir) if regular_files else []

    inline_files = [(info, data) for info, data in parts.files if info.is_inline]
    used_assets_rel = ""
    cid_to_rel: dict[str, str] = {}
    if inline_files:
        _save_files(inline_files, quote_assets_dir, quote=True)
        assets = [info for info, _ in inline_files]
        cid_map = {
            info.content_id: {"filename": info.filename, "content_type": info.content_type}
            for info in assets
            if info.content_id
        }
        atomic_write_text(
            quote_assets_dir / "cid_map.json",
            json.dumps(cid_map, ensure_ascii=False, indent=2),
        )
        used_assets_rel = quote_assets_rel
        for info in assets:
            if info.content_id:
                cid_to_rel[info.content_id.strip("<> \t").lower()] = (
                    f"{quote_assets_rel}/{info.filename}"
                )

    used_quote_rel = ""
    signature = "none"
    if not parts.html:
        fmt = "plain"
        body_markdown = "\n".join(parts.plain).strip()
        if body_markdown:
            body_markdown += "\n"
    else:
        fmt = "html"
        full_html = "\n".join(parts.html)
        before_quote, quote_html = _split_html_quote_for_pull(full_html)
        if quote_html.strip():
            atomic_write_text(quote_html_path, quote_html)
            used_quote_rel = quote_html_rel

        editable_html = before_quote
        detected_sig = sig_hint
        stripped_sig = False
        if SIG_START_MARKER in before_quote:
            body_part, _, sig_part = before_quote.partition(SIG_START_MARKER)
            if not detected_sig:
                sig_soup = BeautifulSoup(sig_part, "html.parser")
                sig_div = sig_soup.select_one(".mt-signature")
                if sig_div is not None and sig_div.get("data-mt-sig"):
                    detected_sig = str(sig_div.get("data-mt-sig")).strip()
            if detected_sig and resolve_signature_hint is not None:
                resolved_key = resolve_signature_hint(detected_sig)
                if resolved_key:
                    signature = resolved_key
                    editable_html = body_part
                    stripped_sig = True
        else:
            # Client may have stripped HTML comments while preserving .mt-signature wrapper.
            before_soup = BeautifulSoup(before_quote, "html.parser")
            sig_div = before_soup.select_one(".mt-signature")
            if sig_div is not None:
                if not detected_sig and sig_div.get("data-mt-sig"):
                    detected_sig = str(sig_div.get("data-mt-sig")).strip()
                if detected_sig and resolve_signature_hint is not None:
                    resolved_key = resolve_signature_hint(detected_sig)
                    if resolved_key:
                        signature = resolved_key
                        sig_div.decompose()
                        editable_html = before_soup.decode_contents()
                        stripped_sig = True

        if not draft_nonce and not stripped_sig:
            warnings.append(
                "Draft was modified or created externally (no X-Mail-Tracker-Nonce); "
                "signature set to 'none' to avoid duplicating an embedded signature."
            )

        body_markdown = _html_body_to_editable_markdown(editable_html, cid_to_rel)
        if body_markdown:
            body_markdown += "\n"

    subj_lower = summary.subject.lstrip().lower()
    if summary.in_reply_to or summary.references:
        mode = "reply"
    elif any(subj_lower.startswith(p) for p in ("fwd:", "fw:", "转发:", "转发：")):
        mode = "forward"
    else:
        mode = "new"

    return {
        "summary": summary,
        "bcc": bcc,
        "mode": mode,
        "format": fmt,
        "signature": signature,
        "draft_nonce": draft_nonce,
        "draft_message_id": raw_msg_id,
        "quote_html_rel": used_quote_rel,
        "quote_assets_rel": used_assets_rel,
        "attachments": attachment_paths,
        "body_markdown": body_markdown,
        "warnings": warnings,
    }


def format_untrusted_email_output(parsed: ParsedEmail) -> tuple[str, str]:
    summary = parsed.summary
    regular = [info.filename for info in parsed.attachments] or summary.attachments
    names = [*regular, *(info.filename for info in parsed.inline_assets)]
    text = "\n".join([
        f"Message-ID: {summary.msg_id}",
        f"From: {summary.sender}",
        f"Reply-To: {summary.reply_to}",
        f"To: {', '.join(summary.to)}",
        f"Cc: {', '.join(summary.cc)}",
        f"Date: {summary.date}",
        f"Subject: {summary.subject}",
        f"Attachments: {', '.join(names)}",
        "",
        parsed.body_markdown,
    ])
    return wrap_untrusted_text(text, label="EMAIL_DATA")
