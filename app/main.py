import os

from fastapi import FastAPI

app = FastAPI(title="Hello API", version="0.1.0")


@app.get("/")
def root():
    return {"message": "Hello, backend!", "status": "ok"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/config")
def config():
    return {
        "environment": os.getenv("ENVIRONMENT", "development"),
        "log_level": os.getenv("LOG_LEVEL", "info"),
    }


@app.get("/version")
def version():
    return {"version": "0.1.0"}
