"""Tests for the Austrian RIS parser."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from legalize.countries import get_metadata_parser, get_text_parser
from legalize.fetcher.at.parser import RISMetadataParser, RISTextParser
from legalize.models import NormStatus, NormMetadata
from legalize.transformer.slug import norm_to_filepath

FIXTURES = Path(__file__).parent / "fixtures"


def _norm_header(nor_id: str, ikra: str, akra: str, title: str = "Testgesetz") -> dict:
    """Build one RIS API Norm (header) record."""
    return {
        "Data": {
            "Metadaten": {
                "Allgemein": {"Geaendert": "2026-01-01"},
                "Bundesrecht": {
                    "Kurztitel": title,
                    "Titel": title,
                    "Eli": f"https://www.ris.bka.gv.at/eli/bgbl/{nor_id}",
                    "BrKons": {
                        "Dokumenttyp": "Norm",
                        "Typ": "G",
                        "Inkrafttretensdatum": ikra,
                        "Ausserkrafttretensdatum": akra,
                        "StammnormPublikationsorgan": "BGBl. Nr.",
                        "StammnormBgblnummer": "1/1900",
                        "GesamteRechtsvorschriftUrl": f"https://ris.bka.gv.at/{nor_id}",
                        "Gesetzesnummer": "10001699",
                    },
                },
            }
        }
    }


def _ris_metadata_response(refs: list[dict]) -> bytes:
    return json.dumps(
        {
            "OgdSearchResult": {
                "OgdDocumentResults": {"OgdDocumentReference": refs},
            }
        }
    ).encode("utf-8")


class TestRISTextParser:
    def setup_method(self):
        self.parser = RISTextParser()

    def test_parse_nor_xml(self):
        xml = (FIXTURES / "ris-nor-NOR12030057.xml").read_bytes()
        blocks = self.parser.parse_text(xml)
        assert len(blocks) == 1
        block = blocks[0]
        assert block.id == "NOR12030057"
        assert "§ 1" in block.title
        assert len(block.versions) == 1

    def test_version_has_paragraphs(self):
        xml = (FIXTURES / "ris-nor-NOR12030057.xml").read_bytes()
        blocks = self.parser.parse_text(xml)
        version = blocks[0].versions[0]
        assert len(version.paragraphs) > 0

    def test_version_date(self):
        xml = (FIXTURES / "ris-nor-NOR12030057.xml").read_bytes()
        blocks = self.parser.parse_text(xml)
        version = blocks[0].versions[0]
        assert version.publication_date == date(1975, 1, 17)

    def test_extract_reforms_returns_list(self):
        xml = (FIXTURES / "ris-nor-NOR12030057.xml").read_bytes()
        reforms = self.parser.extract_reforms(xml)
        assert isinstance(reforms, list)


class TestRISMetadataParser:
    def setup_method(self):
        self.parser = RISMetadataParser()

    def test_parse_metadata(self):
        json_data = (FIXTURES / "ris-metadata-10002333.json").read_bytes()
        meta = self.parser.parse(json_data, "10002333")
        assert isinstance(meta, NormMetadata)
        assert meta.country == "at"
        assert meta.identifier == "AT-10002333"

    def test_rank(self):
        json_data = (FIXTURES / "ris-metadata-10002333.json").read_bytes()
        meta = self.parser.parse(json_data, "10002333")
        assert str(meta.rank) == "verordnung"

    def test_short_title(self):
        json_data = (FIXTURES / "ris-metadata-10002333.json").read_bytes()
        meta = self.parser.parse(json_data, "10002333")
        assert "Produktdeklaration" in meta.short_title

    def test_repealed_status(self):
        json_data = (FIXTURES / "ris-metadata-10002333.json").read_bytes()
        meta = self.parser.parse(json_data, "10002333")
        assert meta.status == NormStatus.REPEALED

    def test_superseded_first_norm_header_is_in_force(self):
        """A reissued header's Außerkrafttreten is not a repeal of the law.

        ZPO shape: 1898 header superseded in 2004, 2005 header in force.
        Status must come from the current header, publication from the first.
        """
        refs = [
            _norm_header("NOR11001721", "1898-01-01", "2004-12-31", "Alte Fassung"),
            _norm_header("NOR30004070", "2005-01-01", "", "Aktuelle Fassung"),
        ]
        meta = self.parser.parse(_ris_metadata_response(refs), "10001699")

        assert meta.status == NormStatus.IN_FORCE
        assert dict(meta.extra).get("repeal_date") is None
        assert meta.publication_date == date(1898, 1, 1)
        assert meta.title == "Aktuelle Fassung"

    def test_repealed_uses_current_norm_header_repeal_date(self):
        refs = [
            _norm_header("NOR1", "1990-01-01", "2000-01-01", "Alte Fassung"),
            _norm_header("NOR2", "2000-01-01", "2010-05-01", "Letzte Fassung"),
        ]
        meta = self.parser.parse(_ris_metadata_response(refs), "10001699")

        assert meta.status == NormStatus.REPEALED
        assert dict(meta.extra)["repeal_date"] == "2010-05-01"
        assert meta.publication_date == date(1990, 1, 1)
        assert meta.title == "Letzte Fassung"


class TestCountriesDispatch:
    def test_get_text_parser_at(self):
        parser = get_text_parser("at")
        assert isinstance(parser, RISTextParser)

    def test_get_metadata_parser_at(self):
        parser = get_metadata_parser("at")
        assert isinstance(parser, RISMetadataParser)


class TestSlugAustria:
    def test_norm_path(self):
        meta = NormMetadata(
            title="Test",
            short_title="Test",
            identifier="AT-10002333",
            country="at",
            rank="verordnung",
            publication_date=date(1975, 1, 17),
            status=NormStatus.IN_FORCE,
            department="BKA",
            source="https://ris.bka.gv.at",
        )
        assert norm_to_filepath(meta) == "at/AT-10002333.md"
