import argparse
import html
import json
from pathlib import Path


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

    if signal == "no_bypass":
        return "The document does not provide a way to bypass repeated content."

    return issue


def create_summary(data):
    score = data.get("score", "Not available")
    findings = data.get("findings", [])
    not_measured = data.get("not_measured", [])

    parts = [
        f"<h2>Score: {html.escape(str(score))}/100</h2>"
    ]

    if findings:
        parts.append("<h3>Issues found</h3>")
        parts.append("<ul>")

        for finding in findings:
            text = finding_text(finding)
            parts.append(f"<li>{html.escape(text)}</li>")

        parts.append("</ul>")
    else:
        parts.append("<p>No automated accessibility issues were found.</p>")

    if not_measured:
        parts.append("<h3>Not measured</h3>")
        parts.append(
            "<p>The automated check could not evaluate:</p>"
        )
        parts.append("<ul>")

        for item in not_measured:
            criterion = item.get("criterion", "Unspecified criterion")
            parts.append(f"<li>{html.escape(criterion)}</li>")

        parts.append("</ul>")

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