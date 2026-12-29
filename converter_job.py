"""Entry point of the conversion container (never run on the host).

Reads /job/input/{job.json,source}, writes results to /job/output and reports the
outcome in result.json. The container has no network, secrets or application state.
"""

import json
import logging
import os
import shutil
import sys
from pathlib import Path

from conversion import convert_docx
from docx_validation import DocxLimits, InvalidDocument, validate_docx

INPUT = Path(os.environ.get("JOB_INPUT_DIR", "/job/input"))
OUTPUT = Path(os.environ.get("JOB_OUTPUT_DIR", "/job/output"))
WORK = Path(os.environ.get("JOB_WORK_DIR", "/work"))
MAX_OUTPUT_BYTES = int(os.environ.get("IR_MAX_OUTPUT_BYTES", 300 * 1024 * 1024))
MAX_OUTPUT_FILES = int(os.environ.get("IR_MAX_OUTPUT_FILES", 50))
REJECTED, FAILED = 3, 1


def finish(status, message="", created=()):
    (OUTPUT / "result.json").write_text(
        json.dumps({"status": status, "message": message[:500], "created": list(created)}),
        encoding="utf-8",
    )


def run():
    os.umask(0o022)
    spec = json.loads((INPUT / "job.json").read_text(encoding="utf-8"))
    name = spec["name"]
    if Path(name).name != name or not name.lower().endswith(".docx"):
        raise InvalidDocument("Unsupported job")
    validate_docx(INPUT / "source", DocxLimits.from_env())
    WORK.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(INPUT / "source", WORK / name)
    created = convert_docx(
        WORK, name, {n.casefold() for n in spec.get("reserved_pdf_names", [])},
        spec.get("language"), spec.get("title"),
    )
    total = 0
    if len(created) > MAX_OUTPUT_FILES:
        raise RuntimeError("Too many output files")
    for created_name in created:
        path = WORK / created_name
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"Unexpected output {created_name!r}")
        total += path.stat().st_size
        if total > MAX_OUTPUT_BYTES:
            raise RuntimeError("Output exceeds the size limit")
    for created_name in created:
        shutil.copyfile(WORK / created_name, OUTPUT / created_name)
    finish("ok", created=created)
    return 0


def main():
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        return run()
    except InvalidDocument as exc:
        finish("rejected", str(exc))
        return REJECTED
    except Exception as exc:
        logging.exception("Conversion failed")
        finish("failed", f"{type(exc).__name__}: {exc}")
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
