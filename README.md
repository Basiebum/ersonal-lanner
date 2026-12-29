# wigbo.nl

Personal website of Bastiaan Wigboldus — a single Flask page (`templates/landing.html`)
with images in `static/images/`.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

## Deploy

Deployed on Render with `gunicorn app:app` (see `Procfile`). The website itself needs no
environment variables; the training connector below needs two.

## Training connector for Claude

`training_connector.py` serves a read-only MCP endpoint at `/mcp`, so Claude can read
workouts, wellness data and planned sessions from intervals.icu.

Set these in Render under Environment (never commit them, this repo is public):

| Variable | Value |
| --- | --- |
| `INTERVALS_API_KEY` | API key from the intervals.icu settings page |
| `CONNECTOR_KEY` | Random secret of at least 32 characters |

In Claude, add a custom connector with URL `https://www.wigbo.nl/mcp`. Include `www`:
the bare domain redirects, which breaks the connection. Leave the sign-in method on OAuth,
then paste `CONNECTOR_KEY` on the login page that opens. To sign Claude out, change
`CONNECTOR_KEY`.

Without a valid `CONNECTOR_KEY` the endpoint refuses every request.

## Gym import from FitHero

`POST /gym/import` takes a FitHero backup and puts the workouts in intervals.icu. Sending
the same backup twice is safe. An iPhone Shortcut sends it with the header
`Authorization: Bearer <GYM_KEY>`. Set `GYM_KEY` in Render: a random secret of at least
32 characters, different from `CONNECTOR_KEY`. Never commit a real backup, this repo is public.

Tests: `pip install pytest && pytest`

## Archive

The earlier version with the planner, login and training dashboard is preserved
on the branch `archive/full-app-2026-10-01`.
