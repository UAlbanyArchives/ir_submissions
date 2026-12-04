import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    jotform_api_key: str
    jotform_form_id: str
    jotform_api_url: str
    out_dir: str
    poll_interval_seconds: int
    libanswers_base_url: str = ""
    libanswers_client_id: str = ""
    libanswers_client_secret: str = ""
    libanswers_queue_id: str = ""
    libanswers_token_url: str = "https://albany.libanswers.com/api/1.1/oauth/token"
    libanswers_ticket_create_path: str = "/api/1.1/ticket/create"
    libanswers_ticket_update_path: str = ""
    nocodb_base_url: str = ""
    nocodb_api_token: str = ""
    nocodb_base_id: str = ""
    nocodb_table_id: str = ""
    nocodb_api_version: str = "v3"
    smtp_host: str = "localhost"
    mail_from: str = ""
    ticket_email: str = ""
    sqlite_path: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        def required(name: str) -> str:
            value = os.environ.get(name, "").strip()
            if not value:
                raise RuntimeError(f"Missing required environment variable: {name}")
            return value

        out_dir = os.environ.get("OUTPUT_DIR") or os.environ.get("STORAGE_DIR") or "/data"
        base_dir = out_dir if out_dir != "/data" else os.environ.get("STORAGE_DIR", "/data")
        sqlite_path = os.environ.get("STATE_DB_PATH", str(os.path.join(base_dir, "sync.sqlite3")))

        return cls(
            jotform_api_key=required("JOTFORM_API_KEY"),
            jotform_form_id=required("JOTFORM_FORM_ID"),
            jotform_api_url=os.environ.get("JOTFORM_API_URL", "https://api.jotform.com").rstrip("/"),
            out_dir=out_dir,
            poll_interval_seconds=int(os.environ.get("POLL_INTERVAL_SECONDS", "300")),
            libanswers_base_url=os.environ.get("LIBANSWERS_BASE_URL", "").rstrip("/"),
            libanswers_client_id=os.environ.get("LIBANSWERS_CLIENT_ID", ""),
            libanswers_client_secret=os.environ.get("LIBANSWERS_CLIENT_SECRET", ""),
            libanswers_queue_id=os.environ.get("LIBANSWERS_QUEUE_ID", ""),
            libanswers_token_url=os.environ.get(
                "LIBANSWERS_TOKEN_URL", "https://albany.libanswers.com/api/1.1/oauth/token"
            ),
            libanswers_ticket_create_path=os.environ.get(
                "LIBANSWERS_TICKET_CREATE_PATH", "/api/1.1/ticket/create"
            ),
            libanswers_ticket_update_path=os.environ.get("LIBANSWERS_TICKET_UPDATE_PATH")
            or "/api/1.1/ticket/{ticket_id}/update",
            nocodb_base_url=os.environ.get("NOCODB_BASE_URL", "").rstrip("/"),
            nocodb_api_token=os.environ.get("NOCODB_API_TOKEN", ""),
            nocodb_base_id=os.environ.get("NOCODB_BASE_ID", ""),
            nocodb_table_id=os.environ.get("NOCODB_TABLE_ID", ""),
            nocodb_api_version=os.environ.get("NOCODB_API_VERSION", "v3").lower(),
            smtp_host=os.environ.get("SMTP_HOST", "localhost"),
            mail_from=os.environ.get("MAIL_FROM", ""),
            ticket_email=os.environ.get("TICKET_EMAIL", ""),
            sqlite_path=sqlite_path,
        )
