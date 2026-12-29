# ir_submissions
A polling service for pulling down IR submissions from Jotform.

Every ~5 minutes it checks Jotform, writes submissions and uploaded files to
`$STORAGE_DIR`, runs Pandoc/LibreOffice conversions and a11y-toolkit accessibility audits (each inside a
sandboxed container, see below), and synchronizes the result to
LibAnswers and NocoDB.

## Proposed submission workflow

This overview describes the intended process for repository staff and authors.
NocoDB is the staff workspace for tracking a submission, LibAnswers is used for
the related support ticket and communication.

1. **Submit.** The author completes the Jotform and uploads their work. The
   service saves the submission locally, creates a NocoDB record in the **1-Submission**
   stage, and opens a LibAnswers ticket.
2. **Check accessibility.** For a Word `.docx` file, the service creates HTML
   and PDF versions and runs an automated accessibility check. Summary reports
   are included in NocoDB and the LibAnswers ticket. If the check finds issues
   that can be reliably identified, the author is emailed a report and a link
   to revise the submission. A separate email requests a source `.docx` file if
   a one is missing. Other accepted source file types are not currently converted
   or checked automatically yet. During this stage, staff can enter an **Embago
   Period** in NocoDB of 6 months, 1 year, or 2 years. The Embargo release date is
   calculated after approval.
3. **Revise and review.** The author can use the Jotform edit link to update
   the submission. The service updates the existing record and ticket, keeps
   uploaded file versions, and returns an edited record to **1-Submission** for
   staff review. The ticket in LibAnswers updated for each updated submission.
   Staff review the updated metadata, files, and accessibility results before
   deciding whether to approve.
4. **Approve and notify.** Staff set the NocoDB **Stage** to **2-Approved**.
   When the service first observes approval, it sets a review date seven days
   later if one has not already been entered. It emails the author the current
   HTML and PDF files, conversion warnings, and a Jotform edit link to view the
   original or submit a correction. The original file is not attached. The
   author can review the conversions before the review date. The reply address
   is currently a non-working No-Reply address, so staff need a separate process
   for responses.
5. **Observe review and embargo dates.** Staff can extend the author review
   date in NocoDB before the document is published. For testing you can set the
   Author Review Release date in NocoDB to a past date. Once the review date is
   reached, the stage changes to **3-Embargoed** if an embargo is still in effect,
   or to **4-Published** if not. A time-limited embargo starts from the approval
   date. When the embargo date ends, the stage changes to **4-Published**. A permanent
   embargo does not end automatically. Changes happen at or after noon Eastern on
   the embargo or author release dates. After the review date and transition to
   **3-Embargoed** or **4-Published**, the service deletes the Jotform submission
   and closes the LibAnswers ticket.
6. **4-Published** doesn't currently do anything, but it will build the access and
   preservation packages according to a spec. A separate index service will index
   published records in Blacklight for discovery and display.

If an email or cleanup step fails, the service retries. Staff can extend the
review date when a delayed email leaves the
author too little time. See [Approval, author review, and embargoes](#approval-author-review-and-embargoes) and
[Automatic accessibility response](#automatic-accessibility-response) for details and exceptions.

## Use
1. Set the environment variables in an `.env` file. `.env.example` contains the
   supported names and safe placeholders.
2. Run `make build` to build all images, including the converter, without starting
   any services. Without Make, run `docker compose --profile build-only build`.
3. Run `docker compose up -d` to start the app and the conversion launcher.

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

By default, synchronization relationships are stored in `sync.sqlite3` inside
the storage directory. The Jotform ID is the stable key. A ticket or NocoDB
record ID is saved immediately after it is successfully created, allowing a
later failure to retry without duplicating completed work.

If the storage directory is on mounted you can keep the SQLite database on a
local filesystem instead. For example, add the following entries to the existing
`environment` and `volumes` sections of the `ir_submissions` service in
`docker-compose.yml`:

```yaml
    environment:
      STATE_DB_PATH: state/sync.sqlite3
    volumes:
      - "./state:/app/state"
```

Keep the existing entries in both sections. The relative database path resolves
to `/app/state/sync.sqlite3` inside the container; the mount persists it in the
project's `state` directory on the Docker host. Ensure that directory is on a
local filesystem and writable by the container. It is ignored by Git.

When moving an existing database, stop the polling service first, use SQLite's
backup facility to copy the database to the new location, and verify the copy
before restarting. Preserve and regularly back up this database: it contains
checkpoints and event history, not just synchronization relationships.

NocoDB submitter fields are mapped in `mapper.py`; staff-managed fields are
excluded from synchronization updates.

If NocoDB rejects a select option, the service logs the field and retries with
that NocoDB value blank. The original Jotform answer remains in the submission's
`metadata.yml` on disk. `Stage`, `Embargo Period`, and the automatic-response
status are exceptions: if NocoDB rejects them, synchronization fails and
retries rather than clearing them.

### Logging

View logs with `docker compose logs -f ir_submissions` or
`docker compose logs -f launcher`.

Set `LOG_LEVEL` in `.env` for both services. The default is `INFO`; accepted
values are `DEBUG`, `INFO`, `WARNING`, `ERROR`, and `CRITICAL` (case-insensitive).
For example:

```text
LOG_LEVEL=WARNING
```

Run `docker compose up -d --build` once to build images with this setting.
Apply subsequent changes by recreating the services with `docker compose up -d`.
Invalid levels stop the affected service at startup.

The launcher's `json-file` logs rotate at 10 MB per file with up to 3 files.
Adjust `max-size` and `max-file` under `launcher.logging.options` in
`docker-compose.yml`. The polling service has no explicit rotation settings and
uses the Docker daemon's logging defaults. To set its rotation independently,
add this under `ir_submissions` in `docker-compose.yml`:

```yaml
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

After changing Compose logging settings, recreate the affected container with
`docker compose up -d <service>`. Existing containers retain their prior
settings until recreated.

### Submission event history

`sync.sqlite3` also holds `submission_events`, an append-only log (inserts only;
triggers reject updates and deletes) of significant events per submission:
receipt/edits with file hashes, conversion and accessibility audits, NocoDB
sync and stage changes, ticket creation/closure, notifications, Jotform deletion,
and failures/recoveries. Events are written in the same transaction as the
related checkpoint where possible, deduplicated across retries, and kept after
source records are deleted. Each event has a `basis`: `observed` or `assumed`.
Email events mean the SMTP server accepted the message (`delivery_confirmed`
is false), not that it was delivered. Routine polling is not logged.

View a submission's chronological history with:

    python state_store.py history <submission_id> [--db path\to\sync.sqlite3]

### Approval, author review, and embargoes

The workflow in `workflow.py` uses the configured `NOCODB_TABLE_ID` and the
v3 API. Configure these NocoDB fields:

| Field | Type and values |
|---|---|
| Stage | Single select: `1-Submission`, `2-Approved`, `3-Embargoed`, `4-Published` |
| Status | Single select including `Inital submission`, `Updated Submission`, `Auto responded to submitter`, `Review complete`, etc. |
| Embargo Period | Single select: `6 months`, `1 year`, `2 years`, `permanent`; empty means no embargo |
| Author Review Release | Date |
| Embargo Release | Date |

New records start in `1-Submission`. A subsequent Jotform edit returns a record
to `1-Submission` for staff review. Staff approve it by setting `Stage` to
`2-Approved`. On the first poll that observes approval, the service records that
day in America/New_York as the initial approval date. It fills an empty author
review release with approval date plus seven days, and an empty embargo release
with approval date plus the selected calendar period. Month-end dates are
clamped to the last day of the destination month. No embargo or a permanent
embargo has no automatically calculated embargo release.

For records in `2-Approved`, `3-Embargoed`, or `4-Published`, polling sets
`Status` to `Review complete` and restores it if changed. A subsequent Jotform
edit returns the record to `1-Submission` with an appropriate submission status.

Existing dates are preserved, including staff extensions. Initialization is
checkpointed only once per NocoDB record, even if staff later return it to
`1-Submission` and reapprove it. If staff clear a required date after
initialization, the service logs an error instead of recreating it; staff must
restore the date. Invalid embargo options or dates also fail closed. Keep and
back up `sync.sqlite3` with the submission files: its checkpoints preserve the
initial approval date, initialization and notification progress across retries.
Polling processes sharing the database use a lock to avoid overlapping cycles.

At noon America/New_York on the author review release date, an `2-Approved`
record changes to `3-Embargoed` if its embargo is still active, otherwise to
`4-Published`. At noon on the embargo release date an `3-Embargoed` record changes
to `4-Published`. A permanent embargo never changes to `4-Published`
automatically, even if a release date is present. Polling may perform a change
after noon if the service was not running at noon. `4-Published` is a workflow
status; this service does not itself deposit or publish the document.

The NocoDB row and its attachments remain in the same table, and the local
package stays in the submission directory. Approval sends the submitter the
current NocoDB HTML and PDF files, current conversion warnings, and a Jotform
edit link to view the original or resubmit. The original is not attached but is
available though Jotform. After the review release date has passed and the stage
is `3-Embargoed` or `4-Published`, the service deletes the Jotform submission and
closes the LibAnswers ticket, verifying both operations. Manually advancing the
stage does not bypass the review date for Jotform cleanup. Missing attachments,
email failures, or failed cleanup are logged and retried, without intentionally
resending an unchanged accepted email. Changed email content is sent again. An
approval notification failure prevents the transition out of `2-Approved`, but
does not automatically extend the review date. Staff should extend it if a
delayed email warrants more time. SMTP acceptance does not guarantee delivery,
and a crash before the sent checkpoint can cause a duplicate email. A Jotform
edit detected before deletion requires staff review again. A submission whose
Jotform processing or accessibility notification recording failed is excluded
from workflow polling until that work succeeds, to avoid advancing an out-of-date
record.

If approval reports a missing synchronization state, ticket reference, or
timestamp, or a mismatched NocoDB record ID, check that the correct storage
directory and state database are mounted. Restore or reconcile the original
database and ticket relationship before retrying; the service will not guess
which ticket to close or delete a submission without a verified relationship.

The converted attachments are downloaded from NocoDB. Warnings are read from
the current local conversion. Redirects are allowed
only to the configured NocoDB origin and `https://process.archives.albany.edu`;
NocoDB credentials are sent only to its own origin. Downloads are checked for
HTTP errors and incomplete transfers. NocoDB, Jotform, email, and SQLite cannot
be updated atomically; edits after the final check or lost responses can require
manual reconciliation.

Before upgrading an existing deployment, reconcile any unfinished old
multi-table handoffs and consolidate existing records and packages manually.
The new workflow does not migrate old destination rows, packages, or handoff
checkpoints. Configure the fields above and back up the state database before
starting the new service.

## API Connections

The NocoDB client supports v2 and v3 and is selectable with
`NOCODB_API_VERSION`. Verify `NOCODB_BASE_ID`, `NOCODB_TABLE_ID`, and the
installed NocoDB API version against the target instance.

LibAnswers ticket creation uses `POST /api/1.1/ticket/create` (verified) with
form-encoded `quid`, `pname`, `pemail`, `pquestion`, and `pdetails`.

Edits update the stored ticket through `POST /api/1.1/ticket/{id}/update`;
they are not emailed to the queue and do not create a new reply. The ticket's
details contain the current submission and accessibility summary, followed by
timestamped edit history separated by horizontal rules. Changed field names
are recorded for new edits; older history may contain only timestamps.
Timestamps use Jotform's time without assuming a time zone.

The API replaces `pdetails`, so updates can overwrite staff edits to that text;
the service reconstructs its edit history from `sync.sqlite3`. It does not
reconstruct arbitrary ticket text or create separate LibAnswers replies.
Keep the synchronization database with the submission files. If an existing
submission has no stored ticket reference, processing stops rather than
creating another ticket; reconcile the ticket reference before retrying.
An uncertain initial ticket-creation response can still require manual
reconciliation to avoid duplicates.

### NocoDB attachments and accessibility reports

Each distinct uploaded file and its generated outputs are kept in a separate
`v1`, `v2`, etc. directory under the submission directory. Uploads are
identified by their Jotform URL and content hash, so changed content at the
same URL gets a new version. Retries reuse existing versions. Jotform's file
list is treated as newest first. Only its first upload and that upload's
outputs are synchronized to NocoDB, regardless of whether older uploads remain
in the form. If there are multiple upload controls, the first nonempty control
in form order supplies the current upload.

Existing flat-layout files referenced by `metadata.yml` are copied into version
directories when the submission is next processed; the flat files are retained.
Unchanged submissions are not migrated or resynchronized until a later edit.
Already-overwritten historical files cannot be recovered.

For each new or edited submission, current files are uploaded to NocoDB
(replacing earlier uploads) via the v3 per-field upload endpoint:

| NocoDB field | Content |
|---|---|
| Original File | Most recent file uploaded to Jotform (`.docx`, `.tex`, etc.) |
| Display HTML | Generated `.html`, sanitized with `nh3` to a static subset including SVG graphics (no scripts, forms, embeds, event handlers, or unsafe links) |
| Markdown | Generated `.md`, converted from the sanitized HTML with raw HTML disabled |
| PDF | DOCX converted to tagged PDF with PDF/UA export enabled |
| Accessibility report | `<name>-accessibility-report.docx` |
| Accessibility summary | `<name>_summary-report.html` contents (rich text) |

PDFs are exported directly from DOCX by LibreOffice. Tagged PDF and PDF/UA
export options are enabled. When a current output is unavailable, the
corresponding NocoDB attachment field is cleared instead of retaining an older
version. A missing DOCX accessibility report is noted in the Accessibility
summary rather than retaining an older summary.

Active SVG content and external image references are removed. Markdown is
generated from the sanitized HTML, retaining embedded raster images and SVG
graphics as data URLs. Image data is temporarily replaced with short
placeholders during the Pandoc Markdown conversion to reduce memory use.

Long input names use a shortened, deterministically identified stem for generated
files so that report suffixes fit filesystem and launcher limits. The original
upload name is unchanged.

The HTML is audited with `a11ytoolkit audit`; the result is saved as
`<name>.json` next to the files, and the docx and summary are built from it by
`accessibility_report_docx.py` and `accessibility_report_summary.py`.
Embedded image data URLs are replaced with a placeholder in audit results;
questions, selectors, findings, and other audit data are retained.
The HTML summary omits unmeasured criteria, `no_bypass`, `multi_h1`,
`heading_quality`, and example locations. It shows the issue, remediation,
count, and examples when provided by the audit. Table-header findings include
a link to instructions for fixing headers in Word. The displayed score is the
original toolkit score, which may still reflect omitted findings. The full DOCX
report retains them, but we should probably just omit the score.

The Jotform Title answer is saved as submitted and passed to Pandoc as the
HTML document title. Editing the title reconverts the uploaded DOCX files.
For HTML conversion, the submission's Language answer is mapped to a language
tag and passed to Pandoc. Missing or unrecognized values are not guessed;
unrecognized values are logged. Existing unchanged submissions are not
automatically reconverted or re-audited when these settings change.

New tickets include the author, email, document type, department, a NocoDB row
link, and a submitter edit link (`JOTFORM_EDIT_URL_BASE`, default
`https://albany.jotform.com/edit`).

### Automatic accessibility response

For new and edited submissions, the ticket includes the score and text of the
current upload's generated accessibility summary. If an audit reports a signal other than
`no_bypass`, `multi_h1`, or `heading_quality`, the service emails the
submitter's Email field.
The email includes the edit link and summaries and attaches all full
accessibility reports for the submission. The score does not determine whether
an email is sent. Automated checks are not a complete accessibility assessment.

If the current uploaded file does not have a `.docx`, `.tex`, `.typ`, or `.md`
extension (case-insensitive), a separate email asks the submitter to add one.
Generated files do not count. This message includes the edit link but no
accessibility report. These extensions satisfy the source-file requirement;
currently only `.docx` uploads are converted and audited automatically.

After the SMTP relay accepts the email, the service records the notification in
LibAnswers and sets NocoDB Status to `Auto responded to submitter`. Add that
exact option to the NocoDB Status field. Recording uses the LibAnswers ticket
details update API, which **replaces ticket details and can overwrite staff
edits**. Updates also replace ticket details with the latest summary and
locally recorded edit history.
SMTP acceptance is not proof of delivery.

Edit [`templates/accessibility_notification.html`](templates/accessibility_notification.html),
[`templates/missing_source_notification.html`](templates/missing_source_notification.html),
or [`templates/approval_notification.html`](templates/approval_notification.html)
to change the emails. Available placeholders include `$submitter_name`, `$submission_id`,
`$edit_url`, `$accessibility_summary`, and (for approval) `$conversion_warnings`.
Values are HTML-escaped in the HTML part, and
newlines in values become `<br>`. The missing-source and accessibility bodies must retain
`$edit_url`; the accessibility email must also retain `$accessibility_summary`, and
the approval email must retain both `$edit_url` and `$conversion_warnings`. Docker
Compose mounts the templates directory read-only into the container, so changes on the host
are used for subsequent emails.

Notification progress is saved per submission version. If recording the ticket
or status fails, the service retries without deliberately resending the email,
including when a newer edit arrives. SMTP cannot guarantee exactly-once
delivery: a crash or connection failure after relay acceptance but before the
local sent checkpoint can lead to a duplicate on retry. Missing or invalid DOCX reports produce
a warning in the logs, the LibAnswers ticket, and the NocoDB Accessibility
summary; they assume a manual review and do not by themselves trigger an
accessibility email. Accessibility responses use only valid generated reports.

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

Setup: `make build`, then `docker compose up -d`. To build only the converter image,
run `docker compose --profile build-only build converter`.

The launcher's work directory (`LAUNCHER_WORK_DIR`, default `/var/lib/ir-converter`) is mounted at the same
path inside and outside the launcher container. This is required: the Docker daemon resolves the bind-mount
sources of the conversion containers on the Docker host, so the path must exist there. On Docker Desktop it
lives inside the Docker VM. Compose sets `--memory` to `4g` and `--max-concurrent` to `1`; the launcher
defaults are `2g` and `2` when run without those options. Other launcher options include `--job-timeout` (2400s),
`--cpus` (1.5), `--pids` (256), `--tmp-mib`, `--work-mib`, `--max-output-*`, `--a11y-max-html` (largest HTML
the accessibility audit accepts; a11y-toolkit's own limit is 3 million characters, the default here is 100 million),
`--image`, `--uid/--gid`) can be set by extending the `command` of the `launcher` service.

Each job runs in a fresh container with `--network none`, a non-root user, read-only root filesystem, all
capabilities dropped, `no-new-privileges`, Docker's default seccomp profile, no secrets or application
state, a read-only input mount, a separate output mount, size-limited `noexec` tmpfs storage, and CPU, memory,
PID, file-size and time limits. The default total generated-output limit is 300 MiB,
with a 100 MiB limit per file. The container is killed and removed on completion or timeout; labelled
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
(`/jobs`) and `CONVERSION_WAIT_SECONDS` (2700). Only `.docx` is supported; the job `format` field is the
extension point for `.tex`.

Converter warnings are logged by the launcher and summarized by the app, even
when other outputs were created successfully. Pandoc stderr, including warnings
from successful conversions (except missing-translation warnings), and Pandoc, HTML sanitization, PDF conversion,
accessibility audit, or report-generation failures are also saved in `conversion-warnings.txt` in the upload's version
directory. They are appended to the NocoDB `Errors` field, retaining
existing notes and earlier diagnostics. Retries do not duplicate identical
entries. These diagnostics do not themselves trigger an author email right now.
Partial conversions are not automatically retried, use the launcher logs for
other converter warnings. The saved JSON and DOCX report omit embedded image
data while retaining audit findings and manual-review questions.

## Tests
Tests are in `test_main.py`, `test_workflow.py`, and `test_sandbox.py` and use `pytest`. Pandoc, a11ytoolkit, and network calls are mocked, and no environment variables are needed.

```
pip install -r requirements.txt
pytest
```

Email is sent through the SMTP relay in `SMTP_HOST`/`SMTP_PORT`.
