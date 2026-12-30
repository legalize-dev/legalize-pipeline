"""Parser for BOE consolidated legislation XML.

Converts the XML from endpoint /api/legislacion-consolidada/id/{id}/texto
into domain data models (Block, Version, Reform).

This parser is Spain-specific (it walks BOE's <bloque>/<version>/<p> schema)
but the module path is kept here so pre-existing callers keep working.
Peer countries use their own fetcher/<cc>/parser.py.

Refactored 2026-04-22 (research/RESEARCH-ES-v2.md):
- Per-tag dispatch (no more findall("p") that dropped tables/lists/images)
- Rich inline extractor (sup/sub/a-href/br preserved)
- Images linked to BOE CDN as Markdown image references (policy §11)
- nota_pie retained as styled paragraphs (no longer silently dropped)
- UTF-8 + control-char hygiene
- Recover-mode XML parser (BOE occasionally ships ill-formed disposiciones)
"""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from dataclasses import replace
from datetime import date

from lxml import etree

from legalize.fetcher._tables import render_table
from legalize.fetcher._text import clean as _clean_bytes
from legalize.models import Block, Paragraph, Reform, Version

logger = logging.getLogger(__name__)

BOE_BASE = "https://www.boe.es"

# The BOE's own id, and the autonomous gazettes it cross-references with the
# same anchor shape: BON (Navarra), BORM (Murcia), DOGC (Catalunya), and the
# rest. 49 of 3,869 anchors carried one and lost their link (#106).
_BOE_ID_RE = re.compile(r"\b[A-Z]{2,6}-[A-Za-z]-\d{4}-\d+\b")

# Viewer chrome, rather than legislative text.
_STRIP_CLASSES = {
    # The BOE viewer's "Información relacionada" box heading. Nothing but the
    # label ever appears under it, and it was reaching the corpus as a bare
    # paragraph reading "Información relacionada".
    "inforel",
}


def _parse_date(date_str: str | None) -> date | None:
    """Converts YYYYMMDD → date. Handles BOE's indefinite-validity sentinel 99999999."""
    if not date_str or date_str.strip() in ("", "99999999"):
        return None
    try:
        parsed = date(int(date_str[:4]), int(date_str[4:6]), int(date_str[6:8]))
        if parsed.year > 2100:
            return None
        return parsed
    except ValueError:
        logger.debug("Could not parse date: %s", date_str)
        return None


# ─────────────────────────────────────────────
# Inline text extraction
# ─────────────────────────────────────────────


def _inline_markup(text: str, opening: str, closing: str) -> str:
    """Keep word separators outside markup, including wrappers containing only whitespace."""
    if not text.strip():
        return " " if text else ""
    leading = " " if text[0].isspace() else ""
    trailing = " " if text[-1].isspace() else ""
    return f"{leading}{opening}{text.strip()}{closing}{trailing}"


def _extract_inline(element: etree._Element) -> str:
    """Extract the text of an element preserving inline formatting.

    Handles:
    - <b>, <strong>           -> **text**
    - <i>, <em>               -> *text*
    - <sup>                   -> <sup>text</sup>  (HTML passthrough)
    - <sub>                   -> <sub>text</sub>  (HTML passthrough)
    - <br>                    -> two spaces + newline (Markdown hard break)
    - <a href="...">          -> [text](url)
    - <a class="refPost|refAnt" referencia="BOE-A-...">
                              -> [text](https://www.boe.es/buscar/doc.php?id=BOE-A-...)
    - <span>, <font>, others  -> transparent passthrough
    """
    parts: list[str] = []

    if element.text:
        parts.append(element.text)

    for child in element:
        if not isinstance(child.tag, str):
            continue
        tag = etree.QName(child.tag).localname

        if tag in ("b", "strong", "i", "em"):
            marker = "**" if tag in ("b", "strong") else "*"
            parts.append(_inline_markup(_extract_inline(child), marker, marker))
        elif tag in {"sup", "sub"}:
            parts.append(_inline_markup(_extract_inline(child), f"<{tag}>", f"</{tag}>"))
        elif tag == "br":
            parts.append("  \n")
        elif tag == "a":
            inner = _extract_inline(child)
            href = child.get("href") or ""
            ref = child.get("referencia") or ""
            # Normalise relative/anchor hrefs
            if href.startswith("/"):
                href = f"{BOE_BASE}{href}"
            elif href.startswith("#"):
                href = ""
            # Derive href from explicit `referencia` attribute
            if not href and ref.startswith("BOE-"):
                href = f"{BOE_BASE}/buscar/doc.php?id={ref}"
            # Fallback: BOE uses <a class="refPost">Ref. BOE-A-YYYY-NN</a>
            # with NO href and NO referencia attribute — scrape the ID from
            # the anchor text so cross-refs still work.
            if not href:
                m = _BOE_ID_RE.search(inner)
                if m:
                    href = f"{BOE_BASE}/buscar/doc.php?id={m.group(0)}"
            if href:
                parts.append(_inline_markup(inner, "[", f"]({href})"))
            else:
                parts.append(inner)
        elif tag == "img":
            alt = child.get("alt") or ""
            src = child.get("src") or ""
            if src:
                if src.startswith("/"):
                    src = f"{BOE_BASE}{src}"
                parts.append(f"![{alt}]({src})")
        else:
            inner = _extract_inline(child)
            if inner:
                if tag in {"p", "div", "tr", "td", "th"}:
                    inner = " " + inner + " "
                parts.append(inner)

        if child.tail:
            parts.append(child.tail)

    return "".join(parts)


def _cell_text(cell: etree._Element) -> str:
    """Preserve cell text, inline markup and tails in document order."""
    return _extract_inline(cell).strip()


# ─────────────────────────────────────────────
# Paragraph-level dispatch
# ─────────────────────────────────────────────


def _image_paragraph(img: etree._Element) -> Paragraph | None:
    alt = img.get("alt") or ""
    src = img.get("src") or ""
    if not src:
        return None
    if src.startswith("/"):
        src = f"{BOE_BASE}{src}"
    text = f"![{alt}]({src})"
    return Paragraph(css_class="image", text=text)


def _table_paragraph(table: etree._Element) -> Paragraph | None:
    if table.find(".//table") is not None:
        # Pipe tables cannot represent a table inside a cell without losing its grid.
        table = deepcopy(table)
        allowed = {
            "table",
            "colgroup",
            "col",
            "thead",
            "tbody",
            "tfoot",
            "tr",
            "th",
            "td",
            "caption",
            "p",
            "span",
            "b",
            "strong",
            "i",
            "em",
            "sup",
            "sub",
            "br",
            "a",
            "img",
        }
        for node in table.iter():
            if node.tag not in allowed:
                raise ValueError(f"Unsupported nested-table element: {node.tag}")
            for key in list(node.attrib):
                if key not in {"rowspan", "colspan", "href", "src", "alt"}:
                    del node.attrib[key]
            for key in ("href", "src"):
                value = node.get(key)
                if value and value.startswith("/"):
                    node.set(key, BOE_BASE + value)
                elif value and not value.startswith(("https://", "http://", "#")):
                    del node.attrib[key]
            if node.text and not node.text.strip():
                node.text = None
            if node.tail and not node.tail.strip():
                node.tail = None
        return Paragraph(
            css_class="table",
            text=etree.tostring(table, encoding="unicode", method="html", with_tail=False),
        )
    md = render_table(table, _cell_text)
    if not md:
        return None
    return Paragraph(css_class="table", text=md)


def _list_paragraphs(list_el: etree._Element, ordered: bool) -> list[Paragraph]:
    """Render an <ol>/<ul> into a sequence of list_item paragraphs."""
    out: list[Paragraph] = []
    i = 1
    for li in list_el:
        if not isinstance(li.tag, str):
            continue
        tag = etree.QName(li.tag).localname
        if tag != "li":
            continue
        text = _extract_inline(li).strip()
        if not text:
            continue
        prefix = f"{i}. " if ordered else "- "
        out.append(Paragraph(css_class="list_item", text=prefix + text))
        i += 1
    return out


def _parse_blockquote(bq_el: etree._Element) -> list[Paragraph]:
    """Render a <blockquote> (child of <version>) as a list of Paragraphs.

    BOE uses <blockquote> to wrap two kinds of content:
    - nota_pie footnotes (the legislative audit trail for a given block)
    - quoted amending text (verbatim prior wording of the block being modified)

    For footnotes we let the normal nota_pie CSS mapping (`> <small>`) do its
    thing. For quoted amending text (p class="parrafo" / "parrafo_2" /
    "sangrado*" inside a blockquote) we force a `> ` prefix on the rendered
    text so the quotation marker survives into Markdown.
    """
    WRAP_CLASSES = {
        "parrafo",
        "parrafo_2",
        "parrafo_3",
        "sangrado",
        "sangrado_2",
        "sangrado_articulo",
        "",
    }
    out: list[Paragraph] = []
    for inner_el in bq_el:
        if not isinstance(inner_el.tag, str):
            continue
        inner_tag = etree.QName(inner_el.tag).localname
        if inner_tag == "p":
            p = _parse_p(inner_el)
            if p is None:
                continue
            if p.css_class in WRAP_CLASSES:
                # Prefix with `> ` so it renders as a Markdown blockquote.
                p = replace(p, css_class="cita")
            out.append(p)
        elif inner_tag == "table":
            t = _table_paragraph(inner_el)
            if t is not None:
                out.append(t)
        elif inner_tag == "blockquote":
            # Nested blockquotes (rare). Flatten.
            out.extend(_parse_blockquote(inner_el))
        elif inner_tag == "ol":
            out.extend(_list_paragraphs(inner_el, ordered=True))
        elif inner_tag == "ul":
            out.extend(_list_paragraphs(inner_el, ordered=False))
    expiry = _parse_date(bq_el.get("caduca"))
    if expiry:
        out = [
            replace(p, expiry_date=min(p.expiry_date, expiry) if p.expiry_date else expiry)
            for p in out
        ]
    return out


def _parse_p(p_el: etree._Element) -> Paragraph | None:
    """Turn one <p> element into a Paragraph (or None if it should be dropped)."""
    css = (p_el.get("class") or "").strip()

    # Image-only paragraphs — many BOE laws emit <p class="imagen"><img .../></p>
    if css in ("imagen", "imagen_girada"):
        img = p_el.find("img")
        if img is not None:
            return _image_paragraph(img)

    if css in _STRIP_CLASSES:
        return None
    if css in {"cabeza_tabla", "cuerpo_tabla_izq", "cuerpo_tabla_centro", "cuerpo_tabla_der"}:
        css = "parrafo"

    text = _extract_inline(p_el).strip()
    if not text:
        return None

    return Paragraph(css_class=css, text=text, expiry_date=_parse_date(p_el.get("caduca")))


# ─────────────────────────────────────────────
# Main parse
# ─────────────────────────────────────────────


def parse_text_xml(xml_data: bytes | str) -> list[Block]:
    """Parse the BOE consolidated text XML and return a list of Block."""
    if isinstance(xml_data, str):
        xml_bytes = xml_data.encode("utf-8")
    else:
        xml_bytes = xml_data

    text = _clean_bytes(xml_bytes)
    parser = etree.XMLParser(recover=True, huge_tree=True, remove_blank_text=False)
    root = etree.fromstring(text.encode("utf-8"), parser=parser)

    blocks: list[Block] = []

    for block_el in root.iter("bloque"):
        versions: list[Version] = []

        for version_el in block_el.findall("version"):
            paragraphs: list[Paragraph] = []

            for child in version_el:
                if not isinstance(child.tag, str):
                    continue
                tag = etree.QName(child.tag).localname

                if tag == "p":
                    p = _parse_p(child)
                    if p is not None:
                        paragraphs.append(p)
                elif tag == "table":
                    t = _table_paragraph(child)
                    if t is not None:
                        paragraphs.append(t)
                elif tag == "ol":
                    paragraphs.extend(_list_paragraphs(child, ordered=True))
                elif tag == "ul":
                    paragraphs.extend(_list_paragraphs(child, ordered=False))
                elif tag == "img":
                    ip = _image_paragraph(child)
                    if ip is not None:
                        paragraphs.append(ip)
                elif tag == "pre":
                    paragraphs.append(Paragraph(css_class="pre", text=_extract_inline(child)))
                elif tag == "blockquote":
                    paragraphs.extend(_parse_blockquote(child))
                else:
                    logger.debug(
                        "unhandled element <%s> inside version %s",
                        tag,
                        version_el.get("id_norma", "?"),
                    )

            fecha_pub = version_el.get("fecha_publicacion", "")
            fecha_vig = version_el.get("fecha_vigencia", "")

            if not fecha_pub:
                continue

            parsed_pub = _parse_date(fecha_pub)
            if parsed_pub is None:
                continue

            # None when the source is silent, not a copy of the publication date.
            parsed_vig = _parse_date(fecha_vig)

            versions.append(
                Version(
                    norm_id=version_el.get("id_norma", ""),
                    publication_date=parsed_pub,
                    effective_date=parsed_vig,
                    paragraphs=tuple(paragraphs),
                )
            )

        blocks.append(
            Block(
                id=block_el.get("id", ""),
                block_type=block_el.get("tipo", ""),
                title=block_el.get("titulo", ""),
                versions=tuple(versions),
                expiry_date=_parse_date(block_el.get("fecha_caducidad")),
            )
        )

    return blocks


# ─────────────────────────────────────────────
# Reform extraction
# ─────────────────────────────────────────────


def extract_reforms(blocks: list[Block]) -> list[Reform]:
    reform_map: dict[tuple[date, str], list[str]] = {}
    for block in blocks:
        for version in block.versions:
            key = (version.publication_date, version.norm_id)
            if key not in reform_map:
                reform_map[key] = []
            reform_map[key].append(block.id)

    return [
        Reform(date=reform_date, norm_id=norm_id, affected_blocks=tuple(block_ids))
        for (reform_date, norm_id), block_ids in sorted(reform_map.items())
    ]


def get_block_at_date(
    block: Block, target_date: date, *, latest_published: bool = False
) -> Version | None:
    """The version of this block in force on ``target_date``.

    Selected by the date the version took effect, not the date its amendment
    was published — the spec defines point-in-time text as "the law as in
    force", and for Spain those differ on 88.6 % of norms. A source that
    declares no date in force falls back to publication, so a corpus whose two
    dates always agree renders byte-for-byte as before.

    ``latest_published`` is for a source that rewrites the whole block in every
    version, which is what the BOE does: among the versions already in force, the
    one published last is the text, even if an older one was due to start later.
    """
    applicable = [
        v
        for v in block.versions
        if v.in_force_from <= target_date and not v.superseded_before_commencement
    ]
    if block.expiry_date and block.expiry_date <= target_date:
        # The source says the unit is gone by this date. Where it materialises
        # the repeal it emits one more version reading "(Derogado)", and that
        # one still answers; where it does not, the block has nothing left to
        # say and the last live text is not it. 622 of 9,723 sampled ES blocks
        # (6.4 %) were being published as current law on that path — 378 of
        # them in one file (#106).
        applicable = [v for v in applicable if v.in_force_from >= block.expiry_date]
    if not applicable:
        return None
    if latest_published:
        return max(applicable, key=lambda v: (v.publication_date, v.in_force_from))
    return max(applicable, key=lambda v: (v.in_force_from, v.publication_date))


# ─────────────────────────────────────────────
# Stage B: /diario_boe/xml.php parser
# ─────────────────────────────────────────────
