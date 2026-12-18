"""HTTP client for the BOE open data API.

Rate limiting and retry come from :class:`HttpClient`; this adds the
conditional requests (ETag/Last-Modified) served out of FileCache.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from urllib.parse import urljoin

from lxml import html

from legalize.fetcher.base import HttpClient
from legalize.fetcher.es.config import BOEConfig
from legalize.fetcher.cache import FileCache

logger = logging.getLogger(__name__)


class BOEClient(HttpClient):
    """Client for the BOE open data API (https://www.boe.es/datosabiertos/)."""

    @classmethod
    def create(cls, country_config):
        """Create BOEClient from CountryConfig."""
        from legalize.fetcher.cache import FileCache

        source = country_config.source
        config = BOEConfig(
            base_url=source.get("base_url", BOEConfig.base_url),
            requests_per_second=source.get("requests_per_second", BOEConfig.requests_per_second),
            request_timeout=source.get("request_timeout", BOEConfig.request_timeout),
            max_retries=source.get("max_retries", BOEConfig.max_retries),
        )
        cache = FileCache(country_config.cache_dir)
        return cls(config, cache)

    def __init__(self, config: BOEConfig, cache: FileCache):
        super().__init__(
            base_url=config.base_url,
            user_agent=config.user_agent,
            request_timeout=config.request_timeout,
            max_retries=config.max_retries,
            requests_per_second=config.requests_per_second,
            extra_headers={"Accept": "application/xml"},
        )
        self._config = config
        self._cache = cache

    def _build_url(self, path: str) -> str:
        return f"{self._config.base_url}{path}"

    def _fetch(self, url: str, bypass_cache: bool = False) -> bytes:
        """Fetch with cache, rate limiting, and conditional requests."""
        # Try cache first
        if not bypass_cache:
            entry = self._cache.get(url)
            if entry is not None:
                logger.debug("Cache hit: %s", url)
                return entry.content

        # Conditional headers
        headers: dict[str, str] = {}
        if not bypass_cache:
            etag = self._cache.etag_for(url)
            if etag:
                headers["If-None-Match"] = etag
            last_modified = self._cache.last_modified_for(url)
            if last_modified:
                headers["If-Modified-Since"] = last_modified

        logger.info("GET %s", url)
        response = self._request("GET", url, headers=headers)

        # 304 Not Modified → return from cache
        if response.status_code == 304:
            entry = self._cache.get(url)
            if entry is not None:
                logger.debug("304 Not Modified, using cache: %s", url)
                return entry.content

        # Save to cache
        cache_headers = {}
        if "ETag" in response.headers:
            cache_headers["ETag"] = response.headers["ETag"]
        if "Last-Modified" in response.headers:
            cache_headers["Last-Modified"] = response.headers["Last-Modified"]

        self._cache.put(url, response.content, cache_headers)
        return response.content

    # ── Public endpoints ──

    def get_sumario(self, target_date: date) -> bytes:
        """Fetches the BOE daily summary for a date: /api/boe/sumario/{YYYYMMDD}."""
        path = f"/api/boe/sumario/{target_date.strftime('%Y%m%d')}"
        return self._fetch(self._build_url(path))

    def get_text(self, id_boe: str) -> bytes:
        """Fetches the consolidated text XML (implements LegislativeClient interface)."""
        return self.get_consolidated_text(id_boe)

    def get_consolidated_text(self, id_boe: str, bypass_cache: bool = False) -> bytes:
        """Fetches the consolidated text XML: /api/legislacion-consolidada/id/{id}/texto."""
        path = f"/api/legislacion-consolidada/id/{id_boe}/texto"
        return self._fetch(self._build_url(path), bypass_cache=bypass_cache)

    def get_updated(self, start: date, end: date) -> bytes:
        """Norms whose consolidated text the BOE updated in [start, end].

        ``/api/legislacion-consolidada?from=&to=`` filters on ``fecha_actualizacion``,
        i.e. when the BOE folded an amendment into the consolidated text — which is
        the only place the source states what actually changed. Never cached: the
        answer for a window keeps growing until the BOE finishes consolidating it.

        ``limit=-1`` is not optional: without it the BOE answers with the first 50
        and a 200, and a day it consolidates an omnibus law lists more than that.
        """
        path = (
            f"/api/legislacion-consolidada"
            f"?from={start.strftime('%Y%m%d')}&to={end.strftime('%Y%m%d')}&limit=-1"
        )
        return self._fetch(self._build_url(path), bypass_cache=True)

    def get_catalog(self, limit: int, offset: int) -> bytes:
        """One page of the consolidated catalogue.

        ``/api/legislacion-consolidada?limit=&offset=`` is the filterable
        catalogue endpoint this module's docstring said the BOE does not
        expose. It caps a page at 10,000 entries, so the whole catalogue —
        12,387 norms — is two requests, against the 14,926 daily summaries the
        sweep it replaces would have walked (#99).
        """
        path = f"/api/legislacion-consolidada?limit={limit}&offset={offset}"
        return self._fetch(self._build_url(path))

    def get_metadata(self, id_boe: str, bypass_cache: bool = False) -> bytes:
        """Fetches metadata for a norm: /api/legislacion-consolidada/id/{id}/metadatos."""
        path = f"/api/legislacion-consolidada/id/{id_boe}/metadatos"
        return self._fetch(self._build_url(path), bypass_cache=bypass_cache)

    def get_disposition_xml(
        self, id_boe: str, *, eli_url: str | None = None, html_fallback: bool = True
    ) -> bytes:
        """Fetch the full diary entry through its canonical ELI XML resource.

        Without an ELI, the default rebuilds a Sección I original from its HTML page.
        ``html_fallback=False`` takes the ``xml.php`` document the page links instead:
        a consolidated norm needs only the diary's metadata and analysis, and it can be
        a regional-gazette act (``DOGC-f``, ``DOCM-q``...) or a Sección III one, which
        have no ELI and are not Sección I originals.
        """
        if not eli_url or not eli_url.startswith("https://www.boe.es/eli/"):
            page = html.fromstring(
                self._fetch(f"https://www.boe.es/buscar/doc.php?id={id_boe}").decode("utf-8")
            )
            links = [urljoin("https://www.boe.es", href) for href in page.xpath("//a/@href")]
            eli_url = next(
                (url for url in links if url.startswith("https://www.boe.es/eli/")), None
            )
        if not eli_url and not html_fallback:
            xml_url = next((url for url in links if url.endswith(f"/xml.php?id={id_boe}")), None)
            if not xml_url:
                raise ValueError(f"{id_boe}: source page has neither ELI nor XML resource")
            return self._fetch(xml_url)
        if not eli_url:
            from legalize.fetcher.es.diary import ExcludedDiary, diary_xml_from_html

            title = " ".join(page.xpath("//title/text()")).removeprefix(id_boe).strip()
            departments = page.xpath(
                '//dt[normalize-space()="Departamento:"]/following-sibling::dd[1]/text()'
            )
            judicial = any(
                name.strip() in {"Tribunal Constitucional", "Tribunal Supremo"}
                for name in departments
            )
            ranks = {
                " ".join(node.text_content().split()).removeprefix("Rango: ")
                for node in page.xpath('//*[@id="analisis"]/ul[1]/li')
                if node.text_content().strip().startswith("Rango:")
            }
            if (
                (
                    judicial
                    and re.match(
                        r"(?:Sentencias?|Autos?|Cuesti[oó]n(?:es)?|Recursos?|Conflictos?|Impugnaci[oó]n(?:es)?|Providencias?)\b",
                        title,
                    )
                )
                or ranks & {"Sentencia", "Auto", "Providencia", "Corrección de errores"}
                or title.startswith("Corrección de")
            ):
                raise ExcludedDiary("judicial-or-correction", id_boe, title=title)
            if page.xpath('//*[@id="textoxslt"]'):
                return diary_xml_from_html(page, id_boe)
            raise ValueError(f"{id_boe}: source page has no ELI XML resource")
        eli_url = eli_url.rstrip("/").removesuffix("/dof")
        return self._fetch(eli_url + "/dof/spa/xml")

    def get_publication_date(self, id_boe: str) -> date:
        """The official gazette PDF path dates even judicial acts without an ELI URI."""
        page = html.fromstring(
            self._fetch(f"https://www.boe.es/buscar/doc.php?id={id_boe}").decode("utf-8")
        )
        pattern = re.compile(r"/boe/dias/(\d{4})/(\d{2})/(\d{2})/pdfs/[^/]+\.pdf$")
        dates = {
            date(*(int(value) for value in match.groups()))
            for href in page.xpath('//a[@title="Documento PDF de la publicación original"]/@href')
            if (match := pattern.search(href))
        }
        if len(dates) != 1:
            raise ValueError(f"{id_boe}: missing or ambiguous official publication date")
        return dates.pop()
