"""Isolate SSE event loops."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def isolate_sse_shutdown(monkeypatch):
    """Each test represents a fresh runtime, not a previously stopped Uvicorn app.

    SSE-Starlette observes real Uvicorn shutdown and retains a process-wide
    flag. Tunnel tests stop real servers; leaking that flag into a later A2A
    test cancels its response before headers are sent. Keep shutdown behavior
    within each test intact while isolating independent runtime lifecycles.
    """
    sse = sys.modules.get("sse_starlette.sse")
    if sse is not None:
        monkeypatch.setattr(sse.AppStatus, "should_exit", False)
