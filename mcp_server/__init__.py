"""Proteus stdio MCP bridge (Phase 1 privacy enclave).

This package hosts a thin `stdio` MCP server that exposes four staging-only
tools backed by the local Proteus backend over HTTP.

Hard constraints for this package (enforced by ``tests/test_proteus_mcp.py``):

* It must **never** import :mod:`backend`, ``lancedb``, ``sqlite3``, or
  ``sentence_transformers``.  The bridge is a separate process; importing the
  backend here would pull the embedding model and the vector store into the
  same process and blow the 8 GB VRAM budget.
* It communicates **only** over HTTP against ``PROTEUS_API_URL``
  (default ``http://127.0.0.1:8000``).
* It never sends mail.  Every draft is staged as ``PENDING_REVIEW`` for the
  user to review and send inside the Proteus workspace.
* It writes nothing to ``stdout`` except the MCP JSON-RPC framing.  Logging
  goes to ``stderr`` so it cannot corrupt the protocol stream.
"""

from __future__ import annotations

__all__ = ["proteus_mcp"]
