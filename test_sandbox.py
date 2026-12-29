import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import converter_job
import launcher
import logging_config
import sandbox_client
from docx_validation import DocxLimits, InvalidDocument, validate_docx

CONTENT_TYPES = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>'


@pytest.mark.parametrize(("value", "expected"), [
    (None, "INFO"), ("debug", "DEBUG"), (" warning ", "WARNING"), ("ERROR", "ERROR"),
])
def test_log_level_environment(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("LOG_LEVEL", raising=False)
    else:
        monkeypatch.setenv("LOG_LEVEL", value)
    assert logging_config.log_level() == expected


def test_invalid_log_level_fails(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "verbose")
    with pytest.raises(ValueError, match="Invalid LOG_LEVEL"):
        logging_config.log_level()


def test_launcher_uses_configured_log_level(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "warning")

    def check_configuration(**kwargs):
        assert kwargs["level"] == "WARNING"
        raise SystemExit

    monkeypatch.setattr(launcher.logging, "basicConfig", check_configuration)
    with pytest.raises(SystemExit):
        launcher.main([])


def make_docx(path, extra=None, skip=(), compression=zipfile.ZIP_DEFLATED):
    parts = {"[Content_Types].xml": CONTENT_TYPES, "word/document.xml": "<w:document/>"}
    parts.update(extra or {})
    with zipfile.ZipFile(path, "w", compression) as archive:
        for name, data in parts.items():
            if name not in skip:
                archive.writestr(name, data)
    return path


def test_valid_docx_passes(tmp_path):
    validate_docx(make_docx(tmp_path / "a.docx"), DocxLimits())


@pytest.mark.parametrize("content", [b"", b"not a zip at all", b"\xd0\xcf\x11\xe0" + b"0" * 100, b"PK\x03\x04garbage"])
def test_malformed_files_rejected(tmp_path, content):
    path = tmp_path / "a.docx"
    path.write_bytes(content)
    with pytest.raises(InvalidDocument):
        validate_docx(path, DocxLimits())


@pytest.mark.parametrize("kwargs", [
    {"skip": ("word/document.xml",)},
    {"extra": {"word/vbaProject.bin": "x"}},
    {"extra": {"word/embeddings/o.bin": "x"}},
    {"extra": {"../evil.txt": "x"}},
    {"extra": {"word/_rels/document.xml.rels":
               '<Relationships><Relationship Type="http://x/oleObject" Target="file:///etc/passwd" TargetMode="External"/></Relationships>'}},
])
def test_unsafe_structure_rejected(tmp_path, kwargs):
    with pytest.raises(InvalidDocument):
        validate_docx(make_docx(tmp_path / "a.docx", **kwargs), DocxLimits())


def test_size_limits_enforced(tmp_path):
    bomb = make_docx(tmp_path / "bomb.docx", extra={"word/big.xml": "0" * 5_000_000})
    with pytest.raises(InvalidDocument):  # ratio
        validate_docx(bomb, DocxLimits())
    with pytest.raises(InvalidDocument):  # member size
        validate_docx(bomb, DocxLimits(max_member_bytes=1000, max_ratio=10**9))
    with pytest.raises(InvalidDocument):  # total size
        validate_docx(bomb, DocxLimits(max_uncompressed_bytes=1000, max_ratio=10**9))
    with pytest.raises(InvalidDocument):  # file size
        validate_docx(bomb, DocxLimits(max_file_bytes=100))
    many = make_docx(tmp_path / "many.docx", extra={f"w/{i}.xml": "x" for i in range(20)})
    with pytest.raises(InvalidDocument):
        validate_docx(many, DocxLimits(max_members=10))


def test_limits_use_real_bytes_not_declared_sizes(tmp_path):
    path = make_docx(tmp_path / "lie.docx", extra={"word/big.xml": "0" * 100_000})
    data = bytearray(path.read_bytes())
    # Forge the declared uncompressed size to 10 in both ZIP headers.
    for signature, offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        position = data.find(b"word/big.xml") and 0
        while True:
            position = data.find(signature, position)
            if position < 0:
                break
            name_at = position + (30 if signature == b"PK\x03\x04" else 46)
            if data[name_at:name_at + 12] == b"word/big.xml":
                data[position + offset:position + offset + 4] = (10).to_bytes(4, "little")
            position += 4
    path.write_bytes(bytes(data))
    with pytest.raises(InvalidDocument):
        validate_docx(path, DocxLimits(max_member_bytes=50_000, max_ratio=10**9))


# ---- launcher ----

def test_launcher_large_html_limit_default_and_override(tmp_path):
    args = ["--jobs-dir", str(tmp_path / "jobs"), "--work-dir", str(tmp_path / "work")]
    assert launcher.parse_args(args).a11y_max_html >= 60_000_000
    assert launcher.parse_args(args).max_output_bytes >= 250_000_000
    assert launcher.parse_args(args + ["--a11y-max-html", "5000000"]).a11y_max_html == 5_000_000


def config(tmp_path, **overrides):
    args = launcher.parse_args(["--jobs-dir", str(tmp_path / "jobs"), "--work-dir", str(tmp_path / "work")])
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def submit(cfg, job_id="a" * 32, spec=None, docx=True):
    cfg.results.mkdir(parents=True, exist_ok=True)
    job = cfg.incoming / job_id
    job.mkdir(parents=True)
    if docx:
        make_docx(job / "source")
    else:
        (job / "source").write_bytes(b"junk")
    (job / "job.json").write_text(json.dumps(spec or {
        "format": "docx", "name": "paper.docx", "language": "en", "reserved_pdf_names": ["paper.pdf"]}))
    return job_id


def test_docker_command_is_fixed_and_restricted(tmp_path):
    cfg = config(tmp_path)
    cmd = launcher.docker_command("a" * 32, "/in", "/out", cfg)
    joined = " ".join(cmd)
    for flag in ["--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--pids-limit", "--memory", "--cpus", "--rm", "--ipc none",
                 "source=/in,target=/job/input,readonly", "source=/out,target=/job/output"]:
        assert flag in joined
    assert "seccomp" not in joined and "privileged" not in joined and "docker.sock" not in joined
    assert cmd[-1] == cfg.image
    assert "--user" in cmd and cmd[cmd.index("--user") + 1] != "0:0"


def test_metadata_cannot_influence_command(tmp_path):
    cfg = config(tmp_path)
    submit(cfg, spec={"format": "docx", "name": "p.docx", "image": "evil", "command": "sh",
                      "mounts": ["/:/host"], "privileged": True})
    spec = launcher.load_spec(cfg.incoming / ("a" * 32), cfg.limits)
    assert set(spec) == {"format", "name", "language", "title", "reserved_pdf_names"}
    assert "evil" not in " ".join(launcher.docker_command("a" * 32, "/i", "/o", cfg))


def test_safe_filename_limit_is_in_utf8_bytes():
    assert launcher.safe_name("a" * 250 + ".docx", ".docx")
    assert launcher.safe_name("é" * 125 + ".docx", ".docx")
    with pytest.raises(launcher.JobRejected, match="Unsafe file name"):
        launcher.safe_name("é" * 126 + ".docx", ".docx")
    with pytest.raises(launcher.JobRejected, match="Unsafe file name"):
        launcher.safe_name("\ud800.docx", ".docx")


@pytest.mark.parametrize("spec", [
    {"format": "docx", "name": "../x.docx"},
    {"format": "docx", "name": "x.txt"},
    {"format": "exe", "name": "x.docx"},
    {"format": "docx", "name": "x.docx", "language": "en; rm"},
    {"format": "docx", "name": "x.docx", "title": ["not text"]},
    {"format": "docx", "name": "x.docx", "title": "nul\x00character"},
    {"format": "docx", "name": "x.docx", "reserved_pdf_names": ["a/b.pdf"]},
])
def test_invalid_specs_rejected(tmp_path, spec):
    cfg = config(tmp_path)
    submit(cfg, spec=spec)
    with pytest.raises(launcher.JobRejected):
        launcher.load_spec(cfg.incoming / ("a" * 32), cfg.limits)


def test_extra_files_in_job_rejected(tmp_path):
    cfg = config(tmp_path)
    job = cfg.incoming / submit(cfg)
    (job / "extra").write_text("x")
    with pytest.raises(launcher.JobRejected):
        launcher.load_spec(job, cfg.limits)


@pytest.mark.skipif(not hasattr(Path, "symlink_to") or launcher.os.name == "nt", reason="symlinks")
def test_symlinked_source_rejected(tmp_path):
    cfg = config(tmp_path)
    job = cfg.incoming / submit(cfg)
    (job / "source").unlink()
    (tmp_path / "secret").write_bytes(b"x")
    (job / "source").symlink_to(tmp_path / "secret")
    with pytest.raises(launcher.JobRejected):
        launcher.copy_regular(job / "source", tmp_path / "copy", 1000)


def fake_container(monkeypatch, outputs=None, code=0, error=None, calls=None, stderr="boom"):
    def run(command, **kwargs):
        if calls is not None:
            calls.append(command)
        if command[:2] == ["docker", "run"]:
            if error:
                raise error
            out = Path(next(a for a in command if "target=/job/output" in a).split("source=")[1].split(",")[0])
            for name, data in (outputs or {}).items():
                (out / name).write_bytes(data)
            (out / "result.json").write_text(json.dumps(
                {"status": "ok", "message": "", "created": list(outputs or {})}))
        return subprocess.CompletedProcess(command, code, "", stderr)
    monkeypatch.setattr(launcher.subprocess, "run", run)


def result(cfg, job_id="a" * 32):
    return json.loads((cfg.results / job_id / "status.json").read_text())


def test_successful_job_collects_outputs_and_cleans_up(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job_id = submit(cfg)
    calls = []
    fake_container(monkeypatch, {"paper.html": b"<html/>"}, calls=calls)
    launcher.process_job(job_id, cfg)
    assert result(cfg)["status"] == "ok"
    assert (cfg.results / job_id / "files" / "paper.html").read_bytes() == b"<html/>"
    assert not (cfg.work_dir / job_id).exists()
    assert any(c[:3] == ["docker", "rm", "-f"] for c in calls)


def test_successful_job_logs_converter_warnings(tmp_path, monkeypatch, caplog):
    cfg = config(tmp_path)
    job_id = submit(cfg)
    warning = "LibreOffice PDF conversion failed for paper.docx: timed out"
    fake_container(monkeypatch, {"paper.html": b"<html/>"}, stderr=warning)
    launcher.process_job(job_id, cfg)
    assert result(cfg)["status"] == "ok"
    assert result(cfg)["message"] == warning
    assert job_id in caplog.text
    assert warning in caplog.text


def test_conversion_diagnostics_survive_launcher_and_installation(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job_id = submit(cfg)
    warning = b'[WARNING] Could not convert TeX math\n  unexpected "\\""'
    fake_container(monkeypatch, {"conversion-warnings.txt": warning}, stderr="")
    launcher.process_job(job_id, cfg)

    folder = tmp_path / "submission"
    folder.mkdir()
    created = result(cfg)["created"]
    assert sandbox_client._install_outputs(cfg.results / job_id / "files", created, folder) == created
    assert (folder / "conversion-warnings.txt").read_bytes() == warning


def test_converter_logs_warnings_but_not_routine_info():
    script = (
        "import logging, converter_job\n"
        "def run():\n"
        "    log = logging.getLogger('ir_submissions')\n"
        "    log.info('routine information')\n"
        "    log.warning('PDF conversion failed')\n"
        "    return 0\n"
        "converter_job.run = run\n"
        "raise SystemExit(converter_job.main())\n"
    )
    completed = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert "PDF conversion failed" in completed.stderr
    assert "routine information" not in completed.stderr


def test_invalid_docx_never_starts_container(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job_id = submit(cfg, docx=False)
    calls = []
    fake_container(monkeypatch, calls=calls)
    launcher.process_job(job_id, cfg)
    assert result(cfg)["status"] == "rejected"
    assert calls == []


def test_timeout_removes_container(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job_id = submit(cfg)
    calls = []
    fake_container(monkeypatch, error=subprocess.TimeoutExpired("docker", 1), calls=calls)
    launcher.process_job(job_id, cfg)
    assert result(cfg)["status"] == "timeout"
    assert any(c[:3] == ["docker", "rm", "-f"] for c in calls)
    assert not (cfg.work_dir / job_id).exists()


def test_failed_container_is_never_ok(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job_id = submit(cfg)
    fake_container(monkeypatch, {"paper.html": b"x"}, code=1)
    launcher.process_job(job_id, cfg)
    status = result(cfg)
    assert status["status"] == "failed" and status["created"] == []


def test_docker_unavailable(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    job_id = submit(cfg)
    fake_container(monkeypatch, code=125)
    launcher.process_job(job_id, cfg)
    assert result(cfg)["status"] == "unavailable"


def test_unsafe_or_oversized_output_rejected(tmp_path, monkeypatch):
    cfg = config(tmp_path, max_output_file_bytes=10)
    job_id = submit(cfg)
    fake_container(monkeypatch, {"paper.html": b"x" * 100})
    launcher.process_job(job_id, cfg)
    assert result(cfg)["status"] == "failed"
    out = tmp_path / "out"
    out.mkdir()
    (out / "result.json").write_text(json.dumps({"status": "ok", "created": ["../x"]}))
    with pytest.raises(launcher.JobRejected):
        launcher.collect_outputs(out, tmp_path / "files", config(tmp_path))


def test_pending_skips_active_and_finished_jobs(tmp_path):
    cfg = config(tmp_path)
    one, two, three = (submit(cfg, c * 32) for c in "abc")
    (cfg.results / two).mkdir(parents=True)
    runner = launcher.Launcher(cfg)
    runner.active.add(three)
    assert runner.pending() == [one]


def test_startup_cleanup_and_pruning(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    runner = launcher.Launcher(cfg)
    (cfg.work_dir / "stale").mkdir()
    calls = []
    fake_container(monkeypatch, calls=calls)
    runner.startup_cleanup()
    assert not (cfg.work_dir / "stale").exists()
    assert any(c[:2] == ["docker", "ps"] for c in calls)
    old = cfg.results / ("d" * 32)
    old.mkdir()
    launcher.os.utime(old, (1, 1))
    launcher.remove_old(cfg.results, 60)
    assert not old.exists()


# ---- sandbox client ----

def fake_launcher(jobs, status, files=None):
    """Simulate the launcher by writing a result as soon as the job appears."""
    def wait(result_dir, *_):
        (result_dir / "files").mkdir(parents=True)
        for name, data in (files or {}).items():
            (result_dir / "files" / name).write_bytes(data)
        return status
    return wait


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "sub"
    path.mkdir()
    make_docx(path / "paper.docx")
    return path


def test_client_installs_outputs_and_cleans_up(tmp_path, folder, monkeypatch):
    jobs = tmp_path / "jobs"
    seen = {}

    def wait(result_dir, *_):
        job = jobs / "incoming" / result_dir.name
        seen["spec"] = launcher.load_spec(job, DocxLimits())
        (result_dir / "files").mkdir(parents=True)
        (result_dir / "files" / "paper.html").write_text("<p>hi</p>")
        return {"status": "ok", "created": ["paper.html"]}
    monkeypatch.setattr(sandbox_client, "_wait_for_status", wait)
    created = sandbox_client.run_conversion(folder, "paper.docx", {"paper.pdf"}, "en", "A & B", jobs_dir=jobs)
    assert created == ["paper.html"]
    assert (folder / "paper.html").read_text() == "<p>hi</p>"
    assert seen["spec"]["reserved_pdf_names"] == ["paper.pdf"]
    assert seen["spec"]["title"] == "A & B"
    assert list((jobs / "incoming").iterdir()) == [] and list((jobs / "results").iterdir()) == []
    assert (folder / "paper.docx").exists()


def test_converter_job_passes_title_to_conversion(tmp_path, monkeypatch):
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    output_dir.mkdir()
    make_docx(input_dir / "source")
    (input_dir / "job.json").write_text(json.dumps({
        "name": "paper.docx", "language": "en", "title": "A & B",
        "reserved_pdf_names": ["paper.pdf"],
    }), encoding="utf-8")
    work = tmp_path / "work"
    monkeypatch.setattr(converter_job, "INPUT", input_dir)
    monkeypatch.setattr(converter_job, "OUTPUT", output_dir)
    monkeypatch.setattr(converter_job, "WORK", work)
    calls = []
    monkeypatch.setattr(converter_job, "convert_docx", lambda *args: calls.append(args) or [])
    assert converter_job.run() == 0
    assert calls == [(work, "paper.docx", {"paper.pdf"}, "en", "A & B")]


def test_client_logs_warnings_from_successful_conversion(tmp_path, folder, monkeypatch, caplog):
    status = {"status": "ok", "message": "LibreOffice PDF conversion failed", "created": ["paper.html"]}
    monkeypatch.setattr(sandbox_client, "_wait_for_status",
                        fake_launcher(tmp_path, status, {"paper.html": b"<html/>"}))
    assert sandbox_client.run_conversion(folder, "paper.docx", jobs_dir=tmp_path / "jobs") == ["paper.html"]
    assert "paper.docx" in caplog.text
    assert "LibreOffice PDF conversion failed" in caplog.text


@pytest.mark.parametrize("status", ["rejected", "failed", "timeout"])
def test_client_document_failures_save_diagnostics(tmp_path, folder, monkeypatch, status):
    monkeypatch.setattr(sandbox_client, "_wait_for_status", fake_launcher(
        tmp_path, {"status": status, "message": "reason", "created": []}
    ))
    assert sandbox_client.run_conversion(folder, "paper.docx", jobs_dir=tmp_path / "jobs") == ["conversion-warnings.txt"]
    assert f"Conversion {status} for paper.docx: reason" in (folder / "conversion-warnings.txt").read_text(encoding="utf-8")


def test_client_unavailable_and_wait_timeout_raise(tmp_path, folder, monkeypatch):
    monkeypatch.setattr(sandbox_client, "_wait_for_status", fake_launcher(tmp_path, {"status": "unavailable", "created": []}))
    with pytest.raises(sandbox_client.ConversionUnavailable):
        sandbox_client.run_conversion(folder, "paper.docx", jobs_dir=tmp_path / "jobs")
    monkeypatch.undo()
    monkeypatch.setattr(sandbox_client, "_launcher_alive", lambda jobs_dir: True)
    with pytest.raises(sandbox_client.ConversionUnavailable):
        sandbox_client.run_conversion(folder, "paper.docx", jobs_dir=tmp_path / "jobs2",
                                      wait_seconds=0, poll_interval=0.01)
    assert list((tmp_path / "jobs2" / "incoming").iterdir()) == []


def test_client_rejects_unsafe_output_names(tmp_path, folder, monkeypatch):
    monkeypatch.setattr(sandbox_client, "_wait_for_status",
                        fake_launcher(tmp_path, {"status": "ok", "created": ["../evil"]}))
    with pytest.raises(sandbox_client.ConversionUnavailable):
        sandbox_client.run_conversion(folder, "paper.docx", jobs_dir=tmp_path / "jobs")
    assert not (folder.parent / "evil").exists()


@pytest.fixture(autouse=True)
def launcher_running(monkeypatch):
    monkeypatch.setattr(sandbox_client, "_launcher_alive", lambda jobs_dir: True)


def test_client_fails_fast_without_launcher_heartbeat(tmp_path, folder, monkeypatch):
    monkeypatch.undo()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    with pytest.raises(sandbox_client.ConversionUnavailable, match="not running"):
        sandbox_client.run_conversion(folder, "paper.docx", jobs_dir=jobs, wait_seconds=60)
    (jobs / "launcher.heartbeat").write_text("1")
    assert sandbox_client._launcher_alive(jobs)


def test_client_requires_regular_source(tmp_path, folder):
    assert sandbox_client.run_conversion(folder, "missing.docx", jobs_dir=tmp_path / "jobs") == []
