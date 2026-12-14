"""Stream-based validation of untrusted DOCX files.

Nothing is extracted to disk. Every member is decompressed in bounded chunks and
the limits are enforced on the bytes actually produced, not on the sizes declared
in the ZIP headers.
"""

import os
import re
import zipfile
import zlib
from dataclasses import dataclass

MIB = 1024 * 1024
CHUNK = 64 * 1024
OLE_MAGIC = b"\xd0\xcf\x11\xe0"  # legacy .doc or an encrypted OOXML package
RELATIONSHIP = re.compile(r"<Relationship\b[^>]*>", re.IGNORECASE)
EXTERNAL = re.compile(r'TargetMode\s*=\s*["\']External["\']', re.IGNORECASE)
RELATIONSHIP_TYPE = re.compile(r'\bType\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
FORBIDDEN_PREFIXES = ("word/activex/", "word/embeddings/")
REQUIRED_MEMBERS = ("[Content_Types].xml", "word/document.xml")


class InvalidDocument(ValueError):
    """The file is malformed, unsupported, or exceeds a configured limit."""


@dataclass(frozen=True)
class DocxLimits:
    max_file_bytes: int = 50 * MIB
    max_uncompressed_bytes: int = 250 * MIB
    max_member_bytes: int = 100 * MIB
    max_members: int = 2000
    max_ratio: int = 100

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        defaults = cls()
        return cls(
            max_file_bytes=int(env.get("DOCX_MAX_FILE_BYTES", defaults.max_file_bytes)),
            max_uncompressed_bytes=int(env.get("DOCX_MAX_UNCOMPRESSED_BYTES", defaults.max_uncompressed_bytes)),
            max_member_bytes=int(env.get("DOCX_MAX_MEMBER_BYTES", defaults.max_member_bytes)),
            max_members=int(env.get("DOCX_MAX_MEMBERS", defaults.max_members)),
            max_ratio=int(env.get("DOCX_MAX_COMPRESSION_RATIO", defaults.max_ratio)),
        )


def _check_name(name, seen):
    if (not name or "\x00" in name or "\\" in name or name.startswith("/")
            or any(part in ("..",) for part in name.split("/"))
            or re.match(r"^[A-Za-z]:", name)):
        raise InvalidDocument(f"Unsafe archive member name: {name!r}")
    key = name.casefold()
    if key in seen:
        raise InvalidDocument(f"Duplicate archive member: {name!r}")
    seen.add(key)


def _check_relationships(name, text):
    for relationship in RELATIONSHIP.findall(text):
        if not EXTERNAL.search(relationship):
            continue
        match = RELATIONSHIP_TYPE.search(relationship)
        if not match or not match.group(1).endswith("/hyperlink"):
            raise InvalidDocument(f"External resource reference in {name}")


def validate_docx(path, limits=None):
    limits = limits or DocxLimits()
    try:
        size = os.stat(path).st_size
        with open(path, "rb") as file:
            magic = file.read(4)
    except OSError as exc:
        raise InvalidDocument(f"Cannot read file: {exc.strerror or exc}") from None
    if size == 0:
        raise InvalidDocument("File is empty")
    if size > limits.max_file_bytes:
        raise InvalidDocument("File exceeds the size limit")
    if magic == OLE_MAGIC:
        raise InvalidDocument("Encrypted or legacy Office files are not supported")
    if magic != b"PK\x03\x04":
        raise InvalidDocument("File is not a DOCX (ZIP) package")
    try:
        with zipfile.ZipFile(path) as archive:
            _inspect(archive, size, limits)
    except InvalidDocument:
        raise
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError,
            EOFError, OSError, UnicodeError, OverflowError) as exc:
        raise InvalidDocument(f"Malformed or unsupported DOCX: {type(exc).__name__}") from None


def _inspect(archive, file_size, limits):
    members = archive.infolist()
    if len(members) > limits.max_members:
        raise InvalidDocument("Too many archive members")
    names, seen, declared_total = set(), set(), 0
    for info in members:
        _check_name(info.filename, seen)
        names.add(info.filename)
        if info.flag_bits & 0x1:
            raise InvalidDocument("Encrypted archive members are not supported")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise InvalidDocument("Unsupported compression method")
        if info.file_size > limits.max_member_bytes:
            raise InvalidDocument("Archive member exceeds the size limit")
        declared_total += info.file_size
        if declared_total > limits.max_uncompressed_bytes:
            raise InvalidDocument("Declared uncompressed size exceeds the limit")
        lowered = info.filename.casefold()
        if lowered.endswith("vbaproject.bin") or lowered.startswith(FORBIDDEN_PREFIXES):
            raise InvalidDocument("Macros, ActiveX and embedded objects are not supported")
    for required in REQUIRED_MEMBERS:
        if required not in names:
            raise InvalidDocument(f"Missing required DOCX part: {required}")

    total = 0
    for info in members:
        if info.is_dir():
            continue
        text_part = info.filename == "[Content_Types].xml" or info.filename.endswith(".rels")
        collected = bytearray() if text_part else None
        produced = 0
        with archive.open(info) as member:
            while True:
                chunk = member.read(CHUNK)
                if not chunk:
                    break
                produced += len(chunk)
                total += len(chunk)
                if produced > limits.max_member_bytes:
                    raise InvalidDocument("Archive member exceeds the size limit")
                if total > limits.max_uncompressed_bytes:
                    raise InvalidDocument("Uncompressed size exceeds the limit")
                if produced > MIB and produced > limits.max_ratio * max(info.compress_size, 1):
                    raise InvalidDocument("Compression ratio exceeds the limit")
                if total > MIB and total > limits.max_ratio * file_size:
                    raise InvalidDocument("Compression ratio exceeds the limit")
                if collected is not None:
                    if produced > MIB:
                        raise InvalidDocument(f"{info.filename} is too large")
                    collected.extend(chunk)
        if collected is not None:
            text = collected.decode("utf-8", errors="replace")
            if info.filename == "[Content_Types].xml" and "macroenabled" in text.casefold():
                raise InvalidDocument("Macro-enabled documents are not supported")
            if info.filename.endswith(".rels"):
                _check_relationships(info.filename, text)
