"""ES 双路召回 + 重排：请求体合同、RRF、租户过滤、重排降级（MockTransport，不需要真实 ES）。"""
import json

import httpx
import pytest

from app.services.es_retrieval import ElasticHybridRetriever, Hit, TeiEmbedder, TeiReranker, rrf_fuse


def test_rrf_uses_ranks_not_raw_scores():
    a = [Hit(1, "s", "x", 999.0), Hit(2, "s", "y", 1.0)]
    b = [Hit(2, "s", "y", 0.9), Hit(3, "s", "z", 0.8)]
    fused = rrf_fuse([a, b], k=60)
    assert [h.chunk_id for h in fused] == [2, 1, 3]          # 两路都命中的排第一
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61)


class FakeES:
    def __init__(self, rerank_fails=False):
        self.requests = []
        self.rerank_fails = rerank_fails

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content and request.method != "POST" or \
            (request.content and not request.url.path.endswith("_bulk")) else None
        self.requests.append((request.method, request.url.path, body))
        path = request.url.path
        if path.endswith("/embed"):
            return httpx.Response(200, json=[[0.1, 0.2, 0.3] for _ in body["inputs"]])
        if path.endswith("/rerank"):
            if self.rerank_fails:
                return httpx.Response(503)
            return httpx.Response(200, json=[{"index": i, "score": float(i)} for i in range(len(body["texts"]))])
        if path.endswith("/_search"):
            ids = [1, 2, 3] if "query" in body else [3, 4]
            return httpx.Response(200, json={"hits": {"hits": [
                {"_score": 1.0, "_source": {"chunk_id": i, "source": f"s{i}", "content": f"c{i}"}} for i in ids]}})
        if path.endswith("/_bulk"):
            return httpx.Response(200, json={"errors": False})
        if request.method == "HEAD":
            return httpx.Response(404)
        return httpx.Response(200, json={})


def retriever(fake, *, embed=True, rerank=True):
    http = httpx.Client(transport=httpx.MockTransport(fake))
    return ElasticHybridRetriever("http://es", "kb", TeiEmbedder("http://tei", http=http) if embed else None,
                                  TeiReranker("http://rr", http=http) if rerank else None, http=http, recall_k=5)


def test_both_paths_filter_by_tenant_before_recall_then_rerank():
    fake = FakeES()
    hits = retriever(fake).retrieve("库存超时", 3, tenant_ids=("tenant-a",))
    searches = [b for m, p, b in fake.requests if p.endswith("/_search")]
    bm25, knn = searches
    expected = [{"term": {"status": "published"}}, {"terms": {"tenant_id": ["*", "tenant-a"]}}]
    assert bm25["query"]["bool"]["filter"] == expected and knn["knn"]["filter"] == expected
    assert knn["knn"]["k"] == 5 and len(knn["knn"]["query_vector"]) == 3
    # 融合后 [3,1,2,4] 送重排；假重排按位置打分，所以末位反而第一
    assert [h.chunk_id for h in hits] == [4, 2, 1]


def test_reranker_failure_degrades_to_fused_results():
    r = retriever(FakeES(rerank_fails=True))
    hits = r.retrieve("q", 2)
    assert [h.chunk_id for h in hits] == [3, 1] and r.last_mode == "bm25+knn+rerank_fallback"


def test_bm25_only_when_no_embedding_service():
    fake = FakeES()
    r = retriever(fake, embed=False, rerank=False)
    assert [h.chunk_id for h in r.retrieve("q", 2)] == [1, 2] and r.last_mode == "bm25"
    assert not any(p.endswith("/embed") for _, p, _ in fake.requests)


def test_index_mapping_uses_cjk_analyzer_and_cosine_vectors():
    fake = FakeES()
    retriever(fake).index_chunks([{"chunk_id": 1, "source": "s", "content": "团购下单"}])
    put = next(b for m, p, b in fake.requests if m == "PUT")
    props = put["mappings"]["properties"]
    assert props["content"]["analyzer"] == "cjk" and props["embedding"]["similarity"] == "cosine"
    assert props["embedding"]["dims"] == 3 and props["tenant_id"]["type"] == "keyword"
