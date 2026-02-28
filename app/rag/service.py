"""
RAG service — indexes weather_minima.md and dispatch_rules.md into ChromaDB.
Uses Groq (llama-3.1-8b-instant) for optional LLM-backed decision explanations.
Falls back to keyword search + rule citations if Groq/ChromaDB unavailable.
"""
import os
from typing import Optional

import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.config import settings
from app.models import RulesDoc

logger = structlog.get_logger(__name__)


class RAGService:
    def __init__(self, db: AsyncSession = None):
        self.db = db
        self._collection = None
        self._chunks_cache: dict = {}
        self._chroma_available = False
        self._groq_client = None
        self._try_init_chroma()
        self._try_init_groq()

    def _try_init_chroma(self):
        try:
            import chromadb
            from chromadb.utils import embedding_functions
            persist_dir = settings.CHROMA_PERSIST_DIR
            os.makedirs(persist_dir, exist_ok=True)
            client = chromadb.PersistentClient(path=persist_dir)
            ef = embedding_functions.DefaultEmbeddingFunction()
            self._collection = client.get_or_create_collection(
                name="rules_docs", embedding_function=ef,
                metadata={"hnsw:space": "cosine"},
            )
            self._chroma_available = True
            logger.info("rag.chroma_initialized")
        except Exception as e:
            logger.warning("rag.chroma_unavailable", error=str(e))

    def _try_init_groq(self):
        if not settings.GROQ_API_KEY:
            logger.info("rag.groq_skipped", reason="no GROQ_API_KEY set")
            return
        try:
            from groq import Groq
            self._groq_client = Groq(api_key=settings.GROQ_API_KEY)
            logger.info("rag.groq_initialized", model=settings.GROQ_MODEL)
        except Exception as e:
            logger.warning("rag.groq_unavailable", error=str(e))

    async def index_rules_docs(self):
        if not self.db:
            return
        result = await self.db.execute(select(RulesDoc))
        docs = result.scalars().all()
        if not docs:
            logger.warning("rag.no_docs_to_index")
            return
        for doc in docs:
            chunks = doc.chunks or []
            for chunk in chunks:
                self._chunks_cache[chunk["id"]] = chunk
            if self._chroma_available and self._collection and chunks:
                try:
                    existing = self._collection.get(ids=[c["id"] for c in chunks])
                    existing_ids = set(existing["ids"])
                    new_chunks = [c for c in chunks if c["id"] not in existing_ids]
                    if new_chunks:
                        self._collection.add(
                            ids=[c["id"] for c in new_chunks],
                            documents=[c["text"] for c in new_chunks],
                            metadatas=[{"doc_id": doc.doc_id, "header": c["header"]} for c in new_chunks],
                        )
                        logger.info("rag.chunks_indexed", doc=doc.doc_id, count=len(new_chunks))
                except Exception as e:
                    logger.warning("rag.index_failed", doc=doc.doc_id, error=str(e))

    async def retrieve(self, query: str, n_results: int = 3) -> list[dict]:
        if self._chroma_available and self._collection:
            try:
                count = self._collection.count()
                if count > 0:
                    results = self._collection.query(
                        query_texts=[query], n_results=min(n_results, count),
                    )
                    return [
                        {"id": results["ids"][0][i], "text": results["documents"][0][i],
                         "score": 1 - results["distances"][0][i]}
                        for i in range(len(results["ids"][0]))
                    ]
            except Exception as e:
                logger.warning("rag.query_failed", error=str(e))
        return self._keyword_search(query, n_results)

    async def explain_decision(
        self, decision: str, reasons: list[str], citations: list[str],
        sortie_type: str, student_stage: str,
    ) -> str:
        """Groq-powered human-readable dispatch explanation."""
        if not self._groq_client:
            return self._template_explanation(decision, reasons, citations, sortie_type, student_stage)
        relevant_chunks = await self.retrieve(
            f"{student_stage} {sortie_type} {decision} {' '.join(reasons)}", n_results=2
        )
        rule_context = "\n".join(c["text"][:300] for c in relevant_chunks)
        prompt = (
            f"You are a flight dispatch officer. Explain this dispatch decision in 2-3 sentences:\n\n"
            f"Decision: {decision} | Sortie: {sortie_type} | Stage: {student_stage}\n"
            f"Reasons: {', '.join(reasons)}\nRelevant rules:\n{rule_context}\n\n"
            f"Give a brief professional explanation for a pilot briefing."
        )
        try:
            response = self._groq_client.chat.completions.create(
                model=settings.GROQ_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=150, temperature=0.1,
            )
            return response.choices[0].message.content.strip()
        except Exception as e:
            logger.warning("rag.groq_explain_failed", error=str(e))
            return self._template_explanation(decision, reasons, citations, sortie_type, student_stage)

    def _template_explanation(self, decision, reasons, citations, sortie_type, student_stage) -> str:
        if decision == "GO":
            return f"{sortie_type} approved for {student_stage}. All weather parameters within minima."
        elif decision == "NO_GO":
            primary = reasons[0] if reasons else "weather below minima"
            cite = citations[0] if citations else "dispatch rules"
            return f"{sortie_type} cancelled for {student_stage}. Reason: {primary}. See {cite}."
        return f"{sortie_type} requires manual review for {student_stage}. Data unavailable or ambiguous."

    def _keyword_search(self, query: str, n_results: int) -> list[dict]:
        query_words = set(query.lower().split())
        scored = [
            {"id": cid, "text": c["text"],
             "score": len(query_words & set(c["text"].lower().split())) / max(len(query_words), 1)}
            for cid, c in self._chunks_cache.items()
        ]
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:n_results]

    def get_chunk(self, chunk_id: str) -> Optional[dict]:
        return self._chunks_cache.get(chunk_id)

    async def get_citations_for_decision(
        self, sortie_type: str, student_stage: str, decision: str, weather_reasons: list[str],
    ) -> list[str]:
        query = f"{student_stage} {sortie_type} {decision} {' '.join(weather_reasons)}"
        chunks = await self.retrieve(query, n_results=2)
        return [c["id"] for c in chunks if c["score"] > 0.1]
