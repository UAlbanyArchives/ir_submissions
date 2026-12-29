"""Submit conversion jobs to the host launcher through a shared directory.

The application never talks to Docker: it writes a job under <jobs>/incoming and
reads the outcome from <jobs>/results.
"""

import json
import logging
import os
import shutil
import stat
import time
import uuid
from pathlib import Path

log = logging.getLogger("ir_submissions")

MAX_OUTPUT_FILE_BYTES = 100 * 1024 * 1024


class ConversionUnavailable(RuntimeError):
    """The launcher did not run the job; the submission should be retried."""


def _safe_regular(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)


HEARTBEAT_MAX_AGE = 60


def _launcher_alive(jobs_dir):
    try:
        return time.time() - (jobs_dir / "launcher.heartbeat").stat().st_mtime < HEARTBEAT_MAX_AGE
    except OSError:
        return False


def run_conversion(folder, name, reserved_pdf_names=(), language=None, title=None, *,
                   jobs_dir, wait_seconds=2700, poll_interval=0.5):
    """Convert folder/name in a sandbox and return the created filenames.

    Document-level failures (rejected, failed, timed out) are logged and saved as
    conversion warnings. Infrastructure failures raise ConversionUnavailable so
    the normal poll retry handles them.
    """
    jobs_dir = Path(jobs_dir)
    source = Path(folder) / name
    if not _safe_regular(source):
        log.warning("Conversion source is not a regular file, skipping: %s", name)
        return []
    job_id = uuid.uuid4().hex
    if not _launcher_alive(jobs_dir):
        raise ConversionUnavailable(
            f"Conversion launcher is not running (no recent heartbeat in {jobs_dir}); "
            "start launcher.py on the Docker host"
        )
    incoming, results = jobs_dir / "incoming", jobs_dir / "results"
    temporary, job_dir, result_dir = incoming / f".tmp-{job_id}", incoming / job_id, results / job_id
    try:
        temporary.mkdir(parents=True, mode=0o755)
        shutil.copyfile(source, temporary / "source")
        (temporary / "job.json").write_text(json.dumps({
            "format": "docx", "name": name, "language": language, "title": title,
            "reserved_pdf_names": sorted(reserved_pdf_names),
        }), encoding="utf-8")
        os.rename(temporary, job_dir)
        status = _wait_for_status(result_dir, wait_seconds, poll_interval)
        if status is None:
            raise ConversionUnavailable(
                f"Conversion launcher did not finish job {job_id} within {wait_seconds} seconds"
            )
        if status["status"] == "unavailable":
            raise ConversionUnavailable(status.get("message") or "Conversion is unavailable")
        if status["status"] != "ok":
            message = f"Conversion {status['status']} for {name}: {status.get('message') or 'No details provided'}"
            log.warning("%s", message)
            warning_name = "conversion-warnings.txt"
            (Path(folder) / warning_name).write_text(message + "\n", encoding="utf-8")
            return [warning_name]
        if status.get("message"):
            log.warning("Conversion warning for %s: %s", name, status["message"])
        return _install_outputs(result_dir / "files", status["created"], Path(folder))
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
        shutil.rmtree(job_dir, ignore_errors=True)
        shutil.rmtree(result_dir, ignore_errors=True)


def _wait_for_status(result_dir, wait_seconds, poll_interval):
    deadline = time.monotonic() + wait_seconds
    path = result_dir / "status.json"
    while True:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("status"), str):
                if not isinstance(data.get("created", []), list):
                    raise ConversionUnavailable("Launcher returned an invalid status")
                data.setdefault("created", [])
                return data
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


def _install_outputs(files_dir, created, folder):
    """Copy launcher-validated outputs into the submission folder, re-checking each."""
    staged = []
    for output in created:
        if (not isinstance(output, str) or Path(output).name != output or output in (".", "..")
                or not _safe_regular(files_dir / output)
                or (files_dir / output).stat().st_size > MAX_OUTPUT_FILE_BYTES):
            raise ConversionUnavailable(f"Launcher returned an unsafe output: {output!r}")
        staged.append(output)
    for output in staged:
        temporary = folder / f".{uuid.uuid4().hex}.partial"
        shutil.copyfile(files_dir / output, temporary)
        os.replace(temporary, folder / output)
    return staged
