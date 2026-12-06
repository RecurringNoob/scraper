import time

import pytest

from scrapeline import (FetchError, HttpClient, Item, JobConfig, Page, RobotsDisallowed, Skip, Store,
                        build_pipeline, export, normalize_url)
from scrapeline.extractors import CssExtractor, JsonLdExtractor


def client(**kw):
    kw.setdefault("min_delay", 0)
    kw.setdefault("backoff", 0.01)
    return HttpClient(**kw)


def page(html, url="http://x.test/p"):
    return Page(url, url, 200, {"Content-Type": "text/html"}, html.encode())


# ---------------------------------------------------------------- urls
def test_normalize_url():
    assert normalize_url("HTTP://Example.COM:80/a?utm_source=x&id=1&fbclid=z#frag") == "http://example.com/a?id=1"
    assert normalize_url("https://e.com") == "https://e.com/"
    with pytest.raises(ValueError):
        normalize_url("mailto:a@b.c")


# ---------------------------------------------------------------- extractors
def test_css_extractor_shorthand_and_dict_forms():
    ex = CssExtractor(
        fields={"title": "h1", "tags": "ul.tags li[]", "buy": "a.buy@href",
                "price": {"css": ".price", "cast": "float"}, "pid": {"css": "h1", "regex": r"(\d+)", "cast": "int"},
                "missing": "div.nope"},
        required=["title"])
    out = ex(page("<h1>Product 7</h1><span class='price'>$1,299.50</span><ul class='tags'><li>a</li><li>b</li></ul>"
                  "<a class='buy' href='/buy/7'>x</a>"), Item("http://x.test/p"))
    assert out["title"] == "Product 7"
    assert out["tags"] == ["a", "b"]
    assert out["buy"] == "http://x.test/buy/7"        # made absolute
    assert out["price"] == 1299.5 and out["pid"] == 7
    assert out["missing"] is None


def test_css_required_field_skips():
    with pytest.raises(Skip):
        CssExtractor(fields={"title": "h1"}, required=["title"])(page("<p>nothing</p>"), Item("u"))


def test_jsonld_extractor_filters_types():
    html = ('<script type="application/ld+json">{"@graph":[{"@type":"Product","name":"A"},'
            '{"@type":"Organization","name":"Org"}]}</script>')
    out = JsonLdExtractor(types=["Product"])(page(html), Item("u"))
    assert [o["name"] for o in out["jsonld"]] == ["A"]
    with pytest.raises(Skip):
        JsonLdExtractor(types=["Recipe"])(page(html), Item("u"))


# ---------------------------------------------------------------- http client
def test_retries_transient_errors(site):
    p = client().get(site.base + "/flaky")
    assert p.status == 200 and site.hits["/flaky"] == 3      # 2 x 503, then success


def test_permanent_vs_retryable_errors(site):
    with pytest.raises(FetchError) as e:
        client().get(site.base + "/missing")
    assert e.value.status == 404 and not e.value.retryable
    with pytest.raises(FetchError) as e:
        client().get(site.base + "/binary")
    assert "content-type" in str(e.value)


def test_robots_txt_is_respected(site):
    with pytest.raises(RobotsDisallowed):
        client().get(site.base + "/private/x")
    with pytest.raises(FetchError) as e:                      # robots off: request is actually sent
        client(respect_robots=False).get(site.base + "/private/x")
    assert e.value.status == 404


def test_max_bytes_enforced(site):
    with pytest.raises(FetchError):
        client(max_bytes=100).get(site.base + "/a1")


def test_conditional_get(site):
    c = client()
    first = c.get(site.base + "/feed.xml")
    again = c.get(site.base + "/feed.xml", etag=first.headers["ETag"])
    assert again.not_modified and again.status == 304


def test_per_host_throttle(site):
    c = client(min_delay=0.25, respect_robots=False)
    t = time.monotonic()
    for _ in range(3):
        c.get(site.base + "/a1")
    assert time.monotonic() - t >= 0.5                       # 3 requests => 2 enforced gaps


# ---------------------------------------------------------------- pipeline
def make_cfg(site, tmp_path, **over):
    base = {
        "db": str(tmp_path / "t.db"), "min_delay": 0, "backoff": 0.01, "workers": 4,
        "sources": [{"type": "rss", "url": site.base + "/feed.xml", "name": "feed"}],
        "extractor": {"type": "article", "min_chars": 200},
    }
    base.update(over)
    return JobConfig.from_dict(base)


def test_rss_end_to_end_resume_and_export(site, tmp_path):
    pipe = build_pipeline(make_cfg(site, tmp_path))
    stats = pipe.run()
    assert (stats.ok, stats.skipped, stats.failed) == (2, 1, 2)   # a1,a2 | short | robots-blocked + 404
    assert pipe.store.stats() == {"ok": 2, "skipped": 1, "failed": 2}

    rows = {r["url"]: r for r in pipe.store.iter_records()}
    r = rows[site.base + "/a1"]                                  # utm_source stripped from the key
    assert r["title"] == "Article 1" and r["published"].startswith("2024-01-01")
    assert "cookie banner" not in r["text"] and r["word_count"] > 40

    # second run: feed answers 304, nothing re-fetched
    stats2 = build_pipeline(make_cfg(site, tmp_path)).run()
    assert stats2.new == 0 and stats2.ok == 0
    assert site.hits["/a1"] == 1 and site.hits["/feed.xml"] == 2

    out = tmp_path / "out.csv"
    assert export(pipe.store, out) == 2
    header = out.read_text().splitlines()[0].split(",")
    assert header[:3] == ["url", "source", "title"]
    assert export(pipe.store, tmp_path / "out.jsonl") == 2


def test_retryable_errors_are_retried_next_run(site, tmp_path):
    site.flaky_failures = 1                                      # fail once, then recover
    cfg = make_cfg(site, tmp_path, retries=0,
                   sources=[{"type": "urls", "urls": [site.base + "/flaky"]}])
    p1 = build_pipeline(cfg)
    assert p1.run().error == 1 and p1.store.stats() == {"error": 1}
    p2 = build_pipeline(cfg)                                     # server has recovered by now
    assert p2.run().ok == 1


def test_discover_then_fetch_only(site, tmp_path):
    cfg = make_cfg(site, tmp_path)
    pipe = build_pipeline(cfg)
    pipe.run(fetch=False)
    assert pipe.store.stats() == {"pending": 5}
    assert pipe.run(discover=False, limit=1).ok == 1             # --limit works
    assert pipe.store.stats()["pending"] == 4


def test_sitemap_source_with_filter(site, tmp_path):
    cfg = make_cfg(site, tmp_path, sources=[{"type": "sitemap", "url": site.base + "/robots.txt",
                                             "exclude": ["skipme"]}])
    pipe = build_pipeline(cfg)
    assert pipe.run().ok == 2
    assert {r["lastmod"] for r in pipe.store.iter_records() if "lastmod" in r} == {"2024-02-02"}


def test_listing_source_with_pagination_and_css_extractor(site, tmp_path):
    cfg = make_cfg(
        site, tmp_path,
        sources=[{"type": "listing", "url": site.base + "/shop", "item_selector": "li.prod",
                  "next_selector": "a.next"}],
        extractor={"type": "css", "required": ["name"],
                   "fields": {"name": "h1", "price": {"css": ".price", "cast": "float"}, "tags": "ul.tags li[]"}})
    pipe = build_pipeline(cfg)
    assert pipe.run().ok == 3                                    # 2 on page 1 + 1 on page 2
    assert sorted(r["name"] for r in pipe.store.iter_records()) == ["Product 1", "Product 2", "Product 3"]


def test_include_exclude_filters(site, tmp_path):
    pipe = build_pipeline(make_cfg(site, tmp_path, exclude=[r"/short", r"/private/", r"/missing"]))
    assert pipe.run().ok == 2 and pipe.store.stats() == {"ok": 2}


def test_unknown_config_key_gets_a_hint():
    with pytest.raises(ValueError, match="did you mean 'workers'"):
        JobConfig.from_dict({"sources": [{"type": "urls", "urls": []}], "worker": 3})


def test_custom_source_and_extractor_registration(site, tmp_path):
    from scrapeline import register_extractor, register_source

    @register_source("fixed")
    class Fixed:
        def __init__(self, base):
            self.name, self.base = "fixed", base

        def discover(self, ctx):
            yield Item(self.base + "/a1", self.name, {"note": "hi"})

    @register_extractor("titleonly")
    def titleonly():
        return lambda page, item: {"len": len(page.content)}

    pipe = build_pipeline(make_cfg(site, tmp_path, sources=[{"type": "fixed", "base": site.base}],
                                   extractor={"type": "titleonly"}))
    assert pipe.run().ok == 1
    row = next(pipe.store.iter_records())
    assert row["note"] == "hi" and row["len"] > 0
