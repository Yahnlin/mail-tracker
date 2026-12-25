# Mail Tracker

[English](README.md) | [简体中文](README_zh.md)

A **pure-IMAP, draft-only, zero-hard-delete, file-based** corporate email triage, matter/vendor tracking, and Markdown draft authoring CLI & AI Agent Skill.

Designed for procurement, engineering, and project management workflows where you want AI assistance for daily email briefings, quotation comparison, follow-up tracking, and polished HTML reply drafting—**without ever giving an agent SMTP send access, permanent delete privileges, or access to a database**.

---

## Core Design Principles

- **Draft-Only (Human-in-the-Loop Sending)**: Never sends email via SMTP. Drafts are authored locally in Markdown and pushed to your IMAP `Drafts` folder (`push-draft`) for final review and manual sending in Outlook, Mail Master, or webmail. Manually sent messages are automatically discovered on the next read-only `scan` from `Sent`.
- **Zero Hard Deletion**: `INBOX` and `Sent` are strictly read-only (`EXAMINE` / `BODY.PEEK`, preserving `\Seen` unread badges). Replacing an older draft (`push-draft`) or removing a draft (`delete-draft`) **only moves it to `Trash`** (`UID MOVE` or verified `UID COPY` → single-UID removal) after verifying its `X-Mail-Tracker-Nonce` or `Message-ID` fingerprint. Lost drafts can be losslessly restored back to `Drafts` via `restore-draft`.
- **Server Drafts as Single Source of Truth**: After a successful `push-draft`, temporary local `.md` and quote assets inside `drafts/` are automatically cleaned up (override with `--keep-local`). To edit any draft on the server—including drafts manually edited in your mail client—simply run `pull-draft --uid <UID>`, edit, and `push-draft`.
- **Fast, Attachment-Free Scanning**: `scan`, `list`, and `search` batch-fetch `HEADER.FIELDS + INTERNALDATE + BODYSTRUCTURE` without downloading attachments. `scan` applies header-level filtering first (OTP, ignored senders/domains/subjects, synced IDs, and periodic FYI collapsing) and fetches only short leading text snippets (`4 KB` plain / `16 KB` HTML) for surviving new candidates, flagging image-only emails automatically.
- **No Database, Cloud-Sync Friendly**: Contacts, matter/vendor trackers, and sync state live as human-readable UTF-8 YAML files in `MAIL_TRACKER_DATA_DIR` (ready for OneDrive/Dropbox sync) with local OS file locking, read-back validated atomic writes, and OneDrive conflict detection.
- **Prompt-Injection & Credential Isolation**: External email headers, subjects, filenames, and bodies are wrapped in per-message random-nonce boundaries in both plain text and `--json` output. Credentials stay outside any workspace in `~/.config/mail-tracker/mail.env` and are redacted from all logs and errors.

---

## Quick Start

### Requirements

- Python `>= 3.11`
- [`uv`](https://docs.astral.sh/uv/)

### 1. Install dependencies

```bash
git clone https://github.com/Yahnlin/mail-tracker.git
cd mail-tracker
uv sync
```

### 2. Configure IMAP credentials

Copy [`mail.env.example`](mail.env.example) to your local config directory (do **not** place real credentials inside this repository or a cloud-synced drive):

- **Windows**: `%USERPROFILE%\.config\mail-tracker\mail.env`
- **macOS / Linux**: `~/.config/mail-tracker/mail.env`

Fill in the 3 required fields (`IMAP_HOST`, `MAIL_USER`, `MAIL_PASSWORD`). All other 18 optional parameters can be left blank to use sensible defaults:

```dotenv
IMAP_HOST=imap.corp.com
MAIL_USER=me@corp.com
MAIL_PASSWORD=your_client_app_password
```

### 3. Run diagnostics

```bash
uv run --project /path/to/mail-tracker python /path/to/mail-tracker/scripts/mail_cli.py doctor --json
```

`doctor` verifies IMAP connectivity, folder discovery (RFC 6154 special-use flags + English/Chinese fallback names), atomic YAML read/write health in `MAIL_TRACKER_DATA_DIR`, OneDrive conflict copies, and active config/data/temp paths.

---

## Configuration & Storage Layout

### Environment Variables (`mail.env`)

All keys are listed in [`mail.env.example`](mail.env.example); leaving any optional key blank uses its default:

| Key | Required | Default | Description |
|---|---|---|---|
| `IMAP_HOST` | Yes (IMAP) | — | IMAP server hostname |
| `IMAP_PORT` | No | `993` | IMAP port (`1–65535`) |
| `IMAP_SSL` | No | `true` | Use SSL/TLS (`true`/`false`/`1`/`0`/`yes`/`no`/`on`/`off`) |
| `TLS_REJECT_UNAUTHORIZED` | No | `true` | Verify TLS certificate (`false` only for internal self-signed CAs) |
| `MAIL_USER` | Yes (IMAP) | — | IMAP login username |
| `MAIL_PASSWORD` | Yes (IMAP) | — | Client app password (supports `$`; quote if leading/trailing spaces) |
| `MY_EMAIL` | No | `MAIL_USER` | Primary sender email address |
| `MY_ALIASES` | No | Empty | Comma-separated personal aliases excluded from `reply --all` & groups |
| `FOLDER_INBOX` | No | `INBOX` | Inbox folder name |
| `FOLDER_SENT` | No | Auto-detect | Sent folder name |
| `FOLDER_DRAFTS` | No | Auto-detect | Drafts folder name |
| `FOLDER_TRASH` | No | Auto-detect | Trash folder name (destination for replaced/removed drafts) |
| `MAIL_TRACKER_DATA_DIR` | No | `~/mail_tracker_data` | Core YAML data directory (can point to OneDrive/sync folder) |
| `MAIL_TRACKER_TEMP_DIR` | No | OS Temp `mail_tracker_temp` | Local temp storage (`drafts/`, `downloads/`, `locks/`), never synced |
| `DEFAULT_SIGNATURE` | No | `signatures.yaml` default or `zh` | Default signature key, label, alias, or `none` |
| `MAX_ATTACHMENT_MB` | No | `15` | Pre-upload raw size cap (MB) for attachments + inline assets |
| `OTP_SKIP_KEYWORDS` | No | `验证码,OTP,verification code,password reset,密码重置` | Skip OTP/verification emails during `scan` |
| `IGNORED_SENDERS` | No | Empty | Comma-separated ignored sender addresses |
| `IGNORED_DOMAINS` | No | Empty | Comma-separated ignored sender domains (matches subdomains) |
| `IGNORED_SUBJECT_KEYWORDS` | No | Empty | Comma-separated non-OTP subject keywords to skip during `scan` |
| `FYI_SUBJECT_KEYWORDS` | No | Empty | Comma-separated subject keywords to collapse into summary counts in `scan` |

> An optional process-level environment variable `MAIL_ENV_FILE` overrides the config file path.

### Directory Layout

```text
MAIL_TRACKER_DATA_DIR/                  # Syncable business memory
├── contacts.yaml                       # People directory & multi-level groups
├── sync_state.yaml                     # Processed & ignored Message-ID ledger
├── trackers/active/<id>.yaml           # Active matters, vendor quotes & timelines
├── templates/
│   ├── signatures.yaml                 # Optional custom signature registry (or signatures_index.yaml)
│   ├── signature_zh.md                 # Markdown/HTML signature templates
│   └── signature_en.md
└── assets/                             # Local images (e.g. company logo) referenced by signatures

MAIL_TRACKER_TEMP_DIR/                  # Machine-local temporary workspace (not synced)
├── drafts/                             # Temporary .md drafts, .quote.html, and CID assets
├── downloads/                          # Attachments saved by `read --save-attachments` / `forward` / `pull-draft`
└── locks/                              # OS-native local file locks
```

### Custom Signatures (`templates/signatures.yaml`)

You can register any number of signatures with custom labels and aliases (both `signatures.yaml` and `signatures_index.yaml` are supported, and standalone `templates/*.md` files are auto-discovered):

```yaml
default: en
signatures:
  en:
    label: International Project Signature
    file: signature_en.md
    aliases: [intl, english]
    notes: "English signature with 80x80 inline logo"
```

---

## CLI Reference

Every command supports `--json` and can be invoked from any working directory:

```bash
uv run --project <repo_dir> python <repo_dir>/scripts/mail_cli.py <command> [options]
```

### Diagnostics & Read-Only Mail

| Command | Description |
|---|---|
| `doctor [--json]` | Check IMAP connectivity, folder resolution, data dir atomic write health, OneDrive conflicts, and effective paths |
| `folders [--json]` | List all IMAP folders with decoded Modified UTF-7 names and special-use flags |
| `scan [--days 14] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--limit 40] [--include-processed] [--json]` | Dual-folder (`INBOX` + `Sent`) batch header+`BODYSTRUCTURE` scan with exact local `Date` filtering, OTP/noise skipping, FYI collapsing, post-filter snippet fetching, truncation stats, and 2-layer tracker matching |
| `list [--folder INBOX] [--limit 20] [--unread] [--days 7] [--since ...] [--until ...] [--with-snippet\|--no-snippet] [--json]` | List message headers (auto-enables body snippets when listing `Drafts`) |
| `search [--folder INBOX] [--all-folders] [--from ...] [--to ...] [--subject ...] [--since ...] [--until ...] [--text ...] [--limit 50] [--with-snippet] [--json]` | Search headers across one or all selectable folders |
| `read [--msg-id ID] [--uid UID [--folder INBOX]] [--save-attachments] [--json]` | Read cleaned Markdown body wrapped in random-nonce untrusted boundaries; optionally save attachments to disk |

### Contacts & Multi-Level Groups

| Command | Description |
|---|---|
| `contact find <query> [--json]` | Fuzzy search contacts |
| `contact upsert --id ID --name NAME --email EMAIL [--org ...] [--role ...] [--group ...] [--field to\|cc] [--notes ...] [--json]` | Create or update a contact (alias: `contact add`) |
| `group list [--json]` | List all contact groups |
| `group add-member --group GROUP --person-id ID [--field to\|cc] [--desc ...] [--json]` | Add a contact to a group |
| `group remove-member --group GROUP --person-id ID [--field to\|cc] [--json]` | Remove a contact from a group |
| `group resolve <group1> [group2 ...] [--json]` | Expand groups with `To > Cc` deduplication and automatic self-exclusion |

### Matter & Vendor Tracking

| Command | Description |
|---|---|
| `track list [--json]` | List active matters with auto-computed `waiting_days` and `waiting_vendors` |
| `track show <id_or_title> [--limit 50] [--vendor KEY] [--keyword KW] [--all] [--json]` | Inspect vendor quotation cards and filtered/sliced timeline |
| `track search <query> [--json]` | Search active trackers, vendors, and timelines locally |
| `track apply <plan.json \| -> [--dry-run] [--json]` | Atomically commit all tracker creations, vendor updates, timeline appends, moves, dismissals, and sync-state marks in one locked transaction (with rollback on write failure) |

### Signatures & Markdown Drafts

| Command | Description |
|---|---|
| `signature list [--json]` | List registered and auto-discovered signature templates |
| `new [--to ...] [--cc ...] [--bcc ...] [--group ...] [--subject ...] [--format html\|plain] [--signature KEY_OR_LABEL] [--json]` | Create a new local Markdown draft |
| `reply [--msg-id ID] [--uid UID [--folder INBOX]] [--all] [--to ...] [--cc ...] [--bcc ...] [--group ...] [--signature ...] [--json]` | Create a reply draft with thread headers, collapsed `Re:` prefix, native-style HTML quote header card, and lossless original HTML quote (`--to` overrides `To`; with `--all`, remaining auto recipients move to `Cc`) |
| `forward [--msg-id ID] [--uid UID [--folder INBOX]] [--to ...] [--cc ...] [--bcc ...] [--group ...] [--no-attachments] [--signature ...] [--json]` | Create a forward draft with lossless quote card and optional original attachments |
| `pull-draft [--uid UID] [--msg-id ID] [--json]` | Pull an existing server draft (including drafts edited in external mail clients) from IMAP `Drafts` into an editable local `.md` draft |
| `push-draft <draft.md> [--keep-local] [--json]` | Compile Markdown + isolated inline CSS + signature + lossless quote, append to `Drafts`, verify fingerprint and move previous draft to `Trash`, and auto-clean local temp files |
| `delete-draft [draft.md] [--uid UID] [--allow-external] [--delete-local] [--json]` | Move a draft from `Drafts` to `Trash` (never permanently deletes) |
| `restore-draft --uid UID [--copy] [--allow-non-draft] [--json]` | Losslessly restore a draft from `Trash` back into `Drafts` |

---

## Using as an AI Agent Skill

This repository is structured as a ready-to-use Agent Skill:

- [`SKILL.md`](SKILL.md): Complete operating SOP for AI agents (security & anti-injection iron laws, 4-step daily morning briefing workflow, draft authoring/editing workflow, and self-contained `track apply` JSON schema).
- [`references/reply_style.md`](references/reply_style.md): Bilingual business email tone, follow-up phrasing, and Markdown table style guidelines.

---

## Development & Testing

Run the full offline test suite (288 tests covering config, locking/atomic IO, IMAP protocol & `BODYSTRUCTURE`, MIME parsing/building, security isolation, trackers, contacts, and CLI):

```bash
uv run pytest
```
