import io
import json
import zipfile

import pytest

import gym_import
from app import app
from intervals_api import IntervalsError

KEY = "g" * 40


def a_set(clock, reps=10, weight=50, seconds=None):
    return {"date": clock, "reps": reps, "weight": weight, "time": seconds}


def workout(day="20261221", sets=None, **extra):
    sets = sets or [a_set("2026-12-21T11:00:00.000Z"), a_set("2026-12-21T11:03:00.000Z", 8, 52.5)]
    return {"id": day, "comments": None, "exercises": [
        {"type": "bench-press", "sort": 1, "weight_unit": "metric", "comments": None,
         "sets": sets, **extra}]}


def backup(*workouts):
    return {"workouts": list(workouts), "exercises": [{"id": "user-exercise--000001", "name": "Hip hurdles"}]}


class FakeIntervals:
    def __init__(self, *activities):
        self.rows = {a["id"]: a for a in activities}
        self.writes = 0

    def call(self, method, path, params=None, body=None, timeout=None):
        if method == "GET":
            return [dict(a) for a in self.rows.values()]
        self.writes += 1
        if method == "POST":
            for a in body:
                new_id = f"i{len(self.rows) + 100}"
                self.rows[new_id] = {"id": new_id, **a}
        elif method == "PUT":
            self.rows[path.split("/")[-1]].update(body)
        elif method == "DELETE":
            del self.rows[path.split("/")[-1]]


def garmin(**extra):
    return {"id": "i1", "type": "WeightTraining", "external_id": "998877",
            "start_date_local": "2026-12-21T12:00:00", "description": None, **extra}


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setenv("GYM_KEY", KEY)

    def send(fake, data, key=KEY):
        monkeypatch.setattr(gym_import, "call", fake.call)
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        return app.test_client().post("/gym/import", data=raw, headers={"Authorization": f"Bearer {key}"})
    return send


def test_new_workout_once(send):
    fake = FakeIntervals()
    assert send(fake, backup(workout())).text == "Gym: 1 new."
    (a,) = fake.rows.values()
    assert a["start_date_local"] == "2026-12-21T12:00:00"  # Dutch time
    assert a["moving_time"] == 180 and a["kg_lifted"] == 920
    assert a["description"] == ("Gym log\nBench press: 50 kg x10, 52.5 kg x8\n"
                                "Total: 920 kg\nFitHero 20261221")
    assert send(fake, backup(workout())).text == "Gym: nothing new."
    assert fake.writes == 1


def test_recognized_without_external_id(send):
    fake = FakeIntervals()
    send(fake, backup(workout()))
    for a in fake.rows.values():
        a["external_id"] = None
    assert send(fake, backup(workout())).text == "Gym: nothing new."


def test_correction_keeps_own_notes(send):
    fake = FakeIntervals()
    send(fake, backup(workout()))
    (a,) = fake.rows.values()
    a["description"] = "Slept badly\n\n" + a["description"]
    fixed = workout(sets=[a_set("2026-12-21T11:00:00.000Z", 10, 60)])
    assert send(fake, backup(fixed)).text == "Gym: 1 updated."
    assert a["description"].startswith("Slept badly\n\nGym log\nBench press: 60 kg x10\n")
    assert a["description"].count("Gym log") == 1


def test_added_to_watch_workout(send):
    fake = FakeIntervals(garmin(description="Felt good"))
    assert send(fake, backup(workout())).text == "Gym: 1 added to a watch workout."
    assert len(fake.rows) == 1
    assert fake.rows["i1"]["description"].startswith("Felt good\n\nGym log\n")
    assert send(fake, backup(workout())).text == "Gym: nothing new."


def test_watch_workout_that_arrives_later_replaces_our_copy(send):
    fake = FakeIntervals()
    send(fake, backup(workout()))
    fake.rows["i1"] = garmin()
    send(fake, backup(workout()))
    assert list(fake.rows) == ["i1"] and "Bench press" in fake.rows["i1"]["description"]
    assert send(fake, backup(workout())).text == "Gym: nothing new."


def test_copy_with_notes_is_never_removed(send):
    fake = FakeIntervals()
    send(fake, backup(workout()))
    next(iter(fake.rows.values()))["description"] += "\nmy note"
    fake.rows["i1"] = garmin()
    send(fake, backup(workout()))
    assert len(fake.rows) == 2


def test_other_sports_are_left_alone(send):
    fake = FakeIntervals(garmin(type="Run"))
    assert send(fake, backup(workout())).text == "Gym: 1 new."
    assert fake.rows["i1"]["description"] is None


def test_formats(send):
    fake = FakeIntervals()
    midnight = "2026-12-20T23:00:00.000Z"
    w = workout(sets=[a_set(midnight, 10, 22.67961883544922), a_set(midnight, 5, 0),
                      a_set(midnight, None, None, 30)], weight_unit="imperial",
                type="user-exercise--000001", comments="Slow\nreps")
    send(fake, backup(w))
    (a,) = fake.rows.values()
    assert "Hip hurdles: 50 lb x10, x5, 30 s (Slow reps)" in a["description"]
    assert a["start_date_local"] == "2026-12-21T12:00:00" and "moving_time" not in a


def test_long_break_is_not_training_time(send):
    fake = FakeIntervals()
    send(fake, backup(workout(sets=[a_set("2026-12-21T08:00:00.000Z"), a_set("2026-12-21T08:05:00.000Z"),
                                    a_set("2026-12-21T18:00:00.000Z")])))
    assert next(iter(fake.rows.values()))["moving_time"] == 300


def test_zip_and_bad_files(send):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("backup.json", json.dumps(backup(workout())))
    assert send(FakeIntervals(), buffer.getvalue()).text == "Gym: 1 new."
    for bad in (b"hello", b"[]", b"{}", b"PK\x03\x04junk", b'{"workouts":[{"id":"x"}]}', b"\xff\xfe"):
        assert send(FakeIntervals(), bad).status_code == 400
    assert send(FakeIntervals(), b"").status_code == 400


def test_out_of_time_reports_the_rest(send, monkeypatch):
    monkeypatch.setattr(gym_import, "WRITE_SECONDS", -1)
    fake = FakeIntervals()
    assert send(fake, backup(workout())).text == "Gym: nothing new. 1 still to do, send the backup again."
    assert fake.writes == 0


@pytest.mark.parametrize("server,sent", [(KEY, "wrong"), ("", ""), ("short", "short")])
def test_key(send, monkeypatch, server, sent):
    monkeypatch.setenv("GYM_KEY", server)
    fake = FakeIntervals()
    assert send(fake, backup(workout()), key=sent).status_code == 401 and fake.writes == 0


def test_intervals_problem_is_shown(send):
    class Down(FakeIntervals):
        def call(self, *a, **k):
            raise IntervalsError("Could not reach intervals.icu.")
    r = send(Down(), backup(workout()))
    assert r.status_code == 502 and "Could not reach" in r.text
