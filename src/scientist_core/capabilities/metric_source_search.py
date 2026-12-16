"""为文献指标提供有界的网页原文兜底。"""
from __future__ import annotations

from http.client import HTTPException
import re
import time
from urllib.parse import urlencode, urlsplit

from ..research.dataset_providers import WebSearchProvider
from ..research.dataset_sources import get_dataset_metadata, open_public_dataset
from .deep_read import _html_to_text

_SEARCH_HOST = "en.wikipedia.org"
_MAX_PAGE_BYTES = 1_500_000


def search_metric_definition(display_name: str, deadline: float, *, allow_paid: bool = False) -> list[dict]:
    """通过可用页面索引召回来源，再读取网页正文和可定位的原句。"""
    if allow_paid:
        query = display_name[:150] + " metric definition formula"
        try:
            _, rows = WebSearchProvider().search(query, min(deadline, time.monotonic() + 4),
                                                 get_dataset_metadata, suffix="")
        except (HTTPException, OSError, ValueError):
            rows = []
        if rows:
            leads = [(row["landing_page"], "BRAVE_SEARCH_PAGE", {"search_query": query}) for row in rows[:3]]
            sources = _page_sources(display_name, leads, min(deadline, time.monotonic() + 7))
            if sources:
                return sources
    search = "https://" + _SEARCH_HOST + "/w/api.php?" + urlencode({
        "action": "opensearch", "namespace": "0", "search": display_name[:150],
        "limit": "3", "format": "json", "redirects": "resolve",
    })
    try:
        response = get_dataset_metadata(search, deadline)
    except (HTTPException, OSError, ValueError):
        return []
    if not isinstance(response, list) or len(response) != 4 or not isinstance(response[3], list):
        return []
    leads = [(url, "WIKIMEDIA_OPEN_SEARCH_PAGE", {"search_url": search}) for url in response[3][:3]
             if isinstance(url, str) and url.startswith(f"https://{_SEARCH_HOST}/wiki/")]
    return _page_sources(display_name, leads, deadline)


def _page_sources(display_name: str, leads: list, deadline: float) -> list[dict]:
    """从有限页面内容取原句，供独立审核者核对定义。"""
    terms = set(re.findall(r"[^\W_]+", display_name.casefold()))
    if not terms:
        return []
    sources = []
    for url, method, search_ref in leads:
        if time.monotonic() >= deadline:
            break
        try:
            text = _read_page(url, min(deadline, time.monotonic() + 5))
        except (HTTPException, OSError, ValueError):
            continue
        lines = text.splitlines()
        for index in range(len(lines)):
            window = " ".join(lines[index:index + 4])
            if not terms <= set(re.findall(r"[^\W_]+", window.casefold())):
                continue
            excerpt = " ".join(lines[index:index + 8])
            if len(excerpt) > 1200:
                excerpt = excerpt[:1200].rsplit(" ", 1)[0]
            if len(excerpt) >= 35:
                sources.append({"source_url": url, "quote": excerpt, "locator": f"line:{index + 1}",
                                "retrieval_method": method, **search_ref})
                break
    return sources


def _read_page(url: str, deadline: float) -> str:
    """通过已有公开 HTTPS 传输读取页面正文，过滤摘要与失败页面。"""
    content = bytearray()
    with open_public_dataset(url, deadline, allowed_host=urlsplit(url).hostname) as response:
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if response.status != 200 or content_type not in {"text/html", "application/xhtml+xml"}:
            raise ValueError("指标来源未返回网页正文")
        while chunk := response.read1(64 * 1024):
            content.extend(chunk)
            if len(content) > _MAX_PAGE_BYTES or time.monotonic() >= deadline:
                raise ValueError("指标来源正文超过读取边界")
    return _html_to_text(content.decode("utf-8", errors="replace"))
