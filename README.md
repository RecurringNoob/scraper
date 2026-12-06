# scrapeline

A polite, resumable, pluggable web-scraping pipeline. Originally a 90-line RSS news
scraper; now a small framework you can point at **news, blogs, shops, job boards, docs
sites, anything** by changing a YAML file, or by dropping in ~15 lines of Python.

```
 Sources ─────────►  SQLite queue  ─────────►  fetch (threads) ─► Extractor ─► SQLite ─► CSV / JSONL / Parquet
 rss · sitemap        pending → ok              polite HTTP:         article · css
 listing · urls       skipped / failed          retries, robots,     jsonld · yours
 yours                error (auto-retried)      throttle, limits
```

## Why it's better than a one-off script

| Problem in typical scrapers | What scrapeline does |
|---|---|
| Crash at article 900 loses everything | Every URL is a row in SQLite. Ctrl-C or crash → just run again and it continues |
| Re-downloads everything every run | Deduplicates on normalised URL (strips `utm_*`, fragments…); feeds use ETag / `If-Modified-Since` |
| Gets blocked / hammers sites | Per-host rate limit, honours `robots.txt` (+ `Crawl-delay`), real User-Agent, retries with backoff, honours `Retry-After` |
| Sequential and slow | Thread pool; queue is interleaved across hosts so throttling never idles workers |
| Grabs every `<p>` incl. cookie banners | Main-text extraction with [trafilatura](https://trafilatura.readthedocs.io/) (+ fallback) |
| Silent failures | Every failure is stored with a reason; `scrapeline stats` shows them; transient ones retry automatically, permanent ones don't |
| Hard-coded to one site | Pluggable sources + extractors, declared in YAML |

## Install

```bash
pip install -e .                 # from a clone of this repo
pip install -e ".[parquet]"      # optional: Parquet export
pip install -e ".[dev]"          # optional: pytest
```
Python 3.9+.

## 60-second start

```bash
scrapeline check examples/news.yaml      # are my sources alive? (saves nothing)
scrapeline run   examples/news.yaml      # discover → fetch → extract → SQLite
scrapeline stats examples/news.yaml      # counts + recent errors
scrapeline export examples/news.yaml -o out/articles.csv     # or .jsonl / .json / .parquet
```
Run it again tomorrow: only new articles are fetched. Put it in cron/Task Scheduler.

Useful flags: `--limit 50` (small test run) · `--refresh` (re-scrape everything) ·
`--retry-failed` · `--discover-only` / `--fetch-only` · `-v` (debug logs).

## A job file

```yaml
name: news
db: data/news.db
user_agent: "Mozilla/5.0 (compatible; MyBot/1.0; +mailto:you@example.com)"  # identify yourself
min_delay: 1.0            # seconds between requests to the same host
workers: 8
sources:
  - type: rss
    urls: [https://feeds.bbci.co.uk/news/world/rss.xml, https://www.theguardian.com/world/rss]
extractor:
  type: article
  min_chars: 300
exclude: ["/video/", "/live/"]      # regexes; `include:` also exists
```

<details><summary>All options (defaults shown)</summary>

```yaml
db: scrapeline.db
timeout: 15            # seconds per request
retries: 3             # in-request retries for 429/5xx/connection errors
backoff: 1.0
min_delay: 1.0
respect_robots: true
max_bytes: 10000000    # abort bigger responses
headers: {}            # extra HTTP headers
proxy: null
workers: 8
max_attempts: 3        # retryable errors are retried on later runs up to this many times
refresh_after_days: null   # re-scrape `ok` pages older than N days (price trackers etc.)
include: []            # URL must match one of these regexes
exclude: []            # drop URLs matching any of these
```
Unknown keys are rejected with a "did you mean…?" hint, so typos can't silently do nothing.
</details>

## Built-in sources

| type | purpose | key options |
|---|---|---|
| `rss` | RSS/Atom feeds; title, date, author, summary, tags are kept | `urls`, `max_items` |
| `sitemap` | `sitemap.xml`, sitemap indexes, `.gz`, or a `robots.txt` | `url`, `include`, `exclude`, `max_urls` |
| `listing` | paginated index pages → detail-page links | `url`, `item_selector`, `next_selector`, `max_pages` |
| `urls` | explicit list / text file | `urls`, `file` |

## Built-in extractors

* **`article`** – title, author, date, clean main text, language, site, word count. Pages with too little text are *skipped*, not stored as empty rows.
* **`css`** – declarative scraping, no code:
  ```yaml
  extractor:
    type: css
    required: [title]            # page is skipped if missing
    fields:
      title: h1                  # text of first match
      link:  a.buy@href          # attribute (URLs become absolute)
      tags:  ul.tags li[]        # [] → list of all matches
      price: {css: .price, cast: float}                 # "$1,299.50" → 1299.5
      sku:   {css: .meta, regex: "SKU:\\s*(\\w+)"}      # first capture group
  ```
* **`jsonld`** – schema.org JSON-LD (`Product`, `Recipe`, `Event`, `JobPosting`, `NewsArticle`…), often cleaner than scraping HTML.

See `examples/` for ready-made jobs (news, product catalogue, sitemap blog, structured data).

## Extending it (the "reuse for other stuff" part)

```python
from scrapeline import register_source, register_extractor, Item, Skip

@register_source("numbered")                    # → `type: numbered` in YAML
class Numbered:
    def __init__(self, template, stop=10):
        self.name, self.template, self.stop = "numbered", template, stop
    def discover(self, ctx):                    # ctx.fetch(url) gives you the polite client
        for i in range(1, self.stop + 1):
            yield Item(self.template.format(i), self.name, {"id": i})

@register_extractor("emails")                   # → `type: emails` in YAML
def make(domain=""):
    def extract(page, item):                    # page.content (bytes) / page.text / page.final_url
        found = sorted(set(re.findall(r"[\w.+-]+@[\w.-]+", page.text)))
        if not found: raise Skip("no emails")   # recorded as 'skipped', not an error
        return {"emails": found}
    return extract
```
Full runnable version: `examples/custom_plugins.py`. Use `from scrapeline import Pipeline, Store, HttpClient, build_pipeline, JobConfig` to run jobs from your own code (cron scripts, Airflow, notebooks).

## Output

One row per page. Columns = whatever your extractor produced, plus `url`, `source`, `fetched_at` (and feed metadata for `rss`). CSV flattens lists/dicts to JSON strings; use JSONL/Parquet to keep nested data.
The SQLite file itself is a perfectly good dataset: `sqlite3 data/news.db "select url, json_extract(data,'$.title') from records where status='ok'"`.

## Design notes & limitations

* **Threads, not asyncio.** Scraping is I/O-bound and politeness caps per-host speed anyway; threads keep extractors/plugins simple. Throughput scales with the *number of distinct hosts*, not workers.
* **No JavaScript rendering.** Pages that build content client-side need a headless browser. Easiest route: write a `Source`/pre-step that saves rendered HTML (e.g. Playwright) or find the site's JSON API / JSON-LD / sitemap first, which is usually faster and more stable.
* **robots.txt policy follows RFC 9309**: missing (4xx) → allowed; unreachable (5xx/network) → treated as disallowed *and retried later*.
* **Redirects** aren't re-checked against robots.txt of the destination host.
* Feeds only expose recent items (usually 20–100 each), so volume comes from running on a schedule, not from a big cap.

## Responsible use

Respect each site's Terms of Service and copyright. Full article text is copyrighted material: fine for personal research and analysis in many jurisdictions, but redistributing it or training models on it can need a licence. Keep `respect_robots: true`, keep delays generous, and put real contact details in `user_agent`.

## Development

```bash
pytest          # 18 tests run against an in-process fake website (no internet needed)
```
Layout: `client.py` (HTTP) · `store.py` (SQLite) · `sources.py` · `extractors.py` · `pipeline.py` · `export.py` · `cli.py` · `config.py`.

## Migrating from the old `webscraper.py`

`examples/news.yaml` reproduces it (minus the dead Reuters feeds and unusable Google News links).
