"""
Hybrid RAG (Retrieval-Augmented Generation) engine for Cymonic.

Combines:
1. Dense vector retrieval via NVIDIA NIM embeddings (persisted in SQLite when available).
2. Pure-Python sparse TF-IDF vector cosine-similarity retrieval with semantic skill
   expansion (SKILL_HIERARCHY), guaranteeing fast top-k retrieval even when external
   embedding endpoints are degraded or offline.
"""
import math
import os
import re
from collections import Counter
from typing import Optional

from services.scorer import normalize_skills

EMBED_MODEL = (os.getenv("NVIDIA_EMBED_MODEL") or "nvidia/nemotron-3.5-embed-1b").strip()
EMBED_FALLBACKS = list(dict.fromkeys([
    EMBED_MODEL,
    "nvidia/nemotron-3.5-embed-8b",
]))

_STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "of", "on", "or", "that", "the", "this", "to", "was", "were",
    "who", "with", "what", "which", "where", "how", "all", "any", "best", "top",
    "me", "our", "my", "list", "show", "find", "give", "candidates", "candidate",
}

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#./-]*")


def _tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if len(t) > 1 and t not in _STOP_WORDS]


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two numeric vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def build_candidate_document(candidate, job_title: str = "", ranking_result=None) -> str:
    """Serialize a candidate into a semantically rich document chunk for retrieval."""
    profile = candidate.parsed_profile or {}
    raw_skills = profile.get("skills") or []
    expanded_skills = normalize_skills(raw_skills) if raw_skills else []

    parts = [
        f"Candidate: {candidate.name or 'Unknown'}",
        f"Role: {job_title}" if job_title else "",
        f"Workflow Status: {candidate.workflow_status or 'pending'}",
        f"Credibility: {candidate.flag_level or 'Unverified'} ({candidate.credibility_score})",
    ]

    if expanded_skills:
        parts.append(f"Skills: {', '.join(expanded_skills)}")

    years = profile.get("total_professional_years")
    if years is not None:
        parts.append(f"Experience Years: {years}")

    domain_tags = profile.get("domain_tags") or []
    if domain_tags:
        parts.append(f"Domains: {', '.join(domain_tags)}")

    summary = profile.get("summary")
    if summary:
        parts.append(f"Summary: {summary}")

    for exp in (profile.get("experience") or [])[:5]:
        if isinstance(exp, dict):
            parts.append(
                f"Experience: {exp.get('title', '')} at {exp.get('company', '')} "
                f"({exp.get('duration_years', '')} yrs, {exp.get('type', '')}) - {exp.get('description', '')}"
            )

    for proj in (profile.get("projects") or [])[:5]:
        if isinstance(proj, dict):
            techs = ", ".join(proj.get("technologies") or [])
            parts.append(
                f"Project: {proj.get('name', '')} [{techs}] - {proj.get('description', '')}"
            )

    for edu in (profile.get("education") or [])[:3]:
        if isinstance(edu, dict):
            parts.append(
                f"Education: {edu.get('degree', '')} in {edu.get('field', '')} from {edu.get('institution', '')}"
            )

    if ranking_result is not None:
        parts.append(
            f"Ranking: rank {ranking_result.rank}, overall {round(ranking_result.overall_score, 1)}%, "
            f"skills {round(ranking_result.skills_match_score, 1)}%, "
            f"experience {round(ranking_result.experience_match_score, 1)}%"
        )
        if ranking_result.matched_skills:
            parts.append(f"Matched Skills: {', '.join(ranking_result.matched_skills)}")
        if ranking_result.missing_skills:
            parts.append(f"Missing Skills: {', '.join(ranking_result.missing_skills)}")
        if ranking_result.justification:
            parts.append(f"AI Justification: {ranking_result.justification}")

    return "\n".join(p for p in parts if p)


def _embed_texts(texts: list[str], input_type: str = "passage") -> Optional[list[list[float]]]:
    """Attempt dense embeddings via NVIDIA NIM with a short timeout. Returns None if unavailable."""
    if not texts:
        return None
    try:
        from services import ai_engine
        if not ai_engine._API_KEY:
            return None
        for model in EMBED_FALLBACKS:
            try:
                resp = ai_engine.client.embeddings.create(
                    model=model,
                    input=texts,
                    encoding_format="float",
                    extra_body={"input_type": input_type},
                    timeout=5.0,
                )
                return [item.embedding for item in resp.data]
            except Exception as e:
                print(f"[rag_engine] Embedding model '{model}' unavailable: {type(e).__name__}: {str(e)[:120]}")
                continue
    except Exception as e:
        print(f"[rag_engine] Dense embedding error: {e}")
    return None


def _tfidf_scores(query: str, documents: list[str]) -> list[float]:
    """Compute pure-Python TF-IDF cosine similarity between query and each document."""
    n = len(documents)
    if n == 0:
        return []

    doc_tokens = [_tokenize(doc) for doc in documents]
    query_tokens = _tokenize(query)
    if not query_tokens:
        return [0.0] * n

    # Document frequency across corpus
    df: Counter = Counter()
    for tokens in doc_tokens:
        for tok in set(tokens):
            df[tok] += 1

    def idf(term: str) -> float:
        return math.log((1 + n) / (1 + df.get(term, 0))) + 1.0

    # Query vector
    q_counts = Counter(query_tokens)
    q_vec = {t: (c / len(query_tokens)) * idf(t) for t, c in q_counts.items()}
    q_norm = math.sqrt(sum(v * v for v in q_vec.values()))
    if q_norm == 0.0:
        return [0.0] * n

    scores = []
    for tokens in doc_tokens:
        if not tokens:
            scores.append(0.0)
            continue
        d_counts = Counter(tokens)
        d_vec = {t: (c / len(tokens)) * idf(t) for t, c in d_counts.items()}
        dot = sum(q_vec[t] * d_vec.get(t, 0.0) for t in q_vec)
        d_norm = math.sqrt(sum(v * v for v in d_vec.values()))
        scores.append(dot / (q_norm * d_norm) if d_norm > 0.0 else 0.0)

    return scores


def retrieve_top_k(
    query: str,
    candidates: list,
    job_title_map: dict,
    rank_map: dict,
    top_k: int = 8,
    db=None,
) -> tuple[list, str, dict]:
    """
    Retrieve the top-k most relevant candidates for a natural-language query.

    Returns:
      (top_candidates, retrieval_mode, similarity_scores_by_candidate_id)
    """
    if not candidates:
        return [], "empty", {}

    docs = [
        build_candidate_document(c, job_title_map.get(c.job_role_id, ""), rank_map.get(c.id))
        for c in candidates
    ]

    # 1. Always compute fast TF-IDF sparse vector cosine scores
    sparse_scores = _tfidf_scores(query, docs)

    # 2. Attempt dense vector retrieval (only embed missing docs + query if NIM is healthy)
    dense_scores: Optional[list[float]] = None
    retrieval_mode = "hybrid_tfidf"

    if any(getattr(c, "embedding", None) for c in candidates):
        q_vecs = _embed_texts([query], input_type="query")
        if q_vecs and len(q_vecs) == 1:
            q_vec = q_vecs[0]
            dense_scores = [
                cosine_similarity(q_vec, c.embedding) if getattr(c, "embedding", None) else 0.0
                for c in candidates
            ]
            retrieval_mode = "hybrid_vector_rag"
    else:
        # Try opportunistic dense embedding only for small batches
        if len(candidates) <= 15:
            q_vecs = _embed_texts([query], input_type="query")
            if q_vecs and len(q_vecs) == 1:
                d_vecs = _embed_texts(docs, input_type="passage")
                if d_vecs and len(d_vecs) == len(candidates):
                    q_vec = q_vecs[0]
                    dense_scores = [cosine_similarity(q_vec, dv) for dv in d_vecs]
                    retrieval_mode = "hybrid_vector_rag"
                    if db is not None:
                        try:
                            for c, doc, dv in zip(candidates, docs, d_vecs):
                                c.embedding_text = doc
                                c.embedding = dv
                            db.commit()
                        except Exception as e:
                            db.rollback()
                            print(f"[rag_engine] Failed to persist embeddings: {e}")

    # 3. Combine scores (+ small boost for ranked candidates on aggregate/ranking queries)
    q_lower = (query or "").lower()
    is_ranking_intent = any(k in q_lower for k in ("top", "best", "highest", "rank", "score", "shortlist"))

    scored = []
    for i, c in enumerate(candidates):
        rr = rank_map.get(c.id)
        rank_boost = ((rr.overall_score or 0.0) / 100.0) * 0.25 if (is_ranking_intent and rr) else 0.0
        if dense_scores is not None:
            combined = 0.65 * dense_scores[i] + 0.35 * sparse_scores[i] + rank_boost
        else:
            combined = sparse_scores[i] + rank_boost
        scored.append((combined, c))

    scored.sort(key=lambda item: item[0], reverse=True)
    top_items = scored[:max(1, min(top_k, len(scored)))]
    sim_map = {c.id: round(score, 4) for score, c in top_items}
    return [c for _, c in top_items], retrieval_mode, sim_map
