"""小额在线检查。仅发送本文件中的虚构对话，不读取实际会话、部署配置或 QQ 身份。"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import tempfile

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.decision_client import GeminiDecisionClient
from dafeiyu_lite.embedding_client import GeminiEmbeddingClient, content_sha1
from dafeiyu_lite.storage import LiteStore, detail_query


def short_error(err: str) -> str:
    """只报告状态类别，避免输出远端原始返回、请求头或环境变量。"""
    match = re.search(r"HTTP \d{3}(?: · API_KEY_INVALID)?|Client[A-Za-z]*Error|TimeoutError", err)
    return match.group(0) if match else "接口不可用或响应格式异常"


async def check(model: str) -> dict:
    if not os.getenv("GEMINI_API_KEY", "").strip():
        return {"ok": False, "error": "当前进程未注入 GEMINI_API_KEY，未发起请求"}
    with tempfile.TemporaryDirectory(prefix="fish-probe-") as tmp:
        root = Path(tmp)
        cfg = AppConfig(runtime_dir=root, db_path=root / "probe.db", gemini_api_provider="ai_studio",
                        embedding_enabled=True, embedding_model="gemini-embedding-2", embedding_dim=768,
                        decision_enabled=True, decision_memory_rerank=True, decision_model=model,
                        dynamic_routing_mode="dual", web_search_enabled=False, api_failover_enabled=False)
        emb, decision = GeminiEmbeddingClient(cfg), GeminiDecisionClient(cfg)
        db = LiteStore(cfg.db_path)
        scope = "private:example"
        coffee = db.add_memory(scope, "小岚每次买拿铁都换燕麦奶，只加半勺肉桂粉。", source="manual")
        db.add_memory(scope, "小岚周末常骑自行车去湖边写生。", source="manual")
        db.add_memory(scope, "小岚家有一只橘猫叫团子。", source="manual")
        records = db.list_memories(scope)
        question = "上次那杯热咖啡是怎么调的，要放多少香料？"
        query = await emb.embed_content(text=question)
        report = {"embedding": emb.model, "decision": model, "dimensions": len(query.vector or ()),
                  "embedding_used": query.used, "embedding_ms": round(query.latency_ms)}
        if query.used:
            texts = [db.memory_embed_text(m) for m in records]
            vectors = await emb.embed_texts_batch(texts)
            for m, text, v in zip(records, texts, vectors):
                if v:
                    db.upsert_memory_vector(m.id, model=emb.model, dim=emb.dim,
                                            content_hash=content_sha1(text), vec=v)
            _, scores = db.hybrid_search_memories(scope, detail_query(question), query.vector,
                                                   model=emb.model, dim=emb.dim, min_vec_score=-1,
                                                   include_fallback=False)
            report["indexed"] = len(scores)
            report["semantic_top_correct"] = len(scores) == 3 and max(scores, key=scores.get) == coffee
        if emb.last_error:
            report["embedding_error"] = short_error(emb.last_error)
        pre = await decision.preflight(user_text=question, candidate_memories=records, recent_turns=[],
                                       spacetime_note="", top_k=2)
        report.update(decision_used=pre.used, decision_ms=round(pre.latency_ms),
                      decision_top_correct=pre.reranked_memory_ids[:1] == (coffee,),
                      complexity=pre.task_complexity)
        if pre.used:
            post = await decision.postflight(
                persona_text="大肥鱼是一个聊天助手。", recent_turns=[], spacetime_note="",
                review_memories=records, user_text=question, scope_type="private",
                draft_reply="上次用的是普通牛奶，加了整整三勺肉桂粉。",
            )
            report["revision_requested"] = post.used and post.action == "rewrite"
        if decision.last_error:
            report["decision_error"] = short_error(decision.last_error)
        report["ok"] = bool(report.get("semantic_top_correct") and report["decision_top_correct"]
                            and report["complexity"] and report.get("revision_requested"))
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decision-model", choices=("gemini-decision-1", "gemini-decision-2"),
                        default="gemini-decision-2", help="本次测试使用的决策模型，测试不更改运行配置")
    args = parser.parse_args()
    try:
        result = asyncio.run(check(args.decision_model))
    except Exception as exc:
        result = {"ok": False, "error": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
