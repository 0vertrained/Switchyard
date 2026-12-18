"""An OpenAI-compatible fake model provider for drills, load tests and unit tests."""

from .app import create_app

__all__ = ["create_app"]
