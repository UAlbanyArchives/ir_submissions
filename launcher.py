"""Host-side launcher that runs each conversion job in its own locked-down container.

Run this on the Docker host (not inside a container) with access to the Docker CLI.
The application only writes job directories under <jobs-dir>/incoming and reads
<jobs-dir>/results; it never touches Docker. The image, command, mounts and every
security option are fixed here and cannot be influenced by job metadata.
"""

import argparse
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from docx_validation import DocxLimits, InvalidDocument, validate_docx
from logging_config import log_level

log = logging.getLogger("ir_launcher")

LABEL = "ir-submissions.converter=1"
JOB_ID = re.compile(r"^[0-9a-f]{32}$")
SAFE_NAME = re.compile(r"[^/\\\x00-\x1f\x7f]{1,255}")
LANGUAGE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")
FORMATS = {"docx": ".docx"}  # a future "tex" entry adds a validator and a worker command
MAX_SPEC_BYTES = 64 * 1024
MAX_RESERVED = 200
UNAVAILABLE_EXIT_CODES = {125, 126, 127}


class JobRejected(Exception):
    pass


def safe_name(value, suffix=None):
    if (not isinstance(value, str) or not SAFE_NAME.fullmatch(value) or value in (".", "..")
            or (suffix and not value.lower().endswith(suffix))):
        raise JobRejected("Unsafe file name")
    try:
        if len(value.encode("utf-8")) > 255:
            raise JobRejected("Unsafe file name")
    except UnicodeEncodeError:
        raise JobRejected("Unsafe file name") from None
    return value


def read_regular(path, limit):
    """Read a regular file without following symlinks."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise JobRejected("Job file is missing or is a link") from None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise JobRejected("Job file is not a regular file or is too large")
        data = file.read(limit + 1)
    if len(data) > limit:
        raise JobRejected("Job file is too large")
    return data


def copy_regular(source, destination, limit):
    """Copy a regular file, enforcing the size limit on the bytes actually read."""
    try:
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise JobRejected("Job input is missing or is a link") from None
    copied = 0
    with os.fdopen(fd, "rb") as src, open(destination, "xb") as dst:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise JobRejected("Job input is not a regular file")
        while chunk := src.read(1024 * 1024):
            copied += len(chunk)
            if copied > limit:
                raise JobRejected("Job input exceeds the size limit")
            dst.write(chunk)
    os.chmod(destination, 0o444)


def load_spec(job_dir, limits):
    """Validate a submitted job directory and return the fixed set of accepted fields."""
    info = os.lstat(job_dir)
    if not stat.S_ISDIR(info.st_mode):
        raise JobRejected("Job is not a directory")
    if sorted(os.listdir(job_dir)) != ["job.json", "source"]:
        raise JobRejected("Job must contain exactly job.json and source")
    try:
        raw = json.loads(read_regular(job_dir / "job.json", MAX_SPEC_BYTES))
    except ValueError:
        raise JobRejected("job.json is not valid JSON") from None
    if not isinstance(raw, dict) or raw.get("format") not in FORMATS:
        raise JobRejected("Unsupported job format")
    name = safe_name(raw.get("name"), FORMATS[raw["format"]])
    language = raw.get("language")
    if language is not None and (not isinstance(language, str) or not LANGUAGE.match(language)):
        raise JobRejected("Invalid language")
    title = raw.get("title")
    if title is not None and (not isinstance(title, str) or "\x00" in title):
        raise JobRejected("Invalid title")
    reserved = raw.get("reserved_pdf_names", [])
    if not isinstance(reserved, list) or len(reserved) > MAX_RESERVED:
        raise JobRejected("Invalid reserved names")
    reserved = [safe_name(item) for item in reserved]
    return {"format": raw["format"], "name": name, "language": language, "title": title,
            "reserved_pdf_names": reserved}


def docker_command(job_id, input_dir, output_dir, config):
    """The only place a container command line is built."""
    command = [
        "docker", "run", "--rm", "--pull", "never",
        "--name", f"ir-convert-{job_id}", "--label", LABEL,
        "--network", "none", "--ipc", "none",
        "--read-only", "--user", f"{config.uid}:{config.gid}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", str(config.pids), "--memory", config.memory,
        "--memory-swap", config.memory, "--cpus", str(config.cpus),
        "--ulimit", f"fsize={config.max_output_file_bytes}",
        "--ulimit", "nofile=1024:1024", "--ulimit", "core=0",
        "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={config.tmp_mib}m",
        "--tmpfs", f"/work:rw,noexec,nosuid,nodev,size={config.work_mib}m",
        "--mount", f"type=bind,source={input_dir},target=/job/input,readonly",
        "--mount", f"type=bind,source={output_dir},target=/job/output",
        "--env", "HOME=/tmp/home",
        "--env", f"DOCX_MAX_FILE_BYTES={config.limits.max_file_bytes}",
        "--env", f"DOCX_MAX_UNCOMPRESSED_BYTES={config.limits.max_uncompressed_bytes}",
        "--env", f"DOCX_MAX_MEMBER_BYTES={config.limits.max_member_bytes}",
        "--env", f"DOCX_MAX_MEMBERS={config.limits.max_members}",
        "--env", f"DOCX_MAX_COMPRESSION_RATIO={config.limits.max_ratio}",
        "--env", f"IR_MAX_OUTPUT_BYTES={config.max_output_bytes}",
        "--env", f"IR_MAX_OUTPUT_FILES={config.max_output_files}",
        "--env", f"A11Y_MAX_HTML_BYTES={config.a11y_max_html}",
        config.image,
    ]
    return command


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **kwargs)


def remove_container(job_id):
    try:
        docker("rm", "-f", f"ir-convert-{job_id}", timeout=60)
    except (OSError, subprocess.SubprocessError):
        log.warning("Could not remove container for job %s", job_id)


def run_container(job_id, input_dir, output_dir, config):
    """Returns (status, message). The container is always removed afterwards."""
    command = docker_command(job_id, input_dir, output_dir, config)
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=config.job_timeout,
        )
    except subprocess.TimeoutExpired:
        return "timeout", f"Conversion exceeded {config.job_timeout} seconds"
    except OSError as exc:
        return "unavailable", f"Docker could not be started: {exc.strerror or exc}"
    finally:
        remove_container(job_id)
    if completed.returncode == 0 and completed.stderr.strip():
        log.warning("Converter job %s reported:\n%s", job_id, completed.stderr.strip())
        return "ok", completed.stderr.strip()[:500]
    if completed.returncode in UNAVAILABLE_EXIT_CODES:
        return "unavailable", (completed.stderr or "Container failed to start").strip()[-300:]
    return ("ok" if completed.returncode == 0 else "failed",
            (completed.stderr or "").strip()[-300:])


def collect_outputs(output_dir, files_dir, config):
    """Copy only the validated regular files named by the worker's result.json."""
    try:
        result = json.loads(read_regular(output_dir / "result.json", 1024 * 1024))
    except (JobRejected, ValueError):
        return None
    if not isinstance(result, dict):
        return None
    created = result.get("created")
    if (result.get("status") not in {"ok", "rejected", "failed"} or not isinstance(created, list)
            or len(created) > config.max_output_files):
        return None
    files_dir.mkdir()
    total = 0
    for name in created:
        safe_name(name)
        copy_regular(output_dir / name, files_dir / name, config.max_output_file_bytes)
        total += (files_dir / name).stat().st_size
        if total > config.max_output_bytes:
            raise JobRejected("Output exceeds the size limit")
    return {"status": result["status"], "message": str(result.get("message") or "")[:500],
            "created": created}


def write_status(result_dir, status, message="", created=()):
    temporary = result_dir / ".status.tmp"
    temporary.write_text(
        json.dumps({"status": status, "message": message[:500], "created": list(created)}),
        encoding="utf-8",
    )
    os.replace(temporary, result_dir / "status.json")


def _force_remove(function, path, _exc):
    try:
        os.chmod(path, 0o700)
        function(path)
    except OSError:
        log.warning("Could not remove %s", path)


def process_job(job_id, config):
    job_dir = config.incoming / job_id
    work = config.work_dir / job_id
    result_dir = config.results / job_id
    try:
        result_dir.mkdir(mode=0o755)
        work.mkdir(parents=True, mode=0o700)
        input_dir, output_dir = work / "in", work / "out"
        input_dir.mkdir(mode=0o755)
        output_dir.mkdir(mode=0o700)
        if hasattr(os, "chown") and os.getuid() == 0:
            os.chown(output_dir, config.uid, config.gid)
        try:
            spec = load_spec(job_dir, config.limits)
            copy_regular(job_dir / "source", input_dir / "source", config.limits.max_file_bytes)
            validate_docx(input_dir / "source", config.limits)
        except (JobRejected, InvalidDocument) as exc:
            write_status(result_dir, "rejected", str(exc))
            return
        (input_dir / "job.json").write_text(json.dumps(spec), encoding="utf-8")
        status, message = run_container(job_id, input_dir, output_dir, config)
        if status in {"ok", "failed"}:
            try:
                collected = collect_outputs(output_dir, result_dir / "files", config)
            except JobRejected as exc:
                collected, status, message = None, "failed", str(exc)
            if collected is not None:
                # A non-zero container exit can never be reported as success.
                reported = collected["status"] if status == "ok" else "failed"
                write_status(result_dir, reported, collected["message"] or message,
                             collected["created"] if reported == "ok" else [])
                return
            if status == "ok":
                status, message = "failed", "Worker produced no result"
        write_status(result_dir, status, message)
    except Exception as exc:
        log.exception("Job %s failed", job_id)
        try:
            write_status(result_dir, "unavailable", f"{type(exc).__name__}: {exc}")
        except OSError:
            pass
    finally:
        shutil.rmtree(work, onerror=_force_remove)


def remove_old(directory, max_age, skip=()):
    now = time.time()
    for entry in directory.iterdir():
        if entry.name in skip:
            continue
        try:
            if now - entry.lstat().st_mtime > max_age:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
        except OSError:
            continue


def remove_abandoned_containers():
    try:
        listed = docker("ps", "-aq", "--filter", f"label={LABEL}", timeout=60)
    except (OSError, subprocess.SubprocessError):
        log.warning("Could not list abandoned containers")
        return
    for container in listed.stdout.split():
        docker("rm", "-f", container, timeout=60)
        log.info("Removed abandoned container %s", container)


class Launcher:
    def __init__(self, config):
        self.config = config
        self.active = set()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        for directory in (config.incoming, config.results, config.work_dir):
            directory.mkdir(parents=True, exist_ok=True)
        config.work_dir.chmod(0o700)

    def startup_cleanup(self):
        remove_abandoned_containers()
        for leftover in self.config.work_dir.iterdir():
            shutil.rmtree(leftover, ignore_errors=True)

    def finished(self, job_id):
        with self.lock:
            self.active.discard(job_id)

    def pending(self):
        found = []
        for entry in self.config.incoming.iterdir():
            if JOB_ID.match(entry.name) and not (self.config.results / entry.name).exists():
                with self.lock:
                    if entry.name not in self.active:
                        found.append((entry.lstat().st_mtime, entry.name))
        return [job_id for _, job_id in sorted(found)]

    def heartbeat(self):
        """Lets the app see that a launcher is running; the app never waits on a dead queue."""
        try:
            (self.config.jobs_dir / "launcher.heartbeat").write_text(str(time.time()))
        except OSError:
            log.warning("Could not write launcher heartbeat")

    def run(self):
        last_prune = 0
        self.startup_cleanup()
        with ThreadPoolExecutor(max_workers=self.config.max_concurrent) as pool:
            while not self.stop.is_set():
                if time.time() - last_prune > 300:
                    with self.lock:
                        active = set(self.active)
                    remove_old(self.config.results, self.config.retention, active)
                    remove_old(self.config.incoming, self.config.retention, active)
                    last_prune = time.time()
                for job_id in self.pending():
                    with self.lock:
                        if len(self.active) >= self.config.max_concurrent:
                            break
                        self.active.add(job_id)
                    future = pool.submit(process_job, job_id, self.config)
                    future.add_done_callback(lambda _f, j=job_id: self.finished(j))
                self.heartbeat()
                self.stop.wait(self.config.poll_interval)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs-dir", required=True, type=Path,
                        help="Directory shared with the application container (mounted at /jobs)")
    parser.add_argument("--work-dir", type=Path, default=Path("/var/lib/ir-converter"),
                        help="Private scratch directory, not visible to the application")
    parser.add_argument("--image", default="ir-submissions-converter:latest")
    parser.add_argument("--max-concurrent", type=int, default=2)
    parser.add_argument("--job-timeout", type=int, default=2400, help="Seconds per container")
    parser.add_argument("--memory", default="2g")
    parser.add_argument("--cpus", type=float, default=1.5)
    parser.add_argument("--pids", type=int, default=256)
    parser.add_argument("--tmp-mib", type=int, default=128)
    parser.add_argument("--work-mib", type=int, default=768)
    parser.add_argument("--max-output-bytes", type=int, default=300 * 1024 * 1024)
    parser.add_argument("--max-output-file-bytes", type=int, default=100 * 1024 * 1024)
    parser.add_argument("--max-output-files", type=int, default=50)
    parser.add_argument("--a11y-max-html", type=int, default=100_000_000,
                        help="Largest HTML file (characters) the accessibility audit accepts")
    parser.add_argument("--retention", type=int, default=3600,
                        help="Seconds before unclaimed jobs and old results are removed")
    parser.add_argument("--poll-interval", type=float, default=1.0)
    parser.add_argument("--uid", type=int, help="Container user (default: this user, or 10001 as root)")
    parser.add_argument("--gid", type=int)
    args = parser.parse_args(argv)
    root = hasattr(os, "getuid") and os.getuid() == 0
    args.uid = args.uid if args.uid is not None else (10001 if root or not hasattr(os, "getuid") else os.getuid())
    args.gid = args.gid if args.gid is not None else (10001 if root or not hasattr(os, "getgid") else os.getgid())
    args.limits = DocxLimits.from_env()
    args.jobs_dir = args.jobs_dir.resolve()
    args.work_dir = args.work_dir.resolve()
    args.incoming = args.jobs_dir / "incoming"
    args.results = args.jobs_dir / "results"
    return args


def main(argv=None):
    logging.basicConfig(level=log_level(), format="%(asctime)s %(levelname)s %(message)s")
    launcher = Launcher(parse_args(argv))
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: launcher.stop.set())
    launcher.run()


if __name__ == "__main__":
    main()
