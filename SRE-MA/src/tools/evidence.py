"""
shared evidence contract for all SRE investigation sources.

Backends keep their native query languages and API's.
They normalize their observations into these models before the evidence is passed to investigation agents.
"""

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field

EvidenceStatus = Literal["ok", "empty", "unavailable", "error", "partial"]

class EvidenceRecord(BaseModel):
    """One normalized observation from an evidence source"""

    kind: str = Field(min_length=1, description="Evidence type: metric, log, trace, event, change, etc.")
    service: Optional[str] = None
    timestamp: Optional[str] = Field(default=None, description="Observation timestamp in ISO-8601 format when available")
    name: Optional[str] = Field(default=None, description="Metric name, log event type, or trace operation name")
    value: Any = Field(default=None, description="Observed metric, texts or structured value")
    unit: Optional[str] = None
    message: Optional[str] = None
    labels: Dict[str, Any] = Field(default_factory=dict)
    attributes: Dict[str, Any] = Field(default_factory=dict)
    evidence_ref: Optional[str] = Field(default=None, description="Source-specific reference, such as a trace ID")

class EvidenceResult(BaseModel):
    """
    Normalized result of one evidence retrieval operation.
    distinguish successfull observations, empty results, unavailable sources, query errors and results
    """

    schema_version: str = '1.0'
    source: str = Field(min_length=1, description="Backend or source identifier, e.g. prometheus, opensearch")
    capability: str = Field(min_length=1, description="Operation performed, e.g. metric_query or log_search")
    status: EvidenceStatus
    service: Optional[str] = None
    query: Optional[str] = None
    time_range: Dict[str, str] = Field(default_factory=dict)
    records: List[EvidenceRecord] = Field(default_factory=list)
    error: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    