"""Regression tests for the branded OAuth success page."""

from __future__ import annotations

import html
import json
import re
from urllib.parse import parse_qs, urlparse

from parts_mcp.auth import _create_success_html

CALLBACK_URL = "http://127.0.0.1:54321/callback?code=abc123&state=xyz789"


def test_script_redirect_preserves_query_parameters():
    page = _create_success_html(CALLBACK_URL)

    match = re.search(r"window\.location\.replace\((.+?)\);</script>", page)
    assert match is not None

    redirect_url = json.loads(match.group(1))
    assert redirect_url == CALLBACK_URL
    assert parse_qs(urlparse(redirect_url).query) == {"code": ["abc123"], "state": ["xyz789"]}


def test_html_fallbacks_preserve_query_parameters():
    page = _create_success_html(CALLBACK_URL)

    meta = re.search(r'<meta http-equiv="refresh" content="1;url=([^"]+)">', page)
    link = re.search(r'<a href="([^"]+)" class="btn-approve">', page)
    assert meta is not None
    assert link is not None
    assert html.unescape(meta.group(1)) == CALLBACK_URL
    assert html.unescape(link.group(1)) == CALLBACK_URL
