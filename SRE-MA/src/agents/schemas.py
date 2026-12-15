from pydantic import BaseModel, Field
from dataclasses import dataclass
from typing import List, Optional, Dict, Any, Literal

class IncidentSummaryOutput(BaseModel):
    severity: str = Field(description="sev1 to sev5")
    summary: str = Field(description="short plain english summary of the incident")
    affected_services : List[str] = Field(description="affected service names")

class HypothesisOutput(BaseModel):
    hypothesis: str = Field(description="root cause in plain english")
    evidence: List[str] = Field(description="signals that support it")
    confidence: float = Field(ge=0.0, le=1.0, description="0 to 1")
    alternative: Optional[str]= Field(default=None, description="other possible cause")
    supporting_runbook: Optional[str]= Field(default=None, description="runbook id")

class DiagnosisOutput(BaseModel):
    hypotheses: List[HypothesisOutput]
    root_cause: Optional[str] = Field(default=None)

class ActionOutput(BaseModel):
    action: str
    tool: str
    params: Dict[str, Any]
    blast_radius: str
    reversible: bool
    requires_approval: bool

class ActionPlanOutput(BaseModel):
    actions: List[ActionOutput]
    root_cause: str
    requires_approval: bool

#retry path, eemediator extracts the propose_remediation call from the scratchpad
class RemediationProposal(BaseModel):
    action: str = Field(description="plain english remediation description")
    tool: str = Field(description="tool name from propose_remediation")
    target_service: str = Field(description="service to act on")
    blast_radius: str = Field(description="pod | service | cluster")


class Hypothesis(BaseModel):
    hypothesis: str = Field(description="plain english root cause")
    evidence: List[str] = Field(default_factory=list, description="Supporting signals/logs")
    confidence: float = Field(ge=0.0, le=1.0)
    alternative: Optional[str] = None
    supporting_runbook: Optional[str] = None


class DiagnoserOutput(BaseModel):
    hypotheses: List[Hypothesis] = Field(default_factory=list)
    root_cause: Optional[str] = None
    diagnosis_summary: Optional[str] = None
    evidence_summary: Optional[str] = None
    blast_analysis: Optional[str] = None
    suggested_remediation_from_context: Optional[str] = None


class CommunicatorOutput(BaseModel):
    status_page_update: str
    war_room_summary: str
    escalation_message: Optional[str] = None

class IncidentContext(BaseModel):
    """incident id and basic details for handoffs and ledger entries"""
    incident_id: str
    alert_name: Optional[str] = None
    severity: Optional[str] = None
    affected_services: List[str] = Field(default_factory=list)
    summary: Optional[str] = None
    started_at: Optional[str] = None

class HypothesisReport(BaseModel):
    """one worker hypothesis with the fields routing needs"""
    hypothesis: str
    evidence: List[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    alternative: Optional[str] = None
    supporting_runbook: Optional[str] = None
    diagnosis_mode: Optional[str] = None
    source: Optional[str] = None

# ActionPlan is the same as ActionPlanOutput use one name
ActionPlan = ActionPlanOutput

@dataclass
class VerificationResult:
    """snapshot after an action moved from execution agent the math is the same"""
    verified: bool
    p99_latency_s: Optional[float] = None
    error_rate: Optional[float] = None
    t_clear: Optional[str] = None
    signal: Optional[str] = None
    healthy_run_len: int = 0

class VerificationChallenge(BaseModel):
    """verifier check of one diagnosis claim"""
    claim: str = Field(description="the diagnosis claim under test")
    disproof_queries: List[str] = Field(default_factory=list,
                                        description="promql using only metric names from the prompt leave empty instead of guessing")
    verdict: Literal["upheld", "contradicted", "unverifiable"]
    confidence: float = Field(ge=0.0, le=1.0)
    reason: Optional[str] = None

class HandoffMessage(BaseModel):
    """one message in the ledger or the human handoff"""
    timestamp: str
    from_worker: str
    to_worker: Optional[str] = None  # None means the message is for the human
    kind: str = Field(description="note or handoff or escalation")
    content: str
    options: List[str] = Field(default_factory=list,
                               description="options for the human when to_worker is None")

class Budget(BaseModel):
    """one budget for the whole run it adds to the existing counters"""
    max_iterations_total: int = 24
    max_tokens_total: int = 400_000
    spent_iterations: int = 0
    spent_tokens: int = 0

    @property
    def iterations_exhausted(self) -> bool:
        return self.spent_iterations >= self.max_iterations_total

    @property
    def tokens_exhausted(self) -> bool:
        return self.spent_tokens >= self.max_tokens_total

    @property
    def exhausted(self) -> bool:
        return self.iterations_exhausted or self.tokens_exhausted

class ExecutionReceipt(BaseModel):
    """receipt for one run or dry run action this is where the sandbox executor plugs in later"""
    action: str
    tool: str
    params: Dict[str, Any] = Field(default_factory=dict)
    success: bool
    dry_run: bool = False
    executed_at: Optional[str] = None
    result: Optional[str] = None
    error: Optional[str] = None
    idem_key: Optional[str] = None
