from celery import Celery

app = Celery(
    "celery-lab",
    broker="redis://localhost:6379/0",
    backend="redis://localhost:6379/1",
)


@app.task
def add(a: int, b: int) -> int:
    return a + b
