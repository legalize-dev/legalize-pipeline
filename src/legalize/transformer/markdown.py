"""Markdown generation from legislative blocks.

Converts the Block/Version/Paragraph structure from BOE XML
into Markdown that mirrors the legal hierarchy.

Refactored 2026-04-22 (research/RESEARCH-ES-v2.md):
- Full CSS-class map covering libro/parte/titulo/cap/seccion/subseccion/
  articulo/anexo/apendice/disposiciones/firmas
- Blockquote rendering for cita/cita_con_pleca family
- Sangrado paragraphs keep their indentation level
- Dedicated pass-through for "table" and "image" CSS classes emitted by
  the XML parser when it meets a <table> or <img> element
- nota_pie rendered as an indented styled paragraph so the legislative
  audit trail survives
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import date
from typing import Callable

from legalize.countries import escapes_legal_numbering, text_state_for
from legalize.models import Block, NormMetadata, Paragraph, TextState
from legalize.transformer.frontmatter import render_frontmatter
from legalize.transformer.structure import count_structure
from legalize.transformer.xml_parser import get_block_at_date

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# CSS class → Markdown mapping
# ─────────────────────────────────────────────

_SIMPLE_CSS_MAP: dict[str, Callable[[str], str]] = {
    # --- structural headings (no pair) ---
    "libro_num": lambda t: f"# {t}\n",
    "parte_num": lambda t: f"# {t}\n",
    "libro": lambda t: f"# {t}\n",
    "libro_tit": lambda t: f"# {t}\n",
    "parte": lambda t: f"# {t}\n",
    "parte_tit": lambda t: f"# {t}\n",
    "titulo": lambda t: f"## {t}\n",
    "capitulo": lambda t: f"### {t}\n",
    "titulo_tit": lambda t: f"## {t}\n",
    "capitulo_tit": lambda t: f"### {t}\n",
    "seccion": lambda t: f"#### {t}\n",
    "seccion_tit": lambda t: f"#### {t}\n",
    "subseccion": lambda t: f"##### {t}\n",
    "subseccion_tit": lambda t: f"##### {t}\n",
    "articulo": lambda t: f"###### {t}\n",
    "anexo": lambda t: f"### {t}\n",
    "anexo_num": lambda t: f"## {t}\n",
    "anexo_tit": lambda t: f"## {t}\n",
    "apendice": lambda t: f"### {t}\n",
    "apendice_num": lambda t: f"## {t}\n",
    "apendice_tit": lambda t: f"## {t}\n",
    "disp_num": lambda t: f"## {t}\n",
    "disp_tit": lambda t: f"## {t}\n",
    # --- legacy / pseudo-centred headings ---
    "centro_redonda": lambda t: f"### {t}\n",
    "centro_negrita": lambda t: f"# {t}\n",
    "centro_cursiva": lambda t: f"### *{t}*\n",
    # --- emphasis / indent helpers ---
    "cita": lambda t: f"> {t}\n",
    "cita_con_pleca": lambda t: f"> {t}\n",
    "cita_ley": lambda t: f"> {t}\n",
    "cita_art": lambda t: f"> {t}\n",
    "sangrado": lambda t: f"{t}\n",
    "sangrado_2": lambda t: f"{t}\n",
    "sangrado_articulo": lambda t: f"{t}\n",
    # --- editorial notes: the BOE talking about the act, not the act ---
    # Rendered as quoted small text so a reader can tell them from the law.
    # `siempreSeVe` is the status banner ("Norma derogada, con efectos de…"),
    # `textoCompleto` the consolidation's provenance ("Incluye las correcciones
    # de errores publicadas en…"). Both were being published as plain
    # paragraphs at the top of the body, where they read as the act's own
    # opening words.
    "nota_pie": lambda t: f"> <small>{t}</small>\n",
    "nota_pie_2": lambda t: f"> <small>{t}</small>\n",
    "siempreSeVe": lambda t: f"> <small>{t}</small>\n",
    "textoCompleto": lambda t: f"> <small>{t}</small>\n",
    # `publicado` marks content the BOE chose not to reproduce:
    # "[ Omitido el “Formulario normalizado 1 - ES” (7 págs.) ]". A reader has
    # to be able to tell that from a paragraph of the act.
    "publicado": lambda t: f"> <small>{t}</small>\n",
    # --- signatories ---
    "firma_rey": lambda t: f"**{t}**\n",
    "firma_ministro": lambda t: f"**{t}**\n",
    "firma": lambda t: f"**{t}**\n",
    # --- synthetic classes emitted by the XML parser ---
    "image": lambda t: f"{t}\n",
    "list_item": lambda t: f"{t}\n",
    "legal_quote": lambda t: f"{t}\n",
    "pre": lambda t: f"```\n{t}\n```\n",
    # --- generic fallbacks used by non-ES parsers (kept for back-compat) ---
    "h1": lambda t: f"# {t}\n",
    "h2": lambda t: f"## {t}\n",
    "h3": lambda t: f"### {t}\n",
    "h4": lambda t: f"#### {t}\n",
    "h5": lambda t: f"##### {t}\n",
    "h6": lambda t: f"###### {t}\n",
    "signature": lambda t: f"**{t}**\n",
    "preamble": lambda t: f"{t}\n",
    "formula": lambda t: f"{t}\n",
    "list": lambda t: f"{t}\n",
    "quote": lambda t: f"> {t}\n",
    "num": lambda t: f"{t}\n",
    # --- rendered tables pass through verbatim ---
    "table": lambda t: f"{t}\n",
    "table_row": lambda t: f"{t}\n",
}

# ─────────────────────────────────────────────
# Text-state notice (Legalize Format Spec v0.3)
# ─────────────────────────────────────────────

# Static on purpose: byte-identical in every file and every commit of a country.
# Everything that changes when an amendment lands — the date, the amending act —
# lives in the frontmatter, so the body of one of these files is written once at
# bootstrap and never rewritten. A count here ("amended 95 times") would be wrong
# on every later commit as soon as an older amendment is backfilled.
_NOTICES: dict[TextState, str] = {
    TextState.AS_ENACTED: (
        "> **This is the law as enacted. Amendments are not incorporated below — each one is\n"
        "> a separate file in this repository and a commit in this file's history.**\n"
    ),
    TextState.CURRENT: (
        "> **This file always contains the latest consolidated text published by the source.\n"
        "> It is not the text as it stood on the date of any given commit.**\n"
    ),
}


# Paired classes: num + tit merge into one heading.
_PAIRED_CLASSES: dict[str, tuple[str, str]] = {
    "libro_num": ("libro_tit", "#"),
    "parte_num": ("parte_tit", "#"),
    "titulo_num": ("titulo_tit", "##"),
    "capitulo_num": ("capitulo_tit", "###"),
    "seccion_num": ("seccion_tit", "####"),
    "subseccion_num": ("subseccion_tit", "#####"),
    "anexo_num": ("anexo_tit", "##"),
    "apendice_num": ("apendice_tit", "##"),
    "disp_num": ("disp_tit", "##"),
}


#: Where "this act declares nothing" stops being plausible. Measured on the
#: published corpus: of the 73 files with no heading at all, the median holds
#: 11 paragraphs and 26 hold 20 or more — and 9 of those 26 were losing real
#: `capitulo` headings to an unmapped class.
_STRUCTURELESS_PARAGRAPHS = 20

#: What the sources send for a plain paragraph. They have no formatter because
#: they need none, so they are not "unmapped" and must not be reported as such:
#: they are 208 of the 246 unmapped-class reports over a 105-law sample, which
#: is enough noise to bury the three that matter.
_BODY_CLASSES = frozenset({"parrafo", "parrafo_2", "abs", ""})

#: Reported once per process, not per paragraph: a run over a corpus hits the
#: same unmapped class thousands of times and the point is the name, not the
#: count.
_UNMAPPED_SEEN: set[str] = set()

# A body line CommonMark would read as an ordered-list item: "3. " or "3) ".
_ORDERED_LIST_MARKER = re.compile(r"^(\d{1,9})([.)])(\s)")


def render_paragraphs(
    paragraphs: list[Paragraph] | tuple[Paragraph, ...],
    escape_numbering: bool = False,
) -> str:
    """Convert a list of paragraphs to Markdown.

    ``escape_numbering`` protects the law's own numbering from the renderer;
    see ``countries.ESCAPES_LEGAL_NUMBERING`` for why it is per country.
    """
    lines: list[str] = []
    plist = list(paragraphs)
    i = 0

    while i < len(plist):
        p = plist[i]
        css = p.css_class
        text = p.text

        # Paired class: <num> + <tit> → one heading
        if css in _PAIRED_CLASSES:
            tit_class, prefix = _PAIRED_CLASSES[css]
            if i + 1 < len(plist) and plist[i + 1].css_class == tit_class:
                lines.append(f"{prefix} {text}. {plist[i + 1].text}")
                lines.append("")
                i += 2
                continue
            lines.append(f"{prefix} {text}")
            lines.append("")
            i += 1
            continue

        formatter = _SIMPLE_CSS_MAP.get(css)
        if formatter is not None:
            rendered = formatter(text).rstrip("\n")
            if rendered:
                # Explicit legal quote fragments share a CommonMark container.
                # An unquoted blank line closes it and turns later nested list
                # entries into code blocks. Other countries' quote classes keep
                # their existing byte-for-byte rendering.
                if css == "legal_quote" and i and plist[i - 1].css_class == "legal_quote":
                    previous = re.match(r"^([ \t]*>)(?: |$)", lines[-2].splitlines()[-1])
                    current = re.match(r"^([ \t]*>)(?: |$)", rendered)
                    if previous and current and previous[1] == current[1]:
                        lines[-1] = current[1]
                lines.append(rendered)
                lines.append("")
        else:
            # Unknown class — default to plain paragraph, and say so once. A
            # class nobody mapped is the quiet half of every structure defect
            # in this corpus: `capitulo` was falling through to prose and took
            # the five section headings of `BOE-A-2022-1453` with it, in a file
            # of 510 paragraphs that reported no structure at all.
            if css not in _BODY_CLASSES and css not in _UNMAPPED_SEEN:
                _UNMAPPED_SEEN.add(css)
                logger.warning("unmapped paragraph class %r — rendered as body text", css)
            lines.append(_escape_numbering(text) if escape_numbering else text)
            lines.append("")

        i += 1

    return "\n".join(lines)


def _escape_numbering(text: str) -> str:
    """Keep "3. El Estado…" from being renumbered as list item 1.

    Only the marker is escaped, so the character the source published is what
    a reader sees. A paragraph the source itself sent as a list item never
    reaches here — those carry their own class and their own formatter.
    """
    return _ORDERED_LIST_MARKER.sub(r"\1\\\2\3", text, count=1)


def render_norm_at_date(
    metadata: NormMetadata,
    blocks: list[Block] | tuple[Block, ...],
    target_date: date,
    include_all: bool = False,
    source_id: str | None = None,
    effective_date: date | None = None,
) -> str:
    """Generate the complete Markdown for a norm at a given point in time."""
    if (
        metadata.country == "es"
        and metadata.text_state is TextState.POINT_IN_TIME
        and source_id is not None
    ):
        publication_date = target_date
        if effective_date is not None:
            target_date = max(target_date, effective_date)
        # Keep earlier effective stages, but leave later same-day publications to their own event.
        blocks = [
            replace(
                block,
                versions=tuple(
                    v
                    for v in block.versions
                    if v.publication_date <= publication_date
                    or max(v.in_force_from, v.publication_date) < target_date
                ),
            )
            for block in blocks
        ]
        if effective_date is None:
            target_date = max(
                (v.in_force_from for block in blocks for v in block.versions),
                default=target_date,
            )

    selected = []
    for block in blocks:
        if metadata.country in {"eu", "ie"}:
            applicable = [
                v
                for v in block.versions
                if v.in_force_from <= target_date
                and not (
                    metadata.country == "ie"
                    and source_id is not None
                    and v.norm_id.startswith("revised-")
                    and v.in_force_from == target_date
                )
            ]
            version = (
                max(
                    applicable,
                    key=lambda v: (
                        v.in_force_from,
                        metadata.country == "ie" and v.norm_id != metadata.identifier,
                    ),
                )
                if applicable
                else None
            )
            version = next(
                (
                    v
                    for v in block.versions
                    if v.norm_id == source_id
                    and (v.in_force_from == target_date or v.publication_date == target_date)
                ),
                version,
            )
        else:
            version = get_block_at_date(
                block, target_date, latest_published=metadata.country == "es"
            )
        if version is not None:
            version = replace(
                version,
                paragraphs=tuple(
                    p
                    for p in version.paragraphs
                    if p.expiry_date is None or target_date < p.expiry_date
                ),
            )
        selected.append(version)

    # ``include_all`` used to fill every unresolved block from its earliest
    # *future* version, one block at a time, so a bootstrap commit dated 1985
    # carried articles written in 2015: the LOPJ shipped with `Artículo 4 bis`
    # on European Union law eight years before Spain joined the EEC. 2,553
    # files and 20,523 headings in `es` alone (#106).
    #
    # The fallback is what keeps a norm whose versions all post-date its own
    # enactment from rendering as an empty file — Austria's ABGB went from 12
    # to 759 sections on it (9705ecb) — so it is kept, but only for that: when
    # the whole render would otherwise be empty. Measured on `es`: 0 of 8,758.
    if include_all and not any(selected):
        selected = [
            min(block.versions, key=lambda v: v.in_force_from) if block.versions else None
            for block in blocks
        ]

    states = {v.text_state for v in selected if v is not None and v.text_state is not None}
    sources = {v.source for v in selected if v is not None and v.source}
    if len(states) > 1 or len(sources) > 1:
        raise ValueError(
            f"{metadata.identifier}: selected blocks disagree on their source or text state"
        )
    if states or sources:
        metadata = replace(
            metadata,
            text_state=next(iter(states), metadata.text_state),
            source=next(iter(sources), metadata.source),
        )
    warnings = list(
        dict.fromkeys(v.source_warning for v in selected if v is not None and v.source_warning)
    )
    if warnings or metadata.country == "ie":
        extra = dict(metadata.extra)
        # A source defect belongs to its snapshot, not every version of the law.
        extra.pop("source_warning", None)
        if warnings:
            extra["source_warning"] = " ".join(warnings)
        metadata = replace(metadata, extra=tuple(extra.items()))

    # The date the law reads as. The spec defines it as "the date this version
    # took effect", which is a property of what ended up in the file, not of
    # the day the run happened (#106).
    in_force = [v.in_force_from for v in selected if v is not None]
    structure = count_structure(
        metadata.country, [p for v in selected if v is not None for p in v.paragraphs]
    )
    if structure is not None and structure.headings == 0:
        # Not a gate. 73 of the 12,299 published files legitimately have no
        # structure — a 1945 Orden, a Resolución that is prose — and refusing
        # them would lose real law. But a long act with nothing declared is
        # how the pre-2005 gazette XML fails: `BOE-A-1993-15903` has 482
        # paragraphs, every one of them `parrafo`, and `Artículo 1.` as prose.
        paragraphs = sum(len(v.paragraphs) for v in selected if v is not None)
        if paragraphs >= _STRUCTURELESS_PARAGRAPHS:
            logger.warning(
                "%s: %d paragraphs and no declared structure", metadata.identifier, paragraphs
            )

    parts: list[str] = []
    version_date = max(in_force) if in_force else target_date
    if metadata.country == "es" and metadata.text_state is TextState.POINT_IN_TIME:
        undated = [
            block.id
            for block, version in zip(blocks, selected, strict=True)
            if version is not None and version.effective_date is None
        ]
        if undated:
            # SPEC requires an absent date, not publication substituted for unknown commencement.
            metadata = replace(
                metadata,
                extra=metadata.extra + (("effective_date_unknown_blocks", ", ".join(undated)),),
            )
            version_date = None
    if metadata.country == "es" and metadata.text_state is TextState.AS_ENACTED:
        version_date = target_date
    # An as-enacted body is dated the day it was enacted at every commit, so the
    # newest date in force is the enactment's. The spec dates an as_enacted file by
    # its most recent amendment recorded, which is the commit's own date. Portugal's
    # as-published diplomas take the state from the country default, not the norm.
    if (
        metadata.country == "pt"
        and (metadata.text_state or text_state_for("pt")) is TextState.AS_ENACTED
    ):
        version_date = target_date
    if metadata.country == "ie" and metadata.text_state is not TextState.POINT_IN_TIME:
        version_date = target_date
    if metadata.country == "mk":
        # As enacted: last_updated is the date of the latest amendment recorded (SPEC §text_state).
        version_date = target_date
    parts.append(render_frontmatter(metadata, version_date, structure))

    title = metadata.title.rstrip(". ").strip()
    parts.append(f"# {title}\n\n")

    notice = _NOTICES.get(metadata.text_state or text_state_for(metadata.country))
    if notice:
        parts.append(f"{notice}\n")
    if source_warning := dict(metadata.extra).get("source_warning"):
        parts.append(f"> **Incomplete source:** {source_warning}\n\n")

    for version in selected:
        if version is None:
            continue

        md = render_paragraphs(
            version.paragraphs, escape_numbering=escapes_legal_numbering(metadata.country)
        )
        if md.strip():
            parts.append(md)
            if not md.endswith("\n\n"):
                parts.append("\n")

    return "".join(parts).rstrip("\n") + "\n"
