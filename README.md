# ir_submissions
A polling service for pulling down IR submissions from Jotform.

Every ~5 minutes it checks Jotform, writes submissions and uploaded files to
`$STORAGE_DIR`, runs Pandoc/LibreOffice conversions and a11y-toolkit accessibility audits (each inside a
sandboxed container, see below), and synchronizes the result to
LibAnswers and NocoDB.

## Use
1. Set the environment variables in an `.env` file. `.env.example` contains the
   supported names and safe placeholders.
2. Build the converter image: `docker compose --profile build-only build converter`.
3. `docker compose up -d --build` (starts the app and the conversion launcher).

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

If NocoDB rejects a select option, the service logs the field and retries with
that NocoDB value blank. The original Jotform answer remains in the submission's
`metadata.yml` on disk. The automatic-response status is an exception: if
NocoDB rejects it, synchronization fails and retries rather than clearing it.

### Submission event history

`sync.sqlite3` also holds `submission_events`, an append-only log (inserts only;
triggers reject updates and deletes) of significant events per submission:
receipt/edits with file hashes, conversion and accessibility audits, NocoDB
sync and transfer, ticket creation/closure, notifications, Jotform deletion,
and failures/recoveries. Events are written in the same transaction as the
related checkpoint where possible, deduplicated across retries, and kept after
source records are deleted. Each event has a `basis`: `observed` or `assumed`.
Email events mean the SMTP server accepted the message (`delivery_confirmed`
is false), not that it was delivered. Routine polling is not logged.

View a submission's chronological history with:

    python state_store.py history <submission_id> [--db path\to\sync.sqlite3]

### Approved submissions

The approval workflow is in `approved_handoff.py`. NocoDB and LibAnswers API
clients are in `integrations.py`. For the configured source table, the service
checks approved records before polling Jotform and transfers them to the
approved table. Set these table IDs with `NOCODB_APPROVAL_SOURCE_TABLE_ID` and
`NOCODB_METADATA_REVIEW_TABLE_ID`. `NOCODB_TABLE_ID` must match the approval
source table. Both tables must be in the configured base and the workflow
requires the v3 API.

The destination receives matching fields except `Approved` and `Status`.
Attachments, including staff-added replacements, are downloaded from NocoDB
and uploaded independently, their SHA-256 hashes and counts are checked per
field. NocoDB may add suffixes to destination filenames, thus the approval email
uses the source filenames for the verified content. The package is
copied and verified under `metadata_review`, then removed from the submission
directory. Docker Compose persists `./metadata_review` separately from
`STORAGE_DIR`; outside Compose, set `METADATA_REVIEW_DIR` if it is not the
`metadata_review` sibling of `OUTPUT_DIR`.

Before moving the package or deleting the source, the service emails the
submitter that their document is approved. It attaches the current NocoDB
originals, HTML, and PDF and asks them to report conversion issues within seven
days. The email uses the verified destination attachments, not older local
copies. If the submitter's email, an original, HTML, or PDF is missing, or
sending fails, the handoff remains pending and is retried on later polls.

The metadata-review record's creation timestamp is an approximate start
for the seven-day period. The creation timestamp does not change if an updated
email is sent during a retry. The service does not wait seven days before
continuing the handoff. A crash or connection failure after acceptance but
before the sent checkpoint could theorectically cause a duplicate email, but is
unlikely in practice. Previously completed handoffs are not emailed retroactively.

The service deletes the source NocoDB row by ID only after checking
the destination and package. It then deletes the Jotform submission and closes
the LibAnswers ticket. It checks Jotform's deletion response code and verifies
ticket closure; a later retry also recognizes an already-deleted submission.
A newer Jotform edit clears
`Approved` and requires another review. The handoff checkpoints are stored in
the same SQLite database as synchronization state, retain and back up that
database along with both package directories. Polling processes sharing that
database use a lock to avoid overlapping cycles.

Approval polling starts automatically for the configured source table.

The service logs failures and retries on later polls. It stops if a destination
record or package already exists before the handoff, or if approval is revoked.
If a creation response is lost, the service reuses the matching destination
record on retry. If the outcome is uncertain and no matching record is found,
manual reconciliation is needed to avoid creating a duplicate; check both
tables and retain the SQLite checkpoints.

Attachments are downloaded using the current URLs from NocoDB, not local
copies. Redirects are allowed only to the configured NocoDB origin and
`https://process.archives.albany.edu`; NocoDB credentials are sent only to
the configured NocoDB origin. Downloads are checked for HTTP errors and
incomplete transfers using available HTTP headers; a NocoDB-reported size is
not required. Attachment failures leave the source record intact for retry.
Source checks and deletion are not atomic: edits made after the last check may
not be copied. Jotform and NocoDB also cannot be updated atomically; an edit
can require manual recovery.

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
| Display HTML | Generated `.html`, sanitized with `nh3` to a static subset (no scripts, styles, forms, embeds, event handlers, or non-web links) |
| Markdown | Generated `.md`, converted from the sanitized HTML with raw HTML disabled |
| PDF | DOCX converted to tagged PDF with PDF/UA export enabled |
| Accessibility report | `<name>-accessibility-report.docx` |
| Accessibility summary | `<name>_summary-report.html` contents (rich text) |

PDFs are exported directly from DOCX by LibreOffice. Tagged PDF and PDF/UA
export options are enabled. If no PDF is generated, existing PDF attachments
are left unchanged and reflects the original submission.

The HTML is audited with `a11ytoolkit audit`; the raw result is saved as
`<name>.json` next to the files, and the docx and summary are built from it by
`accessibility_report_docx.py` and `accessibility_report_summary.py`.
The HTML summary omits unmeasured criteria, `no_bypass`, `multi_h1`,
`heading_quality`, and example locations. It shows the issue, remediation,
count, and examples when provided by the audit; table-header findings include
a link to instructions for fixing headers in Word. The displayed score is the
original toolkit score, which may still reflect omitted findings; the full DOCX
report retains them.

For HTML conversion, the submission's Language answer is mapped to a language
tag and passed to Pandoc. Missing or unrecognized values are not guessed;
unrecognized values are logged. Existing unchanged submissions are not
automatically reconverted or re-audited when these settings change.

New tickets include the author, email, document type, department, a NocoDB row
link, and a submitter edit link (`JOTFORM_EDIT_URL_BASE`, default
`https://albany.jotform.com/edit`).

### Automatic accessibility response

For new and edited submissions, the ticket includes the score and text of each
generated accessibility summary. If an audit reports a signal other than
`no_bypass`, `multi_h1`, or `heading_quality`, the service emails the
submitter's Email field.
The email includes the edit link and summaries and attaches all full
accessibility reports for the submission. The score does not determine whether
an email is sent. Automated checks are not a complete accessibility assessment.

If none of the original uploaded files has a `.docx`, `.tex`, `.typ`, or `.md`
extension (case-insensitive), a separate email asks the submitter to add one.
Generated files do not count. This message includes the edit link but no
accessibility report. These extensions satisfy the source-file requirement;
currently only `.docx` uploads are converted and audited automatically.

After the SMTP relay accepts the email, the service records the notification in
LibAnswers and sets NocoDB Status to `Auto responded to submitter`. Add that
exact option to the NocoDB Status field. Recording uses the LibAnswers ticket
details update API, which **replaces ticket details and can overwrite staff
edits**. Updates also replace ticket details with the latest summaries.
SMTP acceptance is not proof of delivery.

Edit [`templates/accessibility_notification.html`](templates/accessibility_notification.html),
[`templates/missing_source_notification.html`](templates/missing_source_notification.html),
or [`templates/approval_notification.html`](templates/approval_notification.html)
to change the emails. Available placeholders are `$submitter_name`, `$submission_id`,
`$edit_url`, and `$accessibility_summary. Values are HTML-escaped in the HTML part, and
newlines in values become `<br>`. The missing-source and accessibility bodies must retain
`$edit_url`; the accessibility email must also retain `$accessibility_summary`. Docker
Compose mounts the templates directory read-only into the container, so changes on the host
are used for subsequent emails.

Notification progress is saved per submission version. If recording the ticket
or status fails, the service retries without deliberately resending the email,
including when a newer edit arrives. SMTP cannot guarantee exactly-once
delivery: a crash or connection failure after relay acceptance but before the
local sent checkpoint can lead to a duplicate on retry. Failed or missing
audits cannot establish a passing score and are logged; accessibility responses
use only generated reports.

## Sandboxed conversion
DOCX conversion (Pandoc, LibreOffice, accessibility audit) never runs in the main app. The app writes a job
to a filesystem queue (`$JOBS_DIR`, mounted at `/jobs`) and waits for the result. `launcher.py`, a stdlib-only
process run by the `launcher` Compose service, is the only component with the Docker socket. The app and the
conversion containers have none, and the launcher gets no `.env`/API credentials, no network, a read-only root
filesystem and only the capabilities it needs. Note that Docker socket access is root-equivalent on the host,
so its important tokeep the launcher image minimal. Its logs go to stdout/stderr (`docker compose logs launcher`),
rotated at 10 MB x 3 files, and it uses `restart: unless-stopped`.

```
$JOBS_DIR/incoming/<id>/{source,job.json}   written by the app
$JOBS_DIR/results/<id>/{status.json,files/} written by the launcher
```

Setup: `docker compose --profile build-only build converter`, then `docker compose up -d --build`.

The launcher's work directory (`LAUNCHER_WORK_DIR`, default `/var/lib/ir-converter`) is mounted at the same
path inside and outside the launcher container. This is required: the Docker daemon resolves the bind-mount
sources of the conversion containers on the Docker host, so the path must exist there. On Docker Desktop it
lives inside the Docker VM. Launcher options (`--max-concurrent` (2), `--job-timeout` (240s), `--memory` (2g),
`--cpus` (1.5), `--pids` (256), `--tmp-mib`, `--work-mib`, `--max-output-*`, `--a11y-max-html` (largest HTML
the accessibility audit accepts; a11y-toolkit's own limit is 3 MB, the default here is 10,000,000 characters),
`--image`, `--uid/--gid`) can be set by extending the `command` of the `launcher` service.

Each job runs in a fresh container with `--network none`, a non-root user, read-only root filesystem, all
capabilities dropped, `no-new-privileges`, Docker's default seccomp profile, no secrets or application
state, a read-only input mount, a separate output mount, size-limited `noexec` tmpfs storage, and CPU, memory,
PID, file-size and time limits. The container is killed and removed on completion or timeout; labelled
leftovers are removed at launcher start. Job metadata can only carry the document name, language and reserved
PDF names; the image, command, mounts and security options are fixed by the launcher.

Inputs are validated by the launcher and again in the container, with limits enforced on streamed bytes, not
ZIP headers: file size, total/member uncompressed size, member count and compression ratio
(`DOCX_MAX_FILE_BYTES`, `DOCX_MAX_UNCOMPRESSED_BYTES`, `DOCX_MAX_MEMBER_BYTES`, `DOCX_MAX_MEMBERS`,
`DOCX_MAX_COMPRESSION_RATIO`). Encrypted, malformed, macro-enabled, ActiveX/embedded-object and
external-relationship documents are rejected. Pandoc runs with `--sandbox`; LibreOffice runs with macros
disabled and links not updated. Source files are never modified.

If the launcher is down or Docker is unavailable, the app raises (after the launcher heartbeat goes stale) and the submission is retried on the next poll
as before; rejected or failed conversions are logged and skipped as before. App settings: `CONVERSION_JOBS_DIR`
(`/jobs`) and `CONVERSION_WAIT_SECONDS` (900). Only `.docx` is supported; the job `format` field is the
extension point for `.tex`.

## Tests
Tests are in `test_main.py` and `test_approved_handoff.py` and use `pytest`. Pandoc, a11ytoolkit, and network calls are mocked, and no environment variables are needed.

```
pip install -r requirements.txt
pytest
```

Email is sent through the SMTP relay in `SMTP_HOST`/`SMTP_PORT`.
