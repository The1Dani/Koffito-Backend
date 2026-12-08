from datetime import UTC, datetime

from koffito.jobs.matchmaking import plan_groups

NOW = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)
EVENT = {
    "id": "e1",
    "event_at": "2026-09-26T10:00:00+00:00",
    "target_group_size": 2,
    "capacity": 40,
    "default_venue_id": None,
}


def people(n: int) -> list[dict]:
    return [
        {"id": f"p{i}", "user_id": f"u{i}", "joined_at": f"2026-09-20T00:00:0{i}"} for i in range(n)
    ]


def ids(groups: list[list[dict]]) -> list[list[str]]:
    return [[m["id"] for m in g] for g in groups]


def test_plan_groups_chunks_in_join_order():
    assert ids(plan_groups(people(8), 4)) == [["p0", "p1", "p2", "p3"], ["p4", "p5", "p6", "p7"]]


def test_plan_groups_keeps_a_remainder_of_two_or_more_as_its_own_group():
    assert ids(plan_groups(people(6), 4)) == [["p0", "p1", "p2", "p3"], ["p4", "p5"]]


def test_plan_groups_merges_a_leftover_single_into_the_previous_group():
    assert ids(plan_groups(people(5), 4)) == [["p0", "p1", "p2", "p3", "p4"]]


def test_plan_groups_leaves_a_lone_participant_unmatched():
    assert plan_groups(people(1), 4) == []
    assert plan_groups([], 4) == []


def test_plan_groups_puts_people_who_share_a_language_together():
    ps = people(4)
    for p, langs in zip(ps, (["ro"], ["en"], ["en"], ["ro"]), strict=True):
        p["languages"] = langs
    assert ids(plan_groups(ps, 2)) == [["p0", "p3"], ["p1", "p2"]]


def test_plan_groups_breaks_language_ties_by_survey_similarity():
    ps = people(4)
    for p in ps:
        p["languages"] = ["ro"]
    similarity = {
        frozenset(("p0", "p2")): 0.9,
        frozenset(("p0", "p1")): 0.1,
        frozenset(("p0", "p3")): 0.2,
        frozenset(("p1", "p3")): 0.8,
    }
    assert ids(plan_groups(ps, 2, similarity)) == [["p0", "p2"], ["p1", "p3"]]


def test_plan_groups_language_outweighs_survey_similarity():
    ps = people(4)
    for p, langs in zip(ps, (["ro"], ["en"], ["en"], ["ro"]), strict=True):
        p["languages"] = langs
    # p0 and p1 have identical surveys but no common language.
    similarity = {frozenset(("p0", "p1")): 1.0, frozenset(("p0", "p3")): 0.0}
    assert ids(plan_groups(ps, 2, similarity)) == [["p0", "p3"], ["p1", "p2"]]


def test_plan_groups_without_similarity_keeps_join_order():
    assert ids(plan_groups(people(4), 2, {})) == [["p0", "p1"], ["p2", "p3"]]
