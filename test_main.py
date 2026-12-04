import os
from types import SimpleNamespace
from unittest import mock

import pytest
import yaml
import requests

for k, v in {
    "JOTFORM_API_KEY": "k",
    "JOTFORM_FORM_ID": "262945305577163",
    "MAIL_FROM": "a@example.com",
    "TICKET_EMAIL": "b@example.com",
}.items():
    os.environ.setdefault(k, v)

import main
from integrations import LibAnswersClient, NocoDBClient, PermanentHttpError, request_with_retry
from mapper import STAFF_MANAGED_FIELDS, map_submitter_and_generated
from state_store import SyncState, SyncStateStore

UPLOAD = (
    "https://www.jotform.com/uploads/user_name/262945305577163/"
    "6685038722716703962/some_document.docx"
)
EMPTY_NAME = {"first": "", "middle": "", "last": ""}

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
    assert saved.meta["files"] == ["some_document.docx", "x.md"]
    assert (saved.folder / "some_document.docx").read_bytes() == b"docx-bytes"
    saved.convert.assert_called_once_with(saved.folder, "some_document.docx")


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
    assert len(changes) == 1 and changes[0].endswith("-> Changed") and changes[0].startswith("Title:")
    assert main.describe_changes(None, new_fields) == []


def test_send_ticket_reply_emails_queue(monkeypatch):
    monkeypatch.setattr(
        main, "_nocodb_client", NocoDBClient("https://n.example/nocodb", "t", "pBase", "mTable")
    )
    smtp = mock.MagicMock()
    monkeypatch.setattr(main.smtplib, "SMTP", lambda *a, **k: smtp)
    main.send_ticket_reply("99", {}, "3", ["Title: a -> b"], "2026-01-01", "a@albany.edu")
    msg = smtp.__enter__.return_value.send_message.call_args.args[0]
    assert msg["From"] == "a@albany.edu"
    assert msg["To"] == main.TICKET_EMAIL
    assert msg["Subject"] == "Re: IR submission 99"
    assert "- Title: a -> b" in msg.get_content()


def test_libanswers_update_skipped_when_path_unconfigured():
    client = libanswers_client()
    client.session.request = mock.Mock()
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


def test_attachment_files_group_by_field(tmp_path):
    for n in ["a.docx", "a.html", "a.md", "a-accessibility-report.docx", "a_summary-report.html", "a.json"]:
        (tmp_path / n).write_text("x")
    meta = {
        "originals": ["a.docx"],
        "generated": ["a.html", "a.md", "a.json", "a-accessibility-report.docx", "a_summary-report.html"],
    }
    got = {k: [p.name for p in v] for k, v in main.attachment_files(tmp_path, meta).items()}
    assert got == {
        "Original File": ["a.docx"],
        "Display HTML": ["a.html"],
        "Markdown": ["a.md"],
        "Accessibility report": ["a-accessibility-report.docx"],
    }


def test_status_is_initial_for_new_and_updated_for_edits(monkeypatch, tmp_path):
    store, noco, la = run_poll(monkeypatch, tmp_path, "T-1")
    assert noco.create_record.call_args.args[0]["Status"] == "Inital submission"

    monkeypatch.setattr(main, "send_ticket_reply", mock.Mock())
    edited = dict(SUBMISSION, updated_at="2026-10-24 10:00:00")
    monkeypatch.setattr(main, "fetch_submissions", lambda: [edited])
    main.poll()
    assert noco.update_record.call_args.args[1]["Status"] == "Updated submission"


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
    client.drop_invalid_options = True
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


def test_invalid_select_option_fails_when_dropping_disabled():
    client = NocoDBClient("https://nocodb.example", "token", "base", "table", "v3")
    client.drop_invalid_options = False
    body = (
        '{"message":"Invalid option(s) \\"Nope\\" provided for column \\"Program\\"",'
        '"error":"INVALID_VALUE_FOR_FIELD"}'
    )
    client.session.request = mock.Mock(return_value=Response(422, text=body))
    with pytest.raises(PermanentHttpError):
        client.create_record({"Program": "Nope"})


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
