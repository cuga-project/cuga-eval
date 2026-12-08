"""Build tau2's dense index on its first use instead of when an environment starts.

tau2 embeds the whole knowledge base before anything searches it, in two places, whether or not
``KB_search_dense`` is ever called:

* the batch runner warms the embeddings cache before the first simulation (``runner/batch.py``:
  ``get_unique_embedder_configs_for_retrieval_configs`` → ``warm_kb_cache``);
* every ``alltools`` environment builds its dense pipeline when it is built
  (``retrieval.create_embedding_retrieval_pipeline`` ends with ``pipeline.index_documents``).

A re-grade never searches (tau2's replay skips read-only tools), so ``judge.py --regrade`` installs this and
grades an ``alltools`` run again with no embedding endpoint: same environment, same replay.

``install`` changes when, not what:

* the warm-up is given no embedder to warm (it still loads the documents);
* the pipeline factory returns a stand-in that builds the real pipeline — tau2's own code: embedder
  clients, index, disk cache — on the first use, once, then passes every call to it.

Code that does search gets the pipeline, and the results, it would get without this; code that never
searches builds no index and makes no embedding request. ``Builds`` counts the real builds.
"""

from __future__ import annotations

import threading
from typing import Any, Callable


class Builds:
    """How many dense indexes were really built (thread-safe: tau2 runs simulations in threads)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.count = 0

    def add(self) -> None:
        with self._lock:
            self.count += 1


class LazyPipeline:
    """Stands in for a ``RetrievalPipeline``; ``build`` runs on the first attribute tau2 asks for."""

    def __init__(self, build: Callable[[], Any]):
        self._build = build
        self._lock = threading.Lock()
        self._pipeline: Any = None

    def _real(self) -> Any:
        if self._pipeline is None:
            with self._lock:
                if self._pipeline is None:
                    self._pipeline = self._build()
        return self._pipeline

    def __getattr__(self, name: str) -> Any:  # reached only for names this object does not have itself
        if name.startswith("_"):  # our own fields before __init__, and dunder probes: never build for those
            raise AttributeError(name)
        return getattr(self._real(), name)


def install() -> Builds:
    """Make every dense pipeline tau2 creates from now on build on first use; returns the build counter."""
    from tau2.domains.banking_knowledge import retrieval

    current = retrieval.create_embedding_retrieval_pipeline
    installed = getattr(current, "lazy_builds", None)
    if installed is not None:
        return installed
    builds = Builds()

    def create_embedding_retrieval_pipeline(*args: Any, **kwargs: Any) -> LazyPipeline:
        def build() -> Any:
            builds.add()
            return current(*args, **kwargs)

        return LazyPipeline(build)

    create_embedding_retrieval_pipeline.lazy_builds = builds  # type: ignore[attr-defined]
    retrieval.create_embedding_retrieval_pipeline = create_embedding_retrieval_pipeline

    from tau2.knowledge import embeddings_cache

    def get_unique_embedder_configs_for_retrieval_configs(*_args: Any, **_kwargs: Any) -> list:
        return []  # nothing to embed ahead of the first search; the batch runner imports this at call time

    embeddings_cache.get_unique_embedder_configs_for_retrieval_configs = (
        get_unique_embedder_configs_for_retrieval_configs
    )
    return builds
