"""Country registry — dynamic dispatch for multi-country pipeline.

To add a new country:
1. Create fetcher/{code}/ with client.py, discovery.py, parser.py
2. Register the import paths in REGISTRY below

See adding-a-country/README.md for full walkthrough.
"""

from __future__ import annotations

import re

from typing import TYPE_CHECKING

from legalize.models import TextState

if TYPE_CHECKING:
    from legalize.fetcher.base import (
        LegislativeClient,
        MetadataParser,
        NormDiscovery,
        TextParser,
    )

# ─── Registry ───
# Each country maps to (module_path, class_name) for lazy imports.
# This avoids importing all country modules at startup.

# ─── Text state ───
# What each country's file bodies actually are (Legalize Format Spec v0.3).
#
# Countries absent from this map are POINT_IN_TIME: their body is the law as in
# force on the file's ``last_updated``. Only sources that cannot deliver that are
# listed, which is why adding a country here is a deliberate act and forgetting
# to is the safe failure. A parser may still override per norm via
# ``NormMetadata.text_state``.
#
# Changing a value here changes the published output of that country and requires
# reprocessing its repo — see CLAUDE.md, "Output format — FINAL". A country is
# declared here in the same PR that registers its fetcher, never before.

TEXT_STATE: dict[str, TextState] = {
    "ad": TextState.AS_ENACTED,  # BOPA publishes acts, never a consolidated text
    "de": TextState.CURRENT,  # gesetze-im-internet: current text, undated standangabe
    "dk": TextState.AS_ENACTED,  # Retsinformation: each act is its own document
    "eu": TextState.AS_ENACTED,  # Individual consolidated acts override this default.
    "gr": TextState.AS_ENACTED,  # each FEK A' issue is an atomic act
    "ie": TextState.AS_ENACTED,  # LRC snapshots and the Constitution override per version.
    # DRE consolidates 5,561 diplomas and publishes the other 159,000 as enacted.
    # The country default is the majority; the parser overrides the consolidated
    # ones back to POINT_IN_TIME per norm.
    "mk": TextState.AS_ENACTED,  # LDBIS links each enacted gazette version separately
    "pt": TextState.AS_ENACTED,
    # The BOE consolidates 12,387 norms and publishes everything else as
    # enacted — 78,908 acts of Sección I since 1979, counted by the source, so
    # ~5x the consolidated catalogue. The country default is the majority and
    # `fetcher/es/metadata.py` promotes the consolidated ones back per norm,
    # the exact mirror of `pt`.
    #
    # Invisible in today's output: the key is only written when the state is
    # not POINT_IN_TIME, so every consolidated file is byte-identical either
    # way. The choice is about which way it fails. A broken promotion shows up
    # as 12,387 files *gaining* a line; the other arrangement would publish
    # `point_in_time` — the spec's strongest claim — over an unamended 1979
    # text, in silence. Underclaiming is recoverable.
    "es": TextState.AS_ENACTED,
    "se": TextState.CURRENT,  # SFS gives one current text + an amendment register
    "uy": TextState.CURRENT,  # IMPO: consolidated text, single bootstrap point
}


# Countries whose ``publication_date`` is the date of the version in the file, not of
# the act. The identifier names the law and not one act, so two files under one name
# can never be two acts, and a changed date only means a newer version. This is a
# departure from the spec ("Original publication date"): the proper fix is writing
# the law's own date, which changes every file of the country and waits for its
# rebuild. Until then the guard against acts that share a file name (git_ops) must
# not fire for these, or it refuses every amendment to a law that has changed since.
VERSIONED_PUBLICATION_DATE: frozenset[str] = frozenset(
    {
        "nl",  # BWBR id names the law; publication_date is the toestand's inwerkingtreding
        # type/year/number is legislation.gov.uk's own id and cannot name two acts.
        # The parser now writes the act's date, but files published before it carry
        # a revision's date or a 1 January placeholder; their next version fixes it.
        "uk",
    }
)


def text_state_for(country_code: str) -> TextState:
    """Country default text state. Absent means POINT_IN_TIME (spec v0.3)."""
    return TEXT_STATE.get(country_code, TextState.POINT_IN_TIME)


# Corpora that escape the law's own numbering so Markdown cannot claim it.
#
# Sources publish a numbered legal paragraph as plain text — the BOE has no
# `<ol>` — so `3. El Estado…` reaches the file verbatim and every CommonMark
# reader treats it as an ordered-list item, takes the first number of the run
# as the start value and renumbers from there. Of the 391,038 runs `es`
# published, 167,666 (42.9 %) did not start at 1 or were not consecutive, in
# 9,396 of 12,299 files: `BOE-A-1882-6036` reads 10, 6, 7 in the source and
# displays 1, 2, 3.
#
# The escape rewrites every numbered paragraph in a file, so a country joins
# this set only when its corpus is re-emitted. Landing it on a daily instead
# would make the next reform of a law carry a whole-file reformat in its diff,
# which is what `diff_law` shows a reader. Measured share of files that move:
# es 86.2 %, ie 14.7 %, ar 9.3 %, pt 4.4 %, se 1.0 %, uy 1.5 %.
ESCAPES_LEGAL_NUMBERING: set[str] = {"es"}


def escapes_legal_numbering(country_code: str) -> bool:
    """Whether this corpus has been re-emitted with legal numbering escaped."""
    return country_code in ESCAPES_LEGAL_NUMBERING


# What the heading of an article looks like, per country. This is the one place
# a language belongs — a regex for "Artículo" cannot live in `transformer/`
# (CLAUDE.md), and a shared renderer has no business knowing the word.
#
# A country appears here once its own vocabulary has been measured against its
# published corpus, and only then does the engine emit structure counts for it.
# Guessing would be worse than the regex in `enrichment` that does the job
# today: Latvia and Romania scored 95 % and 86 % on coverage alone and were
# almost all false positives — regulation points and articles *cited from
# another law*.
#
# Measured for `es` on 73,341 article-level headings across 2,500 published
# files: 49,452 match (67.4 %). Everything it leaves out is a provision that is
# not an article — "Disposición final segunda", "Primero." — which is exactly
# the line between `article_count` and `provision_count`. The 710 headings that
# open with a bare number are annex sections, and stay out on purpose.
ARTICLE_HEADING: dict[str, re.Pattern[str]] = {
    # `\b` goes inside the first alternative only: after "art." the boundary
    # is between two non-word characters and never matches, which lost every
    # abbreviated heading — `Art. 384 bis.` is how the LECrim writes them.
    "es": re.compile(r"^\s*(?:art[íi]culos?\b|art\.)", re.IGNORECASE),
}


def article_heading_for(country_code: str) -> re.Pattern[str] | None:
    """None means the engine does not count this country's articles yet."""
    return ARTICLE_HEADING.get(country_code)


REGISTRY: dict[str, dict[str, tuple[str, str]]] = {
    "ad": {
        "client": ("legalize.fetcher.ad.client", "BOPAClient"),
        "discovery": ("legalize.fetcher.ad.discovery", "BOPADiscovery"),
        "text_parser": ("legalize.fetcher.ad.parser", "BOPATextParser"),
        "metadata_parser": ("legalize.fetcher.ad.parser", "BOPAMetadataParser"),
    },
    "ar": {
        "client": ("legalize.fetcher.ar.client", "InfoLEGClient"),
        "discovery": ("legalize.fetcher.ar.discovery", "InfoLEGDiscovery"),
        "text_parser": ("legalize.fetcher.ar.parser", "InfoLEGTextParser"),
        "metadata_parser": ("legalize.fetcher.ar.parser", "InfoLEGMetadataParser"),
    },
    "es": {
        "client": ("legalize.fetcher.es.client", "BOEClient"),
        "discovery": ("legalize.fetcher.es.discovery", "BOEDiscovery"),
        "text_parser": ("legalize.fetcher.es.parser", "BOETextParser"),
        "metadata_parser": ("legalize.fetcher.es.parser", "BOEMetadataParser"),
    },
    "fr": {
        "client": ("legalize.fetcher.fr.client", "LEGIClient"),
        "discovery": ("legalize.fetcher.fr.discovery", "LEGIDiscovery"),
        "text_parser": ("legalize.fetcher.fr.parser", "LEGITextParser"),
        "metadata_parser": ("legalize.fetcher.fr.parser", "LEGIMetadataParser"),
    },
    "se": {
        "client": ("legalize.fetcher.se.client", "SwedishClient"),
        "discovery": ("legalize.fetcher.se.discovery", "SwedishDiscovery"),
        "text_parser": ("legalize.fetcher.se.parser", "SwedishTextParser"),
        "metadata_parser": ("legalize.fetcher.se.parser", "SwedishMetadataParser"),
    },
    "at": {
        "client": ("legalize.fetcher.at.client", "RISClient"),
        "discovery": ("legalize.fetcher.at.discovery", "RISDiscovery"),
        "text_parser": ("legalize.fetcher.at.parser", "RISTextParser"),
        "metadata_parser": ("legalize.fetcher.at.parser", "RISMetadataParser"),
    },
    "de": {
        "client": ("legalize.fetcher.de.client", "GIIClient"),
        "discovery": ("legalize.fetcher.de.discovery", "GIIDiscovery"),
        "text_parser": ("legalize.fetcher.de.parser", "GIITextParser"),
        "metadata_parser": ("legalize.fetcher.de.parser", "GIIMetadataParser"),
    },
    "ee": {
        "client": ("legalize.fetcher.ee.client", "RTClient"),
        "discovery": ("legalize.fetcher.ee.discovery", "RTDiscovery"),
        "text_parser": ("legalize.fetcher.ee.parser", "RTTextParser"),
        "metadata_parser": ("legalize.fetcher.ee.parser", "RTMetadataParser"),
    },
    "cn": {
        "client": ("legalize.fetcher.cn.client", "CNClient"),
        "discovery": ("legalize.fetcher.cn.discovery", "CNDiscovery"),
        "text_parser": ("legalize.fetcher.cn.parser", "CNTextParser"),
        "metadata_parser": ("legalize.fetcher.cn.parser", "CNMetadataParser"),
    },
    "cl": {
        "client": ("legalize.fetcher.cl.client", "BCNClient"),
        "discovery": ("legalize.fetcher.cl.discovery", "BCNDiscovery"),
        "text_parser": ("legalize.fetcher.cl.parser", "CLTextParser"),
        "metadata_parser": ("legalize.fetcher.cl.parser", "CLMetadataParser"),
    },
    "co": {
        "client": ("legalize.fetcher.co.client", "SuinClient"),
        "discovery": ("legalize.fetcher.co.discovery", "SuinDiscovery"),
        "text_parser": ("legalize.fetcher.co.parser", "SuinTextParser"),
        "metadata_parser": ("legalize.fetcher.co.parser", "SuinMetadataParser"),
    },
    "lt": {
        "client": ("legalize.fetcher.lt.client", "TARClient"),
        "discovery": ("legalize.fetcher.lt.discovery", "TARDiscovery"),
        "text_parser": ("legalize.fetcher.lt.parser", "TARTextParser"),
        "metadata_parser": ("legalize.fetcher.lt.parser", "TARMetadataParser"),
    },
    "lu": {
        "client": ("legalize.fetcher.lu.client", "LegiluxClient"),
        "discovery": ("legalize.fetcher.lu.discovery", "LegiluxDiscovery"),
        "text_parser": ("legalize.fetcher.lu.parser", "LegiluxTextParser"),
        "metadata_parser": ("legalize.fetcher.lu.parser", "LegiluxMetadataParser"),
    },
    "pt": {
        "client": ("legalize.fetcher.pt.client", "DREClient"),
        "discovery": ("legalize.fetcher.pt.discovery", "DREDiscovery"),
        "text_parser": ("legalize.fetcher.pt.parser", "DRETextParser"),
        "metadata_parser": ("legalize.fetcher.pt.parser", "DREMetadataParser"),
    },
    "ro": {
        "client": ("legalize.fetcher.ro.client", "RoClient"),
        "discovery": ("legalize.fetcher.ro.discovery", "RoDiscovery"),
        "text_parser": ("legalize.fetcher.ro.parser", "RoTextParser"),
        "metadata_parser": ("legalize.fetcher.ro.parser", "RoMetadataParser"),
    },
    "uy": {
        "client": ("legalize.fetcher.uy.client", "IMPOClient"),
        "discovery": ("legalize.fetcher.uy.discovery", "IMPODiscovery"),
        "text_parser": ("legalize.fetcher.uy.parser", "IMPOTextParser"),
        "metadata_parser": ("legalize.fetcher.uy.parser", "IMPOMetadataParser"),
    },
    "lv": {
        "client": ("legalize.fetcher.lv.client", "LikumiClient"),
        "discovery": ("legalize.fetcher.lv.discovery", "LikumiDiscovery"),
        "text_parser": ("legalize.fetcher.lv.parser", "LikumiTextParser"),
        "metadata_parser": ("legalize.fetcher.lv.parser", "LikumiMetadataParser"),
    },
    "pl": {
        "client": ("legalize.fetcher.pl.client", "EliClient"),
        "discovery": ("legalize.fetcher.pl.discovery", "EliDiscovery"),
        "text_parser": ("legalize.fetcher.pl.parser", "EliTextParser"),
        "metadata_parser": ("legalize.fetcher.pl.parser", "EliMetadataParser"),
    },
    "gr": {
        "client": ("legalize.fetcher.gr.client", "GreekClient"),
        "discovery": ("legalize.fetcher.gr.discovery", "GreekDiscovery"),
        "text_parser": ("legalize.fetcher.gr.parser", "GreekTextParser"),
        "metadata_parser": ("legalize.fetcher.gr.parser", "GreekMetadataParser"),
    },
    "it": {
        "client": ("legalize.fetcher.it.client", "NormattivaClient"),
        "discovery": ("legalize.fetcher.it.discovery", "NormattivaDiscovery"),
        "text_parser": ("legalize.fetcher.it.parser", "NormattivaTextParser"),
        "metadata_parser": ("legalize.fetcher.it.parser", "NormattivaMetadataParser"),
    },
    "mk": {
        "client": ("legalize.fetcher.mk.client", "LDBISClient"),
        "discovery": ("legalize.fetcher.mk.discovery", "LDBISDiscovery"),
        "text_parser": ("legalize.fetcher.mk.parser", "LDBISTextParser"),
        "metadata_parser": ("legalize.fetcher.mk.parser", "LDBISMetadataParser"),
    },
    "nl": {
        "client": ("legalize.fetcher.nl.client", "BWBClient"),
        "discovery": ("legalize.fetcher.nl.discovery", "BWBDiscovery"),
        "text_parser": ("legalize.fetcher.nl.parser", "BWBTextParser"),
        "metadata_parser": ("legalize.fetcher.nl.parser", "BWBMetadataParser"),
    },
    "no": {
        "client": ("legalize.fetcher.no.client", "LovdataClient"),
        "discovery": ("legalize.fetcher.no.discovery", "LovdataDiscovery"),
        "text_parser": ("legalize.fetcher.no.parser", "LovdataTextParser"),
        "metadata_parser": ("legalize.fetcher.no.parser", "LovdataMetadataParser"),
    },
    "be": {
        "client": ("legalize.fetcher.be.client", "JustelClient"),
        "discovery": ("legalize.fetcher.be.discovery", "JustelDiscovery"),
        "text_parser": ("legalize.fetcher.be.parser", "JustelTextParser"),
        "metadata_parser": ("legalize.fetcher.be.parser", "JustelMetadataParser"),
    },
    "cz": {
        "client": ("legalize.fetcher.cz.client", "ESbirkaClient"),
        "discovery": ("legalize.fetcher.cz.discovery", "ESbirkaDiscovery"),
        "text_parser": ("legalize.fetcher.cz.parser", "ESbirkaTextParser"),
        "metadata_parser": ("legalize.fetcher.cz.parser", "ESbirkaMetadataParser"),
    },
    "fi": {
        "client": ("legalize.fetcher.fi.client", "FinlexClient"),
        "discovery": ("legalize.fetcher.fi.discovery", "FinlexDiscovery"),
        "text_parser": ("legalize.fetcher.fi.parser", "FinlexTextParser"),
        "metadata_parser": ("legalize.fetcher.fi.parser", "FinlexMetadataParser"),
    },
    "ie": {
        "client": ("legalize.fetcher.ie.client", "ISBClient"),
        "discovery": ("legalize.fetcher.ie.discovery", "ISBDiscovery"),
        "text_parser": ("legalize.fetcher.ie.parser", "ISBTextParser"),
        "metadata_parser": ("legalize.fetcher.ie.parser", "ISBMetadataParser"),
    },
    "ua": {
        "client": ("legalize.fetcher.ua.client", "RadaClient"),
        "discovery": ("legalize.fetcher.ua.discovery", "RadaDiscovery"),
        "text_parser": ("legalize.fetcher.ua.parser", "RadaTextParser"),
        "metadata_parser": ("legalize.fetcher.ua.parser", "RadaMetadataParser"),
    },
    "dk": {
        "client": ("legalize.fetcher.dk.client", "RetsinformationClient"),
        "discovery": ("legalize.fetcher.dk.discovery", "RetsinformationDiscovery"),
        "text_parser": ("legalize.fetcher.dk.parser", "DanishTextParser"),
        "metadata_parser": ("legalize.fetcher.dk.parser", "DanishMetadataParser"),
    },
    "sk": {
        "client": ("legalize.fetcher.sk.client", "SlovLexClient"),
        "discovery": ("legalize.fetcher.sk.discovery", "SlovLexDiscovery"),
        "text_parser": ("legalize.fetcher.sk.parser", "SlovLexTextParser"),
        "metadata_parser": ("legalize.fetcher.sk.parser", "SlovLexMetadataParser"),
    },
    "eu": {
        "client": ("legalize.fetcher.eu.client", "EURLexClient"),
        "discovery": ("legalize.fetcher.eu.discovery", "EURLexDiscovery"),
        "text_parser": ("legalize.fetcher.eu.parser", "EURLexTextParser"),
        "metadata_parser": ("legalize.fetcher.eu.parser", "EURLexMetadataParser"),
    },
    "li": {
        "client": ("legalize.fetcher.li.client", "LilexClient"),
        "discovery": ("legalize.fetcher.li.discovery", "LilexDiscovery"),
        "text_parser": ("legalize.fetcher.li.parser", "LilexTextParser"),
        "metadata_parser": ("legalize.fetcher.li.parser", "LilexMetadataParser"),
    },
    "ch": {
        "client": ("legalize.fetcher.ch.client", "FedlexClient"),
        "discovery": ("legalize.fetcher.ch.discovery", "FedlexDiscovery"),
        "text_parser": ("legalize.fetcher.ch.parser", "FedlexTextParser"),
        "metadata_parser": ("legalize.fetcher.ch.parser", "FedlexMetadataParser"),
    },
    "uk": {
        "client": ("legalize.fetcher.uk.client", "LegislationGovUkClient"),
        "discovery": ("legalize.fetcher.uk.discovery", "LegislationGovUkDiscovery"),
        "text_parser": ("legalize.fetcher.uk.parser", "UKTextParser"),
        "metadata_parser": ("legalize.fetcher.uk.parser", "UKMetadataParser"),
    },
    "us": {
        "client": ("legalize.fetcher.us.client", "OLRCClient"),
        "discovery": ("legalize.fetcher.us.discovery", "USDiscovery"),
        "text_parser": ("legalize.fetcher.us.parser", "USTextParser"),
        "metadata_parser": ("legalize.fetcher.us.parser", "USMetadataParser"),
    },
    # To add a new country:
    # 1. Create fetcher/{code}/ with client.py, discovery.py, parser.py
    # 2. Register here
    # See adding-a-country/README.md
}


def _import_class(module_path: str, class_name: str):
    """Lazy import a class by module path and name."""
    from importlib import import_module

    module = import_module(module_path)
    return getattr(module, class_name)


def _get(country_code: str, component: str):
    """Get a component class for a country."""
    if country_code not in REGISTRY:
        available = ", ".join(sorted(REGISTRY.keys()))
        raise ValueError(f"Country '{country_code}' not registered. Available: {available}")
    if component not in REGISTRY[country_code]:
        raise ValueError(f"Component '{component}' not registered for country '{country_code}'")
    module_path, class_name = REGISTRY[country_code][component]
    return _import_class(module_path, class_name)


def supported_countries() -> list[str]:
    """List of registered country codes."""
    return sorted(REGISTRY.keys())


def get_client_class(country_code: str) -> type[LegislativeClient]:
    return _get(country_code, "client")


def get_discovery_class(country_code: str) -> type[NormDiscovery]:
    return _get(country_code, "discovery")


def get_text_parser(country_code: str) -> TextParser:
    return _get(country_code, "text_parser")()


def get_metadata_parser(country_code: str) -> MetadataParser:
    return _get(country_code, "metadata_parser")()
