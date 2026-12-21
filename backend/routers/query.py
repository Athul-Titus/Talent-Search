from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from database import get_db
from models import Candidate, JobRole, RankingResult
from services.ai_engine import answer_query
from services.rag_engine import retrieve_top_k

router = APIRouter(prefix="/api/query", tags=["query"])


class QueryRequest(BaseModel):
    question: str
    job_role_id: Optional[int] = None  # optional scope filter
    top_k: Optional[int] = 8           # number of candidates retrieved by RAG


@router.post("")
@router.post("/", include_in_schema=False)
def run_query(payload: QueryRequest, db: Session = Depends(get_db)):
    """
    Hybrid RAG Recruiter Query Engine.
    Retrieves the top-k semantically relevant candidates via cosine similarity
    (dense NVIDIA NIM embeddings when available + TF-IDF sparse vectors with
    semantic skill expansion) and feeds only those contexts to the LLM.
    """
    jobs = db.query(JobRole).all()
    job_title_map = {j.id: j.title for j in jobs}

    # Filter candidates by job_role_id if specified
    cand_query = db.query(Candidate).filter(Candidate.status == "parsed")
    if payload.job_role_id:
        cand_query = cand_query.filter(Candidate.job_role_id == payload.job_role_id)
    candidates = cand_query.all()

    # Pull ranking context
    rank_query = db.query(RankingResult)
    if payload.job_role_id:
        rank_query = rank_query.filter(RankingResult.job_role_id == payload.job_role_id)
    rankings = rank_query.all()

    # Build lookup for fast joins (keep the latest ranking result per candidate)
    rank_map = {}
    for r in rankings:
        existing = rank_map.get(r.candidate_id)
        if existing is None or (r.created_at and (existing.created_at is None or r.created_at > existing.created_at)):
            rank_map[r.candidate_id] = r

    # Retrieve top-k most relevant candidates via Hybrid RAG
    k = max(1, min(payload.top_k or 8, 25))
    retrieved, retrieval_mode, sim_map = retrieve_top_k(
        query=payload.question,
        candidates=candidates,
        job_title_map=job_title_map,
        rank_map=rank_map,
        top_k=k,
        db=db,
    )

    # Serialize only the retrieved candidate rows for the LLM prompt
    candidate_rows = []
    for c in retrieved:
        profile = c.parsed_profile or {}
        rr = rank_map.get(c.id)
        candidate_rows.append({
            "id": c.id,
            "name": c.name,
            "email": c.email,
            "job_role_id": c.job_role_id,
            "workflow_status": c.workflow_status or "pending",
            "credibility": c.flag_level,
            "credibility_score": c.credibility_score,
            "skills": profile.get("skills", []),
            "total_experience_years": profile.get("total_professional_years"),
            "education": profile.get("education", []),
            "rank": rr.rank if rr else None,
            "overall_score": round(rr.overall_score, 1) if rr else None,
            "skills_score": round(rr.skills_match_score, 1) if rr else None,
            "matched_skills": rr.matched_skills if rr else [],
            "missing_skills": rr.missing_skills if rr else [],
            "justification": rr.justification if rr else None,
            "retrieval_score": sim_map.get(c.id, 0.0),
        })

    job_rows = [
        {"id": j.id, "title": j.title, "department": j.department, "status": j.status}
        for j in jobs
    ]

    answer = answer_query(
        question=payload.question,
        candidates=candidate_rows,
        job_roles=job_rows,
    )

    return {
        "answer": answer,
        "candidate_count": len(candidates),
        "retrieved_count": len(retrieved),
        "retrieval_mode": retrieval_mode,
        "retrieved_candidates": [
            {"id": c.id, "name": c.name, "score": sim_map.get(c.id, 0.0)}
            for c in retrieved
        ],
    }
