import base64
import json
import logging
import mimetypes
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from urllib.parse import quote, urljoin, urlsplit

import requests


log = logging.getLogger("ir_submissions")


class PermanentHttpError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None, body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class HttpError(Exception):
    pass


def request_with_retry(
    method: str,
    url: str,
    *,
    session: Optional[requests.Session] = None,
    max_attempts: int = 4,
    timeout: int = 60,
    **kwargs: Any,
) -> requests.Response:
    client = session or requests
    for attempt in range(1, max_attempts + 1):
        try:
            response = client.request(method, url, timeout=timeout, **kwargs)
        except requests.Timeout as exc:
            if attempt == max_attempts:
                raise
            delay = 2 ** (attempt - 1)
            log.warning("Retrying HTTP timeout in %ss: url=%s attempt=%d", delay, url, attempt)
            time.sleep(delay)
            continue
        if response.status_code in (429,) or response.status_code >= 500:
            if attempt == max_attempts:
                response.raise_for_status()
                raise HttpError(f"HTTP {response.status_code}")
            delay = 2 ** (attempt - 1)
            log.warning(
                "Retrying transient HTTP %d in %ss: url=%s attempt=%d",
                response.status_code,
                delay,
                url,
                attempt,
            )
            time.sleep(delay)
            continue
        if 400 <= response.status_code < 500:
            raise PermanentHttpError(
                f"Permanent HTTP {response.status_code} for {url}: {response.text[:500]}",
                status_code=response.status_code,
                body=response.text,
            )
        response.raise_for_status()
        return response
    raise HttpError("HTTP retry attempts exhausted")


class LibAnswersClient:
    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        queue_id: str,
        token_url: str,
        create_path: str,
        update_path: str,
        timeout: int = 60,
    ):
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.queue_id = queue_id
        self.token_url = token_url
        self.create_path = create_path
        self.update_path = update_path
        self.timeout = timeout
        self._token: Optional[str] = None
        self._expires_at = 0.0
        self.session = requests.Session()

    def validate_config(self) -> None:
        missing = [
            name
            for name, value in (
                ("LIBANSWERS_BASE_URL", self.base_url),
                ("LIBANSWERS_CLIENT_ID", self.client_id),
                ("LIBANSWERS_CLIENT_SECRET", self.client_secret),
                ("LIBANSWERS_QUEUE_ID", self.queue_id),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(f"Missing required environment variable(s): {', '.join(missing)}")

    def _get_token(self) -> str:
        if self._token and time.time() < self._expires_at - 30:
            return self._token
        response = request_with_retry(
            "POST",
            self.token_url,
            session=self.session,
            timeout=self.timeout,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )
        payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("LibAnswers OAuth response did not contain access_token")
        expires_in = int(payload.get("expires_in", 3600))
        self._token = token
        self._expires_at = time.time() + expires_in
        return token

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._get_token()}", "Accept": "application/json"}

    def create_ticket(self, submitter_name: str, submitter_email: str, subject: str, summary: str) -> str:
        payload = {
            "quid": self.queue_id,
            "pname": submitter_name,
            "pemail": submitter_email,
            "pquestion": subject,
            "pdetails": summary,
        }
        response = request_with_retry(
            "POST",
            self.base_url + self.create_path,
            session=self.session,
            timeout=self.timeout,
            headers=self._headers(),
            data=payload,
        )
        data = response.json()
        ticket_id = ""
        if isinstance(data, dict):
            # The verified create response carries only `ticketUrl`; it is stored as
            # the ticket reference when no explicit ID field is returned.
            ticket_id = str(
                data.get("id") or data.get("ticket_id") or data.get("ticketId") or data.get("ticketUrl") or ""
            )
        if not ticket_id:
            keys = sorted(data) if isinstance(data, dict) else type(data).__name__
            raise RuntimeError(
                f"LibAnswers create-ticket response did not contain a ticket ID; response keys: {keys}"
            )
        return ticket_id

    @staticmethod
    def ticket_numeric_id(ticket_ref: str) -> str:
        """Extract the ticket ID from a stored reference such as `/admin/ticket?qid=123`."""
        match = re.search(r"qid=(\d+)", str(ticket_ref))
        return match.group(1) if match else str(ticket_ref)

    def update_ticket_details(self, ticket_id: str, details: str) -> None:
        """Replace the ticket's details text.

        The LibAnswers update endpoint accepts `pdetails`/`pquestion` but has no
        append-note parameter, so callers send the complete refreshed text.
        """
        if not self.update_path:
            raise RuntimeError(
                "LibAnswers ticket update requires LIBANSWERS_TICKET_UPDATE_PATH"
            )
        path = self.update_path.format(ticket_id=quote(self.ticket_numeric_id(ticket_id), safe=""))
        request_with_retry(
            "POST",
            self.base_url + path,
            session=self.session,
            timeout=self.timeout,
            headers=self._headers(),
            data={"pdetails": details},
        )

    def close_ticket(self, ticket_id: str) -> None:
        numeric_id = quote(self.ticket_numeric_id(ticket_id), safe="")
        view_url = f"{self.base_url}/api/1.1/ticket/{numeric_id}/view"

        def closed() -> bool:
            response = request_with_retry(
                "GET", view_url, session=self.session, timeout=self.timeout,
                headers=self._headers(), allow_redirects=False,
            )
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"LibAnswers ticket view returned HTTP {response.status_code}")
            data = response.json()
            status = data.get("status", data) if isinstance(data, dict) else None
            return isinstance(status, dict) and status.get("value") == 5

        if not closed():
            if not self.update_path:
                raise RuntimeError("LibAnswers ticket update path is not configured")
            path = self.update_path.format(ticket_id=numeric_id)
            response = request_with_retry(
                "POST", self.base_url + path, session=self.session, timeout=self.timeout,
                headers=self._headers(), data={"status": "5"}, allow_redirects=False,
            )
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"LibAnswers ticket update returned HTTP {response.status_code}")
        if not closed():
            raise RuntimeError("LibAnswers ticket closure could not be verified")


class NocoDBClient:
    def __init__(
        self,
        base_url: str,
        api_token: str,
        base_id: str,
        table_id: str,
        api_version: str = "v3",
        timeout: int = 60,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.base_id = base_id
        self.table_id = table_id
        self.api_version = api_version if api_version in ("v2", "v3") else "v2"
        self.timeout = timeout
        self.session = requests.Session()
        self._field_ids: Optional[Dict[str, str]] = None

    def validate_config(self) -> None:
        missing = [
            name
            for name, value in (
                ("NOCODB_BASE_URL", self.base_url),
                ("NOCODB_API_TOKEN", self.api_token),
                ("NOCODB_TABLE_ID", self.table_id),
            )
            if not value
        ]
        if self.api_version == "v3" and not self.base_id:
            missing.append("NOCODB_BASE_ID")
        if missing:
            raise RuntimeError(f"Missing required environment variable(s): {', '.join(missing)}")

    def record_url(self, record_id: str) -> str:
        return f"{self.base_url}/dashboard/#/nc/{self.base_id}/{self.table_id}?rowId={record_id}"

    def _headers(self) -> Dict[str, str]:
        return {"xc-token": self.api_token, "Accept": "application/json", "Content-Type": "application/json"}

    def _records_url(self) -> str:
        if self.api_version == "v3":
            return f"{self.base_url}/api/v3/data/{self.base_id}/{self.table_id}/records"
        return f"{self.base_url}/api/v2/tables/{self.table_id}/records"

    def iter_records(self):
        if self.api_version != "v3":
            raise RuntimeError("The stage workflow requires the NocoDB v3 API")
        url = self._records_url()
        original = urlsplit(url)
        params = {"limit": 100}
        seen = set()
        while url:
            parts = urlsplit(url)
            if (parts.scheme, parts.netloc, parts.path) != (
                original.scheme, original.netloc, original.path
            ) or url in seen:
                raise RuntimeError("Unsafe or repeated NocoDB pagination URL")
            seen.add(url)
            response = request_with_retry(
                "GET", url, session=self.session, timeout=self.timeout,
                headers=self._headers(), params=params, allow_redirects=False,
            )
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"NocoDB API returned HTTP {response.status_code}")
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
                raise RuntimeError("Unexpected NocoDB record list")
            yield from payload["records"]
            next_url = payload.get("next")
            if next_url is not None and not isinstance(next_url, str):
                raise RuntimeError("Unexpected NocoDB pagination value")
            url = urljoin(url, next_url) if next_url else None
            params = None

    def get_record(self, record_id: str):
        response = request_with_retry(
            "GET", f"{self._records_url()}/{quote(str(record_id), safe='')}",
            session=self.session, timeout=self.timeout, headers=self._headers(),
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"NocoDB API returned HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("fields"), dict):
            raise RuntimeError("Unexpected NocoDB record response")
        if payload.get("field_errors"):
            raise RuntimeError("NocoDB reported errors reading record fields")
        return payload

    def find_by_submission_id(self, submission_id: str) -> Optional[str]:
        params = {"where": f'(Submission ID,eq,{submission_id})', "limit": 1}
        response = request_with_retry(
            "GET",
            self._records_url(),
            session=self.session,
            timeout=self.timeout,
            headers=self._headers(),
            params=params,
        )
        payload = response.json()
        records = payload.get("records") if isinstance(payload, dict) else payload
        if not records:
            records = payload.get("list") if isinstance(payload, dict) else None
        if not records:
            return None
        record = records[0]
        return str(record.get("Id") or record.get("id") or "")
    
    def _write(self, method: str, url: str, make_payload: Any, fields: Dict[str, Any]) -> requests.Response:
        """Send a write, blanking rejected select options and logging the affected fields."""
        fields = dict(fields)
        for _ in range(len(fields) + 1):
            try:
                return request_with_retry(
                    method,
                    url,
                    session=self.session,
                    timeout=self.timeout,
                    headers=self._headers(),
                    json=make_payload(fields),
                )
            except PermanentHttpError as exc:
                column = self._invalid_option_column(exc)
                if (
                    not (column in fields and fields[column] is not None)
                    or column in {"Stage", "Embargo Period", "Errors"}
                    or (column == "Status" and fields[column] in (
                        "Auto responded to submitter", "Review complete",
                    ))
                ):
                    raise
                log.warning(
                    "NocoDB rejected value for select column %r; sending it empty instead",
                    column,
                )
                fields[column] = None
        raise RuntimeError("NocoDB write failed after clearing invalid select options")

    @staticmethod
    def _invalid_option_column(exc: PermanentHttpError) -> Optional[str]:
        if exc.status_code != 422:
            return None
        try:
            body = json.loads(exc.body)
        except ValueError:
            return None
        if not isinstance(body, dict) or body.get("error") != "INVALID_VALUE_FOR_FIELD":
            return None
        match = re.search(r'for column "(.+)"$', str(body.get("message", "")))
        return match.group(1) if match else None

    def _field_id(self, field_name: str) -> str:
        if self._field_ids is None:
            response = request_with_retry(
                "GET",
                f"{self.base_url}/api/v3/meta/bases/{self.base_id}/tables/{self.table_id}",
                session=self.session,
                timeout=self.timeout,
                headers=self._headers(),
            )
            self._field_ids = {f["title"]: f["id"] for f in response.json().get("fields", [])}
        try:
            return self._field_ids[field_name]
        except KeyError:
            raise RuntimeError(f"NocoDB table has no field named {field_name!r}") from None

    def replace_attachments(self, record_id: str, field_name: str, paths: Iterable[Path]) -> None:
        """Replace an Attachment field's files (v3 only; uploads append, so clear first)."""
        if self.api_version != "v3":
            raise RuntimeError("Attachment upload is only implemented for the NocoDB v3 API")
        rid: Any = int(record_id) if str(record_id).isdigit() else record_id
        field_id = self._field_id(field_name)
        request_with_retry(
            "PATCH",
            self._records_url(),
            session=self.session,
            timeout=self.timeout,
            headers=self._headers(),
            json=[{"id": rid, "fields": {field_name: []}}],
        )
        for path in paths:
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            request_with_retry(
                "POST",
                f"{self._records_url()}/{record_id}/fields/{field_id}/upload",
                session=self.session,
                timeout=max(self.timeout, 300),
                headers=self._headers(),
                json={
                    "contentType": content_type,
                    "file": base64.b64encode(path.read_bytes()).decode("ascii"),
                    "filename": path.name,
                },
            )

    def create_record(self, fields: Dict[str, Any]) -> str:
        if self.api_version == "v3":
            make_payload = lambda f: [{"fields": f}]
        else:
            make_payload = lambda f: f
        response = self._write("POST", self._records_url(), make_payload, fields)
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("records"), list) and data["records"]:
            record = data["records"][0]
        elif isinstance(data, list) and data:
            record = data[0]
        elif isinstance(data, dict):
            record = data.get("record") or data
            if isinstance(record, list) and record:
                record = record[0]
        else:
            record = {}
        record_id = str(record.get("Id") or record.get("id") or "")
        if not record_id:
            raise RuntimeError("NocoDB create-record response did not contain a record ID")
        return record_id

    def update_record(self, record_id: str, fields: Dict[str, Any]) -> None:
        if self.api_version == "v3":
            # v3 takes the record ID in the body of a PATCH to the collection URL.
            url = self._records_url()
            rid: Any = int(record_id) if str(record_id).isdigit() else record_id
            make_payload = lambda f: [{"id": rid, "fields": f}]
        else:
            url = f"{self._records_url()}/{record_id}"
            make_payload = lambda f: f
        self._write("PATCH", url, make_payload, fields)
