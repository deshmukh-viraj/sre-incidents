"""queue, rate-limit, failover, and retry individual LLM API calls inside one python process"""

import logging
import math
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from random import uniform
from threading import Condition
from time import monotonic, time

from openai import APIConnectionError, APIStatusError

log = logging.getLogger(__name__)
PRIORITY = {"primary": 0, "worker": 1, "communicator": 2}
MAX_ATTEMPTS = 4
PERMANENT_ERRORS = frozenset({"daily_quota", "insufficient_quota", "billing_hard_limit_reached", "free_model_daily_limit", "openrouter_free_model_daily"})
_investigation_end = ContextVar("investigation_end", default=math.inf)

class Unavailable(RuntimeError):
    """The model request could not finish inside the configured capacity budget"""

def positive(name, default):
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value

@contextmanager
def investigation_budget():
    """share a monotonic LLM deadline across planning, workers and synthesis"""
    secs = positive("LLM_INVESTIGATION_SECONDS", 300)
    token = _investigation_end.set(min(_investigation_end.get(), monotonic() + secs))
    try:
        yield
    finally:
        _investigation_end.reset(token)

    
def _seconds(raw):
    try:
        value = float(raw)
    except (ValueError, TypeError, OverflowError):
        try:
            value = parsedate_to_datetime(str(raw)).timestamp() - time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0.0
    
    return value if math.isfinite(value) and value > 0 else 0.0

KNOWN_LIMIT_SOURCES = frozenset({
    "upstream_provider_shared_pool", "openrouter_free_tier_per_minute",
    "openrouter_guardrail_rate_limit", "openrouter_in_flight_budget",
    "openrouter_key_limit", "openrouter_credits",
})

def _retry_decision(exc):
    """return a minimum delay in seconds, or nonoe for a permanent failure"""
    if isinstance(exc, APIConnectionError):
        return 0.0, "connection"
    if not isinstance(exc, APIStatusError):
        return None, "unknown"
    
    body = exc.body if isinstance(exc.body, dict) else {}
    error = body.get("error", body)
    error = error if isinstance(error, dict) else {}
    meta = error.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    raw = meta.get("limit_source")
    source = raw if isinstance(raw, str) and raw in KNOWN_LIMIT_SOURCES else "unknown"
    codes = (error.get("code"), error.get("type"), raw, meta.get("provider_error_code"))
    
    if any(str(code) in PERMANENT_ERRORS for code in codes):
        return None, "quota_exhausted"
    
    if exc.status_code not in {408, 429, 500,502,503,504}:
        return None, source
    
    nested = meta.get("headers")
    nested = {str(k).lower(): v for k, v in nested.items()} if isinstance(nested, dict) else {}
    headers = (exc.reponse.headers, nested) 
    delay = _seconds(meta.get("retry_after_seconds"))
    for h in headers:
        if str(h.get("x-should-retry", "")).strip().lower() == "false":
            return None, source
        delay = max(delay, _seconds(h.get("retry-after")), _seconds(h.get("retry-after-ms")) / 1000)
    
    if not delay and exc.status_code == 429:
        for h in headers:
            reset = _seconds(h.get("x-ratelimit-reset"))
            if reset > 1e12:
                reset /= 1000

            delay = max(delay, reset - time() if reset > 1e9 else reset)
    return delay, source

def retry_floor(exc):
    """keep the existing numeric interface for callers and tests"""
    return _retry_decision(exc)[0]

#recording provider capacity and waiting callers
@dataclass
class Pool:
    rpm: int
    parallel: int
    active: int = 0
    next_start: float = 0.0
    reopen: float = 0.0
    failures: int = 0
    probing: bool = False

    def ready_at(self):
        if self.probing or self.active >= self.parallel:
            return math.inf
        return max(self.next_start, self.reopen)

@dataclass(eq=False)
class Ticket:
    role: str
    routes: tuple[str, ...]
    arrival: float
    deadline: float

#choose an eligible route
#the two providers have separate capacity. a healthy primary stays preffered even while pacing
class Gateway:
    """one shared scheduler for all inicidents in this python process.
    eligible callers queue by priority, the FIFO with 15 seconds
    """
    def __init__(self):
        self.pools = {
            name: Pool(positive(name.upper() + "_RPM",15), positive(name.upper() + "_MAX_INFLIGHT",3))
            for name in ("openrouter", "codecraft")
        }
        self.condition = Condition()
        self.pending = []
        self.capacity = positive("LLM_QUEUE_SIZE", 24)
        self.wait = positive("LLM_QUEUE_SECONDS", 30)
        self.budget = positive("LLM_CALL_SECONDS", 90)
    
    def _route(self, ticket, now):
        for name in ticket.routes:
            pool = self.pools[name]
            if not pool.failures or pool.ready_at() <= now:
                return name
        return min(ticket.routes, key=lambda name: self.pools[name].ready_at())

    # reserve the capacity before sending
    def _reserve(self, ticket):
        with self.condition:
            if sum(t.routes[0] == ticket.routes[0] for t in self.pending) >= self.capacity:
                log.warning("llm queue_full provider=%s role=%s", ticket.routes[0], ticket.role)
                raise Unavailable("LLM queue full")
            self.pending.append(ticket)
            log.debug("llm enqueued role %s queue_depth=%d", ticket.role, len(self.pending))
            try:
                while True:
                    now = monotonic()
                    earliest = min(max(self.pools[r].next_start, self.pools[r].reopen) for r in ticket.routes)
                    if max(now, earliest) >= ticket.deadline:
                        log.warning("llm wait_exhausted role %s", ticket.role)
                        raise Unavailable("llm queue deadline expired")
                    
                    name = self._route(ticket, now)
                    pool = self.pools[name]
                    ready = pool.ready_at()
                    if ready <= now:
                        eligible = (t for t in self.pending if t.deadline > now and self._route(t, now) == name)
                        first = min(eligible, key=lambda t: (max(0, PRIORITY[t.role] - int((now - t.arrival) / 15)), t.arrival))
                        if first is ticket:
                            pool.active += 1
                            pool.next_start = now + 60.0 / pool.rpm
                            probe = bool(pool.failures)
                            pool.probing = probe
                            return name, probe

                    wake = [self.pools[r].ready_at() for r in ticket.routes]
                    wake = [t for t in wake if now < t < math.inf]
                    self.condition.wait(min([ticket.deadline, *wake]) - now)
            finally:
                self.pending.remove(ticket)
                self.condition.notify_all()
                 
    # release the slot and update the circuit braker
    def _release(self, name, probe, floor, succeeded):
        with self.condition:
            pool = self.pools[name]
            pool.active -= 1
            if probe:
                pool.probing = False
            if floor is not None:
                if probe or pool.failures == 0:
                    pool.failures = min(6, pool.failures + 1)
                backoff = min(32, max(floor, 1) * 2 ** (pool.failures - 1))
                delay = max(floor, backoff) + uniform(0.05, 0.5)
                now = monotonic()
                pool.reopen = max(pool.reopen, now + delay)
                log.warning("llm cooldown provider=%s delay_s=%.2f", name, pool.reopen - now)

            elif probe and succeeded and pool.reopen <= monotonic():
                pool.failures = 0
                pool.reopen = 0
            self.condition.notify_all()

    # send one model request per attempt
    def call(self, role, routes, send):
        """retry only the inference call. every attempt must obtain a new slot"""
        deadline = min(monotonic() + self.budget, _investigation_end.get())
        for attempt in range(1, MAX_ATTEMPTS + 1):
            start = monotonic()
            ticket = Ticket(role, routes, start, min(deadline, start + self.wait))
            name, probe = self._reserve(ticket)
            began = monotonic()
            floor, succeeded = None, False
            try:
                if began >= deadline:
                    raise Unavailable("LLM call budget exhausted")
                result = send(name, deadline - began)
                if monotonic() >= deadline:
                    raise Unavailable("Late model response outside inference budget")
                succeeded = True
                usage = (getattr(result, "llm_output", None) or {}).get("token_usage") or {}
                log.info("llm usage provider=%s role=%s tokens=%s", name, role, usage.get("total_tokens"))
                return result
            except (APIConnectionError, APIStatusError) as ex:
                floor , source = _retry_decision(ex)
                log.warning("llm rejected provider=%s role=%s status=%s source=%s attempt=%s fallback=%s", 
                name, role, getattr(ex, "status_code", "connection"), source, attempt, name != routes[0], floor is not None, floor)
                
                if floor is None:
                    raise
                log.warning("llm transient provider=%s role=%s status=%s attempt=%d", name, role, getattr(ex, "status_code", "connection"), attempt)
            finally:
                self._release(name, probe, floor, succeeded)
                log.info("llm provider=%s role=%s attempt=%d fallback=%s probe=%s wait_s=%.3f elapsed_s=%.3f ok=%s", name, role, attempt, name != routes[0], probe, began - start, monotonic() - began, succeeded)
        
        raise Unavailable("LLM provider attempts exhausted")

