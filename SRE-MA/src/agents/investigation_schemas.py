
"""Structured task and report contracts for delegated investigations."""

from typing import List, Literal, Optional, Dict, Any, Literal
from pydantic import BaseModel, Field
from src.tools.evidence import EvidenceRecord


class HypothesisTask(BaseModel):
    """A bounded investigation assignment from the supervisor."""

    task_id: str = Field(min_length=1)
    hypothesis: str = Field(min_length=1)
    question: str = Field(min_length=1)
    target_services: List[str] = Field(default_factory=list)
    context: str = ""
    required_capabilities: List[str] = Field(default_factory=list)
    constraints: List[str] = Field(default_factory=list)
    max_tool_calls: int = Field(default=5, ge=1, le=8)

class HypothesisReport(BaseModel):
    """Evidence-backed result returned by a hypothesis worker."""

    task_id: str = Field(min_length=1)
    status: Literal["completed", "inconclusive", "blocked"]

    conclusion: str = ""
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    supporting_evidence: List[EvidenceRecord] = Field(default_factory=list)
    contradicting_evidence: List[EvidenceRecord] = Field(default_factory=list)

    evidence_gaps: List[str] = Field(default_factory=list)
    recommended_next_check: Optional[str] = None
    tool_observations: List[Dict[str,Any]] = Field(default_factory=list, description="Original tool calls and their returned observations")


class InvestigationDecision(BaseModel):
    """Final decision produced by the investigation supervisor"""
    status: Literal["propose", "escalate"]
    root_cause: Optional[str] = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence_ids: List[str] = Field(default_factory=list)
    contradictions: List[str] = Field(default_factory=list)
    evidence_gaps: List[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    action: Optional[str] = None
    tool: Optional[str] = None
    target_service: Optional[str] = None
    blast_radius: Optional[Literal["pod","service","cluster"]] = None
    flag: Optional[str] = None
    variant: Optional[str] = None