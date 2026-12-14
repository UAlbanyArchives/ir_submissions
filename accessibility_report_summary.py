import argparse
import html
import json
from pathlib import Path

IGNORED_SIGNALS = {"no_bypass", "multi_h1", "heading_quality"}
TABLE_HEADER_GUIDE = "https://accessibility.psu.edu/microsoftoffice/microsofttableheaders/"


def load_json(path):
    """Load JSON written as either UTF-8 or UTF-16."""
    raw = Path(path).read_bytes()

    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return json.loads(raw.decode("utf-16"))

    return json.loads(raw.decode("utf-8-sig"))


def finding_text(finding):
    """Turn common findings into short, human-readable messages."""
    signal = finding.get("signal")
    count = finding.get("count")
    issue = finding.get("issue", "Accessibility issue detected.")

    if signal == "img_no_alt" and count is not None:
        return f"{count} image{'s are' if count != 1 else ' is'} missing alt text."

    if signal == "lang_missing":
        return "The document does not identify its language."

    if signal == "title_missing":
        return "The document does not have a title."

    if signal == "no_headings":
        return "The document does not use headings."

    if signal == "empty_heading" and count is not None:
        return f"{count} heading{'s are' if count != 1 else ' is'} empty."

    if signal == "images_of_text" and count is not None:
        return f"{count} images may contain text and should be reviewed."

    return issue


def create_summary(data):
    score = data.get("score", "Not available")
    all_findings = data.get("findings", [])
    findings = [
        finding for finding in all_findings
        if finding.get("signal") not in IGNORED_SIGNALS
    ]

    parts = [
        f"<h2>Score: {html.escape(str(score))}/100</h2>"
    ]

    if findings:
        parts.append("<h3>Issues found</h3>")
        parts.append("<ul>")

        for finding in findings:
            text = finding_text(finding)
            parts.append(f"<li>{html.escape(text)}")
            details = []

            count = finding.get("count")
            if count is not None:
                details.append(f"<li>Count: {html.escape(str(count))}</li>")

            issue = finding.get("issue")
            if issue and issue != text:
                details.append(f"<li>Issue: {html.escape(issue)}</li>")

            remediation = finding.get("remediation")
            if remediation:
                details.append(f"<li>Remediation: {html.escape(remediation)}</li>")

            if finding.get("signal") == "table_no_th":
                details.append(
                    f'<li><a href="{TABLE_HEADER_GUIDE}">How to mark table headers in Word</a></li>'
                )

            # These are typically base64 images and not useful in practice
            #examples = finding.get("examples", [])
            #if examples:
            #    details.append("<li>Examples<ul>")
            #    for example in examples:
            #        details.append(f"<li>{html.escape(str(example))}</li>")
            #    details.append("</ul></li>")

            if details:
                parts.extend(["<ul>", *details, "</ul>"])
            parts.append("</li>")

        parts.append("</ul>")
    elif all_findings:
        parts.append("<p>No issues to report in this summary.</p>")
    else:
        parts.append("<p>No automated accessibility issues were found.</p>")

    return "\n".join(parts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input_json")
    args = parser.parse_args()

    input_path = Path(args.input_json)
    data = load_json(input_path)

    output_path = input_path.with_name(
        f"{input_path.stem}_summary-report.html"
    )

    output_path.write_text(
        create_summary(data),
        encoding="utf-8"
    )

    print(f"Created: {output_path}")


if __name__ == "__main__":
    main()