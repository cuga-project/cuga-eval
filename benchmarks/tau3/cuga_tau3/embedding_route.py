"""Send tau2's OpenAI embedder (``KB_search_dense`` in ``alltools``, and the ``openai_embeddings`` variants)
through a proxy key slot.

tau2's ``OpenAIEmbedder`` builds ``OpenAI(api_key=os.getenv("OPENAI_API_KEY"))`` and asks for its own model
name (``text-embedding-3-large``). Behind a proxy that model can sit on another key than the user
simulator's, under another name, and with a smaller request limit than OpenAI's (tau2 embeds all 698
documents in one request). ``install`` changes the transport only:

* the embedder's client is built for the embedding slot (``OPENAI_*`` in the environment stay as they are);
* the model name is replaced on the wire only, so tau2's variant, its prompt text and its cache key keep
  tau2's name;
* a request with many inputs is sent in parts and the vectors are put back in input order (each input is
  embedded on its own, so the vectors are the ones one request returns);
* rate-limit and connection errors are retried by the OpenAI client.

tau2's indexer, disk cache, query encoder, retriever and result format run as shipped. Call ``install`` in
the tau2 process before an environment is built.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

MAX_INPUTS = 64  # inputs per request
MAX_CHARS = 120_000  # characters per request, about 30k tokens


class Usage:
    """What went through the route, for the run's record (thread-safe: tau2 runs simulations in threads)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = self.inputs = self.tokens = self.failures = 0

    def add(self, *, requests: int = 0, inputs: int = 0, tokens: int = 0, failures: int = 0) -> None:
        with self._lock:
            self.requests += requests
            self.inputs += inputs
            self.tokens += tokens
            self.failures += failures

    def as_dict(self) -> dict[str, int]:
        with self._lock:
            return {
                "requests": self.requests,
                "inputs": self.inputs,
                "tokens": self.tokens,
                "failed_requests": self.failures,
            }


def parts(texts: list[str], max_inputs: int = MAX_INPUTS, max_chars: int = MAX_CHARS) -> list[list[str]]:
    """``texts`` as consecutive slices within both limits; a text longer than ``max_chars`` goes alone."""
    out: list[list[str]] = []
    current: list[str] = []
    size = 0
    for text in texts:
        if current and (len(current) >= max_inputs or size + len(text) > max_chars):
            out.append(current)
            current, size = [], 0
        current.append(text)
        size += len(text)
    if current:
        out.append(current)
    return out


class RoutedEmbeddings:
    """Stands in for ``client.embeddings``: the same ``create(input=..., model=...)`` call and the same
    ``.data[i].embedding`` answer that tau2's embedder reads."""

    def __init__(self, inner: Any, wire_models: dict[str, str], usage: Usage):
        self._inner, self._wire_models, self._usage = inner, wire_models, usage

    def create(self, *, input: Any, model: str, **kwargs: Any) -> SimpleNamespace:  # noqa: A002 — OpenAI's name
        texts = [input] if isinstance(input, str) else list(input)
        wire = self._wire_models.get(model, model)
        data: list[Any] = []
        for part in parts(texts):
            try:
                response = self._inner.create(input=part, model=wire, **kwargs)
            except Exception:
                self._usage.add(failures=1)
                raise
            if len(response.data) != len(part):
                self._usage.add(failures=1)
                raise RuntimeError(
                    f"the embedding endpoint returned {len(response.data)} vector(s) for {len(part)} input(s)"
                )
            data.extend(sorted(response.data, key=lambda item: getattr(item, "index", 0)))
            tokens = getattr(getattr(response, "usage", None), "total_tokens", 0) or 0
            self._usage.add(requests=1, inputs=len(part), tokens=int(tokens))
        return SimpleNamespace(data=data, model=model)


def api_base(base_url: str) -> str:
    """The slot's base URL as the OpenAI client needs it: ending in ``/v1`` (the client appends ``/embeddings``)."""
    base = base_url.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def install(
    base_url: str,
    api_key: str,
    wire_models: dict[str, str] | None = None,
    *,
    timeout: float = 120.0,
    max_retries: int = 8,
) -> Usage:
    """Make every ``OpenAIEmbedder`` tau2 builds from now on use the slot; returns the route's usage counter."""
    from openai import OpenAI
    from tau2.knowledge.embedders import openai_embedder

    usage = Usage()
    names = dict(wire_models or {})
    base = api_base(base_url)

    def __init__(self, model: str = "text-embedding-ada-002", api_key: str | None = None) -> None:  # noqa: ARG001, N807
        # tau2's signature. tau2 passes no key (it reads OPENAI_API_KEY); the slot's key is used either way.
        self.model = model
        client = OpenAI(api_key=slot_key, base_url=base, timeout=timeout, max_retries=max_retries)
        self.client = SimpleNamespace(embeddings=RoutedEmbeddings(client.embeddings, names, usage))

    slot_key = api_key
    openai_embedder.OpenAIEmbedder.__init__ = __init__
    return usage


def check(model: str) -> int:
    """One short embedding through tau2's own embedder class, as a run will use it; returns the vector size."""
    from tau2.knowledge.embedders import openai_embedder

    vectors = openai_embedder.OpenAIEmbedder(model=model).embed(["How do I dispute a card transaction?"])
    return int(vectors.shape[1])
