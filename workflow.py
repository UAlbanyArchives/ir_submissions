"""Single-table approval, author review, and embargo workflow."""

import calendar
import hashlib
import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests

from integrations import PermanentHttpError, request_with_retry
from state_store import event


log = logging.getLogger("ir_submissions")
EASTERN = ZoneInfo("America/New_York")
PERIOD_MONTHS = {"6 months": 6, "1 year": 12, "2 years": 24}
ATTACHMENT_HOST = ("https", "process.archives.albany.edu", 443)
APPROVAL_STEP = "approval"
SUBMISSION_STAGE = "1-Submission"
APPROVED_STAGE = "2-Approved"
EMBARGOED_STAGE = "3-Embargoed"
PUBLISHED_STAGE = "4-Published"
REVIEW_COMPLETE_STATUS = "Review complete"


def release_date(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format") from None
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must be a date in YYYY-MM-DD format")
    return parsed


def add_months(day, months):
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def period_value(fields):
    value = fields.get("Embargo Period")
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("Invalid Embargo Period")
    value = value.strip().lower()
    if value not in {*PERIOD_MONTHS, "permanent", ""}:
        raise ValueError(f"Unrecognized Embargo Period: {value!r}")
    return value


def released(value, field, now):
    return now >= datetime.combine(release_date(value, field), time(12), EASTERN)


class StageWorkflow:
    def __init__(self, source, libanswers, store, jotform_url, jotform_key, send_approval, conversion_warnings):
        self.source = source
        self.libanswers = libanswers
        self.store = store
        self.jotform_url = jotform_url.rstrip("/")
        self.jotform_key = jotform_key
        self.send_approval = send_approval
        self.conversion_warnings = conversion_warnings

    def _download(self, attachment):
        if not isinstance(attachment, dict):
            raise RuntimeError("Unexpected NocoDB attachment")
        addresses = [attachment.get(key) for key in ("signedPath", "signedUrl", "url")]
        addresses = [address for address in addresses if isinstance(address, str) and address]
        if not addresses:
            raise RuntimeError("NocoDB attachment has no downloadable URL")

        def origin(url):
            try:
                parts = urlsplit(url)
                if parts.username is not None or parts.password is not None:
                    return None
                if parts.scheme not in ("http", "https") or not parts.hostname:
                    return None
                return (parts.scheme, parts.hostname.lower(),
                        parts.port or (443 if parts.scheme == "https" else 80))
            except ValueError:
                return None

        source_origin = origin(self.source.base_url)
        if source_origin is None:
            raise RuntimeError("Invalid NocoDB base URL")
        trusted = {source_origin, ATTACHMENT_HOST}
        urls = [urljoin(self.source.base_url + "/", address) for address in addresses]
        url = next((candidate for candidate in urls if origin(candidate) in trusted), None)
        if url is None:
            raise RuntimeError("NocoDB attachment URL has an untrusted destination")
        seen = set()
        for _ in range(6):
            current_origin = origin(url)
            if current_origin not in trusted or url in seen:
                raise RuntimeError("NocoDB attachment redirect has an untrusted or repeated destination")
            seen.add(url)
            headers = {"Accept-Encoding": "identity"}
            if current_origin == source_origin:
                headers.update(self.source._headers())
                get = self.source.session.get
            else:
                get = requests.get
            try:
                response = get(
                    url, headers=headers, timeout=self.source.timeout,
                    allow_redirects=False, stream=True,
                )
                try:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location")
                        if not location:
                            raise RuntimeError("NocoDB attachment redirect has no destination")
                        url = urljoin(url, location)
                        continue
                    if response.status_code != 200:
                        raise RuntimeError(f"NocoDB attachment download returned HTTP {response.status_code}")
                    if response.headers.get("Content-Range"):
                        raise RuntimeError("NocoDB attachment download returned partial content")
                    content = response.content
                    length = response.headers.get("Content-Length")
                    if length is not None:
                        if not length.isascii() or not length.isdecimal():
                            raise RuntimeError("NocoDB attachment has an invalid Content-Length")
                        encoding = response.headers.get("Content-Encoding", "").strip().lower()
                        transferred = response.raw.tell() if encoding and encoding != "identity" else len(content)
                        if transferred != int(length):
                            raise RuntimeError("NocoDB attachment download is incomplete")
                    return content
                finally:
                    response.close()
            except requests.RequestException:
                raise RuntimeError("Could not download NocoDB attachment") from None
        raise RuntimeError("NocoDB attachment exceeded the redirect limit")

    def _attachments(self, fields):
        result = {}
        for name in ("Display HTML", "PDF"):
            items = fields.get(name)
            if not isinstance(items, list):
                raise RuntimeError(f"Missing or invalid NocoDB attachment field {name}")
            result[name] = []
            for item in items:
                if not isinstance(item, dict):
                    raise RuntimeError(f"Unexpected attachment in {name}")
                filename = item.get("title") or item.get("filename")
                if not isinstance(filename, str) or not filename or Path(filename).name != filename:
                    raise RuntimeError(f"Invalid attachment filename in {name}")
                result[name].append({"name": filename, "content": self._download(item)})
        return result

    def _jotform_request(self, method, submission_id):
        response = request_with_retry(
            method, f"{self.jotform_url}/submission/{submission_id}",
            headers={"APIKEY": self.jotform_key}, timeout=60,
            max_attempts=4 if method == "GET" else 1, allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"Jotform API returned HTTP {response.status_code}")
        return response

    def _jotform(self, submission_id):
        data = self._jotform_request("GET", submission_id).json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), dict):
            raise RuntimeError("Unexpected Jotform submission response")
        return data["content"]

    def _initialize(self, record_id, fields, now):
        key = f"nocodb:{record_id}"
        if self.store.has_step(key, APPROVAL_STEP, "dates_initialized"):
            return
        starts = [item for item in self.store.events(key) if item["event_type"] == "approval_started"]
        if starts:
            approved = release_date(starts[0]["details"]["date"], "Approval date")
        else:
            approved = now.astimezone(EASTERN).date()
            self.store.record_event(key, event("approval_started", {"date": approved.isoformat()},
                                               dedupe_key="initial"))
        period = period_value(fields)
        for name in ("Author Review Release", "Embargo Release", "Embargo Period"):
            if name not in fields:
                raise RuntimeError(f"NocoDB response is missing field {name!r}")
        updates = {}
        if not fields["Author Review Release"]:
            updates["Author Review Release"] = (approved + timedelta(days=7)).isoformat()
        if period in PERIOD_MONTHS and not fields["Embargo Release"]:
            updates["Embargo Release"] = add_months(approved, PERIOD_MONTHS[period]).isoformat()
        if updates:
            self.source.update_record(record_id, updates)
            current = self.source.get_record(record_id)["fields"]
            if current.get("Stage") != APPROVED_STAGE:
                raise RuntimeError("Approval changed while initializing release dates")
            for name in updates:
                release_date(current.get(name), name)
        self.store.mark_step(key, APPROVAL_STEP, "dates_initialized")

    def _transition(self, record_id, fields, now):
        stage = fields.get("Stage")
        if stage not in (APPROVED_STAGE, EMBARGOED_STAGE):
            return
        period = period_value(fields)
        if stage == APPROVED_STAGE:
            if not released(fields.get("Author Review Release"), "Author Review Release", now):
                return
        if period == "permanent":
            target = EMBARGOED_STAGE
        elif period:
            target = (PUBLISHED_STAGE if released(fields.get("Embargo Release"), "Embargo Release", now)
                      else EMBARGOED_STAGE)
        else:
            target = PUBLISHED_STAGE
        if target != stage:
            self.source.update_record(record_id, {"Stage": target})
            if self.source.get_record(record_id)["fields"].get("Stage") != target:
                raise RuntimeError(f"NocoDB did not confirm transition to {target}")
            submission_id = str(fields.get("Submission ID") or f"nocodb:{record_id}")
            self.store.record_event(submission_id, event(
                "nocodb_stage_changed", {"record_id": record_id, "from": stage, "to": target}
            ))

    def _finish_approval(self, record_id, fields, now):
        key = f"nocodb:{record_id}"
        if not self.store.has_step(key, APPROVAL_STEP, "dates_initialized"):
            return
        submission_id = str(fields.get("Submission ID") or "")
        if not submission_id.isdigit():
            raise RuntimeError("Approved record has a missing or invalid Submission ID")
        state = self.store.get(submission_id)
        if not state:
            raise RuntimeError("Approved submission has no synchronization state")
        if state.nocodb_record_id != record_id:
            raise RuntimeError("Approved record does not match the stored NocoDB record ID")
        if not state.libanswers_ticket_id:
            raise RuntimeError("Approved submission has no stored LibAnswers ticket reference")
        if not state.jotform_modified:
            raise RuntimeError("Approved submission has no synchronized Jotform timestamp")
        version = state.jotform_modified
        if self.store.has_step(key, version, "ticket_closed"):
            return
        if not self.store.has_step(key, version, "jotform_deleted"):
            try:
                submission = self._jotform(submission_id)
            except PermanentHttpError as exc:
                if exc.status_code != 404 or not self.store.has_step(key, version, "email_sent"):
                    raise
                submission = {"status": "DELETED"}
            if submission.get("status") != "DELETED":
                modified = submission.get("updated_at") or submission.get("created_at") or ""
                if modified != state.jotform_modified:
                    raise RuntimeError("Jotform submission changed after approval")
                attachments = self._attachments(fields)
                warnings = self.conversion_warnings(submission_id, version)
                digest = self._email_digest(fields, attachments, warnings)
                emails = [
                    item for item in self.store.events(key)
                    if item["event_type"] == "approval_email_smtp_accepted"
                    and item["details"].get("modified") == version
                ]
                if not emails or emails[-1]["details"].get("content_sha256") != digest:
                    self.send_approval(submission_id, fields, attachments, warnings)
                    details = {"delivery_confirmed": False, "modified": version,
                               "content_sha256": digest}
                    self.store.mark_step(key, version, "email_sent", [event(
                        "approval_email_smtp_accepted", details,
                    )])
                    self.store.record_event(submission_id, event(
                        "approval_email_smtp_accepted", details,
                        dedupe_key=f"{record_id}:{version}:{digest}",
                    ))
                current = self.source.get_record(record_id)["fields"]
                if current.get("Stage") not in (APPROVED_STAGE, EMBARGOED_STAGE, PUBLISHED_STAGE):
                    raise RuntimeError("Approval changed before Jotform deletion")
                if (current.get("Stage") == APPROVED_STAGE
                        or not released(current.get("Author Review Release"), "Author Review Release", now)):
                    return
                current_warnings = self.conversion_warnings(submission_id, version)
                if self._email_digest(current, self._attachments(current), current_warnings) != digest:
                    raise RuntimeError("Approval email content changed before Jotform deletion")
                submission = self._jotform(submission_id)
                if (submission.get("status") != "DELETED"
                        and (submission.get("updated_at") or submission.get("created_at") or "")
                        != state.jotform_modified):
                    raise RuntimeError("Jotform submission changed before deletion")
                if submission.get("status") != "DELETED":
                    current = self.source.get_record(record_id)["fields"]
                    if (current.get("Stage") not in (EMBARGOED_STAGE, PUBLISHED_STAGE)
                            or not released(current.get("Author Review Release"), "Author Review Release", now)):
                        raise RuntimeError("Author review is not complete before Jotform deletion")
                    result = self._jotform_request("DELETE", submission_id).json()
                    if not isinstance(result, dict) or result.get("responseCode") != 200:
                        raise RuntimeError("Jotform deletion was not confirmed")
            elif not self.store.has_step(key, version, "email_sent"):
                raise RuntimeError("Jotform submission was deleted before the approval email")
            self.store.mark_step(key, version, "jotform_deleted")
            self.store.record_event(submission_id, event(
                "jotform_submission_deleted", dedupe_key=f"{record_id}:{version}"
            ))
        self.libanswers.close_ticket(state.libanswers_ticket_id)
        self.store.mark_step(key, version, "ticket_closed")
        self.store.record_event(submission_id, event(
            "ticket_closed", {"ticket_id": state.libanswers_ticket_id}, dedupe_key=f"{record_id}:{version}"
        ))

    @staticmethod
    def _email_digest(fields, attachments, warnings):
        contents = {
            name: [(item["name"], hashlib.sha256(item["content"]).hexdigest()) for item in files]
            for name, files in attachments.items()
        }
        data = [fields.get("Email"), fields.get("Author Name"), contents, warnings]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def poll(self, excluded_ids=(), now=None):
        now = now or datetime.now(EASTERN)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Workflow time must include a time zone")
        failed = 0
        for record in self.source.iter_records():
            if not isinstance(record, dict) or record.get("id") is None:
                raise RuntimeError("Unexpected NocoDB record")
            record_id = str(record["id"])
            fields = record.get("fields")
            if not isinstance(fields, dict) or record.get("field_errors"):
                raise RuntimeError("Unexpected NocoDB record fields")
            submission_id = str(fields.get("Submission ID") or "")
            if submission_id in excluded_ids or fields.get("Stage") not in (
                APPROVED_STAGE, EMBARGOED_STAGE, PUBLISHED_STAGE
            ):
                continue
            try:
                fields = self.source.get_record(record_id)["fields"]
                if fields.get("Stage") not in (APPROVED_STAGE, EMBARGOED_STAGE, PUBLISHED_STAGE):
                    continue
                if fields.get("Status") != REVIEW_COMPLETE_STATUS:
                    self.source.update_record(record_id, {"Status": REVIEW_COMPLETE_STATUS})
                    fields = self.source.get_record(record_id)["fields"]
                    if fields.get("Stage") not in (APPROVED_STAGE, EMBARGOED_STAGE, PUBLISHED_STAGE):
                        continue
                    if fields.get("Status") != REVIEW_COMPLETE_STATUS:
                        raise RuntimeError("NocoDB did not confirm review complete status")
                if fields.get("Stage") == APPROVED_STAGE:
                    self._initialize(record_id, fields, now)
                    fields = self.source.get_record(record_id)["fields"]
                self._finish_approval(record_id, fields, now)
                fields = self.source.get_record(record_id)["fields"]
                previous_stage = fields.get("Stage")
                self._transition(record_id, fields, now)
                fields = self.source.get_record(record_id)["fields"]
                if (previous_stage == APPROVED_STAGE
                        and fields.get("Stage") in (EMBARGOED_STAGE, PUBLISHED_STAGE)):
                    self._finish_approval(record_id, fields, now)
                self.store.record_recovery(submission_id, "approval_workflow_recovered")
            except Exception as exc:
                failed += 1
                self.store.record_failure(submission_id or f"nocodb:{record_id}", "approval_workflow_failed", exc)
                log.exception("Approval workflow failed for record %s", record_id)
        return failed
