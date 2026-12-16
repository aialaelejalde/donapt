"""
Generates a downloadable PDF from the assessment report,
preserving its content and applying the report design.
"""

import re
import unicodedata
from html import escape
from pathlib import Path

import pymupdf

from .report import AssessmentReport

_ASSETS = Path(__file__).resolve().parents[1] / "assets"
_LOGO = _ASSETS / "donapt-logo-dark.png"
_LOGO_CONTENT = (203, 517, 1062, 742)  # Nontransparent bounds of the approved logo asset.
_ENGLISH_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_STATUS_STYLE = {
    "Incompatible": "critical",
    "Potential risk": "warning",
    "Not confirmed": "pending",
    "Compatible": "positive",
    "Incompatibilities identified": "critical",
    "Further assessment required": "pending",
    "No incompatibilities identified": "positive",
}
_ICONS = {
    "critical": ("circle-x", "#b91c1c"),
    "warning": ("triangle-alert", "#9a4519"),
    "pending": ("circle-help", "#854d0e"),
    "positive": ("circle-check", "#244234"),
    "document": ("file-text", "#485a56"),
    "external": ("external-link", "#485a56"),
}
_LONG_WORD = re.compile(r"\S{49,}")
_SHAPING_SENSITIVE = re.compile(r"([-+():–—‒−]|f(?=[fil]))")
_CSS = """
@font-face { font-family: Inter; src: url(Inter-Regular.ttf); font-weight: normal; }
@font-face { font-family: Inter; src: url(Inter-SemiBold.ttf); font-weight: bold; }
@font-face { font-family: "Plus Jakarta Sans"; src: url(PlusJakartaSans-SemiBold.ttf); font-weight: bold; }
body { margin: 0; font-family: Inter, sans-serif; font-size: 11pt; line-height: 1.3;
       color: #1c2421; text-align: justify; }
h1, h2, h3, h4 { font-family: "Plus Jakarta Sans", sans-serif; line-height: 1.2;
                font-weight: bold; text-align: left; margin: 0; }
h1 { font-size: 20pt; margin-bottom: 6pt; }
h2 { font-size: 16pt; margin: 24pt 0 8pt; }
h3 { font-size: 14pt; margin-top: 18pt; }
h4 { font-size: 12pt; }
p { margin: 0; }
.location, .notice { color: #485a56; }
.overview { margin-bottom: 8pt; }
.overview p { margin-bottom: 3pt; }
.finding-head { margin-top: 16pt; }
.finding-head.separated { margin-top: 24pt; }
.finding-head table { width: 100%; border-spacing: 0; }
.finding-head td { padding: 0; vertical-align: middle; }
.status { width: 118pt; text-align: right; }
.status img, .overall img { vertical-align: -1pt; }
.overall { text-align: left; margin-bottom: 8pt; }
.subtitle { font-weight: bold; text-align: left; margin: 8pt 0 4pt; }
.critical { color: #b91c1c; }
.warning { color: #9a4519; }
.pending { color: #854d0e; }
.positive { color: #244234; }
img { width: 9pt; height: 9pt; vertical-align: middle; }
.overall img { width: 11pt; height: 11pt; }
.notice { margin-top: 8pt; border-left: 1pt solid #d3d7d2; padding-left: 8pt; font-size: 10pt; }
ul { margin: 0; padding-left: 14pt; }
#keep-actions { margin-bottom: 12pt; }
li { margin-bottom: 6pt; }
.source { text-align: left; margin-bottom: 6pt; }
a:link { color: #485a56; text-decoration: underline; }
"""


def generate_pdf(report: AssessmentReport) -> tuple[str, bytes]:
    """Render the composed report in memory and return its filename and PDF bytes."""
    page_size = pymupdf.paper_rect("a4")
    margin = 20 * 72 / 25.4
    right = page_size.width - margin
    bottom = page_size.height - margin
    logo_area = pymupdf.Rect(margin, margin, margin + 104, margin + 28)
    header_rule = logo_area.y1 + 8
    footer_rule = bottom - 19
    body = pymupdf.Rect(margin, header_rule + 12, right, footer_rule - 12)
    assets = _asset_archive()

    def page_layout(index, previous):
        """Leave room for the header and footer on every page."""
        if index and pymupdf.Rect(previous).is_empty:
            raise RuntimeError("The PDF layout could not advance to the next page.")
        return page_size, body, None

    story, layout, block_starts, finding_ends = _paginated_story(_html(report), assets, page_layout)
    with story.write_with_links(layout) as document:
        for key, (index, top) in block_starts.items():
            if not key.startswith("head-finding-"):
                continue
            category, finding = key.removeprefix("head-finding-").split("-")
            previous = finding_ends.get(f"end-finding-{category}-{int(finding) - 1}")
            if previous is not None and previous[0] == index:
                y = (previous[1] + top) / 2
                document[index].draw_line((margin, y), (right, y), color=(0.83, 0.84, 0.82), width=0.5)
        logo = pymupdf.Pixmap(str(_LOGO))
        bounds = pymupdf.IRect(_LOGO_CONTENT)
        cropped = pymupdf.Pixmap(logo.colorspace, bounds, logo.alpha)
        cropped.copy(logo, bounds)
        footer_font = assets.read_entry("Inter-Regular.ttf")
        header_font = pymupdf.Font(fontbuffer=footer_font)
        date = report.assessment_date
        date_label = f"Assessment date: {date.day} {_ENGLISH_MONTHS[date.month - 1]} {date.year:04d}"
        date_size = 9
        logo_bottom = logo_area.y0 + (logo_area.height + logo_area.width * cropped.height / cropped.width) / 2
        date_bottom = min(header_font.glyph_bbox(ord(character)).y0 for character in date_label)
        date_origin = (right - header_font.text_length(date_label, fontsize=date_size),
                       logo_bottom + date_bottom * date_size)
        for page in document:
            page_number = f"Page {page.number + 1} of {document.page_count}"
            page.insert_image(logo_area, pixmap=cropped)
            for y in (header_rule, footer_rule):
                page.draw_line((margin, y), (right, y), color=(0.83, 0.84, 0.82), width=0.5)
            page.insert_font(fontname="InterFurniture", fontbuffer=footer_font)
            page.insert_text(date_origin, date_label, fontname="InterFurniture", fontsize=date_size,
                             color=(0.28, 0.35, 0.34))
            for box, label, size, alignment in (
                (pymupdf.Rect(margin, footer_rule + 5, right, bottom),
                 "Generated by donapt", 9, pymupdf.TEXT_ALIGN_LEFT),
                (pymupdf.Rect(margin, footer_rule + 5, right, bottom),
                 page_number, 9, pymupdf.TEXT_ALIGN_RIGHT),
            ):
                page.insert_textbox(box, label, fontname="InterFurniture", fontsize=size, align=alignment,
                                    color=(0.28, 0.35, 0.34))
        _restore_symbol_extraction(document)
        content = document.tobytes(garbage=3, deflate=True)

    name = f"donapt_{_filename_part(report.manufacturer)}_{_filename_part(report.model)}"
    return f"{name}_{report.assessment_date.isoformat()}.pdf", content


def _restore_symbol_extraction(document: pymupdf.Document) -> None:
    """Map two alternate Inter glyphs to their original text without redrawing them."""
    maps = set()
    for page in document:
        for font_xref, _, _, name, *_ in page.get_fonts():
            if name not in ("Inter Regular", "Inter SemiBold"):
                continue
            kind, reference = document.xref_get_key(font_xref, "ToUnicode")
            if kind == "xref":
                maps.add(int(reference.split()[0]))

    for map_xref in maps:
        original = document.xref_stream(map_xref)
        # Inter 4.1 uses E099 for the alternate ≤ and E0A1 for the alternate ±.
        # Keep the other glyphs in each range unchanged.
        corrected = original.replace(
            b"<05f9> <05ff> <e097>",
            b"<05f9> <05ff> [<e097> <e098> <2264> <e09a> <e09b> <e09c> <e09d>]",
        ).replace(
            b"<0600> <0605> <e09e>",
            b"<0600> <0605> [<e09e> <e09f> <e0a0> <00b1> <e0a2> <e0a3>]",
        )
        if corrected != original:
            document.update_stream(map_xref, corrected)


def _paginated_story(html: str, assets: pymupdf.Archive, page_layout):
    """Ensure that headings remain on the same page as the beginning of their content."""
    page_cutoffs = {}
    moved_headings = set()

    def layout(index, previous):
        page, body, transform = page_layout(index, previous)
        if index in page_cutoffs:
            body = pymupdf.Rect(body.x0, body.y0, body.x1, page_cutoffs[index])
        return page, body, transform

    while True:
        story = pymupdf.Story(html, user_css=_CSS, archive=assets)
        block_starts = {}
        finding_ends = {}

        def record(position):
            if not position.id or pymupdf.Rect(position.rect).is_empty:
                return
            if position.open_close & 1:
                block_starts.setdefault(position.id, (position.page_num - 1, position.rect[1]))
            if position.id.startswith("end-") and position.open_close & 2:
                finding_ends[position.id] = (position.page_num - 1, position.rect[3])

        story.write(None, layout, positionfn=record)
        orphan = next(((key, index, y) for key, (index, y) in block_starts.items() if key.startswith("keep-")
                       and index != block_starts.get(key.replace("keep-", "start-", 1), (-1, 0))[0]), None)
        if orphan is None:
            return pymupdf.Story(html, user_css=_CSS, archive=assets), layout, block_starts, finding_ends
        key, index, y = orphan
        _, body, _ = layout(index, pymupdf.Rect(0, 0, 1, 1))
        if key in moved_headings:
            raise RuntimeError("The PDF heading is still separated from its content after moving it.")
        if y - 1 <= body.y0:
            raise RuntimeError("The PDF heading and its first line do not fit on a page.")
        page_cutoffs[index] = y - 1
        moved_headings.add(key)


def _start(key: str, value: str) -> str:
    """Mark the first printed line of the content paired with a heading."""
    return f'<span id="start-{key}">{_text(value)}</span>'


def _asset_archive() -> pymupdf.Archive:
    """Prepare the fonts and icons required for PDF generation."""
    assets = pymupdf.Archive(_ASSETS)
    for role, (name, color) in _ICONS.items():
        svg = (_ASSETS / f"{name}.svg").read_bytes().replace(b"currentColor", color.encode("ascii"))
        with pymupdf.open(stream=svg, filetype="svg") as icon:
            pixmap = icon[0].get_pixmap(matrix=pymupdf.Matrix(3, 3), alpha=True)
            assets.add(pixmap.tobytes("png"), f"{role}.png")
    return assets


def _filename_part(value: str) -> str:
    """Convert a string into a safe and valid filename component."""
    ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-zA-Z0-9.-]+", "_", ascii_value)[:80].strip("._-") or "unknown"


def _badge(label: str) -> str:
    """Generate the HTML representation of a compatibility status badge."""
    style = _STATUS_STYLE[label]
    return f'<strong class="{style}"><img src="{style}.png" alt=""> {escape(label)}</strong>'


def _text(value: str) -> str:
    """Escape HTML characters and allow long words to wrap across lines."""
    def escape_chunk(chunk: str) -> str:
        return "".join(escape(part) if i % 2 == 0 else f"<span>{escape(part)}</span>"
                       for i, part in enumerate(_SHAPING_SENSITIVE.split(chunk)))

    def wrap(match: re.Match) -> str:
        word = match[0]
        return "&#8203;".join(escape_chunk(word[index:index + 24]) for index in range(0, len(word), 24))

    spans = []
    start = 0
    for match in _LONG_WORD.finditer(value):
        spans.extend((escape_chunk(value[start:match.start()]), wrap(match)))
        start = match.end()
    spans.append(escape_chunk(value[start:]))
    return "<br>".join("".join(spans).splitlines())


def _html(report: AssessmentReport) -> str:
    """"Generate the HTML structure and content of the assessment report."""
    parts = [
        '<h1 id="keep-report">Assessment report</h1>',
        f'<p class="location">{_start("report", report.location)}</p>',
        '<h2 id="keep-overview">Equipment overview</h2><div class="overview">',
    ]
    for key, label, value in (
        ("overview", "Manufacturer", report.manufacturer), ("model", "Model", report.model),
        ("type", "Equipment type", report.equipment_type),
        ("condition", "Reported condition", report.reported_condition),
    ):
        heading_id = f' id="keep-{key}"' if key != "overview" else ""
        parts.append(f'<p{heading_id}><strong>{label}:</strong> '
                     f'{_start(key, value)}</p>')
    parts.append("</div>")
    if report.equipment_description is not None:
        parts.append(f"<p>{_text(report.equipment_description)}</p>")

    parts.extend((
        '<h2 id="keep-summary">Assessment summary</h2>',
        f'<p class="overall">{_badge(report.outcome)}</p>',
        f'<p>{_start("summary", report.assessment_summary)}</p>',
        f'<p class="notice">{_text(report.notice)}</p>',
    ))
    categories = [category for category in report.categories if category.findings]
    for i, category in enumerate(categories):
        first = f"finding-{i}-0"
        if i == 0:
            parts.append(f'<h2 id="keep-{first}">Compatibility assessment</h2>')
            parts.append(f"<h3>{_text(category.name)}</h3>")
        else:
            parts.append(f'<h3 id="keep-{first}">{_text(category.name)}</h3>')
        for j, finding in enumerate(category.findings):
            key = f"finding-{i}-{j}"
            heading_id = f' id="keep-{key}"' if j else ""
            parts.extend((
                '<div class="finding">',
                f'<div{heading_id} class="finding-head{" separated" if j else ""}">',
                f'<table id="head-{key}"><tr><td><h4>{_text(finding.name)}</h4></td>'
                f'<td class="status">{_badge(finding.status)}</td></tr></table></div>',
                '<p class="subtitle">Equipment requirements</p>',
                f'<p>{_start(key, finding.equipment_requirements)}</p>',
                f'<p class="subtitle" id="keep-assessment-{key}">Assessment</p>',
                f'<p id="end-{key}">{_start(f"assessment-{key}", finding.assessment)}</p>',
                "</div>",
            ))

    if report.recommended_actions:
        parts.append('<h2 id="keep-actions">Recommended actions</h2><ul>')
        parts.extend(f'<li>{_text(action) if i else _start("actions", action)}</li>'
                     for i, action in enumerate(report.recommended_actions))
        parts.append("</ul>")
    if report.sources:
        parts.append('<h2 id="keep-sources">Sources</h2>')
        parts.extend(f'<p class="source"><img src="document.png" alt=""> '
                     f'<a href="{escape(source.url)}">{_text(source.title) if i else _start("sources", source.title)}</a> &nbsp;'
                     '<img src="external.png" alt=""></p>'
                     for i, source in enumerate(report.sources))
    return "".join(parts)
