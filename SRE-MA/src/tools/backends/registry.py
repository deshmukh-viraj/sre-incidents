"""
tools/backends/registry.py
--------------------------
environment pack loader. SRE_ENVIRONMENT selects the pack in
config/environments.yaml; each pack names its metrics/logs/traces backend,
endpoint and bounds. swapping a backend or environment is a config change
no node, prompt or adapter edit.
"""

import os
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

from src.tools.backends.base import BackendConfig, LogsBackend, MetricsBackend, TracesBackend
from src.tools.backends.opensearch import OpenSearchBackend

_ADAPTERS = {}  

PACK_FILE = Path(__file__).resolve().parents[3] / "config" / "environments.yaml"


def _load_pack(pack_name: str) -> Dict:
    with open(PACK_FILE) as fh:
        packs = yaml.safe_load(fh) or {}
    if pack_name not in packs:
        raise ValueError(f"unknown environment pack '{pack_name}' in {PACK_FILE}: {sorted(packs)}")
    return packs[pack_name]


def active_environment() -> str:
    return os.getenv("SRE_ENVIRONMENT", "sandbox")


def _adapter_class(kind: str, adapter_name: str):
    if not _ADAPTERS:
        from src.tools.backends.prometheus import PrometheusBackend
        from src.tools.backends.loki import LokiBackend
        from src.tools.backends.tempo import TempoBackend
        from src.tools.backends.jaeger import JaegerBackend
        _ADAPTERS.update({
            ("metrics", "prometheus"): PrometheusBackend,
            ("logs", "loki"): LokiBackend,
            ("logs", "opensearch"): OpenSearchBackend,
            ("traces", "tempo"): TempoBackend,
            ("traces", "jaeger"): JaegerBackend,
        })
    cls = _ADAPTERS.get((kind, adapter_name))
    if cls is None:
        raise ValueError(f"no {kind} adapter named '{adapter_name}'")
    return cls


_BACKEND_CACHE: dict = {}


def get_backend(kind: str) -> Optional[Any]:
    """configured backend instance (MetricsBackend | LogsBackend | TracesBackend)
    for the active environment, or None if disabled. concrete type depends on kind."""
    if kind in _BACKEND_CACHE:
        return _BACKEND_CACHE[kind]
    pack = _load_pack(active_environment())
    section = pack.get(kind) or {}
    if not section.get("enabled", True):
        _BACKEND_CACHE[kind] = None
        return None
    cfg = BackendConfig(
        kind=kind,
        adapter=section.get("adapter", kind),
        url=section["url"],
        timeout_s=float(section.get("timeout_s", 10.0)),
        max_rows=int(section.get("max_rows", 100)),
        enabled=True,
        index_pattern=section.get("index_pattern", "otel-logs-*"),
        label_style=section.get("label_style") or pack.get("label_style", "fintech"),
    )
    backend = _adapter_class(kind, cfg.adapter)(cfg)
    _BACKEND_CACHE[kind] = backend
    return backend


def service_tier(service: str) -> Optional[str]:
    """tier for a service from the active environment's service_catalog
    (stateless_app | stateful_data | monitoring). None = not in the catalog,
    which per the act-rule defaults to the human gate."""
    try:
        pack = _load_pack(active_environment())
        return (pack.get("service_catalog") or {}).get(service)
    except Exception:
        return None


def reset_cache():
    """drop cached instances (used by tests and after config changes)."""
    _BACKEND_CACHE.clear()

def discover_evidence_capabilities() -> Dict[str, Any]:
    """
    describe the evidence sources configured in the active environment.r
    reads adapter configuration and each adapter's declared capabilitiet.
    this function does not issue queries or test remote connectivity.
    """
    environment = active_environment()

    try:
        pack = _load_pack(environment)
    except Exception as exc:
        return {
            "status": "configuration_error",
            "environment": environment,
            "sources": {},
            "error": str(exc),
        }

    sources = {}

    for kind, section in pack.items():
        if not isinstance(section, dict):
            continue

        # only consider entries that look like backend configurations.
        if not any(key in section for key in ("adapter", "url", "enabled")):
            continue

        adapter = section.get("adapter")

        if section.get("enabled", True) is False:
            sources[kind] = {
                "status": "disabled",
                "adapter": adapter,
                "capabilities": [],
            }
            continue

        if not section.get("url"):
            sources[kind] = {
                "status": "unconfigured",
                "adapter": adapter,
                "capabilities": [],
            }
            continue

        try:
            backend = get_backend(kind)

            if backend is None:
                sources[kind] = {
                    "status": "disabled",
                    "adapter": adapter,
                    "capabilities": [],
                }
                continue

            capability_method = getattr(
                backend, "supported_capabilities", None
            )

            if not callable(capability_method):
                sources[kind] = {
                    "status": "unsupported_adapter_contract",
                    "adapter": adapter,
                    "capabilities": [],
                }
                continue

            capabilities = capability_method()

            sources[kind] = {
                "status": "configured",
                "adapter": adapter,
                "capabilities": sorted(set(capabilities)),
            }

        except Exception as exc:
            sources[kind] = {
                "status": "configuration_error",
                "adapter": adapter,
                "capabilities": [],
                "error": str(exc),
            }

    return {
        "status": "described",
        "environment": environment,
        "sources": sources,
        "limitations": [
            "Configured capabilities do not prove remote connectivity.",
            "Runtime query failures must be handled by the evidence layer.",
            "An empty query result is not evidence of service health.",
        ],
    }