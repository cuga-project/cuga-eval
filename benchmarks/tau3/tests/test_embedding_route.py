"""embedding_route.py: tau2's OpenAI embedder through a proxy key slot (transport only)."""

from types import SimpleNamespace

import pytest
from cuga_tau3 import embedding_route as R

pytestmark = pytest.mark.sanity


class FakeEmbeddings:
    """Answers like the OpenAI embeddings endpoint: one item per input, here in reverse order with its index."""

    def __init__(self, fail_on_call: int | None = None, drop_one: bool = False):
        self.calls, self.fail_on_call, self.drop_one = [], fail_on_call, drop_one

    def create(self, *, input, model, **kwargs):  # noqa: A002
        self.calls.append((list(input), model, kwargs))
        if self.fail_on_call == len(self.calls):
            raise ConnectionError("the endpoint is away")
        items = [
            SimpleNamespace(index=i, embedding=[float(len(text)), float(i)]) for i, text in enumerate(input)
        ]
        if self.drop_one:
            items = items[:-1]
        return SimpleNamespace(data=items[::-1], usage=SimpleNamespace(total_tokens=10 * len(input)))


def test_parts_keep_the_order_and_both_limits():
    texts = ["a" * 40, "b" * 40, "c" * 40, "d" * 500, "e"]
    assert R.parts(texts, max_inputs=2, max_chars=100) == [texts[0:2], [texts[2]], [texts[3]], [texts[4]]]
    assert R.parts([], max_inputs=2, max_chars=100) == []
    assert [len(p) for p in R.parts(["x"] * 150)] == [64, 64, 22]  # the defaults: 64 inputs a request


def test_the_model_name_changes_on_the_wire_only_and_vectors_come_back_in_input_order():
    inner, usage = FakeEmbeddings(), R.Usage()
    routed = R.RoutedEmbeddings(inner, {"tau2-name": "Proxy/wire-name-1"}, usage)
    texts = [f"document {'x' * n}" for n in range(150)]
    answer = routed.create(input=texts, model="tau2-name")
    assert {model for _texts, model, _kw in inner.calls} == {"Proxy/wire-name-1"}
    assert [len(sent) for sent, _m, _kw in inner.calls] == [64, 64, 22]
    assert [item.embedding[0] for item in answer.data] == [float(len(t)) for t in texts]  # input order
    assert answer.model == "tau2-name"
    assert usage.as_dict() == {"requests": 3, "inputs": 150, "tokens": 1500, "failed_requests": 0}
    # a name with no entry goes out as it is; one string is one input
    R.RoutedEmbeddings(inner, {}, usage).create(input="one query", model="other-name")
    assert inner.calls[-1][:2] == (["one query"], "other-name")


def test_a_failed_request_raises_and_is_counted():
    usage = R.Usage()
    routed = R.RoutedEmbeddings(FakeEmbeddings(fail_on_call=2), {}, usage)
    with pytest.raises(ConnectionError):
        routed.create(input=["t"] * 100, model="m")
    assert usage.as_dict() == {"requests": 1, "inputs": 64, "tokens": 640, "failed_requests": 1}
    with pytest.raises(RuntimeError, match="1 vector"):
        R.RoutedEmbeddings(FakeEmbeddings(drop_one=True), {}, usage).create(input=["a", "b"], model="m")


def test_api_base_ends_in_v1_once():
    assert R.api_base("https://proxy.invalid") == "https://proxy.invalid/v1"
    assert R.api_base("https://proxy.invalid/") == "https://proxy.invalid/v1"
    assert R.api_base("https://proxy.invalid/v1/") == "https://proxy.invalid/v1"


def test_install_routes_tau2s_embedder_and_leaves_its_name_alone(monkeypatch):
    openai = pytest.importorskip("openai")
    openai_embedder = pytest.importorskip("tau2.knowledge.embedders.openai_embedder")
    built = []

    class FakeOpenAI:
        def __init__(self, **options):
            built.append(options)
            self.embeddings = FakeEmbeddings()

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    # install() replaces the class's __init__; this puts tau2's back when the test ends
    monkeypatch.setattr(openai_embedder.OpenAIEmbedder, "__init__", openai_embedder.OpenAIEmbedder.__init__)
    monkeypatch.setenv("OPENAI_API_KEY", "the-user-simulator-key")
    usage = R.install("https://emb.invalid", "the-embedding-key", {"text-embedding-3-large": "Proxy/large-1"})
    embedder = openai_embedder.OpenAIEmbedder(model="text-embedding-3-large")
    vectors = embedder.embed(["one", "three"])  # tau2's own embed()
    assert vectors.shape == (2, 2) and vectors[:, 0].tolist() == [3.0, 5.0]
    assert built[0]["api_key"] == "the-embedding-key" and built[0]["base_url"] == "https://emb.invalid/v1"
    assert embedder.get_name() == "openai_text-embedding-3-large"  # tau2's name: its cache key is unchanged
    assert usage.as_dict()["inputs"] == 2
    assert R.check("text-embedding-3-large") == 2


def test_the_runner_knows_which_variants_index_with_an_openai_embedding_model():
    pytest.importorskip("tau2")
    run_tau3 = pytest.importorskip("run_tau3")
    assert run_tau3.dense_models("alltools", None) == ["text-embedding-3-large"]
    assert run_tau3.dense_models(None, None) == ["text-embedding-3-large"]  # tau2's default is alltools
    assert run_tau3.dense_models("openai_embeddings", None) == ["text-embedding-3-large"]
    for variant in ("bm25", "terminal_use", "alltools-qwen"):  # alltools-qwen embeds through OpenRouter
        assert run_tau3.dense_models(variant, None) == [], variant


def test_the_runner_takes_the_embedding_options_and_stays_as_it_was_without_them():
    run_tau3 = pytest.importorskip("run_tau3")
    base = ["--user-llm", "litellm_proxy/provider/user-model"]
    parsed = run_tau3.parse_args(base)
    assert (parsed.embed_key_slot, parsed.embed_models) == (None, None)
    parsed = run_tau3.parse_args(
        [*base, "--embed-key-slot", "emb", "--embed-models", '{"tau2-name": "Proxy/wire-name-1"}']
    )
    assert (parsed.embed_key_slot, parsed.embed_models) == ("emb", {"tau2-name": "Proxy/wire-name-1"})
