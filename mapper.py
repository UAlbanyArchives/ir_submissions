from typing import Any, Dict, List


# Jotform field names used by the submitted forms. Keys do not collide because
# Jotform names are unique and labels are not.
JOTFORM_TO_NOCODB = {
    "title": "Title",
    "email": "Email",
    "documentType": "Document Type",
    "collegeschooldepartment": "College/School/Department",
    "program": "Program",
    "abstract": "Abstract",
    "orcid": "ORCID",
    "dateOfAward": "Date of Award",
    "language": "Language",
    "embargoPeriod": "Embargo Period",
    "degreeName": "Degree Name",
    "advisors": "Advisor",
    "committeeMembers": "Committee",
    "keywords": "Keywords",
    "license": "License",
}

STAFF_MANAGED_FIELDS = {
    "Stage",
    "Author Review Release",
    "Embargo Release",
    "Accessibility summary",
    "Accessibility report",
    "Errors",
    "ProQuest Agreement",
    "Year in Review Publication Permission",
}

ACCESSIBILITY_ATTESTATION_FIELDS = {
    "All images and figures have meaningful ALT text",
    "Links are contextual and do not start with \"https:\" (except in bibliography)",
    "Headings were added for structure, not styling",
    "Lists are properly formatted",
    "Tables are only used for data, not layout",
}


def normalize_submitter(metadata: Dict[str, Any]) -> Dict[str, str]:
    submitter = metadata.get("submitter") or {}
    if isinstance(submitter, dict):
        return {
            "name": str(submitter.get("name") or "").strip(),
            "email": str(submitter.get("email") or "").strip(),
        }
    return {"name": "", "email": ""}


PLACEHOLDER_ANSWERS = {"please select"}


def get_field_answer(metadata: Dict[str, Any], jotform_name: str) -> Any:
    field = (metadata.get("fields") or {}).get(jotform_name)
    answer = field.get("answer") if isinstance(field, dict) else None
    if isinstance(answer, str) and answer.strip().lower() in PLACEHOLDER_ANSWERS:
        return None
    return answer


def map_submitter_and_generated(metadata: Dict[str, Any], local_files: List[str]) -> Dict[str, Any]:
    """Map submitter and process-generated values only.

    Staff-managed NocoDB fields are intentionally absent.
    """
    submitter = normalize_submitter(metadata)
    author_name = (
        get_field_answer(metadata, field_name)
        for field_name in ("fullName", "fullName4", "fullName81")
    )
    author_name = next((name for name in author_name if name), None)
    if isinstance(author_name, dict):
        author_name = " ".join(
            str(author_name.get(part, "")).strip()
            for part in ("first", "middle", "last")
            if str(author_name.get(part, "")).strip()
        )
    if not author_name:
        author_name = submitter["name"]
    values: Dict[str, Any] = {
        "Submission ID": str(metadata["id"]),
        "Title": get_field_answer(metadata, "title")
        or get_field_answer(metadata, "Title")
        or f"Jotform submission {metadata['id']}",
        "Author Name": author_name,
        "Email": get_field_answer(metadata, "email") or submitter["email"],
    }
    for jotform_name, nocodb_name in JOTFORM_TO_NOCODB.items():
        if nocodb_name in values:
            continue
        if jotform_name not in (metadata.get("fields") or {}):
            continue
        answer = get_field_answer(metadata, jotform_name)
        # An empty answer clears the NocoDB value so edits that blank a field propagate.
        values[nocodb_name] = None if answer in (None, "", []) else answer

    # Attachment columns (Original File, Display HTML, PDF, Markdown) are not sent:
    # NocoDB rejects null/plain-name values and needs its upload API instead.

    attestations = get_field_answer(metadata, "thisDocument")
    if not attestations:
        attestations = get_field_answer(metadata, "thisDocument51")
    if isinstance(attestations, list):
        selected = set(attestations)
        for field_name in ACCESSIBILITY_ATTESTATION_FIELDS:
            values[field_name] = field_name in selected

    # NocoDB system fields manage CreatedAt and UpdatedAt.
    return values
