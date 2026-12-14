"""Transfer approved submissions to the metadata-review workflow."""

import base64
import hashlib
import json
import logging
import mimetypes
import shutil
import sqlite3
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import requests

from integrations import PermanentHttpError, request_with_retry
from state_store import event


log = logging.getLogger("ir_submissions")
SYSTEM_TYPES = {"ID", "CreatedTime", "CreatedBy", "LastModifiedTime", "LastModifiedBy"}
READ_ONLY_TYPES = {"Formula", "Lookup", "Rollup", "Count"}
ATTACHMENT_HOST = ("https", "process.archives.albany.edu", 443)


class ApprovalHandoff:
    def __init__(self, source, libanswers, store, output_dir, review_dir, destination_table,
                 jotform_url, jotform_key, send_approval):
        self.source = source
        self.libanswers = libanswers
        self.store = store
        self.output_dir = Path(output_dir)
        self.review_dir = Path(review_dir)
        self.destination_table = destination_table
        self.jotform_url = jotform_url.rstrip("/")
        self.jotform_key = jotform_key
        self.send_approval = send_approval
        with sqlite3.connect(store.db_path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS approval_handoffs (
                submission_id TEXT PRIMARY KEY, data TEXT NOT NULL
            )""")
            for submission_id, data in db.execute(
                "SELECT submission_id, data FROM approval_handoffs"
            ).fetchall():
                handoff = json.loads(data)
                if "approval_email_sent_at" in handoff:
                    if handoff.pop("approval_email_sent_at"):
                        handoff["approval_email_sent"] = True
                    db.execute("UPDATE approval_handoffs SET data = ? WHERE submission_id = ?",
                               (json.dumps(handoff, sort_keys=True), submission_id))

    def _save(self, handoff, *events):
        with sqlite3.connect(self.store.db_path) as db:
            db.execute(
                """INSERT INTO approval_handoffs VALUES (?, ?)
                   ON CONFLICT(submission_id) DO UPDATE SET data=excluded.data""",
                (handoff["submission_id"], json.dumps(handoff, sort_keys=True)),
            )
            self.store._insert_events(db, handoff["submission_id"], events)

    @staticmethod
    def _event(handoff, event_type, details=None, basis="observed", key=None):
        return event(event_type, details, basis, f"{handoff['temp_name']}:{key or ''}")

    def _all(self):
        with sqlite3.connect(self.store.db_path) as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT data FROM approval_handoffs"
            )]

    def blocked_ids(self):
        return {item["submission_id"] for item in self._all()}

    def _url(self, table):
        return f"{self.source.base_url}/api/v3/data/{self.source.base_id}/{table}/records"

    def _request(self, method, url, **kwargs):
        response = request_with_retry(
            method, url, session=self.source.session, timeout=self.source.timeout,
            headers=self.source._headers(), max_attempts=1 if method != "GET" else 4,
            allow_redirects=False,
            **kwargs,
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"NocoDB API returned HTTP {response.status_code}")
        return response

    def _records(self, table, where):
        url = self._url(table)
        original = urlsplit(url)
        params = {"where": where, "limit": 100}
        seen = set()
        while url:
            parsed = urlsplit(url)
            if (parsed.scheme, parsed.netloc, parsed.path) != (
                original.scheme, original.netloc, original.path
            ) or url in seen:
                raise RuntimeError("Unsafe or repeated NocoDB pagination URL")
            seen.add(url)
            payload = self._request("GET", url, params=params).json()
            if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
                raise RuntimeError("Unexpected NocoDB record list")
            yield from payload["records"]
            next_url = payload.get("next")
            if next_url is not None and not isinstance(next_url, str):
                raise RuntimeError("Unexpected NocoDB pagination value")
            url = urljoin(url, next_url) if next_url else None
            params = None

    def _record(self, table, record_id):
        payload = self._request(
            "GET", f"{self._url(table)}/{quote(str(record_id), safe='')}"
        ).json()
        if not isinstance(payload, dict) or not isinstance(payload.get("fields"), dict):
            raise RuntimeError("Unexpected NocoDB record response")
        if payload.get("field_errors"):
            raise RuntimeError("NocoDB reported errors reading record fields")
        return payload

    def _schema(self, table):
        url = (f"{self.source.base_url}/api/v3/meta/bases/"
               f"{self.source.base_id}/tables/{table}")
        payload = self._request("GET", url).json()
        fields = payload.get("fields") if isinstance(payload, dict) else None
        if not isinstance(fields, list) or not all(
            isinstance(field, dict) and field.get("title") and field.get("type")
            for field in fields
        ):
            raise RuntimeError("Unexpected NocoDB table schema")
        return {field["title"]: field for field in fields}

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

    def _attachments(self, fields, schema):
        result = {}
        for name, spec in schema.items():
            if spec["type"] != "Attachment":
                continue
            if name not in fields:
                raise RuntimeError(f"NocoDB response is missing attachment field {name}")
            value = fields.get(name) or []
            if not isinstance(value, list):
                raise RuntimeError(f"Unexpected attachment value in {name}")
            files = []
            for item in value:
                if not isinstance(item, dict):
                    raise RuntimeError(f"Unexpected attachment in {name}")
                title = item.get("title") or item.get("filename")
                if not isinstance(title, str) or not title or Path(title).name != title:
                    raise RuntimeError(f"Invalid attachment filename in {name}")
                try:
                    content = self._download(item)
                except RuntimeError as exc:
                    raise RuntimeError(f"Could not transfer attachment {title!r} in {name!r}: {exc}") from exc
                files.append({"name": title, "sha256": hashlib.sha256(content).hexdigest(),
                              "content": content})
            result[name] = files
        return result

    @staticmethod
    def _manifest(folder):
        if not folder.is_dir() or folder.is_symlink():
            raise RuntimeError("Submission package is missing or is a symbolic link")
        result = {}
        for path in sorted(folder.rglob("*")):
            relative = str(path.relative_to(folder))
            if path.is_symlink():
                raise RuntimeError("Submission packages may not contain symbolic links")
            if path.is_dir():
                result[relative] = None
            elif path.is_file():
                digest = hashlib.sha256()
                with path.open("rb") as file:
                    for chunk in iter(lambda: file.read(1024 * 1024), b""):
                        digest.update(chunk)
                result[relative] = digest.hexdigest()
            else:
                raise RuntimeError("Submission package contains an unsupported file")
        return result

    @staticmethod
    def _hashes(files):
        return {name: [{"name": f["name"], "sha256": f["sha256"]} for f in values]
                for name, values in files.items()}

    @staticmethod
    def _content_counts(files):
        return Counter(file["sha256"] for file in files)

    def _jotform(self, submission_id):
        response = self._jotform_request("GET", submission_id)
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), dict):
            raise RuntimeError("Unexpected Jotform submission response")
        return data["content"]

    def _jotform_request(self, method, submission_id):
        response = request_with_retry(
            method, f"{self.jotform_url}/submission/{submission_id}",
            headers={"APIKEY": self.jotform_key}, timeout=60,
            max_attempts=4 if method == "GET" else 1, allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"Jotform API returned HTTP {response.status_code}")
        return response

    def _check_jotform(self, handoff):
        submission = self._jotform(handoff["submission_id"])
        modified = submission.get("updated_at") or submission.get("created_at") or ""
        if submission.get("status") == "DELETED" or modified != handoff["modified"]:
            raise RuntimeError("Jotform submission changed or was deleted after approval")

    def _check_source(self, handoff):
        record = self._record(self.source.table_id, handoff["source_id"])
        fields = record["fields"]
        if fields.get("Approved") is not True:
            raise RuntimeError("Source approval changed during handoff")
        schema = self._schema(self.source.table_id)
        values = {name: fields.get(name) for name in handoff["values"]}
        if any(name not in fields for name in handoff["values"]) or values != handoff["values"]:
            raise RuntimeError("Source NocoDB fields changed during handoff")
        attachments = self._attachments(fields, schema)
        if self._hashes(attachments) != handoff["attachments"]:
            raise RuntimeError("Source NocoDB attachments changed during handoff")
        return attachments

    def _check_destination(self, handoff):
        record = self._record(self.destination_table, handoff["destination_id"])
        fields = record["fields"]
        if (any(name not in fields for name in handoff["values"])
                or {name: fields.get(name) for name in handoff["values"]} != handoff["values"]):
            raise RuntimeError("Destination NocoDB fields do not match the source")
        attachments = self._attachments(fields, self._schema(self.destination_table))
        expected = handoff["attachments"]
        if attachments.keys() != expected.keys():
            raise RuntimeError("Destination NocoDB attachment fields do not match the source")
        restored = {}
        for name, files in expected.items():
            actual = attachments[name]
            if self._content_counts(actual) != self._content_counts(files):
                raise RuntimeError(
                    f"Destination NocoDB attachments do not match the source for field {name!r} "
                    f"(expected {len(files)}, found {len(actual)})"
                )
            by_hash = defaultdict(list)
            for file in actual:
                by_hash[file["sha256"]].append(file)
            restored[name] = [
                {**by_hash[file["sha256"]].pop(), "name": file["name"]}
                for file in files
            ]
        return restored

    def _notify_approval(self, handoff):
        if handoff.get("approval_email_sent"):
            return
        attachments = self._check_destination(handoff)
        if handoff["stage"] in {
            "uploaded", "copying", "copied", "removing_package",
            "package_moved", "deleting_source",
        }:
            self._check_jotform(handoff)
        self.send_approval(handoff["submission_id"], handoff["values"], attachments)
        handoff["approval_email_sent"] = True
        digest = hashlib.sha256(json.dumps(
            [handoff["values"], handoff["attachments"]], sort_keys=True).encode()).hexdigest()
        self._save(handoff, self._event(
            handoff, "approval_email_smtp_accepted",
            {"delivery_confirmed": False, "content_sha256": digest}, key=digest,
        ))
        log.info("Approval email accepted for submission %s", handoff["submission_id"])

    def _values(self, fields, source_schema, target_schema):
        values = {}
        for name, spec in source_schema.items():
            if name in {"Approved", "Status", "Id", "CreatedAt", "UpdatedAt"} or spec["type"] in SYSTEM_TYPES:
                continue
            if name not in target_schema or target_schema[name]["type"] != spec["type"]:
                raise RuntimeError(f"Destination is missing compatible field {name!r}")
            if spec["type"] != "Attachment":
                if name not in fields:
                    raise RuntimeError(f"Source response is missing field {name!r}")
                values[name] = fields[name]
        return values

    def _refresh_source(self, handoff):
        fields = self._record(self.source.table_id, handoff["source_id"])["fields"]
        if fields.get("Approved") is not True:
            raise RuntimeError("Source approval changed during handoff")
        if str(fields.get("Submission ID") or "") != handoff["submission_id"]:
            raise RuntimeError("Source Submission ID changed during handoff")
        source_schema = self._schema(self.source.table_id)
        values = self._values(fields, source_schema, self._schema(self.destination_table))
        attachments = self._attachments(fields, source_schema)
        hashes = self._hashes(attachments)
        if values != handoff["values"] or hashes != handoff["attachments"]:
            email_fields = ("Email", "Author Name")
            email_files = ("Original File", "Display HTML", "PDF")
            if (any(values.get(name) != handoff["values"].get(name) for name in email_fields)
                    or any(hashes.get(name) != handoff["attachments"].get(name) for name in email_files)):
                handoff.pop("approval_email_sent", None)
            handoff["values"] = values
            handoff["attachments"] = hashes
            self._save(handoff)
        return attachments

    def _prepare(self, record):
        source_id = str(record.get("id") or "")
        record = self._record(self.source.table_id, source_id)
        fields = record.get("fields")
        if not isinstance(fields, dict) or fields.get("Approved") is not True:
            raise RuntimeError("Approved record has invalid fields")
        submission_id = str(fields.get("Submission ID") or "")
        if not submission_id.isdigit():
            raise RuntimeError("Approved record has an invalid Submission ID")
        matches = list(self._records(self.source.table_id, f"(Submission ID,eq,{submission_id})"))
        if len(matches) != 1 or str(matches[0].get("id")) != source_id:
            raise RuntimeError("Source Submission ID is missing or duplicated")
        state = self.store.get(submission_id)
        if (not state or state.nocodb_record_id != source_id or not state.libanswers_ticket_id
                or not state.jotform_modified):
            raise RuntimeError("Approved record has no complete synchronization state")
        package = (self.output_dir / submission_id).resolve()
        if package != Path(state.local_directory).resolve() or package.parent != self.output_dir.resolve():
            raise RuntimeError("Submission package path does not match synchronization state")
        if (self.review_dir / submission_id).exists():
            raise RuntimeError("Metadata-review package already exists")
        if list(self._records(self.destination_table, f"(Submission ID,eq,{submission_id})")):
            raise RuntimeError("Metadata-review record already exists")
        source_schema = self._schema(self.source.table_id)
        target_schema = self._schema(self.destination_table)
        values = self._values(fields, source_schema, target_schema)
        attachments = self._attachments(fields, source_schema)
        handoff = {
            "submission_id": submission_id, "source_id": source_id,
            "ticket_id": state.libanswers_ticket_id, "modified": state.jotform_modified,
            "values": values,
            "attachments": self._hashes(attachments), "manifest": self._manifest(package),
            "temp_name": ".handoff-" + uuid.uuid4().hex,
            "destination_id": "", "stage": "prepared",
        }
        self._check_jotform(handoff)
        self._save(handoff, self._event(handoff, "approval_handoff_started", {
            "source_record_id": source_id, "ticket_id": handoff["ticket_id"],
            "modified": handoff["modified"], "package_manifest": handoff["manifest"],
            "attachments": handoff["attachments"],
        }))
        return handoff

    def _create_destination(self, handoff):
        matches = list(self._records(self.destination_table,
                                     f"(Submission ID,eq,{handoff['submission_id']})"))
        if handoff["stage"] == "creating":
            if len(matches) != 1 or matches[0].get("id") is None:
                raise RuntimeError("Destination creation outcome is uncertain; reconcile manually")
            handoff["destination_id"] = str(matches[0]["id"])
            handoff["stage"] = "created"
            self._save(handoff, self._event(handoff, "nocodb_destination_created", {
                "destination_record_id": handoff["destination_id"],
            }, basis="assumed", key="recovered"))
            return
        if matches:
            raise RuntimeError("Metadata-review record already exists")
        schema = self._schema(self.source.table_id)
        values = {name: value for name, value in handoff["values"].items()
                  if schema[name]["type"] not in READ_ONLY_TYPES}
        handoff["stage"] = "creating"
        self._save(handoff)
        try:
            response = self._request(
                "POST", self._url(self.destination_table), json=[{"fields": values}]
            ).json()
        except (PermanentHttpError, requests.ConnectTimeout):
            handoff["stage"] = "prepared"
            self._save(handoff)
            raise
        records = response.get("records") if isinstance(response, dict) else response
        if not isinstance(records, list) or not records or not isinstance(records[0], dict):
            raise RuntimeError("Destination creation returned an unexpected response")
        record_id = records[0].get("id")
        if record_id is None:
            raise RuntimeError("Destination creation did not return a record ID")
        handoff["destination_id"] = str(record_id)
        handoff["stage"] = "created"
        self._save(handoff, self._event(handoff, "nocodb_destination_created", {
            "destination_record_id": handoff["destination_id"],
        }))

    def _upload(self, handoff, attachments):
        schema = self._schema(self.destination_table)
        rid = int(handoff["destination_id"]) if handoff["destination_id"].isdigit() else handoff["destination_id"]
        fields = self._record(self.destination_table, rid)["fields"]
        writable = {name: value for name, value in handoff["values"].items()
                    if schema[name]["type"] not in READ_ONLY_TYPES}
        changed = {name: value for name, value in writable.items()
                   if name not in fields or fields[name] != value}
        if changed:
            self._request("PATCH", self._url(self.destination_table),
                          json=[{"id": rid, "fields": changed}])
            fields = self._record(self.destination_table, rid)["fields"]
            if any(name not in fields or fields[name] != value for name, value in writable.items()):
                raise RuntimeError("Destination NocoDB fields could not be updated")
        existing = self._attachments(fields, schema)
        for name, files in attachments.items():
            wanted = self._content_counts(files)
            present = self._content_counts(existing[name])
            if present == wanted:
                continue
            if present:
                self._request("PATCH", self._url(self.destination_table),
                              json=[{"id": rid, "fields": {name: []}}])
            field_id = schema[name].get("id")
            if not field_id:
                raise RuntimeError(f"Missing destination field ID for {name}")
            for file in files:
                self._request(
                    "POST",
                    f"{self._url(self.destination_table)}/{quote(str(rid), safe='')}"
                    f"/fields/{quote(str(field_id), safe='')}/upload",
                    json={"filename": file["name"],
                          "contentType": mimetypes.guess_type(file["name"])[0] or "application/octet-stream",
                          "file": base64.b64encode(file["content"]).decode("ascii")},
                )
        self._check_destination(handoff)
        if handoff["stage"] == "created":
            handoff["stage"] = "uploaded"
            self._save(handoff, self._event(handoff, "nocodb_attachments_uploaded", {
                "destination_record_id": handoff["destination_id"],
                "attachments": handoff["attachments"],
            }))

    def _move_package(self, handoff):
        source = self.output_dir / handoff["submission_id"]
        destination = self.review_dir / handoff["submission_id"]
        temporary = self.review_dir / handoff["temp_name"]
        self.review_dir.mkdir(parents=True, exist_ok=True)
        if handoff["stage"] == "uploaded":
            if destination.exists() or temporary.exists():
                raise RuntimeError("Metadata-review package or staging path already exists")
            if self._manifest(source) != handoff["manifest"]:
                raise RuntimeError("Submission package changed during handoff")
            handoff["stage"] = "copying"
            self._save(handoff)
        if destination.exists():
            if temporary.exists() or self._manifest(destination) != handoff["manifest"]:
                raise RuntimeError("Metadata-review package conflicts with handoff")
        else:
            if temporary.exists():
                shutil.rmtree(temporary)
            if self._manifest(source) != handoff["manifest"]:
                raise RuntimeError("Submission package changed during handoff")
            shutil.copytree(source, temporary)
            if self._manifest(temporary) != handoff["manifest"]:
                raise RuntimeError("Metadata-review package verification failed")
            temporary.rename(destination)
        handoff["stage"] = "copied"
        self._save(handoff, self._event(handoff, "package_copied_to_review", {
            "package_manifest": handoff["manifest"],
        }))

    def _remove_source_package(self, handoff):
        source = self.output_dir / handoff["submission_id"]
        destination = self.review_dir / handoff["submission_id"]
        if self._manifest(destination) != handoff["manifest"]:
            raise RuntimeError("Metadata-review package verification failed")
        if handoff["stage"] == "copied":
            if self._manifest(source) != handoff["manifest"]:
                raise RuntimeError("Source package changed before removal")
            handoff["stage"] = "removing_package"
            self._save(handoff)
        if source.exists():
            remaining = self._manifest(source)
            if any(handoff["manifest"].get(name, object()) != value
                   for name, value in remaining.items()):
                raise RuntimeError("Source package changed during removal")
            shutil.rmtree(source)
        handoff["stage"] = "package_moved"
        self._save(handoff, self._event(handoff, "source_package_removed"))

    def _delete_source(self, handoff):
        initiating_delete = handoff["stage"] == "package_moved"
        if initiating_delete:
            self._check_source(handoff)
            self._check_jotform(handoff)
            handoff["stage"] = "deleting_source"
            self._save(handoff)
        try:
            record = self._record(self.source.table_id, handoff["source_id"])
        except PermanentHttpError as exc:
            if exc.status_code != 404:
                raise
        else:
            if not initiating_delete:
                self._check_source(handoff)
                self._check_jotform(handoff)
            elif record["fields"].get("Approved") is not True:
                raise RuntimeError("Source approval changed during handoff")
            rid = int(handoff["source_id"]) if handoff["source_id"].isdigit() else handoff["source_id"]
            self._request("DELETE", self._url(self.source.table_id), json=[{"id": rid}])
            try:
                self._record(self.source.table_id, handoff["source_id"])
            except PermanentHttpError as exc:
                if exc.status_code != 404:
                    raise
            else:
                raise RuntimeError("NocoDB source record still exists after deletion")
        handoff["stage"] = "source_deleted"
        self._save(handoff, self._event(handoff, "nocodb_source_deleted", {
            "source_record_id": handoff["source_id"],
        }))

    def _finish(self, handoff):
        submission_id = handoff["submission_id"]
        if handoff["stage"] == "source_deleted":
            self._check_jotform(handoff)
            handoff["stage"] = "deleting_jotform"
            self._save(handoff)
        if handoff["stage"] == "deleting_jotform":
            try:
                submission = self._jotform(submission_id)
            except PermanentHttpError as exc:
                if exc.status_code != 404:
                    raise
            else:
                if submission.get("status") != "DELETED":
                    self._check_jotform(handoff)
                    response = self._jotform_request("DELETE", submission_id)
                    try:
                        result = response.json()
                    except ValueError as exc:
                        raise RuntimeError("Jotform deletion returned invalid JSON") from exc
                    if not isinstance(result, dict) or result.get("responseCode") != 200:
                        code = result.get("responseCode") if isinstance(result, dict) else None
                        raise RuntimeError(f"Jotform deletion was not confirmed (responseCode={code!r})")
            handoff["stage"] = "jotform_deleted"
            self._save(handoff, self._event(handoff, "jotform_submission_deleted"))
        if handoff["stage"] == "jotform_deleted":
            self.libanswers.close_ticket(handoff["ticket_id"])
            handoff["stage"] = "done"
            self._save(handoff, self._event(handoff, "ticket_closed", {
                "ticket_id": handoff["ticket_id"],
            }))

    def _resume(self, handoff):
        stage = handoff["stage"]
        if stage == "done":
            return
        if stage in {"prepared", "creating"}:
            self._refresh_source(handoff)
            self._check_jotform(handoff)
            self._create_destination(handoff)
        if handoff["stage"] in {
            "created", "uploaded", "copying", "copied", "removing_package",
            "package_moved", "deleting_source",
        }:
            try:
                attachments = self._refresh_source(handoff)
            except PermanentHttpError as exc:
                if handoff["stage"] != "deleting_source" or exc.status_code != 404:
                    raise
            else:
                self._upload(handoff, attachments)
        if handoff["stage"] in {
            "uploaded", "copying", "copied", "removing_package", "package_moved",
            "deleting_source", "source_deleted", "deleting_jotform", "jotform_deleted",
        }:
            self._notify_approval(handoff)
        if handoff["stage"] in {"uploaded", "copying"}:
            self._check_destination(handoff)
            self._move_package(handoff)
        if handoff["stage"] in {"copied", "removing_package"}:
            self._check_destination(handoff)
            self._remove_source_package(handoff)
        if handoff["stage"] in {"package_moved", "deleting_source"}:
            self._check_destination(handoff)
            if self._manifest(self.review_dir / handoff["submission_id"]) != handoff["manifest"]:
                raise RuntimeError("Metadata-review package verification failed")
            self._delete_source(handoff)
        if handoff["stage"] in {"source_deleted", "deleting_jotform", "jotform_deleted"}:
            self._check_destination(handoff)
            if self._manifest(self.review_dir / handoff["submission_id"]) != handoff["manifest"]:
                raise RuntimeError("Metadata-review package verification failed")
            self._finish(handoff)

    def poll(self, excluded_ids=()):
        if self.source.api_version != "v3":
            raise RuntimeError("Approved handoff requires the NocoDB v3 API")
        failed = 0
        handoffs = self._all()
        for handoff in handoffs:
            if handoff["submission_id"] in excluded_ids:
                continue
            try:
                self._resume(handoff)
                self.store.record_recovery(handoff["submission_id"], "approval_handoff_recovered")
            except Exception as exc:
                failed += 1
                self.store.record_failure(handoff["submission_id"], "approval_handoff_failed", exc)
                log.exception("Approved handoff failed for submission %s", handoff["submission_id"])
        known = {item["submission_id"] for item in handoffs}
        for record in self._records(self.source.table_id, "(Approved,checked)"):
            submission_id = str((record.get("fields") or {}).get("Submission ID") or "")
            if submission_id in known or submission_id in excluded_ids:
                continue
            handoff = None
            try:
                handoff = self._prepare(record)
                known.add(handoff["submission_id"])
                self._resume(handoff)
                self.store.record_recovery(submission_id, "approval_handoff_recovered")
            except Exception as exc:
                failed += 1
                if handoff:
                    self.store.record_failure(submission_id, "approval_handoff_failed", exc)
                log.exception("Could not hand off approved submission %s", submission_id)
        return failed
