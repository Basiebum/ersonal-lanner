"""Read-only MCP server that lets Claude read training data from intervals.icu.

One endpoint, POST /mcp (MCP Streamable HTTP, stateless, plain JSON replies).
Only GET requests are ever sent to intervals.icu, so nothing there can change.

Environment variables:
    INTERVALS_API_KEY   from intervals.icu -> Settings -> Developer settings
    CONNECTOR_KEY       long random secret that Claude sends as a Bearer token
"""
import hmac
import json
import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Blueprint, jsonify, request

bp = Blueprint("training_connector", __name__)

API = "https://intervals.icu/api/v1"
TZ = ZoneInfo("Europe/Amsterdam")
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")
MIN_KEY_LENGTH = 32
MAX_DAYS = 366

SUMMARY_FIELDS = (
    "id", "name", "type", "start_date_local", "source", "device_name",
    "moving_time", "elapsed_time", "distance", "total_elevation_gain",
    "average_speed", "average_heartrate", "max_heartrate",
    "icu_average_watts", "icu_weighted_avg_watts", "average_cadence",
    "icu_training_load", "icu_intensity", "icu_rpe", "feel", "trainer",
)
DETAIL_FIELDS = SUMMARY_FIELDS + (
    "description", "calories", "max_speed", "icu_ftp", "icu_joules",
    "icu_variability_index", "icu_efficiency_factor", "decoupling",
    "icu_hr_zones", "icu_hr_zone_times", "icu_zone_times",
    "pace_zone_times", "icu_ctl", "icu_atl",
)
INTERVAL_FIELDS = (
    "type", "label", "start_time", "moving_time", "distance",
    "average_watts", "average_heartrate", "max_heartrate",
    "average_speed", "average_cadence",
)
WELLNESS_FIELDS = (
    "id", "ctl", "atl", "rampRate", "weight", "restingHR", "hrv",
    "sleepSecs", "sleepScore", "sleepQuality", "readiness", "vo2max",
    "soreness", "fatigue", "stress", "mood", "motivation", "steps",
    "comments",
)
EVENT_FIELDS = (
    "id", "start_date_local", "category", "type", "name", "description",
    "moving_time", "distance", "icu_training_load",
)


class ToolError(Exception):
    """A problem Claude should see and can explain or fix."""


def pick(row, fields):
    return {f: row[f] for f in fields if row.get(f) not in (None, "", [])}


def intervals_get(path, **params):
    key = os.environ.get("INTERVALS_API_KEY", "")
    if not key:
        raise ToolError("INTERVALS_API_KEY is not set on the server.")
    try:
        r = requests.get(API + path, params=params, auth=("API_KEY", key), timeout=20)
    except requests.RequestException:
        raise ToolError("Could not reach intervals.icu. Try again in a moment.")
    if r.status_code in (401, 403):
        raise ToolError("intervals.icu refused the API key. Check INTERVALS_API_KEY.")
    if r.status_code == 404:
        raise ToolError("Not found on intervals.icu.")
    if r.status_code == 429:
        raise ToolError("intervals.icu rate limit reached. Wait a bit.")
    if not r.ok:
        raise ToolError(f"intervals.icu returned an error ({r.status_code}).")
    try:
        return r.json()
    except ValueError:
        raise ToolError("intervals.icu sent an unreadable reply.")


def date_range(args, back=0, ahead=0):
    today = datetime.now(TZ).date()

    def parse(name, default):
        value = args.get(name)
        if value is None:
            return default
        try:
            return date.fromisoformat(value)
        except (TypeError, ValueError):
            raise ToolError(f"{name} must be a date like 2026-12-29.")

    newest = parse("newest", today + timedelta(days=ahead))
    oldest = parse("oldest", min(today, newest) - timedelta(days=back))
    if oldest > newest:
        raise ToolError("oldest must not be after newest.")
    if (newest - oldest).days > MAX_DAYS:
        raise ToolError(f"Ask for at most {MAX_DAYS} days at a time.")
    return oldest.isoformat(), newest.isoformat()


def sport(activity):
    return (activity.get("type") or "").replace("Virtual", "")


def mark_duplicates(activities):
    """Flag same-sport activities whose times mostly overlap.

    Happens when a MyWhoosh ride is also recorded on the Garmin watch.
    """
    spans = []
    for a in sorted(activities, key=lambda a: a.get("start_date_local") or ""):
        try:
            start = datetime.fromisoformat(a["start_date_local"])
        except (KeyError, TypeError, ValueError):
            continue
        length = a.get("elapsed_time") or a.get("moving_time") or 0
        end = start + timedelta(seconds=length)
        for other, o_start, o_end in spans:
            overlap = (min(end, o_end) - max(start, o_start)).total_seconds()
            shortest = min(length, (o_end - o_start).total_seconds())
            if sport(a) == sport(other) and shortest and overlap > shortest / 2:
                a["possible_duplicate_of"] = other["id"]
                break
        else:
            spans.append((a, start, end))


def list_activities(args):
    oldest, newest = date_range(args, back=14)
    rows = intervals_get(
        "/athlete/0/activities", oldest=oldest, newest=newest + "T23:59:59"
    )
    # intervals.icu may not share Strava activities through its API; those
    # arrive as stubs without a sport type.
    usable = [pick(r, SUMMARY_FIELDS) for r in rows if r.get("type")]
    mark_duplicates(usable)
    result = {"oldest": oldest, "newest": newest, "activities": usable}
    hidden = len(rows) - len(usable)
    if hidden:
        result["hidden"] = (
            f"{hidden} activities came in without details, probably because they "
            "were imported from Strava. Linking the original source directly fixes this."
        )
    return result


def get_activity(args):
    activity_id = str(args.get("activity_id", ""))
    if not re.fullmatch(r"i?\d{1,20}", activity_id):
        raise ToolError("activity_id must look like i12345678.")
    row = intervals_get(f"/activity/{activity_id}", intervals="true")
    result = pick(row, DETAIL_FIELDS)
    result["intervals"] = [
        pick(i, INTERVAL_FIELDS) for i in row.get("icu_intervals") or []
    ]
    return result


def get_wellness(args):
    oldest, newest = date_range(args, back=14)
    rows = intervals_get("/athlete/0/wellness", oldest=oldest, newest=newest)
    return {"days": [pick(r, WELLNESS_FIELDS) for r in rows]}


def get_planned(args):
    oldest, newest = date_range(args, ahead=14)
    rows = intervals_get("/athlete/0/events", oldest=oldest, newest=newest)
    return {"events": [pick(r, EVENT_FIELDS) for r in rows]}


def schema(**properties):
    return {"type": "object", "properties": properties, "additionalProperties": False}


OLDEST = {"type": "string", "description": "First day, YYYY-MM-DD"}
NEWEST = {"type": "string", "description": "Last day, YYYY-MM-DD"}

TOOLS = {
    "list_activities": (
        list_activities,
        "List completed workouts (Garmin and MyWhoosh). Default: last 14 days. "
        "Times are in seconds, distances in metres, speeds in m/s. Entries with "
        "possible_duplicate_of are likely the same session recorded twice: "
        "count them once.",
        schema(oldest=OLDEST, newest=NEWEST),
    ),
    "get_activity": (
        get_activity,
        "Get one workout in detail, including zones and intervals.",
        {**schema(activity_id={"type": "string", "description": "id from list_activities"}),
         "required": ["activity_id"]},
    ),
    "get_wellness": (
        get_wellness,
        "Daily fitness (ctl), fatigue (atl), resting HR, HRV, sleep and weight. "
        "Form is ctl minus atl. Default: last 14 days.",
        schema(oldest=OLDEST, newest=NEWEST),
    ),
    "get_planned": (
        get_planned,
        "Planned workouts, races and notes on the calendar. Default: next 14 days.",
        schema(oldest=OLDEST, newest=NEWEST),
    ),
}


def authorized():
    expected = os.environ.get("CONNECTOR_KEY", "")
    if len(expected) < MIN_KEY_LENGTH:
        return False  # unset or weak key: stay closed
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        token.strip().encode(), expected.encode()
    )


def rpc_error(msg_id, code, message, status=200):
    body = {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
    return jsonify(body), status


def call_tool(params):
    entry = TOOLS.get(params.get("name"))
    if entry is None:
        return None
    args = params.get("arguments") or {}
    try:
        if not isinstance(args, dict):
            raise ToolError("arguments must be an object.")
        text, failed = json.dumps(entry[0](args), ensure_ascii=False), False
    except ToolError as e:
        text, failed = str(e), True
    return {"content": [{"type": "text", "text": text}], "isError": failed}


@bp.post("/mcp")
def mcp():
    if not authorized():
        return jsonify(error="unauthorized"), 401, {"WWW-Authenticate": "Bearer"}

    msg = request.get_json(silent=True)
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        return rpc_error(None, -32600, "Invalid request", 400)
    if "id" not in msg:
        return "", 202  # notification, no reply expected

    params = msg.get("params")
    params = params if isinstance(params, dict) else {}
    method = msg["method"]

    if method == "initialize":
        wanted = params.get("protocolVersion")
        result = {
            "protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "wigbo-training", "version": "1.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [
            {"name": name, "description": text, "inputSchema": spec,
             "annotations": {"readOnlyHint": True}}
            for name, (_, text, spec) in TOOLS.items()
        ]}
    elif method == "tools/call":
        result = call_tool(params)
        if result is None:
            return rpc_error(msg["id"], -32602, "Unknown tool")
    else:
        return rpc_error(msg["id"], -32601, "Method not found")
    return jsonify(jsonrpc="2.0", id=msg["id"], result=result)
