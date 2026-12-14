from __future__ import annotations

import threading

from core.context.llmlingua import LLMLinguaCompressor
from core.environment.runtime import IntegrationRuntimeState


class LLMLinguaRuntimeAdapter:
    """Environment-managed, guarded owner of one lazy LLMLingua worker."""

    def __init__(
        self,
        compressor: LLMLinguaCompressor | None = None,
    ) -> None:
        self.compressor = compressor or LLMLinguaCompressor()
        self._active = False
        self._last_error: str | None = None
        self._lock = threading.RLock()

    def inspect(self) -> IntegrationRuntimeState:
        with self._lock:
            if not self._active:
                return IntegrationRuntimeState(
                    active=False,
                    healthy=None,
                    diagnostic="Inactive; model worker is stopped.",
                )
            if self._last_error:
                return IntegrationRuntimeState(
                    active=True,
                    healthy=False,
                    diagnostic=self._last_error,
                )
            return IntegrationRuntimeState(
                active=True,
                healthy=None,
                diagnostic="Active; model loading is lazy.",
            )

    def activate(self) -> None:
        with self._lock:
            self._last_error = None
            self._active = True

    def deactivate(self) -> None:
        with self._lock:
            self._active = False
            self.compressor.close()

    def compress(
        self,
        text: str,
        *,
        category: str,
        execution_role: str,
    ) -> str | None:
        with self._lock:
            if not self._active:
                return None
            try:
                return self.compressor.compress(
                    text,
                    category=category,
                    execution_role=execution_role,
                )
            except Exception as exc:
                self._last_error = (
                    f"LLMLingua compression failed: {type(exc).__name__}: {exc}"
                )
                raise

    def close(self) -> None:
        self.deactivate()
