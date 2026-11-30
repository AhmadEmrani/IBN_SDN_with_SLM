"""Future Network Digital Twin boundary; the Stage 6G provider is unavailable.

A future implementation must bind decisions to both the exact revision and
reserved execution plan, validate snapshot freshness immediately before writes,
and explicitly handle delete, compensation and repair transitions.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


@dataclass(frozen=True)
class TwinValidationRequest:
    operation_id: str
    revision_id: str
    definition_hash: str
    plan_hash: str
    network_id: str
    operation_type: str


@dataclass(frozen=True)
class TwinValidationResult:
    status: Literal['pass', 'conflict', 'unsafe', 'unknown']
    reason_code: str
    snapshot_id: str | None = None
    definition_hash: str | None = None
    plan_hash: str | None = None
    valid_until: datetime | None = None


class TwinValidator(Protocol):
    def available(self) -> bool: ...
    def validate(self, request: TwinValidationRequest) -> TwinValidationResult: ...


class UnavailableTwin:
    def available(self) -> bool:
        return False

    def validate(self, request: TwinValidationRequest) -> TwinValidationResult:
        return TwinValidationResult('unknown', 'DIGITAL_TWIN_REQUIRED')
