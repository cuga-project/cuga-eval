"""Exact-quote helpers of the adapter's local tools (worker.py, comparison.py, limits.py).

Whether a quote is copied is decided by code (AGENTS.md: exact things are checked by code); what a quote
means is decided by a model."""

from __future__ import annotations

import re


def quote_form(text: str) -> str:
    """Lower case, straight quotes, no Markdown emphasis or code marks, single spaces."""
    text = text.lower().translate(str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'}))
    return " ".join(re.sub(r"[*_`]", "", text).split())


def quoted_in(quote: str, source: str) -> bool:
    """True when ``quote`` is copied from ``source`` (see ``quote_form``) and starts and ends on word
    boundaries there."""
    needle = quote_form(quote)
    if not needle:
        return False
    pattern = (r"(?<![a-z0-9])" if needle[0].isalnum() else "") + re.escape(needle)
    pattern += r"(?![a-z0-9])" if needle[-1].isalnum() else ""
    return re.search(pattern, quote_form(source)) is not None
