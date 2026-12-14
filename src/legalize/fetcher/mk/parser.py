"""LDBIS metadata and PDF text parsers."""

from __future__ import annotations

import io
import os
import re
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from legalize.fetcher.base import MetadataParser, TextParser
from legalize.fetcher.mk.client import canonical_identifier, parse_card
from legalize.models import Block, NormMetadata, NormStatus, Paragraph, Rank, Version


TABLE_ROW = re.compile(r"\| .* \|")
# How a law's lines become paragraphs, as render_body in legalize-mk/tools/build.py built the
# published corpus. A PDF line break is only wrapping, so lines join into one paragraph until a
# paragraph mark, an article heading, a heading in capitals or a line opening a numbered or
# lettered item. Without it every printed line was its own paragraph (5,481 of 5,544 laws).
ARTICLE_HEADING = re.compile(r"^(?:Член|Article|ARTICLE)\s+(\d+[а-я]?|[IVXL]+)\.?$")
ROMAN_HEADING = re.compile(r"^[IVX]+\s*[-.–]\s*\S")
NEW_PARAGRAPH = re.compile(r"^(\(\d+\)|\d+\.|[-–•]|„?[а-я]\)|\d+\))\s")
LOWERCASE = re.compile(r"[а-шa-z]")
UPPERCASE = re.compile(r"[А-ЯA-Z]")
HYPHENATED = re.compile(r"[а-яА-ЯѓЃќЌљЉњЊџЏѕЅa-zA-Z]-$")


def _joined_hyphens(lines: list[str]) -> list[str]:
    """Rejoin a word the typesetter hyphenated at a line end."""
    out: list[str] = []
    for line in lines:
        if out and HYPHENATED.search(out[-1]) and line[:1].islower():
            out[-1] = out[-1][:-1] + line
        else:
            out.append(line)
    return out


FOOTNOTE_STARS = re.compile(r"(?<!\\)\((\*+)\)")
_STAR_RUN = re.compile(r"(?<!\\)\*+")
_UNDER_RUN = re.compile(r"(?<!\\)_+")
_CYRILLIC_RE = re.compile(r"[а-шА-ШѓЃјЈќЌљЉњЊџЏѕЅ]")
_LATIN_RE = re.compile(r"[a-zA-ZëçËÇ]")
_GAZETTE_HEADER_RE = re.compile(
    r"Службен\s+весник\s+на\s+РС?М\s*,?\s*бр\.?\s*(\d+)\s+од\s+\d{1,2}\.\d{1,2}\.(\d{4})",
    re.I,
)
_TITLE_STOPWORDS = frozenset(
    {
        "закон",
        "законот",
        "изменување",
        "дополнување",
        "исправка",
        "исправки",
        "устав",
        "уставот",
        "уставен",
        "амандман",
        "амандмани",
        "пречистен",
        "текст",
        "република",
        "северна",
        "македонија",
        "македон",
        "влада",
        "владата",
        "собрание",
        "собранието",
        "ратификација",
        "договор",
        "договорот",
        "спогодба",
        "спогодбата",
        "протокол",
        "конвенција",
        "меѓу",
        "помеѓу",
        "основа",
        "член",
        "членот",
        "одредби",
        "општи",
        "посебни",
        "начин",
        "услови",
        "постапка",
        "систем",
        "службен",
        "весник",
        "година",
        "број",
        "законодавно",
        "правна",
        "комисија",
        "прогласување",
    }
)


def _escape_markdown_emphasis(text: str) -> str:
    """Escape unescaped ``*`` and ``_`` runs that CommonMark/GFM would render as italics or bold.

    EU transposition footnote markers ``(*)`` / ``(**)`` are always escaped; any other
    delimiter run in a paragraph or table block is escaped only when an opener precedes a
    closer (leaving harmless ``EUR_1``, ``5 * 10``, or a single blank ``_____`` untouched).
    """
    out = FOOTNOTE_STARS.sub(lambda m: "(" + r"\*" * len(m.group(1)) + ")", text)
    for pattern, char, forbid_intraword in ((_STAR_RUN, "*", False), (_UNDER_RUN, "_", True)):
        runs: list[re.Match[str]] = []
        first_opener: int | None = None
        last_closer: int | None = None
        for match in pattern.finditer(out):
            prev = out[match.start() - 1] if match.start() > 0 else " "
            nxt = out[match.end()] if match.end() < len(out) else " "
            if prev.isspace() and nxt.isspace():
                continue
            if forbid_intraword and prev.isalnum() and nxt.isalnum():
                continue
            idx = len(runs)
            runs.append(match)
            if not nxt.isspace() and first_opener is None:
                first_opener = idx
            if not prev.isspace():
                last_closer = idx
        if first_opener is not None and last_closer is not None and first_opener < last_closer:
            for match in reversed(runs):
                escaped = ("\\" + char) * (match.end() - match.start())
                out = out[: match.start()] + escaped + out[match.end() :]
    return out


def _title_stems(text: str) -> set[str]:
    words = re.findall(r"[а-шѓјќљњџѕ]{4,}", text.lower())
    return {w[:5] for w in words if w not in _TITLE_STOPWORDS}


def _normalize_issue(issue: str) -> str:
    parts = issue.strip().split("/", 1)
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{int(parts[0])}/{int(parts[1])}"
    return issue.strip()


def verify_extracted_text(
    paragraphs: list[Paragraph],
    metadata: NormMetadata,
    page1_raw: str = "",
) -> None:
    """Three-layer, law-independent check that an LDBIS PDF matches its Macedonian card.

    Layer 1: Opening body must be Macedonian Cyrillic (catches foreign-language PDFs and
    broken Latin-garbled embedded OCR, regardless of language).
    Layer 2: Printed Official Gazette issue/year on page 1 (when present) must match the
    card's ``gazette_issue``.
    Layer 3: When the body opens with an explicit law title or ``Во Законот за ...``
    clause, it must share at least one content stem with the card's title.
    """
    body = "\n\n".join(p.text for p in paragraphs if p.text).strip()
    if not body:
        return

    # Layer 1: Script sanity on opening 220 chars (skipping assembly header lines).
    head_for_script = re.sub(r"(?i)собрание на република[^\n]*", "", body[:600]).strip()
    sample = head_for_script[:220]
    cyr = len(_CYRILLIC_RE.findall(sample))
    lat = len(_LATIN_RE.findall(sample))
    if (cyr + lat) >= 40 and (cyr / (cyr + lat)) < 0.25:
        raise ValueError(
            f"LDBIS PDF for {metadata.identifier} is not Macedonian Cyrillic "
            f"(opening Cyrillic ratio {cyr / (cyr + lat):.0%})"
        )

    # Layer 2: Printed gazette issue/year on page 1 vs card gazette_issue.
    card_issue = dict(metadata.extra).get("gazette_issue", "")
    if page1_raw and card_issue:
        match = _GAZETTE_HEADER_RE.search(page1_raw[:400])
        if match:
            pdf_issue = f"{int(match.group(1))}/{int(match.group(2))}"
            if pdf_issue != _normalize_issue(card_issue):
                raise ValueError(
                    f"LDBIS PDF for {metadata.identifier} prints gazette issue {pdf_issue}, "
                    f"expected {card_issue}"
                )

    # Layer 3: Explicit body law heading vs card title (skip corrections/amendments/ratifications).
    title = metadata.title or ""
    if re.match(r"^(Исправк|Амандман|Устав)", title) or "ратификација" in title.lower():
        return
    head = "\n".join(
        f"## {p.text}" if p.css_class == "titulo" else p.text for p in paragraphs[:15]
    )[:1000]
    m_head = re.search(
        r"(?:^|\n)(?:З\s*А\s*К\s*О\s*Н\s*\n+)?##\s*(ЗАКОН\s+ЗА[^\n]+|ЗА\s+[^\n]+)", head
    )
    m_am = re.search(r"Во Законот за\s+([^(\n„]+)", head)
    candidates: list[str] = []
    if m_head:
        h = m_head.group(1)
        if not re.match(r"^ЗА\s+(ПРОГЛАСУВАЊЕ|РАТИФИКАЦИЈА)", h) and "ЗАКОНОДАВНО" not in h:
            candidates.append(h)
    if m_am:
        candidates.append(m_am.group(1))
    t_stems = _title_stems(title)
    b_stems = _title_stems(" ".join(candidates))
    if len(t_stems) >= 1 and len(b_stems) >= 2 and not (t_stems & b_stems):
        raise ValueError(
            f"LDBIS PDF for {metadata.identifier} appears to be a different law "
            f"(card {title!r} vs body {' '.join(candidates).strip()!r})"
        )


def _paragraphs(lines: list[str], paragraph_mark: str) -> list[Paragraph]:
    out: list[Paragraph] = []
    words: list[str] = []
    rows: list[str] = []
    after_heading = False

    def flush() -> None:
        if words:
            out.append(Paragraph(css_class="parrafo", text=" ".join(words)))
            words.clear()

    # A table's rows are one paragraph: the renderer puts a blank line between paragraphs,
    # which would end a pipe table after its first row. A paragraph mark ends a table, so two
    # tables in a row stay two. A row is "| cell | cell |" as with_tables writes it: OCR reads
    # a printed bracket as a bar ("|Option 3" in RM-2008-18-14566), and such a line is text.
    for line in [*_joined_hyphens(lines), paragraph_mark]:
        if TABLE_ROW.fullmatch(line):
            flush()
            rows.append(line)
            after_heading = False
            continue
        if rows:
            out.append(Paragraph(css_class="table", text="\n".join(rows)))
            rows = []
        if line == paragraph_mark:
            flush()
            continue
        capitals = not LOWERCASE.search(line) and UPPERCASE.search(line)
        if article := ARTICLE_HEADING.match(line):
            flush()
            out.append(Paragraph(css_class="articulo", text=article.group(0).rstrip(".")))
        # A title in capitals wraps onto the next line, which continues the heading above.
        elif (
            ROMAN_HEADING.match(line)
            or (capitals and len(line) > 3 and re.search(r"[А-ЯA-Z]{3}", line))
            or (capitals and after_heading)
        ):
            flush()
            if (
                after_heading
                and out
                and out[-1].css_class == "titulo"
                and not ROMAN_HEADING.match(line)
            ):
                out[-1] = Paragraph(css_class="titulo", text=f"{out[-1].text} {line}")
            else:
                out.append(Paragraph(css_class="titulo", text=line))
            after_heading = True
            continue
        else:
            if NEW_PARAGRAPH.match(line):
                flush()
            words.append(line)
        after_heading = False
    return [Paragraph(css_class=p.css_class, text=_escape_markdown_emphasis(p.text)) for p in out]


def _date(value: str) -> date:
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Invalid LDBIS date: {value!r}")


def _fix_ldbis_ocr_artifacts(text: str) -> str:
    """Apply the shared, vocabulary-checked LDBIS OCR cleanup to extracted text."""
    from legalize.fetcher.mk.ocr import fix_quote_artifacts

    return fix_quote_artifacts(text)


def _table_to_markdown(rows: list[list[str | None]]) -> str:
    """Render a non-empty pdfplumber table as a pipe table."""
    rows = [[re.sub(r"\s+", " ", cell or "").strip() for cell in row] for row in rows]
    rows = [row for row in rows if any(row)]
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    padded = [row + [""] * (width - len(row)) for row in rows]
    escaped = [[cell.replace("|", "\\|") for cell in row] for row in padded]
    separator = ["---"] * width
    lines = ["| " + " | ".join(escaped[0]) + " |", "| " + " | ".join(separator) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in escaped[1:])
    return _escape_markdown_emphasis("\n".join(lines))


class LDBISMetadataParser(MetadataParser):
    def parse(self, data: bytes, norm_id: str) -> NormMetadata:
        card = parse_card(data, norm_id)
        if not card["title"] or not card["publication_date"]:
            raise ValueError(f"LDBIS card {norm_id} lacks title or publication date")
        status = NormStatus.REPEALED if card["inactive"] else NormStatus.IN_FORCE
        identifier = canonical_identifier(card)
        year = card["publication_date"][-4:]
        issue = card["issue"] or ""
        gazette_issue = issue if "/" in issue else f"{issue}/{year}" if issue else ""
        extra_values = {
            "ldbis_id": card["id"],
            "institution": card["institution"],
            "gazette": card["gazette"],
            "gazette_issue": gazette_issue,
            "territory": card["territory"],
            "language": "mk",
            "in_force_date": _date(card["effective_date"]).isoformat()
            if card["effective_date"]
            else "",
            "applies_from": _date(card["applies_from"]).isoformat() if card["applies_from"] else "",
            "expiry_date": _date(card["expiry_date"]).isoformat() if card["expiry_date"] else "",
            "version": card["version"],
        }
        extra = tuple((key, value) for key, value in extra_values.items() if value)
        return NormMetadata(
            title=card["title"],
            short_title=card["title"],
            identifier=identifier,
            country="mk",
            rank=Rank(card["rank"] or "закон"),
            publication_date=_date(card["publication_date"]),
            status=status,
            department=card["institution"],
            source=card["source"],
            last_modified=_date(card["publication_date"]),
            extra=extra,
        )


class LDBISTextParser(TextParser):
    def parse_text(self, data: bytes, metadata: NormMetadata | None = None) -> list[Block]:
        try:
            import pdfplumber
        except ImportError as exc:
            raise RuntimeError("LDBIS PDF parsing requires the pipeline PDF dependencies") from exc
        paragraphs: list[Paragraph] = []
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for page in pdf.pages:
                text = page.extract_text(x_tolerance=2, y_tolerance=3) or ""
                # Keep LF and tab because they carry the PDF's line and cell
                # structure; strip the remaining C0/C1 controls.
                text = re.sub(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f]", "", text)
                text = _fix_ldbis_ocr_artifacts(text)
                for line in text.splitlines():
                    line = re.sub(r"\s+", " ", line).strip()
                    if line:
                        css_class = "articulo" if re.match(r"^Член\s+\d+\b", line) else "parrafo"
                        paragraphs.append(
                            Paragraph(css_class=css_class, text=_escape_markdown_emphasis(line))
                        )
                for table in page.find_tables():
                    table_markdown = _table_to_markdown(table.extract())
                    if table_markdown:
                        paragraphs.append(Paragraph(css_class="table", text=table_markdown))
        return self._blocks(paragraphs, metadata.publication_date if metadata else None)

    def parse_norm_text(self, data: bytes, norm_id: str, metadata: NormMetadata):
        """Run the reviewed full LDBIS OCR and cleanup path for a fetched norm."""
        from legalize.fetcher.mk.ocr import PARAGRAPH, parse_pdf

        cache_dir = Path(
            os.environ.get(
                "LEGALIZE_MK_OCR_CACHE",
                Path.home() / ".cache" / "legalize" / "mk-ocr",
            )
        )
        lines, details = parse_pdf(data, norm_id, metadata.title, cache_dir)
        lines = [_fix_ldbis_ocr_artifacts(line) for line in lines]
        paragraphs = _paragraphs(lines, PARAGRAPH)
        page1_raw = ""
        try:
            import pdfplumber

            with pdfplumber.open(io.BytesIO(data)) as pdf:
                if pdf.pages:
                    page1_raw = pdf.pages[0].extract_text() or ""
        except Exception:
            page1_raw = ""
        verify_extracted_text(paragraphs, metadata, page1_raw=page1_raw)

        if details["text_source"]:
            extra = dict(metadata.extra)
            extra["text_source"] = details["text_source"]
            if details["doubtful_pages"]:
                extra["ocr_doubtful_pages"] = tuple(details["doubtful_pages"])
            if details["unread_pages"]:
                extra["ocr_unread_pages"] = tuple(details["unread_pages"])
            metadata = replace(metadata, extra=tuple(extra.items()))
        return self._blocks(paragraphs, metadata.publication_date), metadata

    @staticmethod
    def _blocks(paragraphs: list[Paragraph], publication_date: date | None = None) -> list[Block]:
        if not paragraphs:
            return []
        # The version is dated by the card, never by a date read from the body, which may be a
        # deadline later than the act and would empty its commit.
        if publication_date is None:
            raise ValueError("LDBIS text has no card date; pass the card metadata to the parser")
        version = Version(
            norm_id="",
            publication_date=publication_date,
            effective_date=None,
            paragraphs=tuple(paragraphs),
        )
        return [Block(id="body", block_type="article", title="", versions=(version,))]
