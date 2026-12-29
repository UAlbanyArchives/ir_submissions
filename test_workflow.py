import copy
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

import workflow
from integrations import LibAnswersClient, NocoDBClient, PermanentHttpError
from state_store import SyncState, SyncStateStore
from workflow import StageWorkflow


NY = ZoneInfo("America/New_York")


def moment(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=NY)


class FakeNoco:
    api_version = "v3"
    base_url = "https://nocodb.example"
    timeout = 60

    def __init__(self, fields):
        self.row = {"id": 1, "fields": fields}
        self.updates = []

    def iter_records(self):
        return iter([copy.deepcopy(self.row)])

    def get_record(self, record_id):
        assert record_id == "1"
        return copy.deepcopy(self.row)

    def update_record(self, record_id, fields):
        assert record_id == "1"
        self.updates.append(copy.deepcopy(fields))
        self.row["fields"].update(fields)


@pytest.fixture
def flow(tmp_path, monkeypatch):
    fields = {
        "Submission ID": "123", "Stage": "2-Approved", "Status": "Review complete", "Embargo Period": None,
        "Author Review Release": None, "Embargo Release": None,
        "Email": "author@example.com", "Author Name": "Author",
        "Original File": [{"title": "a.docx", "url": "/original"}],
        "Display HTML": [{"title": "a.html", "url": "/html"}],
        "PDF": [{"title": "a.pdf", "url": "/pdf"}],
    }
    source = FakeNoco(fields)
    store = SyncStateStore(str(tmp_path / "state.sqlite"))
    store.save_relationship(SyncState("123", "ticket", "1", str(tmp_path), "2026-01-01", ""))
    libanswers = mock.Mock()
    send = mock.Mock()
    instance = StageWorkflow(
        source, libanswers, store, "https://jotform.example", "token", send,
        lambda submission_id, version: "",
    )
    jotform = {"status": "ACTIVE", "updated_at": "2026-01-01"}
    monkeypatch.setattr(instance, "_jotform", lambda submission_id: dict(jotform))
    monkeypatch.setattr(instance, "_download", lambda item: item["url"].encode())

    def request(method, submission_id):
        assert method == "DELETE" and submission_id == "123"
        jotform["status"] = "DELETED"
        return SimpleNamespace(json=lambda: {"responseCode": 200})

    monkeypatch.setattr(instance, "_jotform_request", request)
    return instance


@pytest.mark.parametrize(("period", "expected"), [
    ("6 months", "2024-07-31"),
    ("1 year", "2025-01-31"),
    ("2 years", "2026-01-31"),
    ("permanent", None),
    (None, None),
])
def test_initial_approval_dates_and_single_table_side_effects(flow, period, expected):
    flow.source.row["fields"]["Embargo Period"] = period
    assert flow.poll(now=moment(2024, 1, 31)) == 0
    fields = flow.source.row["fields"]
    assert fields["Author Review Release"] == "2024-02-07"
    assert fields["Embargo Release"] == expected
    assert fields["Stage"] == "2-Approved"
    assert flow.send_approval.call_count == 1
    assert "Original File" not in flow.send_approval.call_args.args[2]
    flow.libanswers.close_ticket.assert_not_called()
    assert not flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")
    assert flow.poll(now=moment(2024, 2, 1)) == 0
    assert flow.send_approval.call_count == 1
    assert len(flow.source.updates) == 1


@pytest.mark.parametrize(("approval", "period", "expected"), [
    ((2024, 2, 29), "1 year", "2025-02-28"),
    ((2024, 8, 31), "6 months", "2025-02-28"),
    ((2024, 2, 29), "2 years", "2026-02-28"),
])
def test_calendar_month_and_leap_year_clamping(flow, approval, period, expected):
    flow.source.row["fields"]["Embargo Period"] = period
    assert flow.poll(now=moment(*approval)) == 0
    assert flow.source.row["fields"]["Embargo Release"] == expected


def test_review_extension_and_noon_transition_survive_polling(flow):
    assert flow.poll(now=moment(2024, 3, 1)) == 0
    fields = flow.source.row["fields"]
    fields["Author Review Release"] = "2024-03-15"
    assert flow.poll(now=moment(2024, 3, 15, 11, 59)) == 0
    assert fields["Stage"] == "2-Approved"
    assert fields["Author Review Release"] == "2024-03-15"
    assert not flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")
    assert flow.poll(now=moment(2024, 3, 15)) == 0
    assert fields["Stage"] == "4-Published"
    transitions = [item["details"] for item in flow.store.events("123")
                   if item["event_type"] == "nocodb_stage_changed"]
    assert transitions == [{"record_id": "1", "from": "2-Approved", "to": "4-Published"}]
    assert flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")
    flow.libanswers.close_ticket.assert_called_once_with("ticket")
    updates = list(flow.source.updates)
    assert flow.poll(now=moment(2024, 3, 16)) == 0
    assert flow.source.updates == updates


def test_submission_stage_does_not_start_approval(flow):
    flow.source.row["fields"]["Stage"] = "1-Submission"
    flow.source.row["fields"]["Status"] = "Updated submission"
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    assert not flow.source.updates
    assert flow.source.row["fields"]["Status"] == "Updated submission"
    flow.send_approval.assert_not_called()


@pytest.mark.parametrize("stage", ["2-Approved", "3-Embargoed", "4-Published"])
@pytest.mark.parametrize("status", [None, "Updated submission"])
def test_post_approval_stages_reconcile_review_complete_status(flow, stage, status):
    fields = flow.source.row["fields"]
    fields.update({
        "Stage": stage, "Status": status, "Embargo Period": "permanent",
        "Author Review Release": "2024-02-01",
    })
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    assert fields["Status"] == "Review complete"
    assert flow.source.updates == [{"Status": "Review complete"}]
    assert flow.poll(now=moment(2024, 1, 2)) == 0
    assert flow.source.updates == [{"Status": "Review complete"}]


def test_unconfirmed_review_complete_status_is_retried(flow, monkeypatch, caplog):
    fields = flow.source.row["fields"]
    fields["Status"] = "Updated submission"
    fields["Author Review Release"] = "2024-02-01"
    original = flow.source.update_record
    monkeypatch.setattr(flow.source, "update_record", lambda record_id, updates: None)
    assert flow.poll(now=moment(2024, 1, 1)) == 1
    assert "NocoDB did not confirm review complete status" in caplog.text
    assert fields["Status"] == "Updated submission"
    flow.send_approval.assert_not_called()
    monkeypatch.setattr(flow.source, "update_record", original)
    assert flow.poll(now=moment(2024, 1, 2)) == 0
    assert fields["Status"] == "Review complete"


def test_embargo_transitions_use_local_noon_across_dst(flow):
    fields = flow.source.row["fields"]
    fields["Embargo Period"] = "6 months"
    assert flow.poll(now=moment(2024, 8, 3)) == 0
    assert fields["Embargo Release"] == "2025-02-03"
    assert flow.poll(now=moment(2024, 8, 10, 11, 59)) == 0
    assert fields["Stage"] == "2-Approved"
    assert flow.poll(now=moment(2024, 8, 10)) == 0
    assert fields["Stage"] == "3-Embargoed"
    assert flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")
    assert flow.poll(now=moment(2025, 2, 3, 11, 59)) == 0
    assert fields["Stage"] == "3-Embargoed"
    assert flow.poll(now=moment(2025, 2, 3)) == 0
    assert fields["Stage"] == "4-Published"


def test_manually_advanced_stage_keeps_jotform_until_review_date(flow):
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    flow.source.row["fields"]["Stage"] = "4-Published"
    assert flow.poll(now=moment(2024, 1, 7)) == 0
    assert not flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")
    assert flow.poll(now=moment(2024, 1, 8)) == 0
    assert flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")


def test_jotform_edit_during_review_prevents_cleanup(flow, monkeypatch):
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    monkeypatch.setattr(flow, "_jotform", lambda submission_id: {
        "status": "ACTIVE", "updated_at": "2026-01-02",
    })
    assert flow.poll(now=moment(2024, 1, 8)) == 1
    assert flow.source.row["fields"]["Stage"] == "2-Approved"
    assert not flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")
    flow.libanswers.close_ticket.assert_not_called()


def test_changed_warnings_are_sent_again_during_review(flow):
    warnings = mock.Mock(return_value="first warning")
    flow.conversion_warnings = warnings
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    warnings.return_value = "new warning"
    assert flow.poll(now=moment(2024, 1, 2)) == 0
    assert flow.send_approval.call_count == 2
    assert flow.send_approval.call_args.args[3] == "new warning"


def test_failed_delete_is_retried_after_review_without_resending(flow, monkeypatch):
    delete = flow._jotform_request
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    monkeypatch.setattr(flow, "_jotform_request", mock.Mock(side_effect=RuntimeError("unavailable")))
    assert flow.poll(now=moment(2024, 1, 8)) == 1
    assert not flow.store.has_step("nocodb:1", "2026-01-01", "jotform_deleted")
    monkeypatch.setattr(flow, "_jotform_request", delete)
    assert flow.poll(now=moment(2024, 1, 9)) == 0
    assert flow.send_approval.call_count == 1
    flow.libanswers.close_ticket.assert_called_once_with("ticket")


def test_expired_embargo_publishes_directly_after_extended_review(flow):
    fields = flow.source.row["fields"]
    fields["Embargo Period"] = "6 months"
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    fields["Author Review Release"] = "2024-08-01"
    assert flow.poll(now=moment(2024, 8, 1)) == 0
    assert fields["Stage"] == "4-Published"


def test_permanent_never_publishes_even_with_release_date(flow):
    fields = flow.source.row["fields"]
    fields.update({"Embargo Period": "permanent", "Embargo Release": "2024-01-01"})
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    assert flow.poll(now=moment(2024, 1, 8)) == 0
    assert fields["Stage"] == "3-Embargoed"
    assert flow.poll(now=moment(2030, 1, 1)) == 0
    assert fields["Stage"] == "3-Embargoed"


def test_existing_dates_are_preserved_and_cleared_date_is_not_reinitialized(flow):
    fields = flow.source.row["fields"]
    fields.update({"Embargo Period": "1 year", "Author Review Release": "2025-04-01",
                   "Embargo Release": "2026-01-01"})
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    assert not flow.source.updates
    fields["Author Review Release"] = None
    assert flow.poll(now=moment(2024, 1, 2)) == 1
    assert fields["Author Review Release"] is None
    assert not flow.source.updates


def test_failed_initial_write_keeps_original_approval_date(flow, monkeypatch):
    original = flow.source.update_record
    fail = mock.Mock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(flow.source, "update_record", fail)
    assert flow.poll(now=moment(2024, 1, 31)) == 1
    monkeypatch.setattr(flow.source, "update_record", original)
    assert flow.poll(now=moment(2024, 2, 1)) == 0
    assert flow.source.row["fields"]["Author Review Release"] == "2024-02-07"


def test_unconfirmed_date_write_is_retried_without_replacing_manual_date(flow, monkeypatch):
    original = flow.source.update_record
    monkeypatch.setattr(flow.source, "update_record", lambda record_id, fields: None)
    assert flow.poll(now=moment(2024, 1, 1)) == 1
    flow.source.row["fields"]["Author Review Release"] = "2024-02-01"
    monkeypatch.setattr(flow.source, "update_record", original)
    assert flow.poll(now=moment(2024, 1, 2)) == 0
    assert flow.source.row["fields"]["Author Review Release"] == "2024-02-01"


def test_unconfirmed_stage_write_is_not_reported_as_transition(flow, monkeypatch):
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    monkeypatch.setattr(flow.source, "update_record", lambda record_id, fields: None)
    assert flow.poll(now=moment(2024, 1, 8)) == 1
    assert flow.source.row["fields"]["Stage"] == "2-Approved"
    assert not [item for item in flow.store.events("123") if item["event_type"] == "nocodb_stage_changed"]


@pytest.mark.parametrize("period", ["unknown", "5 years"])
def test_invalid_embargo_never_publishes(flow, period):
    fields = flow.source.row["fields"]
    fields.update({"Stage": "3-Embargoed", "Embargo Period": period, "Embargo Release": "2020-01-01"})
    assert flow.poll(now=moment(2026, 1, 1)) == 1
    assert fields["Stage"] == "3-Embargoed"


@pytest.mark.parametrize("value", [None, "2024-01-01T12:00:00Z", "20240101", "invalid"])
def test_invalid_release_date_does_not_publish(flow, value):
    fields = flow.source.row["fields"]
    fields.update({"Stage": "3-Embargoed", "Embargo Period": "1 year", "Embargo Release": value})
    assert flow.poll(now=moment(2026, 1, 1)) == 1
    assert fields["Stage"] == "3-Embargoed"


def test_email_failure_delays_due_transition_and_is_retried(flow):
    flow.send_approval.side_effect = [RuntimeError("SMTP unavailable"), RuntimeError("SMTP unavailable"), None]
    assert flow.poll(now=moment(2024, 1, 1)) == 1
    assert flow.poll(now=moment(2024, 1, 8)) == 1
    assert flow.source.row["fields"]["Stage"] == "2-Approved"
    assert flow.poll(now=moment(2024, 1, 9)) == 0
    assert flow.source.row["fields"]["Stage"] == "4-Published"
    assert flow.send_approval.call_count == 3
    flow.libanswers.close_ticket.assert_called_once()


def test_ticket_failure_retries_without_resending_email(flow):
    flow.libanswers.close_ticket.side_effect = [RuntimeError("unavailable"), None]
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    assert flow.poll(now=moment(2024, 1, 8)) == 1
    assert flow.poll(now=moment(2024, 1, 9)) == 0
    assert flow.send_approval.call_count == 1
    assert flow.libanswers.close_ticket.call_count == 2


def test_changed_approval_attachment_is_emailed_again_before_deleting(flow, monkeypatch):
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    flow.source.row["fields"]["PDF"][0]["url"] = "/new-pdf"
    assert flow.poll(now=moment(2024, 1, 2)) == 0
    assert flow.send_approval.call_count == 2
    assert flow.send_approval.call_args.args[2]["PDF"][0]["content"] == b"/new-pdf"


def test_reapproval_after_jotform_edit_sends_new_approval_email(flow, monkeypatch):
    assert flow.poll(now=moment(2024, 1, 1)) == 0
    state = flow.store.get("123")
    state.jotform_modified = "2026-01-02"
    flow.store.save_relationship(state)
    monkeypatch.setattr(flow, "_jotform", lambda submission_id: {
        "status": "ACTIVE", "updated_at": "2026-01-02",
    })
    assert flow.poll(now=moment(2024, 1, 2)) == 0
    assert flow.send_approval.call_count == 2
    assert flow.source.row["fields"]["Author Review Release"] == "2024-01-08"


def test_changed_jotform_does_not_email_or_delete(flow, monkeypatch):
    monkeypatch.setattr(flow, "_jotform", lambda submission_id: {
        "status": "ACTIVE", "updated_at": "2026-01-02",
    })
    assert flow.poll(now=moment(2024, 1, 1)) == 1
    flow.send_approval.assert_not_called()
    flow.libanswers.close_ticket.assert_not_called()


@pytest.mark.parametrize(("problem", "message"), [
    ("invalid_id", "missing or invalid Submission ID"),
    ("missing_state", "has no synchronization state"),
    ("record_mismatch", "does not match the stored NocoDB record ID"),
    ("missing_ticket", "has no stored LibAnswers ticket reference"),
    ("missing_timestamp", "has no synchronized Jotform timestamp"),
])
def test_approval_reports_the_specific_missing_relationship(flow, caplog, problem, message):
    state = flow.store.get("123")
    if problem == "invalid_id":
        flow.source.row["fields"]["Submission ID"] = "invalid"
    elif problem == "missing_state":
        flow.source.row["fields"]["Submission ID"] = "456"
    else:
        if problem == "record_mismatch":
            state.nocodb_record_id = "2"
        elif problem == "missing_ticket":
            state.libanswers_ticket_id = None
        else:
            state.jotform_modified = ""
        flow.store.save_relationship(state)

    assert flow.poll(now=moment(2024, 1, 1)) == 1
    assert message in caplog.text
    flow.send_approval.assert_not_called()
    flow.libanswers.close_ticket.assert_not_called()


def test_excluded_submission_is_not_processed(flow):
    assert flow.poll(excluded_ids={"123"}, now=moment(2024, 1, 1)) == 0
    assert not flow.source.updates


def test_download_rejects_untrusted_redirect_without_forwarding_credentials(flow, monkeypatch):
    response = SimpleNamespace(status_code=302, headers={"Location": "https://other.example/file"},
                               close=mock.Mock())
    flow.source._headers = lambda: {"xc-token": "secret"}
    flow.source.session = SimpleNamespace(get=mock.Mock(return_value=response))
    external = mock.Mock()
    monkeypatch.setattr(workflow.requests, "get", external)
    with pytest.raises(RuntimeError, match="untrusted"):
        StageWorkflow._download(flow, {"signedPath": "/file"})
    external.assert_not_called()
    response.close.assert_called_once()


def test_download_follows_trusted_redirect_without_forwarding_credentials(flow, monkeypatch):
    redirect = SimpleNamespace(status_code=302, headers={
        "Location": "https://process.archives.albany.edu/file",
    }, close=mock.Mock())
    response = SimpleNamespace(status_code=200, headers={"Content-Length": "4"},
                               content=b"file", close=mock.Mock())
    flow.source._headers = lambda: {"xc-token": "secret"}
    flow.source.session = SimpleNamespace(get=mock.Mock(return_value=redirect))
    external = mock.Mock(return_value=response)
    monkeypatch.setattr(workflow.requests, "get", external)
    assert StageWorkflow._download(flow, {"signedPath": "/file"}) == b"file"
    assert flow.source.session.get.call_args.kwargs["headers"]["xc-token"] == "secret"
    assert "xc-token" not in external.call_args.kwargs["headers"]
    response.close.assert_called_once()


@pytest.mark.parametrize(("status", "headers"), [
    (404, {}),
    (206, {"Content-Range": "bytes 0-3/8"}),
    (200, {"Content-Length": "9"}),
    (200, {"Content-Length": "invalid"}),
])
def test_download_rejects_http_errors_and_incomplete_data(flow, status, headers):
    response = SimpleNamespace(status_code=status, headers=headers, content=b"file", close=mock.Mock())
    flow.source._headers = lambda: {}
    flow.source.session = SimpleNamespace(get=mock.Mock(return_value=response))
    with pytest.raises(RuntimeError):
        StageWorkflow._download(flow, {"signedPath": "/file"})
    response.close.assert_called_once()


def test_nocodb_pagination_and_rejects_other_host():
    client = NocoDBClient("https://nocodb.example", "token", "base", "table")
    response = mock.Mock(status_code=200)
    response.json.side_effect = [
        {"records": [{"id": 1}], "next": "?page=2"},
        {"records": [{"id": 2}], "next": None},
    ]
    response.raise_for_status.return_value = None
    client.session.request = mock.Mock(return_value=response)
    assert [row["id"] for row in client.iter_records()] == [1, 2]
    response.json.side_effect = None
    response.json.return_value = {"records": [], "next": "https://other.example/records"}
    with pytest.raises(RuntimeError, match="Unsafe or repeated"):
        list(client.iter_records())


@pytest.mark.parametrize("field", ["Stage", "Embargo Period"])
def test_workflow_select_values_are_never_silently_cleared(field):
    client = NocoDBClient("https://nocodb.example", "token", "base", "table")
    body = ('{"message":"Invalid option(s) provided for column \\"' + field
            + '\\"", "error":"INVALID_VALUE_FOR_FIELD"}')
    response = mock.Mock(status_code=422, text=body)
    client.session.request = mock.Mock(return_value=response)
    with pytest.raises(PermanentHttpError):
        client.update_record("1", {field: "invalid"})
    assert client.session.request.call_count == 1


def test_review_complete_status_is_never_silently_cleared():
    client = NocoDBClient("https://nocodb.example", "token", "base", "table")
    body = ('{"message":"Invalid option(s) provided for column \\"Status\\"", '
            '"error":"INVALID_VALUE_FOR_FIELD"}')
    client.session.request = mock.Mock(return_value=mock.Mock(status_code=422, text=body))
    with pytest.raises(PermanentHttpError):
        client.update_record("1", {"Status": "Review complete"})
    assert client.session.request.call_count == 1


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
    client = LibAnswersClient("https://example.test", "id", "secret", "queue", "token", "",
                              "/api/1.1/ticket/{ticket_id}/update")
    monkeypatch.setattr(client, "_headers", lambda: {})
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("data")))
        value = 5 if len(calls) >= 3 else 1
        return SimpleNamespace(status_code=200, json=lambda: {"status": {"value": value}})

    monkeypatch.setattr("integrations.request_with_retry", request)
    client.close_ticket("https://example.test/admin/ticket?qid=42")
    assert calls[1] == ("POST", "https://example.test/api/1.1/ticket/42/update", {"status": "5"})
    assert calls[2][0] == "GET"


def test_libanswers_closure_failure_is_reported(monkeypatch):
    client = LibAnswersClient("https://example.test", "id", "secret", "queue", "token", "",
                              "/api/1.1/ticket/{ticket_id}/update")
    monkeypatch.setattr(client, "_headers", lambda: {})
    response = SimpleNamespace(status_code=200, json=lambda: {"status": {"value": 1}})
    monkeypatch.setattr("integrations.request_with_retry", lambda *args, **kwargs: response)
    with pytest.raises(RuntimeError, match="closure could not be verified"):
        client.close_ticket("42")
