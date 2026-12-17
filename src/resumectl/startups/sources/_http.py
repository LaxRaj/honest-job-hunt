"""Shared polite HTTP client for the free sources."""

from __future__ import annotations

import html
import re
import time

import httpx

UA = "resumectl/0.1 (open-source job-search tool; +https://github.com/LaxRaj/honest-job-hunt)"


def client(user_agent: str = UA, timeout: float = 25.0) -> httpx.Client:
    return httpx.Client(headers={"User-Agent": user_agent, "Accept": "*/*"}, timeout=timeout, follow_redirects=True)


def get(c: httpx.Client, url: str, params: dict | None = None, attempts: int = 3) -> httpx.Response | None:
    for i in range(attempts):
        try:
            r = c.get(url, params=params)
            if r.status_code == 200:
                return r
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (i + 1))
                continue
            return None
        except httpx.HTTPError:
            time.sleep(2 * (i + 1))
    return None


def strip_html(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>|</div>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()
