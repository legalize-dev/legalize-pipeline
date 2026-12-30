"""BOE-specific text and metadata parsers.

Wraps the existing xml_parser.py and metadata.py modules
behind the abstract TextParser and MetadataParser interfaces.
"""

from __future__ import annotations

from typing import Any
from dataclasses import replace
from datetime import date, timedelta
import re

from legalize.fetcher.base import MetadataParser, TextParser
from legalize.models import Block, NormMetadata, Reform, TextState

_MONTHS = "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()
_PLANNED = re.compile(r"entra en vigor el (\d{1,2}) de (" + "|".join(_MONTHS) + r") de (\d{4})")


def _mark_superseded_wording(block: Block) -> Block:
    """Require the BOE's later expired quotation to prove which wording stayed operative."""
    versions = list(block.versions)
    for index in range(1, len(versions) - 1):
        previous, projected, successor = versions[index - 1 : index + 2]
        if (
            projected.effective_date is not None
            or not previous.effective_date
            or not successor.effective_date
        ):
            continue
        planned = {
            date(int(year), _MONTHS.index(month) + 1, int(day))
            for paragraph in projected.paragraphs
            if projected.norm_id in paragraph.text
            and "redacción de este artículo" in paragraph.text
            for day, month, year in _PLANNED.findall(paragraph.text)
        }
        if len(planned) != 1 or successor.publication_date >= next(iter(planned)):
            continue
        notes = " ".join(p.text for p in successor.paragraphs)
        if projected.norm_id not in notes or "en la redacción dada" not in notes:
            continue
        quoted = []
        copying = False
        for paragraph in successor.paragraphs:
            if paragraph.expiry_date != successor.effective_date:
                continue
            if paragraph.text.strip() == "Redacción anterior:":
                copying = True
            elif copying:
                quoted.append(paragraph.text)
        old = " ".join(p.text for p in previous.paragraphs if p.css_class.startswith("parrafo"))
        quoted_text = " ".join(" ".join(quoted).split()).strip(' "“”«»')
        if old and quoted_text == " ".join(old.split()):
            versions[index] = replace(projected, superseded_before_commencement=True)
    return replace(block, versions=tuple(versions))


def extract_reforms(blocks: list[Block] | tuple[Block, ...]) -> list[Reform]:
    """Keep each commencement stage without changing the official publication date."""
    stages = {}
    superseded = set()
    for block in blocks:
        for version in block.versions:
            key = (version.publication_date, version.norm_id, version.effective_date)
            stages.setdefault(key, set()).add(block.id)
            if version.superseded_before_commencement:
                superseded.add(key)
    return [
        Reform(
            published,
            source,
            tuple(sorted(ids)),
            effective_date=effective,
            change_note=(
                "The BOE's later version confirms that projected wording was superseded before commencement; the preceding operative wording is retained."
                if (published, source, effective) in superseded
                else ""
            ),
        )
        for (published, source, effective), ids in sorted(
            stages.items(),
            key=lambda item: (
                max(item[0][0], item[0][2] or item[0][0]),
                item[0][0],
                item[0][1],
                item[0][2] or item[0][0],
            ),
        )
    ]


def hold_pending(
    metadata: NormMetadata,
    blocks: tuple[Block, ...] | list[Block],
    reforms: tuple[Reform, ...] | list[Reform],
    as_of: date,
) -> tuple[tuple[Block, ...], tuple[Reform, ...], tuple[Reform, ...]]:
    """Set apart the amendments that are published and start after tomorrow.

    Returns the blocks without their wording, the other reforms, and the pending
    ones. A pending reform is committed without touching the text, so HEAD stays
    the law in force; the daily commits its wording when its day comes.

    Tomorrow counts as in force because most amendments start the day after they
    are published and would need two commits each. It has to be the same line for
    all: two acts that start on one day must enter in one run, in order. The act's
    own original text is never pending: it is published whole from the start.
    """
    if metadata.text_state is not TextState.POINT_IN_TIME:
        return tuple(blocks), tuple(reforms), ()

    def pending(act: str, effective: date | None) -> bool:
        return (
            act != metadata.identifier
            and effective is not None
            and effective > as_of + timedelta(days=1)
        )

    held = tuple(r for r in reforms if pending(r.norm_id, r.effective_date))
    return (
        tuple(
            replace(
                block,
                versions=tuple(
                    v for v in block.versions if not pending(v.norm_id, v.effective_date)
                ),
            )
            for block in blocks
        ),
        tuple(r for r in reforms if r not in held),
        held,
    )


class BOETextParser(TextParser):
    """Parse BOE consolidated text XML into Block objects."""

    def parse_text(self, data: bytes) -> list[Any]:
        from legalize.transformer.xml_parser import parse_text_xml

        return [_mark_superseded_wording(block) for block in parse_text_xml(data)]

    def extract_reforms(self, data: bytes) -> list[Reform]:
        return extract_reforms(self.parse_text(data))


class BOEMetadataParser(MetadataParser):
    """Parse BOE metadata XML into NormMetadata."""

    def parse(self, data: bytes, norm_id: str) -> NormMetadata:
        from legalize.fetcher.es.metadata import parse_metadata

        return parse_metadata(data, norm_id)
