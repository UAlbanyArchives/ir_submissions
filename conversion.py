"""Document conversion steps; they run inside the sandboxed converter container."""

import base64
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import nh3

from accessibility_report_docx import OMITTED_IMAGE, create_report
from accessibility_report_summary import create_summary
from filenames import generated_stem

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
    # Static SVG graphics from Pandoc; active elements are intentionally excluded.
    "svg", "g", "path", "defs", "clipPath", "linearGradient", "radialGradient",
    "stop", "image", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "title", "desc",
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
    "svg": {"xmlns", "viewBox", "width", "height", "preserveAspectRatio", "alt", "style",
            "fill", "stroke", "stroke-linecap", "stroke-miterlimit", "overflow"},
    "g": {"transform", "clip-path", "fill", "stroke", "opacity"},
    "path": {"d", "fill", "fill-rule", "fill-opacity", "stroke", "stroke-width",
             "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-opacity", "clip-rule"},
    "clipPath": {"clipPathUnits", "transform"},
    "linearGradient": {"x1", "y1", "x2", "y2", "gradientUnits", "spreadMethod", "gradientTransform"},
    "radialGradient": {"cx", "cy", "r", "fx", "fy", "gradientUnits", "spreadMethod", "gradientTransform"},
    "stop": {"offset", "stop-color", "stop-opacity"},
    "image": {"href", "xlink:href", "x", "y", "width", "height", "preserveAspectRatio", "clip-path"},
    "rect": {"x", "y", "width", "height", "rx", "ry", "fill", "stroke", "clip-path"},
    "circle": {"cx", "cy", "r", "fill", "stroke", "clip-path"},
    "ellipse": {"cx", "cy", "rx", "ry", "fill", "stroke", "clip-path"},
    "line": {"x1", "y1", "x2", "y2", "stroke", "stroke-width"},
    "polyline": {"points", "fill", "stroke", "stroke-width"},
    "polygon": {"points", "fill", "stroke", "stroke-width"},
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
    if tag == "image" and attribute in {"href", "xlink:href"}:
        return value if re.fullmatch(r"data:image/(png|jpe?g|gif|webp);base64,[a-z0-9+/=]+", lowered) else None
    if tag == "svg" and attribute == "xmlns":
        return value if value == "http://www.w3.org/2000/svg" else None
    if attribute in {"fill", "stroke", "stop-color", "clip-path"}:
        if "\\" in value or "url" in lowered:
            return value if re.fullmatch(r"url\(\s*#[a-z_][\w:.-]*\s*\)", lowered) else None
    if tag == "svg" and attribute == "style":
        for declaration in value.split(";"):
            if not declaration.strip():
                continue
            name, separator, size = declaration.partition(":")
            if not separator or name.strip().lower() not in {"width", "height"} or not re.fullmatch(
                r"\s*\d+(?:\.\d+)?(?:px|pt|pc|em|ex|rem|mm|cm|in|%)?\s*", size, re.IGNORECASE
            ):
                return None
    return value


def _label_svg(match):
    tag = match.group()
    if tag.startswith("</") or re.search(r"\saria-label=", tag, re.IGNORECASE):
        return tag
    alt = re.search(r'\salt="([^"]+)"', tag, re.IGNORECASE)
    if not alt:
        return tag
    role = "" if re.search(r"\srole=", tag, re.IGNORECASE) else ' role="img"'
    return tag[:-1] + f' aria-label="{alt.group(1)}"{role}>'


def sanitize_html(document, language=None):
    """Reduce converted HTML to a static academic-document subset.

    Scripts, forms, embedded objects, event handlers and unsafe URLs are removed;
    only static SVG and its width/height styles are retained.
    """
    body = re.search(r"<body[^>]*>(.*)</body>", document, re.DOTALL | re.IGNORECASE)
    title = re.search(r"<title[^>]*>(.*?)</title>", document, re.DOTALL | re.IGNORECASE)
    clean = nh3.clean(
        body.group(1) if body else document,
        tags=HTML_TAGS,
        attributes=HTML_ATTRIBUTES,
        attribute_filter=_allowed_html_attribute,
        url_schemes={"http", "https", "mailto", "data"},
        filter_style_properties={"width", "height"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    clean = SVG_TAG.sub(_label_svg, clean)
    return HTML_PAGE.format(
        lang=f' lang="{html.escape(language, quote=True)}"' if language else "",
        title=html.escape(html.unescape(title.group(1).strip())) if title else "",
        body=clean,
    )


SVG_TAG = re.compile(r"</?svg\b[^>]*>", re.IGNORECASE)
HTML_IMAGE_SOURCE = re.compile(
    r'(<img\b[^>]*\bsrc=")(data:image/(?:png|jpe?g|gif|webp);base64,[a-z0-9+/=]+)(")',
    re.IGNORECASE,
)
PANDOC_TRANSLATION_WARNINGS = re.compile(
    r"^\[WARNING\] Could not load translations for [^\r\n]+\r?\n"
    r"[ \t]+data file translations/[^\r\n]+ not found(?:\r?\n|\Z)"
    r"|^\[WARNING\] The term [^\r\n]+ has no translation defined\.(?:\r?\n|\Z)",
    re.MULTILINE,
)


def markdown_input(document):
    """Replace embedded images with short URLs before Pandoc parses the HTML."""
    images = {}
    prefix = f"https://ir-submissions.invalid/{uuid.uuid4().hex}/"

    def placeholder(source):
        url = f"{prefix}{len(images)}"
        images[url] = source
        return url

    chunks = []
    start = end = depth = 0
    for match in SVG_TAG.finditer(document):
        tag = match.group()
        if tag.startswith("</"):
            depth -= 1
            if depth < 0:
                raise ValueError("Unexpected SVG closing tag in sanitized HTML")
            if depth == 0:
                svg = document[start:match.end()]
                root_end = svg.index(">") + 1
                root = svg[:root_end]
                if not re.search(r"\sxmlns=", root, re.IGNORECASE):
                    root = root.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
                if "xlink:" in svg and not re.search(r"\sxmlns:xlink=", root, re.IGNORECASE):
                    root = root.replace("<svg", '<svg xmlns:xlink="http://www.w3.org/1999/xlink"', 1)
                svg = root + svg[root_end:]
                alt = re.search(r'\s(?:aria-label|alt)="([^"]*)"', root, re.IGNORECASE)
                alt_attr = f' alt="{alt.group(1)}"' if alt else ""
                encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
                chunks.append(f'<img src="{placeholder("data:image/svg+xml;base64," + encoded)}"{alt_attr}>')
                end = match.end()
        else:
            if depth == 0:
                chunks.append(document[end:match.start()])
                start = match.start()
            depth += 1
    if depth:
        raise ValueError("Unclosed SVG in sanitized HTML")
    chunks.append(document[end:])
    prepared = HTML_IMAGE_SOURCE.sub(
        lambda match: match.group(1) + placeholder(match.group(2)) + match.group(3),
        "".join(chunks),
    )
    return prepared, images


def convert_markdown(folder, html_name, output_name):
    """Convert sanitized HTML without exposing Pandoc to large embedded image URLs."""
    prepared, images = markdown_input((folder / html_name).read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix=".markdown-", dir=folder) as temporary:
        temporary = Path(temporary)
        input_path, output_path = temporary / "input.html", temporary / "output.md"
        input_path.write_text(prepared, encoding="utf-8")
        result = subprocess.run(
            ["pandoc", "--sandbox", str(input_path), "-f", "html", "-t", "gfm-raw_html",
             "-o", str(output_path)],
            check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
        )
        markdown = output_path.read_text(encoding="utf-8")
        if images:
            prefix = next(iter(images)).rsplit("/", 1)[0] + "/"
            pattern = re.compile(re.escape(prefix) + r"\d+")
            found = set(pattern.findall(markdown))
            missing = images.keys() - found
            unexpected = found - images.keys()
            if missing or unexpected:
                raise ValueError(
                    f"Pandoc omitted {len(missing)} embedded image(s) and produced "
                    f"{len(unexpected)} unexpected image placeholder(s) in Markdown"
                )
            markdown = pattern.sub(lambda match: images[match.group()], markdown)
        (folder / output_name).write_text(markdown, encoding="utf-8")
        return result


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


def convert_docx(folder, name, reserved_pdf_names=(), language=None, title=None):
    """Make Markdown, HTML, and tagged PDF copies; return created filenames."""
    created = []
    warnings = []

    def warn(message):
        warnings.append(message)
        log.warning("%s", message)

    stem = generated_stem(name)
    html_out = f"{stem}.html"
    md_out = f"{stem}.md"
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
                if title:
                    cmd.extend(["--metadata", f"pagetitle={title}"])
            else:
                result = convert_markdown(folder, html_out, out)
            if fmt == "html":
                result = subprocess.run(
                    cmd,
                    check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
                )
            diagnostics = PANDOC_TRANSLATION_WARNINGS.sub("", result.stderr or "").strip()
            if diagnostics:
                warn(f"Pandoc diagnostics for {name} -> {out}:\n{diagnostics}")
        except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", None) or exc
            if isinstance(detail, bytes):
                detail = detail.decode("utf-8", errors="replace")
            warn(f"Pandoc conversion failed for {name} -> {out}: {detail}")
            if fmt == "html":
                (folder / out).unlink(missing_ok=True)
                break
            continue

        if fmt == "html":
            path = folder / out
            try:
                sanitized = sanitize_html(path.read_text(encoding="utf-8"), language)
                path.write_text(sanitized, encoding="utf-8")
            except (OSError, UnicodeError, ValueError) as exc:
                warn(f"HTML sanitization failed for {name}: {exc}")
                path.unlink(missing_ok=True)
                break
        created.append(out)
        if fmt == "html":
            try:
                created.extend(check_accessibility(folder, out))
            except AccessibilityAuditError as exc:
                warn(f"Accessibility report was not generated for {name}: {exc}")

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
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=900)
            output = temp_path / f"{Path(name).stem}.pdf"
            with output.open("rb") as pdf:
                if pdf.read(5) != b"%PDF-":
                    raise ValueError("LibreOffice did not produce a valid PDF header")
            output.replace(folder / pdf_name)
        created.append(pdf_name)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        warn(f"LibreOffice PDF conversion failed for {name}: {detail}")
    if warnings:
        warning_name = "conversion-warnings.txt"
        (folder / warning_name).write_text("\n\n".join(warnings) + "\n", encoding="utf-8")
        created.append(warning_name)
    return created


DEFAULT_A11Y_MAX_HTML = 100_000_000
EMBEDDED_IMAGE = re.compile(r"data:image/[a-z0-9.+-]+;base64,[a-z0-9+/=]+", re.IGNORECASE)
A11Y_LAUNCH = (
    "import sys; from a11y_toolkit import a11yaudit; a11yaudit.MAX_HTML = int(sys.argv[1]); "
    "from a11y_toolkit.a11y import main; sys.exit(main(sys.argv[2:]))"
)


class AccessibilityAuditError(RuntimeError):
    """The audit or its report files could not be generated."""


def omit_embedded_images(value):
    """Remove embedded image payloads without removing audit findings or locations."""
    if isinstance(value, str):
        return EMBEDDED_IMAGE.sub(OMITTED_IMAGE, value)
    if isinstance(value, list):
        return [omit_embedded_images(item) for item in value]
    if isinstance(value, dict):
        return {key: omit_embedded_images(item) for key, item in value.items()}
    return value


def check_accessibility(folder, html_name):
    """Audit an html file with a11y-toolkit and write its reports.

    Writes <stem>.json (the audit), <stem>-accessibility-report.docx and
    <stem>_summary-report.html; returns the names of the files created.
    """
    stem = Path(html_name).stem
    # a11ytoolkit hard-codes a 3 MB HTML limit; raise it through its module constant.
    max_html = int(os.environ.get("A11Y_MAX_HTML_BYTES", DEFAULT_A11Y_MAX_HTML))
    try:
        result = subprocess.run(
            [sys.executable, "-c", A11Y_LAUNCH, str(max_html),
             "audit", "--file", str((folder / html_name).resolve()), "--lang", "en"],
            capture_output=True, text=True, encoding="utf-8", timeout=600,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        detail = (
            f"timed out after {exc.timeout} seconds"
            if isinstance(exc, subprocess.TimeoutExpired) else getattr(exc, "stderr", None) or exc
        )
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        raise AccessibilityAuditError(f"Accessibility audit could not run for {html_name}: {detail}") from exc
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        detail = (result.stderr or result.stdout or "No output").strip()[:500]
        raise AccessibilityAuditError(f"a11y-toolkit failed for {html_name}: {detail}") from exc
    if result.returncode != 0 or not isinstance(data, dict) or "error" in data:
        error = data.get("error") if isinstance(data, dict) else "Invalid audit output"
        detail = error or result.stderr or f"exit status {result.returncode}"
        raise AccessibilityAuditError(f"Accessibility audit failed for {html_name}: {str(detail)[:500]}")
    findings = data.get("findings")
    if not isinstance(findings, list) or not all(
        isinstance(item, dict) and isinstance(item.get("signal"), str) and item["signal"].strip()
        for item in findings
    ):
        raise AccessibilityAuditError(f"Invalid accessibility findings for {html_name}")
    data = omit_embedded_images(data)
    audit_name = f"{stem}.json"
    docx_name = f"{stem}-accessibility-report.docx"
    summary_name = f"{stem}_summary-report.html"
    try:
        (folder / audit_name).write_text(json.dumps(data, indent=2), encoding="utf-8")
        create_report(data, folder / docx_name)
        (folder / summary_name).write_text(create_summary(data), encoding="utf-8")
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as exc:
        raise AccessibilityAuditError(f"Could not write accessibility reports for {html_name}: {exc}") from exc
    log.info("Accessibility reports for %s written to %s", html_name, audit_name)
    return [audit_name, docx_name, summary_name]
