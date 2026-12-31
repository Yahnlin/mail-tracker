"""Offline tests for local drafts and their serialized MIME trees."""

import hashlib
import json
import re
from dataclasses import replace
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from mail_core import mime_builder
from mail_core.config import MailConfig
from mail_core.drafts import (
    FORWARD_NOTE_PLACEHOLDER,
    REF_END_MARKER,
    REF_START_MARKER,
    build_reply_recipients,
    create_forward_draft,
    create_new_draft,
    create_reply_draft,
    ensure_subject_prefix,
    extract_email_address,
    parse_draft_file,
    update_draft_uid,
    write_draft_file,
)
from mail_core.mime_builder import (
    AttachmentLimitError,
    DraftBuildError,
    build_mime_message,
    strip_ref_blocks,
)
from mail_core.models import DraftMeta, EmailSummary, ParsedEmail, SafeMailError


@pytest.fixture
def cfg(tmp_path: Path) -> MailConfig:
    return MailConfig(
        mail_user="login@example.org",
        my_email="me@example.com",
        my_aliases=("team@example.com",),
        mail_tracker_data_dir=tmp_path / "mail_tracker_data",
        mail_tracker_temp_dir=tmp_path / "mail_tracker_temp",
    )


@pytest.fixture
def original() -> ParsedEmail:
    return ParsedEmail(
        summary=EmailSummary(
            uid="43",
            msg_id="<current@example.org>",
            folder="INBOX",
            date="2026-12-24",
            sender="Sender <sender@example.org>",
            reply_to="Help Desk <help@example.org>",
            to=["Me <ME@example.com>", "Alice <alice@example.org>", "HELP@example.org"],
            cc=["ALICE@example.org", "Bob <bob@example.org>", "team@example.com",
                "Bob@example.org", "Login@example.org"],
            subject="项目进度",
            seen=True,
            has_attachments=False,
            attachments=[],
            references=["<first@example.org>", "<first@example.org>", "<second@example.org>"],
        ),
        body_markdown="Original Markdown",
        body_plain="Private excerpt\n第二行",
        raw_html=None,
        attachments=[],
        inline_assets=[],
    )


def _write(path: Path, data: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def _wire(msg: EmailMessage) -> EmailMessage:
    parsed = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
    for part in parsed.walk():
        assert not part.defects
        if not part.is_multipart():
            assert part.get_payload(decode=True) is not None
    return parsed


def _html(msg: EmailMessage) -> str:
    return msg.get_body(preferencelist=("html",)).get_content()


def _parts(msg: EmailMessage) -> list[str]:
    return [part.get_content_type() for part in msg.iter_parts()]


def test_draft_round_trip_and_uid_preserve_body_bytes(cfg):
    path = cfg.drafts_dir / "测试.md"
    meta = DraftMeta(
        draft_uid="001", subject="会议: 进展", to=["王先生 <wang@example.org>"],
        attachments=["材料 1.pdf"], references=["<中文@example.org>"],
    )
    body = "\r\n  中文  \r\n---\n\n收尾  \n最后一行\t"
    assert write_draft_file(path, meta, body) == path
    assert "会议: 进展" in path.read_text(encoding="utf-8")
    assert parse_draft_file(path) == (meta, body)
    update_draft_uid(path, 57)
    assert parse_draft_file(path) == (replace(meta, draft_uid="57"), body)
    assert path.read_bytes().endswith(b"---\n" + body.encode())


def test_manual_draft_with_bom_and_crlf(cfg):
    path = _write(
        cfg.drafts_dir / "manual.md",
        "\ufeff---\r\ndraft_uid: 45\r\nto:\r\nsubject: 测试\r\n---\r\n\r\n原文\r\n",
    )
    assert parse_draft_file(path) == (DraftMeta(draft_uid="45", subject="测试"), "\r\n原文\r\n")


@pytest.mark.parametrize("text", [
    "正文", "---\nsubject: hello\n", "---\nto: [\n---\n",
    "---\n- field\n---\n", "---\nto: somebody@example.org\n---\n",
    "---\ncc: [3]\n---\n", "---\nunknown: value\n---\n",
])
def test_bad_frontmatter_is_actionable(cfg, text):
    path = _write(cfg.drafts_dir / "bad.md", text)
    with pytest.raises(ValueError, match="frontmatter"):
        parse_draft_file(path)
    with pytest.raises(DraftBuildError, match="frontmatter"):
        build_mime_message(path, cfg)


def test_reply_to_and_sender_fallback(original, cfg):
    summary = original.summary
    assert extract_email_address(summary.reply_to) == "help@example.org"
    assert extract_email_address("alice@example.org") == "alice@example.org"
    assert build_reply_recipients(summary, cfg.all_my_emails) == ([summary.reply_to], [])
    summary.reply_to = ""
    assert build_reply_recipients(summary, cfg.all_my_emails) == ([summary.sender], [])


def test_reply_all_preserves_first_to_and_removes_self_and_aliases(original, cfg):
    assert build_reply_recipients(original.summary, cfg.all_my_emails, reply_all=True) == (
        ["Help Desk <help@example.org>", "Alice <alice@example.org>"],
        ["Bob <bob@example.org>"],
    )


@pytest.mark.parametrize("reply_all", [False, True])
def test_reply_to_sent_mail_and_all_self_fallback(original, cfg, reply_all):
    summary = replace(
        original.summary, sender="Me <me@example.com>", reply_to="",
        to=["TEAM@example.com", "Client <client@example.org>"], cc=[],
    )
    assert build_reply_recipients(summary, cfg.all_my_emails, reply_all=reply_all) == (
        ["Client <client@example.org>"], [],
    )
    summary.to = ["TEAM@example.com"]
    assert build_reply_recipients(summary, cfg.all_my_emails, reply_all=reply_all) == (summary.to, [])


@pytest.mark.parametrize(("prefix", "existing"), [
    ("Re:", "Re:"), ("Re:", "RE:"), ("Re:", "回复:"), ("Re:", "回复："),
    ("Re:", "答复:"), ("Re:", "答复："), ("Fwd:", "Fwd:"), ("Fwd:", "FWD:"),
    ("Fwd:", "FW:"), ("Fwd:", "转发:"), ("Fwd:", "转发："),
])
def test_localized_subject_prefixes(prefix, existing):
    value = f"{existing} 会议"
    assert ensure_subject_prefix(value, prefix) == value
    assert ensure_subject_prefix("会议", prefix) == f"{prefix} 会议"


@pytest.mark.parametrize(
    ("subject", "prefix", "expected"),
    [
        ("Re: Re: Vendor Alpha Concrete", "Re:", "Re: Vendor Alpha Concrete"),
        ("RE: 回复：答复: 混凝土报价", "Re:", "Re: 混凝土报价"),
        ("Re: Re: Fwd: 合同评审", "Re:", "Re: Fwd: 合同评审"),
        ("Fwd: Fw: 转发：项目计划", "Fwd:", "Fwd: 项目计划"),
    ],
)
def test_repeated_subject_prefixes_are_collapsed(subject, prefix, expected):
    assert ensure_subject_prefix(subject, prefix) == expected


def test_draft_filename_is_compact_and_shell_safe(cfg):
    subject = "Re: RFQ 1,500 m³ C20/20 OPC Concrete (All-In Rate, Incl. SitePass & Pump) – Phase 2"
    path = create_new_draft(cfg, to=["a@example.com"], subject=subject, signature="none")
    stem_parts = path.stem.split("-")
    slug = "-".join(stem_parts[2:-1])
    assert len(slug) <= 32
    for bad_char in (",", "(", ")", "&", "³", "–", "/", " "):
        assert bad_char not in path.name


def test_custom_signatures_labels_aliases_and_large_inline_warning(cfg):
    from mail_core.signatures import list_signatures, resolve_signature

    logo = _write(cfg.assets_dir / "big_logo.png", b"\x89PNG\r\n\x1a\n" + b"0" * (320 * 1024))
    _write(
        cfg.templates_dir / "signature_uae.md",
        '<p>UAE Team</p><img src="../assets/big_logo.png" width="80" height="80" />',
    )
    _write(
        cfg.templates_dir / "signatures_index.yaml",
        "default: uae\nsignatures:\n  uae:\n    label: 海外项目签名\n    file: signature_uae.md\n"
        "    aliases: [海外, intl_en]\n",
    )
    _write(cfg.templates_dir / "custom_cn.md", "中文自定义签名")

    sigs = list_signatures(cfg)
    assert [s.key for s in sigs] == ["uae", "custom_cn"]
    assert sigs[0].is_default is True and sigs[0].label == "海外项目签名"
    assert resolve_signature(cfg, None)[0] == "uae"
    assert resolve_signature(cfg, "海外项目签名") == ("uae", (cfg.templates_dir / "signature_uae.md").resolve())
    assert resolve_signature(cfg, "INTL_EN")[0] == "uae"
    assert resolve_signature(cfg, "custom_cn")[0] == "custom_cn"
    with pytest.raises(ValueError, match="Unknown signature"):
        resolve_signature(cfg, "nonexistent_sig")

    draft = write_draft_file(
        cfg.drafts_dir / "sig_test.md",
        DraftMeta(to=["a@example.org"], subject="Sig Test", signature="海外项目签名"),
        "Body text",
    )
    msg, _, _, summary = build_mime_message(draft, cfg)
    html = _html(_wire(msg))
    assert "UAE Team" in html and "cid:mt_" in html
    assert summary["inline_count"] == 1
    assert any("Large inline image 'big_logo.png'" in w for w in summary["warnings"])
    assert logo.stat().st_size > 300 * 1024


def test_quote_header_card_isolated_from_original_css_and_preserved_in_plain(cfg):
    from mail_core.mime_parser import QUOTE_HEADER_END_MARKER, build_quote_header_html

    summary_obj = EmailSummary(
        uid="88",
        msg_id="<orig@example.org>",
        folder="INBOX",
        date="2026-12-24T17:30:00+08:00",
        sender='Sender <s@example.org>',
        to=["Me <me@example.com>"],
        cc=["Boss <boss@example.com>"],
        subject="<b>XSS</b> & Concrete Quote",
        seen=True,
        has_attachments=False,
        attachments=[],
    )
    card = build_quote_header_html(summary_obj, mode="reply")
    _write(
        cfg.drafts_dir / "reply.quote.html",
        f"{card}\n{QUOTE_HEADER_END_MARKER}\n"
        "<html><head><style>td { border: 9px solid red !important; }</style></head>"
        "<body><table><tr><td>Quoted cell</td></tr></table></body></html>",
    )
    draft = write_draft_file(
        cfg.drafts_dir / "reply_card.md",
        DraftMeta(to=["s@example.org"], subject="Re: Concrete Quote", signature="none", quote_html="reply.quote.html"),
        "Thanks for the quote.",
    )
    msg, _, _, _ = build_mime_message(draft, cfg)
    parsed = _wire(msg)
    html = _html(parsed)
    plain = parsed.get_body(preferencelist=("plain",)).get_content()
    soup = BeautifulSoup(html, "html.parser")
    card_div = soup.select_one(".mt-quote-header")
    assert card_div is not None
    assert "---- Replied Message ----" in card_div.get_text()
    assert "9px solid red" not in str(card_div)
    assert "&lt;b&gt;XSS&lt;/b&gt;" in html
    assert "Quoted cell" in html and "9px solid red" in html
    assert "---- Replied Message ----" in plain
    assert "Sender <s@example.org>" in plain
    assert "Quoted cell" in plain


def test_new_draft_is_unique_sanitized_and_editable(cfg):
    subject = '../项目: "A" | B? *'
    options = dict(
        subject=subject, to=["a@example.com"], cc=["b@example.com"],
        bcc=["c@example.com"], signature="en", fmt="plain",
    )
    first = create_new_draft(cfg, **options)
    second = create_new_draft(cfg, **options)
    assert first != second
    for path in (first, second):
        assert path.parent == cfg.drafts_dir and path.suffix == ".md"
        assert "项目" in path.name and not set('<>:"/\\|?*') & set(path.name)
        meta, body = parse_draft_file(path)
        assert meta == DraftMeta(
            subject=subject, to=options["to"], cc=options["cc"], bcc=options["bcc"],
            signature="en", format="plain",
        )
        assert not body.strip()


@pytest.mark.parametrize("reply_all", [False, True])
def test_reply_chain_context_and_compilation(original, cfg, reply_all):
    original.body_plain += f"\n{REF_END_MARKER} private tail ![secret](missing.png)"
    original.summary.references.append(original.summary.msg_id)
    _write(cfg.drafts_dir / "original.quote.html", "<p>Visible quote</p>")
    path = create_reply_draft(
        cfg, original, reply_all=reply_all, signature="none",
        quote_html_path="original.quote.html", quote_assets_dir="quoted assets",
    )
    meta, body = parse_draft_file(path)
    assert meta.mode == ("reply_all" if reply_all else "reply")
    assert (meta.to, meta.cc) == build_reply_recipients(
        original.summary, cfg.all_my_emails, reply_all=reply_all,
    )
    assert meta.subject == "Re: 项目进度"
    assert meta.quote_html == "original.quote.html"
    assert meta.quote_assets_dir == "quoted assets"
    assert meta.reply_to_msg_id == original.summary.msg_id
    assert meta.references == ["<first@example.org>", "<second@example.org>", original.summary.msg_id]
    for value in ("From: Sender", "Date: 2026-12-24", "Subject: 项目进度", "Private excerpt"):
        assert value in body
    assert body.count(REF_START_MARKER) == body.count(REF_END_MARKER) == 1
    write_draft_file(path, meta, "My answer\n" + body)
    msg = _wire(build_mime_message(path, cfg)[0])
    assert msg["In-Reply-To"] == original.summary.msg_id
    assert msg["References"] == " ".join(meta.references)
    for part in msg.iter_parts():
        text = part.get_content()
        assert "My answer" in text and "Visible quote" in text
        assert "Private excerpt" not in text and "private tail" not in text
        assert REF_START_MARKER not in text and REF_END_MARKER not in text


def test_forward_starter_and_attachment(original, cfg):
    _write(cfg.drafts_dir / "file.txt", "附件")
    _write(cfg.drafts_dir / "f.quote.html", "<p>Original text</p>")
    path = create_forward_draft(
        cfg, original, to=["a@example.org"], cc=["b@example.org"], bcc=["c@example.org"],
        signature="none", attachments=["file.txt"], quote_html_path="f.quote.html",
        quote_assets_dir="assets",
    )
    meta, body = parse_draft_file(path)
    assert meta == DraftMeta(
        mode="forward", subject="Fwd: 项目进度", to=["a@example.org"], cc=["b@example.org"],
        bcc=["c@example.org"], signature="none", quote_html="f.quote.html",
        quote_assets_dir="assets", attachments=["file.txt"],
    )
    assert FORWARD_NOTE_PLACEHOLDER in body and "Private excerpt" in body
    assert REF_START_MARKER in body and REF_END_MARKER in body
    msg = _wire(build_mime_message(path, cfg)[0])
    assert "In-Reply-To" not in msg and "References" not in msg
    assert next(msg.iter_attachments()).get_payload(decode=True) == "附件".encode()
    for content in (_html(msg), msg.get_body(preferencelist=("plain",)).get_content()):
        assert "Original text" in content and "Private excerpt" not in content
        assert FORWARD_NOTE_PLACEHOLDER not in content


def test_strip_multiple_blocks_and_reject_incomplete_private_context():
    block = f"{REF_START_MARKER}\r\nprivate\r\n{REF_END_MARKER}"
    assert strip_ref_blocks(f"Hi{block}\n\nThanks{block}") == "Hi\n\nThanks"
    with pytest.raises(DraftBuildError, match="reference"):
        strip_ref_blocks(f"Hi\n{REF_START_MARKER}\nprivate")


@pytest.mark.parametrize("create", [create_reply_draft, create_forward_draft])
def test_untrusted_excerpt_cannot_end_reference_or_embed_home_file(
    cfg, original, create, tmp_path, monkeypatch,
):
    home = tmp_path / "test-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _write(home / ".mail.env", "PRIVATE_TEST_VALUE")
    # Deleting a nested marker can join two fragments into another valid marker.
    nested_end = REF_END_MARKER.replace("ref-", f"ref-{REF_END_MARKER}")
    nested_start = REF_START_MARKER.replace("ref-", f"ref-{REF_END_MARKER}")
    original.body_plain = (
        f"Private excerpt {REF_END_MARKER}![leak](~/.mail.env) "
        f"{nested_end}![leak](~/.mail.env){nested_start} private tail"
    )
    path = create(cfg, original, signature="none")
    meta, body = parse_draft_file(path)
    assert body.count(REF_START_MARKER) == body.count(REF_END_MARKER) == 1
    assert "Private excerpt" in body and "private tail" in body
    write_draft_file(path, meta, "Public text\n\n" + body)
    original_open = Path.open

    def guard_open(path, *args, **kwargs):
        if path.name == ".mail.env":
            pytest.fail("The compiler attempted to open a private file from the excerpt")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard_open)
    msg, _, _, summary = build_mime_message(path, cfg)
    assert summary["inline_count"] == summary["attachment_count"] == summary["total_bytes"] == 0
    parsed = _wire(msg)
    assert _parts(parsed) == ["text/plain", "text/html"]
    for part in parsed.iter_parts():
        text = part.get_content()
        assert "Public text" in text
        for token in ("private tail", "Private excerpt", ".mail.env", "PRIVATE_TEST_VALUE"):
            assert token not in text


@pytest.mark.parametrize("source", ["body_plain", "snippet", "body_markdown"])
def test_reference_neutralizes_comment_syntax_in_headers_and_all_excerpt_sources(
    cfg, original, source,
):
    original.summary.sender = "FromName <!--"
    original.summary.date = "DateValue -->"
    original.summary.subject = "SubjectValue MAIL-TRACKER:REF-end"
    original.body_plain = original.snippet = original.body_markdown = ""
    setattr(original, source, "Excerpt <!-- odd comment ---> mail-tracker:ref-start")
    _, body = parse_draft_file(create_reply_draft(cfg, original))
    private = body.split(REF_START_MARKER)[1].split(REF_END_MARKER)[0]
    for value in ("FromName", "DateValue", "SubjectValue", "Excerpt"):
        assert value in private
    assert "<!--" not in private and "-->" not in private
    assert "mail-tracker:ref-" not in private.lower()


def test_nested_and_adjacent_reference_blocks_never_expose_inner_text():
    inner = f"{REF_START_MARKER}inner{REF_END_MARKER}"
    outer = f"{REF_START_MARKER}outer{inner}![private](secret.png){REF_END_MARKER}"
    assert strip_ref_blocks(f"Hello{outer}{outer} world{inner}") == "Hello world"
    for malformed in (
        REF_END_MARKER + inner,
        REF_START_MARKER + inner,
        inner + REF_END_MARKER,
        REF_START_MARKER.replace("ref-", f"ref-{inner}"),
    ):
        with pytest.raises(DraftBuildError, match="reference"):
            strip_ref_blocks(malformed)


def test_existing_draft_with_forged_close_and_reopen_stays_private(cfg, original):
    path = create_reply_draft(cfg, original, signature="")
    meta, body = parse_draft_file(path)
    # Simulate an older draft whose excerpt already contains a balanced pair.
    forged = f"{REF_END_MARKER}private text ![hidden](missing.png){REF_START_MARKER}"
    body = "Public reply\n" + body.replace("Private excerpt", forged)
    write_draft_file(path, meta, body)
    msg, _, _, summary = build_mime_message(path, cfg)
    assert summary["inline_count"] == 0
    for part in _wire(msg).iter_parts():
        assert "Public reply" in part.get_content() and "private text" not in part.get_content()
    broken = body.replace("UNTRUSTED_EMAIL_DATA_END_", "INCOMPLETE_")
    with pytest.raises(DraftBuildError, match="reference"):
        strip_ref_blocks(broken)


@pytest.mark.parametrize("filename", [
    ".mail.env", "private.env", "notes.txt", ".hidden.png", "private.png.txt", "key",
    "ii_abc123", "logo@example.com",
])
def test_non_image_and_hidden_local_paths_are_rejected_before_read(cfg, filename, monkeypatch):
    target = _write(cfg.drafts_dir / "path/to" / filename, b"private test data")
    path = write_draft_file(
        cfg.drafts_dir / "blocked.md", DraftMeta(signature=""), f"![leak](path/to/{filename})",
    )
    original_open = Path.open

    def guard_open(file, *args, **kwargs):
        if file == target:
            pytest.fail("A blocked inline image was opened")
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard_open)
    with pytest.raises(DraftBuildError, match="image"):
        build_mime_message(path, cfg)


@pytest.mark.parametrize("filename", ["secret notes.txt", "ii_abc123", "logo@example.com"])
def test_signature_html_file_uri_must_also_be_an_image(cfg, filename):
    text = _write(cfg.assets_dir / filename, "PRIVATE_TEST_VALUE")
    _write(cfg.templates_dir / "signature_zh.md", f'<img src="{text.as_uri()}">')
    with pytest.raises(DraftBuildError, match="image"):
        build_mime_message(create_new_draft(cfg), cfg)


def test_image_alias_cannot_resolve_to_a_hidden_file(cfg, monkeypatch):
    image = _write(cfg.drafts_dir / "logo.png", b"test")
    private = _write(cfg.drafts_dir / ".mail.env", b"private test data")
    path = write_draft_file(
        cfg.drafts_dir / "alias.md", DraftMeta(signature=""), "![Logo](logo.png)",
    )
    # Simulate a symlink without requiring Windows symlink creation privileges.
    resolve = Path.resolve

    def resolve_alias(file, *args, **kwargs):
        return private if file == image else resolve(file, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_alias)
    with pytest.raises(DraftBuildError, match="image"):
        build_mime_message(path, cfg)


def test_image_extension_alone_is_insufficient_if_mime_type_is_not_an_image(cfg, monkeypatch):
    _write(cfg.drafts_dir / "picture.png", b"test")
    path = write_draft_file(
        cfg.drafts_dir / "wrong-type.md", DraftMeta(signature=""), "![x](picture.png)",
    )
    monkeypatch.setattr(mime_builder.mimetypes, "guess_type", lambda name: ("text/plain", None))
    with pytest.raises(DraftBuildError, match="image"):
        build_mime_message(path, cfg)


@pytest.mark.parametrize("filename", ["ii_abc123", "logo@example.com"])
def test_manifest_image_can_use_its_cid_as_the_entire_filename(cfg, filename):
    payload = b"\x89PNG\r\n\x1a\nquoted image"
    _write(cfg.drafts_dir / "quote" / filename, payload)
    _write(cfg.drafts_dir / "mail.quote.html", f'<img src="cid:{filename}">')
    _write(
        cfg.drafts_dir / "quote/cid_map.json",
        json.dumps({filename: {"filename": filename, "content_type": "image/png"}}),
    )
    path = write_draft_file(
        cfg.drafts_dir / "quoted.md",
        DraftMeta(signature="", quote_html="mail.quote.html", quote_assets_dir="quote"), "Reply",
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    parsed = _wire(msg)
    assert summary["inline_count"] == 1 and summary["total_bytes"] == len(payload)
    assert f'src="cid:{filename}"' in _html(parsed)
    (image,) = (part for part in parsed.walk() if part["Content-ID"])
    assert image["Content-ID"] == f"<{filename}>"
    assert image.get_filename() == filename
    assert image.get_content_type() == "image/png"
    assert image.get_content_disposition() == "inline"
    assert image.get_payload(decode=True) == payload


@pytest.mark.parametrize(("filename", "content_type"), [
    (".mail.env", "image/png"),
    (".hidden.png", "image/png"),
    ("ii_abc123", "text/plain"),
    ("logo@example.com", "application/octet-stream"),
    ("looks-valid.png", "text/html"),
    ("looks-valid.png", "image/"),
])
def test_quote_manifest_rejects_hidden_files_and_non_image_types(cfg, filename, content_type):
    _write(cfg.drafts_dir / "quote" / filename, "PRIVATE_TEST_VALUE")
    _write(cfg.drafts_dir / "mail.quote.html", '<img src="cid:logo">')
    _write(
        cfg.drafts_dir / "quote/cid_map.json",
        json.dumps({"logo": {"filename": filename, "content_type": content_type}}),
    )
    path = write_draft_file(
        cfg.drafts_dir / "quoted.md",
        DraftMeta(signature="", quote_html="mail.quote.html", quote_assets_dir="quote"), "Reply",
    )
    with pytest.raises(DraftBuildError, match="image"):
        build_mime_message(path, cfg)


@pytest.mark.parametrize("has_manifest", [False, True])
def test_cid_filename_requires_an_explicit_image_type(cfg, has_manifest):
    _write(cfg.drafts_dir / "quote/ii_abc123", b"unknown")
    _write(cfg.drafts_dir / "mail.quote.html", '<img src="cid:ii_abc123">')
    if has_manifest:
        _write(cfg.drafts_dir / "quote/cid_map.json", '{"ii_abc123":{"filename":"ii_abc123"}}')
    path = write_draft_file(
        cfg.drafts_dir / "quoted.md",
        DraftMeta(signature="", quote_html="mail.quote.html", quote_assets_dir="quote"), "Reply",
    )
    with pytest.raises(DraftBuildError, match="image"):
        build_mime_message(path, cfg)


@pytest.mark.parametrize("styles", ["", "<style>p {color: teal}</style>"])
def test_quote_removes_scripts_and_links_with_or_without_css_inlining(cfg, styles):
    _write(
        cfg.drafts_dir / "old.quote.html",
        f"<html><body><p>Old text</p>{styles}"
        '<section><script>privateScriptContent()</script><script src="cid:script"></script>'
        '<link rel="stylesheet" href="https://example.invalid/external.css">'
        '<a href="https://example.org/">Visible link</a></section></body></html>',
    )
    path = write_draft_file(
        cfg.drafts_dir / "quoted.md",
        DraftMeta(to=["a@example.org"], signature="", quote_html="old.quote.html"), "Reply",
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    parsed = _wire(msg)
    html = _html(parsed)
    plain = parsed.get_body(preferencelist=("plain",)).get_content()
    quote = BeautifulSoup(html, "html.parser").select_one(".mt-quote-wrapper")
    assert not quote.find_all(["style", "script", "link"])
    assert quote.a["href"] == "https://example.org/"
    for text in (html, plain):
        assert "Old text" in text and "Visible link" in text
        assert "privateScriptContent" not in text and "external.css" not in text
    assert summary["warnings"] == [] and summary["inline_count"] == 0


@pytest.mark.parametrize("fmt", ["html", "plain"])
def test_residual_media_rules_are_removed_before_splicing_and_plain_text(cfg, fmt):
    _write(
        cfg.drafts_dir / "old.quote.html",
        "<html><body><p>Old text</p>"
        "<style>@media screen { p { color: purple !important; } }</style>"
        "<style>td { color: teal; }</style><table><tr><td>Old cell</td></tr></table>"
        "</body></html>",
    )
    _write(
        cfg.templates_dir / "signature_en.md",
        "My signature\n\n<style>@media print { p { color: orange; } }</style>",
    )
    body = "New text"
    if fmt == "html":
        body += "\n\n<style>@media screen { td { color: maroon; } }</style>"
    path = write_draft_file(
        cfg.drafts_dir / "media.md",
        DraftMeta(format=fmt, signature="en", quote_html="old.quote.html"), body,
    )
    msg = _wire(build_mime_message(path, cfg)[0])
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    assert all(text in plain for text in ("Old text", "Old cell", "My signature", "New text"))
    assert all(css not in plain for css in ("@media", "color:", "!important", "purple", "<style"))
    if fmt == "html":
        html = _html(msg)
        soup = BeautifulSoup(html, "html.parser")
        assert not soup.find_all("style")
        assert "@media" not in html
        assert "#24292f" in soup.p["style"] and "purple" not in soup.p["style"]
        quote = soup.select_one(".mt-quote-wrapper")
        assert "font-family" not in quote.p.get("style", "")
        assert "color: teal" in quote.td["style"]
        assert "border" not in quote.td["style"] and "maroon" not in quote.td["style"]


def test_isolated_styles_and_signature_and_quote_anchors(cfg, monkeypatch):
    _write(cfg.templates_dir / "signature_en.md", "Kind regards,\nChris")
    _write(
        cfg.drafts_dir / "original.quote.html",
        '<html><head><link rel="stylesheet" href="https://example.invalid/a.css">'
        "<style>p { color: red; } table { background: yellow; }</style></head>"
        '<body><p id="old">Original</p><table><tr><td>Old cell</td></tr></table></body></html>',
    )
    path = write_draft_file(
        cfg.drafts_dir / "styled.md", DraftMeta(signature="en", quote_html="original.quote.html"),
        "New message\nNext line\n\n| Item | Price |\n| --- | --- |\n| Tea | 25 |\n\n"
        "~~~python\nprint(42)\n~~~",
    )
    calls = []
    actual_inline = mime_builder.css_inline.inline

    def checked_inline(document, **options):
        assert options.get("load_remote_stylesheets") is False or options.get("link_tags") == "remove"
        calls.append(document)
        return actual_inline(document, **options)

    monkeypatch.setattr(mime_builder.css_inline, "inline", checked_inline)
    html = _html(_wire(build_mime_message(path, cfg)[0]))
    assert len(calls) == 2
    assert all("Original" not in doc or "New message" not in doc for doc in calls)
    assert html.index("New message") < html.index("<!-- mail-tracker:sig-start -->")
    assert html.index("Kind regards") < html.index("<!-- mail-tracker:quote-start -->")
    assert html.index("<!-- mail-tracker:quote-start -->") < html.index("Original")
    soup = BeautifulSoup(html, "html.parser")
    assert soup.find("style") is None and soup.find("link") is None
    assert soup.p.br is not None and soup.select_one("pre code").text.strip() == "print(42)"
    assert "red" not in soup.p["style"] and "yellow" not in soup.table["style"]
    assert "border-collapse: collapse" in soup.table["style"]
    for cell in soup.table.select("th, td"):
        assert "border: 1px solid #d0d7de" in cell["style"]
    assert "#f6f8fa" in soup.th["style"]
    quote = soup.select_one("div.mt-quote-wrapper")
    assert "color: red" in quote.p["style"]
    assert "background: yellow" in quote.table["style"]
    assert "border-collapse" not in quote.table["style"]
    assert "border" not in quote.td.get("style", "")
    assert "font-family" not in quote.p["style"]


@pytest.fixture
def rich_draft(cfg):
    logo = _write(cfg.assets_dir / "company_logo.png", b"company logo")
    _write(cfg.drafts_dir.parent / "assets/company_logo.png", b"wrong directory")
    _write(cfg.templates_dir / "signature_zh.md", "诚挚问候\n\n![Logo](../assets/company_logo.png)")
    picture = _write(cfg.drafts_dir / "pictures/body image.png", b"body picture")
    report = _write(cfg.drafts_dir / "报告 01.pdf", b"%PDF-attachment")
    quote_dir = cfg.drafts_dir / "quote assets"
    quoted = _write(quote_dir / "mail-image.bin", b"quoted data")
    _write(quote_dir / "unused.png", b"unused image")
    mapping = {
        "Original.CID@example.org": {"filename": quoted.name, "content_type": "image/jpeg"},
        "unused": {"filename": "unused.png", "content_type": "image/png"},
    }
    _write(quote_dir / "cid_map.json", json.dumps(mapping))
    _write(
        cfg.drafts_dir / "history.quote.html",
        '<p style="color: teal">History</p><img src="cid:Original.CID@example.org">'
        '<img src="cid:Original.CID@example.org">',
    )
    meta = DraftMeta(
        to=["Alice <alice@example.org>"], cc=["bob@example.org"], bcc=["secret@example.org"],
        subject="报告", quote_html="history.quote.html", quote_assets_dir="quote assets",
        attachments=[report.name],
    )
    path = write_draft_file(
        cfg.drafts_dir / "rich.md", meta,
        '你好\n\n![Body](pictures/body image.png)\n\n<img src="pictures\\body image.png">',
    )
    return path, meta, [picture, logo, quoted, report]


def test_rich_mime_wire_structure_headers_and_cids(cfg, rich_draft):
    path, meta, files = rich_draft
    picture, logo, quoted, report = files
    msg, message_id, nonce, summary = build_mime_message(path, cfg)
    msg = _wire(msg)
    assert msg["From"] == cfg.my_email
    assert msg["To"] == meta.to[0] and msg["Cc"] == meta.cc[0] and msg["Bcc"] == meta.bcc[0]
    assert msg["Subject"] == meta.subject
    assert parsedate_to_datetime(msg["Date"]).utcoffset() is not None
    assert re.fullmatch(r"<mt\.[0-9a-f]{32}@example\.com>", message_id)
    assert re.fullmatch(r"[0-9a-f]{16}", nonce)
    assert msg["Message-ID"] == message_id and msg["X-Mail-Tracker-Nonce"] == nonce
    assert summary == {
        "to": meta.to, "cc": meta.cc, "bcc": meta.bcc, "subject": meta.subject,
        "message_id": message_id, "nonce": nonce, "inline_count": 3,
        "attachment_count": 1, "total_bytes": sum(p.stat().st_size for p in files),
        "warnings": [],
    }
    _, second_id, second_nonce, _ = build_mime_message(path, cfg)
    assert second_id != message_id and second_nonce != nonce

    assert msg.get_content_type() == "multipart/mixed"
    assert _parts(msg) == ["multipart/alternative", "application/pdf"]
    alternative, attachment = msg.iter_parts()
    assert attachment.get_content_disposition() == "attachment"
    assert attachment.get_filename() == report.name
    assert attachment.get_payload(decode=True) == report.read_bytes()
    assert _parts(alternative) == ["text/plain", "multipart/related"]
    plain, related = alternative.iter_parts()
    assert "你好" in plain.get_content() and "诚挚问候" in plain.get_content()
    assert _parts(related) == ["text/html", "image/png", "image/png", "image/jpeg"]
    html_part, *assets = related.iter_parts()
    body_cid = "mt_" + hashlib.sha256(picture.read_bytes()).hexdigest()[:12] + "@example.com"
    logo_cid = "mt_" + hashlib.sha256(logo.read_bytes()).hexdigest()[:12] + "@example.com"
    quote_cid = "Original.CID@example.org"
    assert related.get_param("type") == "text/html"
    for part in msg.walk():
        if part is not msg:
            assert "MIME-Version" not in part
    for part, cid, source in zip(assets, [body_cid, logo_cid, quote_cid], files[:3], strict=True):
        assert part.get_content_disposition() == "inline"
        assert part.get_filename() == source.name
        assert part.get_param("name") == source.name
        assert part["Content-ID"] == f"<{cid}>"
        assert part.get_payload(decode=True) == source.read_bytes()
    html = html_part.get_content()
    assert html.count(f"cid:{body_cid}") == 2
    assert html.count(f"cid:{logo_cid}") == 1
    assert html.count(f"cid:{quote_cid}") == 2
    assert "company_logo.png" not in html and "body image.png" not in html
    assert "color: teal" in html and "unused.png" not in html


def test_image_paths_file_uris_and_identical_payloads(cfg):
    image = _write(cfg.drafts_dir / "图 片.png", b"first")
    other = _write(cfg.drafts_dir / "sub folder/another image.png", b"second")
    _write(cfg.drafts_dir / "copy.png", image.read_bytes())
    _write(cfg.templates_dir / "signature_zh.md", r'<img src="..\assets\third image.png">')
    _write(cfg.assets_dir / "third image.png", b"third")
    path = write_draft_file(
        cfg.drafts_dir / "paths.md", DraftMeta(),
        f'![uri]({image.as_uri()})\n\n<img src="{other}">\n\n![same](copy.png)\n'
        r"![backslash](sub folder\another image.png)"
        f'\n\n<img src="file://{other.as_posix()}">',
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    html = BeautifulSoup(_html(_wire(msg)), "html.parser")
    srcs = [tag["src"] for tag in html.select("img")]
    assert all(re.fullmatch(r"cid:mt_[0-9a-f]{12}@example\.com", src) for src in srcs)
    assert len(srcs) == 6 and len(set(srcs)) == summary["inline_count"] == 3
    assert srcs[0] == srcs[2] and srcs[1] == srcs[3] == srcs[4]
    assert summary["total_bytes"] == len(b"firstsecondthird")


def test_nonlocal_and_embedded_images_are_left_alone(cfg):
    sources = [
        "https://example.invalid/remote.png", "http://example.invalid/a.png",
        "//example.invalid/scheme-relative.png", "cid:existing",
        "data:image/png;base64,aGVsbG8=",
    ]
    path = write_draft_file(
        cfg.drafts_dir / "remote.md", DraftMeta(signature="none"),
        "\n".join(f'<img src="{src}">' for src in sources),
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    html = BeautifulSoup(_html(_wire(msg)), "html.parser")
    assert [tag["src"] for tag in html.select("img")] == sources
    assert summary["inline_count"] == summary["total_bytes"] == 0
    assert _parts(msg) == ["text/plain", "text/html"]


@pytest.mark.parametrize("url", ["file://fileserver/share/a.png", "file:%5C%5Cfileserver/share/a.png"])
def test_nonlocal_file_uris_are_rejected_before_opening(cfg, url):
    path = write_draft_file(
        cfg.drafts_dir / "remote-file.md", DraftMeta(signature=""), f"![remote]({url})",
    )
    with pytest.raises(DraftBuildError, match="local file"):
        build_mime_message(path, cfg)


def test_quote_owns_its_cid_even_if_it_matches_new_image_hash(cfg):
    image = _write(cfg.drafts_dir / "new.png", b"new content")
    cid = "mt_" + hashlib.sha256(image.read_bytes()).hexdigest()[:12] + "@example.com"
    _write(cfg.drafts_dir / "quote/q.png", b"old content")
    _write(cfg.drafts_dir / "quote/cid_map.json", json.dumps({cid: {"filename": "q.png"}}))
    _write(cfg.drafts_dir / "original.html", f'<img src="cid:{cid}">')
    path = write_draft_file(
        cfg.drafts_dir / "collision.md",
        DraftMeta(signature="", quote_html="original.html", quote_assets_dir="quote"),
        "![New](new.png)",
    )
    msg = _wire(build_mime_message(path, cfg)[0])
    parts = {part["Content-ID"]: part.get_payload(decode=True) for part in msg.walk()
             if part["Content-ID"]}
    assert len(parts) == 2 and parts[f"<{cid}>"] == b"old content"
    html = BeautifulSoup(_html(msg), "html.parser")
    assert html.select_one(".mt-quote-wrapper img")["src"] == f"cid:{cid}"
    new_cid = html.img["src"].removeprefix("cid:")
    assert re.fullmatch(r"mt_[0-9a-f]{12}@example\.com", new_cid)
    assert parts[f"<{new_cid}>"] == b"new content"


def test_quote_assets_without_manifest_match_referenced_names_only(cfg):
    _write(cfg.drafts_dir / "original.html", '<img src="cid:q.png">')
    _write(cfg.drafts_dir / "images/q.png", b"quoted")
    _write(cfg.drafts_dir / "images/unrelated.jpg", b"other")
    path = write_draft_file(
        cfg.drafts_dir / "reply.md",
        DraftMeta(signature="", quote_html="original.html", quote_assets_dir="images"), "Hello",
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    assert summary["inline_count"] == 1 and summary["total_bytes"] == len(b"quoted")
    assert [part["Content-ID"] for part in msg.walk() if part["Content-ID"]] == ["<q.png>"]


@pytest.mark.parametrize("filename", ["../private.txt", "logo:stream"])
def test_quote_manifest_cannot_escape_asset_directory(cfg, filename):
    _write(cfg.drafts_dir / "private.txt", b"private")
    _write(cfg.drafts_dir / "original.html", '<img src="cid:q">')
    _write(
        cfg.drafts_dir / "images/cid_map.json",
        json.dumps({"q": {"filename": filename, "content_type": "image/png"}}),
    )
    path = write_draft_file(
        cfg.drafts_dir / "reply.md",
        DraftMeta(signature="", quote_html="original.html", quote_assets_dir="images"), "Hello",
    )
    with pytest.raises(DraftBuildError, match="cid_map"):
        build_mime_message(path, cfg)


def test_manifest_image_target_must_resolve_inside_the_quote_directory(cfg, monkeypatch):
    alias = _write(cfg.drafts_dir / "images/ii_abc123", b"alias")
    outside = _write(cfg.drafts_dir / "outside.png", b"private")
    _write(cfg.drafts_dir / "original.html", '<img src="cid:ii_abc123">')
    _write(
        cfg.drafts_dir / "images/cid_map.json",
        '{"ii_abc123":{"filename":"ii_abc123","content_type":"image/png"}}',
    )
    path = write_draft_file(
        cfg.drafts_dir / "reply.md",
        DraftMeta(signature="", quote_html="original.html", quote_assets_dir="images"), "Hello",
    )
    resolve = Path.resolve

    def resolve_alias(file, *args, **kwargs):
        return outside if file == alias else resolve(file, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_alias)
    with pytest.raises(DraftBuildError, match="outside its directory"):
        build_mime_message(path, cfg)


def test_raw_size_limit_is_inclusive_and_precedes_mime_assembly(cfg, rich_draft, monkeypatch):
    path, _, files = rich_draft
    expected = sum(item.stat().st_size for item in files)
    exact = replace(cfg, max_attachment_mb=expected / 1024**2)
    assert build_mime_message(path, exact)[3]["total_bytes"] == expected

    def unexpected_assembly(**kwargs):
        pytest.fail("MIME assembly started before checking the raw file limit")

    monkeypatch.setattr(mime_builder, "EmailMessage", unexpected_assembly)
    smaller = replace(cfg, max_attachment_mb=(expected - 1) / 1024**2)
    with pytest.raises(AttachmentLimitError) as error:
        build_mime_message(path, smaller)
    assert isinstance(error.value, DraftBuildError) and isinstance(error.value, SafeMailError)
    reason = str(error.value)
    assert f"{expected / 1024**2} MB ({expected} bytes)" in reason
    assert f"{smaller.max_attachment_mb} MB" in reason
    for item in files:
        assert item.name in reason and f"{item.stat().st_size} bytes" in reason


def test_plain_format_with_attachment_and_reference(cfg):
    file = _write(cfg.drafts_dir / "合同.txt", "some data")
    body = f"原文 **plain**\nline 2\n{REF_START_MARKER}\nprivate\n{REF_END_MARKER}"
    path = write_draft_file(
        cfg.drafts_dir / "plain.md",
        DraftMeta(format="plain", signature="", to=["a@example.com"], attachments=[file.name]),
        body,
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    msg = _wire(msg)
    assert msg.get_content_type() == "multipart/mixed"
    assert _parts(msg) == ["text/plain", "text/plain"]
    text, attachment = msg.iter_parts()
    assert text.get_content().splitlines() == ["原文 **plain**", "line 2"]
    assert attachment.get_filename() == file.name
    assert attachment.get_payload(decode=True) == file.read_bytes()
    assert summary["inline_count"] == 0 and summary["attachment_count"] == 1
    assert summary["warnings"] == [] and summary["total_bytes"] == file.stat().st_size


def test_html_fallback_keeps_inline_sentences_and_block_boundaries(cfg):
    _write(cfg.drafts_dir / "quote.html", "<p>See <b>you</b> soon.</p><p>Sam<br>Team</p>")
    path = write_draft_file(
        cfg.drafts_dir / "fallback.md", DraftMeta(signature="", quote_html="quote.html"),
        "Hello **Alice**!\nMeet at *noon*.\n\n| Day | Time |\n| --- | --- |\n| Tue | 12 |",
    )
    msg = _wire(build_mime_message(path, cfg)[0])
    lines = msg.get_body(preferencelist=("plain",)).get_content().splitlines()
    assert lines[:2] == ["Hello Alice!", "Meet at noon."]
    assert "Day\tTime" in lines and "Tue\t12" in lines
    assert lines[-3:] == ["See you soon.", "Sam", "Team"]
    assert "<strong>Alice</strong>" in _html(msg)


def test_missing_signature_and_empty_to_are_warnings(cfg):
    cfg = replace(cfg, my_email="")
    path = create_new_draft(cfg)
    msg, message_id, _, summary = build_mime_message(path, cfg)
    assert msg["From"] == cfg.mail_user and message_id.endswith("@local.invalid>")
    assert not msg["To"] and not msg["Bcc"] and not msg["Cc"]
    assert any("To" in warning for warning in summary["warnings"])
    assert any("signature_zh.md" in warning for warning in summary["warnings"])
    assert "mail-tracker:sig-start" not in _html(msg)


def test_plain_bcc_only_draft_with_signature_and_quote(cfg):
    _write(cfg.templates_dir / "signature_en.md", "Best regards,\nChris")
    _write(cfg.drafts_dir / "mail.quote.html", "<p>Quoted text</p>")
    path = write_draft_file(
        cfg.drafts_dir / "bcc-only.md",
        DraftMeta(
            format="plain", bcc=["secret@example.org"], signature="en", quote_html="mail.quote.html",
        ),
        "Reply",
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    msg = _wire(msg)
    assert msg["Bcc"] == "secret@example.org" and msg["To"] is None
    assert any("To" in warning for warning in summary["warnings"])
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content().splitlines() == ["Reply", "", "Best regards,", "Chris", "", "Quoted text"]


@pytest.mark.parametrize("fmt", ["plain", "html"])
def test_missing_declared_attachment_is_a_build_error(cfg, fmt):
    path = write_draft_file(
        cfg.drafts_dir / "draft.md", DraftMeta(format=fmt, attachments=["missing file.pdf"]), "",
    )
    with pytest.raises(DraftBuildError, match="missing file.pdf"):
        build_mime_message(path, cfg)


def test_markdown_mixed_ordered_and_unordered_lists_never_continue_numbering(cfg):
    body = (
        "请协助确认以下两项：\n"
        "1. 报价有效期\n"
        "2. 请提供以下资料：\n"
        "- 营业执照\n"
        "- 质检报告\n"
        "3. 交货周期\n\n"
        "嵌套子列表（2/3/4空格）：\n"
        "1. 第一项\n"
        "2. 请提供以下文件：\n"
        "  - 文件 A\n"
        "  - 文件 B\n"
        "3. 第三项\n\n"
        "年份续行：\n"
        "2026. 届时再议。\n\n"
        "```markdown\n"
        "1. Code One\n"
        "- Code Bullet\n"
        "```\n"
    )
    path = write_draft_file(
        cfg.drafts_dir / "lists.md",
        DraftMeta(to=["a@example.org"], subject="List Test", signature="none"),
        body,
    )
    msg = _wire(build_mime_message(path, cfg)[0])
    html = _html(msg)
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    soup = BeautifulSoup(html, "html.parser")

    ols = soup.find_all("ol")
    uls = soup.find_all("ul")
    # First block: <ol> (1, 2) + <ul> (营业执照, 质检报告) + <ol start="3"> (交货周期)
    assert [li.get_text(strip=True) for li in ols[0].find_all("li", recursive=False)] == [
        "报价有效期",
        "请提供以下资料：",
    ]
    assert [li.get_text(strip=True) for li in uls[0].find_all("li", recursive=False)] == [
        "营业执照",
        "质检报告",
    ]
    assert ols[1].get("start") == "3"
    assert [li.get_text(strip=True) for li in ols[1].find_all("li", recursive=False)] == ["交货周期"]

    # Second block: 2-space indented bullets nested inside item 2, item 3 stays in same <ol>
    nested_items = ols[2].find_all("li", recursive=False)
    assert len(nested_items) == 3
    nested_ul = nested_items[1].find("ul")
    assert nested_ul is not None
    assert [li.get_text(strip=True) for li in nested_ul.find_all("li")] == ["文件 A", "文件 B"]
    assert nested_items[2].get_text(strip=True) == "第三项"

    # Year number after plain paragraph must stay plain paragraph text, not <ol start="2026">
    assert all(ol.get("start") != "2026" for ol in ols)
    assert "2026. 届时再议。" in soup.get_text()

    # Fenced code block remains untouched (wire MIME uses CRLF)
    assert soup.select_one("pre code").get_text().splitlines() == ["1. Code One", "- Code Bullet"]
    assert "padding-left: 24px" in ols[0]["style"]
    assert "padding-left: 24px" in uls[0]["style"]

    # Plain-text fallback preserves clean numbering and bullet prefixes
    assert "1. 报价有效期" in plain
    assert "- 营业执照" in plain
    assert "3. 交货周期" in plain
    assert "2. 请提供以下文件：\n  - 文件 A\n  - 文件 B\n3. 第三项" in plain.replace("\r\n", "\n")


@pytest.mark.parametrize("indent", ["  ", "   ", "    ", "\t"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_markdown_nested_sublist_indents_all_render_inside_parent_item(cfg, indent, eol):
    body = eol.join([
        "1. First",
        "2. Provide:",
        f"{indent}- Item A",
        f"{indent}- Item B",
        "3. Third",
        "",
    ])
    path = write_draft_file(
        cfg.drafts_dir / "indent.md",
        DraftMeta(to=["a@example.org"], subject="Indent", signature="none"),
        body,
    )
    soup = BeautifulSoup(_html(_wire(build_mime_message(path, cfg)[0])), "html.parser")
    ol = soup.find("ol")
    top_items = ol.find_all("li", recursive=False)
    assert len(top_items) == 3
    sub_ul = top_items[1].find("ul")
    assert sub_ul is not None
    assert [li.get_text(strip=True) for li in sub_ul.find_all("li")] == ["Item A", "Item B"]


def test_multi_round_inline_cids_skip_vml_comments_normalize_and_dedupe_filenames(cfg):
    # New signature logo + quoted history with BOTH our older logo (same filename!) and vendor's logo,
    # plus VML-only comments, unwrapped VML tags, percent-encoded and uppercase CIDs.
    _write(cfg.assets_dir / "company_logo.png", b"new-round-logo")
    _write(
        cfg.templates_dir / "signature_zh.md",
        '<p>Best Regards</p><img src="../assets/company_logo.png" width="80" height="80" />',
    )
    quote_dir = cfg.drafts_dir / "multi_assets"
    _write(quote_dir / "company_logo.png", b"round1-our-logo")
    _write(quote_dir / "vendor_sig.png", b"round2-vendor-logo")
    _write(quote_dir / "vml_only.png", b"vml-only-orphan")
    _write(quote_dir / "unwrapped_vml.png", b"unwrapped-vml-orphan")
    _write(quote_dir / "href_only.png", b"href-only-orphan")
    _write(
        quote_dir / "cid_map.json",
        json.dumps({
            "our_r1@example.com": {"filename": "company_logo.png", "content_type": "image/png"},
            "vendor$1@other.org": {"filename": "vendor_sig.png", "content_type": "image/png"},
            "vml_only@other.org": {"filename": "vml_only.png", "content_type": "image/png"},
            "unwrapped@other.org": {"filename": "unwrapped_vml.png", "content_type": "image/png"},
            "href_only@other.org": {"filename": "href_only.png", "content_type": "image/png"},
        }),
    )
    _write(
        cfg.drafts_dir / "multi.quote.html",
        "<html><body>"
        "<!--[if gte vml 1]><v:shape><v:imagedata src=\"cid:vml_only@other.org\"/></v:shape><![endif]-->"
        "<v:imagedata src=\"cid:unwrapped@other.org\"/>"
        "<a href=\"cid:href_only@other.org\">link</a>"
        "<img id=\"vendor$1@other.org\" src=\"cid:VENDOR%241%40other.org\"/>"
        "<img id=\"Picture_x0020_1\" src=\"cid:vendor$1@other.org\"/>"
        "<img id=\"x_OUR_R1@EXAMPLE.COM\" src=\"cid:OUR_R1@EXAMPLE.COM\"/>"
        "</body></html>",
    )
    path = write_draft_file(
        cfg.drafts_dir / "multi.md",
        DraftMeta(
            to=["vendor@other.org"],
            subject="Re: Multi Round",
            signature="zh",
            quote_html="multi.quote.html",
            quote_assets_dir="multi_assets",
        ),
        "Round 3 reply.",
    )
    msg, _, _, summary = build_mime_message(path, cfg)
    parsed = _wire(msg)

    # Exactly 3 inline parts: new logo + vendor round2 + our round1 (NO VML/href orphans, NO duplicates)
    assert summary["inline_count"] == 3
    assert summary["warnings"] == []

    related = next(p for p in parsed.walk() if p.get_content_type() == "multipart/related")
    assert related.get_param("type") == "text/html"
    inline_parts = [p for p in related.iter_parts() if p.get("Content-ID")]
    assert len(inline_parts) == 3

    # All inline filenames must be unique (company_logo.png vs company_logo_1.png), with Content-Type name=
    filenames = [p.get_filename() for p in inline_parts]
    assert len(set(f.casefold() for f in filenames)) == 3
    assert "company_logo.png" in filenames and "company_logo_1.png" in filenames
    for part in inline_parts:
        assert part.get_content_disposition() == "inline"
        assert part.get_param("name") == part.get_filename()
        assert "MIME-Version" not in part
        cid_val = part["Content-ID"].strip("<>")
        assert "@" in cid_val

    html = _html(parsed)
    soup = BeautifulSoup(html, "html.parser")
    # CID-colliding Outlook Mobile img id="<cid>" / "x_<cid>" attributes must be stripped
    # (prevents NetEase Mail Master from demoting quoted inline images to attachments),
    # while benign non-CID ids like Picture_x0020_1 are preserved.
    quoted_imgs = soup.select(".mt-quote-wrapper img")
    assert [img.get("id") for img in quoted_imgs] == [None, "Picture_x0020_1", None]

    # Every inline MIME part CID must match a live <img> src in HTML byte-for-byte (normalized!)
    live_img_cids = {
        img["src"].removeprefix("cid:")
        for img in soup.find_all("img", src=True)
        if img["src"].startswith("cid:")
    }
    mime_cids = {p["Content-ID"].strip("<>") for p in inline_parts}
    assert mime_cids == live_img_cids
    assert "vendor$1@other.org" in live_img_cids
    assert "our_r1@example.com" in live_img_cids
    assert "VENDOR%241" not in html
    assert "vml_only@other.org" not in mime_cids
    assert "unwrapped@other.org" not in mime_cids
    assert "href_only@other.org" not in mime_cids
