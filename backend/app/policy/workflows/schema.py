from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class WorkflowRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    text: str = Field(min_length=1, max_length=4000)
    network_id: Literal['lab', 'diamond'] = 'diamond'
    execution_mode: Literal['human_approval', 'full_automation'] = 'human_approval'
    top_k: Literal[3] = 3


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    candidate_hash: str = Field(pattern=r'^[0-9a-f]{64}$')
