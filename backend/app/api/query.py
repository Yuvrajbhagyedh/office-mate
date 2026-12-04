"""Question-answering endpoint (any authenticated user)."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from ..core import pipeline
from ..core.auth import get_current_user
from ..core.llm import LLMBusy, LLMNotConfigured, LLMQuotaExceeded
from ..logging_config import get_logger
from ..schemas import AskRequest, AskResponse
from ..storage.users import UserRecord

logger = get_logger(__name__)
router = APIRouter(prefix="/api", tags=["query"])


# Plain `def` (not async): the pipeline makes blocking Gemini/Qdrant calls, so
# FastAPI must run it in its threadpool instead of on the event loop — otherwise
# one slow LLM call freezes every other request.
@router.post("/ask", response_model=AskResponse)
def ask(
    request: AskRequest,
    _: Annotated[UserRecord, Depends(get_current_user)],
) -> AskResponse:
    try:
        response = pipeline.answer_question(
            question=request.question,
            document_ids=request.document_ids,
            top_n=request.top_n,
        )
    except LLMNotConfigured as exc:
        logger.error("AI provider not configured", extra={"extra": {"error": str(exc)}})
        raise HTTPException(
            status_code=503,
            detail="The assistant isn't set up correctly (AI key or model). Please tell the admin.",
        )
    except LLMQuotaExceeded as exc:
        logger.error("AI provider quota used up", extra={"extra": {"error": str(exc)[:500]}})
        raise HTTPException(
            status_code=429,
            detail="The assistant has hit today's AI usage limit. Please try again later.",
        )
    except LLMBusy as exc:
        logger.warning("AI provider busy", extra={"extra": {"error": str(exc)[:500]}})
        raise HTTPException(
            status_code=503,
            detail="The assistant is busy right now. Please try again in a moment.",
        )
    except Exception:  # noqa: BLE001
        logger.exception("Query failed")
        raise HTTPException(
            status_code=500,
            detail="Something went wrong answering that. Please try again.",
        )

    logger.info(
        "Answered question",
        extra={
            "extra": {
                "grounded": response.grounded,
                "citations": len(response.citations),
                "timings_ms": response.timings_ms,
            }
        },
    )
    return response
