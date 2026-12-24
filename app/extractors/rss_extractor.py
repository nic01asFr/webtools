"""
Extracteur RSS/Atom - premier palier, avant tout usage de navigateur ou d'IA.

Un flux RSS est une voie de syndication publiee par le site lui-meme :
son usage n'a aucune ambiguite de legitimite (contrairement au contournement
de protections anti-bot), et il est plus rapide, moins cher et souvent plus
fiable que le rendu navigateur pour les pages de listing/section.
"""

import asyncio
import html
import logging
import re
import httpx
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse

from app.api.models import WebResult
from app.extractors.http_fetcher import HONEST_UA, FetchedPage
from app.utils.url_safety import Resolver, UnsafeURLError, safe_request_hooks

logger = logging.getLogger(__name__)

# Chemins de flux les plus courants, testes dans cet ordre
COMMON_FEED_PATHS = ["/feed", "/rss", "/rss.xml", "/feed/rss", "/?feed=rss2", "/atom.xml"]

# Un flux est un index : au-dela, il est abandonne. Six sont lus ensemble, a des
# adresses que la page choisit.
MAX_FEED_BYTES = 5 * 1024 * 1024

# Flux declares par une page : au plus autant de requetes.
MAX_DECLARED_FEEDS = 3
_LINK_TAG = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_FEED_TYPE = re.compile(r"application/(?:rss|atom)\+xml", re.IGNORECASE)
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


class RssExtractor:
    """Detecte et exploite un flux RSS/Atom pour une page de type listing/section."""

    async def try_extract(
        self,
        url: str,
        timeout: float = 10,
        *,
        page: FetchedPage | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
    ) -> WebResult | None:
        """
        Tente de trouver et d'exploiter un flux RSS pour le site de `url`.
        Retourne None si aucun flux exploitable n'est trouve (pas une erreur :
        c'est un palier optionnel, l'appelant doit alors passer au palier suivant).

        `page` : reponse deja lue de `url`. Si c'est un flux, il est exploite
        sans autre requete ; si c'est une page qui declare ses flux, seuls
        ceux-la sont essayes ; sinon, les chemins usuels, tous ensemble.

        Une requete (ou une redirection) vers une adresse interne est refusee
        et traitee comme l'absence de flux.
        `transport` et `resolver` sont injectables pour tester sans reseau.
        """
        if page is not None and page.is_text:
            items = self._items_of(page.content_type, page.data)
            if items:
                return self._build_result(url, url, items)

        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        candidates = self._declared_feeds(page) or [urljoin(base, p) for p in COMMON_FEED_PATHS]

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=timeout,
            headers={"User-Agent": HONEST_UA},
            transport=transport,
            event_hooks=safe_request_hooks(resolver),
        ) as client:
            found = await asyncio.gather(*(self._fetch_feed(client, c, timeout) for c in candidates))
        for feed_url, items in zip(candidates, found):
            if items:
                logger.info(f"Flux RSS trouve et exploite: {feed_url} ({len(items)} entrees)")
                return self._build_result(url, feed_url, items)
        return None

    @staticmethod
    def _declared_feeds(page: FetchedPage | None) -> list[str]:
        """Flux declares par la page (`<link rel="alternate" type="application/rss+xml">`)."""
        if page is None or not page.is_text:
            return []
        head = page.data[:200_000].decode("utf-8", errors="replace")
        feeds = []
        for tag in _LINK_TAG.findall(head):
            href = _HREF.search(tag)
            if _FEED_TYPE.search(tag) and href:
                feeds.append(urljoin(page.url, html.unescape(href.group(1))))
        return feeds[:MAX_DECLARED_FEEDS]

    async def _fetch_feed(
        self, client: httpx.AsyncClient, feed_url: str, budget_s: float
    ) -> list[dict]:
        """Entrees du flux ; vide s'il est absent, demesure ou plus lent que `budget_s`."""
        data = bytearray()
        try:
            async with asyncio.timeout(budget_s), client.stream("GET", feed_url) as resp:
                if resp.status_code != 200:
                    return []
                content_type = resp.headers.get("content-type", "")
                async for chunk in resp.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_FEED_BYTES:
                        logger.info(f"Flux RSS trop volumineux, ignore: {feed_url}")
                        return []
        except UnsafeURLError as e:
            logger.warning(f"Flux RSS ignore (SSRF) {feed_url}: {e}")
            return []
        except Exception as e:  # noqa: BLE001 - palier optionnel
            logger.debug(f"Flux RSS illisible {feed_url}: {e}")
            return []
        return self._items_of(content_type, bytes(data))

    def _items_of(self, content_type: str, data: bytes) -> list[dict]:
        if "xml" not in content_type.replace("xhtml+xml", "") and not data.lstrip()[:5] == b"<?xml":
            return []
        return self._parse_feed(data)

    def _parse_feed(self, xml_text: str | bytes) -> list[dict]:
        """Parse un flux RSS 2.0 ou Atom en une liste d'items simplifies."""
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []

        items = []

        # RSS 2.0 : <rss><channel><item>...
        for item in root.findall(".//item")[:30]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            description = (item.findtext("description") or "").strip()
            if title:
                items.append({"title": title, "link": link, "date": pub_date, "description": description})

        # Atom : <feed><entry>...
        if not items:
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            for entry in root.findall(".//atom:entry", ns)[:30]:
                title = (entry.findtext("atom:title", namespaces=ns) or "").strip()
                link_el = entry.find("atom:link", ns)
                link = link_el.get("href") if link_el is not None else ""
                pub_date = (entry.findtext("atom:updated", namespaces=ns) or "").strip()
                summary = (entry.findtext("atom:summary", namespaces=ns) or "").strip()
                if title:
                    items.append({"title": title, "link": link, "date": pub_date, "description": summary})

        return items

    def _build_result(self, original_url: str, feed_url: str, items: list[dict]) -> WebResult:
        lines = []
        for it in items:
            line = f"- {it['title']}"
            if it.get("date"):
                line += f" ({it['date']})"
            if it.get("description"):
                desc = it["description"][:200].replace("\n", " ")
                line += f"\n  {desc}"
            lines.append(line)

        content = "\n\n".join(lines)

        return WebResult.from_success(
            url=original_url,
            content_type="rss_feed",
            title=f"Flux RSS ({len(items)} entrees)",
            content=content,
            metadata={
                "extraction_method": "rss_feed",
                "feed_url": feed_url,
                "items_count": len(items),
                "items_raw": items,
            }
        )
