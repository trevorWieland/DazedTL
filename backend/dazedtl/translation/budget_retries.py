"""Per-send quotes and retry limits for runs signed against a project budget."""

import math
import time

from dazedtl.compatibility import plamo, transmission
from dazedtl.compatibility.provider_responses import error_evidence

from . import project_budget
from .files import digest
from .requests import quote

MAX_ATTEMPTS = 3
LOST_LIMIT = 0.05
NO_ROOM = "The project budget cannot cover this request. Review the remaining work in DazedTL."


def supports_lost(configuration):
    # Anthropic's tokenizer counts a sample for the whole estimate. No
    # comparable per-request count proves a lost call is below LOST_LIMIT.
    # A PLaMo document can contain several already-paid calls.
    return (
        configuration.get("mode") == "live"
        and configuration.get("protocol") != "anthropic"
        and configuration.get("requestFormat") != plamo.POLICY
    )


def estimate(job, configuration, requests):
    """Price these payloads at the frozen rates without assuming cache hits."""
    from util.translation import approximate_tokens, claude_prompt_cache

    batch = configuration["mode"] == "batch"
    claude = configuration.get("protocol") == "anthropic"
    cache = (
        claude_prompt_cache(
            [row["params"] for row in requests], "anthropic", configuration["model"]
        )
        if claude and batch
        else None
    )
    cost = quote(
        requests,
        configuration,
        job["quote"].get("route") if batch else None,
        approximate_tokens,
        cache=cache,
        prompts={"cache_read_tokens": 0, "cacheable_tokens": 0},
    )["cost"]
    if claude:
        # The local encoder may undercount Claude. Reserve at least the
        # submitted rows' share of the reviewed, provider-counted total.
        reviewed = job["quote"]
        count = reviewed.get("requests") or len(requests)
        cost = max(cost, reviewed["cost"] * (len(requests) / count))
    return cost


def reserve(workspace, job, configuration, requests, *, retry="", attempt=1):
    """Reserve the payloads about to be sent, including delivered context
    and clarifications. Use the quote's output allowance and no cache hits.
    First sends draw on the run's allocation. Extras have distinct, one-use
    keys so a restart cannot pay again for the same attempt."""
    ids = [row["id"] for row in requests]
    cost = estimate(job, configuration, requests)
    if not retry:
        return project_budget.reserve_send(workspace, job, ids, cost)
    if retry == "lost" and (
        not supports_lost(configuration)
        or not 0 < cost <= LOST_LIMIT
        or not project_budget.can_retry_uncertain(workspace, job)
    ):
        return False
    return project_budget.reserve_retry(
        workspace, job, digest([ids, attempt]), cost, ids
    )


def possible(job, identity, params):
    """A multi-call document can already have paid translations for earlier
    lines. Never resend it or risk a second duplicate after a lost reply."""
    history = job.get("live_retries", {}).get(identity, [])
    return (
        job.get("budget_id")
        and not plamo.is_document(params)
        and len(history) + 1 < MAX_ATTEMPTS
        and "lost" not in history
    )


def transport(tries, error):
    """Which failures can pass on another attempt. A provider refusing
    payment can report 429 too. A lost connection or a gateway timeout may
    be billable, and needs the user's separate duplicate-cost choice."""
    status, outcome = transmission.ended(tries, error)
    if status == transmission.RATE_LIMITED:
        detail = error_evidence(error.__cause__ or error)
        if any(
            word in str(detail.get(key, "")).lower()
            for word in (
                "insufficient_quota",
                "billing",
                "insufficient balance",
                "out of credits",
            )
            for key in ("code", "type", "message")
        ):
            return ""
    if transmission.temporary(status, outcome):
        return "transient"
    if outcome == "maybe" and (
        status in {408, 500, 502, 503, 504, 524, 529}
        or (tries and tries[-1] == ("maybe", None))
        or isinstance(error.__cause__ or error, (TimeoutError, ConnectionError))
    ):
        return "lost"
    return ""


def waited(stopped, error, attempt):
    """Observe the SDK's Retry-After by the engine's rule and back off,
    checking for a stop throughout the wait."""
    from util.translation import RETRY_AFTER_LIMIT, RETRY_DELAY, _retry_delay

    seconds = min(
        RETRY_AFTER_LIMIT, max(_retry_delay(error), RETRY_DELAY * 2 ** (attempt - 1))
    )
    for _ in range(math.ceil(seconds * 5)):
        if stopped():
            return False
        time.sleep(0.2)
    return not stopped()
