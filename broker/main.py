"""ASGI entry point: `uvicorn broker.main:app`."""
from .api import create_app

app = create_app()
