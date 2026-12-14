"""Document conversion steps; they run inside the sandboxed converter container."""

import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import nh3

from accessibility_report_docx import create_report
from accessibility_report_summary import create_summary

log = logging.getLogger("ir_submissions")


HTML_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "caption", "cite", "code", "col", "colgroup",
    "dd", "del", "div", "dl", "dt", "em", "figcaption", "figure", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "i", "img", "ins", "li", "mark", "ol", "p", "pre",
    "q", "s", "section", "small", "span", "strong", "sub", "sup", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "u", "ul",
    # MathML
    "math", "mi", "mn", "mo", "ms", "mtext", "mrow", "mfrac", "msqrt", "mroot", "msub",
    "msup", "msubsup", "munder", "mover", "munderover", "mtable", "mtr", "mtd", "mspace",
    "mstyle", "mpadded", "menclose", "mphantom", "semantics", "annotation",
}
HTML_ATTRIBUTES = {
    "*": {"id", "class", "lang", "dir", "title", "role", "aria-label"},
    "a": {"href"},
    "img": {"src", "alt", "width", "height"},
    "td": {"colspan", "rowspan", "headers"},
    "th": {"colspan", "rowspan", "headers", "scope"},
    "ol": {"start", "type"},
    "col": {"span"},
    "colgroup": {"span"},
    "math": {"display"},
    "mi": {"mathvariant"},
    "mo": {"stretchy", "fence", "separator", "form"},
    "mstyle": {"displaystyle", "scriptlevel"},
    "mtable": {"columnalign"},
    "mfrac": {"linethickness"},
    "annotation": {"encoding"},
}
HTML_LINK_SCHEMES = ("http:", "https:", "mailto:", "#")
HTML_PAGE = (
    '<!DOCTYPE html>\n<html{lang}>\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
    "<title>{title}</title>\n"
    "<style>body{{max-width:40em;margin:0 auto;padding:1em;line-height:1.5}}"
    "img{{max-width:100%}}table{{border-collapse:collapse}}"
    "td,th{{border:1px solid #767676;padding:.25em .5em}}</style>\n"
    "</head>\n<body>\n{body}\n</body>\n</html>\n"
)


def _allowed_html_attribute(tag, attribute, value):
    """Allow only web links and embedded raster images; drop everything else."""
    lowered = value.strip().lower()
    if tag == "a" and attribute == "href":
        return value if lowered.startswith(HTML_LINK_SCHEMES) else None
    if tag == "img" and attribute == "src":
        return value if re.match(r"data:image/(png|jpe?g|gif|webp);base64,", lowered) else None
    return value


def sanitize_html(document, language=None):
    """Reduce converted HTML to a static academic-document subset.

    Scripts, styles, forms, embedded objects, event handlers and unsafe URLs are
    removed; the page shell is rebuilt so no source markup survives outside the body.
    """
    body = re.search(r"<body[^>]*>(.*)</body>", document, re.DOTALL | re.IGNORECASE)
    title = re.search(r"<title[^>]*>(.*?)</title>", document, re.DOTALL | re.IGNORECASE)
    clean = nh3.clean(
        body.group(1) if body else document,
        tags=HTML_TAGS,
        attributes=HTML_ATTRIBUTES,
        attribute_filter=_allowed_html_attribute,
        url_schemes={"http", "https", "mailto", "data"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    return HTML_PAGE.format(
        lang=f' lang="{html.escape(language, quote=True)}"' if language else "",
        title=html.escape(html.unescape(title.group(1).strip())) if title else "",
        body=clean,
    )


# Fresh-profile settings: macros disabled at the highest security level and
# linked content (fields, OLE, external files) is never updated automatically.
LIBREOFFICE_SECURITY_SETTINGS = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>2</value></prop></item>
</oor:items>
"""


def convert_docx(folder, name, reserved_pdf_names=(), language=None):
    """Make Markdown, HTML, and tagged PDF copies; return created filenames."""
    created = []
    html_out = Path(name).with_suffix(".html").name
    md_out = Path(name).with_suffix(".md").name
    for fmt, out in (("html", html_out), ("gfm-raw_html", md_out)):
        try:
            if fmt == "html":
                cmd = [
                    "pandoc", "--sandbox", str(folder / name),
                    "-f", "docx",
                    "-t", "html",
                    "-o", str(folder / out),
                    "--standalone",
                    "--embed-resources",
                    "--mathml",
                ]
                if language:
                    cmd.extend(["--metadata", f"lang={language}"])
            else:
                # Markdown is derived from the sanitized HTML so it cannot reintroduce
                # active content; raw HTML is also disabled in the output.
                cmd = [
                    "pandoc", "--sandbox", str(folder / html_out),
                    "-f", "html",
                    "-t", fmt,
                    "-o", str(folder / out),
                ]
            subprocess.run(
                cmd,
                check=True, capture_output=True, text=True, timeout=120,
            )
            if fmt == "html":
                path = folder / out
                path.write_text(
                    sanitize_html(path.read_text(encoding="utf-8"), language), encoding="utf-8"
                )
            created.append(out)
            if fmt == "html":
                created.extend(check_accessibility(folder, out))
        except Exception as e:
            log.warning("pandoc failed for %s -> %s: %s", name, out, getattr(e, "stderr", e))
            if fmt == "html" and out not in created:
                (folder / out).unlink(missing_ok=True)
                break

    stem = Path(name).stem
    pdf_name = f"{stem}.pdf"
    suffix = 0
    while pdf_name.casefold() in reserved_pdf_names:
        suffix += 1
        suffix_text = f"-{suffix}" if suffix > 1 else ""
        pdf_name = f"{stem}-converted{suffix_text}.pdf"
    options = {
        "UseTaggedPDF": {"type": "boolean", "value": "true"},
        "PDFUACompliance": {"type": "boolean", "value": "true"},
    }
    try:
        with tempfile.TemporaryDirectory(prefix=".pdf-conversion-", dir=folder) as temporary:
            temp_path = Path(temporary).resolve()
            user_dir = temp_path / "profile" / "user"
            user_dir.mkdir(parents=True)
            (user_dir / "registrymodifications.xcu").write_text(
                LIBREOFFICE_SECURITY_SETTINGS, encoding="utf-8"
            )
            profile = (temp_path / "profile").as_uri()
            command = [
                shutil.which("soffice") or "soffice",
                f"-env:UserInstallation={profile}",
                "--headless", "--norestore", "--nolockcheck",
                "--convert-to", f"pdf:writer_pdf_Export:{json.dumps(options)}",
                "--outdir", str(temp_path),
                str((folder / name).resolve()),
            ]
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)
            output = temp_path / f"{stem}.pdf"
            with output.open("rb") as pdf:
                if pdf.read(5) != b"%PDF-":
                    raise ValueError("LibreOffice did not produce a valid PDF header")
            output.replace(folder / pdf_name)
        created.append(pdf_name)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("LibreOffice PDF conversion failed for %s: %s", name, getattr(exc, "stderr", None) or exc)
    return created


DEFAULT_A11Y_MAX_HTML = 10_000_000
A11Y_LAUNCH = (
    "import sys; from a11y_toolkit import a11yaudit; a11yaudit.MAX_HTML = int(sys.argv[1]); "
    "from a11y_toolkit.a11y import main; sys.exit(main(sys.argv[2:]))"
)


def check_accessibility(folder, html_name):
    """Audit an html file with a11y-toolkit and write its reports.

    Writes <stem>.json (the audit), <stem>-accessibility-report.docx and
    <stem>_summary-report.html; returns the names of the files created.
    """
    stem = Path(html_name).stem
    # a11ytoolkit hard-codes a 3 MB HTML limit; raise it through its module constant.
    max_html = int(os.environ.get("A11Y_MAX_HTML_BYTES", DEFAULT_A11Y_MAX_HTML))
    result = subprocess.run(
        [sys.executable, "-c", A11Y_LAUNCH, str(max_html),
         "audit", "--file", str((folder / html_name).resolve()), "--lang", "en"],
        capture_output=True, text=True, encoding="utf-8", timeout=180,
    )
    try:
        data = json.loads(result.stdout)
        if result.returncode != 0 or not isinstance(data, dict) or "error" in data:
            error = data.get("error") if isinstance(data, dict) else None
            log.error("Accessibility audit failed for %s: %s", html_name, error or data)
            return []
    except ValueError:
        log.error("a11y-toolkit failed for %s: %s", html_name, (result.stderr or result.stdout).strip()[:500])
        return []
    audit_name = f"{stem}.json"
    docx_name = f"{stem}-accessibility-report.docx"
    summary_name = f"{stem}_summary-report.html"
    (folder / audit_name).write_text(json.dumps(data, indent=2), encoding="utf-8")
    create_report(data, folder / docx_name)
    (folder / summary_name).write_text(create_summary(data), encoding="utf-8")
    log.info("Accessibility reports for %s written to %s", html_name, audit_name)
    return [audit_name, docx_name, summary_name]
