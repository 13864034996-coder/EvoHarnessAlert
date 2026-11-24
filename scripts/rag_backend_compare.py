"""检索后端对比：本地 BM25 vs ES BM25 vs ES 双路（BM25 + kNN）vs 双路 + 模型重排。

和 app/rag_eval/runner.py 的区别（那套口径偏乐观，不用于后端对比）：
- 文档不含任何用例的标题、query 原文、traceId、时间窗口、城市：每份文档只汇总它覆盖的服务、业务、接口、
  告警类型、排查步骤和证据要求（来自所有引用它的用例），query 用用例原文；
- 严格判定：只有来源属于用例的 expectedDocs 才算命中（不再用“内容包含任意期望词”）；
- 按文档去重后取前 5 计算 Recall@5、Hit@1、MRR、NDCG@5，并记录单次检索延迟。

需要 ES（ELASTICSEARCH_URL）与 TEI 向量 / 重排服务（EMBEDDING_SERVICE_URL / RERANKER_SERVICE_URL）。
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.models.entities import Base  # noqa: E402
from app.services.knowledge import KnowledgeService  # noqa: E402

K = 5


def build_documents(cases: list[dict]) -> dict[str, str]:
    agg: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for c in cases:
        labels = c.get("labels") or {}
        for doc in c.get("expectedDocs", []):
            a = agg[doc]
            a["服务"].add(labels.get("service", ""))
            a["业务"].add(labels.get("business", ""))
            a["接口"].add(labels.get("endpoint", ""))
            a["告警类型"].add(c.get("expectedRoute") or c.get("alertType", ""))
            a["排查步骤"].update(c.get("expectedSteps", []))
            a["证据要求"].update(c.get("expectedEvidence", []))
    return {doc: "\n".join([f"文档：{doc}"] + [f"{k}：{'、'.join(sorted(v - {''}))}" for k, v in fields.items()])
            for doc, fields in agg.items()}


def score(ranked: list[str], expected: set[str]) -> dict[str, float]:
    top = ranked[:K]
    rel = [1 if s in expected else 0 for s in top]
    dcg = sum(r / math.log2(i + 2) for i, r in enumerate(rel))
    idcg = sum(1 / math.log2(i + 2) for i in range(min(len(expected), K)))
    first = next((i + 1 for i, r in enumerate(rel) if r), None)
    return {"recall": sum(rel) / len(expected), "hit1": float(bool(rel and rel[0])),
            "mrr": 1 / first if first else 0.0, "ndcg": dcg / idcg if idcg else 0.0}


def run(name: str, settings: Settings, docs: dict[str, str], cases: list[dict]) -> dict:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    svc = KnowledgeService(db, settings)
    if settings.knowledge_backend == "elasticsearch":
        svc._es().reset()
    for doc, content in docs.items():
        svc.ingest(doc, content)
    svc.retrieve("预热", 1)
    rows, latencies = [], []
    for c in cases:
        t = time.perf_counter()
        hits = svc.retrieve(c["query"], 3 * K)
        latencies.append((time.perf_counter() - t) * 1000)
        ranked = list(dict.fromkeys(h.source for h in hits))
        rows.append(score(ranked, set(c["expectedDocs"])))
    mean = {m: round(sum(r[m] for r in rows) / len(rows), 4) for m in rows[0]}
    lat = sorted(latencies)
    return {"name": name, **mean, "p50_ms": round(statistics.median(lat), 1),
            "p95_ms": round(lat[int(0.95 * (len(lat) - 1))], 1), "cases": len(rows),
            "mode": getattr(getattr(svc, "_es_retriever", None), "last_mode", "local")}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dataset", default=str(ROOT / "app/rag_eval/alert_eval_cases_zh.json"))
    p.add_argument("--es", default="http://127.0.0.1:19200")
    p.add_argument("--embed", default="http://127.0.0.1:18081")
    p.add_argument("--rerank", default="http://127.0.0.1:18082")
    p.add_argument("--output", default=str(ROOT / "target/rag-backend-compare.json"))
    args = p.parse_args()
    data = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    cases = data["cases"] if isinstance(data, dict) else data
    docs = build_documents(cases)
    leaked = [c["id"] for c in cases if any(c["query"] in d or c.get("title", "") in d for d in docs.values())]
    assert not leaked, f"文档泄露了用例 query / 标题: {leaked[:3]}"

    base = dict(knowledge_vector_enabled=False, knowledge_chunk_size=512, elasticsearch_url=args.es,
                elasticsearch_index="evoharness-rag-compare")
    configs = [
        ("本地 BM25", dict(knowledge_backend="local", knowledge_rerank_enabled=False)),
        ("本地 BM25 + 规则重排（原默认）", dict(knowledge_backend="local", knowledge_rerank_enabled=True)),
        ("ES BM25", dict(knowledge_backend="elasticsearch", knowledge_rerank_enabled=False)),
        ("ES BM25 + kNN（RRF）", dict(knowledge_backend="elasticsearch", embedding_service_url=args.embed,
                                     knowledge_rerank_enabled=False)),
        ("ES BM25 + kNN + Reranker", dict(knowledge_backend="elasticsearch", embedding_service_url=args.embed,
                                          reranker_service_url=args.rerank, knowledge_rerank_enabled=True)),
    ]
    import httpx
    try:
        rerank_up = httpx.get(f"{args.rerank}/health", timeout=3, trust_env=False).status_code == 200
    except httpx.HTTPError:
        rerank_up = False
    if not rerank_up:  # 重排服务不可用时跳过该配置，而不是让它静默降级成“双路”结果
        print("Reranker 不可用，跳过含重排的配置")
        configs = [c for c in configs if "reranker_service_url" not in c[1]]
    results = []
    for name, overrides in configs:
        r = run(name, Settings(**base, **overrides), docs, cases)
        results.append(r)
        print(f"{name:32s} Recall@5 {r['recall']:.3f}  Hit@1 {r['hit1']:.3f}  MRR {r['mrr']:.3f}  "
              f"NDCG@5 {r['ndcg']:.3f}  P50 {r['p50_ms']}ms  P95 {r['p95_ms']}ms  [{r['mode']}]")
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps({"documents": len(docs), "cases": len(cases), "k": K, "results": results},
                                            ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
