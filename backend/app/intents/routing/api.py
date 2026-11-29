"""BGE candidate routing endpoint, separate from few-shot search."""
import os
from fastapi import HTTPException, APIRouter
from pydantic import BaseModel, ConfigDict, Field
from app.intents.retrieval.retriever_api import _encoder
from app.intents.retrieval.service import BGE_MODEL
from app.intents.routing.service import route_intent

router = APIRouter()


class RouteCandidatesRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=4000)


@router.post('/v1/route-candidates')
def route_candidates(request: RouteCandidatesRequest):
    try:
        return route_intent(request.text, encoder=_encoder(), model_id=os.getenv('LLNET_BGE_MODEL', BGE_MODEL))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise HTTPException(503, detail={'code': 'routing_index_unavailable'}) from exc
