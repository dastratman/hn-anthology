"""Stage 5: Pure-Python ebooklib EPUB compilation, dark-mode CSS, and strict XML validation."""

from __future__ import annotations

import html
import io
import math
import posixpath
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from ebooklib import epub
from lxml import etree
from PIL import Image, ImageDraw, ImageFont

from hn_anthology.models import (
    EXTRACTION_LABELS,
    ChapterRenderData,
    EntryRenderData,
    is_fallback_status,
)

ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
FORBIDDEN_CSS_RE = re.compile(r"(?<![a-z-])(?:color|background(?:-color)?)\s*:", re.IGNORECASE)
XML_EXTENSIONS: tuple[str, ...] = (".xhtml", ".html", ".opf", ".ncx", ".xml")

ANTHOLOGY_CSS = """body {
  font-family: Georgia, "Bookerly", serif;
  line-height: 1.55;
  margin: 1em 1.1em;
}

h1, h2, h3 {
  font-family: -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
  line-height: 1.25;
  page-break-after: avoid;
  break-after: avoid;
}

h1 { font-size: 1.5em; margin: 0 0 0.4em 0; }
h2 {
  font-size: 1.15em;
  margin: 1.4em 0 0.5em 0;
  border-bottom: 1px solid currentColor;
  padding-bottom: 0.2em;
}
h3 { font-size: 1.0em; margin: 1.1em 0 0.35em 0; }

p { margin: 0 0 0.85em 0; }
ul { margin: 0.4em 0 0.9em 1.2em; padding: 0; }
li { margin-bottom: 0.45em; }

.title-page { text-align: center; margin-top: 25%; }
.title-page h1 { font-size: 2.1em; margin-bottom: 0.3em; }
.title-subtitle { font-size: 1.15em; font-style: italic; margin-bottom: 1.5em; }
.title-meta { font-size: 0.9em; margin-top: 2em; }
.title-note {
  text-align: left;
  font-size: 0.9em;
  margin-top: 2em;
  border-top: 1px solid currentColor;
  padding-top: 0.8em;
}

.chapter-opener { margin-top: 18%; }
.chapter-label { font-size: 0.9em; text-transform: uppercase; letter-spacing: 0.1em; }
.chapter-subtitle { font-style: italic; margin-top: 0.6em; }
.chapter-toc { margin-top: 1.5em; }

.meta-box {
  border-top: 1px solid currentColor;
  border-bottom: 1px solid currentColor;
  padding: 0.6em 0;
  margin: 0.6em 0 1em 0;
  font-size: 0.88em;
  line-height: 1.45;
  page-break-inside: avoid;
  break-inside: avoid;
}

.meta-links { margin-top: 0.3em; word-break: break-all; }

.badge-row { margin: 0.6em 0 1em 0; }
.badge {
  display: inline-block;
  border: 1px solid currentColor;
  padding: 0.15em 0.5em;
  font-size: 0.82em;
  font-weight: bold;
  margin-right: 0.4em;
}
.verdict-reason { font-size: 0.92em; font-style: italic; margin-top: 0.35em; }

blockquote.hn-quote {
  border-left: 3px solid currentColor;
  margin: 0.9em 0;
  padding: 0.2em 0 0.2em 0.9em;
  page-break-inside: avoid;
  break-inside: avoid;
}
blockquote.hn-quote p { margin-bottom: 0.4em; }
.quote-context { font-size: 0.85em; font-style: italic; margin-bottom: 0.3em; }
.quote-author {
  display: block;
  font-size: 0.88em;
  font-style: normal;
  font-weight: bold;
  text-align: right;
}
"""


class EpubValidationError(Exception):
    """Raised when an EPUB archive fails strict Kindle/XHTML/CSS validation."""


@dataclass(frozen=True)
class ValidationReport:
    path: Path
    xml_files_checked: int
    css_files_checked: int
    internal_links_checked: int
    size_bytes: int


def sanitize_xml_text(text: str) -> str:
    """Strip XML 1.0 illegal control characters."""
    return ILLEGAL_XML_CHARS_RE.sub("", text)


def escape_xhtml(text: str) -> str:
    """Sanitize and XML-escape text or attribute values."""
    return html.escape(sanitize_xml_text(text), quote=True)


def _wrap_xhtml(title: str, body_html: str) -> bytes:
    doc = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">\n'
        "<head>\n"
        f"  <title>{escape_xhtml(title)}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="styles/anthology.css" />\n'
        "</head>\n"
        "<body>\n"
        f"{body_html}\n"
        "</body>\n"
        "</html>\n"
    )
    return doc.encode("utf-8")


WORDS_PER_MINUTE = 230


def estimate_entry_reading_minutes(entry_data: EntryRenderData) -> int:
    """Estimate reading time in whole minutes (at 230 WPM) for a compiled anthology entry."""
    synth = entry_data.summarized.entry
    chunks = [
        entry_data.candidate.title,
        synth.read_original_reason,
        *synth.summary_paragraphs,
        *synth.core_takeaways,
        synth.counterargument_steelman,
        *(q.quote for q in synth.standout_quotes),
    ]
    words = sum(len(chunk.split()) for chunk in chunks)
    return max(1, math.ceil(words / WORDS_PER_MINUTE))


def format_total_reading_time(total_minutes: int) -> str:
    """Format total anthology reading time concisely (e.g. '~2 hr 10 min' or '~12 min')."""
    hours, mins = divmod(max(1, total_minutes), 60)
    if hours and mins:
        return f"~{hours} hr {mins} min"
    if hours:
        return f"~{hours} hr"
    return f"~{mins} min"


def _load_cover_font(
    size: int, *, bold: bool = False
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        ["georgiab.ttf", "arialbd.ttf", "DejaVuSerif-Bold.ttf"]
        if bold
        else ["georgia.ttf", "arial.ttf", "DejaVuSerif.ttf"]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def render_cover_png(
    *,
    start_date: str,
    end_date: str,
    total_entries: int,
    total_reading_time: str,
) -> bytes:
    """Render a crisp 600x900 editorial typographic cover PNG for Kindle library grids."""
    width, height = 600, 900
    img = Image.new("RGB", (width, height), color=(247, 244, 238))
    draw = ImageDraw.Draw(img)

    ink = (28, 27, 24)
    muted = (96, 92, 84)
    accent = (255, 102, 0)

    # Outer frame and top accent rule
    draw.rectangle([(36, 36), (width - 36, height - 36)], outline=(210, 204, 194), width=2)
    draw.rectangle([(72, 92), (168, 100)], fill=accent)

    kicker_font = _load_cover_font(18, bold=True)
    title_font = _load_cover_font(58, bold=True)
    sub_font = _load_cover_font(22)
    meta_font = _load_cover_font(19)

    draw.text((72, 122), "CURATED ANTHOLOGY", fill=muted, font=kicker_font)
    draw.text((72, 190), "Timeless", fill=ink, font=title_font)
    draw.text((72, 260), "Hacker News", fill=ink, font=title_font)

    draw.line([(72, 358), (width - 72, 358)], fill=(210, 204, 194), width=2)
    draw.text((72, 386), "Enduring Essays &", fill=muted, font=sub_font)
    draw.text((72, 418), "Community Wisdom", fill=muted, font=sub_font)

    draw.text((72, height - 178), f"{start_date}  —  {end_date}", fill=ink, font=meta_font)
    draw.text(
        (72, height - 142),
        f"{total_entries} Entries  ·  {total_reading_time} read",
        fill=muted,
        font=meta_font,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _render_title_page(
    start_date: str,
    end_date: str,
    total_entries: int,
    fallback_entries: int,
    total_reading_time: str,
) -> bytes:
    generated_date = datetime.now(UTC).strftime("%Y-%m-%d")
    if fallback_entries == 1:
        fallback_sentence = (
            " 1 entry was compiled as an HN-Thread-Only Synthesis where the "
            "original link was paywalled, non-HTML, or unavailable."
        )
    elif fallback_entries > 1:
        fallback_sentence = (
            f" {fallback_entries} entries were compiled as HN-Thread-Only Syntheses where the "
            "original link was paywalled, non-HTML, or unavailable."
        )
    else:
        fallback_sentence = ""
    date_span = f"{escape_xhtml(start_date)} to {escape_xhtml(end_date)}"
    body = (
        '<div class="title-page">\n'
        "  <h1>Timeless Hacker News</h1>\n"
        f'  <p class="title-subtitle">Enduring Essays &amp; Community Wisdom ({date_span})</p>\n'
        f'  <p class="title-meta">{total_entries} Curated Entries · '
        f"{escape_xhtml(total_reading_time)} read · "
        f"Compiled {escape_xhtml(generated_date)}</p>\n"
        '  <div class="title-note">\n'
        '    <p><strong>Editorial Guide:</strong> Each entry carries a "Read Original?" badge '
        '("Must-Read Original" vs. "Summary Sufficient") and distills both the source piece '
        "and the highest-signal Hacker News discussion, including the strongest counterargument "
        f"and verbatim community voices.{escape_xhtml(fallback_sentence)}</p>\n"
        "  </div>\n"
        "</div>"
    )
    return _wrap_xhtml("Timeless Hacker News", body)


def _render_chapter_page(chapter: ChapterRenderData) -> bytes:
    items_html = "\n".join(
        f'    <li><a href="entry_{e.candidate.story_id}.xhtml">'
        f"{escape_xhtml(e.candidate.title)}</a></li>"
        for e in chapter.entries
    )
    body = (
        '<div class="chapter-opener">\n'
        f'  <p class="chapter-label">Chapter {chapter.chapter_number}</p>\n'
        f"  <h1>{escape_xhtml(chapter.title)}</h1>\n"
        f'  <p class="chapter-subtitle">{escape_xhtml(chapter.subtitle)}</p>\n'
        '  <ul class="chapter-toc">\n'
        f"{items_html}\n"
        "  </ul>\n"
        "</div>"
    )
    return _wrap_xhtml(f"Chapter {chapter.chapter_number}: {chapter.title}", body)


def _render_entry_page(entry_data: EntryRenderData) -> bytes:
    cand = entry_data.candidate
    fetched = entry_data.fetched
    synth = entry_data.summarized.entry

    hn_url = f"https://news.ycombinator.com/item?id={cand.story_id}"
    created_date = cand.created_at_iso[:10]

    links_parts: list[str] = []
    if cand.url:
        escaped_url = escape_xhtml(cand.url)
        scheme = urlsplit(cand.url).scheme.lower()
        if scheme in {"http", "https"}:
            links_parts.append(f'Original: <a href="{escaped_url}">{escaped_url}</a>')
        else:
            links_parts.append(f"Original: {escaped_url}")
    links_parts.append(f'HN Thread: <a href="{escape_xhtml(hn_url)}">{escape_xhtml(hn_url)}</a>')
    links_html = "<br />".join(links_parts)

    badges: list[str] = []
    if is_fallback_status(fetched.extraction_status):
        label = EXTRACTION_LABELS[fetched.extraction_status]
        badges.append(f'<span class="badge">{escape_xhtml(label)}</span>')
    elif fetched.extraction_status == "self_post" or (
        fetched.extraction_status == "ask_hn" and not cand.is_ask_hn
    ):
        badges.append('<span class="badge">HN Self-Post Discussion</span>')
    elif fetched.extraction_status == "ask_hn":
        badges.append('<span class="badge">Ask HN Discussion</span>')
    badges.append(
        f'<span class="badge">Read Original? {escape_xhtml(synth.read_original_verdict)}</span>'
    )

    read_mins = estimate_entry_reading_minutes(entry_data)

    summary_heading = "The Prompt &amp; Context" if cand.is_ask_hn else "Summary"
    summary_paras = "\n".join(f"  <p>{escape_xhtml(p)}</p>" for p in synth.summary_paragraphs)
    takeaways_html = "\n".join(f"    <li>{escape_xhtml(t)}</li>" for t in synth.core_takeaways)

    quote_blocks: list[str] = []
    for q in synth.standout_quotes:
        ctx_html = (
            f'    <p class="quote-context">{escape_xhtml(q.context)}</p>\n'
            if q.context.strip()
            else ""
        )
        quote_blocks.append(
            '  <blockquote class="hn-quote">\n'
            f"{ctx_html}"
            f"    <p>{escape_xhtml(q.quote)}</p>\n"
            f'    <cite class="quote-author">— {escape_xhtml(q.username)}</cite>\n'
            "  </blockquote>"
        )
    quotes_section = (
        "\n<h3>Standout Voices</h3>\n" + "\n".join(quote_blocks) if quote_blocks else ""
    )

    body = (
        f"<h1>{escape_xhtml(cand.title)}</h1>\n"
        '<div class="meta-box">\n'
        f"  <div>{escape_xhtml(cand.domain)} · {escape_xhtml(created_date)} · "
        f"{cand.points:,} points · {cand.num_comments:,} comments · ~{read_mins} min read</div>\n"
        f'  <div class="meta-links">{links_html}</div>\n'
        "</div>\n"
        '<div class="badge-row">\n'
        f"  <div>{''.join(badges)}</div>\n"
        f'  <p class="verdict-reason">{escape_xhtml(synth.read_original_reason)}</p>\n'
        "</div>\n"
        f"<h2>{summary_heading}</h2>\n"
        f"{summary_paras}\n"
        "<h2>Hacker News Collective Wisdom</h2>\n"
        "<h3>Core Takeaways</h3>\n"
        "<ul>\n"
        f"{takeaways_html}\n"
        "</ul>\n"
        "<h3>Strongest Counterargument</h3>\n"
        f"<p>{escape_xhtml(synth.counterargument_steelman)}</p>"
        f"{quotes_section}"
    )
    return _wrap_xhtml(cand.title, body)


def build_epub(
    chapters: Sequence[ChapterRenderData],
    *,
    start_date: str,
    end_date: str,
    output_path: Path,
) -> ValidationReport:
    """Compile the anthology into an EPUB file and run strict Send-to-Kindle validation."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    book = epub.EpubBook()
    book.set_identifier(f"urn:hn-anthology:{start_date}:{end_date}")
    book.set_title("Timeless Hacker News")
    book.set_language("en")
    book.add_author("Hacker News Community (Compiled by HN Anthology)")

    css_item = epub.EpubItem(
        uid="style_anthology",
        file_name="styles/anthology.css",
        media_type="text/css",
        content=ANTHOLOGY_CSS.encode("utf-8"),
    )
    book.add_item(css_item)

    all_entries = [entry for ch in chapters for entry in ch.entries]
    fallback_count = sum(1 for e in all_entries if is_fallback_status(e.fetched.extraction_status))
    total_reading_mins = sum(estimate_entry_reading_minutes(e) for e in all_entries)
    total_reading_time = format_total_reading_time(total_reading_mins)

    cover_bytes = render_cover_png(
        start_date=start_date,
        end_date=end_date,
        total_entries=len(all_entries),
        total_reading_time=total_reading_time,
    )
    book.set_cover("cover.png", cover_bytes, create_page=False)

    title_item = epub.EpubHtml(
        title="Title Page",
        file_name="title.xhtml",
        lang="en",
    )
    title_item.content = _render_title_page(
        start_date=start_date,
        end_date=end_date,
        total_entries=len(all_entries),
        fallback_entries=fallback_count,
        total_reading_time=total_reading_time,
    )
    title_item.add_item(css_item)
    book.add_item(title_item)

    spine: list[object] = [title_item, "nav"]
    toc: list[object] = [epub.Link("title.xhtml", "Title Page", "title")]

    for ch in chapters:
        ch_file = f"chapter_{ch.chapter_number:02d}.xhtml"
        ch_title = f"Chapter {ch.chapter_number}: {ch.title}"
        ch_item = epub.EpubHtml(title=ch_title, file_name=ch_file, lang="en")
        ch_item.content = _render_chapter_page(ch)
        ch_item.add_item(css_item)
        book.add_item(ch_item)
        spine.append(ch_item)

        entry_links: list[object] = []
        for entry_data in ch.entries:
            sid = entry_data.candidate.story_id
            e_file = f"entry_{sid}.xhtml"
            e_item = epub.EpubHtml(
                title=sanitize_xml_text(entry_data.candidate.title),
                file_name=e_file,
                lang="en",
            )
            e_item.content = _render_entry_page(entry_data)
            e_item.add_item(css_item)
            book.add_item(e_item)
            spine.append(e_item)
            entry_links.append(
                epub.Link(e_file, sanitize_xml_text(entry_data.candidate.title), f"entry_{sid}")
            )

        toc.append((epub.Section(ch_title, ch_file), entry_links))

    book.toc = toc
    book.add_item(epub.EpubNcx())
    nav_item = epub.EpubNav()
    nav_item.add_item(css_item)
    book.add_item(nav_item)
    book.spine = spine

    epub.write_epub(str(output_path), book, {})
    return validate_epub(output_path)


def validate_epub(path: Path) -> ValidationReport:
    """Strictly validate ZIP structure, XML/XHTML well-formedness, internal links, and CSS."""
    if not path.exists():
        raise EpubValidationError(f"EPUB file does not exist: {path}")

    errors: list[str] = []
    xml_checked = 0
    css_checked = 0
    links_checked = 0

    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        name_set = set(names)

        if not names or names[0] != "mimetype":
            errors.append("First ZIP entry must be 'mimetype'")
        else:
            info = zf.getinfo("mimetype")
            if info.compress_type != zipfile.ZIP_STORED:
                errors.append("'mimetype' entry must be stored uncompressed (ZIP_STORED)")
            if zf.read("mimetype") != b"application/epub+zip":
                errors.append("'mimetype' content must be exactly b'application/epub+zip'")

        if "META-INF/container.xml" not in name_set:
            errors.append("Missing required 'META-INF/container.xml'")

        has_nav = any(n.endswith("nav.xhtml") for n in names)
        has_ncx = any(n.endswith("toc.ncx") for n in names)
        has_opf = any(n.endswith(".opf") for n in names)
        if not has_nav:
            errors.append("Missing required navigation document (nav.xhtml)")
        if not has_ncx:
            errors.append("Missing required NCX table of contents (toc.ncx)")
        if not has_opf:
            errors.append("Missing required OPF package document (*.opf)")

        strict_parser = etree.XMLParser(recover=False)

        for member in names:
            lower_m = member.lower()
            raw = zf.read(member)

            if lower_m.endswith(XML_EXTENSIONS):
                xml_checked += 1
                try:
                    root = etree.fromstring(raw, parser=strict_parser)
                except etree.XMLSyntaxError as exc:
                    errors.append(f"XML syntax error in {member}: {exc}")
                    continue

                base_dir = posixpath.dirname(member)
                for elem in root.iter():
                    for attr in ("href", "src"):
                        val = elem.get(attr)
                        if not val:
                            continue
                        parsed = urlsplit(val)
                        if parsed.scheme or val.startswith("#"):
                            continue
                        target_path = parsed.path
                        if not target_path:
                            continue
                        resolved = posixpath.normpath(posixpath.join(base_dir, target_path)).lstrip(
                            "/"
                        )
                        links_checked += 1
                        if resolved not in name_set:
                            errors.append(
                                f"Broken internal link in {member}: {attr}='{val}' "
                                f"(resolved '{resolved}' not in archive)"
                            )

            elif lower_m.endswith(".css"):
                css_checked += 1
                css_text = raw.decode("utf-8", errors="replace")
                match = FORBIDDEN_CSS_RE.search(css_text)
                if match:
                    errors.append(
                        f"Forbidden hardcoded color/background rule in {member}: '{match.group(0)}'"
                    )

    if errors:
        raise EpubValidationError("EPUB validation failed:\n- " + "\n- ".join(errors))

    return ValidationReport(
        path=path,
        xml_files_checked=xml_checked,
        css_files_checked=css_checked,
        internal_links_checked=links_checked,
        size_bytes=path.stat().st_size,
    )
