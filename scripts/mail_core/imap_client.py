"""IMAP access. Only draft replacement may select a mailbox for writing."""

import imaplib
import re
import ssl
from collections.abc import Iterator
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
from functools import wraps
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from imap_tools import AND, MailBox, MailBoxUnencrypted
from imap_tools.utils import encode_folder, quote

from .config import MailConfig, resolve_env_path
from .io_utils import atomic_write_yaml, detect_onedrive_conflicts, read_yaml, sanitize_filename
from .mime_parser import (
    decode_imap_utf7,
    decode_partial_body_snippet,
    normalize_message_id,
    parse_bodystructure_tree,
    parse_header_bytes,
    parse_imap_fetch_records,
    parse_raw_email,
)
from .models import (
    BodySnippetPlan,
    EmailSummary,
    FolderInfo,
    ParsedEmail,
    ResolvedFolders,
    SafeMailError,
    to_dict,
)


_NAMES = {
    "inbox": ("INBOX",),
    "sent": ("Sent", "Sent Items", "Sent Messages", "已发送"),
    "drafts": ("Drafts", "草稿箱", "草稿"),
    "trash": ("Trash", "Deleted Items", "已删除"),
}
_SPECIAL = {"sent", "drafts", "trash", "junk", "archive"}
_LIST = re.compile(rb'^\(([^)]*)\)\s+("(?:\\.|[^"])*"|NIL)\s+(.+)$', re.I)
_UID = re.compile(r"[1-9][0-9]{0,9}")
_APPENDUID = re.compile(rb"\[APPENDUID\s+[1-9]\d*\s+([1-9]\d*)\]", re.I)
_COPYUID = re.compile(rb"\[COPYUID\s+[1-9]\d*\s+[1-9]\d*\s+([1-9]\d*)\]", re.I)
_COPYUID_BARE = re.compile(rb"^\s*[1-9]\d*\s+[1-9]\d*\s+([1-9]\d*)\s*$")
_HEADER_FETCH_FIELDS = "MESSAGE-ID FROM TO CC SUBJECT DATE IN-REPLY-TO REFERENCES REPLY-TO"
_HEADER_FETCH_QUERY = (
    f"(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({_HEADER_FETCH_FIELDS})] BODYSTRUCTURE)"
)
_HEADER_BATCH_SIZE = 50
_SNIPPET_BATCH_SIZE = 25
_SNIPPET_PLAIN_BYTES = 4096
_SNIPPET_HTML_BYTES = 16384


def _safe_operation(method):
    """Keep even the exception chain of a failed login out of caller diagnostics."""

    @wraps(method)
    def call(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            cfg = self.cfg
            if isinstance(exc, SafeMailError) and self._redact(str(exc)) == str(exc):
                raise
            # Login errors can include the entire command, escaped or encoded.
            detail = "Connection or login failed" if method.__name__ == "connect" else str(exc)
            error = self._redact(
                f"IMAP operation failed ({cfg.imap_host}:{cfg.imap_port}): "
                f"{type(exc).__name__}: {detail}"
            )
        raise SafeMailError(error) from None

    return call


def _checked(result: tuple, command: str) -> list:
    status, data = result
    if status != "OK":
        raise RuntimeError(f"Server rejected {command}")
    return data


def _uids(result: tuple, command: str = "UID SEARCH") -> list[str]:
    rows = _checked(result, command)
    matches = [uid for row in rows if row for uid in row.decode("ascii").split()]
    if any(not _UID.fullmatch(uid) for uid in matches):
        raise ValueError("Invalid UID in server response")
    return matches


def _unquote(value: bytes) -> str:
    if value.startswith(b'"') and value.endswith(b'"'):
        value = re.sub(rb'\\(["\\])', rb"\1", value[1:-1])
    return value.decode("utf-8", "replace")


def _selectable(folder: FolderInfo) -> bool:
    return not any(flag.casefold() in (r"\noselect", r"\nonexistent") for flag in folder.flags)


def _date_key(summary: EmailSummary | bytes) -> float:
    """Rank Date headers and parsed summaries identically, with invalid dates last."""
    try:
        if isinstance(summary, bytes):
            header = BytesHeaderParser().parsebytes(summary).get("Date", "")
            stamp = parsedate_to_datetime(str(header))
        else:
            stamp = datetime.fromisoformat(summary.date)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp()
    except (ValueError, TypeError, IndexError, OverflowError, OSError):
        return float("-inf")


def _since(days: int | None) -> date | None:
    return date.today() - timedelta(days=days) if days is not None else None


def _resolve_date_bounds(
    *, days: int | None = None, since: str | None = None, until: str | None = None
) -> tuple[date | None, date | None]:
    has_explicit = bool((since and since.strip()) or (until and until.strip()))
    if has_explicit:
        start = date.fromisoformat(since.strip()) if since and since.strip() else None
        end = date.fromisoformat(until.strip()) if until and until.strip() else None
        if start is not None and end is not None and start > end:
            raise ValueError("since date must not be after until date")
        return start, end
    if days is not None:
        return _since(days), None
    return None, None


def _build_date_criteria(
    *, unread_only: bool = False, start_date: date | None = None, end_date: date | None = None
) -> str:
    # Buffer IMAP SINCE/BEFORE slightly for timezone skew; exact Date filtering runs locally.
    imap_gte = start_date - timedelta(days=1) if start_date is not None else None
    imap_lt = end_date + timedelta(days=2) if end_date is not None else None
    return str(
        AND(
            all=True,
            seen=False if unread_only else None,
            date_gte=imap_gte,
            date_lt=imap_lt,
        )
    )


def _local_header_date(summary_or_bytes: EmailSummary | bytes) -> date | None:
    try:
        if isinstance(summary_or_bytes, bytes):
            header = BytesHeaderParser().parsebytes(summary_or_bytes).get("Date", "")
            stamp = parsedate_to_datetime(str(header))
        else:
            stamp = datetime.fromisoformat(summary_or_bytes.date)
        if stamp.tzinfo is not None:
            return stamp.astimezone().date()
        return stamp.date()
    except (ValueError, TypeError, IndexError, OverflowError, OSError):
        return None


def _in_date_range(
    msg_date: date | None, start_date: date | None, end_date: date | None
) -> bool:
    if msg_date is None:
        return True
    if start_date is not None and msg_date < start_date:
        return False
    if end_date is not None and msg_date > end_date:
        return False
    return True


def _record_header_bytes(record: dict[str, Any]) -> bytes:
    for key, val in record.items():
        if key.startswith("BODY[HEADER") or key == "BODY[]":
            if isinstance(val, bytes):
                return val
            if isinstance(val, str):
                return val.encode("utf-8", "replace")
    return b""


def _record_seen_flag(record: dict[str, Any]) -> bool:
    flags = record.get("FLAGS")
    if not isinstance(flags, list):
        return False
    return any(
        (item.decode("latin-1") if isinstance(item, bytes) else str(item)).lower() == "\\seen"
        for item in flags
    )


def _parse_internaldate_value(raw_val: bytes | str | None) -> str:
    if not raw_val:
        return ""
    text = raw_val.decode("ascii", "replace") if isinstance(raw_val, bytes) else str(raw_val)
    cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip().strip('"')
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return ""
    try:
        return datetime.strptime(cleaned, "%d-%b-%Y %H:%M:%S %z").isoformat()
    except ValueError:
        try:
            return parsedate_to_datetime(cleaned).isoformat()
        except (ValueError, TypeError, OverflowError, IndexError):
            return ""


def _parse_internaldate(attributes: bytes) -> str:
    match = re.search(rb'\bINTERNALDATE\s+"([^"]+)"', attributes, re.I)
    if not match:
        return ""
    return _parse_internaldate_value(match[1])


def _fetch_literals(rows: list) -> Iterator[tuple[str, bytes, bool]]:
    """Pair each imaplib body literal with its UID and flags, in either wire order."""
    for index, row in enumerate(rows):
        if not isinstance(row, tuple):
            continue
        attributes, raw = row
        tail_idx = index + 1
        while tail_idx < len(rows) and isinstance(rows[tail_idx], bytes):
            attributes += b" " + rows[tail_idx]
            tail_idx += 1
        uid = re.search(rb"\bUID\s+(\d+)\b", attributes, re.I)
        flags = re.search(rb"\bFLAGS\s*\(([^)]*)\)", attributes, re.I)
        seen = bool(flags and b"\\seen" in flags[1].lower().split())
        yield uid[1].decode() if uid else "", raw, seen


def _fetch_literals_with_date(rows: list) -> Iterator[tuple[str, bytes, bool, str]]:
    """Pair each imaplib body literal with UID, Seen flag, and optional INTERNALDATE."""
    for index, row in enumerate(rows):
        if not isinstance(row, tuple):
            continue
        attributes, raw = row
        tail_idx = index + 1
        while tail_idx < len(rows) and isinstance(rows[tail_idx], bytes):
            attributes += b" " + rows[tail_idx]
            tail_idx += 1
        uid = re.search(rb"\bUID\s+(\d+)\b", attributes, re.I)
        flags = re.search(rb"\bFLAGS\s*\(([^)]*)\)", attributes, re.I)
        seen = bool(flags and b"\\seen" in flags[1].lower().split())
        internal_date = _parse_internaldate(attributes)
        yield uid[1].decode() if uid else "", raw, seen, internal_date


class MailImapClient:
    def __init__(self, cfg: MailConfig):
        self.cfg = cfg
        self._mailbox: MailBox | MailBoxUnencrypted | None = None
        self.last_draft_warnings: list[str] = []
        self.last_draft_replace_result: dict[str, Any] = {
            "moved_old_uid": None,
            "old_draft_status": None,
            "trash_folder": None,
        }
        self._last_internal_date: str = ""

    def _redact(self, text: str) -> str:
        for secret in (self.cfg.mail_password, self.cfg.mail_user):
            if secret:
                for form in (repr(secret)[1:-1], quote(secret)[1:-1], secret):
                    text = text.replace(form, "[redacted]")
        return text

    def __enter__(self) -> "MailImapClient":
        return self.connect()

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if exc_type is None:
            self.close()
        else:
            with suppress(SafeMailError):
                self.close()

    @_safe_operation
    def connect(self) -> "MailImapClient":
        if self._mailbox is not None:
            return self
        cfg = self.cfg
        if cfg.imap_ssl:
            context = ssl.create_default_context()
            if not cfg.tls_reject_unauthorized:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            box = MailBox(cfg.imap_host, port=cfg.imap_port, ssl_context=context)
        else:
            box = MailBoxUnencrypted(cfg.imap_host, port=cfg.imap_port)
        try:
            # imap-tools otherwise selects INBOX read/write as part of login.
            box.login(cfg.mail_user, cfg.mail_password, initial_folder=None)
        except Exception:
            with suppress(Exception):
                box.logout()
            raise
        self._mailbox = box
        return self

    @_safe_operation
    def close(self) -> None:
        box, self._mailbox = self._mailbox, None
        if box is not None:
            box.logout()

    @property
    def _client(self):
        if self._mailbox is None:
            self.connect()
        return self._mailbox.client

    @property
    def _capabilities(self) -> set[str]:
        return {
            (cap.decode("ascii") if isinstance(cap, bytes) else cap).upper()
            for cap in self._client.capabilities
        }

    @_safe_operation
    def list_folders(self) -> list[FolderInfo]:
        folders = []
        # imaplib returns either a quoted name or a (prefix, literal) pair.
        for row in _checked(self._client.list(), "LIST"):
            if not row:
                continue
            line, literal = row if isinstance(row, tuple) else (row, None)
            match = _LIST.match(line)
            if not match:
                continue
            flags = match[1].decode("ascii", "replace").split()
            raw = _unquote(match[3]) if literal is None else literal.decode("utf-8", "replace")
            uses = (flag[1:].casefold() for flag in flags if flag.startswith("\\"))
            folders.append(FolderInfo(
                name=decode_imap_utf7(raw),
                raw_name=raw,
                delimiter=_unquote(match[2]),
                flags=flags,
                special_use=next((use for use in uses if use in _SPECIAL), None),
            ))
        return folders

    def _resolve(self, folders: list[FolderInfo]) -> ResolvedFolders:
        available = [item for item in folders if _selectable(item)]

        def find(role: str, override: str = "") -> str | None:
            if override.strip():
                return decode_imap_utf7(override)
            for item in available:
                if any(flag.casefold() == "\\" + role for flag in item.flags):
                    return item.name
            for name in _NAMES[role]:
                for item in available:
                    if name.casefold() in (item.name.casefold(), item.raw_name.casefold()):
                        return item.name
            return None

        return ResolvedFolders(
            inbox=find("inbox", self.cfg.folder_inbox) or "INBOX",
            sent=find("sent", self.cfg.folder_sent),
            drafts=find("drafts", self.cfg.folder_drafts),
            trash=find("trash", self.cfg.folder_trash),
        )

    @_safe_operation
    def resolve_folders(self) -> ResolvedFolders:
        return self._resolve(self.list_folders())

    def doctor_check(self, *, env_path: Path | str | None = None) -> dict[str, Any]:
        """Check IMAP and local storage independently, even when login fails."""
        cfg = self.cfg
        resolved_env = resolve_env_path(env_path)
        warnings = []
        result = {
            "imap_ok": False,
            "host": self._redact(cfg.imap_host),
            "port": cfg.imap_port,
            "ssl": cfg.imap_ssl,
            "env_path": str(resolved_env),
            "env_file_exists": resolved_env.is_file(),
            "data_dir": str(cfg.mail_tracker_data_dir),
            "temp_dir": str(cfg.mail_tracker_temp_dir),
            "resolved_folders": {},
            "folder_count": 0,
            "data_dir_ok": False,
            "onedrive_conflicts": [],
            "warnings": warnings,
        }
        owns_connection = self._mailbox is None
        try:
            folders = self.list_folders()
            resolved = self._resolve(folders)
            result["resolved_folders"] = {
                role: self._redact(name) if name else None for role, name in to_dict(resolved).items()
            }
            result["folder_count"] = len(folders)
            result["imap_ok"] = True
            if not resolved.sent:
                warnings.append("Sent folder not found")
            if not resolved.drafts:
                warnings.append("Drafts folder not found")
        except SafeMailError as exc:
            warnings.append(str(exc))
        finally:
            if owns_connection:
                try:
                    self.close()
                except SafeMailError as exc:
                    warnings.append(str(exc))

        data_dir = cfg.mail_tracker_data_dir
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                dir=data_dir, prefix=".mail-probe-", suffix=".yaml", delete=False
            ) as fp:
                probe = Path(fp.name)
            try:
                atomic_write_yaml(probe, {"probe": True})
                if read_yaml(probe) != {"probe": True}:
                    raise ValueError("YAML probe verification failed")
            finally:
                probe.unlink(missing_ok=True)
            result["data_dir_ok"] = True
        except Exception as exc:
            warnings.append(f"Mail tracker data dir read/write failed ({type(exc).__name__})")
        try:
            result["onedrive_conflicts"] = [
                self._redact(str(path)) for path in detect_onedrive_conflicts(data_dir)
            ]
            if result["onedrive_conflicts"]:
                warnings.append("Possible OneDrive conflicts found")
        except OSError:
            warnings.append("Could not check for OneDrive conflicts")
        return result

    def _examine(self, folder: str, *, allow_missing: bool = False) -> bool:
        result = self._client.select(encode_folder(folder), readonly=True)
        if allow_missing and result[0] == "NO":
            return False
        _checked(result, "EXAMINE")
        return True

    def _literal_search(self, prefix: str, value: str) -> list[str]:
        """Let imaplib count the UTF-8 bytes and wait for the server continuation."""
        client = self._client
        command = prefix.encode("ascii")
        literal = value.encode("utf-8")

        def submit(*charset: str) -> tuple:
            client.literal = literal
            try:
                return client.uid("SEARCH", *charset, command)
            finally:
                # Clear pending data even if the command fails before transmission.
                client.literal = None

        try:
            result = submit("CHARSET", "UTF-8")
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as exc:
            # imaplib raises for a tagged BAD response.
            if "BAD" not in str(exc).upper() and "CHARSET" not in str(exc).upper():
                raise
            result = submit()
        else:
            if result[0] in ("NO", "BAD"):
                # Some servers accept UTF-8 literals but reject explicit CHARSET.
                result = submit()
        return _uids(result)

    def _search(
        self, criteria: str = "", *, newest: int | None = None,
        fields: dict[str, str | None] | None = None,
    ) -> list[str]:
        if re.search(r"[\r\n\x00]", criteria):
            raise ValueError("Invalid IMAP search criteria")
        keys = [criteria] if criteria else []
        literals = []
        for key, value in (fields or {}).items():
            if value is None:
                continue
            if re.search(r"[\r\n\x00]", value):
                raise ValueError("Invalid IMAP search criteria")
            if value.isascii():
                keys.append(f"{key} {quote(value)}")
            else:
                literals.append((key, value))
        if literals:
            # imaplib supports one trailing literal per command. Intersect the
            # results to retain AND semantics for multiple non-ASCII criteria.
            key, value = literals[0]
            found = set(self._literal_search(" ".join([*keys, key]), value))
            for key, value in literals[1:]:
                if not found:
                    break
                found.intersection_update(self._literal_search(key, value))
            matches = list(found)
        else:
            query = " ".join(keys).encode("ascii")
            if newest is not None and "SORT" in self._capabilities:
                response = self._client.uid("SORT", "(REVERSE DATE)", "UTF-8", query)
                return _uids(response, "UID SORT")
            matches = _uids(self._client.uid("SEARCH", query))
        matches.sort(key=int, reverse=True)
        if newest is not None and len(matches) > newest:
            # Imported mail can have high UIDs but old dates. On servers without
            # SORT, rank by date before downloading a limited set of full bodies.
            dates = {}
            for start in range(0, len(matches), 200):
                batch = ",".join(matches[start:start + 200])
                response = self._client.uid("FETCH", batch, "(UID BODY.PEEK[HEADER.FIELDS (DATE)])")
                for uid, headers, _ in _fetch_literals(_checked(response, "UID FETCH")):
                    dates[uid] = _date_key(headers)
            matches.sort(key=lambda uid: dates.get(uid, float("-inf")), reverse=True)
        return matches

    def _peek(self, uid: str, *, allow_missing: bool = False) -> tuple[bytes, bool] | None:
        if not _UID.fullmatch(uid):
            raise ValueError("Expected a single numeric UID")
        self._last_internal_date = ""
        result = self._client.uid("FETCH", uid, "(UID FLAGS INTERNALDATE BODY.PEEK[])")
        if allow_missing and result[0] == "NO":
            return None
        for actual, raw, seen, internal_date in _fetch_literals_with_date(
            _checked(result, "UID FETCH")
        ):
            if not actual or actual == uid:
                self._last_internal_date = internal_date
                return raw, seen
        return None

    def _fetch_header_summaries(
        self,
        folder: str,
        criteria: str,
        limit: int,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        fields: dict[str, str | None] | None = None,
        skip_malformed: bool = False,
    ) -> tuple[list[tuple[EmailSummary, BodySnippetPlan]], dict[str, Any]]:
        """Batch-fetch headers + BODYSTRUCTURE without downloading bodies or attachments."""
        stats: dict[str, Any] = {
            "server_matched": 0,
            "fetched": 0,
            "date_filtered": 0,
            "truncated": False,
        }
        if limit <= 0:
            return [], stats
        self._examine(folder)
        need_local_date_filter = start_date is not None or end_date is not None
        use_server_sort = (
            not need_local_date_filter
            and "SORT" in self._capabilities
            and not any(
                val is not None and not val.isascii() for val in (fields or {}).values()
            )
        )
        matches = self._search(
            criteria,
            newest=limit if use_server_sort else None,
            fields=fields,
        )
        stats["server_matched"] = len(matches)
        if not matches:
            return [], stats

        pre_filtered = False
        if len(matches) > limit and use_server_sort:
            stats["truncated"] = True
            selected_uids = matches[:limit]
            pre_filtered = True
        elif len(matches) > limit:
            # Rank and date-filter via tiny DATE headers before selecting the top `limit` UIDs.
            date_keys: dict[str, float] = {}
            in_range: list[str] = []
            for start in range(0, len(matches), 200):
                batch = ",".join(matches[start : start + 200])
                response = self._client.uid(
                    "FETCH", batch, "(UID BODY.PEEK[HEADER.FIELDS (DATE)])"
                )
                batch_headers: dict[str, bytes] = {}
                for uid, headers, _ in _fetch_literals(_checked(response, "UID FETCH")):
                    if uid:
                        batch_headers[uid] = headers
                for uid in matches[start : start + 200]:
                    raw_hdr = batch_headers.get(uid, b"")
                    if need_local_date_filter and not _in_date_range(
                        _local_header_date(raw_hdr), start_date, end_date
                    ):
                        stats["date_filtered"] += 1
                        continue
                    date_keys[uid] = _date_key(raw_hdr)
                    in_range.append(uid)
            in_range.sort(key=lambda uid: date_keys.get(uid, float("-inf")), reverse=True)
            stats["truncated"] = len(in_range) > limit
            selected_uids = in_range[:limit]
            pre_filtered = True
        else:
            selected_uids = matches

        results: list[tuple[EmailSummary, BodySnippetPlan]] = []
        for start in range(0, len(selected_uids), _HEADER_BATCH_SIZE):
            batch_uids = selected_uids[start : start + _HEADER_BATCH_SIZE]
            response = self._client.uid(
                "FETCH", ",".join(batch_uids), _HEADER_FETCH_QUERY
            )
            records = parse_imap_fetch_records(_checked(response, "UID FETCH"))
            for record in records:
                uid_val = record.get("UID")
                uid = str(uid_val) if uid_val is not None else ""
                if not uid:
                    continue
                header_bytes = _record_header_bytes(record)
                seen = _record_seen_flag(record)
                internal_date = _parse_internaldate_value(record.get("INTERNALDATE"))
                bs_tree = record.get("BODYSTRUCTURE")
                try:
                    if bs_tree is not None:
                        attachments, plan = parse_bodystructure_tree(bs_tree)
                    else:
                        attachments, plan = [], BodySnippetPlan()
                    summary = parse_header_bytes(
                        header_bytes,
                        uid=uid,
                        folder=folder,
                        seen=seen,
                        attachments=attachments,
                        inline_image_count=plan.inline_image_count,
                        fallback_date=internal_date,
                    )
                except Exception:
                    if skip_malformed:
                        continue
                    raise
                if not pre_filtered and not _in_date_range(
                    _local_header_date(summary), start_date, end_date
                ):
                    stats["date_filtered"] += 1
                    continue
                results.append((summary, plan))

        results.sort(key=lambda pair: _date_key(pair[0]), reverse=True)
        if len(results) > limit:
            stats["truncated"] = True
            results = results[:limit]
        stats["fetched"] = len(results)
        return results, stats

    @_safe_operation
    def fetch_body_snippets(
        self, requests: list[tuple[str, str, BodySnippetPlan]]
    ) -> dict[tuple[str, str], str]:
        """Batch-fetch only the leading text bytes of specified messages, skipping attachments."""
        snippets: dict[tuple[str, str], str] = {}
        if not requests:
            return snippets

        by_folder: dict[str, list[tuple[str, BodySnippetPlan]]] = {}
        for folder, uid, plan in requests:
            if uid and _UID.fullmatch(uid):
                by_folder.setdefault(folder, []).append((uid, plan))

        def _batch_fetch_section(
            folder: str,
            items: list[tuple[str, str, str | None, str | None]],
            *,
            content_type: str,
            byte_limit: int,
        ) -> None:
            by_section: dict[str, list[tuple[str, str | None, str | None]]] = {}
            for uid, section, charset, encoding in items:
                by_section.setdefault(section, []).append((uid, charset, encoding))
            for section, entries in by_section.items():
                meta_map = {uid: (charset, encoding) for uid, charset, encoding in entries}
                uid_list = [uid for uid, _, _ in entries]
                for start in range(0, len(uid_list), _SNIPPET_BATCH_SIZE):
                    chunk = uid_list[start : start + _SNIPPET_BATCH_SIZE]
                    query = f"(UID BODY.PEEK[{section}]<0.{byte_limit}>)"
                    try:
                        response = self._client.uid("FETCH", ",".join(chunk), query)
                        if response[0] != "OK":
                            continue
                        records = parse_imap_fetch_records(response[1])
                    except Exception:
                        continue
                    for record in records:
                        uid_val = record.get("UID")
                        uid = str(uid_val) if uid_val is not None else ""
                        if not uid or uid not in meta_map:
                            continue
                        raw_fragment = b""
                        for key, val in record.items():
                            if key.startswith("BODY[") and isinstance(val, bytes):
                                raw_fragment = val
                                break
                        charset, encoding = meta_map[uid]
                        text = decode_partial_body_snippet(
                            raw_fragment,
                            content_type=content_type,
                            charset=charset,
                            encoding=encoding,
                        )
                        if text:
                            snippets[(folder, uid)] = text

        for folder, folder_items in by_folder.items():
            if not self._examine(folder, allow_missing=True):
                continue
            plain_jobs = [
                (uid, plan.plain_section, plan.plain_charset, plan.plain_encoding)
                for uid, plan in folder_items
                if plan.plain_section
            ]
            if plain_jobs:
                _batch_fetch_section(
                    folder,
                    plain_jobs,
                    content_type="text/plain",
                    byte_limit=_SNIPPET_PLAIN_BYTES,
                )
            html_jobs = [
                (uid, plan.html_section, plan.html_charset, plan.html_encoding)
                for uid, plan in folder_items
                if (folder, uid) not in snippets and plan.html_section
            ]
            if html_jobs:
                _batch_fetch_section(
                    folder,
                    html_jobs,
                    content_type="text/html",
                    byte_limit=_SNIPPET_HTML_BYTES,
                )
            for uid, plan in folder_items:
                if not snippets.get((folder, uid)) and plan.inline_image_count > 0:
                    snippets[(folder, uid)] = (
                        f"[正文无纯文本，含 {plan.inline_image_count} 张内联图片]"
                    )
        return snippets

    def _folder(self, folder: str | None) -> str:
        return decode_imap_utf7(folder or self.cfg.folder_inbox or "INBOX")

    def _is_drafts_folder_name(self, folder_name: str) -> bool:
        target = folder_name.strip().casefold()
        if not target:
            return False
        candidates = {name.casefold() for name in _NAMES["drafts"]}
        if self.cfg.folder_drafts.strip():
            candidates.add(decode_imap_utf7(self.cfg.folder_drafts).strip().casefold())
        return target in candidates

    @_safe_operation
    def list_messages(
        self,
        folder: str | None = None,
        *,
        limit: int = 20,
        unread_only: bool = False,
        days: int | None = 7,
        since: str | None = None,
        until: str | None = None,
        include_snippet: bool | None = None,
    ) -> list[EmailSummary]:
        if limit <= 0:
            return []
        target_folder = self._folder(folder)
        start_date, end_date = _resolve_date_bounds(days=days, since=since, until=until)
        criteria = _build_date_criteria(
            unread_only=unread_only, start_date=start_date, end_date=end_date
        )
        pairs, _ = self._fetch_header_summaries(
            target_folder,
            criteria,
            limit,
            start_date=start_date,
            end_date=end_date,
        )
        want_snippet = (
            self._is_drafts_folder_name(target_folder)
            if include_snippet is None
            else bool(include_snippet)
        )
        if want_snippet and pairs:
            snippet_map = self.fetch_body_snippets(
                [(summary.folder, summary.uid, plan) for summary, plan in pairs]
            )
            for summary, _ in pairs:
                summary.snippet = snippet_map.get((summary.folder, summary.uid), "")
        return [summary for summary, _ in pairs]

    @_safe_operation
    def search_messages(
        self,
        *,
        folder: str | None = None,
        all_folders: bool = False,
        from_addr: str | None = None,
        to_addr: str | None = None,
        subject: str | None = None,
        since: str | None = None,
        until: str | None = None,
        text: str | None = None,
        limit: int = 50,
        include_snippet: bool = False,
    ) -> list[EmailSummary]:
        if limit <= 0:
            return []
        start_date, end_date = _resolve_date_bounds(since=since, until=until)
        criteria = _build_date_criteria(start_date=start_date, end_date=end_date)
        fields = {"FROM": from_addr, "TO": to_addr, "SUBJECT": subject, "TEXT": text}
        folders = (
            [item.name for item in self.list_folders() if _selectable(item)]
            if all_folders else [self._folder(folder)]
        )
        all_pairs: list[tuple[EmailSummary, BodySnippetPlan]] = []
        for name in folders:
            pairs, _ = self._fetch_header_summaries(
                name,
                criteria,
                limit,
                start_date=start_date,
                end_date=end_date,
                fields=fields,
            )
            all_pairs.extend(pairs)
        all_pairs.sort(key=lambda pair: _date_key(pair[0]), reverse=True)
        top_pairs = all_pairs[:limit]
        if include_snippet and top_pairs:
            snippet_map = self.fetch_body_snippets(
                [(summary.folder, summary.uid, plan) for summary, plan in top_pairs]
            )
            for summary, _ in top_pairs:
                summary.snippet = snippet_map.get((summary.folder, summary.uid), "")
        return [summary for summary, _ in top_pairs]

    @_safe_operation
    def fetch_raw_message(
        self, *, uid: str | None = None, msg_id: str | None = None, folder: str | None = None
    ) -> tuple[bytes, str, str, bool]:
        wanted = normalize_message_id(msg_id or "")
        if not (uid or wanted):
            raise SafeMailError("Provide a UID or Message-ID")
        name = self._folder(folder)
        if uid and self._examine(name, allow_missing=bool(wanted)):
            result = self._peek(uid, allow_missing=bool(wanted))
            if result is not None:
                raw, seen = result
                if not wanted or parse_raw_email(raw).summary.msg_id == wanted:
                    return raw, name, uid, seen
        if wanted:
            folders = self.list_folders()
            resolved = self._resolve(folders)
            priority = [resolved.inbox, resolved.sent, resolved.drafts]
            priority.extend(item.name for item in folders if _selectable(item))
            for name in dict.fromkeys(priority):
                if not name or not self._examine(name, allow_missing=True):
                    continue
                candidates = self._search(fields={"HEADER Message-ID": wanted})
                if not candidates:
                    continue
                # Verify exact Message-ID via tiny headers before downloading full MIME bytes.
                for start in range(0, len(candidates), _HEADER_BATCH_SIZE):
                    chunk = candidates[start : start + _HEADER_BATCH_SIZE]
                    hdr_resp = self._client.uid(
                        "FETCH",
                        ",".join(chunk),
                        "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])",
                    )
                    matched_uids: list[str] = []
                    for cand_uid, hdr_bytes, _ in _fetch_literals(_checked(hdr_resp, "UID FETCH")):
                        if cand_uid and parse_header_bytes(hdr_bytes, uid=cand_uid).msg_id == wanted:
                            matched_uids.append(cand_uid)
                    for matched_uid in matched_uids:
                        result = self._peek(matched_uid)
                        if result is not None and parse_raw_email(result[0]).summary.msg_id == wanted:
                            return result[0], name, matched_uid, result[1]
        raise SafeMailError("Message not found")

    @_safe_operation
    def read_message(
        self, *, uid: str | None = None, msg_id: str | None = None, folder: str | None = None,
        save_attachments: bool = False,
    ) -> ParsedEmail:
        raw, name, actual_uid, seen = self.fetch_raw_message(uid=uid, msg_id=msg_id, folder=folder)
        directory = None
        if save_attachments:
            directory = self.cfg.downloads_dir / sanitize_filename(f"{name}_{actual_uid}")
        return parse_raw_email(
            raw,
            uid=actual_uid,
            folder=name,
            seen=seen,
            save_attachments_dir=directory,
            fallback_date=self._last_internal_date,
        )

    @_safe_operation
    def fetch_draft_raw(
        self, *, uid: str | None = None, msg_id: str | None = None
    ) -> tuple[bytes, str, str, bool]:
        """Read-only fetch of a message strictly from the resolved Drafts folder."""
        wanted = normalize_message_id(msg_id or "")
        if not (uid or wanted):
            raise SafeMailError("Provide a UID or Message-ID")
        folders = self.list_folders()
        resolved = self._resolve(folders)
        drafts_name = resolved.drafts
        if not drafts_name:
            raise SafeMailError("Drafts folder not found")
        self._examine(drafts_name)
        if uid:
            result = self._peek(uid, allow_missing=bool(wanted))
            if result is not None:
                raw, seen = result
                if not wanted or parse_raw_email(raw).summary.msg_id == wanted:
                    return raw, drafts_name, uid, seen
        if wanted:
            candidates = self._search(fields={"HEADER Message-ID": wanted})
            for start in range(0, len(candidates), _HEADER_BATCH_SIZE):
                chunk = candidates[start : start + _HEADER_BATCH_SIZE]
                hdr_resp = self._client.uid(
                    "FETCH",
                    ",".join(chunk),
                    "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])",
                )
                for cand_uid, hdr_bytes, _ in _fetch_literals(_checked(hdr_resp, "UID FETCH")):
                    if cand_uid and parse_header_bytes(hdr_bytes, uid=cand_uid).msg_id == wanted:
                        result = self._peek(cand_uid)
                        if result is not None and parse_raw_email(result[0]).summary.msg_id == wanted:
                            return result[0], drafts_name, cand_uid, result[1]
        raise SafeMailError(f"Draft not found in Drafts folder ({drafts_name})")

    @_safe_operation
    def fetch_scan_headers(
        self,
        *,
        days: int | None = 14,
        limit: int = 40,
        since: str | None = None,
        until: str | None = None,
    ) -> tuple[list[tuple[EmailSummary, str, BodySnippetPlan]], dict[str, Any]]:
        """Fast dual-folder header+BODYSTRUCTURE scan with exact date bounds and truncation stats."""
        stats: dict[str, Any] = {
            "server_matched": 0,
            "folder_matched": {},
            "fetched": 0,
            "date_filtered": 0,
            "truncated": False,
            "oldest_fetched_date": None,
            "newest_fetched_date": None,
        }
        if limit <= 0:
            return [], stats
        start_date, end_date = _resolve_date_bounds(days=days, since=since, until=until)
        criteria = _build_date_criteria(start_date=start_date, end_date=end_date)
        folders = self.resolve_folders()
        entries: list[tuple[EmailSummary, str, BodySnippetPlan]] = []
        for name, direction in ((folders.inbox, "in"), (folders.sent, "out")):
            if not name:
                continue
            pairs, fstats = self._fetch_header_summaries(
                name,
                criteria,
                limit,
                start_date=start_date,
                end_date=end_date,
                skip_malformed=True,
            )
            stats["server_matched"] += fstats["server_matched"]
            stats["folder_matched"][name] = fstats["server_matched"]
            stats["date_filtered"] += fstats["date_filtered"]
            if fstats["truncated"]:
                stats["truncated"] = True
            for summary, plan in pairs:
                entries.append((summary, direction, plan))

        entries.sort(key=lambda item: _date_key(item[0]), reverse=True)
        if len(entries) > limit:
            stats["truncated"] = True
            entries = entries[:limit]
        stats["fetched"] = len(entries)

        valid_dates = [
            d.isoformat()
            for summary, _, _ in entries
            if (d := _local_header_date(summary)) is not None
        ]
        if valid_dates:
            stats["oldest_fetched_date"] = min(valid_dates)
            stats["newest_fetched_date"] = max(valid_dates)
        return entries, stats

    @_safe_operation
    def fetch_scan_candidates(
        self,
        *,
        days: int | None = 14,
        limit: int = 40,
        since: str | None = None,
        until: str | None = None,
    ) -> list[tuple[EmailSummary, str, str]]:
        entries, _ = self.fetch_scan_headers(days=days, limit=limit, since=since, until=until)
        snippet_map = self.fetch_body_snippets(
            [(summary.folder, summary.uid, plan) for summary, _, plan in entries]
        )
        return [
            (summary, direction, snippet_map.get((summary.folder, summary.uid), ""))
            for summary, direction, _ in entries
        ]

    def _resolve_writable_drafts_folder(
        self, drafts_folder: str | None = None
    ) -> tuple[str, str | None]:
        folders = self.list_folders()
        resolved = self._resolve(folders)
        name = decode_imap_utf7(drafts_folder) if drafts_folder else resolved.drafts
        if not name:
            raise SafeMailError("Drafts folder not found")
        protected = [
            *_NAMES["inbox"],
            *_NAMES["sent"],
            *_NAMES["trash"],
            resolved.inbox,
            resolved.sent,
            resolved.trash,
        ]
        protected.extend(
            item.name for item in folders if item.special_use in ("sent", "trash")
        )
        if name.casefold() in {item.casefold() for item in protected if item}:
            raise SafeMailError("Cannot modify drafts in Inbox, Sent, or Trash")

        trash_name = resolved.trash
        if trash_name:
            invalid_trash = {
                item.casefold()
                for item in (name, resolved.inbox, resolved.sent, *_NAMES["inbox"], *_NAMES["sent"])
                if item
            }
            if trash_name.casefold() in invalid_trash:
                trash_name = None
        return name, trash_name

    def _inspect_draft_headers(
        self, drafts_name: str, uid: str
    ) -> tuple[bool, str, str]:
        """Read-only check that UID exists in Drafts and fetch its nonce and Message-ID."""
        self._examine(drafts_name)
        resp = self._client.uid(
            "FETCH",
            uid,
            "(UID BODY.PEEK[HEADER.FIELDS (X-MAIL-TRACKER-NONCE MESSAGE-ID)])",
        )
        if resp[0] != "OK":
            return False, "", ""
        for actual_uid, hdr_bytes, _ in _fetch_literals(resp[1]):
            if not actual_uid or actual_uid == uid:
                parsed_hdr = BytesHeaderParser().parsebytes(hdr_bytes)
                nonce_val = (parsed_hdr.get("X-Mail-Tracker-Nonce") or "").strip()
                msg_id_val = normalize_message_id(parsed_hdr.get("Message-ID") or "")
                return True, nonce_val, msg_id_val
        return False, "", ""

    def _move_draft_to_trash(
        self, drafts_name: str, trash_name: str, uid: str
    ) -> list[str]:
        """Move a single draft UID to Trash; never permanently delete without Trash copy."""
        warnings: list[str] = []
        client = self._client
        _checked(client.select(encode_folder(drafts_name), readonly=False), "SELECT Drafts")
        if "MOVE" in self._capabilities:
            _checked(client.uid("MOVE", uid, encode_folder(trash_name)), "UID MOVE")
            return warnings

        # Universal RFC 3501 safe move: COPY to Trash MUST succeed before marking \Deleted.
        _checked(client.uid("COPY", uid, encode_folder(trash_name)), "UID COPY")
        _checked(client.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"), "UID STORE")
        if self._capabilities.intersection({"UIDPLUS", "IMAP4REV2"}):
            _checked(client.uid("EXPUNGE", uid), "UID EXPUNGE")
        else:
            deleted_uids = _uids(client.uid("SEARCH", b"DELETED"), "UID SEARCH")
            if set(deleted_uids) <= {uid}:
                _checked(client.expunge(), "EXPUNGE")
            else:
                warnings.append(
                    f"Draft UID {uid} was copied to Trash ({trash_name}) and marked \\Deleted, "
                    "but global EXPUNGE was skipped to avoid purging other \\Deleted drafts."
                )
        return warnings

    @_safe_operation
    def restore_draft(
        self,
        trash_uid: str,
        *,
        copy_only: bool = False,
        allow_non_draft: bool = False,
    ) -> dict[str, Any]:
        """Losslessly restore a draft from Trash back into Drafts (strictly Trash -> Drafts)."""
        uid = (trash_uid or "").strip()
        if not uid or not _UID.fullmatch(uid):
            raise ValueError("Expected a single numeric Trash UID")
        drafts_name, trash_name = self._resolve_writable_drafts_folder()
        if not trash_name:
            raise SafeMailError("Trash folder not found")

        # Read-only inspection in Trash first
        self._examine(trash_name)
        resp = self._client.uid(
            "FETCH",
            uid,
            "(UID FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID X-MAIL-TRACKER-NONCE)])",
        )
        if resp[0] != "OK":
            raise SafeMailError(f"UID {uid} not found in Trash folder ({trash_name})")
        records = parse_imap_fetch_records(resp[1])
        target_rec = next(
            (rec for rec in records if str(rec.get("UID") or "") in ("", uid)),
            None,
        )
        if target_rec is None:
            raise SafeMailError(f"UID {uid} not found in Trash folder ({trash_name})")

        raw_flags = target_rec.get("FLAGS")
        flag_set = (
            {
                (item.decode("latin-1") if isinstance(item, bytes) else str(item)).lower()
                for item in raw_flags
            }
            if isinstance(raw_flags, list)
            else set()
        )
        hdr_bytes = _record_header_bytes(target_rec)
        parsed_hdr = BytesHeaderParser().parsebytes(hdr_bytes)
        found_nonce = (parsed_hdr.get("X-Mail-Tracker-Nonce") or "").strip()
        found_msg_id = normalize_message_id(parsed_hdr.get("Message-ID") or "")
        is_draft_like = "\\draft" in flag_set or bool(found_nonce)
        if not allow_non_draft and not is_draft_like:
            raise SafeMailError(
                f"Refusing to restore UID {uid}: message in {trash_name} has neither \\Draft flag "
                "nor X-Mail-Tracker-Nonce. Pass --allow-non-draft to restore a non-draft message."
            )

        warnings: list[str] = []
        client = self._client

        def _clear_copyuid() -> None:
            if hasattr(client, "response"):
                with suppress(Exception):
                    client.response("COPYUID")

        def _extract_copyuid(data: list) -> str:
            joined = b" ".join(row for row in data if isinstance(row, bytes))
            m = _COPYUID.search(joined)
            if m:
                return m[1].decode("ascii")
            if hasattr(client, "response"):
                with suppress(Exception):
                    _, resp_rows = client.response("COPYUID")
                    for row in resp_rows or []:
                        if not isinstance(row, bytes):
                            continue
                        m = _COPYUID.search(row) or _COPYUID_BARE.match(row)
                        if m:
                            return m[1].decode("ascii")
            return ""

        # Snapshot existing Drafts UIDs before COPY/MOVE so we can instantly find
        # the restored UID via UID diff without waiting for server header search indexing.
        before_draft_uids: set[str] | None = None
        if self._examine(drafts_name, allow_missing=True):
            with suppress(Exception):
                before_draft_uids = set(self._search("ALL"))

        restored_uid = ""
        _clear_copyuid()
        if copy_only:
            self._examine(trash_name)
            copy_data = _checked(
                client.uid("COPY", uid, encode_folder(drafts_name)), "UID COPY"
            )
            restored_uid = _extract_copyuid(copy_data)
        else:
            _checked(client.select(encode_folder(trash_name), readonly=False), "SELECT Trash")
            if "MOVE" in self._capabilities:
                move_data = _checked(
                    client.uid("MOVE", uid, encode_folder(drafts_name)), "UID MOVE"
                )
                restored_uid = _extract_copyuid(move_data)
            else:
                copy_data = _checked(
                    client.uid("COPY", uid, encode_folder(drafts_name)), "UID COPY"
                )
                restored_uid = _extract_copyuid(copy_data)
                _checked(
                    client.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)"), "UID STORE"
                )
                if self._capabilities.intersection({"UIDPLUS", "IMAP4REV2"}):
                    _checked(client.uid("EXPUNGE", uid), "UID EXPUNGE")
                else:
                    deleted_uids = _uids(client.uid("SEARCH", b"DELETED"), "UID SEARCH")
                    if set(deleted_uids) <= {uid}:
                        _checked(client.expunge(), "EXPUNGE")
                    else:
                        warnings.append(
                            f"UID {uid} was copied back to Drafts ({drafts_name}) and marked "
                            "\\Deleted in Trash, but global EXPUNGE was skipped to avoid purging "
                            "other \\Deleted messages in Trash."
                        )

        # Resolve the new UID in Drafts if server did not return COPYUID
        if not restored_uid:
            self._examine(drafts_name)
            if before_draft_uids is not None:
                after_draft_uids = self._search("ALL")
                new_uids = [u for u in after_draft_uids if u not in before_draft_uids]
                if new_uids:
                    hdr_resp = client.uid(
                        "FETCH",
                        ",".join(new_uids),
                        "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID X-MAIL-TRACKER-NONCE)])",
                    )
                    if hdr_resp[0] == "OK":
                        for cand_uid, cand_hdr, _ in _fetch_literals(hdr_resp[1]):
                            parsed_cand = BytesHeaderParser().parsebytes(cand_hdr)
                            cand_nonce = (parsed_cand.get("X-Mail-Tracker-Nonce") or "").strip()
                            cand_mid = normalize_message_id(parsed_cand.get("Message-ID") or "")
                            if (found_nonce and cand_nonce == found_nonce) or (
                                found_msg_id and cand_mid == found_msg_id
                            ):
                                restored_uid = cand_uid
                                break
                    if not restored_uid and len(new_uids) == 1:
                        restored_uid = new_uids[0]
            if not restored_uid:
                for header, val in (
                    ("Message-ID", found_msg_id),
                    ("X-Mail-Tracker-Nonce", found_nonce),
                ):
                    if not val:
                        continue
                    matches = self._search(fields={f"HEADER {header}": val})
                    if matches:
                        restored_uid = matches[0]
                        break

        # Ensure restored message carries the \Draft flag so mail clients open it as editable
        if restored_uid:
            _checked(
                client.select(encode_folder(drafts_name), readonly=False), "SELECT Drafts"
            )
            _checked(
                client.uid("STORE", restored_uid, "+FLAGS.SILENT", r"(\Draft)"),
                "UID STORE",
            )

        return {
            "source_uid": uid,
            "restored_uid": restored_uid or None,
            "from_folder": trash_name,
            "to_folder": drafts_name,
            "copied_only": copy_only,
            "warnings": warnings,
        }

    @_safe_operation
    def delete_draft(
        self,
        draft_uid: str,
        *,
        expected_nonce: str = "",
        expected_message_id: str = "",
        allow_external: bool = False,
        drafts_folder: str | None = None,
    ) -> dict[str, Any]:
        """Move a single draft UID from Drafts to Trash (never permanently hard-deletes)."""
        uid = (draft_uid or "").strip()
        if not uid or not _UID.fullmatch(uid):
            raise ValueError("Expected a single numeric draft UID")
        drafts_name, trash_name = self._resolve_writable_drafts_folder(drafts_folder)
        if not trash_name:
            raise SafeMailError(
                "Trash folder not found; refusing to remove draft without moving it to Trash"
            )
        exists, found_nonce, found_msg_id = self._inspect_draft_headers(drafts_name, uid)
        if not exists:
            raise SafeMailError(f"Draft UID {uid} not found in Drafts folder ({drafts_name})")
        if not allow_external:
            if expected_nonce:
                if found_nonce != expected_nonce:
                    raise SafeMailError(
                        f"Refusing to move draft UID {uid}: X-Mail-Tracker-Nonce does not match "
                        "local draft_nonce (draft may have been edited in your mail client)."
                    )
            elif expected_message_id:
                if found_msg_id != normalize_message_id(expected_message_id):
                    raise SafeMailError(
                        f"Refusing to move draft UID {uid}: Message-ID does not match "
                        "local draft_message_id (draft may have been edited externally)."
                    )
            elif not found_nonce:
                raise SafeMailError(
                    f"Refusing to move draft UID {uid}: missing X-Mail-Tracker-Nonce "
                    "(not created by mail-tracker). Pass --allow-external to move a manual draft to Trash."
                )
        warnings = self._move_draft_to_trash(drafts_name, trash_name, uid)
        return {
            "moved_uid": uid,
            "deleted_uid": uid,
            "folder": drafts_name,
            "trash_folder": trash_name,
            "warnings": warnings,
        }

    @_safe_operation
    def append_and_replace_draft(
        self,
        mime_bytes: bytes,
        *,
        message_id: str,
        nonce: str,
        old_draft_uid: str = "",
        old_draft_nonce: str = "",
        old_draft_message_id: str = "",
        drafts_folder: str | None = None,
    ) -> str:
        self.last_draft_warnings = []
        self.last_draft_replace_result = {
            "moved_old_uid": None,
            "old_draft_status": None,
            "trash_folder": None,
        }
        drafts_name, trash_name = self._resolve_writable_drafts_folder(drafts_folder)
        self.last_draft_replace_result["trash_folder"] = trash_name
        if old_draft_uid and not _UID.fullmatch(old_draft_uid):
            raise ValueError("Expected a single old draft UID")

        client = self._client
        data = _checked(
            client.append(encode_folder(drafts_name), r"(\Draft)", None, mime_bytes),
            "APPEND",
        )
        match = _APPENDUID.search(b" ".join(row for row in data if row))
        new_uid = match[1].decode("ascii") if match else ""
        if not new_uid:
            self._examine(drafts_name)
            for header, value in (("Message-ID", message_id), ("X-Mail-Tracker-Nonce", nonce)):
                if not value:
                    continue
                matches = self._search(fields={f"HEADER {header}": value})
                if matches and matches[0] != old_draft_uid:
                    new_uid = matches[0]
                    break
        if not new_uid:
            raise SafeMailError("Draft appended but its new UID could not be confirmed")

        if old_draft_uid and old_draft_uid != new_uid:
            if not trash_name:
                self.last_draft_replace_result["old_draft_status"] = "skipped_no_trash"
                self.last_draft_warnings.append(
                    f"New draft saved as UID {new_uid}, but Trash folder was not found; "
                    f"previous draft UID {old_draft_uid} was kept in {drafts_name} (never hard-deleted)."
                )
                return new_uid
            exists, found_nonce, found_msg_id = self._inspect_draft_headers(
                drafts_name, old_draft_uid
            )
            if not exists:
                self.last_draft_replace_result["old_draft_status"] = "not_found"
                self.last_draft_warnings.append(
                    f"Previous draft UID {old_draft_uid} was no longer in {drafts_name} "
                    f"(already sent or moved); new draft saved as UID {new_uid}."
                )
                return new_uid
            if old_draft_nonce:
                if found_nonce != old_draft_nonce:
                    self.last_draft_replace_result["old_draft_status"] = "skipped_mismatch"
                    self.last_draft_warnings.append(
                        f"Previous draft UID {old_draft_uid} nonce did not match local draft_nonce "
                        f"(may have been modified externally); kept in {drafts_name} alongside UID {new_uid}."
                    )
                    return new_uid
            elif old_draft_message_id:
                if found_msg_id != normalize_message_id(old_draft_message_id):
                    self.last_draft_replace_result["old_draft_status"] = "skipped_mismatch"
                    self.last_draft_warnings.append(
                        f"Previous draft UID {old_draft_uid} Message-ID did not match local "
                        f"draft_message_id (may have been modified externally); kept in {drafts_name} "
                        f"alongside UID {new_uid}."
                    )
                    return new_uid
            elif not found_nonce:
                self.last_draft_replace_result["old_draft_status"] = "skipped_mismatch"
                self.last_draft_warnings.append(
                    f"Previous draft UID {old_draft_uid} has no X-Mail-Tracker-Nonce "
                    f"(external or edited in mail client); kept in {drafts_name} alongside UID {new_uid}."
                )
                return new_uid
            try:
                move_warnings = self._move_draft_to_trash(drafts_name, trash_name, old_draft_uid)
                self.last_draft_warnings.extend(move_warnings)
                self.last_draft_replace_result["moved_old_uid"] = old_draft_uid
                self.last_draft_replace_result["old_draft_status"] = "moved_to_trash"
            except Exception as exc:
                self.last_draft_replace_result["old_draft_status"] = "failed"
                self.last_draft_warnings.append(
                    f"New draft saved as UID {new_uid}, but moving previous draft UID "
                    f"{old_draft_uid} to Trash ({trash_name}) failed ({type(exc).__name__}); "
                    f"previous draft was left untouched in {drafts_name}."
                )
        return new_uid
