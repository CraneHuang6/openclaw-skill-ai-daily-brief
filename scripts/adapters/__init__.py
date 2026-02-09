from __future__ import annotations

from typing import Callable, Dict

from . import browser_html_adapter, feed_adapter, html_adapter, sitemap_html_adapter

AdapterFn = Callable[[Dict[str, str], object], object]

ADAPTERS: Dict[str, AdapterFn] = {
    "feed": feed_adapter.fetch,
    "html": html_adapter.fetch,
    "sitemap_html": sitemap_html_adapter.fetch,
    "browser_html": browser_html_adapter.fetch,
}


def get_adapter(adapter_name: str) -> AdapterFn:
    return ADAPTERS.get(adapter_name, html_adapter.fetch)
