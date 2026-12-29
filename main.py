import json
import html
import hashlib
import logging
import math
import mimetypes
import os
import re
import shutil
import smtplib
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from string import Template
from typing import Optional
from urllib.parse import unquote, urlparse

import requests
import pycountry
import yaml

from config import Config
from filenames import generated_stem
from workflow import SUBMISSION_STAGE, StageWorkflow
from integrations import LibAnswersClient, NocoDBClient, PermanentHttpError
from logging_config import log_level
from mapper import get_field_answer, map_submitter_and_generated
from sandbox_client import run_conversion
from state_store import SyncState, SyncStateStore, event
from accessibility_report_summary import IGNORED_SIGNALS

API_KEY = os.environ["JOTFORM_API_KEY"]
FORM_ID = os.environ["JOTFORM_FORM_ID"]
API_URL = os.environ.get("JOTFORM_API_URL", "https://api.jotform.com")
OUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data"))
INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "300"))

SMTP_HOST = os.environ.get("SMTP_HOST", "localhost")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
# Must match the NocoDB Status select options exactly.
STATUS_INITIAL = "Inital submission"
STATUS_UPDATED = "Updated submission"
STATUS_AUTO_RESPONDED = "Auto responded to submitter"
MAIL_FROM = os.environ["MAIL_FROM"]

log = logging.getLogger("ir_submissions")

_sync_store = None
_libanswers_client = None
_nocodb_client = None

# Form elements that hold no submitted data
LAYOUT_TYPES = {
    "control_head", "control_pagebreak", "control_button", "control_captcha",
    "control_text",
}

SOURCE_EXTENSIONS = {".docx", ".tex", ".typ", ".md"}


@dataclass(frozen=True)
class AccessibilityReport:
    filename: str
    score: Optional[float]
    summary: str
    attachment: Path
    failed: bool
    summary_html: str = ""

class SummaryTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.link = None
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "ul":
            self.depth += 1
        elif tag == "li":
            self.parts.append("\n" + "  " * max(self.depth - 1, 0) + "- ")
        elif tag in ("p", "h2", "h3", "br"):
            self.parts.append("\n")
        elif tag == "a":
            self.link = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            self.parts.append(f" ({self.link})")
            self.link = None
        if tag == "ul":
            self.depth = max(self.depth - 1, 0)
        if tag in ("li", "p", "h2", "h3"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)

    def text(self):
        # Keep leading indentation so nested bullets stay nested.
        return "\n".join(line.rstrip() for line in "".join(self.parts).splitlines() if line.strip())


def summary_text(summary_html):
    parser = SummaryTextParser()
    parser.feed(summary_html)
    parser.close()
    return parser.text()


def edit_submission_url(submission_id):
    edit_base = os.environ.get("JOTFORM_EDIT_URL_BASE", "https://albany.jotform.com/edit").rstrip("/")
    return f"{edit_base}/{submission_id}"


def missing_source_file(metadata):
    return not any(
        Path(name).suffix.lower() in SOURCE_EXTENSIONS
        for name in (metadata.get("originals") or [])
    )


def accessibility_reports(folder, metadata, audit_failures=None):
    """Read each generated audit and its matching summary and full report."""
    reports = []
    generated = set(metadata.get("generated") or [])
    for name in sorted(generated):
        if not name.endswith(".json"):
            continue
        try:
            path = folder / name
            summary_name = Path(name).with_name(f"{path.stem}_summary-report.html").as_posix()
            report_name = Path(name).with_name(f"{path.stem}-accessibility-report.docx").as_posix()
            if summary_name not in generated or report_name not in generated:
                raise RuntimeError(f"Incomplete accessibility reports for {name}")
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError(f"Invalid accessibility audit in {name}")
            score = data.get("score")
            if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) or not 0 <= score <= 100:
                log.warning("Invalid or missing accessibility score in %s", name)
                score = None
            findings = data.get("findings")
            if not isinstance(findings, list) or not all(
                isinstance(item, dict)
                and isinstance(item.get("signal"), str)
                and item["signal"].strip()
                for item in findings
            ):
                raise ValueError(f"Invalid accessibility findings in {name}")
            summary_path = folder / summary_name
            attachment = folder / report_name
            summary = summary_path.read_text(encoding="utf-8")
            if not summary.strip() or not attachment.is_file():
                raise RuntimeError(f"Incomplete accessibility reports for {name}")
            failed = any(item["signal"] not in IGNORED_SIGNALS for item in findings)
            reports.append(AccessibilityReport(
                name, score, summary_text(summary), attachment, failed, summary.strip()
            ))
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            if audit_failures is None:
                raise
            message = f"Accessibility report was not generated or is invalid for {name}; manual review is required. {exc}"
            log.warning("%s", message)
            audit_failures.append(message)
    return reports


def report_details_html(reports):
    """Same content as report_details, keeping the summary's nested lists."""
    return "\n".join(
        f"{report.summary_html or html.escape(report.summary).replace(chr(10), '<br>')}"
        for report in reports
    )


def report_details(reports):
    return "\n\n".join(
        f"{report.summary}"
        for report in reports
    )


def render_notification_template(
    template, values, required_placeholders=("edit_url", "accessibility_summary")
):
    subject, separator, body = template.partition("\n\n")
    if not separator or not subject.startswith("Subject: ") or "\n" in subject:
        raise ValueError("Accessibility notification template must start with a Subject line and a blank line")
    placeholders = {
        match.group("named") or match.group("braced")
        for match in Template.pattern.finditer(body)
    }
    if not set(required_placeholders) <= placeholders:
        raise ValueError(
            "Notification template is missing required body placeholders: "
            + ", ".join(sorted(set(required_placeholders) - placeholders))
        )
    rendered_subject = Template(subject[len("Subject: "):]).substitute(values).strip()
    if not rendered_subject:
        raise ValueError("Accessibility notification template subject cannot be empty")
    return rendered_subject, Template(body).substitute(values)


class _HtmlToText(HTMLParser):
    """Turns an email HTML template into plain text, keeping $placeholders intact."""
    BLOCKS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "blockquote"}

    def __init__(self):
        super().__init__()
        self.title, self.parts = "", []
        self.in_title = self.in_head = False
        self.link = None

    def _break(self, count):
        text = "".join(self.parts).rstrip(" ")
        if text and not text.endswith("\n" * count):
            self.parts = [text.rstrip("\n") + "\n" * count]

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        elif tag == "head":
            self.in_head = True
        elif tag in self.BLOCKS:
            self._break(2)
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self._break(1)
            self.parts.append("- ")
        elif tag == "a":
            self.link = [dict(attrs).get("href"), len(self.parts)]

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag == "head":
            self.in_head = False
        elif tag in self.BLOCKS:
            self._break(2)
        elif tag == "a" and self.link:
            href, start = self.link
            label = "".join(self.parts[start:]).strip()
            if href and href != label and not href.startswith("#"):
                self.parts.append(f" ({href})")
            self.link = None

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.in_head:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_template_to_text_template(html_template):
    """Build the 'Subject: ...' text template from the HTML one (single source of truth)."""
    parser = _HtmlToText()
    parser.feed(html_template)
    body = re.sub(r"[ \t]*\n[ \t]*", "\n", "".join(parser.parts)).strip()
    return f"Subject: {' '.join(parser.title.split())}\n\n{body}\n"


def render_notification_email(template_path, values, required_placeholders=("edit_url", "accessibility_summary"),
                              html_values=None):
    """Return (subject, text body, html body) from one HTML template file.

    html_values are trusted, already-escaped HTML fragments that replace the escaped
    plain value in the HTML part only.
    """
    html_template = template_path.read_text(encoding="utf-8")
    subject, body = render_notification_template(
        html_template_to_text_template(html_template), values, required_placeholders
    )
    escaped = {
        key: html.escape(str(value)).replace("\n", "<br>\n")
        for key, value in values.items()
    }
    escaped.update(html_values or {})
    return subject, body, Template(html_template).substitute(escaped)


def set_message_body(msg, body, html_body):
    msg.set_content(body)
    msg.add_alternative(html_body, subtype="html")


def send_accessibility_notification(submission_id, fields, reports, missing_source=False):
    recipient = str(fields.get("Email") or "").strip()
    if not recipient:
        raise ValueError("Cannot send accessibility notification: submitter email is missing")
    template_name = (
        "missing_source_notification.html" if missing_source
        else "accessibility_notification.html"
    )
    template_path = Path(__file__).parent / "templates" / template_name
    values = {
        "submitter_name": fields.get("Author Name") or "submitter",
        "submission_id": submission_id,
        "edit_url": edit_submission_url(submission_id),
        "accessibility_summary": report_details(reports),
    }
    subject, body, html_body = render_notification_email(
        template_path,
        values,
        required_placeholders=("edit_url",) if missing_source else ("edit_url", "accessibility_summary"),
        html_values={"accessibility_summary": report_details_html(reports)},
    )
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = recipient
    msg["Subject"] = subject
    set_message_body(msg, body, html_body)
    for report in (() if missing_source else reports):
        msg.add_attachment(
            report.attachment.read_bytes(),
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=report.attachment.name,
        )
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as smtp:
        smtp.send_message(msg)


def send_approval_notification(submission_id, fields, attachments, warnings):
    recipient = str(fields.get("Email") or "").strip()
    if not recipient:
        raise ValueError("Cannot send approval notification: submitter email is missing")
    html_files = [file for file in attachments.get("Display HTML", [])
                  if Path(file["name"]).suffix.lower() in {".html", ".htm"}]
    pdf_files = [file for file in attachments.get("PDF", [])
                 if Path(file["name"]).suffix.lower() == ".pdf"]
    if not html_files or not pdf_files:
        raise RuntimeError("Cannot send approval notification: HTML and PDF attachments are required")

    template_path = Path(__file__).parent / "templates" / "approval_notification.html"
    warning_text = ""
    if warnings:
        warning_text = (
            "The following warnings were noted during the conversion process:\n\n" + warnings
            + "\n\nIf you notice issues with the math conversion, you may resubmit "
              "a corrected document using the edit link."
        )
    values = {"submitter_name": fields.get("Author Name") or "submitter",
              "submission_id": submission_id,
              "edit_url": edit_submission_url(submission_id),
              "conversion_warnings": warning_text}
    subject, body, html_body = render_notification_email(
        template_path, values, required_placeholders=("edit_url", "conversion_warnings"),
    )
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = recipient
    msg["Subject"] = subject
    set_message_body(msg, body, html_body)
    for file in html_files + pdf_files:
        content_type = mimetypes.guess_type(file["name"])[0] or "application/octet-stream"
        maintype, subtype = content_type.split("/", 1)
        msg.add_attachment(file["content"], maintype=maintype, subtype=subtype, filename=file["name"])
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as smtp:
        refused = smtp.send_message(msg)
        if refused:
            raise RuntimeError("SMTP relay refused the approval notification recipient")


def fetch_submissions():
    submission_url = f"{API_URL}/form/{FORM_ID}/submissions"
    r = retry_jotform_request(
        "GET",
        submission_url,
        params={"apiKey": API_KEY, "limit": 100, "orderby": "created_at"},
        timeout=60,
    )
    r.raise_for_status()
    #set up multiple logging levels here
    #print (r.json()["content"])
    return r.json()["content"]


def is_url(value):
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def retry_jotform_request(method, url, *, params=None, timeout=60, max_attempts=4):
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.get(url, params=params, timeout=timeout)
        except requests.Timeout:
            if attempt == max_attempts:
                raise
            delay = 2 ** (attempt - 1)
            log.warning("Retrying Jotform timeout in %ss attempt=%d", delay, attempt)
            time.sleep(delay)
            continue
        status_code = getattr(response, "status_code", 200)
        if not isinstance(status_code, int):
            status_code = 200
        if status_code in (429,) or status_code >= 500:
            if attempt == max_attempts:
                response.raise_for_status()
            delay = 2 ** (attempt - 1)
            log.warning(
                "Retrying Jotform transient HTTP %d in %ss attempt=%d",
                status_code,
                delay,
                attempt,
            )
            time.sleep(delay)
            continue
        if 400 <= status_code < 500:
            raise RuntimeError(f"Jotform permanent HTTP {status_code}")
        response.raise_for_status()
        return response
    raise RuntimeError("Jotform HTTP retry attempts exhausted")

def language_tag(value):
    if value is None or value == "" or (isinstance(value, str) and value.strip().lower() == "please select"):
        return None
    if not isinstance(value, str):
        log.warning("Cannot use non-text submission language for HTML conversion")
        return None
    value = value.strip()
    if not value:
        return None
    parts = value.split("-") if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", value) else [value]
    try:
        language = pycountry.languages.lookup(parts[0])
    except LookupError:
        log.warning("Unrecognized submission language %r; HTML language not set from the form", value)
        return None
    code = getattr(language, "alpha_2", language.alpha_3)
    return "-".join([code, *parts[1:]])


def convert_docx(folder, name, reserved_pdf_names=(), language=None, title=None):
    """Convert in a sandboxed container via the host launcher; return created filenames."""
    return run_conversion(
        folder, name, reserved_pdf_names, language, title,
        jobs_dir=os.environ.get("CONVERSION_JOBS_DIR", "/jobs"),
        wait_seconds=int(os.environ.get("CONVERSION_WAIT_SECONDS", "2700")),
    )


def write_yaml_atomic(path, data):
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
    os.replace(temporary, path)


def create_upload_version(folder, number, data):
    version_folder = folder / f"v{number}"
    with tempfile.TemporaryDirectory(prefix=".version-", dir=folder) as temporary:
        staged = Path(temporary) / version_folder.name
        staged.mkdir()
        write_yaml_atomic(staged / "version.yml", data)
        os.rename(staged, version_folder)
    return version_folder


def save_upload_versions(folder, urls, language, title, previous):
    """Keep one directory per distinct upload, including incomplete conversion retries."""
    versions = []
    for path in folder.iterdir():
        if path.is_dir() and re.fullmatch(r"v[1-9][0-9]*", path.name):
            manifest = path / "version.yml"
            if not manifest.is_file():
                raise RuntimeError(f"Missing upload version manifest: {manifest}")
            with open(manifest, encoding="utf-8") as f:
                data = yaml.safe_load(f)
            if not isinstance(data, dict):
                raise RuntimeError(f"Invalid upload version manifest: {manifest}")
            versions.append((int(path.name[1:]), path, data))
    versions.sort(key=lambda version: version[0])

    # Preserve pre-versioning files before processing an edit that may have removed them.
    legacy_urls = {}
    for field in (previous.get("fields") or {}).values():
        if field.get("type") == "control_fileupload":
            value = field.get("answer")
            for url in value if isinstance(value, list) else [value]:
                if is_url(url):
                    legacy_urls[Path(unquote(urlparse(url).path)).name] = url
    legacy_generated = previous.get("generated") or []
    legacy_language = language_tag(((previous.get("fields") or {}).get("language") or {}).get("answer"))
    for name in reversed(previous.get("originals") or []):
        source = folder / name
        if Path(name).name != name:
            continue
        if name.casefold() in ("version.yml", "version.yml.tmp"):
            raise ValueError(f"Legacy upload filename conflicts with version metadata: {name}")
        if not source.is_file():
            log.warning("Legacy upload no longer exists on disk: %s", source)
            continue
        url = legacy_urls.get(name, "")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        match = next(
            (item for item in versions
             if item[2].get("url") == url and item[2].get("sha256") == digest),
            None,
        )
        if match and match[2].get("complete"):
            continue
        if match:
            _, version_folder, data = match
        else:
            number = versions[-1][0] + 1 if versions else 1
            data = {"url": url, "sha256": digest, "original": name, "complete": False}
            version_folder = create_upload_version(folder, number, data)
            versions.append((number, version_folder, data))
        shutil.copyfile(source, version_folder / name)
        stem = Path(name).stem
        expected = {
            f"{stem}.html", f"{stem}.md", f"{stem}.pdf", f"{stem}.json",
            f"{stem}-accessibility-report.docx", f"{stem}_summary-report.html",
        }
        generated = [
            item for item in legacy_generated
            if name.lower().endswith(".docx")
            and (item in expected or re.fullmatch(re.escape(stem) + r"-converted(?:-[0-9]+)?\.pdf", item))
            and (folder / item).is_file()
        ]
        for item in generated:
            shutil.copyfile(folder / item, version_folder / item)
        data.update({"generated": generated, "language": legacy_language, "complete": True})
        write_yaml_atomic(version_folder / "version.yml", data)
    current = None
    # Jotform returns the newest file first. Process backwards for chronological folders.
    for url in reversed(urls):
        name = Path(unquote(urlparse(url).path)).name
        if not name or name.casefold() in (".", "..", "version.yml", "version.yml.tmp"):
            raise ValueError(f"Invalid Jotform upload filename: {url}")
        response = retry_jotform_request("GET", url, params={"apiKey": API_KEY}, timeout=300)
        content = response.content
        digest = hashlib.sha256(content).hexdigest()
        match = next(
            (item for item in reversed(versions)
             if item[2].get("url") == url and item[2].get("sha256") == digest),
            None,
        )
        if match is None:
            number = versions[-1][0] + 1 if versions else 1
            data = {"url": url, "sha256": digest, "original": name, "complete": False}
            version_folder = create_upload_version(folder, number, data)
            match = (number, version_folder, data)
            versions.append(match)
        _, version_folder, data = match
        source = version_folder / name
        generated = data.get("generated") or []
        if (not data.get("complete") or data.get("language") != language or data.get("title") != title
                or not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != digest
                or any(not (version_folder / item).is_file() for item in generated)):
            data["complete"] = False
            write_yaml_atomic(version_folder / "version.yml", data)
            source.write_bytes(content)
            generated = convert_docx(version_folder, name, set(), language, title) if name.lower().endswith(".docx") else []
            data.update({"generated": generated, "language": language, "title": title, "complete": True})
            write_yaml_atomic(version_folder / "version.yml", data)
        prefix = version_folder.name
        original = (Path(prefix) / name).as_posix()
        generated_paths = [(Path(prefix) / item).as_posix() for item in generated]
        current = (original, generated_paths)
    return current


def save_submission(sub):
    """Write files and metadata.yml to disk"""
    folder = OUT_DIR / sub["id"]
    folder.mkdir(parents=True, exist_ok=True)
    fields, submitter, upload_urls = {}, {}, []
    answers = sorted(
        sub.get("answers", {}).items(), key=lambda kv: int(kv[1].get("order") or 0)
    )
    language = language_tag(next(
        (answer.get("answer") for _, answer in answers
         if answer.get("name") == "language" and answer.get("static") != "Yes"),
        None,
    ))
    for qid, answer in answers:
        if answer.get("type") in LAYOUT_TYPES or answer.get("static") == "Yes":
            continue
        value = answer.get("answer")
        empty = value in (None, "", []) or (
            isinstance(value, dict) and not any(value.values())
        )
        # Keyed by Jotform's unique field name, since labels can repeat
        key = answer.get("name") or qid
        field = {"qid": qid, "label": answer.get("text"), "type": answer.get("type")}
        if "prettyFormat" in answer:
            field["pretty"] = answer["prettyFormat"]
        field["answer"] = value
        fields[key] = field
        if empty:
            continue
        if answer.get("type") == "control_fullname" and "name" not in submitter:
            submitter["name"] = answer.get("prettyFormat") or " ".join(
                str(v) for v in value.values() if v
            ) if isinstance(value, dict) else value
        elif answer.get("type") == "control_email" and "email" not in submitter:
            submitter["email"] = value
        if answer.get("type") == "control_fileupload":
            for url in value if isinstance(value, list) else [value]:
                if is_url(url):
                    upload_urls.append(url)
    title = get_field_answer({"fields": fields}, "title") or get_field_answer({"fields": fields}, "Title")
    if title is not None and not isinstance(title, str):
        raise ValueError("Submission title must be text")
    current = save_upload_versions(folder, upload_urls, language, title, load_saved_metadata(sub["id"]) or {})
    originals = [current[0]] if current else []
    generated = current[1] if current else []
    files = originals + generated
    metadata = {
        "id": sub["id"],
        "form_id": sub.get("form_id", FORM_ID),
        "ip": sub.get("ip"),
        "status": sub.get("status"),
        "created_at": sub.get("created_at"),
        "updated_at": sub.get("updated_at"),
        "new": sub.get("new"),
        "flag": sub.get("flag"),
        "notes": sub.get("notes"),
        "submitter": submitter,
        "fields": fields,
        "files": files,
        "originals": originals,
        "generated": generated,
    }
    write_yaml_atomic(folder / "metadata.yml", metadata)
    return metadata


def last_modified(sub):
    return sub.get("updated_at") or sub.get("created_at") or ""


def on_disk_version(sub_id):
    path = OUT_DIR / sub_id / "metadata.yml"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        existing = yaml.safe_load(f) or {}
    return existing.get("updated_at") or existing.get("created_at") or ""


def submission_kind(state, on_disk_modified, jotform_modified):
    if state is not None and state.jotform_modified and jotform_modified <= state.jotform_modified:
        return "unchanged"
    if state is None and on_disk_modified is None:
        return "new"
    return "updated"


def sync_nocodb(submission_id, stored_record_id, fields, conversion_diagnostics=""):
    """Update the NocoDB record for a submission, or create it; returns the record ID."""
    extra = {"jotform_submission_id": submission_id}

    def update(record_id):
        updates = dict(fields)
        if conversion_diagnostics:
            current = _nocodb_client.get_record(record_id)["fields"]
            if "Errors" not in current or (
                current["Errors"] is not None and not isinstance(current["Errors"], str)
            ):
                raise RuntimeError("NocoDB response has a missing or invalid Errors field")
            existing = current["Errors"] or ""
            if conversion_diagnostics not in existing:
                updates["Errors"] = "\n\n".join(part for part in (existing, conversion_diagnostics) if part)
        _nocodb_client.update_record(record_id, updates)

    if stored_record_id:
        try:
            update(stored_record_id)
            log.info("NocoDB record updated", extra=dict(extra, record_id=stored_record_id))
            return stored_record_id
        except PermanentHttpError as exc:
            if exc.status_code != 404:
                raise
            log.warning(
                "Stored NocoDB record %s was not found; looking up by Submission ID",
                stored_record_id,
                extra=extra,
            )
    record_id = _nocodb_client.find_by_submission_id(submission_id)
    if record_id:
        update(record_id)
        log.info("Existing NocoDB record reused", extra=dict(extra, record_id=record_id))
        return record_id
    new_fields = {**fields, "Stage": fields.get("Stage", SUBMISSION_STAGE)}
    if conversion_diagnostics:
        new_fields["Errors"] = conversion_diagnostics
    record_id = _nocodb_client.create_record(new_fields)
    log.info("NocoDB record created", extra=dict(extra, record_id=record_id))
    return record_id


def ticket_details(submission_id, fields, record_id, reports=(), notified=False, missing_source=False, updates=(),
                   audit_failures=()):
    """Build the current ticket details and locally recorded edit history."""
    def safe(value):
        return html.escape(str(value or ""), quote=True)

    lines = [
        "A new repository submission has been received.",
        "",
        f"Submission ID: {safe(submission_id)}",
        f"Title: {safe(fields.get('Title'))}",
        f"Author: {safe(fields.get('Author Name'))}",
        f"Email: {safe(fields.get('Email'))}",
        f"Document Type: {safe(fields.get('Document Type'))}",
        f"College/School/Department: {safe(fields.get('College/School/Department'))}",
        "",
        f"View this submission in NocoDB: {safe(_nocodb_client.record_url(record_id))}",
        f"Edit this submission (for the submitter): {safe(edit_submission_url(submission_id))}",
    ]
    if reports:
        lines.extend(["", html.escape(report_details(reports), quote=False)])
    if audit_failures:
        lines.extend(["", *(html.escape(message, quote=False) for message in audit_failures)])
    if notified:
        reason = (
            "the missing source file" if missing_source else "the accessibility issues"
        )
        lines.extend(["", f"The submitter was emailed about {reason} and asked to resubmit."])
    for update in updates:
        lines.extend(["", "<hr>", f"Updated submission: {html.escape(readable_timestamp(update['modified']))}"])
        lines.extend(f"- {html.escape(name)}" for name in update.get("changed_fields", []))
    return "\n".join(lines)


def describe_changes(old_metadata, new_fields):
    """List the mapped fields whose values differ from the previously saved submission."""
    if not old_metadata:
        return []
    old_fields = map_submitter_and_generated(old_metadata, [])

    return [
        name
        for name, value in new_fields.items()
        if old_fields.get(name) != value
    ]


def readable_timestamp(modified):
    try:
        timestamp = datetime.fromisoformat(modified.replace("Z", "+00:00"))
        readable = f"{timestamp.strftime('%B')} {timestamp.day}, {timestamp.year}"
        if "T" in modified or " " in modified:
            readable += " at " + timestamp.strftime("%I:%M %p").lstrip("0")
            if timestamp.tzinfo:
                readable += f" {timestamp.strftime('%z')}"
    except ValueError:
        readable = modified
    return readable


def load_saved_metadata(submission_id):
    path = OUT_DIR / submission_id / "metadata.yml"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or None


def attachment_files(folder, metadata):
    """Group the submission's local files by the NocoDB Attachment field they belong to."""
    generated = metadata.get("generated") or []
    summary_suffix = "_summary-report.html"

    def existing(names):
        return [folder / n for n in names if (folder / n).is_file()]

    attachments = {
        "Original File": existing(metadata.get("originals") or []),
        "Display HTML": existing(
            n for n in generated if n.lower().endswith(".html") and not n.endswith(summary_suffix)
        ),
        "Markdown": existing(n for n in generated if n.lower().endswith(".md")),
        "Accessibility report": existing(n for n in generated if n.lower().endswith(".docx")),
    }
    attachments["PDF"] = existing(n for n in generated if n.lower().endswith(".pdf"))
    return attachments


def accessibility_summary(folder, metadata, audit_failures=(), reports=None):
    """HTML of the current upload's summary, or None when there is none."""
    parts = (
        [report.summary_html for report in reports]
        if reports is not None else
        [
            (folder / n).read_text(encoding="utf-8")
            for n in (metadata.get("generated") or [])
            if n.endswith("_summary-report.html") and (folder / n).is_file()
        ]
    )
    parts.extend(f"<p>{html.escape(message)}</p>" for message in audit_failures)
    return "\n".join(parts) or None


def accessibility_failures(folder, metadata):
    """Identify DOCX uploads without a complete set of accessibility reports."""
    generated = set(metadata.get("generated") or [])
    failures = []
    for original in metadata.get("originals") or []:
        path = Path(original)
        if path.suffix.lower() != ".docx":
            continue
        audit_names = {
            path.with_suffix(".json").as_posix(),
            path.with_name(f"{generated_stem(path.name)}.json").as_posix(),
        }
        if audit_names & generated:
            continue
        message = f"Accessibility report was not generated for {original}; manual review is required."
        diagnostics = conversion_diagnostics(folder, {
            "generated": [
                name for name in generated
                if Path(name).parent == path.parent and Path(name).name == "conversion-warnings.txt"
            ],
        })
        if diagnostics:
            message += f"\n{diagnostics}"
        log.warning("%s", message)
        failures.append(message)
    return failures


def conversion_diagnostics(folder, metadata):
    """Read the current upload's saved conversion diagnostics."""
    parts = []
    for name in metadata.get("generated") or []:
        if Path(name).name == "conversion-warnings.txt":
            content = (folder / name).read_text(encoding="utf-8").strip()
            if content:
                parts.append(f"Conversion diagnostics ({name}):\n{content}")
    return "\n\n".join(parts)


def approval_conversion_warnings(submission_id, modified):
    metadata = load_saved_metadata(submission_id)
    if not isinstance(metadata, dict) or last_modified(metadata) != modified:
        raise RuntimeError("Current conversion metadata is missing or does not match the approved submission")
    return conversion_diagnostics(OUT_DIR / submission_id, metadata)


def file_hashes(folder, names):
    return {
        name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
        for name in sorted(names) if (folder / name).is_file()
    }


def finish_pending_notifications(submission_id):
    """Finish recording accepted emails before processing another version."""
    for modified, ticket_id, record_id, details in _sync_store.pending_notifications(submission_id):
        if not _sync_store.has_step(submission_id, modified, "notification_recorded"):
            _libanswers_client.update_ticket_details(ticket_id, details)
            _sync_store.mark_step(submission_id, modified, "notification_recorded", [event(
                "ticket_notification_recorded", {"ticket_id": ticket_id, "modified": modified},
                dedupe_key=modified,
            )])
        if not _sync_store.has_step(submission_id, modified, "status_updated"):
            _nocodb_client.update_record(record_id, {"Status": STATUS_AUTO_RESPONDED})
            _sync_store.mark_step(submission_id, modified, "status_updated", [event(
                "nocodb_status_updated",
                {"record_id": record_id, "status": STATUS_AUTO_RESPONDED, "modified": modified},
                dedupe_key=modified,
            )])
        state = _sync_store.get(submission_id)
        if state is None:
            raise RuntimeError(f"Missing synchronization state for {submission_id}")
        if state.jotform_modified <= modified:
            _sync_store.mark_synced(submission_id, modified)
        _sync_store.mark_step(submission_id, modified, "notification_finalized")


def poll():
    global _sync_store
    if _sync_store is None:
        _sync_store = SyncStateStore(os.environ.get("STATE_DB_PATH", str(OUT_DIR / "sync.sqlite3")))
    with _sync_store.poll_lock():
        _poll()


def _poll():
    global _sync_store, _libanswers_client, _nocodb_client
    counts = {"new": 0, "updated": 0, "unchanged": 0, "failed": 0}
    log.info("Poll cycle started")
    if _libanswers_client is None:
        _libanswers_client = LibAnswersClient(
            os.environ.get("LIBANSWERS_BASE_URL", ""),
            os.environ.get("LIBANSWERS_CLIENT_ID", ""),
            os.environ.get("LIBANSWERS_CLIENT_SECRET", ""),
            os.environ.get("LIBANSWERS_QUEUE_ID", ""),
            os.environ.get("LIBANSWERS_TOKEN_URL", "https://albany.libanswers.com/api/1.1/oauth/token"),
            os.environ.get("LIBANSWERS_TICKET_CREATE_PATH", "/api/1.1/ticket/create"),
            os.environ.get("LIBANSWERS_TICKET_UPDATE_PATH") or "/api/1.1/ticket/{ticket_id}/update",
        )
    if _nocodb_client is None:
        _nocodb_client = NocoDBClient(
            os.environ.get("NOCODB_BASE_URL", ""),
            os.environ.get("NOCODB_API_TOKEN", ""),
            os.environ.get("NOCODB_BASE_ID", ""),
            os.environ.get("NOCODB_TABLE_ID", ""),
            os.environ.get("NOCODB_API_VERSION", "v3"),
        )

    pending_failures = set()
    for submission_id in _sync_store.pending_notification_ids():
        try:
            finish_pending_notifications(submission_id)
            _sync_store.record_recovery(submission_id, "notification_finalization_recovered")
        except Exception as exc:
            counts["failed"] += 1
            pending_failures.add(submission_id)
            _sync_store.record_failure(submission_id, "notification_finalization_failed", exc)
            log.exception(
                "Failed recording submitter notification",
                extra={"jotform_submission_id": submission_id},
            )

    for sub in fetch_submissions():
        submission_id = str(sub["id"])
        if sub.get("status") == "DELETED" or submission_id in pending_failures:
            continue
        modified = last_modified(sub)
        state = _sync_store.get(submission_id)
        on_disk = on_disk_version(submission_id)
        kind = submission_kind(state, on_disk, modified)

        if kind == "unchanged":
            counts["unchanged"] += 1
            log.info("Submission skipped as unchanged", extra={"jotform_submission_id": submission_id})
            continue

        try:
            prior_events = _sync_store.events(submission_id)
            is_new = kind == "new" or not (state and state.jotform_modified)
            if is_new and state and state.libanswers_ticket_id and any(
                item["event_type"] == "submission_received"
                and item["details"].get("modified") != modified
                for item in prior_events
            ):
                is_new = False
            if not (state and state.libanswers_ticket_id) and (
                (state and state.jotform_modified)
                or any(item["event_type"] == "ticket_created" for item in prior_events)
                or any(item["event_type"] == "submission_received"
                       and item["details"].get("modified") != modified for item in prior_events)
                or (state is None and on_disk is not None
                    and not any(item["event_type"] == "submission_received" for item in prior_events))
            ):
                raise RuntimeError(
                    f"Existing submission {submission_id} has no stored LibAnswers ticket reference; "
                    "reconcile the existing ticket before retrying"
                )
            previous_metadata = load_saved_metadata(submission_id)
            metadata = save_submission(sub)
            log.info(
                "Local download/conversion completed",
                extra={"jotform_submission_id": submission_id},
            )

            local_files = metadata.get("files") or []
            folder = OUT_DIR / submission_id
            fields = map_submitter_and_generated(metadata, local_files)
            changes = describe_changes(previous_metadata, fields)
            if previous_metadata and previous_metadata.get("originals") != metadata.get("originals"):
                changes.append("Original File")
            receipt_details = {
                "modified": modified,
                "files": file_hashes(folder, metadata.get("originals") or []),
            }
            if not is_new:
                receipt_details["changed_fields"] = changes
            history = [event(
                "submission_received" if is_new else "submission_edited",
                receipt_details,
                dedupe_key=modified,
            )]
            if metadata.get("generated"):
                history.append(event(
                    "conversion_completed",
                    {"modified": modified, "files": file_hashes(folder, metadata["generated"])},
                    dedupe_key=modified,
                ))
            _sync_store.record_event(submission_id, *history)
            updates = [
                item["details"] for item in _sync_store.events(submission_id)
                if item["event_type"] == "submission_edited" and item["details"].get("modified")
            ]
            if (
                state and state.jotform_modified and modified > state.jotform_modified
            ):
                fields["Stage"] = SUBMISSION_STAGE
            audit_failures = accessibility_failures(folder, metadata)
            reports = accessibility_reports(folder, metadata, audit_failures)
            missing_source = missing_source_file(metadata)
            needs_notification = missing_source or any(report.failed for report in reports)
            _sync_store.record_event(submission_id, event(
                "accessibility_audit_completed",
                {
                    "modified": modified,
                    "missing_source_file": missing_source,
                    "reports": [
                        {"file": r.filename, "score": r.score, "failed": r.failed} for r in reports
                    ],
                    "failures": audit_failures,
                },
                dedupe_key=modified,
            ))
            notification_sent = _sync_store.has_step(submission_id, modified, "notification_sent")
            fields["Status"] = (
                STATUS_AUTO_RESPONDED if notification_sent
                else STATUS_INITIAL if is_new else STATUS_UPDATED
            )
            summary_html = accessibility_summary(folder, metadata, audit_failures, reports)
            fields["Accessibility summary"] = summary_html
            # NocoDB is the system of record, so it is synchronized first and its
            # ID is persisted before any LibAnswers call is attempted.
            record_id = sync_nocodb(
                submission_id, state.nocodb_record_id if state else None, fields,
                conversion_diagnostics(folder, metadata),
            )
            # The previous modified timestamp is kept until every step succeeds,
            # so an incomplete submission is retried on the next cycle.
            ticket_id = state.libanswers_ticket_id if state else None
            relationship = SyncState(
                jotform_id=submission_id,
                libanswers_ticket_id=ticket_id,
                nocodb_record_id=record_id,
                local_directory=str(folder),
                jotform_modified=state.jotform_modified if state else "",
                last_synced=state.last_synced if state else "",
            )
            _sync_store.save_relationship(relationship, [event(
                "nocodb_record_synced",
                {"record_id": record_id, "modified": modified, "created": not (state and state.nocodb_record_id)},
                dedupe_key=f"{record_id}:{modified}",
            )])
            for field_name, paths in attachment_files(folder, metadata).items():
                if field_name == "Accessibility report":
                    paths = [report.attachment for report in reports]
                _nocodb_client.replace_attachments(record_id, field_name, paths)
            log.info("NocoDB attachments uploaded", extra={"jotform_submission_id": submission_id})

            if not ticket_id:
                submitter = metadata.get("submitter") or {}
                ticket_id = _libanswers_client.create_ticket(
                    str(submitter.get("name") or fields.get("Author Name") or ""),
                    str(fields.get("Email") or submitter.get("email") or ""),
                    f"IR submission {submission_id}",
                    ticket_details(submission_id, fields, record_id, reports, audit_failures=audit_failures),
                )
                relationship.libanswers_ticket_id = ticket_id
                _sync_store.save_relationship(relationship, [event(
                    "ticket_created", {"ticket_id": ticket_id, "record_id": record_id},
                    dedupe_key=str(ticket_id),
                )])
                _sync_store.mark_step(submission_id, modified, "ticket_prepared")
                log.info(
                    "LibAnswers ticket created",
                    extra={"jotform_submission_id": submission_id, "ticket_id": ticket_id},
                )
            if not _sync_store.has_step(submission_id, modified, "ticket_prepared"):
                _libanswers_client.update_ticket_details(
                    ticket_id, ticket_details(
                        submission_id, fields, record_id, reports, updates=updates,
                        audit_failures=audit_failures,
                    )
                )
                _sync_store.mark_step(submission_id, modified, "ticket_prepared")

            if needs_notification or notification_sent:
                if not notification_sent:
                    _sync_store.prepare_notification(
                        submission_id, modified, ticket_id, record_id,
                        ticket_details(
                            submission_id, fields, record_id, reports,
                            notified=True, missing_source=missing_source, updates=updates,
                            audit_failures=audit_failures,
                        ),
                    )
                    send_accessibility_notification(
                        submission_id, fields, reports, missing_source=missing_source
                    )
                    _sync_store.mark_step(submission_id, modified, "notification_sent", [event(
                        "submitter_notification_smtp_accepted",
                        {"ticket_id": ticket_id, "modified": modified, "delivery_confirmed": False},
                        dedupe_key=modified,
                    )])
                    log.info(
                        "Submitter notification emailed",
                        extra={"jotform_submission_id": submission_id, "ticket_id": ticket_id},
                    )
                finish_pending_notifications(submission_id)

            relationship.jotform_modified = modified
            relationship.last_synced = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            _sync_store.save_relationship(relationship)
            _sync_store.record_recovery(submission_id, "submission_processing_recovered")
            counts["new" if is_new else "updated"] += 1
            log.info(
                "Submission synchronized",
                extra={"jotform_submission_id": submission_id, "status": "new" if is_new else "updated"},
            )
        except Exception as exc:
            counts["failed"] += 1
            pending_failures.add(submission_id)
            _sync_store.record_failure(submission_id, "submission_processing_failed", exc)
            log.exception(
                "Failed processing submission",
                extra={"jotform_submission_id": submission_id},
            )

    workflow = StageWorkflow(
        _nocodb_client, _libanswers_client, _sync_store,
        API_URL, API_KEY, send_approval_notification, approval_conversion_warnings,
    )
    try:
        counts["failed"] += workflow.poll(excluded_ids=pending_failures)
    except Exception:
        counts["failed"] += 1
        log.exception("Approval polling failed")

    log.info(
        "Poll cycle completed",
        extra={
            "new": counts["new"],
            "updated": counts["updated"],
            "unchanged": counts["unchanged"],
            "failed": counts["failed"],
        },
    )



if __name__ == "__main__":
    class StructuredFormatter(logging.Formatter):
        def format(self, record):
            base = super().format(record)
            fields = {}
            for name in (
                "jotform_submission_id",
                "ticket_id",
                "record_id",
                "status",
                "new",
                "updated",
                "unchanged",
                "failed",
            ):
                value = getattr(record, name, None)
                if value is not None:
                    fields[name] = value
            if fields:
                return f"{base} " + " ".join(f"{key}={value}" for key, value in fields.items())
            return base

    handler = logging.StreamHandler()
    handler.setFormatter(StructuredFormatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=log_level(), handlers=[handler])
    try:
        startup_config = Config.from_env()
        startup_libanswers = LibAnswersClient(
            startup_config.libanswers_base_url,
            startup_config.libanswers_client_id,
            startup_config.libanswers_client_secret,
            startup_config.libanswers_queue_id,
            startup_config.libanswers_token_url,
            startup_config.libanswers_ticket_create_path,
            startup_config.libanswers_ticket_update_path,
        )
        startup_nocodb = NocoDBClient(
            startup_config.nocodb_base_url,
            startup_config.nocodb_api_token,
            startup_config.nocodb_base_id,
            startup_config.nocodb_table_id,
            startup_config.nocodb_api_version,
        )
        startup_libanswers.validate_config()
        startup_nocodb.validate_config()
    except Exception as exc:
        log.error("Startup configuration error: %s", exc)
        raise
    while True:
        try:
            poll()
        except Exception:
            log.exception("Poll failed")
        time.sleep(INTERVAL)
