"""Matter/vendor tracking engine, 2-layer scan funnel and atomic batch apply."""

from __future__ import annotations

import copy
import hashlib
import os
import re
import secrets
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

from .config import MailConfig
from .io_utils import (
    atomic_write_yaml,
    local_file_lock,
    read_yaml,
    sanitize_filename,
    wrap_untrusted_text,
)
from .models import BodySnippetPlan, EmailSummary, MatchResult, ScanItem

ALLOWED_PLAN_KEYS = frozenset(
    {
        "create_trackers",
        "set_vendors",
        "append_timeline",
        "update_trackers",
        "move_messages",
        "dismiss_messages",
        "mark_processed",
        "mark_ignored",
    }
)
VALID_DIRECTIONS = ("in", "out")
_ASCII_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class _TrackerRecord:
    path: Path
    data: dict[str, Any]
    dirty: bool = False
    created: bool = False


def _tracker_lock_path(cfg: MailConfig) -> Path:
    return cfg.locks_dir / "tracker.lock"


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError, IndexError):
        return None


def _normalize_date_str(value: Any) -> str:
    if value is None:
        return ""
    parsed = _parse_date(value)
    if parsed is not None:
        return parsed.isoformat()
    return str(value).strip()


def _extract_email(raw: str) -> str:
    _, addr = parseaddr(raw)
    cleaned = addr.strip() if addr.strip() else raw.strip().strip("<>")
    return cleaned.lower()


def _extract_domain(raw: str) -> str:
    email_addr = _extract_email(raw)
    _, sep, domain = email_addr.partition("@")
    return domain.strip().lower() if sep else ""


def _extract_emails(values: list[str] | tuple[str, ...]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for _, addr in getaddresses([str(v) for v in values if v]):
        cleaned = addr.strip().lower()
        if cleaned and "@" in cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _domain_matches(candidate_domain: str, target_domain: str) -> bool:
    cand = candidate_domain.strip().lower().lstrip("@")
    target = target_domain.strip().lower().lstrip("@")
    if not cand or not target:
        return False
    return cand == target or cand.endswith("." + target)


def _dedupe_strings(values: Any, *, case_insensitive: bool = False) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = str(item).strip()
        if not text:
            continue
        key = text.lower() if case_insensitive else text
        if key not in seen:
            seen.add(key)
            result.append(text)
    return result


def _validate_str_list(
    value: Any, field_name: str, *, case_insensitive: bool = True
) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of strings")
    for elem in value:
        if not isinstance(elem, str):
            raise ValueError(f"{field_name} items must be strings")
    return _dedupe_strings(value, case_insensitive=case_insensitive)


def _validate_explicit_iso_date(value: Any, field_name: str) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a YYYY-MM-DD date string")
    text = value.strip()
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        raise ValueError(f"{field_name} must be in YYYY-MM-DD format, got {value!r}")
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ValueError(
            f"{field_name} must be a valid YYYY-MM-DD date, got {value!r}"
        ) from None


def _restore_file_bytes(path: Path, data: bytes | None) -> None:
    if data is None:
        with suppress(OSError):
            path.unlink(missing_ok=True)
        return
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.rollback.tmp")
    created = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("xb") as handle:
            created = True
            handle.write(data)
        os.replace(tmp_path, path)
    except OSError:
        if created:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        with suppress(OSError):
            path.write_bytes(data)


def _normalize_vendor(raw: Any) -> dict[str, Any]:
    entry = raw if isinstance(raw, dict) else {}
    return {
        "name": str(entry.get("name") or "").strip(),
        "domain": str(entry.get("domain") or "").strip().lower().lstrip("@"),
        "contacts": _dedupe_strings(entry.get("contacts") or [], case_insensitive=True),
        "status": str(entry.get("status") or "").strip(),
        "latest_quote": str(entry.get("latest_quote") or "").strip(),
        "next_action": str(entry.get("next_action") or "").strip(),
    }


def _normalize_vendors(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    vendors: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        vkey = str(key).strip()
        if not vkey:
            continue
        vendors[vkey] = _normalize_vendor(value)
    return vendors


def _normalize_timeline_entry(raw: Any, fallback_seq: int) -> dict[str, Any]:
    entry = raw if isinstance(raw, dict) else {}
    raw_seq = entry.get("seq")
    try:
        seq = int(raw_seq) if raw_seq is not None else fallback_seq
    except (TypeError, ValueError):
        seq = fallback_seq
    direction = str(entry.get("dir") or "in").strip().lower()
    if direction not in VALID_DIRECTIONS:
        direction = "in"
    return {
        "seq": seq,
        "date": _normalize_date_str(entry.get("date")),
        "dir": direction,
        "vendor": str(entry.get("vendor") or "").strip(),
        "who": str(entry.get("who") or "").strip(),
        "subject": str(entry.get("subject") or "").strip(),
        "note": str(entry.get("note") or ""),
        "msg_id": str(entry.get("msg_id") or "").strip(),
        "folder": str(entry.get("folder") or "").strip(),
        "uid": str(entry.get("uid") or "").strip(),
    }


def _normalize_tracker(raw: Any, path: Path) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    title = str(data.get("title") or path.stem).strip() or path.stem
    tid = str(data.get("id") or path.stem).strip() or path.stem
    raw_timeline = data.get("timeline")
    timeline: list[dict[str, Any]] = []
    if isinstance(raw_timeline, list):
        for idx, item in enumerate(raw_timeline, start=1):
            if isinstance(item, dict):
                timeline.append(_normalize_timeline_entry(item, idx))

    normalized: dict[str, Any] = {
        "id": tid,
        "title": title,
        "status": str(data.get("status") or "active").strip() or "active",
        "created_at": _normalize_date_str(data.get("created_at")),
        "updated_at": _normalize_date_str(data.get("updated_at")),
        "keywords": _dedupe_strings(data.get("keywords") or [], case_insensitive=True),
        "summary": str(data.get("summary") or ""),
        "vendors": _normalize_vendors(data.get("vendors")),
        "timeline": timeline,
    }
    return normalized


def _ordered_timeline(timeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, str, int, int]:
        idx, entry = pair
        parsed = _parse_date(entry.get("date"))
        date_key = parsed.isoformat() if parsed is not None else ""
        has_date = 0 if date_key else 1
        raw_seq = entry.get("seq")
        try:
            seq_val = int(raw_seq) if raw_seq is not None else idx
        except (TypeError, ValueError):
            seq_val = idx
        return (has_date, date_key, seq_val, idx)

    return [entry for _, entry in sorted(enumerate(timeline), key=_sort_key)]


def _generate_tracker_id(title: str, ref_today: date, existing_ids: set[str]) -> str:
    slug = _ASCII_SLUG_RE.sub("-", title.lower()).strip("-")
    if not slug:
        slug = f"matter-{hashlib.sha1(title.encode('utf-8')).hexdigest()[:8]}"
    slug = slug[:48].rstrip("-")
    base = f"{slug}-{ref_today.strftime('%Y-%m')}"
    candidate = base
    suffix = 2
    while candidate.lower() in existing_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def load_sync_state(cfg: MailConfig) -> dict[str, Any]:
    """Load and normalize sync_state.yaml."""
    raw = read_yaml(cfg.sync_state_path, default={})
    if not isinstance(raw, dict):
        return {"last_scan_at": "", "processed_msg_ids": {}, "ignored_msg_ids": {}}

    def _norm_map(val: Any) -> dict[str, str]:
        if not isinstance(val, dict):
            return {}
        return {
            str(k).strip(): _normalize_date_str(v) or str(v).strip()
            for k, v in val.items()
            if str(k).strip()
        }

    return {
        "last_scan_at": str(raw.get("last_scan_at") or "").strip(),
        "processed_msg_ids": _norm_map(raw.get("processed_msg_ids")),
        "ignored_msg_ids": _norm_map(raw.get("ignored_msg_ids")),
    }


def load_active_trackers(cfg: MailConfig) -> list[tuple[Path, dict[str, Any]]]:
    """Read all active ``*.yaml`` trackers sorted by filename, skipping ``*.tmp``."""
    active_dir = cfg.active_trackers_dir
    if not active_dir.is_dir():
        return []
    paths = sorted(
        (
            path
            for path in active_dir.iterdir()
            if path.is_file()
            and path.suffix.lower() == ".yaml"
            and not path.name.lower().endswith(".tmp")
        ),
        key=lambda p: p.name,
    )
    return [(path, _normalize_tracker(read_yaml(path, default={}), path)) for path in paths]


def compute_waiting_info(
    tracker: dict[str, Any], *, today: date | None = None
) -> dict[str, Any]:
    """Compute overall and per-vendor waiting_days when the latest event is outbound."""
    ref_today = today or date.today()
    raw_timeline = tracker.get("timeline")
    timeline = [entry for entry in raw_timeline if isinstance(entry, dict)] if isinstance(raw_timeline, list) else []
    ordered = _ordered_timeline(timeline)

    waiting_days: int | None = None
    if ordered:
        latest = ordered[-1]
        if str(latest.get("dir") or "").strip().lower() == "out":
            latest_date = _parse_date(latest.get("date"))
            if latest_date is not None:
                waiting_days = max(0, (ref_today - latest_date).days)

    vendor_latest: dict[str, dict[str, Any]] = {}
    for entry in ordered:
        vkey = str(entry.get("vendor") or "").strip()
        if vkey:
            vendor_latest[vkey] = entry

    waiting_vendors: dict[str, int] = {}
    for vkey, entry in vendor_latest.items():
        if str(entry.get("dir") or "").strip().lower() == "out":
            entry_date = _parse_date(entry.get("date"))
            if entry_date is not None:
                waiting_vendors[vkey] = max(0, (ref_today - entry_date).days)

    return {"waiting_days": waiting_days, "waiting_vendors": waiting_vendors}


def list_trackers(cfg: MailConfig, *, today: date | None = None) -> list[dict[str, Any]]:
    """Return lightweight summaries of all active trackers without dumping full timelines."""
    summaries: list[dict[str, Any]] = []
    for path, tracker in load_active_trackers(cfg):
        waiting = compute_waiting_info(tracker, today=today)
        summaries.append(
            {
                "id": tracker["id"],
                "title": tracker["title"],
                "status": tracker["status"],
                "updated_at": tracker["updated_at"],
                "summary": tracker["summary"],
                "keywords": list(tracker["keywords"]),
                "vendor_count": len(tracker["vendors"]),
                "timeline_count": len(tracker["timeline"]),
                "waiting_days": waiting["waiting_days"],
                "waiting_vendors": waiting["waiting_vendors"],
                "file": str(path),
            }
        )
    return summaries


def _find_tracker_pair(
    trackers: list[tuple[Path, dict[str, Any]]], id_or_title: str
) -> tuple[Path, dict[str, Any]]:
    target = id_or_title.strip()
    if not target:
        raise KeyError("Tracker identifier must not be empty")

    for path, tracker in trackers:
        if tracker["id"] == target:
            return path, tracker
    for path, tracker in trackers:
        if tracker["title"] == target:
            return path, tracker
    for path, tracker in trackers:
        if path.stem == target:
            return path, tracker

    lower = target.lower()
    for path, tracker in trackers:
        if (
            tracker["id"].lower() == lower
            or tracker["title"].lower() == lower
            or path.stem.lower() == lower
        ):
            return path, tracker

    raise KeyError(f"Tracker not found: {id_or_title!r}")


def show_tracker(
    cfg: MailConfig,
    id_or_title: str,
    *,
    limit: int = 50,
    vendor: str | None = None,
    keyword: str | None = None,
    show_all: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """Return a tracker with enriched vendor waiting_days and filtered/sliced timeline."""
    path, tracker = _find_tracker_pair(load_active_trackers(cfg), id_or_title)
    waiting = compute_waiting_info(tracker, today=today)

    enriched_vendors: dict[str, dict[str, Any]] = {}
    for vkey, vinfo in tracker["vendors"].items():
        enriched_vendors[vkey] = {
            **copy.deepcopy(vinfo),
            "waiting_days": waiting["waiting_vendors"].get(vkey),
        }

    full_timeline = list(tracker["timeline"])
    filtered = full_timeline
    if vendor is not None and vendor.strip():
        vendor_exact = vendor.strip()
        filtered = [entry for entry in filtered if entry.get("vendor") == vendor_exact]
    if keyword is not None and keyword.strip():
        needle = keyword.strip().lower()
        filtered = [
            entry
            for entry in filtered
            if needle in str(entry.get("subject") or "").lower()
            or needle in str(entry.get("note") or "").lower()
            or needle in str(entry.get("who") or "").lower()
        ]

    if show_all:
        displayed = filtered
        truncated = False
    elif limit <= 0:
        displayed = []
        truncated = bool(filtered)
    else:
        truncated = len(filtered) > limit
        displayed = filtered[-limit:] if truncated else filtered

    return {
        "id": tracker["id"],
        "title": tracker["title"],
        "status": tracker["status"],
        "created_at": tracker["created_at"],
        "updated_at": tracker["updated_at"],
        "keywords": list(tracker["keywords"]),
        "summary": tracker["summary"],
        "file": str(path),
        "waiting_days": waiting["waiting_days"],
        "waiting_vendors": waiting["waiting_vendors"],
        "vendors": enriched_vendors,
        "timeline": displayed,
        "total_timeline_count": len(full_timeline),
        "filtered_timeline_count": len(filtered),
        "truncated": truncated,
    }


def search_trackers(cfg: MailConfig, query: str) -> list[dict[str, Any]]:
    """Local case-insensitive substring search across all active trackers."""
    needle = query.strip().lower()
    if not needle:
        return []

    matches: list[dict[str, Any]] = []
    for path, tracker in load_active_trackers(cfg):
        matched_fields: list[str] = []
        if needle in tracker["id"].lower():
            matched_fields.append("id")
        if needle in tracker["title"].lower():
            matched_fields.append("title")
        if needle in tracker["summary"].lower():
            matched_fields.append("summary")
        if any(needle in kw.lower() for kw in tracker["keywords"]):
            matched_fields.append("keywords")

        matched_vendors: list[str] = []
        for vkey, vinfo in tracker["vendors"].items():
            vendor_values = [
                vkey,
                vinfo.get("name", ""),
                vinfo.get("domain", ""),
                vinfo.get("status", ""),
                vinfo.get("latest_quote", ""),
                vinfo.get("next_action", ""),
                *vinfo.get("contacts", []),
            ]
            if any(needle in str(val).lower() for val in vendor_values if val):
                matched_vendors.append(vkey)
        if matched_vendors:
            matched_fields.append("vendors")

        matched_timeline: list[dict[str, Any]] = []
        for entry in tracker["timeline"]:
            entry_values = (
                entry.get("subject", ""),
                entry.get("note", ""),
                entry.get("who", ""),
                entry.get("vendor", ""),
                entry.get("msg_id", ""),
                entry.get("date", ""),
            )
            if any(needle in str(val).lower() for val in entry_values if val):
                matched_timeline.append(entry)
        if matched_timeline:
            matched_fields.append("timeline")

        if matched_fields:
            matches.append(
                {
                    "id": tracker["id"],
                    "title": tracker["title"],
                    "status": tracker["status"],
                    "updated_at": tracker["updated_at"],
                    "summary": tracker["summary"],
                    "keywords": list(tracker["keywords"]),
                    "file": str(path),
                    "matched_fields": matched_fields,
                    "matched_vendors": matched_vendors,
                    "matched_timeline": matched_timeline,
                }
            )
    return matches


def _collect_thread_ids(email_summary: EmailSummary) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    sources = [email_summary.in_reply_to, *email_summary.references]
    for source in sources:
        for token in str(source or "").split():
            cleaned = token.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
    return ordered


def classify_scan_candidates(
    cfg: MailConfig,
    candidates: list[tuple[EmailSummary, str, str | BodySnippetPlan]],
    *,
    include_processed: bool = False,
    snippet_fetcher: Callable[[list[tuple[str, str, BodySnippetPlan]]], dict[tuple[str, str], str]]
    | None = None,
    fetch_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run pure read-only triage and 2-layer tracker matching over scanned messages.

    When candidates supply BodySnippetPlan objects alongside ``snippet_fetcher``,
    only post-filter surviving messages trigger attachment-free snippet fetches.
    """
    sync_state = load_sync_state(cfg)
    processed_ids = sync_state["processed_msg_ids"]
    ignored_ids = sync_state["ignored_msg_ids"]
    active_trackers = load_active_trackers(cfg)

    otp_keywords = tuple(kw.strip().lower() for kw in cfg.otp_skip_keywords if kw.strip())
    ignored_senders = {s.strip().lower() for s in cfg.ignored_senders if s.strip()}
    ignored_domains = tuple(
        d.strip().lower().lstrip("@") for d in cfg.ignored_domains if d.strip()
    )
    ignored_subject_keywords = tuple(
        kw.strip().lower() for kw in cfg.ignored_subject_keywords if kw.strip()
    )
    fyi_subject_keywords = tuple(
        (kw.strip(), kw.strip().lower()) for kw in cfg.fyi_subject_keywords if kw.strip()
    )
    my_emails = cfg.all_my_emails

    # Pre-index active trackers for Layer 1 and Layer 2 matching.
    indexed_trackers: list[dict[str, Any]] = []
    for _, tracker in active_trackers:
        msg_to_vendor: dict[str, str] = {}
        for entry in tracker["timeline"]:
            mid = str(entry.get("msg_id") or "").strip()
            if mid:
                msg_to_vendor[mid] = str(entry.get("vendor") or "").strip()

        vendor_index: list[dict[str, Any]] = []
        for vkey, vinfo in tracker["vendors"].items():
            vendor_index.append(
                {
                    "key": vkey,
                    "domain": str(vinfo.get("domain") or "").strip().lower().lstrip("@"),
                    "contacts": {
                        _extract_email(c) for c in vinfo.get("contacts", []) if str(c).strip()
                    },
                }
            )

        indexed_trackers.append(
            {
                "id": tracker["id"],
                "title": tracker["title"],
                "msg_to_vendor": msg_to_vendor,
                "keywords": [kw for kw in tracker["keywords"] if kw.strip()],
                "vendors": vendor_index,
            }
        )

    total_scanned = 0
    skipped_otp = 0
    skipped_ignored_rules = 0
    skipped_synced = 0
    collapsed_fyi_count = 0
    fyi_groups: dict[str, dict[str, Any]] = {}
    survivors: list[tuple[EmailSummary, str, str | BodySnippetPlan]] = []

    # Phase 1: fast header-only triage before fetching any body snippets.
    for email_summary, direction, raw_snippet_or_plan in candidates:
        total_scanned += 1
        subject = email_summary.subject or ""
        subject_lower = subject.lower()
        pre_snippet = raw_snippet_or_plan if isinstance(raw_snippet_or_plan, str) else ""

        # 1. OTP / verification code skip (subject + any pre-supplied snippet)
        if otp_keywords and any(
            kw in subject_lower or (pre_snippet and kw in pre_snippet.lower())
            for kw in otp_keywords
        ):
            skipped_otp += 1
            continue

        # 2. Ignored sender / ignored domain / ignored subject skip
        sender_email = _extract_email(email_summary.sender)
        sender_domain = _extract_domain(email_summary.sender)
        if (
            sender_email in ignored_senders
            or (
                sender_domain
                and any(_domain_matches(sender_domain, dom) for dom in ignored_domains)
            )
            or (
                ignored_subject_keywords
                and any(kw in subject_lower for kw in ignored_subject_keywords)
            )
        ):
            skipped_ignored_rules += 1
            continue

        # 3. Already-synced skip
        msg_id = (email_summary.msg_id or "").strip()
        if not include_processed and msg_id and (msg_id in processed_ids or msg_id in ignored_ids):
            skipped_synced += 1
            continue

        # 4. Periodic FYI subject collapsing (keeps summary count without flooding details)
        matched_fyi = next(
            (orig_kw for orig_kw, lower_kw in fyi_subject_keywords if lower_kw in subject_lower),
            None,
        )
        if matched_fyi is not None:
            collapsed_fyi_count += 1
            msg_date = _normalize_date_str(email_summary.date)
            group = fyi_groups.get(matched_fyi)
            if group is None:
                fyi_groups[matched_fyi] = {
                    "keyword": matched_fyi,
                    "count": 1,
                    "earliest_date": msg_date,
                    "latest_date": msg_date,
                    "latest_folder": email_summary.folder,
                    "latest_uid": email_summary.uid,
                    "latest_subject": subject,
                    "latest_sender": email_summary.sender,
                    "msg_ids": [msg_id] if msg_id else [],
                }
            else:
                group["count"] += 1
                if msg_id:
                    group["msg_ids"].append(msg_id)
                if msg_date and (not group["earliest_date"] or msg_date < group["earliest_date"]):
                    group["earliest_date"] = msg_date
                if msg_date and (not group["latest_date"] or msg_date > group["latest_date"]):
                    group["latest_date"] = msg_date
                    group["latest_folder"] = email_summary.folder
                    group["latest_uid"] = email_summary.uid
                    group["latest_subject"] = subject
                    group["latest_sender"] = email_summary.sender
            continue

        survivors.append((email_summary, direction, raw_snippet_or_plan))

    # Phase 2: batch-fetch attachment-free snippets ONLY for surviving candidates.
    fetched_snippets: dict[tuple[str, str], str] = {}
    if snippet_fetcher is not None:
        snippet_requests = [
            (summary.folder, summary.uid, payload)
            for summary, _, payload in survivors
            if isinstance(payload, BodySnippetPlan)
        ]
        if snippet_requests:
            fetched_snippets = snippet_fetcher(snippet_requests)

    items: list[ScanItem] = []
    for email_summary, direction, raw_snippet_or_plan in survivors:
        subject = email_summary.subject or ""
        subject_lower = subject.lower()
        if isinstance(raw_snippet_or_plan, BodySnippetPlan):
            snippet_text = fetched_snippets.get((email_summary.folder, email_summary.uid), "")
            if not snippet_text and email_summary.inline_image_count > 0:
                snippet_text = (
                    f"[正文无纯文本，含 {email_summary.inline_image_count} 张内联图片]"
                )
        else:
            snippet_text = raw_snippet_or_plan or ""

        # Re-check OTP against fetched body snippet in case subject was generic.
        if otp_keywords and snippet_text and any(kw in snippet_text.lower() for kw in otp_keywords):
            skipped_otp += 1
            continue

        # 5. Layer 1: exact reply/reference thread matching
        thread_ids = _collect_thread_ids(email_summary)
        layer1_candidates: list[dict[str, Any]] = []
        if thread_ids:
            for idx_tracker in indexed_trackers:
                matched_vendor = ""
                matched_any = False
                for tid_ref in thread_ids:
                    if tid_ref in idx_tracker["msg_to_vendor"]:
                        matched_any = True
                        if idx_tracker["msg_to_vendor"][tid_ref] and not matched_vendor:
                            matched_vendor = idx_tracker["msg_to_vendor"][tid_ref]
                if matched_any:
                    cand: dict[str, Any] = {
                        "id": idx_tracker["id"],
                        "title": idx_tracker["title"],
                    }
                    if matched_vendor:
                        cand["vendor"] = matched_vendor
                    layer1_candidates.append(cand)

        if len(layer1_candidates) == 1:
            match = MatchResult(
                level="exact",
                candidates=layer1_candidates,
                reason="reply_thread_match",
            )
        elif len(layer1_candidates) > 1:
            match = MatchResult(
                level="ambiguous",
                candidates=layer1_candidates,
                reason="thread_spans_multiple_trackers",
            )
        else:
            # 5b. Layer 2: heuristic matching on vendor contacts/domains and tracker keywords
            all_participants = _extract_emails(
                [email_summary.sender, *email_summary.to, *email_summary.cc]
            )
            external_emails = [addr for addr in all_participants if addr not in my_emails]
            external_domains = [
                addr.partition("@")[2] for addr in external_emails if "@" in addr
            ]

            layer2_candidates: list[dict[str, Any]] = []
            for idx_tracker in indexed_trackers:
                matched_by: list[str] = []
                matched_vendors: list[str] = []

                for vinfo in idx_tracker["vendors"]:
                    vkey = vinfo["key"]
                    contact_hit = any(addr in vinfo["contacts"] for addr in external_emails)
                    domain_hit = bool(vinfo["domain"]) and any(
                        _domain_matches(dom, vinfo["domain"]) for dom in external_domains
                    )
                    if contact_hit:
                        matched_by.append(f"vendor_contact:{vkey}")
                    if domain_hit:
                        matched_by.append(f"vendor_domain:{vkey}")
                    if (contact_hit or domain_hit) and vkey not in matched_vendors:
                        matched_vendors.append(vkey)

                for kw in idx_tracker["keywords"]:
                    if kw.lower() in subject_lower:
                        matched_by.append(f"keyword:{kw}")

                if matched_by:
                    cand = {
                        "id": idx_tracker["id"],
                        "title": idx_tracker["title"],
                        "matched_by": matched_by,
                    }
                    if len(matched_vendors) == 1:
                        cand["vendor"] = matched_vendors[0]
                    elif len(matched_vendors) > 1:
                        cand["vendors"] = matched_vendors
                    layer2_candidates.append(cand)

            if len(layer2_candidates) == 1:
                match = MatchResult(
                    level="heuristic",
                    candidates=layer2_candidates,
                    reason=",".join(layer2_candidates[0]["matched_by"]),
                )
            elif len(layer2_candidates) > 1:
                match = MatchResult(
                    level="ambiguous",
                    candidates=layer2_candidates,
                    reason="multiple_heuristic_matches",
                )
            else:
                match = MatchResult(
                    level="none",
                    candidates=[],
                    reason="no_rule_match",
                )

        # 6. Wrap ALL untrusted preview fields with a fresh random-nonce boundary
        to_str = ", ".join(email_summary.to)
        cc_str = ", ".join(email_summary.cc)
        attachments_str = ", ".join(email_summary.attachments)
        inline_line = (
            f"\nInline Images: {email_summary.inline_image_count}"
            if email_summary.inline_image_count
            else ""
        )
        preview = (
            f"Message-ID: {email_summary.msg_id}\n"
            f"From: {email_summary.sender}\n"
            f"To: {to_str}\n"
            f"Cc: {cc_str}\n"
            f"Subject: {subject}\n"
            f"Attachments: {attachments_str}{inline_line}\n"
            f"Snippet: {snippet_text}"
        )
        wrapped_snippet, token = wrap_untrusted_text(preview, label="EMAIL_DATA")
        items.append(
            ScanItem(
                email=email_summary,
                direction=direction,
                match=match,
                snippet=wrapped_snippet,
                untrusted_token=token,
            )
        )

    collapsed_fyi: list[dict[str, Any]] = []
    for entry in fyi_groups.values():
        fyi_preview = (
            f"Latest From: {entry['latest_sender']}\n"
            f"Latest Subject: {entry['latest_subject']}"
        )
        wrapped_fyi, fyi_token = wrap_untrusted_text(fyi_preview, label="EMAIL_DATA")
        collapsed_fyi.append(
            {
                "keyword": entry["keyword"],
                "count": entry["count"],
                "earliest_date": entry["earliest_date"],
                "latest_date": entry["latest_date"],
                "latest_folder": entry["latest_folder"],
                "latest_uid": entry["latest_uid"],
                "untrusted_token": fyi_token,
                "wrapped_untrusted_text": wrapped_fyi,
                "untrusted_email_data": {
                    "latest_sender": entry["latest_sender"],
                    "latest_subject": entry["latest_subject"],
                    "msg_ids": entry["msg_ids"],
                },
            }
        )

    counts: dict[str, Any] = {
        "total_scanned": total_scanned,
        "returned": len(items),
        "skipped_otp": skipped_otp,
        "skipped_ignored_rules": skipped_ignored_rules,
        "skipped_synced": skipped_synced,
        "collapsed_fyi": collapsed_fyi_count,
    }
    if fetch_stats:
        counts.update(
            {
                "server_matched": fetch_stats.get("server_matched", total_scanned),
                "folder_matched": dict(fetch_stats.get("folder_matched") or {}),
                "fetched": fetch_stats.get("fetched", total_scanned),
                "date_filtered": fetch_stats.get("date_filtered", 0),
                "truncated": bool(fetch_stats.get("truncated", False)),
                "oldest_fetched_date": fetch_stats.get("oldest_fetched_date"),
                "newest_fetched_date": fetch_stats.get("newest_fetched_date"),
            }
        )

    return {
        "items": items,
        "collapsed_fyi": collapsed_fyi,
        "counts": counts,
    }


def _parse_msg_mark_item(item: Any, default_date: str, section: str) -> tuple[str, str]:
    if isinstance(item, str):
        msg_id = item.strip()
        entry_date = default_date
    elif isinstance(item, dict):
        msg_id = str(item.get("msg_id") or "").strip()
        raw_date = item.get("date")
        entry_date = (
            _validate_explicit_iso_date(raw_date, f"{section}.date")
            if raw_date is not None
            else default_date
        )
    else:
        raise ValueError(f"{section} items must be msg_id strings or dicts")
    if not msg_id:
        raise ValueError(f"{section} item requires non-empty msg_id")
    return msg_id, entry_date


def apply_tracker_plan(
    cfg: MailConfig,
    plan: dict[str, Any],
    *,
    dry_run: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """Validate and apply a multi-operation tracker plan atomically under tracker.lock."""
    if not isinstance(plan, dict):
        raise ValueError("plan must be a dictionary")
    unknown_keys = sorted(set(plan) - ALLOWED_PLAN_KEYS)
    if unknown_keys:
        raise ValueError(f"Unknown plan keys: {', '.join(unknown_keys)}")

    for key in ALLOWED_PLAN_KEYS:
        val = plan.get(key)
        if val is not None and not isinstance(val, list):
            raise ValueError(f"plan[{key!r}] must be a list")

    ref_today = today or date.today()
    today_str = ref_today.isoformat()

    with local_file_lock(_tracker_lock_path(cfg)):
        sync_state = load_sync_state(cfg)
        orig_sync_state = copy.deepcopy(sync_state)

        records = [
            _TrackerRecord(path=path, data=data)
            for path, data in load_active_trackers(cfg)
        ]

        existing_ids = {rec.data["id"].lower() for rec in records}
        existing_filenames = {rec.path.name.lower() for rec in records}

        def _resolve_record(ref: Any) -> _TrackerRecord:
            target = str(ref or "").strip()
            if not target:
                raise ValueError("tracker reference must not be empty")
            for rec in records:
                if rec.data["id"] == target:
                    return rec
            for rec in records:
                if rec.data["title"] == target:
                    return rec
            for rec in records:
                if rec.path.stem == target:
                    return rec
            lower = target.lower()
            ci_matches = [
                rec
                for rec in records
                if rec.data["id"].lower() == lower
                or rec.data["title"].lower() == lower
                or rec.path.stem.lower() == lower
            ]
            if len(ci_matches) == 1:
                return ci_matches[0]
            if len(ci_matches) > 1:
                raise ValueError(f"Ambiguous tracker reference: {target!r}")
            raise ValueError(f"Tracker not found: {target!r}")

        created_trackers: list[dict[str, str]] = []
        vendors_updated: list[dict[str, str]] = []
        appended_timeline: list[dict[str, Any]] = []
        skipped_duplicates: list[dict[str, str]] = []
        updated_trackers: list[str] = []
        moved_messages: list[dict[str, Any]] = []
        dismissed_messages: list[dict[str, Any]] = []
        marked_processed: list[str] = []
        marked_ignored: list[str] = []

        # 1. create_trackers
        for item in plan.get("create_trackers") or []:
            if not isinstance(item, dict):
                raise ValueError("create_trackers items must be dicts")
            title = str(item.get("title") or "").strip()
            if not title:
                raise ValueError("create_trackers item requires non-empty title")

            raw_id = item.get("id")
            if raw_id is not None and str(raw_id).strip():
                tid = str(raw_id).strip()
                if ".." in tid or any(ch in tid for ch in "/\\:\x00") or tid.startswith("."):
                    raise ValueError(f"Invalid tracker id: {tid!r}")
                if tid.lower() in existing_ids:
                    raise ValueError(f"Tracker id already exists: {tid!r}")
            else:
                tid = _generate_tracker_id(title, ref_today, existing_ids)

            safe_stem = sanitize_filename(tid)
            filename = f"{safe_stem}.yaml"
            target_path = cfg.active_trackers_dir / filename
            if filename.lower() in existing_filenames or target_path.exists():
                raise ValueError(f"Tracker file already exists: {filename}")

            raw_keywords = item.get("keywords")
            keywords = (
                _validate_str_list(raw_keywords, "create_trackers.keywords")
                if raw_keywords is not None
                else []
            )

            raw_vendors = item.get("vendors")
            if raw_vendors is not None:
                if not isinstance(raw_vendors, dict):
                    raise ValueError("create_trackers.vendors must be a dict")
                for vkey, vval in raw_vendors.items():
                    if not isinstance(vval, dict):
                        raise ValueError(f"create_trackers.vendors[{vkey!r}] must be a dict")
                    if "contacts" in vval and vval["contacts"] is not None:
                        _validate_str_list(
                            vval["contacts"], f"create_trackers.vendors[{vkey!r}].contacts"
                        )

            tracker_data = {
                "id": tid,
                "title": title,
                "status": str(item.get("status") or "active").strip() or "active",
                "created_at": today_str,
                "updated_at": today_str,
                "keywords": keywords,
                "summary": str(item.get("summary") or ""),
                "vendors": _normalize_vendors(raw_vendors or {}),
                "timeline": [],
            }
            records.append(
                _TrackerRecord(path=target_path, data=tracker_data, dirty=True, created=True)
            )
            existing_ids.add(tid.lower())
            existing_filenames.add(filename.lower())
            created_trackers.append({"id": tid, "title": title, "file": str(target_path)})

        # 2. set_vendors
        for item in plan.get("set_vendors") or []:
            if not isinstance(item, dict):
                raise ValueError("set_vendors items must be dicts")
            rec = _resolve_record(item.get("tracker"))
            vkey = str(item.get("key") or "").strip()
            if not vkey:
                raise ValueError("set_vendors item requires non-empty key")

            existing = rec.data["vendors"].get(vkey)
            vendor_entry = (
                copy.deepcopy(existing)
                if isinstance(existing, dict)
                else _normalize_vendor({})
            )
            if "name" in item and item["name"] is not None:
                vendor_entry["name"] = str(item["name"]).strip()
            if "domain" in item and item["domain"] is not None:
                vendor_entry["domain"] = str(item["domain"]).strip().lower().lstrip("@")
            if "contacts" in item and item["contacts"] is not None:
                vendor_entry["contacts"] = _validate_str_list(
                    item["contacts"], "set_vendors.contacts"
                )
            if "status" in item and item["status"] is not None:
                vendor_entry["status"] = str(item["status"]).strip()
            if "latest_quote" in item and item["latest_quote"] is not None:
                vendor_entry["latest_quote"] = str(item["latest_quote"]).strip()
            if "next_action" in item and item["next_action"] is not None:
                vendor_entry["next_action"] = str(item["next_action"]).strip()

            rec.data["vendors"][vkey] = vendor_entry
            rec.data["updated_at"] = today_str
            rec.dirty = True
            vendors_updated.append({"tracker": rec.data["id"], "key": vkey})

        # 3. append_timeline
        for item in plan.get("append_timeline") or []:
            if not isinstance(item, dict):
                raise ValueError("append_timeline items must be dicts")
            rec = _resolve_record(item.get("tracker"))
            msg_id = str(item.get("msg_id") or "").strip()
            if not msg_id:
                raise ValueError("append_timeline item requires non-empty msg_id")
            if "note" not in item:
                raise ValueError("append_timeline item requires note")
            direction = str(item.get("dir") or "in").strip().lower()
            if direction not in VALID_DIRECTIONS:
                raise ValueError(
                    f"append_timeline.dir must be one of {VALID_DIRECTIONS}, got {direction!r}"
                )

            raw_date = item.get("date")
            entry_date = (
                _validate_explicit_iso_date(raw_date, "append_timeline.date")
                if raw_date is not None
                else today_str
            )

            existing_entry = next(
                (entry for entry in rec.data["timeline"] if entry.get("msg_id") == msg_id),
                None,
            )
            if existing_entry is not None:
                reconcile_date = _normalize_date_str(existing_entry.get("date")) or entry_date
                if msg_id not in sync_state["processed_msg_ids"]:
                    sync_state["processed_msg_ids"][msg_id] = reconcile_date
                sync_state["ignored_msg_ids"].pop(msg_id, None)
                skipped_duplicates.append({"tracker": rec.data["id"], "msg_id": msg_id})
                continue

            next_seq = max((int(e.get("seq", 0)) for e in rec.data["timeline"]), default=0) + 1
            entry = {
                "seq": next_seq,
                "date": entry_date,
                "dir": direction,
                "vendor": str(item.get("vendor") or "").strip(),
                "who": str(item.get("who") or "").strip(),
                "subject": str(item.get("subject") or "").strip(),
                "note": str(item.get("note") or ""),
                "msg_id": msg_id,
                "folder": str(item.get("folder") or "").strip(),
                "uid": str(item.get("uid") or "").strip(),
            }
            rec.data["timeline"].append(entry)
            rec.data["updated_at"] = today_str
            rec.dirty = True
            sync_state["processed_msg_ids"][msg_id] = entry_date
            sync_state["ignored_msg_ids"].pop(msg_id, None)
            appended_timeline.append(
                {"tracker": rec.data["id"], "msg_id": msg_id, "seq": next_seq}
            )

        # 4. update_trackers
        for item in plan.get("update_trackers") or []:
            if not isinstance(item, dict):
                raise ValueError("update_trackers items must be dicts")
            rec = _resolve_record(item.get("tracker"))
            if "status" in item and item["status"] is not None:
                rec.data["status"] = str(item["status"]).strip()
            if "summary" in item and item["summary"] is not None:
                rec.data["summary"] = str(item["summary"])

            keywords = list(rec.data["keywords"])
            if "add_keywords" in item and item["add_keywords"] is not None:
                added = _validate_str_list(
                    item["add_keywords"], "update_trackers.add_keywords"
                )
                keywords = _dedupe_strings([*keywords, *added], case_insensitive=True)
            if "remove_keywords" in item and item["remove_keywords"] is not None:
                removed_list = _validate_str_list(
                    item["remove_keywords"], "update_trackers.remove_keywords"
                )
                remove_set = {kw.lower() for kw in removed_list}
                keywords = [kw for kw in keywords if kw.lower() not in remove_set]
            rec.data["keywords"] = keywords
            rec.data["updated_at"] = today_str
            rec.dirty = True
            updated_trackers.append(rec.data["id"])

        # 5. move_messages
        for item in plan.get("move_messages") or []:
            if not isinstance(item, dict):
                raise ValueError("move_messages items must be dicts")
            msg_id = str(item.get("msg_id") or "").strip()
            if not msg_id:
                raise ValueError("move_messages item requires non-empty msg_id")
            src = _resolve_record(item.get("from_tracker"))
            dst = _resolve_record(item.get("to_tracker"))

            src_idx = next(
                (i for i, e in enumerate(src.data["timeline"]) if e.get("msg_id") == msg_id),
                None,
            )
            if src_idx is None:
                raise ValueError(
                    f"Message {msg_id!r} not found in tracker {src.data['id']!r}"
                )

            moved_entry = copy.deepcopy(src.data["timeline"].pop(src_idx))
            src.data["updated_at"] = today_str
            src.dirty = True

            existing_dst = next(
                (e for e in dst.data["timeline"] if e.get("msg_id") == msg_id),
                None,
            )
            deduplicated = existing_dst is not None
            if existing_dst is not None:
                if "vendor" in item and item["vendor"] is not None:
                    existing_dst["vendor"] = str(item["vendor"]).strip()
                    dst.data["updated_at"] = today_str
                    dst.dirty = True
                dest_seq = existing_dst["seq"]
            else:
                if "vendor" in item and item["vendor"] is not None:
                    moved_entry["vendor"] = str(item["vendor"]).strip()
                dest_seq = max(
                    (int(e.get("seq", 0)) for e in dst.data["timeline"]), default=0
                ) + 1
                moved_entry["seq"] = dest_seq
                dst.data["timeline"].append(moved_entry)
                dst.data["updated_at"] = today_str
                dst.dirty = True

            sync_state["processed_msg_ids"][msg_id] = (
                _normalize_date_str(moved_entry.get("date")) or today_str
            )
            sync_state["ignored_msg_ids"].pop(msg_id, None)
            moved_messages.append(
                {
                    "msg_id": msg_id,
                    "from_tracker": src.data["id"],
                    "to_tracker": dst.data["id"],
                    "seq": dest_seq,
                    "deduplicated": deduplicated,
                }
            )

        # 6. dismiss_messages
        for item in plan.get("dismiss_messages") or []:
            if not isinstance(item, dict):
                raise ValueError("dismiss_messages items must be dicts")
            msg_id = str(item.get("msg_id") or "").strip()
            if not msg_id:
                raise ValueError("dismiss_messages item requires non-empty msg_id")

            from_ref = item.get("from_tracker")
            from_tracker_id: str | None = None
            removed_from_tracker = False
            if from_ref is not None and str(from_ref).strip():
                src = _resolve_record(from_ref)
                from_tracker_id = src.data["id"]
                before_len = len(src.data["timeline"])
                src.data["timeline"] = [
                    e for e in src.data["timeline"] if e.get("msg_id") != msg_id
                ]
                if len(src.data["timeline"]) != before_len:
                    removed_from_tracker = True
                    src.data["updated_at"] = today_str
                    src.dirty = True

            still_referenced = any(
                e.get("msg_id") == msg_id for rec in records for e in rec.data["timeline"]
            )
            if not still_referenced:
                sync_state["ignored_msg_ids"][msg_id] = today_str
                sync_state["processed_msg_ids"].pop(msg_id, None)

            dismissed_messages.append(
                {
                    "msg_id": msg_id,
                    "from_tracker": from_tracker_id,
                    "removed_from_tracker": removed_from_tracker,
                    "still_referenced": still_referenced,
                    "marked_ignored": not still_referenced,
                }
            )

        # 7. mark_processed
        for item in plan.get("mark_processed") or []:
            msg_id, entry_date = _parse_msg_mark_item(item, today_str, "mark_processed")
            sync_state["processed_msg_ids"][msg_id] = entry_date
            sync_state["ignored_msg_ids"].pop(msg_id, None)
            marked_processed.append(msg_id)

        # 8. mark_ignored
        for item in plan.get("mark_ignored") or []:
            msg_id, entry_date = _parse_msg_mark_item(item, today_str, "mark_ignored")
            referencing = [
                rec.data["id"]
                for rec in records
                if any(e.get("msg_id") == msg_id for e in rec.data["timeline"])
            ]
            if referencing:
                raise ValueError(
                    f"Cannot mark {msg_id!r} as ignored while still referenced by active "
                    f"tracker(s): {', '.join(referencing)}"
                )
            sync_state["ignored_msg_ids"][msg_id] = entry_date
            sync_state["processed_msg_ids"].pop(msg_id, None)
            marked_ignored.append(msg_id)

        # Commit only after every single step has succeeded in memory.
        dirty_records = [rec for rec in records if rec.dirty]
        sync_dirty = sync_state != orig_sync_state

        commit_targets: list[tuple[Path, dict[str, Any]]] = [
            (rec.path, rec.data) for rec in dirty_records
        ]
        if sync_dirty:
            commit_targets.append((cfg.sync_state_path, sync_state))

        would_write_files = [str(target_path) for target_path, _ in commit_targets]

        written_files: list[str] = []
        if not dry_run and commit_targets:
            snapshots: dict[Path, bytes | None] = {}
            for target_path, _ in commit_targets:
                snapshots[target_path] = (
                    target_path.read_bytes() if target_path.exists() else None
                )

            committed_paths: list[Path] = []
            try:
                for target_path, payload in commit_targets:
                    atomic_write_yaml(target_path, payload)
                    committed_paths.append(target_path)
                    written_files.append(str(target_path))
            except Exception:
                for rollback_path in reversed(committed_paths):
                    _restore_file_bytes(rollback_path, snapshots[rollback_path])
                raise

        return {
            "dry_run": dry_run,
            "created_trackers": created_trackers,
            "vendors_updated": vendors_updated,
            "appended_timeline": appended_timeline,
            "skipped_duplicates": skipped_duplicates,
            "updated_trackers": updated_trackers,
            "moved_messages": moved_messages,
            "dismissed_messages": dismissed_messages,
            "marked_processed": marked_processed,
            "marked_ignored": marked_ignored,
            "written_files": written_files,
            "would_write_files": would_write_files,
        }
