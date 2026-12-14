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
import subprocess
import tempfile
import time
from dataclasses import dataclass
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from string import Template
from typing import Optional
from urllib.parse import unquote, urlparse

import requests
import nh3
import pycountry
import yaml

from config import Config
from approved_handoff import ApprovalHandoff
from integrations import LibAnswersClient, NocoDBClient, PermanentHttpError
from mapper import map_submitter_and_generated
from state_store import SyncState, SyncStateStore, event
from accessibility_report_docx import create_report
from accessibility_report_summary import IGNORED_SIGNALS, create_summary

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
TICKET_EMAIL = os.environ["TICKET_EMAIL"]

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


class SummaryTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in ("p", "h2", "h3", "br"):
            self.parts.append("\n")
        elif tag == "a":
            self.link = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            self.parts.append(f" ({self.link})")
            self.link = None
        if tag in ("li", "p", "h2", "h3"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)

    def text(self):
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines() if line.strip())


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


def accessibility_reports(folder, metadata):
    """Read each generated audit and its matching summary and full report."""
    reports = []
    generated = set(metadata.get("generated") or [])
    for name in sorted(generated):
        if not name.endswith(".json"):
            continue
        path = folder / name
        summary_name = f"{path.stem}_summary-report.html"
        report_name = f"{path.stem}-accessibility-report.docx"
        if summary_name not in generated or report_name not in generated:
            raise RuntimeError(f"Incomplete accessibility reports for {name}")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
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
        reports.append(AccessibilityReport(name, score, summary_text(summary), attachment, failed))
    return reports


def report_details(reports):
    return "\n\n".join(
        f"Accessibility report: {report.filename}\n"
        f"Accessibility score: {f'{report.score}/100' if report.score is not None else 'Not available'}\n"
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


def send_accessibility_notification(submission_id, fields, reports, missing_source=False):
    recipient = str(fields.get("Email") or "").strip()
    if not recipient:
        raise ValueError("Cannot send accessibility notification: submitter email is missing")
    template_name = (
        "missing_source_notification.txt" if missing_source
        else "accessibility_notification.txt"
    )
    template_path = Path(__file__).parent / "templates" / template_name
    subject, body = render_notification_template(
        template_path.read_text(encoding="utf-8"),
        {
            "submitter_name": fields.get("Author Name") or "submitter",
            "submission_id": submission_id,
            "edit_url": edit_submission_url(submission_id),
            "accessibility_summary": report_details(reports),
        },
        required_placeholders=("edit_url",) if missing_source else ("edit_url", "accessibility_summary"),
    )
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    for report in (() if missing_source else reports):
        msg.add_attachment(
            report.attachment.read_bytes(),
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=report.attachment.name,
        )
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as smtp:
        smtp.send_message(msg)


def send_approval_notification(submission_id, fields, attachments):
    recipient = str(fields.get("Email") or "").strip()
    if not recipient:
        raise ValueError("Cannot send approval notification: submitter email is missing")
    originals = attachments.get("Original File") or []
    html_files = [file for file in attachments.get("Display HTML", [])
                  if Path(file["name"]).suffix.lower() in {".html", ".htm"}]
    pdf_files = [file for file in attachments.get("PDF", [])
                 if Path(file["name"]).suffix.lower() == ".pdf"]
    if not originals or not html_files or not pdf_files:
        raise RuntimeError("Cannot send approval notification: original, HTML, and PDF attachments are required")

    template = (Path(__file__).parent / "templates" / "approval_notification.txt").read_text(encoding="utf-8")
    subject, body = render_notification_template(
        template, {"submitter_name": fields.get("Author Name") or "submitter",
                   "submission_id": submission_id},
        required_placeholders=(),
    )
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    for file in originals + html_files + pdf_files:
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


HTML_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "caption", "cite", "code", "col", "colgroup",
    "dd", "del", "div", "dl", "dt", "em", "figcaption", "figure", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "i", "img", "ins", "li", "mark", "ol", "p", "pre",
    "q", "s", "section", "small", "span", "strong", "sub", "sup", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "u", "ul",
    # MathML
    "math", "mi", "mn", "mo", "ms", "mtext", "mrow", "mfrac", "msqrt", "mroot", "msub",
    "msup", "msubsup", "munder", "mover", "munderover", "mtable", "mtr", "mtd", "mspace",
    "mstyle", "mpadded", "menclose", "mphantom", "semantics", "annotation",
}
HTML_ATTRIBUTES = {
    "*": {"id", "class", "lang", "dir", "title", "role", "aria-label"},
    "a": {"href"},
    "img": {"src", "alt", "width", "height"},
    "td": {"colspan", "rowspan", "headers"},
    "th": {"colspan", "rowspan", "headers", "scope"},
    "ol": {"start", "type"},
    "col": {"span"},
    "colgroup": {"span"},
    "math": {"display"},
    "mi": {"mathvariant"},
    "mo": {"stretchy", "fence", "separator", "form"},
    "mstyle": {"displaystyle", "scriptlevel"},
    "mtable": {"columnalign"},
    "mfrac": {"linethickness"},
    "annotation": {"encoding"},
}
HTML_LINK_SCHEMES = ("http:", "https:", "mailto:", "#")
HTML_PAGE = (
    '<!DOCTYPE html>\n<html{lang}>\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
    "<title>{title}</title>\n"
    "<style>body{{max-width:40em;margin:0 auto;padding:1em;line-height:1.5}}"
    "img{{max-width:100%}}table{{border-collapse:collapse}}"
    "td,th{{border:1px solid #767676;padding:.25em .5em}}</style>\n"
    "</head>\n<body>\n{body}\n</body>\n</html>\n"
)


def _allowed_html_attribute(tag, attribute, value):
    """Allow only web links and embedded raster images; drop everything else."""
    lowered = value.strip().lower()
    if tag == "a" and attribute == "href":
        return value if lowered.startswith(HTML_LINK_SCHEMES) else None
    if tag == "img" and attribute == "src":
        return value if re.match(r"data:image/(png|jpe?g|gif|webp);base64,", lowered) else None
    return value


def sanitize_html(document, language=None):
    """Reduce converted HTML to a static academic-document subset.

    Scripts, styles, forms, embedded objects, event handlers and unsafe URLs are
    removed; the page shell is rebuilt so no source markup survives outside the body.
    """
    body = re.search(r"<body[^>]*>(.*)</body>", document, re.DOTALL | re.IGNORECASE)
    title = re.search(r"<title[^>]*>(.*?)</title>", document, re.DOTALL | re.IGNORECASE)
    clean = nh3.clean(
        body.group(1) if body else document,
        tags=HTML_TAGS,
        attributes=HTML_ATTRIBUTES,
        attribute_filter=_allowed_html_attribute,
        url_schemes={"http", "https", "mailto", "data"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    return HTML_PAGE.format(
        lang=f' lang="{html.escape(language, quote=True)}"' if language else "",
        title=html.escape(html.unescape(title.group(1).strip())) if title else "",
        body=clean,
    )


def convert_docx(folder, name, reserved_pdf_names=(), language=None):
    """Make Markdown, HTML, and tagged PDF copies; return created filenames."""
    created = []
    html_out = Path(name).with_suffix(".html").name
    md_out = Path(name).with_suffix(".md").name
    for fmt, out in (("html", html_out), ("gfm-raw_html", md_out)):
        try:
            if fmt == "html":
                cmd = [
                    "pandoc", str(folder / name),
                    "-f", "docx",
                    "-t", "html",
                    "-o", str(folder / out),
                    "--standalone",
                    "--embed-resources",
                    "--mathml",
                ]
                if language:
                    cmd.extend(["--metadata", f"lang={language}"])
            else:
                # Markdown is derived from the sanitized HTML so it cannot reintroduce
                # active content; raw HTML is also disabled in the output.
                cmd = [
                    "pandoc", str(folder / html_out),
                    "-f", "html",
                    "-t", fmt,
                    "-o", str(folder / out),
                ]
            subprocess.run(
                cmd,
                check=True, capture_output=True, text=True, timeout=120,
            )
            if fmt == "html":
                path = folder / out
                path.write_text(
                    sanitize_html(path.read_text(encoding="utf-8"), language), encoding="utf-8"
                )
            created.append(out)
            if fmt == "html":
                created.extend(check_accessibility(folder, out))
        except Exception as e:
            log.warning("pandoc failed for %s -> %s: %s", name, out, getattr(e, "stderr", e))
            if fmt == "html" and out not in created:
                (folder / out).unlink(missing_ok=True)
                break

    stem = Path(name).stem
    pdf_name = f"{stem}.pdf"
    suffix = 0
    while pdf_name.casefold() in reserved_pdf_names:
        suffix += 1
        suffix_text = f"-{suffix}" if suffix > 1 else ""
        pdf_name = f"{stem}-converted{suffix_text}.pdf"
    options = {
        "UseTaggedPDF": {"type": "boolean", "value": "true"},
        "PDFUACompliance": {"type": "boolean", "value": "true"},
    }
    try:
        with tempfile.TemporaryDirectory(prefix=".pdf-conversion-", dir=folder) as temporary:
            temp_path = Path(temporary).resolve()
            profile = (temp_path / "profile").as_uri()
            command = [
                shutil.which("soffice") or "soffice",
                f"-env:UserInstallation={profile}",
                "--headless",
                "--convert-to", f"pdf:writer_pdf_Export:{json.dumps(options)}",
                "--outdir", str(temp_path),
                str((folder / name).resolve()),
            ]
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)
            output = temp_path / f"{stem}.pdf"
            with output.open("rb") as pdf:
                if pdf.read(5) != b"%PDF-":
                    raise ValueError("LibreOffice did not produce a valid PDF header")
            output.replace(folder / pdf_name)
        created.append(pdf_name)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("LibreOffice PDF conversion failed for %s: %s", name, getattr(exc, "stderr", None) or exc)
    return created


def check_accessibility(folder, html_name):
    """Audit an html file with a11y-toolkit and write its reports.

    Writes <stem>.json (the audit), <stem>-accessibility-report.docx and
    <stem>_summary-report.html; returns the names of the files created.
    """
    stem = Path(html_name).stem
    result = subprocess.run(
        ["a11ytoolkit", "audit", "--file", str((folder / html_name).resolve()), "--lang", "en"],
        capture_output=True, text=True, encoding="utf-8", timeout=180,
    )
    try:
        data = json.loads(result.stdout)
    except ValueError:
        log.warning("a11y-toolkit failed for %s: %s", html_name, (result.stderr or result.stdout).strip()[:500])
        return []
    audit_name = f"{stem}.json"
    docx_name = f"{stem}-accessibility-report.docx"
    summary_name = f"{stem}_summary-report.html"
    (folder / audit_name).write_text(json.dumps(data, indent=2), encoding="utf-8")
    create_report(data, folder / docx_name)
    (folder / summary_name).write_text(create_summary(data), encoding="utf-8")
    log.info("Accessibility reports for %s written to %s", html_name, audit_name)
    return [audit_name, docx_name, summary_name]


def save_submission(sub):
    """Write files and metadata.yml to disk"""
    folder = OUT_DIR / sub["id"]
    folder.mkdir(parents=True, exist_ok=True)
    fields, files, submitter = {}, [], {}
    originals, generated = [], []
    answers = sorted(
        sub.get("answers", {}).items(), key=lambda kv: int(kv[1].get("order") or 0)
    )
    language = language_tag(next(
        (answer.get("answer") for _, answer in answers
         if answer.get("name") == "language" and answer.get("static") != "Yes"),
        None,
    ))
    previous = load_saved_metadata(sub["id"]) or {}
    previous_generated = {n.casefold() for n in (previous.get("generated") or [])}
    reserved_pdf_names = {
        n.casefold() for n in (previous.get("originals") or []) if n.lower().endswith(".pdf")
    }
    reserved_pdf_names.update(
        p.name.casefold() for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() == ".pdf" and p.name.casefold() not in previous_generated
    )
    for _, answer in answers:
        if answer.get("type") == "control_fileupload" and answer.get("static") != "Yes":
            value = answer.get("answer")
            for url in value if isinstance(value, list) else [value]:
                if is_url(url):
                    filename = Path(unquote(urlparse(url).path)).name
                    if filename.lower().endswith(".pdf"):
                        reserved_pdf_names.add(filename.casefold())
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
                if not is_url(url):
                    continue
                name = Path(unquote(urlparse(url).path)).name
                resp = retry_jotform_request(
                    "GET",
                    url,
                    params={"apiKey": API_KEY},
                    timeout=300,
                )
                (folder / name).write_bytes(resp.content)
                files.append(name)
                originals.append(name)
                if name.lower().endswith(".docx"):
                    created = convert_docx(folder, name, reserved_pdf_names, language)
                    files.extend(created)
                    generated.extend(created)
                    reserved_pdf_names.update(n.casefold() for n in created if n.lower().endswith(".pdf"))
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
    with open(folder / "metadata.yml", "w", encoding="utf-8") as f:
        yaml.safe_dump(metadata, f, allow_unicode=True, sort_keys=False)
    return metadata


def send_email(metadata):
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = TICKET_EMAIL
    msg["Subject"] = f"New IR submission {metadata['id']}"
    msg.set_content(yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False))
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as s:
        s.send_message(msg)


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


def sync_nocodb(submission_id, stored_record_id, fields):
    """Update the NocoDB record for a submission, or create it; returns the record ID."""
    extra = {"jotform_submission_id": submission_id}
    if stored_record_id:
        try:
            _nocodb_client.update_record(stored_record_id, fields)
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
        _nocodb_client.update_record(record_id, fields)
        log.info("Existing NocoDB record reused", extra=dict(extra, record_id=record_id))
        return record_id
    record_id = _nocodb_client.create_record(fields)
    log.info("NocoDB record created", extra=dict(extra, record_id=record_id))
    return record_id


def ticket_details(submission_id, fields, record_id, reports=(), notified=False, missing_source=False):
    """Build the text of a new LibAnswers ticket."""
    lines = [
        "A new repository submission has been received.",
        "",
        f"Submission ID: {submission_id}",
        f"Title: {fields.get('Title') or ''}",
        f"Author: {fields.get('Author Name') or ''}",
        f"Email: {fields.get('Email') or ''}",
        f"Document Type: {fields.get('Document Type') or ''}",
        f"College/School/Department: {fields.get('College/School/Department') or ''}",
        "",
        f"View this submission in NocoDB: {_nocodb_client.record_url(record_id)}",
        f"Edit this submission (for the submitter): {edit_submission_url(submission_id)}",
    ]
    if reports:
        lines.extend(["", html.escape(report_details(reports), quote=False)])
    if notified:
        reason = (
            "the missing source file" if missing_source else "the accessibility issues"
        )
        lines.extend(["", f"The submitter was emailed about {reason} and asked to resubmit."])
    return "\n".join(lines)


def describe_changes(old_metadata, new_fields):
    """List the mapped fields whose values differ from the previously saved submission."""
    if not old_metadata:
        return []
    old_fields = map_submitter_and_generated(old_metadata, [])

    def show(value):
        text = "(empty)" if value in (None, "", []) else str(value)
        return text if len(text) <= 200 else text[:197] + "..."

    return [
        f"{name}: {show(old_fields.get(name))} -> {show(value)}"
        for name, value in new_fields.items()
        if old_fields.get(name) != value
    ]


def send_ticket_reply(submission_id, fields, record_id, changes, modified, sender_email=None):
    """Email a reply to the LibAnswers queue so the edit is documented on the ticket.

    LibAnswers only threads a reply into the ticket when it comes from the ticket's
    patron (the submitter), so the From header uses their address. The SMTP envelope
    sender stays MAIL_FROM so the relay sees a sender it is configured for.
    """
    subject = os.environ.get("TICKET_REPLY_SUBJECT", "Re: IR submission {submission_id}").format(
        submission_id=submission_id
    )
    lines = [
        f"Jotform submission {submission_id} was edited by the submitter ({modified}).",
        "",
        "Changes:" if changes else "No field-level changes were detected.",
        *[f"- {change}" for change in changes],
        "",
        f"View this submission in NocoDB: {_nocodb_client.record_url(record_id)}",
    ]
    msg = EmailMessage()
    msg["From"] = sender_email or MAIL_FROM
    msg["To"] = TICKET_EMAIL
    msg["Subject"] = subject
    msg.set_content("\n".join(lines))
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as s:
        s.send_message(msg, from_addr=MAIL_FROM)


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
    pdfs = existing(n for n in generated if n.lower().endswith(".pdf"))
    if pdfs:
        attachments["PDF"] = pdfs
    return attachments


def accessibility_summary(folder, metadata):
    """Combined html of the generated summary reports, or None when there are none."""
    parts = [
        (folder / n).read_text(encoding="utf-8")
        for n in (metadata.get("generated") or [])
        if n.endswith("_summary-report.html") and (folder / n).is_file()
    ]
    return "\n".join(parts) or None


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

    handed_off = set()
    approval_table = os.environ.get("NOCODB_APPROVAL_SOURCE_TABLE_ID", "mjp62hh84y09xpa")
    if _nocodb_client.table_id == approval_table:
        handoff = ApprovalHandoff(
            _nocodb_client, _libanswers_client, _sync_store, OUT_DIR,
            Path(os.environ.get("METADATA_REVIEW_DIR", str(OUT_DIR.parent / "metadata_review"))),
            os.environ.get("NOCODB_METADATA_REVIEW_TABLE_ID", "mgc9balyfapjovr"),
            API_URL, API_KEY, send_approval_notification,
        )
        try:
            counts["failed"] += handoff.poll(excluded_ids=pending_failures)
            handed_off = handoff.blocked_ids()
        except Exception:
            log.exception("Approval polling failed; skipping submission synchronization")
            return

    for sub in fetch_submissions():
        submission_id = str(sub["id"])
        if sub.get("status") == "DELETED" or submission_id in pending_failures or submission_id in handed_off:
            continue
        modified = last_modified(sub)
        state = _sync_store.get(submission_id)
        on_disk = on_disk_version(submission_id)
        kind = submission_kind(state, on_disk, modified)

        if kind == "unchanged":
            counts["unchanged"] += 1
            log.info("Submission skipped as unchanged", extra={"jotform_submission_id": submission_id})
            continue

        is_new = kind == "new" or not (state and state.jotform_modified)
        try:
            previous_metadata = load_saved_metadata(submission_id)
            metadata = save_submission(sub)
            log.info(
                "Local download/conversion completed",
                extra={"jotform_submission_id": submission_id},
            )

            local_files = metadata.get("files") or []
            folder = OUT_DIR / submission_id
            history = [event(
                "submission_received" if is_new else "submission_edited",
                {"modified": modified, "files": file_hashes(folder, metadata.get("originals") or [])},
                dedupe_key=modified,
            )]
            if metadata.get("generated"):
                history.append(event(
                    "conversion_completed",
                    {"modified": modified, "files": file_hashes(folder, metadata["generated"])},
                    dedupe_key=modified,
                ))
            _sync_store.record_event(submission_id, *history)
            fields = map_submitter_and_generated(metadata, local_files)
            if (
                _nocodb_client.table_id == approval_table and state
                and state.jotform_modified and modified > state.jotform_modified
            ):
                fields["Approved"] = False
            changes = describe_changes(previous_metadata, fields)
            reports = accessibility_reports(folder, metadata)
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
                },
                dedupe_key=modified,
            ))
            notification_sent = _sync_store.has_step(submission_id, modified, "notification_sent")
            fields["Status"] = (
                STATUS_AUTO_RESPONDED if notification_sent
                else STATUS_INITIAL if is_new else STATUS_UPDATED
            )
            summary_html = accessibility_summary(folder, metadata)
            if summary_html:
                fields["Accessibility summary"] = summary_html
            # NocoDB is the system of record, so it is synchronized first and its
            # ID is persisted before any LibAnswers call is attempted.
            record_id = sync_nocodb(submission_id, state.nocodb_record_id if state else None, fields)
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
                _nocodb_client.replace_attachments(record_id, field_name, paths)
            log.info("NocoDB attachments uploaded", extra={"jotform_submission_id": submission_id})

            if not ticket_id:
                submitter = metadata.get("submitter") or {}
                ticket_id = _libanswers_client.create_ticket(
                    str(submitter.get("name") or fields.get("Author Name") or ""),
                    str(fields.get("Email") or submitter.get("email") or ""),
                    f"IR submission {submission_id}",
                    ticket_details(submission_id, fields, record_id, reports),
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
            elif not is_new and not _sync_store.has_step(submission_id, modified, "edit_reply_sent"):
                submitter = metadata.get("submitter") or {}
                sender = str(fields.get("Email") or submitter.get("email") or "") or None
                send_ticket_reply(submission_id, fields, record_id, changes, modified, sender)
                _sync_store.mark_step(submission_id, modified, "edit_reply_sent", [event(
                    "edit_reply_smtp_accepted",
                    {"ticket_id": ticket_id, "modified": modified, "delivery_confirmed": False},
                    dedupe_key=modified,
                )])
                log.info(
                    "LibAnswers reply emailed",
                    extra={"jotform_submission_id": submission_id, "ticket_id": ticket_id},
                )

            if not _sync_store.has_step(submission_id, modified, "ticket_prepared"):
                if reports:
                    _libanswers_client.update_ticket_details(
                        ticket_id, ticket_details(submission_id, fields, record_id, reports)
                    )
                _sync_store.mark_step(submission_id, modified, "ticket_prepared")

            if needs_notification or notification_sent:
                if not notification_sent:
                    _sync_store.prepare_notification(
                        submission_id, modified, ticket_id, record_id,
                        ticket_details(
                            submission_id, fields, record_id, reports,
                            notified=True, missing_source=missing_source,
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
            _sync_store.record_failure(submission_id, "submission_processing_failed", exc)
            log.exception(
                "Failed processing submission",
                extra={"jotform_submission_id": submission_id},
            )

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
    logging.basicConfig(level=logging.INFO, handlers=[handler])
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
