"""Read public Bing search RSS for personal use. Never fetch linked pages."""

import json
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

HOST = "www.bing.com"


class _RSSBuilder(ElementTree.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("Unexpected DTD in Bing RSS")


def search(query: str) -> str:
    if not 1 <= len(query.strip()) <= 500:
        raise ValueError("web_search requires a public query (1-500 characters)")
    conn = HTTPSConnection(HOST, timeout=8)
    try:
        path = "/search?" + urlencode({"format": "rss", "q": query.strip()})
        conn.request("GET", path, headers={"User-Agent": "Entity/1.0"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"Bing search unavailable (HTTP {response.status})")
        # The stdlib-only adapter rejects DTDs before entity expansion and caps input below.
        parser = ElementTree.XMLParser(target=_RSSBuilder())  # noqa: S314
        parser.feed(response.read(256_000))
        feed = parser.close()
    except (HTTPException, ElementTree.ParseError, LookupError) as exc:
        raise ValueError("Invalid Bing search response") from exc
    finally:
        conn.close()
    if feed.tag != "rss" or feed.find("channel") is None:
        raise ValueError("Expected Bing search RSS")
    rows = []
    for item in feed.findall("channel/item"):
        url = item.findtext("link", "").strip()
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and len(url) <= 1024:
            rows.append({"title": item.findtext("title", "")[:200], "url": url,
                         "snippet": item.findtext("description", "")[:500]})
            if len(rows) == 5:
                break
    return json.dumps({"untrusted_web_results": rows}, ensure_ascii=False)
