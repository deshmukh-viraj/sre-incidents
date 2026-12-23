"""Langchain adapter. keep bind_tools and with_structured_output on ChatIOpenAI"""

import os
from threading import Lock
from urllib.parse import urlsplit

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI
from pydantic import Field, PrivateAttr

from src.llm.gateway import Gateway

PREFERRED = {"primary": "codecraft", "worker": "openrouter", "communicator": "openrouter"}
OTHER = {"openrouter": "codecraft", "codecraft": "openrouter"}

_lock = Lock()
_gateway = None

def scheduler():
    global _gateway
    with _lock:
        if _gateway is None:
            _gateway = Gateway()
        return _gateway

def _settings(name):
    if name == "codecraft":
        url = os.getenv("base_url")
        model = os.getenv("LLM_MODEL_CC")
        key = os.getenv("CODECRAFT_API_KEY")
    elif name == "openrouter":
        url = os.getenv("OPENROUTER_API_BASE") or os.getenv("OPENAI_API_BASE")
        model = os.getenv("LLM_MODEL_OPENROUTER")
        key = os.getenv("OPENROUTER_API_KEY")
    else:
        raise ValueError("Unknown LLM provider")
    
    if not all(value and value.strip() for value in (url, model, key)):
        raise ValueError(f"Check {name} API base, model and key configuration")
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.scheme not in {"http", "https"} or parsed.username:
        raise ValueError(f"Invalid {name} API base")
    return dict(model=model, api_key=key, base_url=url, max_retries=0, disable_streaming=True, timeout=scheduler().budget)


# keep tool calls and structured reports on the same path
class GatewayChat(ChatOpenAI):
    """All non streaming requests, including bound tools and schemas, use one policy"""

    gateway_role: str = Field(exclude=True)
    _alternate: ChatOpenAI | None= PrivateAttr(default=None)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if kwargs.get("stream") or kwargs.get("streaming"):
            raise ValueError("streaming requests are unsupported by this gateway")
        role = self.gateway_role
        routes = {PREFERRED[role]: self}
        if self._alternate is not None:
            routes[OTHER[PREFERRED[role]]] = self._alternate
        
        def send(name, remaining):
            params = dict(kwargs)
            params["timeout"] = remaining
            result = ChatOpenAI._generate(routes[name], messages, stop=stop, run_manager=run_manager, **params)
            for generation in result.generations:
                generation.message.response_metadata["sre_provider"] = name
            return result
        
        return scheduler().call(role, tuple(routes), send)
    
    _agenerate = BaseChatModel._agenerate


def routed_llm(role, temperature):
    if not role in PREFERRED:
        raise ValueError(f"Unknown LLM role: {role}")
    allowed = {r.strip() for r in os.getenv("LLM_FALLBACK_ROLES","").split(",") if r.strip()}
    if not allowed.issubset(PREFERRED):
        raise ValueError("Invalid LLM_FALLBACK_ROLES")
    preferred = PREFERRED[role]
    primary_settings = _settings(preferred)
    model = GatewayChat(gateway_role=role, temperature=temperature, **primary_settings)
    if role in allowed:
        settings = _settings(OTHER[preferred])
        if settings["base_url"].rstrip("/") == primary_settings["base_url"].rstrip("/"):
            raise ValueError("Fallback requires two separate endpoints")
        model._alternate = ChatOpenAI(temperature=temperature, **settings)
    return model