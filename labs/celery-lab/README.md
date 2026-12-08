# Celery lab

A five-line Celery app used in Chapter 10 to compare Celery with the Task API's
PostgreSQL queue. It is a standalone lab; it is not imported by the API.

Start Redis from the Task API folder:

```bash
cd projects/backend-journey/task-api
docker compose up -d redis
```

Then, from this folder, start a worker in one terminal:

```bash
cd projects/backend-journey/task-api/labs/celery-lab
uv run --no-project --with "celery[redis]" celery -A tasks worker --pool=solo --loglevel=info
```

On Windows the `solo` pool avoids the process-fork model Celery uses on Linux.
Wait for the `ready.` line (it can take ~20 seconds on a cold start), then submit
a task from a second terminal:

```bash
uv run --no-project --with "celery[redis]" python -c "from tasks import add; r = add.delay(20, 22); print('task id', r.id); print('result', r.get(timeout=20))"
```

Expected:

```text
task id d35a6af8-d5c6-4e72-bfdb-f9938278d3e9
result 42
```

The task ID changes on every run. The result is stored in Redis database 1, so
you can restart the worker and still read the result.
