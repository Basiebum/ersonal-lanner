"""Calls to the intervals.icu API with the owner's personal key."""
import os

import requests

API = "https://intervals.icu/api/v1"


class IntervalsError(Exception):
    """A problem worth showing to the person, in plain words."""


def call(method, path, params=None, body=None, timeout=20):
    key = os.environ.get("INTERVALS_API_KEY", "").strip()
    if not key:
        raise IntervalsError("INTERVALS_API_KEY is not set on the server.")
    try:
        r = requests.request(method, API + path, params=params, json=body,
                             auth=("API_KEY", key), timeout=timeout)
    except requests.RequestException:
        raise IntervalsError("Could not reach intervals.icu. Try again in a moment.")
    if r.status_code in (401, 403):
        raise IntervalsError("intervals.icu refused the API key. Check INTERVALS_API_KEY.")
    if r.status_code == 404:
        raise IntervalsError("Not found on intervals.icu.")
    if r.status_code == 429:
        raise IntervalsError("intervals.icu rate limit reached. Wait a bit.")
    if not r.ok:
        raise IntervalsError(f"intervals.icu returned an error ({r.status_code}).")
    if not r.content:
        return None
    try:
        return r.json()
    except ValueError:
        raise IntervalsError("intervals.icu sent an unreadable reply.")
