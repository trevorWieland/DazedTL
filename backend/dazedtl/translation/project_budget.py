"""Profile-signed project spending authority for Assistant-led and Manual runs.

One lock and one atomic record cover approval, every worker's reservations
and their settlement. A run reserves its quote first. Each send moves funds
from that reserve to an attempt, topping up for delivered context or retries.
The worker saves evidence before settling the attempt. A crash may therefore
leave money reserved, never free it for a second send.
"""

import math
import uuid
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from dazedtl.compatibility.estimate_prices import usage_cost
from dazedtl.storage import exclusive, write_json

from . import approval
from .files import digest, read_json

# Keep sub-cent prices as integer nanodollars; round exposure up, never down.
USD = 1_000_000_000
CENT = USD // 100
INSUFFICIENT = "The project budget doesn't cover this estimate. Review the budget in Project status."
CHANGED = "The project budget changed. Refresh Progress before continuing."


def _amount(cost):
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        raise ValueError("The request has no valid USD price.")
    return int((Decimal(str(cost)) * USD).to_integral_value(rounding=ROUND_CEILING))


def _path(workspace, project_id):
    return Path(workspace) / "translation/budgets" / (digest(project_id) + ".json")


def _generation(workspace, connection_id):
    from dazedtl.settings.execution import saved_connections

    if not connection_id or not (workspace / "settings/settings.json").exists():
        return None
    return next(
        (
            item.get("credential_generation", "")
            for item in saved_connections(workspace)
            if item.get("id") == connection_id
        ),
        None,
    )


def _revoke(record, reason):
    record.update(status="revoked", reason=reason)
    for run in record["runs"].values():
        run["unsent"] = 0


def _read(path, project_id):
    if not path.exists() and not path.is_symlink():
        return None
    value = approval.opened(path.parents[2], read_json(path))
    if (
        not value
        or value.get("project_id") != project_id
        or value.get("project_budget") != 1
    ):
        raise ValueError(
            "The project budget could not be verified. No new spending was authorized."
        )
    if value["status"] != "revoked" and value.get(
        "credential_generation"
    ) != _generation(path.parents[2], value.get("connection_id")):
        _revoke(value, "This budget ended because the saved API connection changed.")
    return value


def _save(path, record):
    write_json(path, approval.sealed(path.parents[2], record))


def _totals(record):
    spent = reserved = 0
    for run in record["runs"].values():
        spent += run["spent"]
        reserved += (
            run["unsent"]
            + run["unknown"]
            + sum(attempt["cost"] for attempt in run["pending"].values())
        )
    return spent, reserved, record["limit_cents"] * CENT - spent - reserved


def _view(record):
    spent, reserved, remaining = _totals(record)
    return {
        **{
            key: record[key]
            for key in (
                "id",
                "scope",
                "status",
                "reason",
                "limit_cents",
                "retry_uncertain",
            )
        },
        "spent": spent / USD,
        "reserved": reserved / USD,
        "remaining": max(0, remaining) / USD,
    }


def view(workspace, project_id):
    record = _read(_path(workspace, project_id), project_id)
    return _view(record) if record else None


def update(workspace, project_id, budget_id, *, revoke):
    path = _path(workspace, project_id)
    with exclusive(path.with_suffix(".lock")):
        record = _read(path, project_id)
        if not record or record["id"] != budget_id or record["status"] == "revoked":
            raise ValueError(CHANGED)
        if revoke:
            _revoke(record, "No further requests may use this budget.")
        elif record["status"] != "paused":
            raise ValueError(CHANGED)
        elif _totals(record)[2] < 0:
            raise ValueError(INSUFFICIENT)
        else:
            record.update(status="active", reason="")
        _save(path, record)
        return _view(record)


def _scope(job):
    return digest([job.get("method"), job["configuration"], job["quote"].get("route")])


def _binding(job):
    return digest([job["plan_sha256"], job["quote"], _scope(job)])


def _new(workspace, job, options):
    if (
        not isinstance(options, dict)
        or set(options) != {"limit_cents", "retry_uncertain"}
        or type(options["limit_cents"]) is not int
        or not 1 <= options["limit_cents"] <= 100_000_000
        or type(options["retry_uncertain"]) is not bool
    ):
        raise ValueError(
            "Choose a project budget of $0.01 to $1,000,000 and a Live retry policy."
        )
    cfg = job["configuration"]
    method = "Manual" if job.get("method") == "manual" else "Assistant-led"
    return {
        "project_budget": 1,
        "project_id": job["project_id"],
        "id": uuid.uuid4().hex,
        "scope": f"{method} · {cfg['mode'].title()} · {cfg['provider']} · {cfg['model']}",
        "settings": _scope(job),
        "connection_id": cfg.get("connection_id"),
        "credential_generation": _generation(workspace, cfg.get("connection_id")),
        "status": "active",
        "reason": "",
        "runs": {},
        **options,
    }


def _check(record, job):
    if record["status"] != "active":
        raise ValueError("Review the paused project budget in Project status.")
    if record["settings"] != _scope(job):
        raise ValueError(
            "This estimate uses different settings or a different method. Review the project budget in Project status."
        )
    if job["id"] in record["runs"]:
        raise ValueError("This estimate already drew on the project budget.")
    if _amount(job["quote"]["cost"]) > _totals(record)[2]:
        raise ValueError(INSUFFICIENT)


def covers(workspace, job):
    """A hint for Progress and the helper. Approval rechecks under lock."""
    if job.get("finishes") or not job.get("quote"):
        return False
    record = _read(_path(workspace, job["project_id"]), job["project_id"])
    if not record:
        return False
    try:
        _check(record, job)
    except ValueError:
        return False
    return True


def authorize(store, job, options=None, *, reviewed=True):
    """After the ordinary freshness checks, bind this exact plan and quote.
    Only the app's reviewed click can create a budget or pay without one."""
    # Assistant only promises an explicit decision before any declined
    # text goes to an API. Even a matching earlier grant cannot cover it.
    if job.get("finishes"):
        if not reviewed or options is not None:
            raise ValueError("Approve declined lines separately in DazedTL.")
        store.authorize(job)
        return
    project_id = job["project_id"]
    path = _path(store.workspace, project_id)
    with exclusive(path.with_suffix(".lock")):
        record = _read(path, project_id)
        if not record or record["status"] == "revoked":
            if not reviewed:
                raise ValueError(CHANGED)
            if options is None:
                store.authorize(job)
                return
            record = _new(store.workspace, job, options)
        elif options is not None:
            raise ValueError(
                "Revoke the current project budget before approving another."
            )
        _check(record, job)
        job["budget_id"] = record["id"]
        record["runs"][job["id"]] = {
            "binding": _binding(job),
            "unsent": _amount(job["quote"]["cost"]),
            "spent": 0,
            "unknown": 0,
            "pending": {},
            "sent": {},
        }
        _save(path, record)
        store.authorize(job)


def _run(record, job):
    if not record or record["id"] != job.get("budget_id"):
        return None
    run = record["runs"].get(job["id"])
    return run if run and run["binding"] == _binding(job) else None


def authorized(workspace, job, *, uncertain=False):
    record = _read(_path(workspace, job["project_id"]), job["project_id"])
    return bool(
        record
        and record["status"] == "active"
        and (not uncertain or record["retry_uncertain"])
        and _run(record, job)
    )


def can_retry_uncertain(workspace, job):
    return authorized(workspace, job, uncertain=True)


def pause(workspace, job, reason):
    path = _path(workspace, job["project_id"])
    with exclusive(path.with_suffix(".lock")):
        record = _read(path, job["project_id"])
        if record and record["status"] == "active" and _run(record, job):
            record.update(status="paused", reason=reason)
            _save(path, record)


def reserve_send(workspace, job, ids, cost):
    return _reserve(workspace, job, ids, cost, None)


def reserve_retry(workspace, job, key, cost, ids):
    return _reserve(workspace, job, ids, cost, key)


def _counts(job, identity):
    row = job.get("request_usage", {}).get(identity, {})
    return sum(value for name, value in row.items() if name.endswith("_tokens"))


def _reserve(workspace, job, ids, cost, retry):
    amount = _amount(cost)
    path = _path(workspace, job["project_id"])
    with exclusive(path.with_suffix(".lock")):
        record = _read(path, job["project_id"])
        run = _run(record, job)
        if not run or not record or record["status"] != "active" or not ids:
            return False
        # A Batch can be regrouped after recovery. Check every identity,
        # not only the chunk, before paying for a first send.
        sent = run["sent"]
        if retry is None:
            if any(identity in sent for identity in ids):
                return False
            key = digest(ids)
            run["unsent"] = max(0, run["unsent"] - amount)
        else:
            key = digest(retry)
            if key in run.setdefault("retries", {}) or any(
                identity not in sent for identity in ids
            ):
                return False
            run["retries"][key] = True
        if amount > _totals(record)[2]:
            return False
        for identity in ids:
            sent[identity] = True
        run["pending"][key] = {
            "cost": amount,
            "before": {identity: _counts(job, identity) for identity in ids},
        }
        _save(path, record)
        return True


def _settle(path, record):
    if record["status"] == "active" and _totals(record)[2] < 0:
        record.update(
            status="paused",
            reason="Reported usage exceeded the project budget. Review provider charges before continuing.",
        )
    _save(path, record)


def _batch_price(job, ids, responses, usage):
    """The cost we know and the requests still missing billing evidence.
    OpenRouter reports USD for the whole job, including BYOK fees apart
    from the upstream bill. Missing a charge differs from an explicit zero."""
    route = job["quote"].get("route")
    if route == "openrouter":
        from dazedtl.compatibility.openrouter_batch import amount

        charge = amount(usage.get("openrouter_cost"))
        upstream = amount(usage.get("upstream_inference_cost"))
        complete = charge is not None and not usage.get("missing_upstream_charges")
        return _amount(charge or 0) + _amount(upstream or 0), [] if complete else ids

    def counted(row):
        return any(
            type(value) is int and value > 0
            for key, value in row.items()
            if key.endswith("_tokens")
        )

    price = usage_cost(usage, job["configuration"], route)
    if price is None or not counted(usage):
        return 0, ids
    return _amount(price), [i for i in ids if not counted(responses.get(i, {}))]


def account_batch(
    workspace, job, ids, responses, usage, *, clarification=False, estimate=None
):
    """Settle the original or a clarification as soon as it is collected.
    The journal later merges their counts, so it can't tell whether either
    receipt was missing. A second collection finds no matching reservation."""
    if not job.get("budget_id"):
        return
    charge, missing = _batch_price(job, ids, responses, usage)
    # Reprice only the rows lacking usage with the same payloads and
    # frozen settings. Keep the full allowance for a missing job receipt.
    partial = (
        _amount(estimate(missing))
        if estimate is not None and 0 < len(missing) < len(ids)
        else None
    )
    path = _path(workspace, job["project_id"])
    with exclusive(path.with_suffix(".lock")):
        record = _read(path, job["project_id"])
        run = _run(record, job)
        if not run or not record:
            return
        for key, attempt in run["pending"].items():
            if (key in run.get("retries", {})) != clarification or set(ids) != attempt[
                "before"
            ].keys():
                continue
            run["spent"] += charge
            if missing:
                run["unknown"] += partial if partial is not None else attempt["cost"]
            del run["pending"][key]
            _settle(path, record)
            return


def _live_usage(job, run):
    usage = job.get("usage")
    actual = (
        usage_cost(
            usage,
            job["configuration"],
            job["quote"].get("route"),
            job.get("request_usage", {}).values(),
        )
        if usage
        else None
    )
    if actual is not None:
        run["spent"] = max(run["spent"], _amount(actual))
    return actual


def account(workspace, job):
    """Reconcile cumulative Live usage, including validation failures.
    A lost answer never frees its allowance on a later attempt. Batch
    receipts settle separately in account_batch before any next send."""
    if not job.get("budget_id"):
        return
    path = _path(workspace, job["project_id"])
    with exclusive(path.with_suffix(".lock")):
        record = _read(path, job["project_id"])
        run = _run(record, job)
        if not run or not record:
            return
        states = job["states"]
        live = job["mode"] == "live"
        actual = _live_usage(job, run) if live else None
        for key, attempt in list(run["pending"].items()):
            before = attempt["before"]
            if all(states[i].get("unbilled") for i in before):
                del run["pending"][key]
            elif live and all(
                states[i]["state"] not in {"sending", "pending"} for i in before
            ):
                if actual is None or any(
                    states[i]["state"] == "uncertain" or _counts(job, i) <= count
                    for i, count in before.items()
                ):
                    run["unknown"] += attempt["cost"]
                del run["pending"][key]
        if (
            job.get("superseded")
            or job["status"] == "canceled"
            or not any(row["state"] == "pending" for row in states.values())
        ):
            run["unsent"] = 0
        if (
            live
            and not run.get("held_for_review")
            and job["status"] != "running"
            and any(row["state"] == "uncertain" for row in states.values())
        ):
            # A helper can review a missing answer before or after the
            # user's Resume. Only the first settlement needs to pause it.
            run["held_for_review"] = True
            if record["status"] == "active":
                record.update(
                    status="paused",
                    reason="A Live reply is missing. Review the possible charge before resuming this budget.",
                )
        _settle(path, record)
