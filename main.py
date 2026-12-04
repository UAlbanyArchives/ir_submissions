import json
import logging
import os
import smtplib
import subprocess
import time
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
import yaml

from config import Config
from integrations import LibAnswersClient, NocoDBClient, PermanentHttpError
from mapper import map_submitter_and_generated
from state_store import SyncState, SyncStateStore
from accessibility_report_docx import create_report
from accessibility_report_summary import create_summary

API_KEY = os.environ["JOTFORM_API_KEY"]
FORM_ID = os.environ["JOTFORM_FORM_ID"]
API_URL = os.environ.get("JOTFORM_API_URL", "https://api.jotform.com")
OUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data"))
INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "300"))

SMTP_HOST = os.environ.get("SMTP_HOST", "localhost")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
# Must match the NocoDB Status select options exactly (including the "Inital" spelling).
STATUS_INITIAL = "Inital submission"
STATUS_UPDATED = "Updated submission"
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

def convert_docx(folder, name):
    """Make markdown and html copies with pandoc; returns names of the files created."""
    created = []
    for fmt, ext in (("gfm", ".md"), ("html", ".html")):
        out = Path(name).with_suffix(ext).name
        try:
            subprocess.run(
                ["pandoc", str(folder / name), "-f", "docx", "-t", fmt, "-o", str(folder / out)],
                check=True, capture_output=True, text=True, timeout=120,
            )
            created.append(out)
            if fmt == "html":
                created.extend(check_accessibility(folder, out))
        except Exception as e:
            log.warning("pandoc failed for %s -> %s: %s", name, out, getattr(e, "stderr", e))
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
    for qid, answer in sorted(
        sub.get("answers", {}).items(), key=lambda kv: int(kv[1].get("order") or 0)
    ):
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
                    created = convert_docx(folder, name)
                    files.extend(created)
                    generated.extend(created)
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


def ticket_details(submission_id, fields, record_id):
    """Build the text of a new LibAnswers ticket."""
    edit_base = os.environ.get("JOTFORM_EDIT_URL_BASE", "https://albany.jotform.com/edit").rstrip("/")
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
        f"Edit this submission (for the submitter): {edit_base}/{submission_id}",
    ]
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

    return {
        "Original File": existing(metadata.get("originals") or []),
        "Display HTML": existing(
            n for n in generated if n.lower().endswith(".html") and not n.endswith(summary_suffix)
        ),
        "Markdown": existing(n for n in generated if n.lower().endswith(".md")),
        "Accessibility report": existing(n for n in generated if n.lower().endswith(".docx")),
    }


def accessibility_summary(folder, metadata):
    """Combined html of the generated summary reports, or None when there are none."""
    parts = [
        (folder / n).read_text(encoding="utf-8")
        for n in (metadata.get("generated") or [])
        if n.endswith("_summary-report.html") and (folder / n).is_file()
    ]
    return "\n".join(parts) or None


def poll():
    global _sync_store, _libanswers_client, _nocodb_client
    counts = {"new": 0, "updated": 0, "unchanged": 0, "failed": 0}
    log.info("Poll cycle started")
    if _sync_store is None:
        _sync_store = SyncStateStore(os.environ.get("STATE_DB_PATH", str(OUT_DIR / "sync.sqlite3")))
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

    for sub in fetch_submissions():
        submission_id = str(sub["id"])
        if sub.get("status") == "DELETED":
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
            fields = map_submitter_and_generated(metadata, local_files)
            changes = describe_changes(previous_metadata, fields)
            fields["Status"] = STATUS_INITIAL if is_new else STATUS_UPDATED
            summary_html = accessibility_summary(folder, metadata)
            if summary_html:
                fields["Accessibility summary"] = summary_html
            # NocoDB is the system of record, so it is synchronized first and its
            # ID is persisted before any LibAnswers call is attempted.
            record_id = sync_nocodb(submission_id, state.nocodb_record_id if state else None, fields)
            for field_name, paths in attachment_files(folder, metadata).items():
                _nocodb_client.replace_attachments(record_id, field_name, paths)
            log.info("NocoDB attachments uploaded", extra={"jotform_submission_id": submission_id})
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
            _sync_store.save_relationship(relationship)

            if ticket_id:
                submitter = metadata.get("submitter") or {}
                sender = str(submitter.get("email") or fields.get("Email") or "") or None
                send_ticket_reply(submission_id, fields, record_id, changes, modified, sender)
                log.info(
                    "LibAnswers reply emailed",
                    extra={"jotform_submission_id": submission_id, "ticket_id": ticket_id},
                )
            else:
                submitter = metadata.get("submitter") or {}
                ticket_id = _libanswers_client.create_ticket(
                    str(submitter.get("name") or fields.get("Author Name") or ""),
                    str(submitter.get("email") or fields.get("Email") or ""),
                    f"IR submission {submission_id}",
                    ticket_details(submission_id, fields, record_id),
                )
                relationship.libanswers_ticket_id = ticket_id
                _sync_store.save_relationship(relationship)
                log.info(
                    "LibAnswers ticket created",
                    extra={"jotform_submission_id": submission_id, "ticket_id": ticket_id},
                )

            relationship.jotform_modified = modified
            relationship.last_synced = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            _sync_store.save_relationship(relationship)
            counts["new" if is_new else "updated"] += 1
            log.info(
                "Submission synchronized",
                extra={"jotform_submission_id": submission_id, "status": "new" if is_new else "updated"},
            )
        except Exception:
            counts["failed"] += 1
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
