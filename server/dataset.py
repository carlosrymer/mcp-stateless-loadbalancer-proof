"""Deterministic seeded dataset for the campaign-metrics tool surface.

Every replica generates byte-identical data from the same seed, so any
difference observed between replicas is caused by the protocol, not the data.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import random
from functools import lru_cache

SEED = 20260728

CHANNELS = ["paid_search", "paid_social", "display", "email", "affiliate", "retargeting"]
SEGMENTS = ["smb", "mid_market", "enterprise"]
STATUSES = ["active", "paused", "completed"]

_CAMPAIGN_NAMES = [
    "Q3 Enterprise ABM Push",
    "Self-Serve Trial Accelerator",
    "Mid-Market Webinar Series",
    "Developer Docs Retargeting",
    "Annual Plan Upgrade Nudge",
    "Competitor Switch Campaign",
    "SOC2 Launch Announcement",
    "Partner Co-Marketing Q3",
    "Pricing Page Remarketing",
    "Onboarding Drip Reactivation",
    "Industry Report Gated Download",
    "Field Event Follow-Up",
]

START_DATE = _dt.date(2026, 5, 1)
DAYS = 92  # 2026-05-01 .. 2026-07-31


def _rng(*parts: object) -> random.Random:
    key = "|".join(str(p) for p in parts)
    digest = hashlib.sha256(f"{SEED}|{key}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


@lru_cache(maxsize=1)
def campaigns() -> list[dict]:
    out = []
    for i, name in enumerate(_CAMPAIGN_NAMES):
        r = _rng("campaign", i)
        cid = f"cmp_{1000 + i}"
        out.append(
            {
                "campaign_id": cid,
                "name": name,
                "channel": CHANNELS[i % len(CHANNELS)],
                "segment": SEGMENTS[i % len(SEGMENTS)],
                "status": STATUSES[i % len(STATUSES)],
                "owner": ["A. Okafor", "M. Lindqvist", "R. Patel", "J. Moreau"][i % 4],
                "daily_budget_usd": round(r.uniform(400, 4200), 2),
                "started_on": (START_DATE + _dt.timedelta(days=r.randrange(0, 20))).isoformat(),
            }
        )
    return out


@lru_cache(maxsize=1)
def _campaign_index() -> dict[str, dict]:
    return {c["campaign_id"]: c for c in campaigns()}


def get_campaign(campaign_id: str) -> dict | None:
    return _campaign_index().get(campaign_id)


# Per-channel economics, chosen to land in plausible B2B SaaS territory: display is a
# cheap-impression / expensive-conversion channel, email and retargeting are efficient,
# paid search sits in the middle. (cpm_low, cpm_high, ctr, target_cpa_usd)
CHANNEL_ECONOMICS = {
    "paid_search": (18.0, 38.0, 0.031, 260.0),
    "paid_social": (8.0, 16.0, 0.017, 420.0),
    "display": (2.0, 5.0, 0.0035, 780.0),
    "email": (4.0, 9.0, 0.058, 140.0),
    "affiliate": (10.0, 20.0, 0.026, 320.0),
    "retargeting": (6.0, 13.0, 0.041, 190.0),
}


@lru_cache(maxsize=4096)
def daily_row(campaign_id: str, day_offset: int) -> dict:
    """One campaign-day of metrics. Deterministic, cached, identical on every replica."""
    c = _campaign_index()[campaign_id]
    r = _rng("day", campaign_id, day_offset)
    day = START_DATE + _dt.timedelta(days=day_offset)

    cpm_lo, cpm_hi, ctr_base, cpa_base = CHANNEL_ECONOMICS[c["channel"]]

    weekday_factor = 0.72 if day.weekday() >= 5 else 1.0
    trend = 1.0 - (day_offset / DAYS) * 0.18  # efficiency improves slightly over the quarter

    spend = round(c["daily_budget_usd"] * r.uniform(0.74, 1.02) * weekday_factor, 2)
    cpm = r.uniform(cpm_lo, cpm_hi)
    impressions = int((spend / cpm) * 1000)
    ctr = max(0.0004, r.gauss(ctr_base, ctr_base * 0.18))
    clicks = int(impressions * ctr)

    # Conversions are driven from a target cost-per-acquisition rather than a raw
    # click-through rate, which keeps CPA and ROAS in a believable range.
    cpa = max(40.0, r.gauss(cpa_base, cpa_base * 0.20)) * trend
    conversions = int(max(0, r.gauss(spend / cpa, (spend / cpa) * 0.25)))
    aov = r.uniform(380, 780) * (1.9 if c["segment"] == "enterprise" else 1.0)
    revenue = round(conversions * aov, 2)

    return {
        "date": day.isoformat(),
        "campaign_id": campaign_id,
        "impressions": impressions,
        "clicks": clicks,
        "spend_usd": spend,
        "conversions": conversions,
        "revenue_usd": revenue,
    }


def _parse(d: str) -> _dt.date:
    return _dt.date.fromisoformat(d)


def date_range_offsets(start: str, end: str) -> list[int]:
    s, e = _parse(start), _parse(end)
    lo = max(0, (s - START_DATE).days)
    hi = min(DAYS - 1, (e - START_DATE).days)
    return list(range(lo, hi + 1)) if hi >= lo else []


def rollup(campaign_id: str, start: str, end: str) -> dict:
    rows = [daily_row(campaign_id, o) for o in date_range_offsets(start, end)]
    agg = {
        "impressions": sum(r["impressions"] for r in rows),
        "clicks": sum(r["clicks"] for r in rows),
        "spend_usd": round(sum(r["spend_usd"] for r in rows), 2),
        "conversions": sum(r["conversions"] for r in rows),
        "revenue_usd": round(sum(r["revenue_usd"] for r in rows), 2),
        "days": len(rows),
    }
    agg["ctr"] = round(agg["clicks"] / agg["impressions"], 5) if agg["impressions"] else 0.0
    agg["cvr"] = round(agg["conversions"] / agg["clicks"], 5) if agg["clicks"] else 0.0
    agg["cpa_usd"] = round(agg["spend_usd"] / agg["conversions"], 2) if agg["conversions"] else None
    agg["roas"] = round(agg["revenue_usd"] / agg["spend_usd"], 3) if agg["spend_usd"] else 0.0
    return agg


DEFAULT_START = START_DATE.isoformat()
DEFAULT_END = (START_DATE + _dt.timedelta(days=DAYS - 1)).isoformat()
