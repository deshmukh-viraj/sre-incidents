"""
Profile discovered telemetry into evidence-backed SRE concepts.
Classifications are heuristic candidates, not proof of metric meaning,
service health, or incident root cause.
"""

import re
from collections import defaultdict
from typing import Any, Dict, List,Optional, Set, Tuple

VALID_METRIC_TYPES = {"counter", "gauge", "histogram", "summary"}

ROLE_PATTERNS = {
    "latency": (r"duration", r"latency", r"response[_ ]?time", r"processing[_ ]?time", r"elapsed[_ ]?time",),
    "errors": (r"error", r"fail(?:ure|ed)?", r"exception", r"fault", r"reject(?:ed|ion)?",),
    "throughput": (r"request", r"transaction", r"throughput", r"completed", r"invocation", r"processed",),
    "saturation": (r"queue", r"pending", r"waiting", r"pool", r"inflight", r"concurrent", r"backlog",),
    "resource_usage": (r"cpu", r"memory", r"heap", r"disk", r"filesystem", r"utilization", r"allocated",),
    "retries": (r"retry", r"retries", r"redelivery"),
    "availability": (r"availability", r"health", r"ready", r"uptime",),
    "traffic": (r"traffic", r"bytes", r"bandwidth", r"received", r"transmitted",),
}


# label names provide context about how a metric can be broken down.
# they do not establish that a particular label value is unhealthy.
LABEL_DIMENSION_PATTERNS = {
    "service_identity": (r"service", r"namespace", r"job", r"component"),
    "status": (r"status", r"response_code", r"result", r"outcome",),
    "operation": (r"method", r"route", r"endpoint", r"operation", r"span_name",),
    "dependency": (r"upstream", r"downstream", r"peer", r"server_address",r"db_system", r"destination",),
    "instance": (r"instance", r"pod", r"container", r"host",),
    "location": (r"region", r"zone", r"availability_zone",),
}

def _metadata_dict(metadata: Any) -> Dict[str, str]:
    """Normalize prometheus metadata, which may be a dict or list"""
    if isinstance(metadata, list):
        metadata = metadata[0] if metadata else {}
    return metadata if isinstance(metadata, dict) else {}

def observed_labels(series: List[dict]) -> Set[str]:
    """collect labels names actually observed in the return series sampples"""
    return {str(label) for i in series if isinstance(i, dict) for label in i.keys() if label != "__name__"}

def _infer_metric_type(metric_name: str, metadata: Dict[str, Any], series: List[dict], related_metric_names: Set[str]) -> Tuple[str, List[str]]:
    """Infer metric type using metadata"""
    
    declared = str(metadata.get("type", "unknown")).lower().strip()
    if declared in VALID_METRIC_TYPES:
        return declared, ["Metric type reported by backend metadate"]

    name = metric_name.lower()
    labels = observed_labels(series)

    # a bucker series with an observed 'le' lable in histrogram evidence
    if name.endswith("_bucket") and "le" in labels:
        return "histogram", ["Metric has a _bucket suffix, Observed histogram 'le' label "]

    # histogram _count and _sum components are counters
    if name.endswith(("_count", "_sum")):
        base = name.rsplit("_", 1)[0]
        if f"{base}_bucket" in related_metric_names:
            return "counter", ["Metric is a _count/_sum component, Related histogram _bucket metric was discovered"]
        
    if name.endswith("_total"):
        return "counter", ["Metric has conventional _total suffix"]

    return "unknown", ["Available metadata and observed naming conventions, do not establish the metric type"]


def _infer_semantic_role(metric_name: str, metadata: Dict[str, Any]) -> Tuple[str, List[str]]:
    """Rank possible SRE roles using name, HELP text and unit evidence"""

    name = metric_name.lower()
    help_text = str(metadata.get("help", "")).lower()
    unit = str(metadata.get("unit", "")).lower()

    searchable_text = f"{name} {help_text} {unit}"
    scores = defaultdict(int)
    evidence = defaultdict(list)

    for role, patterns in ROLE_PATTERNS.items():
        for pattern in patterns:
            if re.search(pattern, searchable_text):
                scores[role] += 1
                evidence[role].append(f"Matched {pattern!r} in metric name, description or unit")
    
    if not scores:
        return "unknown", ["No explicit SRE role patterns were matched in metric name, description or unit"]
    
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)

    # equal scores mean the profiler can not distiguish the roles,
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return "unknown", ["Ambiguous semantic classification: " + ",".join(role for role, score in ranked if score == ranked[0][1])]
    
    best_role = ranked[0][0]
    return best_role, evidence[best_role]


def _infer_label_diamentions(series: List[dict]) -> Dict[str, List[str]]:
    """group observed label news into useful investigation diamentions"""

    labels = sorted(observed_labels(series))
    diamentions = {}

    for d, patterns in LABEL_DIMENSION_PATTERNS.items():
        matches = [label for label in labels if any(re.search(pattern, label.lower()) for pattern in patterns)]
        if matches:
            diamentions[d] = matches 
    return diamentions


def classify_metric(metric_name:str, metadata:Optional[Dict[str,Any]]=None, series:Optional[List[dict]]=None, related_metric_names: Optional[Set[str]]=None)-> Dict[str,Any]:
    """
    classify one discovered metric without inventing unknown semantics
    Metric type and semantic role are inferred independently, related family names help identify histogram components
    """
    if not isinstance(metric_name, str) or not metric_name.strip():
        raise ValueError("metric_name must be a non-empty string")

    metadata = _metadata_dict(metadata)
    series = ([i for i in series if isinstance(i, dict)] if isinstance(series, list) else [])
    related_metric_names = {str(name).lower() for name in (related_metric_names or set())}
    metric_type, type_evidence = _infer_metric_type(
        metric_name,
        metadata,
        series,
        related_metric_names
    )
    semantic_role, role_evidence = _infer_semantic_role(metric_name, metadata)
    evidence = type_evidence + role_evidence

    if metadata.get("help"):
        evidence.append("Backend HELP description available")
    
    if metadata.get("unit"):
        evidence.append("Backend UNIT metadata available")
    
    if series:
        evidence.append(f"Observed {len(series)} matching series sample(s)")

    # keep existing low/med confidence contract
    if metric_type != "unknown" and semantic_role != "unknown" and metadata.get("type") and metadata.get("help"):
        confidence = "medium"
    else:
        confidence = "low"
    
    return {
        "metric": metric_name, 
        "metric_type": metric_type,
        "semantic_role": semantic_role,
        "unit": str(metadata.get("unit") or "unknown").lower(),
        "description": metadata.get("help", ""),
        "evidence": evidence,
        "confidence": confidence,
        "classification_method": "metadata_and_heuristics",
        "observed_labels": sorted(observed_labels(series)),
        "label_dimensions": _infer_label_diamentions(series),
        "related_metrics": sorted(name for name in related_metric_names if name != metric_name.lower() and name.rsplit("_",1)[0] == metric_name.lower().rsplit("_",1)[0]),
        "series_count": len(series),

    }

def profile_service_telemetry(discovery_result: Dict[str, Any])-> Dict[str, Any]:
    """Profile every metric in a live discovery result, grouped by semantic role."""
    
    if not isinstance(discovery_result, dict):
        raise TypeError("discovery_result must be a dictionary")

    status = discovery_result.get("status")
    if status != "discovered":
        return {
            "status": "discovery_incomplete",
            "discovery_status": status,
            "service": discovery_result.get("service"),
            "profiles": [],
            "groups": {},
            "message": "Cannot profile live service telemetry because discovery did not return a discovered status.",
        }

    metric_names = discovery_result.get("metric_names", [])
    
    if not isinstance(metric_names, list):
        raise TypeError("metric_names must be a list")
    
    metadata_map = discovery_result.get("metric_metadata", {})
    if not isinstance(metadata_map, dict):
        metadata_map = {}
    
    matching_series = discovery_result.get("matching_series", [])
    if not isinstance(matching_series, list):
        matching_series = []

    series_by_metric = defaultdict(list)
    for item in matching_series:
        if isinstance(item, dict) and item.get("__name__"):
            series_by_metric[item["__name__"]].append(item)

    related_names = {name.lower() for name in metric_names if isinstance(name, str)}
    
    profiles = [
        classify_metric(name, metadata_map.get(name), series_by_metric.get(name, []), related_metric_names=related_names,)
        for name in metric_names if isinstance(name, str)
    ]

    groups = defaultdict(list)
    for profile in profiles:
        groups[profile["semantic_role"]].append(profile["metric"])

    return {
        "status": "profiled",
        "service": discovery_result.get("service"),
        "total_metrics": len(profiles),
        "profiles": profiles,
        "groups": dict(groups),
        "limitations": [
            "Semantic roles are heuristic candidates, not proof.",
            "Metric names and HELP descriptions do not establish causality.",
            "Observed labels describe available dimensions, not abnormal values.",
            "Unknown metric types and roles remain explicitly unknown.",
            "Missing metadata does not invalidate a metric.",
            "No health status or root cause is inferred.",
        ],
    }
