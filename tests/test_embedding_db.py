"""Survey embeddings in the database (migration 008): written by trigger on every survey save,
re-encoded when the configuration changes, used by matchmaking."""

import json
import threading
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from koffito.db import Database
from koffito.jobs.matchmaking import run_matchmaking
from tests.conftest import signup, sql
from tests.test_embedding import BOOKISH, SIMILAR, SPORTY
from tests.test_jobs_db import add_users


def add_survey(dsn, user_id, data):
    sql(
        dsn,
        "insert into surveys (user_id, survey_data) values (%s, %s)",
        [user_id, json.dumps(data)],
    )


def stale(conn_or_dsn) -> int:
    query = "select count(*) from surveys where embedding_version <> embedding_config_version()"
    if isinstance(conn_or_dsn, str):
        return sql(conn_or_dsn, query)[0][0]
    return conn_or_dsn.execute(query).fetchone()[0]


def test_saving_a_survey_writes_its_embedding(client, outbox, clean_db):
    ana = signup(client, outbox, "ana@example.com")
    r = client.put("/me/survey", headers=ana, json={"survey_data": BOOKISH, "completed": True})
    assert r.status_code in (200, 201), r.text
    assert sql(clean_db, "select vector_dims(embedding) from surveys") == [(64,)]
    assert stale(clean_db) == 0
    ((before,),) = sql(
        clean_db, "select embedding = embed_survey(%s::jsonb) from surveys", [json.dumps(BOOKISH)]
    )
    assert before

    # Changing the answers (the API upserts) replaces the embedding.
    client.put("/me/survey", headers=ana, json={"survey_data": SPORTY, "completed": True})
    ((after,),) = sql(
        clean_db, "select embedding = embed_survey(%s::jsonb) from surveys", [json.dumps(SPORTY)]
    )
    assert after


def test_a_survey_with_no_recognised_answers_has_no_embedding(client, outbox, clean_db):
    ana = signup(client, outbox, "ana@example.com")
    client.put("/me/survey", headers=ana, json={"survey_data": {"why": ["x"]}, "completed": False})
    assert sql(
        clean_db, "select embedding is null, embedding_version is not null from surveys"
    ) == [(True, True)]


def test_the_embedding_cannot_be_written_directly(clean_db):
    (user,) = add_users(clean_db, 1)
    add_survey(clean_db, user, SPORTY)
    sql(clean_db, "update surveys set survey_data = %s, embedding = null", [json.dumps(BOOKISH)])
    ((ok,),) = sql(
        clean_db, "select embedding = embed_survey(%s::jsonb) from surveys", [json.dumps(BOOKISH)]
    )
    assert ok


def test_a_config_change_re_encodes_stored_surveys(clean_db):
    users = add_users(clean_db, 2)
    add_survey(clean_db, users[0], SPORTY)
    add_survey(clean_db, users[1], BOOKISH)
    with psycopg.connect(clean_db) as conn:  # one transaction, rolled back at the end
        version = conn.execute("select embedding_config_version()").fetchone()[0]

        conn.execute("update embedding_blocks set weight = weight")  # no real change
        assert conn.execute("select embedding_config_version()").fetchone()[0] == version

        conn.execute("update embedding_blocks set weight = 0 where name = 'hobbies'")
        assert conn.execute("select embedding_config_version()").fetchone()[0] != version
        assert stale(conn) == 0
        # SPORTY's hobbies (dims 5 sports, 9 hiking) no longer count.
        ((hobby_dims,),) = conn.execute(
            "select (embedding::real[])[6] + (embedding::real[])[10]"
            " from surveys where user_id = %s",
            [users[0]],
        ).fetchall()
        assert hobby_dims == 0

        conn.execute("truncate embedding_features cascade")
        assert conn.execute(
            "select count(*) from surveys where embedding is not null"
        ).fetchone() == (0,)
        conn.rollback()
    assert stale(clean_db) == 0


def test_a_dimension_can_belong_to_only_one_block(database):
    with psycopg.connect(database) as conn:
        with pytest.raises(psycopg.errors.RaiseException, match="embedding_dim_conflict"):
            conn.execute(
                "insert into embedding_features (question, option, block, dim, value)"
                " values ('motivation', 'boredom', 'motivation', 5, 1)"  # dim 5 is hobbies'
            )
        conn.rollback()


def test_a_survey_saved_during_a_config_change_gets_the_new_encoding(clean_db):
    (user,) = add_users(clean_db, 1)
    try:
        with psycopg.connect(clean_db) as config:
            config.execute("update embedding_blocks set weight = 2 where name = 'hobbies'")
            # The config change holds its lock: a survey save waits for it ...
            saver = threading.Thread(target=add_survey, args=(clean_db, user, BOOKISH))
            saver.start()
            saver.join(timeout=0.5)
            assert saver.is_alive()
            config.commit()
        saver.join(timeout=5)
        assert not saver.is_alive()
        # ... and is then encoded with the new configuration.
        assert stale(clean_db) == 0
        ((ok,),) = sql(clean_db, "select embedding = embed_survey(survey_data) from surveys")
        assert ok
    finally:
        sql(clean_db, "update embedding_blocks set weight = 1 where name = 'hobbies'")


async def test_matchmaking_groups_people_with_similar_surveys(clean_db):
    # Join order alternates sporty/bookish; plain join order would mix them.
    users = add_users(clean_db, 4)
    for uid, data in zip(users, (BOOKISH, SPORTY, SIMILAR, SPORTY), strict=True):
        add_survey(clean_db, uid, data)
    event_at = datetime.now(UTC) + timedelta(hours=10)
    ((event,),) = sql(
        clean_db,
        "insert into events (event_at, status, target_group_size)"
        " values (%s, 'open', 2) returning id",
        [event_at],
    )
    for i, uid in enumerate(users):
        sql(
            clean_db,
            "insert into event_participants (event_id, user_id, joined_at) values (%s, %s, %s)",
            [event, uid, datetime.now(UTC) - timedelta(minutes=10 - i)],
        )
    db = Database(clean_db, max_size=2)
    await db.open()
    try:
        stats = await run_matchmaking(db)
    finally:
        await db.close()
    assert stats.groups_created == 2
    groups = sql(
        clean_db,
        "select array_agg(user_id::text order by user_id)"
        " from event_participants group by group_id",
    )
    assert {frozenset(g) for (g,) in groups} == {
        frozenset((str(users[0]), str(users[2]))),  # bookish + similar
        frozenset((str(users[1]), str(users[3]))),  # the two sporty ones
    }
