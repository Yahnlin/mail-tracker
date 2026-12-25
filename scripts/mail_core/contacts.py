"""Address book and multi-level group resolution for mail-tracker."""

from __future__ import annotations

from email.utils import parseaddr
from pathlib import Path
from typing import Any

from .config import MailConfig
from .io_utils import atomic_write_yaml, local_file_lock, read_yaml

VALID_GROUP_FIELDS = ("to", "cc")


def _contacts_lock_path(cfg: MailConfig) -> Path:
    return cfg.locks_dir / "contacts.lock"


def _normalize_email_key(raw: str) -> str:
    _, addr = parseaddr(raw)
    cleaned = addr.strip() if addr.strip() else raw.strip().strip("<>")
    return cleaned.lower()


def _dedupe_ids(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        pid = str(item).strip()
        if pid and pid not in seen:
            seen.add(pid)
            result.append(pid)
    return result


def _normalize_contacts(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"people": {}, "groups": {}}

    raw_people = raw.get("people")
    people: dict[str, dict[str, str]] = {}
    if isinstance(raw_people, dict):
        for key, value in raw_people.items():
            pid = str(key).strip()
            if not pid:
                continue
            entry = value if isinstance(value, dict) else {}
            people[pid] = {
                "name": str(entry.get("name") or "").strip(),
                "email": str(entry.get("email") or "").strip(),
                "org": str(entry.get("org") or "").strip(),
                "role": str(entry.get("role") or "").strip(),
                "notes": str(entry.get("notes") or "").strip(),
            }

    raw_groups = raw.get("groups")
    groups: dict[str, dict[str, Any]] = {}
    if isinstance(raw_groups, dict):
        for key, value in raw_groups.items():
            gname = str(key).strip()
            if not gname:
                continue
            entry = value if isinstance(value, dict) else {}
            to_members = _dedupe_ids(entry.get("to"))
            to_set = set(to_members)
            cc_members = [pid for pid in _dedupe_ids(entry.get("cc")) if pid not in to_set]
            groups[gname] = {
                "desc": str(entry.get("desc") or "").strip(),
                "to": to_members,
                "cc": cc_members,
            }

    return {"people": people, "groups": groups}


def _group_memberships_for(
    groups: dict[str, dict[str, Any]], person_id: str
) -> list[dict[str, str]]:
    memberships: list[dict[str, str]] = []
    for gname in sorted(groups):
        ginfo = groups[gname]
        if person_id in ginfo["to"]:
            memberships.append({"group": gname, "field": "to", "desc": ginfo["desc"]})
        if person_id in ginfo["cc"]:
            memberships.append({"group": gname, "field": "cc", "desc": ginfo["desc"]})
    return memberships


def _format_group_entry(group: str, entry: dict[str, Any]) -> dict[str, Any]:
    to_list = list(entry["to"])
    cc_list = list(entry["cc"])
    return {
        "group": group,
        "desc": entry["desc"],
        "to": to_list,
        "cc": cc_list,
        "to_count": len(to_list),
        "cc_count": len(cc_list),
    }


def load_contacts(cfg: MailConfig) -> dict[str, Any]:
    """Load and normalize contacts.yaml into ``{"people": ..., "groups": ...}``."""
    raw = read_yaml(cfg.contacts_path, default={})
    return _normalize_contacts(raw)


def upsert_contact(
    cfg: MailConfig,
    *,
    person_id: str,
    name: str,
    email: str,
    org: str = "",
    role: str = "",
    notes: str = "",
    group: str | None = None,
    field: str = "to",
) -> dict[str, Any]:
    """Create or update a person, optionally adding them to a group field."""
    pid = person_id.strip()
    cleaned_email = email.strip()
    if not pid:
        raise ValueError("person_id must not be empty")
    if not cleaned_email:
        raise ValueError("email must not be empty")

    group_name = group.strip() if group is not None else ""
    if group is not None and not group_name:
        raise ValueError("group must not be empty when provided")
    if group_name and field not in VALID_GROUP_FIELDS:
        raise ValueError(f"field must be one of {VALID_GROUP_FIELDS}, got {field!r}")

    with local_file_lock(_contacts_lock_path(cfg)):
        data = load_contacts(cfg)
        data["people"][pid] = {
            "name": name.strip(),
            "email": cleaned_email,
            "org": org.strip(),
            "role": role.strip(),
            "notes": notes.strip(),
        }

        if group_name:
            gentry = data["groups"].setdefault(group_name, {"desc": "", "to": [], "cc": []})
            other_field = "cc" if field == "to" else "to"
            if pid in gentry[other_field]:
                gentry[other_field] = [member for member in gentry[other_field] if member != pid]
            if pid not in gentry[field]:
                gentry[field].append(pid)

        atomic_write_yaml(cfg.contacts_path, data)
        memberships = _group_memberships_for(data["groups"], pid)
        return {
            "person_id": pid,
            **data["people"][pid],
            "groups": memberships,
        }


def find_contacts(cfg: MailConfig, query: str) -> list[dict[str, Any]]:
    """Case-insensitive substring search across contact fields and group memberships."""
    data = load_contacts(cfg)
    needle = query.strip().lower()
    results: list[dict[str, Any]] = []

    for pid in sorted(data["people"]):
        person = data["people"][pid]
        memberships = _group_memberships_for(data["groups"], pid)
        if needle:
            haystacks = [
                pid,
                person["name"],
                person["email"],
                person["org"],
                person["role"],
                person["notes"],
            ]
            for membership in memberships:
                haystacks.append(membership["group"])
                haystacks.append(membership["desc"])
            if not any(needle in value.lower() for value in haystacks if value):
                continue

        results.append(
            {
                "person_id": pid,
                **person,
                "groups": memberships,
            }
        )

    return results


def list_groups(cfg: MailConfig) -> list[dict[str, Any]]:
    """Return sorted group summaries with member counts."""
    data = load_contacts(cfg)
    return [_format_group_entry(gname, data["groups"][gname]) for gname in sorted(data["groups"])]


def add_group_member(
    cfg: MailConfig,
    *,
    group: str,
    person_id: str,
    field: str = "to",
    desc: str | None = None,
) -> dict[str, Any]:
    """Add an existing person to a group's ``to`` or ``cc`` list idempotently."""
    group_name = group.strip()
    pid = person_id.strip()
    if not group_name:
        raise ValueError("group must not be empty")
    if field not in VALID_GROUP_FIELDS:
        raise ValueError(f"field must be one of {VALID_GROUP_FIELDS}, got {field!r}")

    with local_file_lock(_contacts_lock_path(cfg)):
        data = load_contacts(cfg)
        if pid not in data["people"]:
            raise ValueError(f"Unknown person_id: {pid!r}")

        gentry = data["groups"].setdefault(group_name, {"desc": "", "to": [], "cc": []})
        if desc is not None:
            gentry["desc"] = desc.strip()

        other_field = "cc" if field == "to" else "to"
        if pid in gentry[other_field]:
            gentry[other_field] = [member for member in gentry[other_field] if member != pid]
        if pid not in gentry[field]:
            gentry[field].append(pid)

        atomic_write_yaml(cfg.contacts_path, data)
        return _format_group_entry(group_name, gentry)


def remove_group_member(
    cfg: MailConfig,
    *,
    group: str,
    person_id: str,
    field: str | None = None,
) -> dict[str, Any]:
    """Remove a person from one or both fields of an existing group."""
    group_name = group.strip()
    pid = person_id.strip()
    if field is not None and field not in VALID_GROUP_FIELDS:
        raise ValueError(f"field must be None or one of {VALID_GROUP_FIELDS}, got {field!r}")

    with local_file_lock(_contacts_lock_path(cfg)):
        data = load_contacts(cfg)
        if group_name not in data["groups"]:
            raise ValueError(f"Unknown group: {group_name!r}")

        gentry = data["groups"][group_name]
        fields_to_update = (field,) if field is not None else VALID_GROUP_FIELDS
        removed = False
        for target_field in fields_to_update:
            if pid in gentry[target_field]:
                gentry[target_field] = [
                    member for member in gentry[target_field] if member != pid
                ]
                removed = True

        if removed:
            atomic_write_yaml(cfg.contacts_path, data)

        result = _format_group_entry(group_name, gentry)
        result["removed"] = removed
        return result


def resolve_groups(cfg: MailConfig, group_names: list[str]) -> dict[str, Any]:
    """Expand group names to deduplicated To/Cc email lists with To > Cc precedence."""
    data = load_contacts(cfg)
    people = data["people"]
    groups = data["groups"]
    my_emails = cfg.all_my_emails

    missing_groups: list[str] = []
    seen_missing_groups: set[str] = set()
    valid_groups: list[dict[str, Any]] = []

    for raw_name in group_names:
        gname = str(raw_name).strip()
        if not gname:
            continue
        if gname not in groups:
            if gname not in seen_missing_groups:
                seen_missing_groups.add(gname)
                missing_groups.append(gname)
            continue
        valid_groups.append(groups[gname])

    to_emails: list[str] = []
    cc_emails: list[str] = []
    excluded_self: list[str] = []
    missing_people: list[str] = []

    seen_to: set[str] = set()
    seen_cc: set[str] = set()
    seen_excluded: set[str] = set()
    seen_missing_people: set[str] = set()

    def _record_missing_person(pid: str) -> None:
        if pid not in seen_missing_people:
            seen_missing_people.add(pid)
            missing_people.append(pid)

    def _record_excluded(email_addr: str, email_key: str) -> None:
        if email_key not in seen_excluded:
            seen_excluded.add(email_key)
            excluded_self.append(email_addr)

    # Pass 1: resolve all To recipients first so To strictly takes precedence over Cc.
    for gentry in valid_groups:
        for pid in gentry["to"]:
            person = people.get(pid)
            if person is None:
                _record_missing_person(pid)
                continue
            email_addr = person["email"].strip()
            if not email_addr:
                continue
            email_key = _normalize_email_key(email_addr)
            if email_key in my_emails:
                _record_excluded(email_addr, email_key)
                continue
            if email_key not in seen_to:
                seen_to.add(email_key)
                to_emails.append(email_addr)

    # Pass 2: resolve Cc recipients, skipping anyone already placed in To.
    for gentry in valid_groups:
        for pid in gentry["cc"]:
            person = people.get(pid)
            if person is None:
                _record_missing_person(pid)
                continue
            email_addr = person["email"].strip()
            if not email_addr:
                continue
            email_key = _normalize_email_key(email_addr)
            if email_key in my_emails:
                _record_excluded(email_addr, email_key)
                continue
            if email_key in seen_to or email_key in seen_cc:
                continue
            seen_cc.add(email_key)
            cc_emails.append(email_addr)

    return {
        "to": to_emails,
        "cc": cc_emails,
        "excluded_self": excluded_self,
        "missing_groups": missing_groups,
        "missing_people": missing_people,
    }
