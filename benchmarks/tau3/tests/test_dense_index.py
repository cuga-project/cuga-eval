"""dense_index.py: tau2's dense index built on first use (judge.py --regrade)."""

import threading

import pytest
from cuga_tau3 import dense_index as D

pytestmark = pytest.mark.sanity


class FakePipeline:
    top_k = 10

    def retrieve(self, query, **kwargs):
        return f"documents for {query} {kwargs}"


def test_the_pipeline_is_built_on_the_first_use_and_only_once():
    built = []

    def build():
        built.append(1)
        return FakePipeline()

    lazy = D.LazyPipeline(build)
    assert built == []  # creating it (an environment start) builds nothing
    assert getattr(lazy, "_anything", None) is None and not hasattr(lazy, "__deepcopy__")
    assert built == []  # private and dunder probes build nothing either
    assert lazy.retrieve("fees", top_k=3) == "documents for fees {'top_k': 3}"
    assert lazy.top_k == 10 and built == [1]


def test_simultaneous_first_uses_build_one_pipeline():
    built, gate = [], threading.Barrier(8)

    def build():
        built.append(1)
        return FakePipeline()

    lazy, answers = D.LazyPipeline(build), []

    def search():
        gate.wait()
        answers.append(lazy.retrieve("q"))

    threads = [threading.Thread(target=search) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(answers) == 8 and built == [1]


def test_a_build_that_fails_is_tried_again_on_the_next_use():
    attempts = []

    def build():
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("the embedding endpoint is away")
        return FakePipeline()

    lazy = D.LazyPipeline(build)
    with pytest.raises(ConnectionError):
        lazy.retrieve("q")
    assert lazy.retrieve("q").startswith("documents for q") and attempts == [1, 1]


def test_install_defers_tau2s_own_factory_until_the_first_search(monkeypatch):
    retrieval = pytest.importorskip("tau2.domains.banking_knowledge.retrieval")
    made = []

    def factory(**kwargs):
        made.append(kwargs)
        return FakePipeline()

    embeddings_cache = pytest.importorskip("tau2.knowledge.embeddings_cache")
    warm_up = embeddings_cache.get_unique_embedder_configs_for_retrieval_configs
    assert warm_up(["alltools"], {}) == [("openai", {"model": "text-embedding-3-large"})]  # as tau2 ships it
    monkeypatch.setattr(
        retrieval, "create_embedding_retrieval_pipeline", factory
    )  # both restored after the test
    monkeypatch.setattr(embeddings_cache, "get_unique_embedder_configs_for_retrieval_configs", warm_up)
    builds = D.install()
    # tau2's batch runner asks this before the first simulation and embeds what it names
    assert embeddings_cache.get_unique_embedder_configs_for_retrieval_configs(["alltools"], {}) == []
    assert D.install() is builds  # installing twice wraps once
    variant = retrieval.resolve_variant("alltools")
    pipeline = retrieval._create_kb_pipeline(variant.kb_search_dense, "the knowledge base")
    assert made == [] and builds.count == 0  # what tau2 does at environment start
    assert pipeline.retrieve("fees", top_k=3).startswith("documents for fees")
    pipeline.retrieve("limits")
    assert builds.count == 1 and len(made) == 1  # tau2's factory, tau2's arguments, once
    assert made[0]["knowledge_base"] == "the knowledge base"
    assert made[0]["embedder_params"] == {"model": variant.kb_search_dense.embedder_model}
