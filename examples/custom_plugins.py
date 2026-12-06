"""Using scrapeline as a library: a custom source and a custom extractor.

Run:  python examples/custom_plugins.py
(Uses a throwaway in-memory DB; swap Store(":memory:") for a file path to persist.)
"""
import logging
import re

from scrapeline import (HttpClient, Item, Pipeline, Skip, Store, register_extractor, register_source)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


# 1) A custom Source: anything that can yield Items. Here, ids -> URLs.
@register_source("numbered")
class NumberedSource:
    def __init__(self, template: str, start: int = 1, stop: int = 10):
        self.name, self.template, self.start, self.stop = "numbered", template, start, stop

    def discover(self, ctx):
        for i in range(self.start, self.stop + 1):
            yield Item(self.template.format(i), self.name, {"id": i})


# 2) A custom Extractor: any callable (page, item) -> dict. Raise Skip() to ignore a page.
@register_extractor("emails")
def make_emails_extractor(domain_filter: str = ""):
    pattern = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

    def extract(page, item):
        found = sorted({m for m in pattern.findall(page.text) if domain_filter in m})
        if not found:
            raise Skip("no emails")
        return {"emails": found}

    return extract


if __name__ == "__main__":
    from scrapeline import build_extractor, build_sources

    pipe = Pipeline(
        store=Store(":memory:"),
        client=HttpClient(min_delay=1.0, user_agent="MyBot/1.0 (+mailto:you@example.com)"),
        sources=build_sources([{"type": "numbered", "template": "https://example.com/page/{}", "stop": 3}]),
        extractor=build_extractor({"type": "emails"}),
        workers=4,
    )
    print(pipe.run().summary())
    print(list(pipe.store.iter_records()))
