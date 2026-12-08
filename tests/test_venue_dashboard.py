"""Café dashboard: staff see only their café's reservations, and only email + accept time."""

from tests.conftest import signup, sql
from tests.test_access_rules import add_event, add_venue, uid


def staff(dsn, user_id, venue_id):
    sql(dsn, "insert into venue_staff (user_id, venue_id) values (%s, %s)", [user_id, venue_id])


def group_at(dsn, event, venue, members):
    ((gid,),) = sql(
        dsn, "insert into groups (event_id, venue_id) values (%s, %s) returning id", [event, venue]
    )
    for m in members:
        sql(
            dsn,
            "insert into event_participants (event_id, user_id, group_id, status, confirmed_24h_at)"
            " values (%s, %s, %s, 'confirmed_24h', now())",
            [event, m, gid],
        )
    sql(dsn, "update events set status = 'matched' where id = %s", [event])
    return str(gid)


def test_staff_see_only_their_cafe_and_only_email_and_accept_time(client, outbox, clean_db):
    naringi, tucano = add_venue(clean_db, "Naringi"), add_venue(clean_db, "Tucano")
    barista = signup(client, outbox, "barista@example.com")
    other = signup(client, outbox, "other@example.com")
    guest = signup(client, outbox, "guest@example.com", name="Guest")
    staff(clean_db, uid(client, barista), naringi)
    staff(clean_db, uid(client, other), tucano)
    event = add_event(clean_db)
    gid = group_at(clean_db, event, naringi, [uid(client, guest)])

    assert client.get("/me", headers=barista).json()["venues"] == [
        {"id": naringi, "name": "Naringi"}
    ]
    rows = client.get("/venue/reservations", headers=barista).json()
    assert [r["id"] for r in rows] == [gid]
    assert rows[0]["people"] == 1
    assert set(rows[0]["guests"][0]) == {"email", "acceptedAt"}
    assert rows[0]["guests"][0]["email"] == "guest@example.com"

    assert client.get("/venue/reservations", headers=other).json() == []
    assert client.get("/venue/reservations", headers=guest).json() == []
    r = client.post(f"/venue/reservations/{gid}", headers=other, json={"accept": True})
    assert r.status_code == 404


def test_accepting_every_group_confirms_the_event(client, outbox, clean_db):
    naringi = add_venue(clean_db)
    barista = signup(client, outbox, "barista@example.com")
    guest = signup(client, outbox, "guest@example.com")
    staff(clean_db, uid(client, barista), naringi)
    event = add_event(clean_db)
    gid = group_at(clean_db, event, naringi, [uid(client, guest)])

    r = client.post(
        f"/venue/reservations/{gid}",
        headers=barista,
        json={"accept": True, "notes": "Window table"},
    )
    assert r.status_code == 204
    assert sql(clean_db, "select reservation_status::text, reservation_notes from groups") == [
        ("confirmed", "Window table")
    ]
    assert sql(clean_db, "select status::text from events") == [("confirmed",)]


async def test_a_denied_group_goes_to_another_cafe(client, outbox, clean_db):
    from koffito.db import Database
    from koffito.jobs.venues import run_venue_assignment

    naringi, tucano = add_venue(clean_db, "Naringi"), add_venue(clean_db, "Tucano")
    barista = signup(client, outbox, "barista@example.com")
    guest = signup(client, outbox, "guest@example.com")
    staff(clean_db, uid(client, barista), naringi)
    event = add_event(clean_db)
    gid = group_at(clean_db, event, naringi, [uid(client, guest)])

    assert (
        client.post(
            f"/venue/reservations/{gid}", headers=barista, json={"accept": False}
        ).status_code
        == 204
    )
    assert sql(clean_db, "select venue_id from groups") == [(None,)]
    db = Database(clean_db, max_size=2)
    await db.open()
    try:
        await run_venue_assignment(db)
    finally:
        await db.close()
    assert [str(v) for (v,) in sql(clean_db, "select venue_id from groups")] == [tucano]
