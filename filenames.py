"""Names shared by the conversion worker and submission application."""

import hashlib
from pathlib import Path


def generated_stem(name):
    """Keep generated names within a 200-byte filename budget."""
    stem = Path(name).stem
    encoded = stem.encode("utf-8")
    limit = 200 - len("-accessibility-report.docx")
    if len(encoded) <= limit:
        return stem
    digest = hashlib.sha256(encoded).hexdigest()[:12]
    prefix = encoded[:limit - len(digest) - 1].decode("utf-8", errors="ignore")
    return f"{prefix}-{digest}"
