"""The tool surface: a small campaign-analytics toolset for a B2B SaaS marketing team.

Identical tools are exposed by every server mode. Only the *protocol* and the
*state strategy* differ between modes, which is the whole point of the
experiment.
"""

from __future__ import annotations

from typing import Any

from . import dataset


class ToolError(Exception):
    """Business-level tool failure (returned as isError content, not a transport error)."""


class StateUnavailable(Exception):
    """The cross-call state referenced by this call is not reachable from this replica."""


TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_campaigns",
        "title": "List campaigns",
        "description": (
            "List marketing campaigns in the workspace, optionally filtered by status, "
            "channel or customer segment."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": dataset.STATUSES},
                "channel": {"type": "string", "enum": dataset.CHANNELS},
                "segment": {"type": "string", "enum": dataset.SEGMENTS},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_campaign_metrics",
        "title": "Get campaign metrics",
        "description": (
            "Aggregate performance metrics (spend, clicks, conversions, CPA, ROAS) for one "
            "campaign over a date range. Dates are ISO-8601; the dataset covers "
            f"{dataset.DEFAULT_START} to {dataset.DEFAULT_END}."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "campaign_id": {"type": "string", "description": "e.g. cmp_1000"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
            },
            "required": ["campaign_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "top_channels",
        "title": "Top channels by ROAS",
        "description": "Rank marketing channels by return on ad spend over a date range.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 6},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "open_analysis",
        "title": "Open a multi-campaign analysis",
        "description": (
            "Start a comparison across several campaigns. Returns an analysis reference that "
            "must be passed to analysis_summary to retrieve the ranked result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "campaign_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "metric": {"type": "string", "enum": ["roas", "cpa_usd", "conversions", "spend_usd"]},
            },
            "required": ["campaign_ids"],
            "additionalProperties": False,
        },
    },
    {
        "name": "analysis_summary",
        "title": "Summarise an open analysis",
        "description": (
            "Return the ranked comparison for an analysis previously created with open_analysis."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"analysis_ref": {"type": "string"}},
            "required": ["analysis_ref"],
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = {t["name"] for t in TOOLS}


def _dates(args: dict) -> tuple[str, str]:
    return (
        args.get("start_date") or dataset.DEFAULT_START,
        args.get("end_date") or dataset.DEFAULT_END,
    )


def call_tool(name: str, args: dict, state) -> dict:
    """Execute a tool. `state` supplies the cross-call analysis store for this mode."""
    if name == "list_campaigns":
        rows = dataset.campaigns()
        for key in ("status", "channel", "segment"):
            if args.get(key):
                rows = [r for r in rows if r[key] == args[key]]
        return {"campaigns": rows, "count": len(rows)}

    if name == "get_campaign_metrics":
        cid = args.get("campaign_id", "")
        campaign = dataset.get_campaign(cid)
        if campaign is None:
            raise ToolError(f"unknown campaign_id {cid!r}")
        start, end = _dates(args)
        return {
            "campaign_id": cid,
            "name": campaign["name"],
            "channel": campaign["channel"],
            "period": {"start_date": start, "end_date": end},
            "metrics": dataset.rollup(cid, start, end),
        }

    if name == "top_channels":
        start, end = _dates(args)
        by_channel: dict[str, dict] = {}
        for c in dataset.campaigns():
            agg = dataset.rollup(c["campaign_id"], start, end)
            slot = by_channel.setdefault(
                c["channel"], {"channel": c["channel"], "spend_usd": 0.0, "revenue_usd": 0.0, "conversions": 0}
            )
            slot["spend_usd"] += agg["spend_usd"]
            slot["revenue_usd"] += agg["revenue_usd"]
            slot["conversions"] += agg["conversions"]
        ranked = []
        for slot in by_channel.values():
            slot["spend_usd"] = round(slot["spend_usd"], 2)
            slot["revenue_usd"] = round(slot["revenue_usd"], 2)
            slot["roas"] = round(slot["revenue_usd"] / slot["spend_usd"], 3) if slot["spend_usd"] else 0.0
            ranked.append(slot)
        ranked.sort(key=lambda s: s["roas"], reverse=True)
        limit = int(args.get("limit") or 6)
        return {"period": {"start_date": start, "end_date": end}, "channels": ranked[:limit]}

    if name == "open_analysis":
        ids = args.get("campaign_ids") or []
        unknown = [i for i in ids if dataset.get_campaign(i) is None]
        if unknown:
            raise ToolError(f"unknown campaign_ids: {unknown}")
        start, end = _dates(args)
        payload = {
            "campaign_ids": ids,
            "start_date": start,
            "end_date": end,
            "metric": args.get("metric") or "roas",
        }
        ref = state.put_analysis(payload)
        return {
            "analysis_ref": ref,
            "campaign_count": len(ids),
            "note": "Pass analysis_ref to analysis_summary to retrieve the ranked comparison.",
        }

    if name == "analysis_summary":
        payload = state.get_analysis(args.get("analysis_ref", ""))
        metric = payload["metric"]
        rows = []
        for cid in payload["campaign_ids"]:
            campaign = dataset.get_campaign(cid)
            agg = dataset.rollup(cid, payload["start_date"], payload["end_date"])
            rows.append(
                {
                    "campaign_id": cid,
                    "name": campaign["name"],
                    "channel": campaign["channel"],
                    "value": agg.get(metric),
                    "metrics": agg,
                }
            )
        reverse = metric != "cpa_usd"
        rows.sort(key=lambda r: (r["value"] is None, r["value"] if r["value"] is not None else 0), reverse=reverse)
        return {
            "metric": metric,
            "period": {"start_date": payload["start_date"], "end_date": payload["end_date"]},
            "ranking": rows,
            "winner": rows[0]["name"] if rows else None,
        }

    raise ToolError(f"unknown tool {name!r}")
