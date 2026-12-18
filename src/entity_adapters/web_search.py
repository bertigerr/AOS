"""Read public search results (Bing RSS default or opt-in SearXNG JSON). Never fetch linked pages."""

import json
import os
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

HOST = "www.bing.com"
SEARXNG_ENV = "AGENTOS_SEARXNG_URL"


class _RSSBuilder(ElementTree.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("Unexpected DTD in Bing RSS")


def _search_searxng(base_url: str, query: str) -> str:
    parsed = urlsplit(base_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid AGENTOS_SEARXNG_URL")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Non-loopback SearXNG endpoint requires HTTPS")
    base_path = parsed.path.rstrip("/")
    req_path = (base_path if base_path.endswith("/search") else f"{base_path}/search") + "?" + urlencode(
        {"format": "json", "q": query}
    )
    conn: HTTPConnection = (
        HTTPSConnection(parsed.hostname, port=parsed.port or 443, timeout=8)
        if parsed.scheme == "https"
        else HTTPConnection(parsed.hostname, port=parsed.port or 80, timeout=8)
    )
    try:
        conn.request("GET", req_path, headers={"User-Agent": "Entity/1.0", "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"SearXNG search unavailable (HTTP {response.status})")
        data = json.loads(response.read(256_000).decode("utf-8", errors="replace"))
    except (HTTPException, OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("SearXNG"):
            raise
        raise ValueError("Invalid SearXNG search response") from exc
    finally:
        conn.close()
    raw_results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(raw_results, list):
        raise ValueError("Expected SearXNG JSON results list")
    rows = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and len(url) <= 1024:
            rows.append(
                {
                    "title": str(item.get("title") or "")[:200],
                    "url": url,
                    "snippet": str(item.get("content") or item.get("snippet") or "")[:500],
                }
            )
            if len(rows) == 8:
                break
    return json.dumps({"untrusted_web_results": rows}, ensure_ascii=False)


def search(query: str) -> str:
    clean = query.strip()
    if not 1 <= len(clean) <= 500:
        raise ValueError("web_search requires a public query (1-500 characters)")
    if searx_url := os.environ.get(SEARXNG_ENV, "").strip():
        return _search_searxng(searx_url, clean)
    conn = HTTPSConnection(HOST, timeout=8)
    try:
        path = "/search?" + urlencode({"format": "rss", "q": clean})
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
