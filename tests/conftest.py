import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

LOREM = ("The city council met on Tuesday evening to debate a long-running proposal that would "
         "reshape how public transport is funded across the region. Supporters argued the plan "
         "would cut commute times, while critics warned about rising costs for small businesses. ")


def article(title: str, body_repeats: int = 3) -> str:
    paras = "".join(f"<p>{LOREM}</p>" for _ in range(body_repeats))
    return (f"<html><head><title>{title}</title></head><body><nav><a href='/'>Home</a></nav>"
            f"<article><h1>{title}</h1>{paras}</article><footer>cookie banner junk</footer></body></html>")


class Site:
    """Tiny in-process website with request counters."""

    def __init__(self):
        self.hits = Counter()
        self.flaky_failures = 2
        self.feed_etag = '"v1"'
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _handler(self):
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path
                site.hits[path.split("?")[0]] += 1
                b = site.base
                if path == "/robots.txt":
                    return self._send(200, f"User-agent: *\nDisallow: /private/\nSitemap: {b}/sitemap.xml\n".encode(), "text/plain")
                if path == "/feed.xml":
                    if self.headers.get("If-None-Match") == site.feed_etag:
                        return self._send(304, b"", "application/rss+xml")
                    items = "".join(
                        f"<item><title>{t}</title><link>{b}{p}?utm_source=rss</link>"
                        f"<pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate><description>&lt;p&gt;sum {t}&lt;/p&gt;</description></item>"
                        for t, p in [("One", "/a1"), ("Two", "/a2"), ("Tiny", "/short"), ("Secret", "/private/x"), ("Gone", "/missing")])
                    xml = f"<?xml version='1.0'?><rss version='2.0'><channel><title>t</title>{items}</channel></rss>"
                    return self._send(200, xml.encode(), "application/rss+xml", {"ETag": site.feed_etag})
                if path in ("/a1", "/a2"):
                    return self._send(200, article(f"Article {path[-1]}").encode())
                if path == "/short":
                    return self._send(200, b"<html><body><article><p>too short</p></article></body></html>")
                if path == "/flaky":
                    if site.flaky_failures > 0:
                        site.flaky_failures -= 1
                        return self._send(503, b"busy", headers={"Retry-After": "0"})
                    return self._send(200, article("Flaky").encode())
                if path == "/binary":
                    return self._send(200, b"\x00\x01", "image/png")
                if path == "/sitemap.xml":
                    return self._send(200, (f"<sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
                                            f"<sitemap><loc>{b}/sitemap-1.xml</loc></sitemap></sitemapindex>").encode(), "application/xml")
                if path == "/sitemap-1.xml":
                    return self._send(200, (f"<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
                                            f"<url><loc>{b}/a1</loc><lastmod>2024-02-02</lastmod></url>"
                                            f"<url><loc>{b}/a2</loc></url><url><loc>{b}/skipme</loc></url></urlset>").encode(), "application/xml")
                if path.startswith("/shop"):
                    page = 2 if "page=2" in path else 1
                    ids = [1, 2] if page == 1 else [3]
                    links = "".join(f"<li class='prod'><a href='/p/{i}'>P{i}</a></li>" for i in ids)
                    nxt = "<a class='next' href='/shop?page=2'>next</a>" if page == 1 else ""
                    return self._send(200, f"<ul>{links}</ul>{nxt}".encode())
                if path.startswith("/p/"):
                    i = path.split("/")[-1]
                    html = (f"<h1>Product {i}</h1><span class='price'>$1,{i}99.50</span>"
                            f"<ul class='tags'><li>a</li><li>b</li></ul><a class='buy' href='/buy/{i}'>Buy</a>"
                            f"<script type='application/ld+json'>{{\"@type\":\"Product\",\"name\":\"P{i}\"}}</script>")
                    return self._send(200, html.encode())
                return self._send(404, b"nope")

        return H

    def close(self):
        self.server.shutdown()


@pytest.fixture
def site():
    s = Site()
    yield s
    s.close()
