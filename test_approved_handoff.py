import base64
import copy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

import approved_handoff
from approved_handoff import ApprovalHandoff
from integrations import LibAnswersClient, PermanentHttpError
from state_store import SyncState, SyncStateStore


class Response:
    def __init__(self, value):
        self.value = value
        self.status_code = 200

    def json(self):
        return copy.deepcopy(self.value)


class DownloadResponse:
    def __init__(self, status=200, content=b"file", headers=None):
        self.status_code = status
        self.content = content
        self.headers = headers or {}
        self.raw = SimpleNamespace(tell=lambda: len(content))
        self.closed = False

    def close(self):
        self.closed = True


class FakeHandoff(ApprovalHandoff):
    def __init__(self, tmp_path):
        source = SimpleNamespace(
            base_url="https://nocodb.example", base_id="base", table_id="source",
            api_version="v3", timeout=60, session=None,
        )
        self.ticket = SimpleNamespace(close_ticket=lambda ref: self.events.append(("close", ref)))
        store = SyncStateStore(str(tmp_path / "state.sqlite"))
        output = tmp_path / "etd_submissions"
        package = output / "123"
        package.mkdir(parents=True)
        (package / "document.docx").write_bytes(b"document")
        store.save_relationship(SyncState(
            "123", "https://libanswers.example/admin/ticket?qid=42", "1",
            str(package), "2026-01-02", "",
        ))
        super().__init__(source, self.ticket, store, output, tmp_path / "metadata_review",
                         "destination", "https://jotform.example", "token", self.notify)
        self.events = []
        self.files = {"source-file": b"document", "staff-file": b"staff attachment",
                      "html-file": b"html", "pdf-file": b"pdf"}
        self.rows = {
            "source": {
                "1": {"id": 1, "fields": {
                    "Submission ID": "123", "Title": "Reviewed", "Approved": True,
                    "Email": "author@example.com", "Author Name": "Author",
                    "Status": "Reviewed", "UpdatedAt": "2026-01-03T00:00:00Z",
                    "Original File": [{"title": "document.docx", "key": "source-file", "size": 8}],
                    "Display HTML": [{"title": "document.html", "key": "html-file"}],
                    "PDF": [{"title": "document.pdf", "key": "pdf-file"}],
                    "Staff File": [{"title": "staff.txt", "key": "staff-file", "size": 16}],
                }}
            },
            "destination": {},
        }
        fields = [
            {"id": "submission", "title": "Submission ID", "type": "SingleLineText"},
            {"id": "title", "title": "Title", "type": "SingleLineText"},
            {"id": "email", "title": "Email", "type": "Email"},
            {"id": "author", "title": "Author Name", "type": "SingleLineText"},
            {"id": "original", "title": "Original File", "type": "Attachment"},
            {"id": "html", "title": "Display HTML", "type": "Attachment"},
            {"id": "pdf", "title": "PDF", "type": "Attachment"},
            {"id": "staff", "title": "Staff File", "type": "Attachment"},
            {"id": "updated", "title": "UpdatedAt", "type": "LastModifiedTime"},
        ]
        self.schemas = {
            "source": fields + [
                {"id": "approved", "title": "Approved", "type": "Checkbox"},
                {"id": "status", "title": "Status", "type": "SingleSelect"},
            ],
            "destination": fields,
        }
        self.jotform = {"status": "ACTIVE", "updated_at": "2026-01-02"}
        self.fail_create = False
        self.fail_upload = False
        self.reject_delete = False

    def notify(self, submission_id, fields, attachments):
        if not all(attachments.get(name) for name in ("Original File", "Display HTML", "PDF")):
            raise RuntimeError("Missing approval email attachments")
        self.events.append(("approval", submission_id, fields["Email"],
                            {name: [file["content"] for file in attachments[name]]
                             for name in ("Original File", "Display HTML", "PDF")}))

    def _jotform(self, submission_id):
        return copy.deepcopy(self.jotform)

    def _download(self, attachment):
        return self.files[attachment["key"]]

    def _request(self, method, url, **kwargs):
        path = urlsplit(url).path.split("/")
        if "meta" in path:
            return Response({"fields": self.schemas[path[-1]]})
        table = path[path.index("data") + 2]
        rows = self.rows[table]
        records_index = path.index("records")
        rest = path[records_index + 1:]
        if method == "GET" and not rest:
            where = (kwargs.get("params") or {}).get("where", "")
            values = list(rows.values())
            if where == "(Approved,checked)":
                values = [row for row in values if row["fields"].get("Approved") is True]
            elif where.startswith("(Submission ID,eq,"):
                submission_id = where[len("(Submission ID,eq,"):-1]
                values = [row for row in values if row["fields"].get("Submission ID") == submission_id]
            return Response({"records": values, "next": None})
        if method == "GET":
            if rest[0] not in rows:
                raise PermanentHttpError("missing", 404)
            return Response(rows[rest[0]])
        if method == "POST" and not rest:
            self.events.append(("create", table))
            if self.fail_create:
                raise requests.Timeout("uncertain creation")
            fields = copy.deepcopy(kwargs["json"][0]["fields"])
            fields.update({"Original File": [], "Display HTML": [], "PDF": [],
                           "Staff File": [], "UpdatedAt": "new"})
            rows["2"] = {"id": 2, "fields": fields}
            return Response({"records": [rows["2"]]})
        if method == "PATCH":
            row = rows[str(kwargs["json"][0]["id"])]
            row["fields"].update(kwargs["json"][0]["fields"])
            return Response({})
        if method == "POST" and "upload" in rest:
            if self.fail_upload:
                self.fail_upload = False
                raise requests.Timeout("uncertain upload")
            row = rows[rest[0]]
            field_id = rest[2]
            name = next(f["title"] for f in self.schemas[table] if f["id"] == field_id)
            payload = kwargs["json"]
            content = base64.b64decode(payload["file"])
            key = f"copy-{len(self.files)}"
            self.files[key] = content
            row["fields"][name].append({"title": payload["filename"], "key": key, "size": len(content)})
            self.events.append(("upload", name))
            return Response({})
        if method == "DELETE":
            self.events.append(("delete", table))
            assert kwargs["json"] == [{"id": 1}]
            assert "params" not in kwargs
            item = kwargs["json"][0]
            if self.reject_delete:
                raise PermanentHttpError("delete rejected", 403)
            del rows[str(item["id"])]
            return Response({})
        raise AssertionError((method, url, kwargs))


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    flow = FakeHandoff(tmp_path)

    def jotform_request(method, url, **kwargs):
        assert method == "DELETE"
        flow.events.append(("delete", "jotform"))
        flow.jotform["status"] = "DELETED"
        return Response({"responseCode": 200})

    monkeypatch.setattr(approved_handoff, "request_with_retry", jotform_request)
    return flow


def test_handoff_copies_staff_attachments_and_then_deletes(workflow):
    workflow.poll()

    destination = workflow.rows["destination"]["2"]["fields"]
    assert destination["Title"] == "Reviewed"
    assert "Approved" not in destination and "Status" not in destination
    assert workflow.files[destination["Staff File"][0]["key"]] == b"staff attachment"
    assert (workflow.review_dir / "123" / "document.docx").read_bytes() == b"document"
    assert not (workflow.output_dir / "123").exists()
    assert not workflow.rows["source"]
    assert workflow.events.index(("delete", "source")) < workflow.events.index(("delete", "jotform"))
    approval = next(event for event in workflow.events if event[0] == "approval")
    assert approval[1:] == ("123", "author@example.com",
                            {"Original File": [b"document"], "Display HTML": [b"html"], "PDF": [b"pdf"]})
    assert workflow.events.index(approval) < workflow.events.index(("delete", "source"))
    assert workflow._all()[0]["approval_email_sent"] is True
    assert workflow.events[-1] == ("close", "https://libanswers.example/admin/ticket?qid=42")
    assert workflow._all()[0]["stage"] == "done"
    workflow.poll()
    assert workflow.events.count(("delete", "jotform")) == 1


def test_existing_destination_stops_without_deleting(workflow):
    workflow.rows["destination"]["8"] = {"id": 8, "fields": {"Submission ID": "123"}}
    workflow.poll()
    assert workflow.rows["source"]
    assert not workflow.events
    assert (workflow.output_dir / "123").exists()


def test_uncertain_create_stops_instead_of_creating_twice(workflow):
    workflow.fail_create = True
    workflow.poll()
    workflow.fail_create = False
    workflow.poll()
    assert workflow.events.count(("create", "destination")) == 1
    assert workflow._all()[0]["stage"] == "creating"
    assert workflow.rows["source"]


def test_create_response_lost_reuses_created_record(workflow):
    original_request = workflow._request
    failed = []

    def request(method, url, **kwargs):
        response = original_request(method, url, **kwargs)
        if method == "POST" and url.endswith("/destination/records") and not failed:
            failed.append(True)
            raise requests.Timeout("creation succeeded but response was lost")
        return response

    workflow._request = request
    workflow.poll()
    assert workflow._all()[0]["stage"] == "creating"
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert workflow.events.count(("create", "destination")) == 1
    assert len(workflow.rows["destination"]) == 1


def test_connection_timeout_before_creation_retries(workflow):
    original_request = workflow._request
    failed = []

    def request(method, url, **kwargs):
        if method == "POST" and url.endswith("/destination/records") and not failed:
            failed.append(True)
            raise requests.ConnectTimeout("connection timed out")
        return original_request(method, url, **kwargs)

    workflow._request = request
    workflow.poll()
    assert workflow._all()[0]["stage"] == "prepared"
    assert workflow.rows["source"]
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert len(workflow.rows["destination"]) == 1


def test_upload_failure_retries_without_duplicate_attachments(workflow):
    workflow.fail_upload = True
    workflow.poll()
    assert workflow._all()[0]["stage"] == "created"
    assert workflow.rows["source"]
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert len(workflow.rows["destination"]["2"]["fields"]["Original File"]) == 1


def test_upload_response_lost_after_success_does_not_duplicate(workflow):
    original_request = workflow._request
    failed = []

    def request(method, url, **kwargs):
        response = original_request(method, url, **kwargs)
        if method == "POST" and url.endswith("/upload") and not failed:
            failed.append(True)
            raise requests.Timeout("upload succeeded but response was lost")
        return response

    workflow._request = request
    workflow.poll()
    assert workflow._all()[0]["stage"] == "created"
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert len(workflow.rows["destination"]["2"]["fields"]["Original File"]) == 1


def test_nocodb_renamed_attachments_are_verified_and_not_reuploaded(workflow):
    original_request = workflow._request
    names = {}
    notify = workflow.send_approval

    def request(method, url, **kwargs):
        response = original_request(method, url, **kwargs)
        if method == "POST" and url.endswith("/upload"):
            field_id = urlsplit(url).path.split("/")[-2]
            name = next(field["title"] for field in workflow.schemas["destination"]
                        if field["id"] == field_id)
            item = workflow.rows["destination"]["2"]["fields"][name][-1]
            filename = Path(item["title"])
            item["title"] = f"{filename.stem}_ab123{filename.suffix}"
        return response

    def capture(submission_id, fields, attachments):
        names.update({field: [file["name"] for file in files]
                      for field, files in attachments.items()})
        notify(submission_id, fields, attachments)

    workflow._request = request
    workflow.send_approval = capture
    workflow.reject_delete = True
    workflow.poll()
    assert workflow._all()[0]["stage"] == "deleting_source"
    assert names["Original File"] == ["document.docx"]
    assert names["Display HTML"] == ["document.html"]
    assert names["PDF"] == ["document.pdf"]
    uploads = [event for event in workflow.events if event[0] == "upload"]
    workflow.reject_delete = False
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert [event for event in workflow.events if event[0] == "upload"] == uploads


def test_corrupt_destination_attachment_blocks_handoff_and_retries(workflow, caplog):
    original_request = workflow._request
    corrupted = []

    def request(method, url, **kwargs):
        response = original_request(method, url, **kwargs)
        if method == "POST" and "/fields/pdf/upload" in url and not corrupted:
            item = workflow.rows["destination"]["2"]["fields"]["PDF"][-1]
            workflow.files[item["key"]] = b"corrupted"
            corrupted.append(True)
        return response

    workflow._request = request
    assert workflow.poll() == 1
    assert "attachments do not match the source for field 'PDF'" in caplog.text
    assert workflow.rows["source"]
    assert not any(event[0] == "approval" for event in workflow.events)
    assert workflow.poll() == 0
    assert workflow._all()[0]["stage"] == "done"


def test_duplicate_attachments_are_counted_during_verification(workflow, caplog):
    workflow.rows["source"]["1"]["fields"]["Display HTML"].append(
        {"title": "second.html", "key": "html-file"}
    )
    original_request = workflow._request
    removed = []

    def request(method, url, **kwargs):
        response = original_request(method, url, **kwargs)
        if method == "POST" and "/fields/html/upload" in url:
            items = workflow.rows["destination"]["2"]["fields"]["Display HTML"]
            if len(items) == 2 and not removed:
                items.pop()
                removed.append(True)
        return response

    workflow._request = request
    workflow.poll()
    assert "field 'Display HTML' (expected 2, found 1)" in caplog.text
    assert workflow.rows["source"]
    assert not any(event[0] == "approval" for event in workflow.events)
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"


def test_delete_failure_preserves_jotform_and_ticket(workflow):
    workflow.reject_delete = True
    workflow.poll()
    assert workflow._all()[0]["stage"] == "deleting_source"
    assert workflow.rows["source"]
    assert workflow.jotform["status"] == "ACTIVE"
    assert not any(event[0] == "close" for event in workflow.events)
    workflow.reject_delete = False
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert sum(event[0] == "approval" for event in workflow.events) == 1


def test_jotform_success_response_does_not_require_immediate_get(workflow, monkeypatch):
    original_get = workflow._jotform
    deleted = []

    def get(submission_id):
        assert not deleted, "Jotform was queried immediately after deletion"
        return original_get(submission_id)

    def delete(method, submission_id):
        assert method == "DELETE"
        deleted.append(submission_id)
        return Response({"responseCode": 200})

    monkeypatch.setattr(workflow, "_jotform", get)
    monkeypatch.setattr(workflow, "_jotform_request", delete)
    assert workflow.poll() == 0
    assert deleted == ["123"]
    assert workflow._all()[0]["stage"] == "done"
    assert workflow.events[-1][0] == "close"


@pytest.mark.parametrize("response", [{"responseCode": 400}, {}, []])
def test_jotform_unsuccessful_delete_response_retries_without_closing(workflow, monkeypatch, caplog, response):
    results = [Response(response), Response({"responseCode": 200})]
    monkeypatch.setattr(workflow, "_jotform_request", lambda method, submission_id: results.pop(0))
    assert workflow.poll() == 1
    assert "Jotform deletion was not confirmed" in caplog.text
    assert workflow._all()[0]["stage"] == "deleting_jotform"
    assert not any(event[0] == "close" for event in workflow.events)
    assert workflow.poll() == 0
    assert workflow._all()[0]["stage"] == "done"


def test_jotform_invalid_delete_json_does_not_close_ticket(workflow, monkeypatch, caplog):
    class InvalidJSON:
        def json(self):
            raise ValueError("invalid JSON")

    monkeypatch.setattr(workflow, "_jotform_request", lambda method, submission_id: InvalidJSON())
    assert workflow.poll() == 1
    assert "Jotform deletion returned invalid JSON" in caplog.text
    assert workflow._all()[0]["stage"] == "deleting_jotform"
    assert not any(event[0] == "close" for event in workflow.events)


@pytest.mark.parametrize("deleted_response", ["status", "404"])
def test_jotform_delete_response_lost_retries_without_deleting_twice(workflow, monkeypatch, deleted_response):
    calls = []
    get_submission = workflow._jotform

    def get(submission_id):
        if deleted_response == "404" and workflow.jotform["status"] == "DELETED":
            raise PermanentHttpError("missing", 404)
        return get_submission(submission_id)

    def delete(method, submission_id):
        calls.append(submission_id)
        workflow.jotform["status"] = "DELETED"
        raise requests.Timeout("response lost")

    monkeypatch.setattr(workflow, "_jotform_request", delete)
    monkeypatch.setattr(workflow, "_jotform", get)
    assert workflow.poll() == 1
    assert workflow._all()[0]["stage"] == "deleting_jotform"
    assert not any(event[0] == "close" for event in workflow.events)
    assert workflow.poll() == 0
    assert workflow._all()[0]["stage"] == "done"
    assert calls == ["123"]


@pytest.mark.parametrize("finished", [False, True])
def test_legacy_email_timestamp_is_removed_without_resending(workflow, finished):
    workflow.reject_delete = not finished
    workflow.poll()
    handoff = workflow._all()[0]
    del handoff["approval_email_sent"]
    handoff["approval_email_sent_at"] = "2026-12-11T21:12:20+00:00"
    workflow._save(handoff)

    ApprovalHandoff(workflow.source, workflow.libanswers, workflow.store,
                    workflow.output_dir, workflow.review_dir, workflow.destination_table,
                    workflow.jotform_url, workflow.jotform_key, workflow.notify)
    migrated = workflow._all()[0]
    assert migrated["approval_email_sent"] is True
    assert "approval_email_sent_at" not in migrated
    workflow.reject_delete = False
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert sum(event[0] == "approval" for event in workflow.events) == 1


@pytest.mark.parametrize("missing", ["Display HTML", "PDF"])
def test_missing_conversion_delays_email_and_handoff_until_available(workflow, missing, caplog):
    attachment = workflow.rows["source"]["1"]["fields"][missing].pop()
    workflow.poll()
    assert "Missing approval email attachments" in caplog.text
    assert workflow._all()[0]["stage"] == "uploaded"
    assert workflow.rows["source"]
    assert (workflow.output_dir / "123").exists()
    assert not any(event[0] == "approval" for event in workflow.events)
    workflow.rows["source"]["1"]["fields"][missing].append(attachment)
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert sum(event[0] == "approval" for event in workflow.events) == 1


def test_approval_email_failure_retries_without_deleting_source(workflow):
    notify = workflow.send_approval
    workflow.send_approval = lambda *args: (_ for _ in ()).throw(OSError("SMTP unavailable"))
    workflow.poll()
    assert workflow._all()[0]["stage"] == "uploaded"
    assert workflow.rows["source"]
    assert workflow.jotform["status"] == "ACTIVE"
    workflow.send_approval = notify
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert sum(event[0] == "approval" for event in workflow.events) == 1


def test_changed_approval_attachment_is_emailed_again_on_retry(workflow):
    workflow.reject_delete = True
    workflow.poll()
    workflow.files["html-file"] = b"updated html"
    workflow.reject_delete = False
    workflow.poll()
    emails = [event for event in workflow.events if event[0] == "approval"]
    assert len(emails) == 2
    assert emails[-1][3]["Display HTML"] == [b"updated html"]
    assert workflow._all()[0]["stage"] == "done"


def test_delete_retry_checks_approval_again(workflow):
    workflow.reject_delete = True
    workflow.poll()
    workflow.reject_delete = False
    workflow.rows["source"]["1"]["fields"]["Approved"] = False
    workflow.poll()
    assert workflow.rows["source"]
    assert workflow.jotform["status"] == "ACTIVE"
    assert not any(event[0] == "close" for event in workflow.events)


def test_delete_allows_field_edit_after_last_source_check(workflow):
    original_request = workflow._request

    def request(method, url, **kwargs):
        if method == "DELETE":
            workflow.rows["source"]["1"]["fields"]["Title"] = "Edited after check"
        return original_request(method, url, **kwargs)

    workflow._request = request
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    assert workflow.rows["destination"]["2"]["fields"]["Title"] == "Reviewed"


def test_changed_jotform_is_not_transferred(workflow):
    workflow.jotform["updated_at"] = "2026-01-04"
    workflow.poll()
    assert workflow.rows["source"]
    assert not workflow.rows["destination"]
    assert not workflow.events


def test_retry_copies_current_source_fields_and_attachments(workflow):
    workflow.fail_upload = True
    workflow.poll()
    workflow.rows["source"]["1"]["fields"]["Title"] = "Changed by staff"
    workflow.files["source-file"] = b"replacement from staff"
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"
    fields = workflow.rows["destination"]["2"]["fields"]
    assert fields["Title"] == "Changed by staff"
    assert workflow.files[fields["Original File"][0]["key"]] == b"replacement from staff"
    assert (workflow.review_dir / "123" / "document.docx").read_bytes() == b"document"
    approval = next(event for event in workflow.events if event[0] == "approval")
    assert approval[3]["Original File"] == [b"replacement from staff"]


def test_replaced_attachment_replaces_a_partial_destination_upload(workflow):
    original_request = workflow._request
    failed = []

    def request(method, url, **kwargs):
        if method == "POST" and "/fields/staff/upload" in url and not failed:
            failed.append(True)
            raise requests.Timeout("upload failed")
        return original_request(method, url, **kwargs)

    workflow._request = request
    workflow.poll()
    assert workflow._all()[0]["stage"] == "created"
    assert workflow.rows["source"]
    workflow.files["source-file"] = b"new current content"
    workflow.poll()
    fields = workflow.rows["destination"]["2"]["fields"]
    assert workflow._all()[0]["stage"] == "done"
    assert len(fields["Original File"]) == 1
    assert workflow.files[fields["Original File"][0]["key"]] == b"new current content"


def test_attachment_download_failure_leaves_source_and_retries(workflow, caplog):
    original_download = workflow._download
    failed = []

    def download(attachment):
        if not failed:
            failed.append(True)
            raise RuntimeError("download failed")
        return original_download(attachment)

    workflow._download = download
    workflow.poll()
    assert "download failed" in caplog.text
    assert workflow.rows["source"]
    assert not workflow.rows["destination"]
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"


def test_destination_mismatch_stops_before_package_move(workflow):
    original_upload = workflow._upload

    def corrupt_destination(handoff, attachments):
        original_upload(handoff, attachments)
        workflow.rows["destination"]["2"]["fields"]["Title"] = "Incorrect"

    workflow._upload = corrupt_destination
    workflow.poll()
    assert workflow._all()[0]["stage"] == "uploaded"
    assert (workflow.output_dir / "123").exists()
    assert workflow.rows["source"]
    assert workflow.jotform["status"] == "ACTIVE"


def test_package_change_stops_before_move(workflow):
    original_upload = workflow._upload

    def alter_package(handoff, attachments):
        original_upload(handoff, attachments)
        (workflow.output_dir / "123" / "new.txt").write_text("new")

    workflow._upload = alter_package
    workflow.poll()
    assert workflow._all()[0]["stage"] == "uploaded"
    assert workflow.rows["source"]
    assert workflow.jotform["status"] == "ACTIVE"


def test_failed_notification_blocks_handoff(workflow):
    workflow.poll(excluded_ids={"123"})
    assert not workflow.events
    assert workflow.rows["source"]


def test_duplicate_source_submission_id_stops_handoff(workflow):
    duplicate = copy.deepcopy(workflow.rows["source"]["1"])
    duplicate["id"] = 3
    workflow.rows["source"]["3"] = duplicate
    workflow.poll()
    assert not workflow.events
    assert len(workflow.rows["source"]) == 2


def test_pagination_rejects_another_host(workflow):
    workflow._request = lambda *args, **kwargs: Response({
        "records": [], "next": "https://other.example/records?page=2",
    })
    with pytest.raises(RuntimeError, match="Unsafe or repeated"):
        list(workflow._records("source", "(Approved,checked)"))


def test_pagination_reads_all_pages(workflow):
    calls = []

    def get_page(method, url, **kwargs):
        calls.append(url)
        return Response({
            "records": [{"id": len(calls)}],
            "next": "?page=2" if len(calls) == 1 else None,
        })

    workflow._request = get_page
    assert [row["id"] for row in workflow._records("source", "(Approved,checked)")] == [1, 2]


def test_attachment_download_rejects_external_host(workflow):
    with pytest.raises(RuntimeError, match="untrusted destination"):
        ApprovalHandoff._download(workflow, {"signedUrl": "https://other.example/file"})


def test_attachment_download_follows_trusted_redirect_without_forwarding_credentials(workflow, monkeypatch):
    workflow.source._headers = lambda: {"xc-token": "secret"}
    calls = []

    def source_get(url, **kwargs):
        calls.append((url, kwargs))
        return DownloadResponse(302, headers={
            "Location": "https://process.archives.albany.edu/nocodb/dltemp/file"
        })

    def attachment_get(url, **kwargs):
        calls.append((url, kwargs))
        return DownloadResponse(content=b"file", headers={"Content-Length": "4"})

    workflow.source.session = SimpleNamespace(get=source_get)
    monkeypatch.setattr(approved_handoff.requests, "get", attachment_get)
    assert ApprovalHandoff._download(workflow, {"signedPath": "/file"}) == b"file"
    assert calls[0][1]["headers"]["xc-token"] == "secret"
    assert "xc-token" not in calls[1][1]["headers"]
    assert calls[1][1]["allow_redirects"] is False


def test_attachment_download_uses_trusted_url_without_nocodb_credentials(workflow, monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return DownloadResponse()

    monkeypatch.setattr(approved_handoff.requests, "get", get)
    assert ApprovalHandoff._download(workflow, {
        "signedUrl": "https://process.archives.albany.edu/nocodb/dltemp/file"
    }) == b"file"
    assert "xc-token" not in calls[0][1]["headers"]


def test_attachment_download_rejects_untrusted_redirect(workflow, monkeypatch):
    workflow.source._headers = lambda: {"xc-token": "secret"}
    workflow.source.session = SimpleNamespace(get=lambda *args, **kwargs: DownloadResponse(
        302, headers={"Location": "https://other.example/file"}
    ))
    external = []
    monkeypatch.setattr(approved_handoff.requests, "get", lambda *args, **kwargs: external.append(args))
    with pytest.raises(RuntimeError, match="untrusted"):
        ApprovalHandoff._download(workflow, {"signedPath": "/file"})
    assert not external


def test_attachment_download_follows_same_origin_redirect(workflow):
    workflow.source._headers = lambda: {"xc-token": "secret"}
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        if len(calls) == 1:
            return DownloadResponse(302, headers={"Location": "/nocodb/dltemp/file"})
        return DownloadResponse(content=b"file", headers={"Content-Length": "4"})

    workflow.source.session = SimpleNamespace(get=get)
    assert ApprovalHandoff._download(workflow, {"url": "/file"}) == b"file"
    assert calls[1][0] == "https://nocodb.example/nocodb/dltemp/file"
    assert calls[1][1]["headers"]["xc-token"] == "secret"


@pytest.mark.parametrize(
    "response",
    [
        DownloadResponse(404),
        DownloadResponse(206, headers={"Content-Range": "bytes 0-3/8"}),
        DownloadResponse(content=b"short", headers={"Content-Length": "9"}),
        DownloadResponse(content=b"file", headers={"Content-Length": "invalid"}),
    ],
)
def test_attachment_download_rejects_http_errors_and_incomplete_data(workflow, response):
    workflow.source._headers = lambda: {}
    workflow.source.session = SimpleNamespace(get=lambda *args, **kwargs: response)
    with pytest.raises(RuntimeError):
        ApprovalHandoff._download(workflow, {"signedPath": "/file"})
    assert response.closed


def test_attachment_download_reports_incomplete_stream(workflow):
    class BrokenResponse(DownloadResponse):
        @property
        def content(self):
            raise requests.exceptions.ChunkedEncodingError("incomplete")

        @content.setter
        def content(self, value):
            pass

    response = BrokenResponse()
    workflow.source._headers = lambda: {}
    workflow.source.session = SimpleNamespace(get=lambda *args, **kwargs: response)
    with pytest.raises(RuntimeError, match="Could not download"):
        ApprovalHandoff._download(workflow, {"signedPath": "/file"})
    assert response.closed


def test_attachment_download_checks_encoded_wire_length(workflow):
    response = DownloadResponse(content=b"decoded", headers={
        "Content-Encoding": "gzip", "Content-Length": "4",
    })
    response.raw = SimpleNamespace(tell=lambda: 4)
    workflow.source._headers = lambda: {}
    workflow.source.session = SimpleNamespace(get=lambda *args, **kwargs: response)
    assert ApprovalHandoff._download(workflow, {"signedPath": "/file"}) == b"decoded"


def test_attachment_download_prefers_a_same_host_url(workflow):
    workflow.source._headers = lambda: {"xc-token": "token"}
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return DownloadResponse()

    workflow.source.session = SimpleNamespace(get=get)
    content = ApprovalHandoff._download(workflow, {
        "signedUrl": "https://other.example/file",
        "signedPath": "/local-file",
    })
    assert content == b"file"
    assert calls[0][0] == "https://nocodb.example/local-file"
    assert calls[0][1]["allow_redirects"] is False


def test_relative_dltemp_url_uses_configured_nocodb_prefix(workflow):
    workflow.source.base_url = "https://process.archives.albany.edu/nocodb"
    workflow.source._headers = lambda: {}
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return DownloadResponse()

    workflow.source.session = SimpleNamespace(get=get)
    assert ApprovalHandoff._download(workflow, {"signedPath": "dltemp/token/file"}) == b"file"
    assert calls == ["https://process.archives.albany.edu/nocodb/dltemp/token/file"]


def test_jotform_request_uses_header_and_does_not_follow_redirects(workflow, monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return Response({"content": {"status": "ACTIVE"}})

    monkeypatch.setattr(approved_handoff, "request_with_retry", request)
    ApprovalHandoff._jotform(workflow, "123")
    assert calls[0][2]["headers"] == {"APIKEY": "token"}
    assert calls[0][2]["allow_redirects"] is False
    assert "params" not in calls[0][2]


@pytest.mark.parametrize("size", [None, 1])
def test_attachment_metadata_size_is_not_required(workflow, size):
    attachment = workflow.rows["source"]["1"]["fields"]["Staff File"][0]
    if size is None:
        del attachment["size"]
    else:
        attachment["size"] = size
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"


def test_handoff_does_not_require_updated_at(workflow):
    del workflow.rows["source"]["1"]["fields"]["UpdatedAt"]
    workflow.poll()
    assert workflow._all()[0]["stage"] == "done"


def test_poll_lock_prevents_overlapping_cycles(tmp_path):
    store = SyncStateStore(str(tmp_path / "state.sqlite"))
    other = SyncStateStore(str(tmp_path / "state.sqlite"))
    with store.poll_lock():
        with pytest.raises(RuntimeError, match="Another polling process"):
            with other.poll_lock():
                pass
    with other.poll_lock():
        pass


def test_libanswers_closure_is_verified(monkeypatch):
    client = LibAnswersClient("https://example.test", "id", "secret", "queue", "token", "", "/api/1.1/ticket/{ticket_id}/update")
    monkeypatch.setattr(client, "_headers", lambda: {})
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("data")))
        if method == "GET":
            return Response({"status": {"value": 5 if len(calls) >= 3 else 1}})
        return Response({"status": "Closed"})

    monkeypatch.setattr("integrations.request_with_retry", request)
    client.close_ticket("https://example.test/admin/ticket?qid=42")
    assert calls[1] == ("POST", "https://example.test/api/1.1/ticket/42/update", {"status": "5"})
    assert calls[2][0] == "GET"


def test_libanswers_closure_failure_is_reported(monkeypatch):
    client = LibAnswersClient("https://example.test", "id", "secret", "queue", "token", "", "/api/1.1/ticket/{ticket_id}/update")
    monkeypatch.setattr(client, "_headers", lambda: {})
    monkeypatch.setattr("integrations.request_with_retry", lambda *args, **kwargs: Response({"status": {"value": 1}}))
    with pytest.raises(RuntimeError, match="closure could not be verified"):
        client.close_ticket("42")


def test_handoff_events_record_history_and_failures_once(workflow):
    workflow.fail_upload = True
    workflow.poll()
    workflow.poll()

    history = workflow.store.events("123")
    kinds = [item["event_type"] for item in history]
    assert kinds.count("approval_handoff_started") == 1
    assert kinds.count("approval_handoff_failed") == 1
    assert kinds.count("approval_handoff_recovered") == 1
    assert kinds[-2:] == ["ticket_closed", "approval_handoff_recovered"]
    for kind in ("nocodb_source_deleted", "jotform_submission_deleted", "approval_email_smtp_accepted"):
        assert kinds.count(kind) == 1
    email = next(item for item in history if item["event_type"] == "approval_email_smtp_accepted")
    assert email["details"]["delivery_confirmed"] is False
    workflow.poll()
    assert len(workflow.store.events("123")) == len(history)
