"""
KsADK: Agent Runtime Platform for AI agents.

Build with ADK, LangGraph, LangChain or DeepAgents; run, debug, deploy and
observe through one runtime experience.
"""

import os as _os

from ksadk.agent import Agent
from ksadk.version import VERSION

# Capture operator bindings before project launch can load an Agent's .env.
# The referenced values are read only inside an authorized resource session.
_MCP_RESOURCE_HEADER_BINDINGS = _os.environ.get("KSADK_MCP_RESOURCE_HEADER_BINDINGS", "{}")

__version__ = VERSION
__author__ = "KsADK Team"

__all__ = ["Agent", "VERSION"]
