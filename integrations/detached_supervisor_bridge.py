"""Shared harness-facing detached-supervisor bridge interface.

The concrete transport is supplied by the Windows supervisor integration
module; harness adapters depend on this stable bridge import rather than
importing platform-specific providers directly.
"""
from integrations.windows_supervisor_adapter import DetachedSupervisorAdapterBridge

__all__ = ["DetachedSupervisorAdapterBridge"]
