"""Import a FitHero backup into intervals.icu.

An iPhone Shortcut posts the backup (.zip or .json) to /gym/import. A backup
always holds the full history, so every workout is compared with what is
already in intervals.icu:

- not there yet: a strength activity is created
- a strength activity from another source (a watch) on that day: the sets are
  added to its description, and our own copy, if any, is removed
- there, but changed in FitHero: the description is updated

Environment variable:
    GYM_KEY   random secret of at least 32 characters, sent as a Bearer token
"""
import hmac
import io
import json
import os
import re
import time
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Blueprint, request

from intervals_api import IntervalsError, call

bp = Blueprint("gym_import", __name__)

TZ = ZoneInfo("Europe/Amsterdam")
MIN_KEY_LENGTH = 32
MAX_UPLOAD = 10_000_000
MAX_JSON = 60_000_000
KG_PER_LB = 0.45359237
LONG_BREAK = 20 * 60  # longer gaps between sets do not count as training time
BATCH = 50
WRITE_SECONDS = 12  # stay well inside the web server's 30 second limit

HEADER = "Gym log"
BLOCK = re.compile(r"Gym log\n.*?\nFitHero \d{8}(?: \(added\))?", re.S)


class BadBackup(Exception):
    pass


# --- Reading the backup -----------------------------------------------------

def read_backup(raw):
    try:
        if raw[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                name = next(n for n in z.namelist() if n.lower().endswith(".json"))
                with z.open(name) as f:
                    raw = f.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise BadBackup("The backup is too large.")
        data = json.loads(raw)
        names = {e["id"]: e["name"] for e in data.get("exercises", [])}
        workouts = [parse_workout(w, names) for w in data["workouts"] if w["exercises"]]
    except (StopIteration, zipfile.BadZipFile, RuntimeError, NotImplementedError,
            ValueError, KeyError, TypeError, AttributeError):
        raise BadBackup("This doesn't look like a FitHero backup.")
    return sorted(workouts, key=lambda w: w["day"], reverse=True)


def exercise_name(slug, names):
    text = names.get(slug) or slug.removeprefix("custom--").replace("-", " ")
    text = " ".join(text.split())
    return text[:1].upper() + text[1:]


def number(value):
    return f"{value:.2f}".rstrip("0").rstrip(".")


def describe_set(s, unit):
    if s.get("reps") is None:
        return f"{s.get('time') or 0} s"
    weight = s.get("weight")
    if not weight:
        return f"x{s['reps']}"
    # FitHero stores kilos, also for machines that are marked in pounds.
    shown = f"{number(weight / KG_PER_LB)} lb" if unit == "imperial" else f"{number(weight)} kg"
    return f"{shown} x{s['reps']}"


def parse_workout(workout, names):
    day = datetime.strptime(workout["id"][:8], "%Y%m%d").date()
    lines, times, volume = [], [], 0
    if workout.get("comments"):
        lines.append(" ".join(workout["comments"].split()))
    for e in sorted(workout["exercises"], key=lambda e: e.get("sort") or 0):
        sets = ", ".join(describe_set(s, e.get("weight_unit")) for s in e["sets"])
        line = f"{exercise_name(e['type'], names)}: {sets}"
        if e.get("comments"):
            line += f" ({' '.join(e['comments'].split())})"
        lines.append(line)
        for s in e["sets"]:
            volume += (s.get("reps") or 0) * (s.get("weight") or 0)
            t = datetime.fromisoformat(s["date"]).astimezone(TZ).replace(tzinfo=None)
            # Older workouts only have midnight here, which says nothing.
            if t.date() == day and t.time() != datetime.min.time():
                times.append(t)
    times.sort()
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    return {
        "id": workout["id"],
        "day": day.isoformat(),
        "start": times[0] if times else None,
        "seconds": round(sum(g for g in gaps if g <= LONG_BREAK)),
        "volume": round(volume),
        "lines": lines,
    }


def block(workout, added):
    total = [f"Total: {workout['volume']} kg"] if workout["volume"] else []
    end = f"FitHero {workout['id']}" + (" (added)" if added else "")
    return "\n".join([HEADER, *workout["lines"], *total, end])


# --- Comparing with intervals.icu -------------------------------------------

def external_id(workout):
    return f"fithero-{workout['id']}"


def text_of(activity):
    return (activity.get("description") or "").replace("\r\n", "\n").strip()


def is_own(activity, workout):
    return (activity.get("external_id") == external_id(workout)
            or text_of(activity).endswith(f"FitHero {workout['id']}"))


def with_block(old, new):
    if BLOCK.search(old):
        return BLOCK.sub(lambda _: new, old, count=1)
    return f"{old}\n\n{new}" if old else new


def new_activity(workout):
    start = workout["start"].strftime("%H:%M:%S") if workout["start"] else "12:00:00"
    activity = {
        "external_id": external_id(workout),
        "type": "WeightTraining",
        "name": "Gym",
        "start_date_local": f"{workout['day']}T{start}",
        "description": block(workout, added=False),
    }
    if workout["seconds"]:
        activity["moving_time"] = activity["elapsed_time"] = workout["seconds"]
    if workout["volume"]:
        activity["kg_lifted"] = workout["volume"]
    return activity


def nearest(activities, workout):
    def distance(a):
        start = datetime.fromisoformat(a["start_date_local"]).replace(tzinfo=None)
        return abs((start - workout["start"]).total_seconds())
    return min(activities, key=distance) if workout["start"] else activities[0]


def sync(workouts):
    """Bring intervals.icu up to date. Returns counts of what happened."""
    deadline = time.monotonic() + WRITE_SECONDS
    rows = call("GET", "/athlete/0/activities", params={
        "oldest": workouts[-1]["day"], "newest": workouts[0]["day"] + "T23:59:59",
        "fields": "id,type,start_date_local,external_id,description"}, timeout=10)
    by_day = {}
    for a in rows:
        if a.get("type") == "WeightTraining":
            by_day.setdefault(a["start_date_local"][:10], []).append(a)

    done = {"new": 0, "added": 0, "updated": 0, "left": 0}
    create, steps = [], []
    for w in workouts:
        activities = by_day.get(w["day"], [])
        own = [a for a in activities if is_own(a, w)]
        others = [a for a in activities if not is_own(a, w)]
        if not activities:
            create.append(new_activity(w))
            continue
        target = nearest(others, w) if others else own[0]
        old = text_of(target)
        new = with_block(old, block(w, added=bool(others)))
        if new != old:
            kind = "added" if others and not BLOCK.search(old) else "updated"
            steps.append((kind, "PUT", target["id"], {"description": new}))
        for copy in own if others else []:
            # Only remove our own copy, and only if nobody added notes to it.
            if BLOCK.fullmatch(text_of(copy)):
                steps.append((None, "DELETE", copy["id"], None))

    for i in range(0, len(create), BATCH):
        part = create[i:i + BATCH]
        if time.monotonic() > deadline:
            done["left"] += len(part)
            continue
        call("POST", "/athlete/0/activities/manual/bulk", body=part, timeout=15)
        done["new"] += len(part)
    # Steps stay in order, so a copy is only removed after its sets are saved.
    for n, (kind, method, activity_id, body) in enumerate(steps):
        if time.monotonic() > deadline:
            done["left"] += len(steps) - n
            break
        call(method, f"/activity/{activity_id}", body=body, timeout=10)
        if kind:
            done[kind] += 1
    return done


def summary(done):
    parts = [f"{done[k]} {label}" for k, label in (
        ("new", "new"), ("added", "added to a watch workout"), ("updated", "updated")) if done[k]]
    text = "Gym: " + (", ".join(parts) if parts else "nothing new")
    if done["left"]:
        text += f". {done['left']} still to do, send the backup again"
    return text + "."


# --- Web --------------------------------------------------------------------

def authorized():
    expected = os.environ.get("GYM_KEY", "").strip()
    if len(expected) < MIN_KEY_LENGTH:
        return False  # unset or weak key: stay closed
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        token.strip().encode(), expected.encode())


def reply(text, status=200):
    return text, status, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}


@bp.post("/gym/import")
def gym_import():
    if not authorized():
        return reply("Gym: wrong key. Check the Shortcut and GYM_KEY in Render.", 401)
    if (request.content_length or 0) > MAX_UPLOAD:
        return reply("Gym: the file is too large.", 413)
    upload = next(iter(request.files.values()), None)
    raw = upload.read() if upload else request.get_data()
    if not raw:
        return reply("Gym: no file received.", 400)
    try:
        workouts = read_backup(raw)
        if not workouts:
            return reply("Gym: no workouts in this backup.")
        return reply(summary(sync(workouts)))
    except BadBackup as e:
        return reply(f"Gym: {e}", 400)
    except IntervalsError as e:
        return reply(f"Gym: {e}", 502)
