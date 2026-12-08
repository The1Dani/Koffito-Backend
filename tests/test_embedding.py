"""The survey encoder: public.embed_survey() with the configuration seeded by migration 008."""

import json
import math

import pytest

from tests.conftest import sql

BOOKISH = {
    "motivation": ["places"],
    "hobbies": ["reading", "travel"],
    "topics": ["music"],
    "meetup": ["long"],
    "personality": ["introvert"],
}
SIMILAR = {
    "motivation": ["places"],
    "hobbies": ["reading"],
    "topics": ["traveling", "music"],
    "meetup": ["long"],
    "personality": ["ambivert"],
}
SPORTY = {
    "motivation": ["boredom"],
    "hobbies": ["sports", "hiking"],
    "topics": ["occupation"],
    "meetup": ["active"],
    "personality": ["extrovert"],
}

# What the original Python encoder produced (non-zero dims); the seed must keep reproducing it.
GOLDEN = {
    "BOOKISH": (
        BOOKISH,
        {3: 0.344447, 8: 0.347945, 10: 0.347945, 16: 0.492068, 20: 0.393654, 22: 0.393654,
         25: 0.098414, 27: 0.196827, 29: 0.196827},
    ),
    "SIMILAR": (
        SIMILAR,
        {3: 0.344447, 8: 0.492068, 15: 0.347945, 16: 0.347945, 20: 0.393654, 22: 0.197819,
         23: 0.197819, 24: 0.276946, 25: 0.098414, 27: 0.196827, 29: 0.196827},
    ),
    "SPORTY": (
        SPORTY,
        {2: 0.344447, 5: 0.347945, 9: 0.347945, 14: 0.492068, 21: 0.393654, 23: 0.393654,
         26: 0.295241},
    ),
}  # fmt: skip


@pytest.fixture
def embed(database):
    def embed(survey: dict) -> list[float] | None:
        ((text,),) = sql(database, "select embed_survey(%s::jsonb)::text", [json.dumps(survey)])
        return None if text is None else json.loads(text)

    return embed


def cos(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.mark.parametrize("name", GOLDEN)
def test_reproduces_the_original_encoding(embed, name):
    survey, nonzero = GOLDEN[name]
    expected = [nonzero.get(i, 0.0) for i in range(64)]
    got = embed(survey)
    assert all(math.isclose(g, e, abs_tol=1e-6) for g, e in zip(got, expected, strict=True))


def test_embedding_is_a_64_dim_unit_vector(embed):
    v = embed(BOOKISH)
    assert len(v) == 64
    assert math.isclose(cos(v, v), 1.0, rel_tol=1e-6)


def test_similar_answers_are_closer_than_different_ones(embed):
    a, b, c = embed(BOOKISH), embed(SIMILAR), embed(SPORTY)
    assert cos(a, b) > 0.5 > cos(b, c)
    assert cos(a, c) < 0.05


def test_related_answers_to_different_questions_count_as_similar(embed):
    hobby = embed({"hobbies": ["travel"]})
    topic = embed({"topics": ["traveling"]})
    unrelated = embed({"topics": ["occupation"]})
    assert cos(hobby, topic) > 0 == cos(hobby, unrelated)


def test_ambivert_sits_between_introvert_and_extrovert(embed):
    intro, extro, ambi = (
        embed({"personality": [k]}) for k in ("introvert", "extrovert", "ambivert")
    )
    assert cos(intro, extro) == 0
    assert 0 < cos(intro, ambi) < 1
    assert math.isclose(cos(intro, ambi), cos(extro, ambi), rel_tol=1e-6)


def test_ticking_more_hobbies_does_not_drown_out_other_answers(embed):
    many = embed(
        {
            "hobbies": ["sports", "movies", "cooking", "reading", "hiking"],
            "personality": ["introvert"],
        }
    )
    assert cos(many, embed({"personality": ["introvert"]})) > 0.3


def test_duplicate_and_non_string_answers_are_ignored(embed):
    assert embed({"hobbies": ["travel", "travel", 3, None, {"x": 1}]}) == embed(
        {"hobbies": ["travel"]}
    )


def test_unknown_or_empty_answers_give_no_embedding(embed):
    assert embed({}) is None
    assert embed({"why": ["unknown-option"], "hobbies": []}) is None
