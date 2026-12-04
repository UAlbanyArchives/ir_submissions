# ir_submissions
A polling service for pulling down IR submissions from Jotform.

Every 5 minutes it checks Jotform, writes submissions and uploaded files to
`$STORAGE_DIR`, runs Pandoc conversions and a11y-toolkit accessibility audits, and synchronizes the result to
LibAnswers and NocoDB.

## Use
1. Set the environment variables in an `.env` file. `.env.example` contains the
   supported names and safe placeholders.
2. `docker compose up -d --build`

## Configuration

Required Jotform variables are `JOTFORM_API_KEY` and `JOTFORM_FORM_ID`.
`JOTFORM_API_URL`, `OUTPUT_DIR`, `POLL_INTERVAL_SECONDS`, and
`STATE_DB_PATH` are optional.

LibAnswers requires `LIBANSWERS_BASE_URL`, `LIBANSWERS_CLIENT_ID`,
`LIBANSWERS_CLIENT_SECRET`, and `LIBANSWERS_QUEUE_ID`.

NocoDB requires `NOCODB_BASE_URL`, `NOCODB_API_TOKEN`, and
`NOCODB_TABLE_ID`. `NOCODB_BASE_ID` is required for the v3 API.
`NOCODB_API_VERSION` defaults to `v3`.

## State and integrations

Synchronization relationships are stored in `sync.sqlite3` inside the storage
directory. The Jotform ID is the stable key. A ticket or NocoDB record ID is
saved immediately after it is successfully created, allowing a later failure to
retry without duplicating completed work.

NocoDB submitter fields are mapped in `mapper.py`; staff-managed fields are
excluded from synchronization updates.

## API Connections

The NocoDB client supports v2 and v3 and is selectable with
`NOCODB_API_VERSION`. Verify `NOCODB_BASE_ID`, `NOCODB_TABLE_ID`, and the
installed NocoDB API version against the target instance.

LibAnswers ticket creation uses `POST /api/1.1/ticket/create` (verified) with
form-encoded `quid`, `pname`, `pemail`, `pquestion`, and `pdetails`.

When a submission is edited, a reply listing the changed fields is emailed to
`TICKET_EMAIL` (the queue address) with subject `TICKET_REPLY_SUBJECT`
(default `Re: IR submission {submission_id}`). The LibAnswers API has no reply
endpoint (`/ticket/{id}/update` only replaces `pdetails`/`pquestion`), so this
relies on LibAnswers threading the email into the existing ticket.

### How LibAnswers threads email replies

LibAnswers appends an inbound email to an existing ticket only when both hold:

1. The subject matches the ticket's subject, including the
   `[Queue name]` prefix, e.g.
   `RE: [TEST Electronic Theses & Dissertations (ETDs)] IR submission <id>`
   (set `TICKET_REPLY_SUBJECT`; `{submission_id}` is substituted). LibAnswers
   HTML-escapes the queue name in its subjects, so a queue named
   `Theses & Dissertations` appears in the email header as
   `Theses &amp; Dissertations`; the setting must use the literal `&amp;`.
   Copy the subject from the raw headers of the ticket notification email.
2. The sender is the ticket's patron (the submitter). Mail from any other
   address creates a new ticket for an "Anon" patron. The `From` header is
   therefore the submitter's email, while the SMTP envelope sender stays
   `MAIL_FROM`.

If a reply shows up as a new "Anon" ticket, check the subject and the sender
address first. The SMTP relay is set with `SMTP_HOST`/`SMTP_PORT`.

### NocoDB attachments and accessibility reports

For each new or edited submission, local files are uploaded to NocoDB
(replacing earlier uploads) via the v3 per-field upload endpoint:

| NocoDB field | Content |
|---|---|
| Original File | Files uploaded to Jotform (`.docx`, `.tex`, etc.) |
| Display HTML | Generated `.html` |
| Markdown | Generated `.md` |
| Accessibility report | `<name>-accessibility-report.docx` |
| Accessibility summary | `<name>_summary-report.html` contents (rich text) |

The HTML is audited with `a11ytoolkit audit`; the raw result is saved as
`<name>.json` next to the files, and the docx and summary are built from it by
`accessibility_report_docx.py` and `accessibility_report_summary.py`.

New tickets include the author, email, document type, department, a NocoDB row
link, and a submitter edit link (`JOTFORM_EDIT_URL_BASE`, default
`https://albany.jotform.com/edit`).

## Tests
Tests are in `test_main.py` and use `pytest`. Pandoc, a11ytoolkit, and network calls are mocked, and no environment variables are needed.

```
pip install -r requirements.txt
pytest
```

Email is sent through the SMTP relay in `SMTP_HOST`/`SMTP_PORT`.
