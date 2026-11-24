"""Elasticsearch 双路召回 + 模型重排（文档 12 章）。

    query ──┬── BM25（cjk 分词，match）──────┐
            └── 向量（TEI /embed → kNN）──────┴─ RRF 融合 ─→ Reranker（TEI /rerank）─→ top_k

- 两路都在 ES 里完成，并带同一个过滤条件（租户、文档状态），做到“先过滤再召回”，不会召回无权访问的文档；
- 融合用 RRF（只看名次，不受两路分数量纲影响），在客户端完成，不依赖 ES 的商业许可功能；
- Embedding 与 Reranker 走 Hugging Face TEI 的 HTTP 接口，模型可替换（文档的 Qwen Reranker 部署后改地址即可）；
  重排服务不可用时降级为融合结果，并在结果里标明，不会让检索整体失败。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Iterable

import httpx

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Hit:
    chunk_id: int
    source: str
    content: str
    score: float


class TeiEmbedder:
    def __init__(self, base_url: str, http: httpx.Client | None = None, batch: int = 32):
        self.base = base_url.rstrip("/")
        self.http = http or httpx.Client(timeout=60, trust_env=False)
        self.batch = batch

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch):
            resp = self.http.post(f"{self.base}/embed", json={"inputs": texts[i:i + self.batch], "normalize": True,
                                                             "truncate": True})
            resp.raise_for_status()
            out.extend(resp.json())
        return out


class TeiReranker:
    def __init__(self, base_url: str, http: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.http = http or httpx.Client(timeout=60, trust_env=False)

    def rerank(self, query: str, texts: list[str]) -> list[float]:
        resp = self.http.post(f"{self.base}/rerank", json={"query": query, "texts": texts, "truncate": True})
        resp.raise_for_status()
        scores = [0.0] * len(texts)
        for item in resp.json():
            scores[item["index"]] = float(item["score"])
        return scores


def rrf_fuse(rankings: Iterable[list[Hit]], k: int = 60) -> list[Hit]:
    """Reciprocal Rank Fusion：score = Σ 1 / (k + rank)，rank 从 1 开始。"""
    scores: dict[int, float] = {}
    hits: dict[int, Hit] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + 1.0 / (k + rank)
            hits.setdefault(hit.chunk_id, hit)
    fused = [Hit(cid, hits[cid].source, hits[cid].content, s) for cid, s in scores.items()]
    fused.sort(key=lambda h: (-h.score, h.chunk_id))
    return fused


class ElasticHybridRetriever:
    def __init__(self, base_url: str, index: str, embedder: TeiEmbedder | None, reranker: TeiReranker | None, *,
                 http: httpx.Client | None = None, recall_k: int = 50, rrf_k: int = 60, rerank_k: int = 20):
        self.base = base_url.rstrip("/")
        self.index = index
        self.embedder = embedder
        self.reranker = reranker
        self.http = http or httpx.Client(timeout=30, trust_env=False)
        self.recall_k, self.rrf_k, self.rerank_k = recall_k, rrf_k, rerank_k
        self.last_mode = ""   # 最近一次检索实际走的路径，供评测和排障

    # ------------------------------------------------------------ 索引

    def ensure_index(self, dims: int | None) -> None:
        if self.http.head(f"{self.base}/{self.index}").status_code == 200:
            return
        props: dict[str, Any] = {
            "chunk_id": {"type": "long"},
            "source": {"type": "keyword"},
            "tenant_id": {"type": "keyword"},
            "status": {"type": "keyword"},
            "content": {"type": "text", "analyzer": "cjk"},
        }
        if dims:
            props["embedding"] = {"type": "dense_vector", "dims": dims, "index": True, "similarity": "cosine"}
        self._ok(self.http.put(f"{self.base}/{self.index}", json={"mappings": {"properties": props}}))

    def reset(self) -> None:
        self.http.delete(f"{self.base}/{self.index}")

    def count(self) -> int:
        resp = self.http.get(f"{self.base}/{self.index}/_count")
        return resp.json().get("count", 0) if resp.status_code == 200 else 0

    def index_chunks(self, chunks: list[dict[str, Any]]) -> None:
        """chunks: {chunk_id, source, content, tenant_id?, status?}；有 embedder 时同时写入向量。"""
        if not chunks:
            return
        vectors = self.embedder.embed([c["content"] for c in chunks]) if self.embedder else [None] * len(chunks)
        self.ensure_index(len(vectors[0]) if vectors[0] else None)
        lines = []
        for c, vec in zip(chunks, vectors):
            doc = {"chunk_id": c["chunk_id"], "source": c["source"], "content": c["content"],
                   "tenant_id": c.get("tenant_id", "*"), "status": c.get("status", "published")}
            if vec is not None:
                doc["embedding"] = vec
            lines += [json.dumps({"index": {"_index": self.index, "_id": str(c["chunk_id"])}}),
                      json.dumps(doc, ensure_ascii=False)]
        resp = self.http.post(f"{self.base}/_bulk?refresh=true", content=("\n".join(lines) + "\n").encode("utf-8"),
                              headers={"Content-Type": "application/x-ndjson"})
        self._ok(resp)
        if resp.json().get("errors"):
            raise RuntimeError("ES bulk 写入存在失败条目")

    # ------------------------------------------------------------ 检索

    @staticmethod
    def _filter(tenant_ids: tuple[str, ...] | None) -> list[dict[str, Any]]:
        clauses: list[dict[str, Any]] = [{"term": {"status": "published"}}]
        if tenant_ids is not None:
            clauses.append({"terms": {"tenant_id": ["*", *tenant_ids]}})  # "*" 表示全局共享文档
        return clauses

    def bm25(self, query: str, k: int, tenant_ids=None) -> list[Hit]:
        body = {"size": k, "_source": ["chunk_id", "source", "content"],
                "query": {"bool": {"must": [{"match": {"content": query}}], "filter": self._filter(tenant_ids)}}}
        return self._hits(self.http.post(f"{self.base}/{self.index}/_search", json=body))

    def knn(self, query: str, k: int, tenant_ids=None) -> list[Hit]:
        if self.embedder is None:
            return []
        vector = self.embedder.embed([query])[0]
        body = {"size": k, "_source": ["chunk_id", "source", "content"],
                "knn": {"field": "embedding", "query_vector": vector, "k": k, "num_candidates": max(100, 2 * k),
                        "filter": self._filter(tenant_ids)}}
        return self._hits(self.http.post(f"{self.base}/{self.index}/_search", json=body))

    def retrieve(self, query: str, top_k: int, *, tenant_ids: tuple[str, ...] | None = None,
                 use_vector: bool = True, use_rerank: bool = True) -> list[Hit]:
        lists = [self.bm25(query, self.recall_k, tenant_ids)]
        mode = ["bm25"]
        if use_vector and self.embedder is not None:
            lists.append(self.knn(query, self.recall_k, tenant_ids))
            mode.append("knn")
        fused = rrf_fuse(lists, self.rrf_k) if len(lists) > 1 else lists[0]
        if use_rerank and self.reranker is not None and fused:
            head = fused[:self.rerank_k]
            try:
                scores = self.reranker.rerank(query, [h.content for h in head])
                fused = sorted((Hit(h.chunk_id, h.source, h.content, s) for h, s in zip(head, scores)),
                               key=lambda h: -h.score)
                mode.append("rerank")
            except httpx.HTTPError as exc:  # 重排不可用：降级为融合结果
                logger.warning("Reranker 不可用，降级为融合结果 error_type=%s", type(exc).__name__)
                mode.append("rerank_fallback")
        self.last_mode = "+".join(mode)
        return fused[:top_k]

    # ------------------------------------------------------------ 内部

    @staticmethod
    def _ok(resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            raise RuntimeError(f"Elasticsearch HTTP {resp.status_code}: {resp.text[:200]}")

    def _hits(self, resp: httpx.Response) -> list[Hit]:
        self._ok(resp)
        return [Hit(int(h["_source"]["chunk_id"]), h["_source"]["source"], h["_source"]["content"], float(h["_score"]))
                for h in resp.json()["hits"]["hits"]]
