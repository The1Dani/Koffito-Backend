"""Matchmaking: split an open event's participants into groups of `target_group_size`.

Group sizes follow join order: the waiting list is chunked into groups of the target size, a
trailing group of one is merged into the previous group, and a lone participant with nobody to
group with stays `joined` (the event stays `open`) until someone else joins.

Who goes into which group is refined by affinity: each group starts from the person who has
waited longest and is filled with the waiting people most like the group so far — sharing a
language matters most, then overlapping survey answers. With no languages or answers it falls
back to plain join order.

Per open event starting within MATCH_LEAD:
  1. load the waiting (`joined`, ungrouped) participants with languages and survey answers
  2. plan_groups()
  3. apply_event_matches(): one transaction that locks the event and participants, checks the
     plan still matches who is waiting, then writes groups, members and the event status — or
     nothing, and the next tick plans again.

v2 (not here yet): survey embeddings (pgvector) once something writes `surveys.embedding`.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from ..db import Database, DatabaseError, ServiceAuth

logger = logging.getLogger(__name__)

MATCH_LEAD = timedelta(hours=26)  # a little before the default reveal_at (event_at - 24h)
LANGUAGE_WEIGHT = 1000  # one shared language outweighs any amount of survey overlap


@dataclass
class MatchmakingStats:
    events_considered: int = 0
    groups_created: int = 0
    participants_matched: int = 0
    events_retried: int = 0


def group_sizes(count: int, target_size: int) -> list[int]:
    """Join-order chunk sizes: a trailing single joins the previous group; one person → none."""
    size = max(target_size, 2)
    sizes = [size] * (count // size) + ([count % size] if count % size else [])
    if len(sizes) >= 2 and sizes[-1] == 1:
        leftover = sizes.pop()
        sizes[-1] += leftover
    if sizes and sizes[-1] == 1:
        logger.info("matchmaking: one participant left unmatched (nobody to group with)")
        return []
    return sizes


def affinity(a: dict[str, Any], b: dict[str, Any]) -> int:
    shared_language = bool(set(a.get("languages") or ()) & set(b.get("languages") or ()))
    survey_a, survey_b = a.get("survey") or {}, b.get("survey") or {}
    overlap = sum(
        len(set(survey_a[key]) & set(survey_b[key]))
        for key in survey_a.keys() & survey_b.keys()
        if isinstance(survey_a[key], list) and isinstance(survey_b[key], list)
    )
    return LANGUAGE_WEIGHT * shared_language + overlap


def plan_groups(participants: list[dict[str, Any]], target_size: int) -> list[list[dict[str, Any]]]:
    """Groups of the join-order sizes, filled by affinity (ties keep join order).

    `participants` must already be in join order.
    """
    remaining = list(participants)
    groups = []
    for size in group_sizes(len(participants), target_size):
        group = [remaining.pop(0)]  # whoever has waited longest anchors the group
        while len(group) < size:
            # max() keeps the first of equal scores, i.e. the earliest joiner.
            best = max(remaining, key=lambda p: sum(affinity(p, m) for m in group))
            remaining.remove(best)
            group.append(best)
        groups.append(group)
    return groups


WAITING = """
select ep.id, ep.user_id, ep.joined_at,
       coalesce((select array_agg(l.language order by l.language)
                 from public.profile_languages l where l.user_id = ep.user_id), '{}') as languages,
       coalesce(s.survey_data, '{}'::jsonb) as survey
from public.event_participants ep
left join public.surveys s on s.user_id = ep.user_id
where ep.event_id = %s and ep.status = 'joined' and ep.group_id is null
order by ep.joined_at asc, ep.id asc
"""


async def run_matchmaking(sb: Database, *, now: datetime | None = None) -> MatchmakingStats:
    now = now or datetime.now(UTC)
    stats = MatchmakingStats()
    events = await sb.select(
        "events",
        auth=ServiceAuth(),
        columns="id,target_group_size",
        filters=[
            ("status", "eq.open"),
            ("event_at", f"gt.{now.isoformat()}"),
            ("event_at", f"lte.{(now + MATCH_LEAD).isoformat()}"),
        ],
    )
    for event in events:
        stats.events_considered += 1
        participants = await sb.fetch(WAITING, [event["id"]], auth=ServiceAuth())
        groups = plan_groups(participants, event["target_group_size"])
        if not groups:
            continue
        try:
            created = await sb.rpc(
                "apply_event_matches",
                {
                    "p_event_id": event["id"],
                    # Explicit jsonb: ragged id lists can't travel as a Postgres array.
                    "p_groups": Jsonb([[m["id"] for m in g] for g in groups]),
                },
                auth=ServiceAuth(),
            )
        except DatabaseError as exc:
            # Someone joined/left (or another runner matched it) meanwhile: nothing was written.
            logger.info("matchmaking: event %s skipped this tick (%s)", event["id"], exc)
            stats.events_retried += 1
            continue
        stats.groups_created += created
        stats.participants_matched += sum(len(g) for g in groups)
    return stats
