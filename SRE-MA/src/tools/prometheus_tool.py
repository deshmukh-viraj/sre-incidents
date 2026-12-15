"""
tools/prometheus_tool.py
------------------------
the front door for metric queries. The actual PromQL lives in the
prometheus backend adapter (src/tools/backends/prometheus.py); this
module turns a capability request (like "p99 latency for service X over
the last 5m") into a plain value.

The function names and signatures here are the ones the rest of the
repo has always used, so callers and tests keep working.
"""

import os
from typing import Any, Dict, Optional
from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("SRE_ENVIRONMENT", os.getenv("SRE_ENVIRONMENT", "fintech_sim"))

from src.tools.backends.registry import get_backend 

_PROMETHEUS_URL = None


def prometheus_url() -> str:
    global _PROMETHEUS_URL
    if _PROMETHEUS_URL is None:
        backend = get_backend("metrics")
        _PROMETHEUS_URL = backend.url if backend else os.getenv("PROMETHEUS_URL", "http://localhost:9090")
    return _PROMETHEUS_URL


def _instant_query(promql: str) -> Optional[float]:
    """run a quick metric query and just get the number back."""
    backend = get_backend("metrics")
    if backend is None:
        return None
    return backend.instant(promql)


def _series_query(promql: str, cap: int = 8) -> Optional[list]:
    """run a quick query and get per-series {labels, value} rows back the read
    for label BREAKDOWN (which flag key/variant evaluates, which route errors),
    where a single scalar is ambiguous by construction."""
    backend = get_backend("metrics")
    labeled = getattr(backend, "labeled_instant", None)
    if labeled is None:
        return None
    return labeled(promql, cap=cap)

def _rpc_signal_queries(service: str, window: str) -> Dict[str, str]:
    """build RPC metric queries for services exposing gRPC telemetry"""
    sel = f'{{service_name="{service}"}}'

    return {
        "p99_latency_s": (
            f"histogram_quantile(0.99, " 
            f"sum(rate(rpc_server_call_duration_seconds_bucket{sel}[{window}])) by (le))"
        ),
        "p50_latency_s": (
            f"histogram_quantile(0.50, "
            f"sum(rate(rpc_server_call_duration_seconds_bucket{sel}[{window}])) by (le))"
        ),
        "error_rate": (
            f'sum(rate(rpc_server_call_duration_seconds_count{{service_name="{service}",'
            f'rpc_response_status_code!~"OK|STATUS_CODE_UNSET"}}[{window}])) / '
            f"sum(rate(rpc_server_call_duration_seconds_count{sel}[{window}]))"
            ),
        "rps": f"sum(rate(rpc_server_call_duration_seconds_count{sel}[5m]))",
    }

def build_preflight_queries(service: str, window: str = "5m"):
    """
    discover the service's live metric family and build bounded prefloght queries 
    using the active Prometheus backend.
    """
    backend = get_backend("metrics")
    if backend is None or not service:
        return [], {"sttus": "backend is unavailable"}

    try:
        discovery = backend.discover_service(service=service, max_metrics=200)
    except Exception as e:
        return [], {"status": "discovery failed", "error": str(e)}
    
    if discovery.get("status") != "discovered":
        return [], {"status": discovery.get("status", "discovery_failed")}
    
    names = set(discovery.get("metric_names", []))

    #RPC family, require both histogram and count metrics
    rpc_metrics = {
        "rpc_server_call_duration_seconds_bucket",
        "rpc_server_call_duration_seconds_count"
    }
    matchers = discovery.get("service_matchers", [])
    has_service_name = any(item.get("label")=="service_name" and item.get("value") == service for item in matchers)
    
    if rpc_metrics.issubset(names) and has_service_name:
        rpc = _rpc_signal_queries(service, window)

        return [
            ("error_rate", rpc["error_rate"]),
            ("p99_latency_s", rpc["p99_latency_s"])
        ], {
            "status": "selected", 
            "family": "rpc",
        }

    otel_http = {
        "http_server_request_duration_seconds_bucket",
        "http_server_request_duration_seconds_count",
    }

    if otel_http.issubset(names):
        try: 
            queries = [
                ("error_rate", backend.template("error_rate", service=service, window=window)),
                ("p99_latency_s", backend.template("p99_latency", service=service, window=window)),
                ("throttle_error_rate", backend.template("throttle_error_rate", service=service, window=window))
            ]
            return queries, {"status": "selected", "family": "rpc"}
        
        except KeyError as e:
            return [], {"status": "template_unavailable", "error": str(e)}
    
    return [], {
        "status": "unsupported_metric_family", 
        "discovered_metrics": sorted(names)
    }


def collect_incident_signals(service: str, window: str = "5m") -> Dict[str, Any]:
    """
    grabs all the important metrics for a service in one go.
    returns a dict so the detector agent has an easy time.
    capability exprs come from the adapter's template registry; execution goes
    through _instant_query so callers/tests can intercept at one seam.
    """
    backend = get_backend("metrics")
    if backend is None:
        return {"service": service}

    def q(capability: str, **params) -> Optional[float]:
        try:
            expr = backend.template(capability, service=service, window=window, **params)
        except KeyError:
            return None
        return _instant_query(expr)

    signals: Dict[str, Any] = {
        "service": service,
        "p99_latency_s": q("p99_latency"),
        "p50_latency_s": q("p50_latency"),
        "error_rate": q("error_rate"),
        "throttle_error_rate": q("throttle_error_rate"),
        "rps": q("rps"),
        "circuit_breaker_state": q("circuit_breaker_state"),
        "slo_budget_remaining": q("slo_budget_remaining"),
        "db_pool_utilization": q("db_pool_utilization"),
        "service_memory_mb": round(val / 1_000_000, 1) if (val := q("service_memory_bytes")) else None,
    }

    # gRPC-only services (otel-demo Go backends) export rpc_server_* and no
    # http_server_* series; without this fallback p99/error_rate are always None.
    if signals["p99_latency_s"] is None:
        sel = f'{{service_name="{service}"}}'
        rpc_queries = _rpc_signal_queries(service, window)

        fallback_used = False
        for key, expr in rpc_queries.items():
            if signals.get(key) is None:
                fallback = _instant_query(expr)
                if fallback is not None:
                    signals[key] = fallback
                    fallback_used = True
        if fallback_used:
            signals["rpc_fallback"] = True

    #gateway special case + payment metric names from the config pack
    from src.config.loader import config_pack
    pack = config_pack()
    gateways = pack.get("gateway_services") or ("payment_gateway", "api_gateway")
    pay_metrics = pack.get("payment_metrics") or {}

    if service in gateways:
        pay_window = window if window != "5m" else "10m"
        signals["payment_decline_rate"] = _instant_query(backend.template(
            "payment_decline_rate", service=service, window=pay_window,
            metric=pay_metrics.get("decline_counter")))
        signals["fraud_model_latency_p99"] = _instant_query(backend.template(
            "fraud_model_latency_p99", service=service, window=window,
            metric=pay_metrics.get("fraud_latency_histogram")))

    return signals
