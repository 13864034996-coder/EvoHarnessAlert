from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Hashable

from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.entities import KnowledgeChunk
from app.services.vector_store import FALLBACK_RETRIEVAL_LABEL, PRIMARY_RETRIEVAL_LABEL, ChromaKnowledgeStore


logger = logging.getLogger(__name__)


@dataclass
class SearchResult:
    # 一次检索命中的结果
    chunk_id: int | None  # 知识分块 ID（可能为空）
    source: str  # 来源（文件名）
    content: str
    score: float


@dataclass
class RetrievalCandidate:
    # 融合排序的候选：同时记录向量分数与 BM25 分数
    result: SearchResult
    vector_score: float = 0.0
    bm25_score: float = 0.0  # 归一化后的 BM25 分数


class KnowledgeService:
    # 知识检索服务：RAG 主入口（数据库分块 + 向量/BM25 混合召回 + 本地重排）
    def __init__(self, db: Session, settings: Settings):
        self.db = db
        self.settings = settings
        self.vector_store = ChromaKnowledgeStore(settings)

    def count(self) -> int:
        # 返回数据库中的知识分块总数
        return self.db.query(KnowledgeChunk).count()

    def ensure_source(self, source: str, content: str, tenant_id: str = "*") -> int:
        # 确保某来源的分块已入库；内容不变则跳过，否则重新摄入
        chunks = chunk_text(content, self.settings.knowledge_chunk_size, self.settings.knowledge_chunk_overlap)
        existing = [
            chunk.content
            for chunk in self.db.query(KnowledgeChunk)
            .filter(KnowledgeChunk.source == source)
            .order_by(KnowledgeChunk.source_index.asc())
            .all()
        ]
        if existing == chunks:
            return len(existing)
        return self.ingest(source, content, tenant_id)

    def status(self) -> dict:
        """ 
        返回知识检索 / 向量检索模块当前运行状态。 
        主要用于： 1. 查看当前检索策略。 
        2. 检查数据库知识块数量。 
        3. 检查向量检索是否启用、是否可用。 
        4. 查看 Embedding 模型和 Chroma 配置。 
        5. 查看 Hybrid Retrieval 和 Rerank 配置。 
        6. 暴露向量存储初始化或调用异常，方便健康检查和排障。 
        """
        # 向量库中的知识 Chunk 数量。
        # 默认使用 None， 
        # # 因为当向量能力不可用时无法获取真实数量。
        vector_chunks = None
        # 获取 VectorStore 当前已经记录的错误信息。 
        # 如果 vector_store 没有 error 属性， 
        # 则默认返回空字符串。
        vector_error = getattr(self.vector_store, "error", "")
        # can_embed 表示当前向量存储具备 Embedding / Vector 能力。 
        # 通常需要：  
        # - OpenAI API Key 可用 
        # - Embedding 模型可调用  
        # - ChromaDB 正常
        if self.vector_store.can_embed:
            try:
                # 查询向量数据库中已经保存的 Chunk 数量。
                vector_chunks = self.vector_store.count()
            except Exception as exc:
                # 如果访问向量库失败， # 不让 status() 本身抛出异常， 
                # 而是将错误转换成字符串返回给调用方。 
                #  示例： 
                #  RuntimeError: chromadb connection failed
                vector_error = f"{type(exc).__name__}: {exc}"
        return {
            "retrievalOrder": [
                PRIMARY_RETRIEVAL_LABEL,
                f"{FALLBACK_RETRIEVAL_LABEL} when OPENAI_API_KEY/chromadb/vector call is unavailable",
            ],
            "primaryRetrieval": PRIMARY_RETRIEVAL_LABEL,
            "fallbackRetrieval": FALLBACK_RETRIEVAL_LABEL,
            # 数据库中 KnowledgeChunk 的总数量。
            # 这里通常统计关系型数据库中的知识块，
            "databaseChunks": self.count(),
            "vectorEnabled": self.settings.knowledge_vector_enabled,
            "vectorAvailable": self.vector_store.can_embed,
            "vectorRequired": self.settings.knowledge_vector_required,
            "embeddingModel": self.settings.openai_embedding_model,  # embedding 模型
            "vectorChunks": vector_chunks,
            "chromaPersistDir": self.settings.chroma_persist_dir,
            "chromaCollectionName": self.settings.chroma_collection_name,
            "chromaSnapshotDir": self.settings.chroma_snapshot_dir,
            "candidateK": self.settings.knowledge_candidate_k,
            "hybridVectorWeight": self.settings.knowledge_hybrid_vector_weight,
            "hybridBm25Weight": self.settings.knowledge_hybrid_bm25_weight,
            "rerankEnabled": self.settings.knowledge_rerank_enabled,
            "vectorError": vector_error,
        }

    def rebuild_vector_index(self) -> int:
        # 全量重建向量索引（同步所有分块）
        if not self.vector_store.can_embed:  # 向量不可用则报错
            raise RuntimeError(getattr(self.vector_store, "error", "") or "Chroma 向量库不可用")
        rows = self.db.query(KnowledgeChunk).order_by(KnowledgeChunk.source.asc(), KnowledgeChunk.source_index.asc()).all()
        self._sync_vector_chunks(rows)
        self.db.commit()
        return len(rows)

    def backup_vector_index(self) -> str:
        # 备份向量索引快照
        if not self.vector_store.can_embed:  # 向量不可用则报错
            raise RuntimeError(getattr(self.vector_store, "error", "") or "Chroma 向量库不可用")
        snapshot = self.vector_store.snapshot()
        if snapshot is None:
            raise RuntimeError("Chroma 持久化目录不存在，无法生成快照")
        return snapshot

    def ingest(self, source: str, content: str, tenant_id: str = "*") -> int:
        # 摄入一份知识：切分、删除旧数据、入库、建向量索引
        chunks = chunk_text(content, self.settings.knowledge_chunk_size, self.settings.knowledge_chunk_overlap)
        self._delete_vector_source(source)
        self.db.query(KnowledgeChunk).filter(KnowledgeChunk.source == source).delete()
        rows = []
        for index, chunk in enumerate(chunks):
            row = KnowledgeChunk(source=source, source_index=index, content=chunk, tenant_id=tenant_id)
            self.db.add(row)
            rows.append(row)
        self.db.flush()
        self._index_vector_chunks(rows)
        self.db.commit()
        if self.settings.knowledge_backend == "elasticsearch":
            self._es_sync(force=True)
        return len(chunks)

    def ingest_file(self, filename: str, data: bytes) -> int:
        # 摄入文件：PDF 走抽取，其余按 UTF-8 解码
        lower = filename.lower()
        if lower.endswith(".pdf"):
            text = extract_pdf(data)
        else:
            text = data.decode("utf-8", errors="ignore")
        return self.ingest(filename, text)

    def retrieve(self, query: str, top_k: int | None = None, *,
                 tenant_ids: tuple[str, ...] | None = None) -> list[SearchResult]:
        # 检索入口：向量+BM25 混合召回，再本地重排，最后展开最佳命中
        top_k = top_k or self.settings.knowledge_top_k
        if tenant_ids is None:  # 未显式指定时取当前请求的检索范围（ABAC，见 app/core/access.py）
            from app.core.access import knowledge_scope
            tenant_ids = knowledge_scope.get()
        if self.settings.knowledge_backend == "elasticsearch":
            return self._retrieve_es(query, top_k, tenant_ids)
        candidate_k = self._candidate_k(top_k)
        query_chunks = self.db.query(KnowledgeChunk)
        if tenant_ids is not None:  # 先过滤再召回：只在可见租户和全局文档里检索
            query_chunks = query_chunks.filter(KnowledgeChunk.tenant_id.in_(["*", *tenant_ids]))
        chunks = query_chunks.all()
        # Primary retrieval now uses hybrid recall: semantic vector candidates
        # plus BM25 keyword candidates, followed by deterministic local rerank.
        vector_results = self._retrieve_vector(query, candidate_k)
        if tenant_ids is not None:  # Chroma 不支持按租户预过滤：按可见分块 ID 后过滤，不能漏出其他租户的内容
            visible = {chunk.id for chunk in chunks}
            vector_results = [item for item in vector_results if item.chunk_id in visible]
        bm25_results = self._retrieve_bm25(query, candidate_k, chunks)
        ranked = self._fuse_and_rerank(query, vector_results, bm25_results, top_k)
        if ranked:
            return self._expand_best(ranked, top_k)
        return []

    def _retrieve_bm25(self, query: str, top_k: int, chunks: list[KnowledgeChunk] | None = None) -> list[SearchResult]:
        # BM25 关键词召回
        chunks = chunks if chunks is not None else self.db.query(KnowledgeChunk).all()
        scores = bm25_scores(query, chunks)
        ranked = [
            SearchResult(chunk.id, chunk.source, chunk.content, scores.get(chunk.id, 0.0))
            for chunk in chunks
            if chunk.id is not None and scores.get(chunk.id, 0.0) > 0
        ]
        ranked.sort(key=lambda item: item.score, reverse=True)
        return ranked[:top_k]

    def _fuse_and_rerank(
        self,
        query: str,
        vector_results: list[SearchResult],
        bm25_results: list[SearchResult],
        top_k: int,
    ) -> list[SearchResult]:
        # 融合排序：向量分数与 BM25 分数按权重加权，再本地重排
        candidates: dict[Hashable, RetrievalCandidate] = {}
        vector_scores = {result_key(item): item.score for item in vector_results if item.score > 0}
        bm25_scores_by_key = {result_key(item): item.score for item in bm25_results if item.score > 0}
        normalized_vector = normalize_scores(vector_scores)
        normalized_bm25 = normalize_scores(bm25_scores_by_key)

        for item in [*vector_results, *bm25_results]:
            key = result_key(item)
            candidate = candidates.get(key)
            if candidate is None:
                candidate = RetrievalCandidate(result=item)
                candidates[key] = candidate
            candidate.vector_score = max(candidate.vector_score, normalized_vector.get(key, 0.0))
            candidate.bm25_score = max(candidate.bm25_score, normalized_bm25.get(key, 0.0))

        if not candidates:
            return []

        vector_weight = max(0.0, self.settings.knowledge_hybrid_vector_weight) if vector_results else 0.0
        bm25_weight = max(0.0, self.settings.knowledge_hybrid_bm25_weight)
        if vector_weight == 0.0 and bm25_weight == 0.0:  # 双零则退回纯 BM25
            bm25_weight = 1.0
        total_weight = vector_weight + bm25_weight

        fused = []
        for candidate in candidates.values():
            score = (
                candidate.vector_score * vector_weight
                + candidate.bm25_score * bm25_weight
            ) / total_weight
            fused.append(replace_score(candidate.result, score))

        fused.sort(key=lambda item: item.score, reverse=True)
        fused = fused[:self._candidate_k(top_k)]
        return self._rerank(query, fused, top_k)

    def _rerank(self, query: str, candidates: list[SearchResult], top_k: int) -> list[SearchResult]:
        # 本地重排：结合词法、覆盖率、短语打分
        if not self.settings.knowledge_rerank_enabled:
            return candidates[:top_k]
        reranked = [
            replace_score(item, rerank_score(query, item.content, item.score))
            for item in candidates
        ]
        reranked.sort(key=lambda item: item.score, reverse=True)
        return reranked[:top_k]

    # ------------------------------------------------------------ Elasticsearch 后端

    def _es(self):
        from app.services.es_retrieval import ElasticHybridRetriever, TeiEmbedder, TeiReranker
        if getattr(self, "_es_retriever", None) is None:
            s = self.settings
            self._es_retriever = ElasticHybridRetriever(
                s.elasticsearch_url, s.elasticsearch_index,
                TeiEmbedder(s.embedding_service_url) if s.embedding_service_url else None,
                TeiReranker(s.reranker_service_url) if s.reranker_service_url else None,
                recall_k=s.knowledge_es_recall_k, rrf_k=s.knowledge_rrf_k, rerank_k=s.knowledge_rerank_k)
        return self._es_retriever

    def _es_sync(self, force: bool = False) -> None:
        """数据库是知识的事实来源；ES 文档数与数据库不一致时整体重建索引（知识库规模下足够快）。"""
        es = self._es()
        rows = self.db.query(KnowledgeChunk).all()
        if not force and es.count() == len(rows):
            return
        es.reset()
        es.index_chunks([{"chunk_id": r.id, "source": r.source, "content": r.content,
                          "tenant_id": r.tenant_id or "*"} for r in rows])

    def _retrieve_es(self, query: str, top_k: int, tenant_ids: tuple[str, ...] | None) -> list[SearchResult]:
        self._es_sync()
        hits = self._es().retrieve(query, top_k, tenant_ids=tenant_ids,
                                   use_rerank=self.settings.knowledge_rerank_enabled)
        return [SearchResult(h.chunk_id, h.source, h.content, h.score) for h in hits]

    def _candidate_k(self, top_k: int) -> int:
        # 候选数至少为 top_k 与配置值的较大者
        return max(top_k, self.settings.knowledge_candidate_k)

    def _retrieve_vector(self, query: str, top_k: int) -> list[SearchResult]:
        # 向量召回候选
        if not self.vector_store.can_embed:  # 不可用返回空
            return []
        try:
            self._ensure_vector_index()  # 确保索引就绪
            query_embedding = self.vector_store.embed_texts([query])[0]
            hits = self.vector_store.query(query_embedding, top_k)
        except Exception as exc:
            self._handle_vector_error("retrieve", exc)
            return []
        results = []
        for hit in hits:
            chunk = self.db.get(KnowledgeChunk, hit.chunk_id) if hit.chunk_id is not None else None
            results.append(
                SearchResult(
                    chunk.id if chunk is not None else hit.chunk_id,
                    chunk.source if chunk is not None else hit.source,
                    chunk.content if chunk is not None else hit.content,
                    hit.score,
                )
            )
        return results

    def _ensure_vector_index(self) -> None:
        # 确保向量索引与数据库一致，不一致则同步
        rows = self.db.query(KnowledgeChunk).order_by(KnowledgeChunk.source.asc(), KnowledgeChunk.source_index.asc()).all()
        if not rows:
            return
        if (
            self.vector_store.count() == len(rows)
            and all(row.embedding_json for row in rows)
            and self.vector_store.has_exact_chunk_ids(rows)
        ):
            return
        self._sync_vector_chunks(rows)
        self.db.commit()

    def _delete_vector_source(self, source: str) -> None:
        # 删除某来源的向量记录
        if not self.vector_store.can_embed:  # 不可用则跳过
            return
        try:
            self.vector_store.delete_source(source)
        except Exception as exc:
            self._handle_vector_error("delete_source", exc)

    def _index_vector_chunks(self, chunks: list[KnowledgeChunk]) -> None:
        # 为分块生成向量并 upsert
        if not chunks or not self.vector_store.can_embed:  # 无分块或不可用则跳过
            return
        try:
            embeddings = self._embeddings_for_chunks(chunks)
            for chunk, embedding in zip(chunks, embeddings):
                chunk.embedding_json = json.dumps(embedding, separators=(",", ":"))
            self.vector_store.upsert_chunks(chunks, embeddings)
        except Exception as exc:
            self._handle_vector_error("index", exc)

    def _sync_vector_chunks(self, chunks: list[KnowledgeChunk]) -> None:
        # 同步分块向量（全量对齐）
        if not chunks or not self.vector_store.can_embed:  # 无分块或不可用则跳过
            return
        try:
            embeddings = self._embeddings_for_chunks(chunks)
            for chunk, embedding in zip(chunks, embeddings):
                chunk.embedding_json = json.dumps(embedding, separators=(",", ":"))
            self.vector_store.sync_chunks(chunks, embeddings)
        except Exception as exc:
            self._handle_vector_error("sync", exc)

    def _embeddings_for_chunks(self, chunks: list[KnowledgeChunk]) -> list[list[float]]:
        # 为分块准备向量：缺失的调用 embedding 接口补齐
        embeddings: list[list[float] | None] = []
        missing_indexes = []
        missing_texts = []
        for index, chunk in enumerate(chunks):
            embedding = parse_embedding(chunk.embedding_json)
            embeddings.append(embedding)
            if embedding is None:
                missing_indexes.append(index)
                missing_texts.append(chunk.content)
        if missing_texts:
            new_embeddings = self.vector_store.embed_texts(missing_texts)  # 调 embedding
            for index, embedding in zip(missing_indexes, new_embeddings):
                embeddings[index] = embedding
        resolved = [embedding for embedding in embeddings if embedding is not None]
        if len(resolved) != len(chunks):
            raise ValueError("Embedding response count did not match knowledge chunks.")
        return resolved

    def _handle_vector_error(self, action: str, exc: Exception) -> None:
        # 向量错误处理：必需则上抛，否则降级并告警
        if self.settings.knowledge_vector_required:
            raise exc
        logger.warning(
            "%s %s failed; falling back to %s: %s",
            PRIMARY_RETRIEVAL_LABEL,
            action,
            FALLBACK_RETRIEVAL_LABEL,
            exc,
        )

    def _expand_best(self, ranked: list[SearchResult], top_k: int) -> list[SearchResult]:
        # 展开最佳命中并合并其余，填满 top_k
        if not ranked:
            return []
        best = ranked[0]
        expanded = self._expand(best)
        results = [expanded]
        for item in ranked[1:]:
            if item.chunk_id != expanded.chunk_id and len(results) < top_k:
                results.append(item)
        return results

    def _expand(self, result: SearchResult) -> SearchResult:
        # 把命中扩展到同来源前后相邻分块，提供更完整上下文
        if result.chunk_id is None:
            return result
        chunk = self.db.get(KnowledgeChunk, result.chunk_id)
        if chunk is None:
            return result
        neighbors = (
            self.db.query(KnowledgeChunk)
            .filter(KnowledgeChunk.source == chunk.source)
            .filter(KnowledgeChunk.source_index >= max(0, chunk.source_index - 1))
            .filter(KnowledgeChunk.source_index <= chunk.source_index + 1)
            .order_by(KnowledgeChunk.source_index.asc())
            .all()
        )
        return SearchResult(chunk.id, chunk.source, "\n\n".join(item.content for item in neighbors), result.score)


def chunk_text(content: str, size: int, overlap: int) -> list[str]:
    # 滑窗切分文本为分块（带重叠）
    text = re.sub(r"\s+", " ", content or "").strip()
    if not text:
        return []
    chunks = []
    start = 0
    step = max(1, size - overlap)
    while start < len(text):
        chunks.append(text[start:start + size])
        start += step
    return chunks


def hybrid_score(query: str, content: str) -> float:
    # 混合相似度：余弦为主、关键词为辅
    return token_cosine(query, content) * 0.75 + keyword_score(query, content) * 0.25


def bm25_scores(query: str, chunks: list[KnowledgeChunk]) -> dict[int, float]:
    # BM25 打分：对每个分块计算与查询的相关度
    query_terms = counts(tokenize(query))
    if not query_terms or not chunks:
        return {}

    documents = []  # 文档表
    doc_freqs: dict[str, int] = {}  # 词在文档中的出现次数
    for chunk in chunks:
        if chunk.id is None:
            continue
        token_counts = counts(tokenize(chunk.content))
        documents.append((chunk.id, token_counts, sum(token_counts.values())))
        for term in token_counts:  # 累加文档频率
            doc_freqs[term] = doc_freqs.get(term, 0) + 1

    total_docs = len(documents)  # 文档总数
    if total_docs == 0:  # 无文档
        return {}
    average_length = sum(length for _, _, length in documents) / total_docs or 1.0
    k1 = 1.5
    b = 0.75
    scores: dict[int, float] = {}

    for chunk_id, token_counts, doc_length in documents:  # 逐文档打分
        score = 0.0
        length_norm = k1 * (1.0 - b + b * doc_length / average_length)
        for term, query_frequency in query_terms.items():
            term_frequency = token_counts.get(term, 0)
            if term_frequency == 0:
                continue
            doc_frequency = doc_freqs.get(term, 0)  # 文档频率
            idf = math.log(1.0 + (total_docs - doc_frequency + 0.5) / (doc_frequency + 0.5))
            query_boost = 1.0 + math.log(query_frequency)
            score += idf * query_boost * (term_frequency * (k1 + 1.0)) / (term_frequency + length_norm)
        if score > 0:  # 仅保留正分
            scores[chunk_id] = score
    return scores


def rerank_score(query: str, content: str, base_score: float) -> float:
    # 重排分：基准分 + 词法 + 覆盖率 + 短语
    lexical = hybrid_score(query, content)
    coverage = query_token_coverage(query, content)
    phrase = phrase_score(query, content)
    return base_score * 0.55 + lexical * 0.25 + coverage * 0.15 + phrase * 0.05


def query_token_coverage(query: str, content: str) -> float:
    # 查询词在内容中的覆盖率
    query_tokens = set(tokenize(query))
    if not query_tokens:
        return 0.0
    content_tokens = set(tokenize(content))
    return len(query_tokens & content_tokens) / len(query_tokens)


def phrase_score(query: str, content: str) -> float:
    # 短语分：整句包含则满分，否则用关键词分
    normalized_query = compact_text(query)
    if not normalized_query:
        return 0.0
    normalized_content = compact_text(content)
    if normalized_query in normalized_content:
        return 1.0
    return keyword_score(query, content)


def compact_text(text: str) -> str:
    # 去掉所有空白并转小写（用于短语匹配）
    return re.sub(r"\s+", "", text.lower())


def normalize_scores(scores: dict[Hashable, float]) -> dict[Hashable, float]:
    # 分数归一化到 [0,1]，保留正分信息
    positives = [score for score in scores.values() if score > 0]
    if not positives:
        return {key: 0.0 for key in scores}
    lowest = min(positives)
    highest = max(positives)
    if math.isclose(lowest, highest):
        return {key: 1.0 if score > 0 else 0.0 for key, score in scores.items()}
    return {
        key: (score - lowest) / (highest - lowest) if score > 0 else 0.0
        for key, score in scores.items()
    }


def result_key(result: SearchResult) -> Hashable:
    # 生成结果键：优先用 chunk_id，否则用来源+内容
    return result.chunk_id if result.chunk_id is not None else (result.source, result.content)


def replace_score(result: SearchResult, score: float) -> SearchResult:
    # 复制结果并替换分数（保持其他字段不变）
    return SearchResult(result.chunk_id, result.source, result.content, score)


def parse_embedding(raw: str | None) -> list[float] | None:
    # 解析分块的向量 JSON，非法则返回 None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list) or not data:
        return None
    if not all(isinstance(item, (int, float)) for item in data):
        return None
    return [float(item) for item in data]


def tokenize(text: str) -> list[str]:
    # 分词：英文单词、数字、下划线，以及中文单字和双字组合
    words = re.findall(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]", text.lower())
    grams = words[:]
    compact = "".join(ch for ch in text.lower() if "\u4e00" <= ch <= "\u9fff")
    grams.extend(compact[i:i + 2] for i in range(max(0, len(compact) - 1)))
    return [item for item in grams if item.strip()]


def token_cosine(left: str, right: str) -> float:
    # 基于词频向量的余弦相似度
    left_counts = counts(tokenize(left))
    right_counts = counts(tokenize(right))
    if not left_counts or not right_counts:
        return 0.0
    dot = sum(value * right_counts.get(key, 0) for key, value in left_counts.items())
    left_norm = math.sqrt(sum(value * value for value in left_counts.values()))
    right_norm = math.sqrt(sum(value * value for value in right_counts.values()))
    return 0.0 if left_norm == 0 or right_norm == 0 else dot / (left_norm * right_norm)


def keyword_score(query: str, content: str) -> float:
    # 关键词分：查询关键词在内容中的命中比例
    terms = [term for term in re.split(r"[\s，。！？、；：,.!?;:]+", query.lower()) if len(term) >= 2]
    if not terms:
        return 0.0
    lower = content.lower()
    matched = sum(1 for term in terms if term in lower)
    return min(1.0, matched / len(terms))


def counts(values: list[str]) -> dict[str, int]:
    # 统计词频
    result: dict[str, int] = {}
    for value in values:
        result[value] = result.get(value, 0) + 1
    return result


def extract_pdf(data: bytes) -> str:
    # 从 PDF 字节流提取文本
    from io import BytesIO

    reader = PdfReader(BytesIO(data))
    return "\n".join(page.extract_text() or "" for page in reader.pages)