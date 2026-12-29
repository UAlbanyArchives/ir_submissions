import argparse
import json
from pathlib import Path

from docx import Document
from docx.enum.text import WD_BREAK
from docx.shared import Inches, Pt


OMITTED_IMAGE = "[embedded image data omitted]"


SEVERITY_ORDER = {
    "high": 0,
    "medium": 1,
    "low": 2,
    "info": 3,
}


def add_labelled_paragraph(document, label, value):
    """Add a paragraph with a bold label followed by ordinary text."""
    paragraph = document.add_paragraph()
    paragraph.add_run(f"{label}: ").bold = True
    paragraph.add_run(str(value))
    return paragraph


def add_bullet(document, text, level=0):
    """Add a bullet paragraph."""
    style = "List Bullet" if level == 0 else "List Bullet 2"
    document.add_paragraph(str(text), style=style)


def add_numbered_item(document, text):
    document.add_paragraph(str(text), style="List Number")


def configure_document(document):
    section = document.sections[0]
    section.top_margin = Inches(0.75)
    section.bottom_margin = Inches(0.75)
    section.left_margin = Inches(0.8)
    section.right_margin = Inches(0.8)

    styles = document.styles

    styles["Normal"].font.name = "Arial"
    styles["Normal"].font.size = Pt(10.5)

    styles["Title"].font.name = "Arial"
    styles["Title"].font.size = Pt(22)

    styles["Heading 1"].font.name = "Arial"
    styles["Heading 1"].font.size = Pt(16)

    styles["Heading 2"].font.name = "Arial"
    styles["Heading 2"].font.size = Pt(13)

    styles["Heading 3"].font.name = "Arial"
    styles["Heading 3"].font.size = Pt(11)


def add_summary_table(document, data):
    summary = data.get("summary", {})

    table = document.add_table(rows=1, cols=2)
    table.style = "Table Grid"

    header = table.rows[0].cells
    header[0].text = "Category"
    header[1].text = "Result"

    rows = [
        ("Automated score", data.get("score", "Not reported")),
        ("High-severity findings", summary.get("high", 0)),
        ("Medium-severity findings", summary.get("medium", 0)),
        ("Low-severity findings", summary.get("low", 0)),
        ("Elements scanned", data.get("elements_scanned", "Not reported")),
        ("Audit mode", data.get("mode", "Not reported")),
    ]

    for label, value in rows:
        cells = table.add_row().cells
        cells[0].text = str(label)
        cells[1].text = str(value)


def add_findings(document, findings):
    document.add_heading("Automated Findings", level=1)

    if not findings:
        document.add_paragraph(
            "No automated findings were reported. This does not establish "
            "WCAG 2.2 AA conformance."
        )
        return

    findings = sorted(
        findings,
        key=lambda item: SEVERITY_ORDER.get(
            str(item.get("severity", "")).lower(), 99
        ),
    )

    for number, finding in enumerate(findings, start=1):
        severity = str(finding.get("severity", "unspecified")).upper()
        criterion = finding.get("criterion", "Criterion not provided")
        issue = finding.get("issue", "Issue description not provided")
        remediation = finding.get(
            "remediation", "No remediation guidance was provided."
        )

        document.add_heading(
            f"{number}. {severity}: {criterion}",
            level=2,
        )

        add_labelled_paragraph(document, "Issue", issue)
        add_labelled_paragraph(document, "How to address it", remediation)

        if finding.get("count") is not None:
            add_labelled_paragraph(
                document, "Occurrences reported", finding["count"]
            )

        examples = finding.get("examples", [])
        if examples:
            paragraph = document.add_paragraph()
            paragraph.add_run("Examples").bold = True

            for example in examples:
                add_bullet(document, example)

        paths = finding.get("paths", [])
        if paths:
            paragraph = document.add_paragraph()
            paragraph.add_run("Example locations").bold = True

            # Avoid filling the report with hundreds of selectors.
            unique_paths = list(dict.fromkeys(paths))

            for path in unique_paths[:10]:
                add_bullet(document, path)

            if len(unique_paths) > 10:
                document.add_paragraph(
                    f"{len(unique_paths) - 10} additional locations omitted "
                    "from this summary."
                )


def add_manual_review_summary(document, questions):
    document.add_heading("Manual Review Required", level=1)

    document.add_paragraph(
        "Automated testing cannot determine complete WCAG conformance. "
        "The audit generated the following categories of questions that "
        "require review by a person."
    )

    if not questions:
        document.add_paragraph("No manual-review questions were included.")
        return

    grouped = {}

    for question in questions:
        criterion = question.get("criterion", "Unspecified criterion")
        signal = question.get("signal", "unspecified")
        key = (criterion, signal)
        grouped.setdefault(key, []).append(question)

    for criterion, signal in sorted(grouped):
        items = grouped[(criterion, signal)]

        document.add_heading(
            f"{criterion}: {signal.replace('_', ' ').title()}",
            level=2,
        )

        document.add_paragraph(
            f"{len(items)} element(s) require manual review."
        )

        # Include only a representative sample to keep the DOCX manageable.
        for item in items[:5]:
            source = (
                item.get("src")
                or item.get("selector")
                or "Element not identified"
            )
            if isinstance(source, str) and (
                source.lower().startswith("data:") or source == OMITTED_IMAGE
            ):
                source = item.get("selector") or "Embedded image (data omitted)"
            add_bullet(document, source)

            question_text = item.get("question")
            if question_text:
                src = item.get("src")
                if isinstance(src, str) and src.lower().startswith("data:"):
                    question_text = question_text.replace(src, "[embedded image data omitted]")
                paragraph = document.add_paragraph()
                paragraph.paragraph_format.left_indent = Inches(0.35)
                paragraph.add_run("Review question: ").bold = True
                paragraph.add_run(question_text)

        if len(items) > 5:
            document.add_paragraph(
                f"{len(items) - 5} additional review items omitted from "
                "this summary."
            )


def add_not_measured(document, criteria):
    document.add_heading("Not Measured by the Static Audit", level=1)

    document.add_paragraph(
        "The static audit did not evaluate the following criteria. "
        "A rendered-browser audit or manual review is required."
    )

    if not criteria:
        document.add_paragraph(
            "The report did not list any unmeasured criteria."
        )
        return

    for item in criteria:
        criterion = item.get("criterion", "Unspecified criterion")
        reason = item.get("reason", "No reason provided.")

        paragraph = document.add_paragraph(style="List Bullet")
        paragraph.add_run(f"{criterion}: ").bold = True
        paragraph.add_run(reason)


def create_report(data, output_path):
    document = Document()
    configure_document(document)

    document.add_heading(
        "Automated Accessibility Audit Report",
        level=0,
    )

    source = data.get("url", "Source not reported")
    document.add_paragraph(source)

    warning = document.add_paragraph()
    warning.add_run("Important: ").bold = True
    warning.add_run(
        "This is an automated screening report, not a declaration of "
        "WCAG 2.2 AA conformance. Automated tools can evaluate only part "
        "of WCAG and cannot determine whether all content is accessible."
    )

    document.add_heading("Audit Summary", level=1)
    add_summary_table(document, data)

    score_note = data.get("score_note")
    if score_note:
        add_labelled_paragraph(document, "About the score", score_note)

    reading_level = data.get("reading_level", {})
    if reading_level:
        document.add_heading("Reading-Level Information", level=2)

        add_labelled_paragraph(
            document,
            "Flesch Reading Ease score",
            reading_level.get("index", "Not reported"),
        )
        add_labelled_paragraph(
            document,
            "Reported level",
            reading_level.get("level", "Not reported"),
        )
        add_labelled_paragraph(
            document,
            "Words analyzed",
            reading_level.get("words", "Not reported"),
        )
        add_labelled_paragraph(
            document,
            "Sentences analyzed",
            reading_level.get("sentences", "Not reported"),
        )

        if reading_level.get("note"):
            add_labelled_paragraph(
                document,
                "Note",
                reading_level["note"],
            )

    add_findings(document, data.get("findings", []))
    add_manual_review_summary(document, data.get("questions", []))
    add_not_measured(document, data.get("not_measured", []))

    document.add_heading("Limitations", level=1)

    limitations = data.get(
        "limits",
        "Automated accessibility testing does not replace keyboard, "
        "screen-reader, visual, cognitive, and other manual testing.",
    )
    document.add_paragraph(limitations)

    statement = data.get("accessibility_statement", {})
    if statement:
        found = statement.get("found", False)
        add_labelled_paragraph(
            document,
            "Accessibility statement detected",
            "Yes" if found else "No",
        )

    if data.get("accessibility_statement_note"):
        document.add_paragraph(data["accessibility_statement_note"])

    document.save(output_path)


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Convert an a11y-toolkit JSON accessibility audit "
            "into a readable DOCX report."
        )
    )

    parser.add_argument(
        "input_json",
        help="Path to the a11y-toolkit JSON report",
    )

    parser.add_argument(
        "-o",
        "--output",
        help="Output DOCX path; defaults to INPUT-accessibility-report.docx",
    )

    args = parser.parse_args()

    input_path = Path(args.input_json)

    if not input_path.exists():
        raise SystemExit(f"Input file not found: {input_path}")

    if args.output:
        output_path = Path(args.output)
    else:
        output_path = input_path.with_name(
            f"{input_path.stem}-accessibility-report.docx"
        )

    with input_path.open("r", encoding="utf-16") as file:
        data = json.load(file)

    create_report(data, output_path)

    print(f"Created: {output_path.resolve()}")


if __name__ == "__main__":
    main()