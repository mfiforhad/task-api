# Task API

A small FastAPI service used to learn Git, GitHub, and deployment.

## Live API

https://<your-service>.onrender.com

## Requirements

- Python 3.12+
- uv

## Run locally

```powershell
uv sync
uv run uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000/docs.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Hello message |
| GET | `/health` | Health check |
| GET | `/config` | Non-sensitive configuration |
| GET | `/version` | App version |

## Test

```powershell
curl.exe -s http://127.0.0.1:8000/health
```

## Deploy

Deployed on Render from the `main` branch.

## Project structure

```text
task-api/
  app/
    __init__.py
    main.py
```
