import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import yaml
import requests

for k, v in {
    "JOTFORM_API_KEY": "k",
    "JOTFORM_FORM_ID": "262945305577163",
    "MAIL_FROM": "a@example.com",
}.items():
    os.environ.setdefault(k, v)

import conversion
import launcher
import main
from accessibility_report_summary import create_summary
from filenames import generated_stem
from integrations import LibAnswersClient, NocoDBClient, PermanentHttpError, request_with_retry
from mapper import STAFF_MANAGED_FIELDS, map_submitter_and_generated
from state_store import SyncState, SyncStateStore


@pytest.fixture(autouse=True)
def isolate_stage_workflow(monkeypatch):
    monkeypatch.setattr(main.StageWorkflow, "poll", lambda self, excluded_ids=(): 0)


def test_main_uses_configured_log_level(monkeypatch):
    import runpy

    monkeypatch.setenv("LOG_LEVEL", "error")

    def check_configuration(**kwargs):
        assert kwargs["level"] == "ERROR"
        raise SystemExit

    monkeypatch.setattr(main.logging, "basicConfig", check_configuration)
    with pytest.raises(SystemExit):
        runpy.run_module("main", run_name="__main__")


UPLOAD = (
    "https://www.jotform.com/uploads/user_name/262945305577163/"
    "6685038722716703962/some_document.docx"
)
EMPTY_NAME = {"first": "", "middle": "", "last": ""}


@pytest.mark.parametrize(
    "signal",
    [
        "img_no_alt", "lang_missing", "title_missing", "kbd_trap",
        "no_headings", "object_no_name", "ctrl_name", "other_signal",
    ],
)
def test_accessibility_summary_includes_finding_details(signal):
    summary = create_summary({
        "score": 72,
        "findings": [{
            "signal": signal,
            "count": 3,
            "issue": "Issue with <element>",
            "remediation": 'Add an "accessible" name',
            "paths": ["div > input"],
        }],
    })

    assert "Accessibility Report" in summary
    assert "Count: 3" in summary
    assert "Issue with &lt;element&gt;" in summary
    assert "Add an &quot;accessible&quot; name" in summary
    assert "Example locations" not in summary
    assert "div &gt; input" not in summary


def test_accessibility_summary_omits_unmeasured_and_ignored_signals():
    summary = create_summary({
        "findings": [
            {"signal": "no_bypass", "issue": "Bypass issue"},
            {"signal": "multi_h1", "issue": "Multiple heading issue"},
            {"signal": "heading_quality", "issue": "Heading quality issue"},
            {"signal": "lang_missing", "issue": "Language issue", "remediation": "Add language"},
        ],
        "not_measured": [{"criterion": "Unmeasured criterion"}],
    })

    assert "Bypass issue" not in summary
    assert "Multiple heading issue" not in summary
    assert "Heading quality issue" not in summary
    assert "bypass repeated content" not in summary
    assert "Not measured" not in summary
    assert "Unmeasured criterion" not in summary
    assert "Language issue" in summary
    assert "Count:" not in summary


def test_accessibility_summary_with_only_ignored_findings():
    summary = create_summary({"findings": [{"signal": "no_bypass"}]})

    assert "Issues found" not in summary
    assert "bypass" not in summary
    assert "No automated accessibility issues were found" not in summary


def test_accessibility_summary_preserves_zero_count():
    summary = create_summary({
        "findings": [{"signal": "other_signal", "issue": "Issue", "count": 0}],
    })

    assert "Count: 0" in summary


def test_table_header_guidance_appears_in_summary_and_plain_text():
    url = "https://accessibility.psu.edu/microsoftoffice/microsofttableheaders/"
    summary = create_summary({
        "findings": [{"signal": "table_no_th", "issue": "Missing headers", "count": 6,
                      "remediation": "Mark headers with <th>."}],
    })
    assert f'href="{url}"' in summary
    assert "Mark headers with &lt;th&gt;." in summary
    assert url in main.summary_text(summary)


def test_ticket_escapes_summary_markup_but_email_text_keeps_it_readable(monkeypatch, tmp_path):
    summary = create_summary({"findings": [{
        "signal": "table_no_th", "issue": "Elements <h1> and <th>.",
    }]})
    report = main.AccessibilityReport("report.json", 85, main.summary_text(summary), tmp_path / "report.docx", True)
    monkeypatch.setattr(main, "_nocodb_client", mock.Mock())
    ticket = main.ticket_details("99", {"Title": "<script>title</script>"}, "3", [report])
    assert "<h1>" not in ticket and "<th>" not in ticket
    assert "<script>" not in ticket and "&lt;script&gt;" in ticket
    assert "&lt;h1&gt;" in ticket and "&lt;th&gt;" in ticket
    assert "<h1>" in main.report_details([report])
    assert "https://accessibility.psu.edu/microsoftoffice/microsofttableheaders/" in ticket


def write_accessibility_audit(folder, name, score, findings):
    audit = f"{name}.json"
    summary = f"{name}_summary-report.html"
    report = f"{name}-accessibility-report.docx"
    (folder / audit).write_text(
        json.dumps({"score": score, "findings": findings}), encoding="utf-8"
    )
    (folder / summary).write_text(
        f"<h2>Score: {score}/100</h2><ul><li>Issue &amp; remediation</li></ul>",
        encoding="utf-8",
    )
    (folder / report).write_bytes(b"full report")
    return [audit, summary, report]


@pytest.mark.parametrize(
    "score,signal,failed",
    [
        (79.9, None, False),
        (80, None, False),
        (100, "img_no_alt", True),
        (100, "lang_missing", True),
        (100, "title_missing", True),
        (100, "kbd_trap", True),
        (100, "no_headings", True),
        (100, "object_no_name", True),
        (100, "ctrl_name", True),
        (100, "another_accessibility_issue", True),
        (100, "no_bypass", False),
        (79, "no_bypass", False),
        (0, "multi_h1", False),
        (0, "heading_quality", False),
        (100, "table_no_th", True),
    ],
)
def test_accessibility_notification_uses_signals_not_score(tmp_path, score, signal, failed):
    findings = [{"signal": signal}] if signal else []
    generated = write_accessibility_audit(tmp_path, "document", score, findings)
    reports = main.accessibility_reports(tmp_path, {"generated": generated})
    assert len(reports) == 1
    assert reports[0].failed is failed
    assert reports[0].score == score


@pytest.mark.parametrize(
    "originals,missing",
    [
        ([], True),
        (["document.pdf"], True),
        (["document.pdf", "notes.docx"], False),
        (["document.DOCX"], False),
        (["document.tex"], False),
        (["document.typ"], False),
        (["document.md"], False),
        (["document.docx.pdf"], True),
    ],
)
def test_submission_requires_original_source_file(originals, missing):
    assert main.missing_source_file({"originals": originals, "generated": ["generated.md"]}) is missing


def test_accessibility_notification_rejects_missing_signal(tmp_path):
    generated = write_accessibility_audit(tmp_path, "document", 100, [{"issue": "Missing signal"}])
    with pytest.raises(ValueError, match="Invalid accessibility findings"):
        main.accessibility_reports(tmp_path, {"generated": generated})


def test_accessibility_notification_ignored_signals_do_not_mask_other_issues(tmp_path):
    generated = write_accessibility_audit(
        tmp_path, "document", 100, [
            {"signal": "no_bypass"}, {"signal": "multi_h1"},
            {"signal": "heading_quality"}, {"signal": "new_issue"},
        ]
    )
    assert main.accessibility_reports(tmp_path, {"generated": generated})[0].failed


@pytest.mark.parametrize("score", [None, "79", True, -1, 101])
def test_accessibility_notification_ignores_invalid_scores(tmp_path, score, caplog):
    generated = write_accessibility_audit(tmp_path, "document", score, [{"signal": "img_no_alt"}])
    report = main.accessibility_reports(tmp_path, {"generated": generated})[0]
    assert report.failed and report.score is None
    assert "Invalid or missing accessibility score" in caplog.text


def test_accessibility_notification_requires_complete_reports(tmp_path):
    generated = write_accessibility_audit(tmp_path, "document", 75, [])
    (tmp_path / "document-accessibility-report.docx").unlink()
    with pytest.raises(RuntimeError, match="Incomplete accessibility reports"):
        main.accessibility_reports(tmp_path, {"generated": generated})


def test_accessibility_notification_email_uses_template_and_attaches_reports(monkeypatch, tmp_path):
    generated = write_accessibility_audit(tmp_path, "one", 79, [])
    generated += write_accessibility_audit(tmp_path, "two", 90, [])
    reports = main.accessibility_reports(tmp_path, {"generated": generated})
    smtp = mock.MagicMock()
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)

    main.send_accessibility_notification(
        "99", {"Email": "author@example.com", "Author Name": "Author"}, reports
    )

    message = smtp.__enter__.return_value.send_message.call_args.args[0]
    assert message["To"] == "author@example.com"
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert "https://albany.jotform.com/edit/99" in body
    assert "Issue & remediation" in body
    attachments = list(message.iter_attachments())
    assert {attachment.get_filename() for attachment in attachments} == {
        "one-accessibility-report.docx", "two-accessibility-report.docx"
    }
    assert all(attachment.get_payload(decode=True) == b"full report" for attachment in attachments)


def test_text_body_is_derived_from_html_template_and_html_is_escaped(monkeypatch, tmp_path):
    text = main.html_template_to_text_template(
        "<html><head><title>My  Subject</title></head><body>\n"
        "<p>Hello $edit_url,\n   wrapped\n line.</p>\n"
        '<p><a href="$edit_url">$edit_url</a> and <a href="http://x.org/a">a site</a></p>\n'
        "<ul><li>one</li><li>two</li></ul><p>Line<br>break &amp; more</p>"
        "</body></html>"
    )
    assert text == (
        "Subject: My Subject\n\nHello $edit_url, wrapped line.\n\n"
        "$edit_url and a site (http://x.org/a)\n\n- one\n- two\n\nLine\nbreak & more\n"
    )

    generated = write_accessibility_audit(tmp_path, "one", 79, [])
    reports = main.accessibility_reports(tmp_path, {"generated": generated})
    smtp = mock.MagicMock()
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)
    main.send_accessibility_notification("99", {"Email": "a@example.com", "Author Name": "<b>X</b>"}, reports)
    message = smtp.__enter__.return_value.send_message.call_args.args[0]
    assert message["Subject"] == "Accessibility review of your repository submission"
    plain = message.get_body(preferencelist=("plain",)).get_content()
    assert "<" not in plain.replace("<b>X</b>", "") and "Hello <b>X</b>," in plain
    assert "this link:\n\nhttps://albany.jotform.com/edit/99\n" in plain
    html_body = message.get_body(preferencelist=("html",)).get_content()
    assert 'href="https://albany.jotform.com/edit/99"' in html_body
    assert "&lt;b&gt;X&lt;/b&gt;" in html_body and "<b>X</b>" not in html_body


def test_table_header_guide_is_in_submitter_email(monkeypatch, tmp_path):
    findings = [{"signal": "table_no_th", "issue": "Missing headers",
                 "remediation": "Mark headers with <th>."}]
    generated = write_accessibility_audit(tmp_path, "document", 100, findings)
    (tmp_path / "document_summary-report.html").write_text(
        create_summary({"score": 100, "findings": findings}), encoding="utf-8"
    )
    reports = main.accessibility_reports(tmp_path, {"generated": generated})
    smtp = mock.MagicMock()
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)
    main.send_accessibility_notification("99", {"Email": "author@example.com"}, reports)
    message = smtp.__enter__.return_value.send_message.call_args.args[0]
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert "https://accessibility.psu.edu/microsoftoffice/microsofttableheaders/" in body
    assert "Mark headers with <th>." in body
    assert "\n  - Remediation: Mark headers with &lt;th&gt;.".replace("&lt;", "<").replace("&gt;", ">") in body
    html_body = message.get_body(preferencelist=("html",)).get_content()
    assert "<ul>\n<li>Missing headers\n<ul>" in html_body


def test_approval_notification_includes_current_files_and_review_request(monkeypatch):
    smtp = mock.MagicMock()
    smtp.__enter__.return_value.send_message.return_value = {}
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)
    attachments = {
        "Original File": [{"name": "document.docx", "content": b"original"}],
        "Display HTML": [{"name": "document.html", "content": b"html"}],
        "PDF": [{"name": "document.pdf", "content": b"pdf"}],
        "Staff File": [{"name": "private.txt", "content": b"private"}],
    }

    main.send_approval_notification(
        "99", {"Email": "author@example.com", "Author Name": "Author"}, attachments,
        "[WARNING] bad <math>\nline two",
    )

    message = smtp.__enter__.return_value.send_message.call_args.args[0]
    assert message["To"] == "author@example.com"
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert "approved" in body and "within 7 days" in body
    assert "HTML and PDF" in body
    assert "The following warnings were noted during the conversion process:" in body
    assert main.edit_submission_url("99") in body
    assert "[WARNING] bad <math>" in body and "resubmit" in body
    html_body = message.get_body(preferencelist=("html",)).get_content()
    assert "The following warnings were noted during the conversion process:" in html_body
    assert "[WARNING] bad &lt;math&gt;" in html_body
    sent = {part.get_filename(): part.get_payload(decode=True) for part in message.iter_attachments()}
    assert sent == {"document.html": b"html", "document.pdf": b"pdf"}


@pytest.mark.parametrize("missing", ["Display HTML", "PDF"])
def test_approval_notification_rejects_missing_attachments(monkeypatch, missing):
    smtp = mock.MagicMock()
    monkeypatch.setattr(main.smtplib, "SMTP", smtp)
    attachments = {
        "Original File": [{"name": "document.docx", "content": b"original"}],
        "Display HTML": [{"name": "document.html", "content": b"html"}],
        "PDF": [{"name": "document.pdf", "content": b"pdf"}],
    }
    attachments[missing] = []
    with pytest.raises(RuntimeError, match="attachments are required"):
        main.send_approval_notification("99", {"Email": "author@example.com"}, attachments, "")
    smtp.assert_not_called()


def test_approval_notification_rejects_smtp_refusal(monkeypatch):
    smtp = mock.MagicMock()
    smtp.__enter__.return_value.send_message.return_value = {"author@example.com": (550, b"rejected")}
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)
    attachments = {
        "Original File": [{"name": "document.docx", "content": b"original"}],
        "Display HTML": [{"name": "document.html", "content": b"html"}],
        "PDF": [{"name": "document.pdf", "content": b"pdf"}],
    }
    with pytest.raises(RuntimeError, match="refused"):
        main.send_approval_notification("99", {"Email": "author@example.com"}, attachments, "")


def test_approval_without_warnings_or_original(monkeypatch):
    smtp = mock.MagicMock()
    smtp.__enter__.return_value.send_message.return_value = {}
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)
    attachments = {
        "Display HTML": [{"name": "document.html", "content": b"html"}],
        "PDF": [{"name": "document.pdf", "content": b"pdf"}],
    }
    main.send_approval_notification("99", {"Email": "author@example.com"}, attachments, "")
    message = smtp.__enter__.return_value.send_message.call_args.args[0]
    for kind in ("plain", "html"):
        body = message.get_body(preferencelist=(kind,)).get_content()
        assert "The following warnings were noted during the conversion process:" not in body
        assert "Conversion warnings:" not in body
        assert "resubmit" not in body


def test_approval_warnings_match_current_submission(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    folder = tmp_path / "99"
    (folder / "v1").mkdir(parents=True)
    (folder / "v1" / "conversion-warnings.txt").write_text("bad math\n", encoding="utf-8")
    metadata = {"updated_at": "version-1", "generated": ["v1/conversion-warnings.txt"]}
    monkeypatch.setattr(main, "load_saved_metadata", lambda submission_id: metadata)
    assert "bad math" in main.approval_conversion_warnings("99", "version-1")
    with pytest.raises(RuntimeError, match="does not match"):
        main.approval_conversion_warnings("99", "version-2")


@pytest.mark.parametrize(
    "template",
    [
        "Subject: Test\n\n$edit_url",
        "Subject: Test\n\n$accessibility_summary",
        "Subject: $edit_url\n\n$accessibility_summary",
        "Subject: Test\n\n$$edit_url $accessibility_summary",
        "Subject: \n\n$edit_url $accessibility_summary",
    ],
)
def test_accessibility_notification_rejects_incomplete_templates(template):
    with pytest.raises(ValueError):
        main.render_notification_template(
            template, {"edit_url": "link", "accessibility_summary": "summary"}
        )


def test_missing_source_template_requires_edit_link():
    with pytest.raises(ValueError):
        main.render_notification_template(
            "Subject: Test\n\nPlease resubmit.", {"edit_url": "link"}, {"edit_url"}
        )


SUBMISSION = {
    "id": "6685038722716703962",
    "form_id": "262945305577163",
    "ip": "127.0.0.1",
    "created_at": "2026-10-22 14:44:33",
    "status": "ACTIVE",
    "new": "1",
    "flag": "0",
    "notes": "",
    "updated_at": None,
    "answers": {
        "10": {"name": "scholarsArchive", "order": "1", "text": "Scholar's Archive Submission Form", "type": "control_head"},
        "12": {"name": "emailAddress", "order": "21", "text": "Email Address", "type": "control_email"},
        "13": {"name": "phoneNumber13", "order": "20", "text": "Phone Number", "type": "control_phone", "answer": {"full": ""}},
        "27": {"name": "title", "order": "33", "text": "Title", "type": "control_textbox", "answer": "My fancy dancy paper"},
        "33": {
            "name": "uploadFiles", "order": "39", "text": "Upload Files ", "type": "control_fileupload",
            "answer": [UPLOAD], "prettyFormat": "<a>some_document.docx</a>",
        },
        "34": {"name": "pleaseVerify", "order": "45", "text": "Please verify that you are human", "type": "control_captcha"},
        "36": {"name": "bySubmitting36", "order": "43", "text": "By submitting this form", "type": "control_radio", "answer": "I Agree"},
        "38": {"name": "pageBreak", "order": "22", "text": "Page Break", "type": "control_pagebreak"},
        "39": {"name": "name", "order": "19", "text": "Name", "type": "control_fullname", "answer": EMPTY_NAME},
        "45": {"name": "typeA45", "order": "2", "static": "Yes", "text": "ProgressBar", "type": "control_widget"},
        "51": {
            "name": "thisDocument51", "order": "41", "text": "Accessibility requirements", "type": "control_checkbox",
            "answer": ["Lists are properly formatted", "Tables are only used for data, not layout"],
            "prettyFormat": "Lists are properly formatted; Tables are only used for data, not layout",
        },
        "52": {"name": "submit", "order": "47", "text": "Submit", "type": "control_button"},
        "57": {"name": "howMany", "order": "14", "text": "Number of Additional Authors", "type": "control_number", "answer": "1"},
        "80": {"name": "numberOf", "order": "9", "text": "Number of Additional Authors", "type": "control_dropdown", "answer": "0"},
        "79": {"name": "typeA79", "order": "40", "text": "Link out to file on remote site", "type": "control_textbox"},
        "81": {
            "name": "fullName81", "order": "4", "text": "Full Name", "type": "control_fullname",
            "answer": {"first": "An", "middle": "", "last": "Author"}, "prettyFormat": "An Author",
        },
        "82": {"name": "email", "order": "5", "text": "Email", "type": "control_email", "answer": "test@albany.edu"},
        "90": {"name": "input90", "order": "38", "text": "<h3>Accessibility</h3>", "type": "control_text"},
    },
}


@pytest.fixture
def saved(tmp_path, monkeypatch):
    """Run save_submission against the example with downloads and pandoc mocked."""
    convert = mock.Mock(return_value=["x.md"])
    get = mock.Mock()
    get.return_value.content = b"docx-bytes"
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "convert_docx", convert)
    monkeypatch.setattr(main.requests, "get", get)
    meta = main.save_submission(SUBMISSION)
    return SimpleNamespace(meta=meta, folder=tmp_path / SUBMISSION["id"], convert=convert)


@pytest.mark.parametrize(
    "key", ["id", "form_id", "ip", "status", "created_at", "updated_at", "new", "flag", "notes"]
)
def test_top_level_data(saved, key):
    assert saved.meta[key] == SUBMISSION[key]


def test_metadata_yml_matches_returned(saved):
    on_disk = yaml.safe_load((saved.folder / "metadata.yml").read_text(encoding="utf-8"))
    assert on_disk == saved.meta


def test_submission_title_is_preserved_before_mapping_and_conversion(saved):
    assert saved.meta["fields"]["title"]["answer"] == "My fancy dancy paper"
    assert map_submitter_and_generated(saved.meta, [])["Title"] == "My fancy dancy paper"
    assert SUBMISSION["answers"]["27"]["answer"] == "My fancy dancy paper"


@pytest.mark.parametrize("title", [None, "", "Please Select"])
def test_missing_title_is_not_sent_to_conversion(tmp_path, monkeypatch, title):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]))
    submission["answers"]["27"] = dict(submission["answers"]["27"], answer=title)
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=b"docx"))
    convert = mock.Mock(return_value=[])
    monkeypatch.setattr(main, "convert_docx", convert)
    main.save_submission(submission)
    assert convert.call_args.args[-1] is None


def test_submitter_skips_empty_name(saved):
    assert saved.meta["submitter"] == {"name": "An Author", "email": "test@albany.edu"}


def test_duplicate_labels_do_not_collide(saved):
    assert saved.meta["fields"]["howMany"]["answer"] == "1"
    assert saved.meta["fields"]["numberOf"]["answer"] == "0"


def test_field_details(saved):
    f = saved.meta["fields"]["fullName81"]
    assert f["qid"] == "81"
    assert f["label"] == "Full Name"
    assert f["type"] == "control_fullname"
    assert f["pretty"] == "An Author"
    assert f["answer"]["last"] == "Author"


def test_checkbox_list_kept(saved):
    assert len(saved.meta["fields"]["thisDocument51"]["answer"]) == 2


def test_empty_inputs_recorded(saved):
    fields = saved.meta["fields"]
    assert fields["typeA79"]["answer"] is None
    assert fields["name"]["answer"] == EMPTY_NAME
    assert fields["phoneNumber13"]["answer"] == {"full": ""}


def test_file_upload_recorded_in_fields(saved):
    assert saved.meta["fields"]["uploadFiles"]["answer"] == [UPLOAD]


@pytest.mark.parametrize(
    "key", ["scholarsArchive", "pleaseVerify", "pageBreak", "submit", "input90", "typeA45"]
)
def test_layout_elements_skipped(saved, key):
    assert key not in saved.meta["fields"]


def test_fields_in_form_order(saved):
    orders = [int(SUBMISSION["answers"][f["qid"]]["order"]) for f in saved.meta["fields"].values()]
    assert orders == sorted(orders)


def test_files_downloaded_and_converted(saved):
    assert saved.meta["files"] == ["v1/some_document.docx", "v1/x.md"]
    assert (saved.folder / "v1" / "some_document.docx").read_bytes() == b"docx-bytes"
    saved.convert.assert_called_once_with(saved.folder / "v1", "some_document.docx", set(), None, "My fancy dancy paper")


@pytest.mark.parametrize("value,expected", [
    ("English", "en"), ("Spanish", "es"), ("fr-CA", "fr-CA"),
    ("Chinese", "zh"), ("unrecognized language", None), ("Please Select", None),
    (None, None),
])
def test_submission_language_to_html_tag(value, expected):
    assert main.language_tag(value) == expected


def test_submission_language_after_upload_is_used_for_html(monkeypatch, tmp_path):
    submission = dict(SUBMISSION)
    submission["answers"] = dict(SUBMISSION["answers"])
    submission["answers"]["91"] = {
        "name": "language", "order": "50", "type": "control_dropdown", "answer": "English",
    }
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: SimpleNamespace(
        content=b"docx", status_code=200, raise_for_status=lambda: None,
    ))
    convert = mock.Mock(return_value=[])
    monkeypatch.setattr(main, "convert_docx", convert)
    main.save_submission(submission)
    convert.assert_called_once_with(
        tmp_path / submission["id"] / "v1", "some_document.docx", set(), "en", "My fancy dancy paper"
    )


def test_title_edit_reconverts_existing_upload_when_case_changes(monkeypatch, tmp_path):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]))
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=b"docx"))
    convert = mock.Mock(return_value=[])
    monkeypatch.setattr(main, "convert_docx", convert)
    main.save_submission(submission)
    main.save_submission(submission)
    assert convert.call_count == 1
    submission["answers"]["27"] = dict(
        submission["answers"]["27"], answer="NASA's role in iOS", prettyFormat="NASA's role in iOS"
    )
    metadata = main.save_submission(submission)
    assert metadata["fields"]["title"]["answer"] == "NASA's role in iOS"
    assert metadata["fields"]["title"]["pretty"] == "NASA's role in iOS"
    assert convert.call_count == 2
    assert convert.call_args.args[-1] == "NASA's role in iOS"
    assert yaml.safe_load((tmp_path / submission["id"] / "v1" / "version.yml").read_text(encoding="utf-8"))["title"] == "NASA's role in iOS"
    submission["answers"]["27"]["answer"] = "NASA's role in IOS"
    main.save_submission(submission)
    assert convert.call_count == 3
    assert convert.call_args.args[-1] == "NASA's role in IOS"


def write_pandoc_output(command):
    """Stand in for pandoc by writing a minimal output file."""
    if command[0] == "pandoc":
        Path(command[command.index("-o") + 1]).write_text(
            "<html><head><title>T</title></head><body><p>Hi</p></body></html>"
            if "--standalone" in command else "Hi\n",
            encoding="utf-8",
        )


def test_pandoc_warnings_are_saved_without_blocking_outputs(tmp_path, monkeypatch, caplog):
    warning = '[WARNING] Could not convert TeX math {f"}_{i}\n  unexpected "\\""'

    def run(command, **kwargs):
        write_pandoc_output(command)
        if "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        stderr = warning if command[0] == "pandoc" and "--standalone" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout="", stderr=stderr)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: [])
    result = conversion.convert_docx(tmp_path, "paper.docx")

    assert result == ["paper.html", "paper.md", "paper.pdf", "conversion-warnings.txt"]
    assert warning in (tmp_path / "conversion-warnings.txt").read_text(encoding="utf-8")
    assert warning in caplog.text


@pytest.mark.parametrize(("stderr", "expected"), [
    (
        "[WARNING] Could not load translations for en\n"
        "  data file translations/en.yaml not found\n"
        "[WARNING] The term Abstract has no translation defined.\n",
        None,
    ),
    (
        "[WARNING] Could not load translations for fr\r\n"
        "  data file translations/fr.yaml not found\r\n"
        "[WARNING] The term Abstract has no translation defined.\r\n"
        "[WARNING] Could not convert TeX math\n",
        "[WARNING] Could not convert TeX math",
    ),
    (
        "[WARNING] Could not load translations for en\n"
        "  permission denied\n",
        "[WARNING] Could not load translations for en\n  permission denied",
    ),
])
def test_pandoc_missing_translation_warnings_are_suppressed(tmp_path, monkeypatch, caplog, stderr, expected):
    def run(command, **kwargs):
        write_pandoc_output(command)
        if "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        diagnostic = stderr if command[0] == "pandoc" and "--standalone" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout="", stderr=diagnostic)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: [])
    result = conversion.convert_docx(tmp_path, "paper.docx", language="en")

    warning_path = tmp_path / "conversion-warnings.txt"
    if expected is None:
        assert result == ["paper.html", "paper.md", "paper.pdf"]
        assert not warning_path.exists()
        assert not caplog.text
    else:
        assert result == ["paper.html", "paper.md", "paper.pdf", "conversion-warnings.txt"]
        assert expected in warning_path.read_text(encoding="utf-8")
        assert expected in caplog.text
        if "TeX" in expected:
            assert "translation" not in warning_path.read_text(encoding="utf-8")
            assert "translation" not in caplog.text


def test_pandoc_failure_is_saved_with_other_outputs(tmp_path, monkeypatch):
    def run(command, **kwargs):
        if command[0] == "pandoc":
            raise subprocess.CalledProcessError(1, command, stderr="invalid document")
        output_dir = Path(command[command.index("--outdir") + 1])
        (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    result = conversion.convert_docx(tmp_path, "paper.docx")

    assert result == ["paper.pdf", "conversion-warnings.txt"]
    assert "invalid document" in (tmp_path / "conversion-warnings.txt").read_text(encoding="utf-8")


def test_pandoc_timeout_saves_partial_byte_diagnostics(tmp_path, monkeypatch):
    def run(command, **kwargs):
        if command[0] == "pandoc":
            raise subprocess.TimeoutExpired(command, 600, stderr=b"partial warning \xff")
        output_dir = Path(command[command.index("--outdir") + 1])
        (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    conversion.convert_docx(tmp_path, "paper.docx")
    assert "partial warning \ufffd" in (tmp_path / "conversion-warnings.txt").read_text(encoding="utf-8")


def test_pandoc_html_gets_language_without_changing_markdown(tmp_path, monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        write_pandoc_output(command)
        if "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: [])
    conversion.convert_docx(tmp_path, "paper.docx", language="en")
    html_command, markdown = commands[:2]
    assert "--metadata" not in markdown
    assert html_command[html_command.index("--metadata") + 1] == "lang=en"


def test_pandoc_uses_submission_title_for_html_without_changing_markdown(tmp_path, monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        write_pandoc_output(command)
        if "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: [])
    conversion.convert_docx(tmp_path, "paper.docx", language="en", title="A & B: A Title")
    assert "pagetitle=A & B: A Title" in commands[0]
    assert "lang=en" in commands[0]
    assert "--metadata" not in commands[1]


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="Pandoc is not installed")
def test_pandoc_sets_escaped_html_title_without_inserting_body_heading(tmp_path, monkeypatch):
    from docx import Document

    doc = Document()
    doc.add_paragraph("Document body")
    doc.save(tmp_path / "paper.docx")
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == "pandoc":
            return real_run(command, **kwargs)
        output_dir = Path(command[command.index("--outdir") + 1])
        (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: [])
    conversion.convert_docx(tmp_path, "paper.docx", title="NASA's role in iOS & <Research>")
    html_output = (tmp_path / "paper.html").read_text(encoding="utf-8")
    markdown_output = (tmp_path / "paper.md").read_text(encoding="utf-8")
    assert "<title>NASA&#x27;s role in iOS &amp; &lt;Research&gt;</title>" in html_output
    assert "NASA" not in html_output.split("<body>", 1)[1]
    assert markdown_output.strip() == "Document body"


def test_markdown_preserves_large_embedded_raster_and_svg_images(tmp_path, monkeypatch):
    import base64
    import re
    import xml.etree.ElementTree as ET

    raster = "data:image/png;base64," + "A" * 12_000_000
    source = (
        f'<img src="{raster}" alt="Raster">'
        '<svg alt="Vector &amp; text" viewBox="0 0 10 10">'
        '<path d="M0 0L10 10"/><image xlink:href="data:image/png;base64,AAAA"/>'
        '</svg>'
    )
    (tmp_path / "paper.html").write_text(source, encoding="utf-8")

    def run(command, **kwargs):
        prepared = Path(command[command.index("--sandbox") + 1]).read_text(encoding="utf-8")
        urls = re.findall(r"https://ir-submissions\.invalid/[a-f0-9]+/\d+", prepared)
        assert len(prepared) < 1000
        assert len(urls) == 2
        Path(command[command.index("-o") + 1]).write_text(
            "\n".join(f"![image]({url})" for url in urls), encoding="utf-8"
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    conversion.convert_markdown(tmp_path, "paper.html", "paper.md")
    markdown = (tmp_path / "paper.md").read_text(encoding="utf-8")
    assert raster in markdown
    svg_data = re.search(r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", markdown).group(1)
    root = ET.fromstring(base64.b64decode(svg_data))
    assert root.tag.endswith("svg")
    assert any(element.tag.endswith("image") for element in root.iter())
    assert "ir-submissions.invalid" not in markdown


def test_markdown_warns_when_pandoc_omits_an_image(tmp_path, monkeypatch):
    (tmp_path / "paper.html").write_text('<img src="data:image/png;base64,AAAA">', encoding="utf-8")

    def run(command, **kwargs):
        Path(command[command.index("-o") + 1]).write_text("no images", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    with pytest.raises(ValueError, match="omitted 1 embedded image"):
        conversion.convert_markdown(tmp_path, "paper.html", "paper.md")
    assert not (tmp_path / "paper.md").exists()


def test_markdown_restores_distinct_images_with_double_digit_placeholders(tmp_path, monkeypatch):
    import base64
    import re

    sources = [
        "data:image/png;base64," + base64.b64encode(f"image-{index}".encode()).decode()
        for index in range(12)
    ]
    (tmp_path / "paper.html").write_text(
        "".join(f'<img src="{source}" alt="image">' for source in sources), encoding="utf-8"
    )

    def run(command, **kwargs):
        prepared = Path(command[command.index("--sandbox") + 1]).read_text(encoding="utf-8")
        urls = re.findall(r"https://ir-submissions\.invalid/[a-f0-9]+/\d+", prepared)
        Path(command[command.index("-o") + 1]).write_text(
            "\n".join(f"![image]({url})" for url in urls), encoding="utf-8"
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    conversion.convert_markdown(tmp_path, "paper.html", "paper.md")
    markdown = (tmp_path / "paper.md").read_text(encoding="utf-8")
    assert re.findall(r"data:image/png;base64,[A-Za-z0-9+/=]+", markdown) == sources


def test_markdown_detects_missing_placeholder_even_with_a_longer_matching_prefix(tmp_path, monkeypatch):
    import re

    (tmp_path / "paper.html").write_text(
        "".join('<img src="data:image/png;base64,AAAA" alt="image">' for _ in range(11)),
        encoding="utf-8",
    )

    def run(command, **kwargs):
        prepared = Path(command[command.index("--sandbox") + 1]).read_text(encoding="utf-8")
        urls = re.findall(r"https://ir-submissions\.invalid/[a-f0-9]+/\d+", prepared)
        Path(command[command.index("-o") + 1]).write_text(
            "\n".join(f"![image]({url})" for index, url in enumerate(urls) if index != 1),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    with pytest.raises(ValueError, match="omitted 1 embedded image"):
        conversion.convert_markdown(tmp_path, "paper.html", "paper.md")


def test_convert_docx_creates_tagged_pdf_and_keeps_pandoc_outputs(tmp_path, monkeypatch):
    (tmp_path / "paper.docx").write_bytes(b"docx")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        write_pandoc_output(command)
        if "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: ["paper.json"])
    result = conversion.convert_docx(tmp_path, "paper.docx")

    assert result == ["paper.html", "paper.json", "paper.md", "paper.pdf"]
    assert (tmp_path / "paper.pdf").read_bytes() == b"%PDF-1.7\nresult"
    command, kwargs = calls[-1]
    export = command[command.index("--convert-to") + 1]
    prefix, filter_name, options = export.split(":", 2)
    assert (prefix, filter_name) == ("pdf", "writer_pdf_Export")
    assert json.loads(options) == {
        "UseTaggedPDF": {"type": "boolean", "value": "true"},
        "PDFUACompliance": {"type": "boolean", "value": "true"},
    }
    assert kwargs["timeout"] == 900


@pytest.mark.parametrize("failure", ["timeout", "error", "unavailable", "missing", "invalid"])
def test_pdf_conversion_failure_preserves_other_outputs(tmp_path, monkeypatch, caplog, failure):
    def run(command, **kwargs):
        write_pandoc_output(command)
        if "--convert-to" in command:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, 120)
            if failure == "error":
                raise subprocess.CalledProcessError(1, command, stderr="export failed")
            if failure == "unavailable":
                raise FileNotFoundError("soffice not found")
            if failure == "invalid":
                output_dir = Path(command[command.index("--outdir") + 1])
                (output_dir / "paper.pdf").write_bytes(b"not a pdf")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: [])
    result = conversion.convert_docx(tmp_path, "paper.docx")

    assert result == ["paper.html", "paper.md", "conversion-warnings.txt"]
    assert "PDF" in caplog.text
    assert not (tmp_path / "paper.pdf").exists()


def test_pdf_conversion_runs_when_pandoc_fails(tmp_path, monkeypatch):
    def run(command, **kwargs):
        if "--convert-to" not in command:
            raise subprocess.CalledProcessError(1, command, stderr="pandoc failed")
        output_dir = Path(command[command.index("--outdir") + 1])
        (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    assert conversion.convert_docx(tmp_path, "paper.docx") == ["paper.pdf", "conversion-warnings.txt"]


def test_html_sanitization_failure_is_not_reported_as_pandoc_failure(tmp_path, monkeypatch, caplog):
    def run(command, **kwargs):
        write_pandoc_output(command)
        if "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "sanitize_html", mock.Mock(side_effect=ValueError("invalid HTML")))

    result = conversion.convert_docx(tmp_path, "paper.docx")

    assert result == ["paper.pdf", "conversion-warnings.txt"]
    assert not (tmp_path / "paper.html").exists()
    assert "HTML sanitization failed" in caplog.text
    assert "Pandoc conversion failed" not in caplog.text


def test_accessibility_audit_timeout_is_reported_without_blocking_other_formats(
    tmp_path, monkeypatch, caplog,
):
    def run(command, **kwargs):
        if command[0] == "pandoc":
            write_pandoc_output(command)
        elif "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        else:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    result = conversion.convert_docx(tmp_path, "paper.docx")

    assert result == ["paper.html", "paper.md", "paper.pdf", "conversion-warnings.txt"]
    assert "timed out after 600 seconds" in (tmp_path / "conversion-warnings.txt").read_text(encoding="utf-8")
    assert "Accessibility audit could not run" in caplog.text
    assert "Pandoc conversion failed" not in caplog.text


@pytest.mark.parametrize(("output", "returncode", "detail"), [
    ('{"error": "HTML larger than 10 MB"}', 1, "HTML larger than 10 MB"),
    ("not json", 1, "not json"),
    ('{"findings": [{}]}', 0, "Invalid accessibility findings"),
])
def test_accessibility_audit_failures_are_saved(tmp_path, monkeypatch, output, returncode, detail):
    def run(command, **kwargs):
        if command[0] == "pandoc":
            write_pandoc_output(command)
        elif "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        else:
            return subprocess.CompletedProcess(command, returncode, stdout=output, stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    result = conversion.convert_docx(tmp_path, "paper.docx")
    assert "conversion-warnings.txt" in result
    assert detail in (tmp_path / "conversion-warnings.txt").read_text(encoding="utf-8")
    assert "paper.pdf" in result


def test_accessibility_report_creation_failure_is_saved(tmp_path, monkeypatch):
    def run(command, **kwargs):
        if command[0] == "pandoc":
            write_pandoc_output(command)
        elif "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "paper.pdf").write_bytes(b"%PDF-1.7\nresult")
        else:
            return subprocess.CompletedProcess(command, 0, stdout='{"findings": []}', stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    monkeypatch.setattr(conversion, "create_report", mock.Mock(side_effect=ValueError("invalid report")))
    result = conversion.convert_docx(tmp_path, "paper.docx")
    assert "conversion-warnings.txt" in result
    assert "invalid report" in (tmp_path / "conversion-warnings.txt").read_text(encoding="utf-8")
    assert "paper.json" not in result


@pytest.mark.parametrize("name", [
    "A._Athens_Dissertation_Student_Codes_of_Conduct_Institutional_Isomorphism_and_"
    "Restorative_Justice_Practice_and_Implementation_in_the_State_University_of_New_York_"
    "SUNY_System_2_.docx",
    "é" * 125 + ".docx",
])
def test_long_generated_names_match_accessibility_reports(tmp_path, monkeypatch, name):
    folder = Path("\\\\?\\" + str(tmp_path)) if os.name == "nt" else tmp_path
    stem = generated_stem(name)
    assert len(stem.encode("utf-8")) <= 174
    assert stem == generated_stem(name)
    assert generated_stem(name[:-5] + "x.docx") != stem
    assert launcher.safe_name(name, ".docx") == name

    def run(command, **kwargs):
        if command[0] == "pandoc":
            write_pandoc_output(command)
        elif "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / f"{Path(name).stem}.pdf").write_bytes(b"%PDF-1.7\nresult")
        else:
            return subprocess.CompletedProcess(command, 0, stdout='{"score": 100, "findings": []}', stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(conversion.subprocess, "run", run)
    created = conversion.convert_docx(folder, name)
    assert created == [
        f"{stem}.html", f"{stem}.json", f"{stem}-accessibility-report.docx",
        f"{stem}_summary-report.html", f"{stem}.md", f"{stem}.pdf",
    ]
    assert all(launcher.safe_name(item) and (folder / item).is_file() for item in created)
    metadata = {"originals": [name], "generated": created}
    assert main.accessibility_failures(folder, metadata) == []
    assert len(main.accessibility_reports(folder, metadata)) == 1


def test_accessibility_audit_omits_embedded_images_but_preserves_questions(tmp_path, monkeypatch):
    from docx import Document

    image = "data:image/png;base64," + "A" * 1_000_000
    audit = {
        "score": 80,
        "findings": [{"signal": "img_no_alt", "count": 1, "examples": [image]}],
        "questions": [{
            "criterion": "1.4.5", "signal": "image_no_text",
            "selector": "p:nth-of-type(802)>img", "src": image,
            "question": f"Image {image} should be reviewed.",
            "accessible_name": "A graph",
        }],
        "reference": "https://example.org/image.png",
    }
    output = json.dumps(audit)
    monkeypatch.setattr(
        conversion.subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout=output, stderr=""),
    )

    created = conversion.check_accessibility(tmp_path, "paper.html")
    assert created == ["paper.json", "paper-accessibility-report.docx", "paper_summary-report.html"]
    path = tmp_path / "paper.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert path.stat().st_size < 5000
    assert saved["score"] == 80
    assert saved["findings"][0]["count"] == 1
    assert saved["findings"][0]["examples"] == ["[embedded image data omitted]"]
    assert saved["questions"][0]["question"] == "Image [embedded image data omitted] should be reviewed."
    assert saved["questions"][0]["accessible_name"] == "A graph"
    assert saved["reference"] == audit["reference"]
    text = "\n".join(p.text for p in Document(tmp_path / created[1]).paragraphs)
    assert "p:nth-of-type(802)>img" in text
    assert "Image [embedded image data omitted] should be reviewed." in text


def test_accessibility_report_omits_embedded_image_data(tmp_path):
    from docx import Document
    from accessibility_report_docx import create_report

    src = "data:image/png;base64," + "A" * 10000
    output = tmp_path / "report.docx"
    create_report({
        "questions": [{"criterion": "1.1.1", "signal": "alt_descriptive",
                       "src": src, "selector": "img#figure",
                       "question": f"Review {src} for appropriate alt text."}],
    }, output)
    text = "\n".join(paragraph.text for paragraph in Document(output).paragraphs)
    assert "img#figure" in text
    assert "Review [embedded image data omitted] for appropriate alt text." in text
    assert src not in text


def test_pdf_conversion_does_not_overwrite_uploaded_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "convert_docx", conversion.convert_docx)
    submission = dict(SUBMISSION)
    submission["answers"] = dict(SUBMISSION["answers"])
    submission["answers"]["33"] = dict(SUBMISSION["answers"]["33"], answer=[
        UPLOAD, UPLOAD.replace("some_document.docx", "some_document.pdf"),
    ])
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main.requests, "get", lambda url, **kwargs: SimpleNamespace(
        content=b"original pdf" if url.endswith(".pdf") else b"docx",
        status_code=200,
        raise_for_status=lambda: None,
    ))
    monkeypatch.setattr(conversion, "check_accessibility", lambda folder, name: [])

    def run(command, **kwargs):
        if "--convert-to" in command:
            output_dir = Path(command[command.index("--outdir") + 1])
            (output_dir / "some_document.pdf").write_bytes(b"%PDF-1.7\ngenerated")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(conversion.subprocess, "run", run)
    metadata = main.save_submission(submission)
    folder = tmp_path / submission["id"]

    assert (folder / "v1" / "some_document.pdf").read_bytes() == b"original pdf"
    generated_pdf = next(name for name in metadata["generated"] if name.endswith(".pdf"))
    assert generated_pdf == "v2/some_document.pdf"
    assert (folder / generated_pdf).read_bytes() == b"%PDF-1.7\ngenerated"
    updated = main.save_submission(submission)
    assert generated_pdf in updated["generated"]
    assert (folder / "v1" / "some_document.pdf").read_bytes() == b"original pdf"


class Response:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def libanswers_client():
    return LibAnswersClient(
        "https://albany.libanswers.com",
        "client-id",
        "client-secret",
        "42",
        "https://albany.libanswers.com/api/1.1/oauth/token",
        "/api/1.1/ticket/create",
        "",
    )


def test_libanswers_create_ticket_request_shape():
    client = libanswers_client()
    client.session.request = mock.Mock(
        side_effect=[
            Response(200, {"access_token": "t", "expires_in": 3600}),
            Response(200, {"ticket_id": "9"}),
        ]
    )
    client.create_ticket("An Author", "a@albany.edu", "ETD Submission 1", "Details")
    call = client.session.request.call_args_list[1]
    assert call.args[1] == "https://albany.libanswers.com/api/1.1/ticket/create"
    assert call.kwargs["data"] == {
        "quid": "42",
        "pname": "An Author",
        "pemail": "a@albany.edu",
        "pquestion": "ETD Submission 1",
        "pdetails": "Details",
    }


def test_libanswers_oauth_token_retrieval_and_reuse():
    client = libanswers_client()
    client.update_path = "/test/{ticket_id}/update"
    client.session.request = mock.Mock(
        side_effect=[
            Response(200, {"access_token": "access-token", "expires_in": 3600}),
            Response(200, {"id": "123"}),
            Response(200, {}),
        ]
    )
    ticket_id = client.create_ticket("Author", "author@example.com", "IR submission 1", "Summary")
    client.update_ticket_details(ticket_id, "Updated")
    assert ticket_id == "123"
    assert client.session.request.call_count == 3
    assert client.session.request.call_args_list[1].kwargs["headers"]["Authorization"] == "Bearer access-token"


def test_libanswers_update_uses_qid_and_pdetails():
    client = libanswers_client()
    client.update_path = "/api/1.1/ticket/{ticket_id}/update"
    client.session.request = mock.Mock(
        side_effect=[Response(200, {"access_token": "t", "expires_in": 3600}), Response(200, {})]
    )
    client.update_ticket_details("/admin/ticket?qid=555", "New text")
    call = client.session.request.call_args_list[1]
    assert call.args[1] == "https://albany.libanswers.com/api/1.1/ticket/555/update"
    assert call.kwargs["data"] == {"pdetails": "New text"}


def test_ticket_details_include_links_and_metadata(monkeypatch):
    monkeypatch.setattr(
        main, "_nocodb_client", NocoDBClient("https://n.example/nocodb", "t", "pBase", "mTable")
    )
    fields = {
        "Title": "T",
        "Author Name": "A Author",
        "Email": "a@albany.edu",
        "Document Type": "Dissertation",
        "College/School/Department": "CAS",
    }
    text = main.ticket_details("99", fields, "3")
    assert "https://n.example/nocodb/dashboard/#/nc/pBase/mTable?rowId=3" in text
    assert "https://albany.jotform.com/edit/99" in text
    for value in ("A Author", "a@albany.edu", "Dissertation", "CAS"):
        assert value in text
    assert "Edit this submission" in text


def test_describe_changes_lists_only_differences():
    old = {"id": "1", "fields": {"title": {"name": "title", "answer": "Old"}}}
    new_fields = main.map_submitter_and_generated(old, [])
    assert main.describe_changes(old, new_fields) == []
    new_fields["Title"] = "Changed"
    changes = main.describe_changes(old, new_fields)
    assert changes == ["Title"]
    assert main.describe_changes(None, new_fields) == []


@pytest.mark.parametrize("retain_old", [True, False])
def test_upload_revisions_are_versioned_and_only_newest_is_current(monkeypatch, tmp_path, retain_old):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]))
    old_url = UPLOAD
    new_url = UPLOAD.replace("some_document.docx", "some_document_corrected.docx")
    upload = dict(submission["answers"]["33"], answer=[old_url])
    submission["answers"]["33"] = upload
    contents = {old_url: b"old", new_url: b"new"}
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda method, url, **kwargs: SimpleNamespace(content=contents[url]))

    def convert(folder, name, reserved_pdf_names, language, title):
        stem = Path(name).stem
        generated = [f"{stem}.html", f"{stem}.md", f"{stem}.pdf"]
        generated += write_accessibility_audit(folder, stem, 100, [])
        for item in generated[:3]:
            (folder / item).write_text(stem, encoding="utf-8")
        return generated

    monkeypatch.setattr(main, "convert_docx", convert)
    first = main.save_submission(submission)
    upload["answer"] = [new_url, old_url] if retain_old else [new_url]
    second = main.save_submission(submission)
    repeated = main.save_submission(submission)
    folder = tmp_path / submission["id"]

    assert (folder / "v1" / "some_document.docx").read_bytes() == b"old"
    assert (folder / "v2" / "some_document_corrected.docx").read_bytes() == b"new"
    assert first["originals"] == ["v1/some_document.docx"]
    assert second["originals"] == ["v2/some_document_corrected.docx"]
    assert repeated["files"] == second["files"]
    assert not (folder / "v3").exists()
    attachments = main.attachment_files(folder, second)
    assert all(len(paths) == 1 and paths[0].parent.name == "v2" for paths in attachments.values())
    assert len(main.accessibility_reports(folder, second)) == 1
    assert main.accessibility_summary(folder, second).count("Score:") == 1


def test_same_upload_url_with_changed_bytes_creates_new_version(monkeypatch, tmp_path):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]))
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    content = [b"old"]
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=content[0]))
    monkeypatch.setattr(main, "convert_docx", lambda *args: [])
    first = main.save_submission(submission)
    content[0] = b"new"
    second = main.save_submission(submission)
    folder = tmp_path / submission["id"]
    assert first["originals"] == ["v1/some_document.docx"]
    assert second["originals"] == ["v2/some_document.docx"]
    assert (folder / first["originals"][0]).read_bytes() == b"old"
    assert (folder / second["originals"][0]).read_bytes() == b"new"


def test_existing_upload_list_is_archived_oldest_first_and_selection_tracks_removal(monkeypatch, tmp_path):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]))
    newest = UPLOAD.replace("some_document.docx", "third.docx")
    middle = UPLOAD.replace("some_document.docx", "second.docx")
    upload = dict(submission["answers"]["33"], answer=[newest, middle, UPLOAD])
    submission["answers"]["33"] = upload
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda method, url, **kwargs: SimpleNamespace(content=url.encode()))
    convert = mock.Mock(return_value=[])
    monkeypatch.setattr(main, "convert_docx", convert)
    folder = tmp_path / submission["id"]

    metadata = main.save_submission(submission)
    assert metadata["originals"] == ["v3/third.docx"]
    assert (folder / "v1" / "some_document.docx").is_file()
    assert (folder / "v2" / "second.docx").is_file()
    assert (folder / "v3" / "third.docx").is_file()

    upload["answer"] = [middle, UPLOAD]
    assert main.save_submission(submission)["originals"] == ["v2/second.docx"]
    upload["answer"] = []
    assert main.save_submission(submission)["originals"] == []
    assert convert.call_count == 3
    assert not (folder / "v4").exists()


def test_existing_flat_files_are_archived_before_removed_upload(monkeypatch, tmp_path):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]))
    folder = tmp_path / submission["id"]
    folder.mkdir()
    (folder / "some_document.docx").write_bytes(b"old")
    (folder / "some_document.html").write_text("old output", encoding="utf-8")
    old_metadata = {
        "fields": {"uploadFiles": {"type": "control_fileupload", "answer": [UPLOAD]}},
        "originals": ["some_document.docx"], "generated": ["some_document.html"],
    }
    (folder / "metadata.yml").write_text(yaml.safe_dump(old_metadata), encoding="utf-8")
    new_url = UPLOAD.replace("some_document.docx", "corrected.docx")
    submission["answers"]["33"] = dict(submission["answers"]["33"], answer=[new_url])
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=b"new"))
    monkeypatch.setattr(main, "convert_docx", lambda *args: [])

    metadata = main.save_submission(submission)

    assert (folder / "v1" / "some_document.docx").read_bytes() == b"old"
    assert (folder / "v1" / "some_document.html").read_text(encoding="utf-8") == "old output"
    assert (folder / "some_document.docx").read_bytes() == b"old"
    assert metadata["originals"] == ["v2/corrected.docx"]


def test_legacy_pdf_with_same_stem_does_not_inherit_docx_outputs(monkeypatch, tmp_path):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]))
    pdf_url = UPLOAD.replace(".docx", ".pdf")
    submission["answers"]["33"] = dict(submission["answers"]["33"], answer=[pdf_url, UPLOAD])
    folder = tmp_path / submission["id"]
    folder.mkdir()
    (folder / "some_document.docx").write_bytes(b"docx")
    (folder / "some_document.pdf").write_bytes(b"original pdf")
    (folder / "some_document.html").write_text("docx output", encoding="utf-8")
    (folder / "some_document-converted.pdf").write_bytes(b"generated pdf")
    old_metadata = {
        "fields": {"uploadFiles": {"type": "control_fileupload", "answer": [pdf_url, UPLOAD]}},
        "originals": ["some_document.pdf", "some_document.docx"],
        "generated": ["some_document.html", "some_document-converted.pdf"],
    }
    (folder / "metadata.yml").write_text(yaml.safe_dump(old_metadata), encoding="utf-8")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda method, url, **kwargs: SimpleNamespace(
        content=b"original pdf" if url == pdf_url else b"docx",
    ))
    convert = mock.Mock(return_value=[])
    monkeypatch.setattr(main, "convert_docx", convert)

    metadata = main.save_submission(submission)

    assert metadata["originals"] == ["v2/some_document.pdf"]
    assert metadata["generated"] == []
    assert (folder / "v1" / "some_document-converted.pdf").read_bytes() == b"generated pdf"
    assert not (folder / "v2" / "some_document.html").exists()
    convert.assert_called_once_with(folder / "v1", "some_document.docx", set(), None, "My fancy dancy paper")


def test_failed_conversion_reuses_incomplete_upload_version(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=b"docx"))
    convert = mock.Mock(side_effect=[RuntimeError("unavailable"), []])
    monkeypatch.setattr(main, "convert_docx", convert)
    with pytest.raises(RuntimeError, match="unavailable"):
        main.save_submission(SUBMISSION)
    metadata = main.save_submission(SUBMISSION)
    assert metadata["originals"] == ["v1/some_document.docx"]
    assert not (tmp_path / SUBMISSION["id"] / "v2").exists()


def test_failed_version_manifest_creation_does_not_block_retry(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=b"docx"))
    monkeypatch.setattr(main, "convert_docx", lambda *args: [])
    write = main.write_yaml_atomic
    failing_write = mock.Mock(side_effect=OSError("disk unavailable"))
    monkeypatch.setattr(main, "write_yaml_atomic", failing_write)
    with pytest.raises(OSError, match="disk unavailable"):
        main.save_submission(SUBMISSION)
    monkeypatch.setattr(main, "write_yaml_atomic", write)
    assert main.save_submission(SUBMISSION)["originals"] == ["v1/some_document.docx"]


def test_poll_replaces_old_outputs_and_reports_missing_summary(monkeypatch, tmp_path):
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]), updated_at="2026-10-23 10:00:00")
    upload = dict(submission["answers"]["33"], answer=[UPLOAD])
    submission["answers"]["33"] = upload
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [submission])
    monkeypatch.setattr(main, "retry_jotform_request", lambda method, url, **kwargs: SimpleNamespace(content=url.encode()))

    def convert(folder, name, reserved_pdf_names, language, title):
        if name == "some_document.docx":
            (folder / "some_document.pdf").write_bytes(b"pdf")
            return ["some_document.pdf"] + write_accessibility_audit(folder, "some_document", 90, [])
        return []

    monkeypatch.setattr(main, "convert_docx", convert)
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    la.create_ticket.return_value = "ticket-1"
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    main.poll()
    assert "Score: 90" in noco.create_record.call_args.args[0]["Accessibility summary"]

    upload["answer"] = [UPLOAD.replace("some_document.docx", "corrected.docx"), UPLOAD]
    submission["updated_at"] = "2026-10-24 10:00:00"
    noco.replace_attachments.reset_mock()
    main.poll()

    assert store.get(submission["id"]).jotform_modified == submission["updated_at"]
    summary = noco.update_record.call_args.args[1]["Accessibility summary"]
    assert "Accessibility report was not generated for v2/corrected.docx" in summary
    assert "Score: 90" not in summary
    replacements = {call.args[1]: call.args[2] for call in noco.replace_attachments.call_args_list}
    assert replacements["Original File"] == [tmp_path / submission["id"] / "v2" / "corrected.docx"]
    assert all(not replacements[field] for field in ("Display HTML", "PDF", "Markdown", "Accessibility report"))
    assert "Score: 90" not in la.update_ticket_details.call_args.args[1]
    assert "Accessibility report was not generated for v2/corrected.docx" in la.update_ticket_details.call_args.args[1]
    assert "- Original File" in la.update_ticket_details.call_args.args[1]


def test_poll_documents_audit_failure_in_ticket_and_nocodb(monkeypatch, tmp_path, caplog):
    submission = dict(SUBMISSION, updated_at="2026-10-23 10:00:00")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [submission])
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=b"docx"))

    def convert(folder, name, reserved_pdf_names, language, title):
        (folder / "conversion-warnings.txt").write_text(
            "Accessibility audit failed: HTML larger than <limit>", encoding="utf-8"
        )
        return ["conversion-warnings.txt"]

    monkeypatch.setattr(main, "convert_docx", convert)
    monkeypatch.setattr(main, "send_accessibility_notification", mock.Mock())
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    la.create_ticket.return_value = "ticket-1"
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)

    main.poll()

    summary = noco.create_record.call_args.args[0]["Accessibility summary"]
    ticket = la.create_ticket.call_args.args[3]
    for text in (summary, ticket):
        assert "Accessibility report was not generated" in text
        assert "HTML larger than &lt;limit&gt;" in text
        assert "manual review is required" in text
    assert "Accessibility report was not generated" in caplog.text
    main.send_accessibility_notification.assert_not_called()
    assert store.get(submission["id"]).jotform_modified == submission["updated_at"]


def test_invalid_audit_is_documented_without_using_its_summary(tmp_path):
    generated = write_accessibility_audit(tmp_path, "document", 100, [])
    (tmp_path / "document.json").write_text("invalid json", encoding="utf-8")
    metadata = {"generated": generated, "originals": ["document.docx"]}
    failures = main.accessibility_failures(tmp_path, metadata)
    reports = main.accessibility_reports(tmp_path, metadata, failures)
    summary = main.accessibility_summary(tmp_path, metadata, failures, reports)
    assert not reports
    assert "report was not generated or is invalid" in summary
    assert "No automated accessibility issues" not in summary


def test_libanswers_update_fails_when_path_unconfigured():
    client = libanswers_client()
    client.session.request = mock.Mock()
    with pytest.raises(RuntimeError, match="LIBANSWERS_TICKET_UPDATE_PATH"):
        client.update_ticket_details("123", "Updated")
    client.session.request.assert_not_called()


def run_poll(monkeypatch, tmp_path, ticket_side_effect):
    sub = dict(SUBMISSION, updated_at="2026-10-23 10:00:00")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [sub])
    monkeypatch.setattr(main, "convert_docx", mock.Mock(return_value=[]))
    get = mock.Mock()
    get.return_value.content = b"x"
    monkeypatch.setattr(main.requests, "get", get)
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    la.create_ticket.side_effect = ticket_side_effect
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    main.poll()
    return store, noco, la


def test_edits_update_existing_ticket_without_email_and_keep_history_on_retry(monkeypatch, tmp_path):
    store, noco, la = run_poll(monkeypatch, tmp_path, lambda *args: "ticket-1")
    submission = dict(SUBMISSION, answers=dict(SUBMISSION["answers"]), updated_at="2026-10-24 15:04:05")
    submission["answers"]["27"] = dict(SUBMISSION["answers"]["27"], answer="First <revision>")
    monkeypatch.setattr(main, "fetch_submissions", lambda: [submission])
    smtp = mock.Mock(side_effect=AssertionError("edit replies must not use SMTP"))
    monkeypatch.setattr(main.smtplib, "SMTP", smtp)
    la.update_ticket_details.side_effect = [RuntimeError("temporarily unavailable"), None]

    main.poll()
    assert store.get(submission["id"]).jotform_modified == "2026-10-23 10:00:00"
    main.poll()
    assert store.get(submission["id"]).jotform_modified == submission["updated_at"]
    details = la.update_ticket_details.call_args.args[1]
    assert la.update_ticket_details.call_args.args[0] == "ticket-1"
    assert "October 24, 2026 at 3:04 PM" in details
    assert "- Title" in details

    la.update_ticket_details.side_effect = None
    submission["updated_at"] = "2026-10-25 16:00:00"
    submission["answers"]["27"] = dict(submission["answers"]["27"], answer="Second revision")
    main.poll()
    details = la.update_ticket_details.call_args.args[1]
    assert "October 24, 2026 at 3:04 PM" in details
    assert "October 25, 2026 at 4:00 PM" in details
    assert details.count("- Title") == 2 and "Second revision" in details
    assert details.count("<hr>") == 2
    edits = [item["details"] for item in store.events(submission["id"]) if item["event_type"] == "submission_edited"]
    assert [item["changed_fields"] for item in edits] == [["Title"], ["Title"]]
    la.create_ticket.assert_called_once()
    smtp.assert_not_called()


def test_known_edit_without_ticket_reference_does_not_create_ticket(monkeypatch, tmp_path, caplog):
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    store.save_relationship(SyncState(
        jotform_id=SUBMISSION["id"], nocodb_record_id="noco-1",
        jotform_modified="2026-10-23 10:00:00",
    ))
    noco, la = mock.Mock(), mock.Mock()
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [dict(SUBMISSION, updated_at="2026-10-24 10:00:00")])
    main.poll()
    la.create_ticket.assert_not_called()
    assert "ticket" in caplog.text.lower()
    assert store.get(SUBMISSION["id"]).jotform_modified == "2026-10-23 10:00:00"


def test_legacy_submission_without_state_does_not_create_duplicate_ticket(monkeypatch, tmp_path, caplog):
    folder = tmp_path / SUBMISSION["id"]
    folder.mkdir()
    (folder / "metadata.yml").write_text(
        yaml.safe_dump({"created_at": "2026-10-22 14:44:33", "updated_at": "2026-10-23 10:00:00"}),
        encoding="utf-8",
    )
    la = mock.Mock()
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "_sync_store", SyncStateStore(str(tmp_path / "sync.sqlite3")))
    monkeypatch.setattr(main, "_nocodb_client", mock.Mock())
    monkeypatch.setattr(main, "_libanswers_client", la)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [dict(SUBMISSION, updated_at="2026-10-24 10:00:00")])
    main.poll()
    la.create_ticket.assert_not_called()
    assert "no stored libanswers ticket reference" in caplog.text.lower()


def test_edited_submission_after_uncertain_creation_requires_reconciliation(monkeypatch, tmp_path, caplog):
    store, _, la = run_poll(monkeypatch, tmp_path, RuntimeError("response lost"))
    assert store.get(SUBMISSION["id"]).libanswers_ticket_id is None
    la.create_ticket.side_effect = None
    monkeypatch.setattr(main, "fetch_submissions", lambda: [dict(SUBMISSION, updated_at="2026-10-24 10:00:00")])
    main.poll()
    la.create_ticket.assert_called_once()
    assert "reconcile the existing ticket" in caplog.text.lower()


def test_new_edit_after_ticket_creation_before_first_sync_reuses_ticket(monkeypatch, tmp_path):
    store, _, la = run_poll(monkeypatch, tmp_path, lambda *args: "ticket-1")
    state = store.get(SUBMISSION["id"])
    state.jotform_modified = ""
    store.save_relationship(state)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [dict(SUBMISSION, updated_at="2026-10-24 10:00:00")])
    main.poll()

    la.create_ticket.assert_called_once()
    assert la.update_ticket_details.call_args.args[0] == "ticket-1"
    assert "October 24, 2026 at 10:00 AM" in la.update_ticket_details.call_args.args[1]
    assert store.get(SUBMISSION["id"]).jotform_modified == "2026-10-24 10:00:00"


@pytest.mark.parametrize(
    "score,findings",
    [(79, [{"signal": "img_no_alt"}]), (100, [{"signal": "new_accessibility_issue"}])],
)
def test_accessibility_notification_retry_and_edited_submission(monkeypatch, tmp_path, score, findings):
    submission_id = SUBMISSION["id"]
    folder = tmp_path / submission_id
    folder.mkdir()
    generated = write_accessibility_audit(folder, "document", score, findings)
    metadata = {
        "id": submission_id,
        "submitter": {"name": "Author", "email": "author@example.com"},
        "fields": {"email": {"answer": "author@example.com"}},
        "files": generated,
        "generated": generated,
        "originals": ["document.docx"],
    }
    sub = dict(SUBMISSION, updated_at="2026-10-23 10:00:00")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [sub])
    monkeypatch.setattr(main, "save_submission", lambda _: metadata)
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    noco.record_url.return_value = "https://example.com/record"
    la.create_ticket.return_value = "ticket-1"
    la.update_ticket_details.side_effect = [RuntimeError("temporary failure"), None]
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    smtp = mock.MagicMock()
    smtp.__enter__.return_value.send_message.side_effect = [OSError("SMTP unavailable"), None, None]
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)

    main.poll()

    assert store.get(submission_id).jotform_modified == ""
    ticket_text = la.create_ticket.call_args.args[3]
    assert "Issue &amp; remediation" in ticket_text
    assert "was emailed" not in ticket_text
    assert smtp.__enter__.return_value.send_message.call_count == 1
    assert not store.has_step(submission_id, sub["updated_at"], "notification_sent")
    la.update_ticket_details.assert_not_called()

    main.poll()

    assert store.get(submission_id).jotform_modified == ""
    assert smtp.__enter__.return_value.send_message.call_count == 2

    (folder / "document_summary-report.html").write_text(
        "<p>Different regenerated summary</p>", encoding="utf-8"
    )
    noco.update_record.side_effect = [RuntimeError("status unavailable"), None]
    main.poll()

    assert store.get(submission_id).jotform_modified == ""
    assert smtp.__enter__.return_value.send_message.call_count == 2
    assert store.has_step(submission_id, sub["updated_at"], "notification_recorded")
    main.poll()

    assert store.get(submission_id).jotform_modified == sub["updated_at"]
    assert smtp.__enter__.return_value.send_message.call_count == 2
    assert la.update_ticket_details.call_count == 2
    assert "was emailed" in la.update_ticket_details.call_args.args[1]
    assert "Issue &amp; remediation" in la.update_ticket_details.call_args.args[1]
    assert "Different regenerated summary" not in la.update_ticket_details.call_args.args[1]
    noco.update_record.assert_any_call(
        "noco-1", {"Status": "Auto responded to submitter"}
    )
    la.create_ticket.assert_called_once()

    la.update_ticket_details.side_effect = None
    noco.update_record.side_effect = None
    sub["updated_at"] = "2026-10-24 10:00:00"
    main.poll()
    assert smtp.__enter__.return_value.send_message.call_count == 3
    assert store.get(submission_id).jotform_modified == sub["updated_at"]
    assert "was emailed" in la.update_ticket_details.call_args.args[1]
    assert "<hr>" in la.update_ticket_details.call_args.args[1]
    assert "October 24, 2026 at 10:00 AM" in la.update_ticket_details.call_args.args[1]
    la.create_ticket.assert_called_once()


def test_missing_source_notification_poll_and_retry(monkeypatch, tmp_path):
    submission_id = SUBMISSION["id"]
    folder = tmp_path / submission_id
    folder.mkdir()
    (folder / "document.pdf").write_bytes(b"pdf")
    (folder / "generated.md").write_text("generated", encoding="utf-8")
    metadata = {
        "id": submission_id,
        "submitter": {"name": "Author", "email": "author@example.com"},
        "fields": {"email": {"answer": "author@example.com"}},
        "files": ["document.pdf", "generated.md"],
        "generated": ["generated.md"],
        "originals": ["document.pdf"],
    }
    sub = dict(SUBMISSION, updated_at="2026-10-23 10:00:00")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [sub])
    monkeypatch.setattr(main, "save_submission", lambda _: metadata)
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    noco.record_url.return_value = "https://example.com/record"
    la.create_ticket.return_value = "ticket-1"
    la.update_ticket_details.side_effect = [RuntimeError("temporary failure"), None]
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    smtp = mock.MagicMock()
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *args, **kwargs: smtp)

    main.poll()

    sent = smtp.__enter__.return_value.send_message
    assert sent.call_count == 1
    message = sent.call_args.args[0]
    assert message["To"] == "author@example.com"
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert all(ext in body for ext in (".docx", ".tex", ".typ", ".md"))
    assert "https://albany.jotform.com/edit/" + submission_id in body
    assert not list(message.iter_attachments())
    assert store.get(submission_id).jotform_modified == ""
    assert "missing source file" in la.update_ticket_details.call_args.args[1]
    assert "Accessibility score" not in la.update_ticket_details.call_args.args[1]

    main.poll()

    assert sent.call_count == 1
    assert store.get(submission_id).jotform_modified == sub["updated_at"]
    noco.update_record.assert_any_call("noco-1", {"Status": "Auto responded to submitter"})

    metadata["originals"] = ["document.TEX"]
    sub["updated_at"] = "2026-10-24 10:00:00"
    la.update_ticket_details.side_effect = None
    main.poll()
    assert sent.call_count == 1
    assert store.get(submission_id).jotform_modified == sub["updated_at"]


def test_pending_notification_finishes_before_processing_new_edit(monkeypatch, tmp_path):
    submission_id = SUBMISSION["id"]
    old_modified = "2026-10-23 10:00:00"
    new_modified = "2026-10-24 10:00:00"
    folder = tmp_path / submission_id
    folder.mkdir()
    generated = write_accessibility_audit(folder, "document", 90, [])
    metadata = {
        "id": submission_id, "submitter": {"email": "author@example.com"},
        "fields": {}, "files": generated, "generated": generated, "originals": ["document.docx"],
    }
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    store.save_relationship(SyncState(
        jotform_id=submission_id, libanswers_ticket_id="ticket-1",
        nocodb_record_id="noco-1", local_directory=str(folder),
    ))
    store.prepare_notification(submission_id, old_modified, "ticket-1", "noco-1", "Original email details")
    store.mark_step(submission_id, old_modified, "notification_sent")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [dict(SUBMISSION, updated_at=new_modified)])
    monkeypatch.setattr(main, "save_submission", lambda _: metadata)
    send = mock.Mock()
    monkeypatch.setattr(main, "send_accessibility_notification", send)
    noco, la = mock.Mock(), mock.Mock()
    noco.record_url.return_value = "https://example.com/record"
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)

    main.poll()

    assert la.update_ticket_details.call_args_list[0].args == ("ticket-1", "Original email details")
    #assert "Accessibility score: 90/100" in la.update_ticket_details.call_args_list[1].args[1]
    noco.update_record.assert_any_call("noco-1", {"Status": "Auto responded to submitter"})
    assert store.get(submission_id).jotform_modified == new_modified
    send.assert_not_called()


def test_pending_notification_finishes_when_submission_not_in_poll(monkeypatch, tmp_path):
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    store.save_relationship(SyncState(
        jotform_id="99", libanswers_ticket_id="ticket-1", nocodb_record_id="noco-1",
    ))
    store.prepare_notification("99", "2026-10-23", "ticket-1", "noco-1", "Notification details")
    store.mark_step("99", "2026-10-23", "notification_sent")
    noco, la = mock.Mock(), mock.Mock()
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [])

    main.poll()

    la.update_ticket_details.assert_called_once_with("ticket-1", "Notification details")
    noco.update_record.assert_called_once_with("noco-1", {"Status": "Auto responded to submitter"})
    assert store.get("99").jotform_modified == "2026-10-23"
    assert store.pending_notification_ids() == []


def test_low_score_with_only_ignored_signals_is_added_to_ticket_without_email(monkeypatch, tmp_path):
    submission_id = SUBMISSION["id"]
    folder = tmp_path / submission_id
    folder.mkdir()
    generated = write_accessibility_audit(folder, "document", 20, [
        {"signal": "no_bypass"}, {"signal": "multi_h1"}, {"signal": "heading_quality"},
    ])
    metadata = {
        "id": submission_id,
        "submitter": {"email": "author@example.com"},
        "fields": {},
        "files": generated,
        "generated": generated,
        "originals": ["document.docx"],
    }
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [SUBMISSION])
    monkeypatch.setattr(main, "save_submission", lambda _: metadata)
    send = mock.Mock()
    monkeypatch.setattr(main, "send_accessibility_notification", send)
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    noco.record_url.return_value = "https://example.com/record"
    la.create_ticket.return_value = "ticket-1"
    monkeypatch.setattr(main, "_sync_store", SyncStateStore(str(tmp_path / "sync.sqlite3")))
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)

    main.poll()

    send.assert_not_called()
    la.update_ticket_details.assert_not_called()


def test_nocodb_record_kept_and_ticket_retried_when_ticket_fails(monkeypatch, tmp_path):
    store, noco, la = run_poll(monkeypatch, tmp_path, RuntimeError("404"))
    state = store.get(SUBMISSION["id"])
    assert state.nocodb_record_id == "noco-1"
    assert state.libanswers_ticket_id is None
    assert state.jotform_modified == ""

    la.create_ticket.side_effect = None
    la.create_ticket.return_value = "T-1"
    noco.find_by_submission_id.return_value = None
    main.poll()
    state = store.get(SUBMISSION["id"])
    assert noco.create_record.call_count == 1
    assert state.nocodb_record_id == "noco-1"
    assert state.libanswers_ticket_id == "T-1"
    assert state.jotform_modified == "2026-10-23 10:00:00"


def test_conversion_diagnostics_sync_preserves_staff_notes_and_deduplicates(monkeypatch):
    noco = mock.Mock()
    noco.get_record.return_value = {"fields": {"Errors": "Staff note"}}
    monkeypatch.setattr(main, "_nocodb_client", noco)
    diagnostic = "Conversion diagnostics (v1/conversion-warnings.txt):\n[WARNING] bad math"

    main.sync_nocodb("1", "3", {"Title": "Paper"}, diagnostic)
    errors = noco.update_record.call_args.args[1]["Errors"]
    assert errors == f"Staff note\n\n{diagnostic}"

    noco.get_record.return_value = {"fields": {"Errors": errors}}
    main.sync_nocodb("1", "3", {"Title": "Paper"}, diagnostic)
    assert "Errors" not in noco.update_record.call_args.args[1]

    noco.get_record.return_value = {"fields": {}}
    with pytest.raises(RuntimeError, match="Errors field"):
        main.sync_nocodb("1", "3", {}, diagnostic)


def test_poll_saves_and_syncs_pandoc_warnings_without_email(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [SUBMISSION])
    monkeypatch.setattr(main, "retry_jotform_request", lambda *args, **kwargs: SimpleNamespace(content=b"docx"))

    def convert(folder, name, reserved_pdf_names, language, title):
        (folder / "conversion-warnings.txt").write_text("[WARNING] bad math\n", encoding="utf-8")
        return ["conversion-warnings.txt"]

    monkeypatch.setattr(main, "convert_docx", convert)
    send = mock.Mock()
    monkeypatch.setattr(main, "send_accessibility_notification", send)
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    la.create_ticket.return_value = "ticket-1"
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)

    main.poll()

    path = tmp_path / SUBMISSION["id"] / "v1" / "conversion-warnings.txt"
    assert path.read_text(encoding="utf-8") == "[WARNING] bad math\n"
    assert "v1/conversion-warnings.txt" in noco.create_record.call_args.args[0]["Errors"]
    assert "[WARNING] bad math" in noco.create_record.call_args.args[0]["Errors"]
    assert store.get(SUBMISSION["id"]).jotform_modified == main.last_modified(SUBMISSION)
    send.assert_not_called()


def test_attachment_files_group_by_field(tmp_path):
    for n in ["a.docx", "a.pdf", "original.pdf", "a.html", "a.md",
              "a-accessibility-report.docx", "a_summary-report.html", "a.json"]:
        (tmp_path / n).write_text("x")
    meta = {
        "originals": ["a.docx", "original.pdf"],
        "generated": ["a.html", "a.md", "a.pdf", "missing.pdf", "a.json",
                      "a-accessibility-report.docx", "a_summary-report.html"],
    }
    got = {k: [p.name for p in v] for k, v in main.attachment_files(tmp_path, meta).items()}
    assert got == {
        "Original File": ["a.docx", "original.pdf"],
        "Display HTML": ["a.html"],
        "Markdown": ["a.md"],
        "PDF": ["a.pdf"],
        "Accessibility report": ["a-accessibility-report.docx"],
    }


def test_missing_generated_pdf_clears_existing_pdf_attachment(tmp_path):
    (tmp_path / "original.pdf").write_bytes(b"original")
    attachments = main.attachment_files(tmp_path, {
        "originals": ["original.pdf"], "generated": ["missing.pdf"],
    })
    assert attachments["PDF"] == []


def test_poll_uploads_generated_pdf_to_pdf_field(monkeypatch, tmp_path):
    store, noco, _ = run_poll(monkeypatch, tmp_path, "T-1")

    def convert(folder, name, reserved_pdf_names, language, title):
        (folder / "some_document.pdf").write_bytes(b"%PDF-1.7\ngenerated")
        return ["some_document.pdf"]

    monkeypatch.setattr(main, "convert_docx", convert)
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: SimpleNamespace(
        content=b"changed", status_code=200, raise_for_status=lambda: None,
    ))
    monkeypatch.setattr(main, "fetch_submissions", lambda: [
        dict(SUBMISSION, updated_at="2026-10-24 10:00:00")
    ])
    main.poll()

    noco.replace_attachments.assert_any_call(
        "noco-1", "PDF", [tmp_path / SUBMISSION["id"] / "v2" / "some_document.pdf"],
    )
    assert store.get(SUBMISSION["id"]).jotform_modified == "2026-10-24 10:00:00"


def test_status_is_initial_for_new_and_updated_for_edits(monkeypatch, tmp_path):
    store, noco, la = run_poll(monkeypatch, tmp_path, "T-1")
    assert noco.create_record.call_args.args[0]["Status"] == "Inital submission"
    assert noco.create_record.call_args.args[0]["Stage"] == "1-Submission"
    edited = dict(SUBMISSION, updated_at="2026-10-24 10:00:00")
    monkeypatch.setattr(main, "fetch_submissions", lambda: [edited])
    main.poll()
    assert noco.update_record.call_args.args[1]["Status"] == "Updated submission"
    assert noco.update_record.call_args.args[1]["Stage"] == "1-Submission"


def test_poll_excludes_failed_submissions_from_workflow(monkeypatch, tmp_path):
    store = SyncStateStore(str(tmp_path / "s.sqlite3"))
    noco = mock.Mock()
    workflow = mock.Mock()
    workflow.poll.return_value = 0
    monkeypatch.setattr(main, "StageWorkflow", mock.Mock(return_value=workflow))
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", mock.Mock())
    monkeypatch.setattr(main, "fetch_submissions", lambda: [SUBMISSION])
    monkeypatch.setattr(main, "save_submission", mock.Mock(side_effect=RuntimeError("failed")))

    main.poll()

    workflow.poll.assert_called_once_with(excluded_ids={SUBMISSION["id"]})


def test_poll_counts_workflow_failures(monkeypatch, tmp_path, caplog):
    store = SyncStateStore(str(tmp_path / "s.sqlite3"))
    noco = mock.Mock()
    workflow = mock.Mock()
    workflow.poll.return_value = 1
    monkeypatch.setattr(main, "StageWorkflow", mock.Mock(return_value=workflow))
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", mock.Mock())
    monkeypatch.setattr(main, "fetch_submissions", lambda: [])
    with caplog.at_level("INFO", logger="ir_submissions"):
        main.poll()
    summary = next(record for record in caplog.records if record.message == "Poll cycle completed")
    assert summary.failed == 1


def test_ticket_not_attempted_when_nocodb_fails(monkeypatch, tmp_path):
    sub = dict(SUBMISSION)
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [sub])
    monkeypatch.setattr(main, "convert_docx", mock.Mock(return_value=[]))
    get = mock.Mock()
    get.return_value.content = b"x"
    monkeypatch.setattr(main.requests, "get", get)
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.side_effect = RuntimeError("down")
    monkeypatch.setattr(main, "_sync_store", SyncStateStore(str(tmp_path / "s.sqlite3")))
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    main.poll()
    la.create_ticket.assert_not_called()


def test_libanswers_ticket_reference_falls_back_to_ticket_url():
    client = libanswers_client()
    url = "https://albany.libanswers.com/admin/ticket?qid=1"
    client.session.request = mock.Mock(
        side_effect=[
            Response(200, {"access_token": "t", "expires_in": 3600}),
            Response(200, {"ticketUrl": url, "claimed": False, "isShared": False}),
        ]
    )
    assert client.create_ticket("A", "a@albany.edu", "S", "D") == url


def test_dropdown_placeholder_clears_field(saved):
    metadata = dict(saved.meta)
    metadata["fields"] = dict(saved.meta["fields"])
    metadata["fields"]["program"] = {"answer": "Please Select"}
    fields = map_submitter_and_generated(metadata, [])
    assert fields["Program"] is None
    assert "Embargo Period" not in fields


def test_invalid_select_option_is_blanked_and_retried(monkeypatch):
    client = NocoDBClient("https://nocodb.example", "token", "base", "table", "v3")
    body = (
        '{"message":"Invalid option(s) \\"Nope\\" provided for column \\"Program\\"",'
        '"error":"INVALID_VALUE_FOR_FIELD"}'
    )
    client.session.request = mock.Mock(
        side_effect=[
            Response(422, text=body),
            Response(200, {"records": [{"id": 5}]}),
        ]
    )
    assert client.create_record({"Title": "T", "Program": "Nope"}) == "5"
    sent = client.session.request.call_args_list[1].kwargs["json"]
    assert sent == [{"fields": {"Title": "T", "Program": None}}]


def test_invalid_select_option_preserves_original_answer_on_disk(monkeypatch, tmp_path):
    monkeypatch.setenv("NOCODB_DROP_INVALID_OPTIONS", "false")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "convert_docx", mock.Mock(return_value=[]))
    response = mock.Mock(content=b"docx")
    monkeypatch.setattr(main, "retry_jotform_request", mock.Mock(return_value=response))
    submission = dict(SUBMISSION)
    submission["answers"] = dict(SUBMISSION["answers"])
    submission["answers"]["91"] = {
        "name": "program", "order": "6", "type": "control_dropdown",
        "text": "Program", "answer": "Nope",
    }
    metadata = main.save_submission(submission)
    fields = map_submitter_and_generated(metadata, metadata["files"])
    client = NocoDBClient("https://nocodb.example", "token", "base", "table", "v3")
    body = (
        '{"message":"Invalid option(s) \\"Nope\\" provided for column \\"Program\\"",'
        '"error":"INVALID_VALUE_FOR_FIELD"}'
    )
    client.session.request = mock.Mock(side_effect=[
        Response(422, text=body), Response(200, {"records": [{"id": 5}]})
    ])
    assert client.create_record(fields) == "5"
    assert client.session.request.call_args_list[1].kwargs["json"][0]["fields"]["Program"] is None
    assert fields["Program"] == "Nope"
    saved = yaml.safe_load((tmp_path / submission["id"] / "metadata.yml").read_text(encoding="utf-8"))
    assert saved["fields"]["program"]["answer"] == "Nope"


def test_automatic_notification_status_is_never_silently_cleared():
    client = NocoDBClient("https://nocodb.example", "token", "base", "table", "v3")
    body = (
        '{"message":"Invalid option(s) \\"Auto responded to submitter\\" provided for column \\"Status\\"",'
        '"error":"INVALID_VALUE_FOR_FIELD"}'
    )
    client.session.request = mock.Mock(return_value=Response(422, text=body))
    with pytest.raises(PermanentHttpError):
        client.update_record("1", {"Status": "Auto responded to submitter"})
    assert client.session.request.call_count == 1


def test_conversion_errors_are_never_silently_cleared():
    client = NocoDBClient("https://nocodb.example", "token", "base", "table", "v3")
    body = '{"message":"Invalid value for column \\"Errors\\"","error":"INVALID_VALUE_FOR_FIELD"}'
    client.session.request = mock.Mock(return_value=Response(422, text=body))
    with pytest.raises(PermanentHttpError):
        client.update_record("1", {"Errors": "Pandoc warning"})
    assert client.session.request.call_count == 1


def test_libanswers_expired_token_is_refetched():
    client = libanswers_client()
    client._token = "old-token"
    client._expires_at = 0
    client.session.request = mock.Mock(
        side_effect=[
            Response(200, {"access_token": "new-token", "expires_in": 3600}),
            Response(200, {"ticket_id": "456"}),
        ]
    )
    assert client.create_ticket("Author", "author@example.com", "Subject", "Summary") == "456"
    assert client.session.request.call_args_list[0].args[0:2] == (
        "POST",
        "https://albany.libanswers.com/api/1.1/oauth/token",
    )


def test_nocodb_create_and_update():
    client = NocoDBClient("https://nocodb.example", "token", "base", "table", "v3")
    client.session.request = mock.Mock(
        side_effect=[
            Response(200, {"records": [{"id": "noco-1", "fields": {"submission_id": "6685038722716703962"}}]}),
            Response(200, {}),
        ]
    )
    record_id = client.create_record({"submission_id": "6685038722716703962", "Title": "Title"})
    client.update_record(record_id, {"Title": "Updated"})
    assert record_id == "noco-1"
    assert client.session.request.call_count == 2
    create_call = client.session.request.call_args_list[0]
    assert create_call.args[0:2] == (
        "POST",
        "https://nocodb.example/api/v3/data/base/table/records",
    )
    assert create_call.kwargs["json"] == [
        {"fields": {"submission_id": "6685038722716703962", "Title": "Title"}}
    ]
    update_call = client.session.request.call_args_list[1]
    assert update_call.args[0:2] == (
        "PATCH",
        "https://nocodb.example/api/v3/data/base/table/records",
    )
    assert update_call.kwargs["json"] == [{"id": "noco-1", "fields": {"Title": "Updated"}}]


def test_stale_nocodb_record_id_falls_back_to_lookup_and_create(monkeypatch):
    noco = mock.Mock()
    noco.update_record.side_effect = PermanentHttpError("gone", status_code=404)
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "new-7"
    monkeypatch.setattr(main, "_nocodb_client", noco)
    assert main.sync_nocodb("1", "3", {"Title": "t"}) == "new-7"
    noco.create_record.assert_called_once()


def test_non_404_nocodb_update_error_is_not_swallowed(monkeypatch):
    noco = mock.Mock()
    noco.update_record.side_effect = PermanentHttpError("denied", status_code=401)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    with pytest.raises(PermanentHttpError):
        main.sync_nocodb("1", "3", {})
    noco.create_record.assert_not_called()


def test_nocodb_find_reuses_existing_record():
    client = NocoDBClient("https://nocodb.example", "token", "base", "table", "v3")
    client.session.request = mock.Mock(return_value=Response(200, {"list": [{"Id": "noco-9"}]}))
    assert client.find_by_submission_id("6685038722716703962") == "noco-9"
    request = client.session.request.call_args
    assert request.kwargs["params"]["where"] == "(Submission ID,eq,6685038722716703962)"


def test_exact_nocodb_field_names_and_accessibility_attestations(saved):
    fields = map_submitter_and_generated(saved.meta, saved.meta["files"])
    assert fields["Submission ID"] == "6685038722716703962"
    assert fields["Author Name"] == "An Author"
    assert fields["Email"] == "test@albany.edu"
    assert fields["Title"] == "My fancy dancy paper"
    assert fields["Lists are properly formatted"] is True
    assert fields["Tables are only used for data, not layout"] is True


def test_author_name_maps_from_scalar_fullname_field(saved):
    metadata = dict(saved.meta)
    metadata["fields"] = dict(saved.meta["fields"])
    metadata["fields"]["fullName"] = {"answer": "Alyssa Panetta"}
    assert map_submitter_and_generated(metadata, [])["Author Name"] == "Alyssa Panetta"


def test_submission_kind_new_updated_and_unchanged():
    state = SyncState(jotform_id="1", jotform_modified="2026-10-22 14:44:33")
    assert main.submission_kind(None, None, "2026-10-22 14:44:33") == "new"
    assert main.submission_kind(state, "2026-10-22 14:44:33", "2026-10-23 14:44:33") == "updated"
    assert main.submission_kind(state, "2026-10-22 14:44:33", "2026-10-22 14:44:33") == "unchanged"


def test_staff_managed_nocodb_fields_are_not_mapped(saved):
    fields = map_submitter_and_generated(saved.meta, saved.meta["files"])
    assert not (STAFF_MANAGED_FIELDS & set(fields))


def test_sync_state_partial_retry_reuses_ticket(tmp_path):
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    state = SyncState(
        jotform_id="6685038722716703962",
        libanswers_ticket_id="123",
        local_directory=str(tmp_path),
        jotform_modified="",
    )
    store.save_relationship(state)
    reloaded = store.get("6685038722716703962")
    assert reloaded.libanswers_ticket_id == "123"
    assert reloaded.nocodb_record_id is None


def test_http_timeout_retries_then_succeeds(monkeypatch):
    session = mock.Mock()
    session.request = mock.Mock(
        side_effect=[requests.Timeout("timeout"), Response(200, {"ok": True})]
    )
    monkeypatch.setattr("integrations.time.sleep", mock.Mock())
    response = request_with_retry("GET", "https://example.test", session=session)
    assert response.status_code == 200
    assert session.request.call_count == 2


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_transient_http_statuses_are_bounded(monkeypatch, status):
    session = mock.Mock()
    session.request = mock.Mock(return_value=Response(status, text="failure"))
    monkeypatch.setattr("integrations.time.sleep", mock.Mock())
    with pytest.raises(Exception):
        request_with_retry("GET", "https://example.test", session=session, max_attempts=3)
    assert session.request.call_count == 3


def test_permanent_4xx_is_not_retried():
    session = mock.Mock()
    session.request = mock.Mock(return_value=Response(401, text="invalid token"))
    with pytest.raises(PermanentHttpError):
        request_with_retry("GET", "https://example.test", session=session)
    assert session.request.call_count == 1


def test_credentials_and_tokens_are_not_in_logs(caplog):
    client = libanswers_client()
    client.session.request = mock.Mock(
        return_value=Response(200, {"access_token": "do-not-log-token", "expires_in": 3600})
    )
    client._get_token()
    log_text = caplog.text
    assert "client-secret" not in log_text
    assert "do-not-log-token" not in log_text


def test_event_history_is_append_only_deduplicated_and_cli_readable(tmp_path, capsys):
    from state_store import event, main as state_main
    path = str(tmp_path / "sync.sqlite3")
    store = SyncStateStore(path)
    store.record_event("1", event("submission_received", {"files": {"a": "h"}}, dedupe_key="v1"))
    store.record_event("1", event("submission_received", dedupe_key="v1"))
    store.mark_step("1", "v1", "ticket_prepared", [event("ticket_created", {"ticket_id": "t"})])
    store.record_failure("1", "submission_processing_failed", RuntimeError("boom"))
    store.record_failure("1", "submission_processing_failed", RuntimeError("boom"))
    store.record_recovery("1", "submission_processing_recovered")
    store.record_recovery("1", "submission_processing_recovered")

    assert [e["event_type"] for e in store.events("1")] == [
        "submission_received", "ticket_created",
        "submission_processing_failed", "submission_processing_recovered",
    ]
    with sqlite3.connect(path) as db:
        for statement in ("UPDATE submission_events SET event_type = 'x'", "DELETE FROM submission_events"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                db.execute(statement)

    assert state_main(["history", "1", "--db", path]) == 0
    output = capsys.readouterr().out.splitlines()
    assert len(output) == 4 and "ticket_created" in output[1] and "[observed]" in output[1]


def test_poll_records_history_and_keeps_it_after_state_changes(monkeypatch, tmp_path):
    submission_id = SUBMISSION["id"]
    folder = tmp_path / submission_id
    folder.mkdir()
    (folder / "document.pdf").write_bytes(b"pdf")
    metadata = {
        "id": submission_id, "submitter": {"name": "A", "email": "a@example.com"},
        "fields": {}, "files": ["document.pdf"], "generated": [], "originals": ["document.pdf"],
    }
    sub = dict(SUBMISSION, updated_at="2026-10-23 10:00:00")
    monkeypatch.setattr(main, "OUT_DIR", tmp_path)
    monkeypatch.setattr(main, "fetch_submissions", lambda: [sub])
    monkeypatch.setattr(main, "save_submission", lambda _: metadata)
    store = SyncStateStore(str(tmp_path / "sync.sqlite3"))
    noco, la = mock.Mock(), mock.Mock()
    noco.find_by_submission_id.return_value = None
    noco.create_record.return_value = "noco-1"
    noco.record_url.return_value = "https://example.com/record"
    la.create_ticket.side_effect = [RuntimeError("down"), RuntimeError("down"), "ticket-1"]
    monkeypatch.setattr(main, "_sync_store", store)
    monkeypatch.setattr(main, "_nocodb_client", noco)
    monkeypatch.setattr(main, "_libanswers_client", la)
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *a, **k: mock.MagicMock())

    for _ in range(3):
        main.poll()

    kinds = [e["event_type"] for e in store.events(submission_id)]
    assert kinds.count("submission_received") == 1
    assert kinds.count("accessibility_audit_completed") == 1
    assert kinds.count("nocodb_record_synced") == 1
    assert kinds.count("submission_processing_failed") == 1
    assert kinds.count("ticket_created") == 1
    assert kinds[-1] == "submission_processing_recovered"
    received = store.events(submission_id)[0]["details"]["files"]
    assert received == {"document.pdf": __import__("hashlib").sha256(b"pdf").hexdigest()}


def test_sanitize_html_keeps_academic_content_and_removes_active_content():
    raw = (
        '<html onload="x()"><head><title>A &amp; B</title><style>p{}</style>'
        '<script>alert(1)</script></head><body onload="x()">'
        '<h1 id="t">Title</h1><script>alert(1)</script>'
        '<p style="x" onclick="x()">Text <a href="javascript:alert(1)">bad</a> '
        '<a href="https://example.org">good</a> <a href="#note">note</a></p>'
        '<iframe src="https://evil.example"></iframe><form action="/x"><input></form>'
        '<img src="data:image/png;base64,AAAA" alt="ok" onerror="x()">'
        '<img src="data:image/svg+xml;base64,AAAA"><img src="https://evil.example/t.png">'
        '<math display="block"><mi>x</mi><mo>=</mo><mn>1</mn></math>'
        '<table><tr><td colspan="2">cell</td></tr></table></body></html>'
    )
    result = conversion.sanitize_html(raw, "en")

    assert '<html lang="en">' in result and "<title>A &amp; B</title>" in result
    for forbidden in ("onload", "onclick", "onerror", "script", "alert", "iframe", "<form",
                      "<input", "javascript:", "svg", "evil.example", 'style="'):
        assert forbidden not in result
    for kept in ('<h1 id="t">', 'href="https://example.org"', 'href="#note"',
                 'src="data:image/png;base64,AAAA"', "<math", "<mi>x</mi>", 'colspan="2"'):
        assert kept in result


def test_sanitize_html_preserves_static_svg_without_active_or_external_content():
    raw = (
        '<svg alt="Diagram" viewBox="0 0 10 10" style="width: 10px; height: 20px" onload="alert(1)">'
        '<defs><clipPath id="clip"><path d="M0 0L10 10"/></clipPath></defs>'
        '<g clip-path="url(#clip)"><image xlink:href="data:image/png;base64,AAAA"/>'
        '<path fill="url(https://evil.example/x)" d="M1 1L2 2"/></g>'
        '<image href="https://evil.example/x"/><foreignObject><iframe src="https://evil.example"/>'
        '</foreignObject><script>alert(1)</script></svg>'
    )
    result = conversion.sanitize_html(raw)
    assert '<svg' in result and '<clipPath id="clip">' in result
    assert 'xlink:href="data:image/png;base64,AAAA"' in result
    assert 'clip-path="url(#clip)"' in result
    assert 'aria-label="Diagram"' in result and 'role="img"' in result
    assert "width:10px;height:20px" in result
    assert "evil.example" not in result and "onload" not in result
    assert "foreignObject" not in result and "script" not in result
