"""Exact-match, encoded and structured-data secret redaction."""

import base64
import codecs
import json
import re
from collections.abc import Iterable, Mapping
from threading import RLock
from urllib.parse import quote, quote_plus

from .providers import CredentialValue


REDACTION_MARKER = "[REDACTED]"


class SecretRedactionError(RuntimeError):
    """Raised when secret redaction cannot safely continue."""


class SecretRedactor:
    """Redacts registered secrets from text, streams and structured data."""

    __slots__ = (
        "_secrets", "_variants", "_pattern", "_buffer",
        "_stream_started", "_finished", "_lock", "_max_buffer_chars", "_max_chunk_chars", "_byte_decoder",
    )

    def __init__(self, *, max_buffer_chars: int = 1_000_000, max_chunk_chars: int = 1_000_000) -> None:
        for limit in (max_buffer_chars, max_chunk_chars):
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                raise SecretRedactionError("Invalid redaction stream limit.")
        self._secrets: set[str] = set()
        self._variants: set[str] = set()
        self._pattern = None
        self._buffer = ""
        self._stream_started = False
        self._finished = False
        self._lock = RLock()
        self._max_buffer_chars = max_buffer_chars
        self._max_chunk_chars = max_chunk_chars
        self._byte_decoder = codecs.getincrementaldecoder("utf-8")("strict")

    @staticmethod
    def _make_variants(value: str) -> set[str]:
        encoded = value.encode("utf-8")

        # Exact matching is always enabled. Derived representations of
        # short secrets are omitted because they can be common data.
        variants = {value}

        if len(encoded) >= 8:
            variants.update({
                quote(value, safe=""),
                quote_plus(value, safe=""),
                json.dumps(value, ensure_ascii=True)[1:-1],
            })

            standard = base64.b64encode(encoded).decode("ascii")
            urlsafe = base64.urlsafe_b64encode(encoded).decode("ascii")

            variants.update({
                standard,
                urlsafe,
                standard.rstrip("="),
                urlsafe.rstrip("="),
            })

        return {item for item in variants if item}

    def register(self, credential: CredentialValue) -> None:
        self.register_many((credential,))

    def register_many(self, credentials: Iterable[CredentialValue]) -> None:
        if isinstance(credentials, (str, bytes)):
            raise SecretRedactionError("Invalid credential collection.")
        try:
            items = tuple(credentials)
        except TypeError:
            raise SecretRedactionError("Invalid credential collection.") from None

        if any(not isinstance(item, CredentialValue) for item in items):
            raise SecretRedactionError("Invalid credential registration.")

        values = tuple(item.reveal() for item in items)
        if any(not isinstance(value, str) or not value for value in values):
            raise SecretRedactionError("Empty secrets cannot be registered.")

        with self._lock:
            if self._stream_started or self._finished:
                raise SecretRedactionError(
                    "Secret registration is closed for this stream."
                )

            self._secrets.update(values)
            self._rebuild_pattern()

    def _rebuild_pattern(self) -> None:
        self._variants = set()
        for secret in self._secrets:
            self._variants.update(self._make_variants(secret))

        if not self._variants:
            self._pattern = None
            return

        alternatives = sorted(self._variants, key=len, reverse=True)
        self._pattern = re.compile(
            "(?=(" + "|".join(re.escape(value) for value in alternatives) + "))"
        )

    def _redact(self, text: str) -> str:
        if self._pattern is None:
            return text

        spans = []
        for match in self._pattern.finditer(text):
            start, end = match.span(1)
            if spans and start <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], end))
            else:
                spans.append((start, end))

        if not spans:
            return text

        parts = []
        cursor = 0
        for start, end in spans:
            parts.append(text[cursor:start])
            parts.append(REDACTION_MARKER)
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)

    def redact_text(self, text: str) -> str:
        if not isinstance(text, str):
            raise SecretRedactionError("Redaction input must be text.")
        with self._lock:
            if self._finished:
                raise SecretRedactionError("Redactor is closed.")
            return self._redact(text)

    def redact_structured(self, value):
        """Return a recursively redacted copy of JSON-compatible data."""
        with self._lock:
            if self._finished:
                raise SecretRedactionError("Redactor is closed.")
            try:
                return self._redact_value(value, set(), 0)
            except RecursionError:
                raise SecretRedactionError(
                    "Structured data exceeds safe nesting limits."
                ) from None

    def _redact_value(self, value, active, depth):
        import math

        if depth > 100:
            raise SecretRedactionError(
                "Structured data exceeds safe nesting limits."
            )

        if isinstance(value, str):
            return self._redact(value)

        if isinstance(value, (list, tuple, Mapping)):
            identity = id(value)
            if identity in active:
                raise SecretRedactionError(
                    "Circular structured data is not supported."
                )
            active.add(identity)
            try:
                if isinstance(value, list):
                    return [
                        self._redact_value(item, active, depth + 1)
                        for item in value
                    ]

                if isinstance(value, tuple):
                    return tuple(
                        self._redact_value(item, active, depth + 1)
                        for item in value
                    )

                result = {}
                for key, item in value.items():
                    if not isinstance(key, str):
                        raise SecretRedactionError(
                            "Structured mapping keys must be strings."
                        )
                    safe_key = self._redact(key)
                    if safe_key in result:
                        raise SecretRedactionError(
                            "Redaction caused a structured key collision."
                        )
                    result[safe_key] = self._redact_value(
                        item, active, depth + 1
                    )
                return result
            finally:
                active.remove(identity)

        if value is None or isinstance(value, (bool, int)):
            return value

        if isinstance(value, float) and math.isfinite(value):
            return value

        raise SecretRedactionError(
            "Unsupported value in structured data."
        )

    def redact_json(self, text: str) -> str:
        """Parse, recursively redact and serialize valid JSON text."""
        if not isinstance(text, str):
            raise SecretRedactionError("JSON input must be text.")
        def reject_nonstandard_constant(_value):
            raise ValueError("Non-standard JSON constant.")

        try:
            parsed = json.loads(
                text,
                parse_constant=reject_nonstandard_constant,
            )
        except (ValueError, TypeError, RecursionError):
            raise SecretRedactionError("Invalid JSON input.") from None

        safe = self.redact_structured(parsed)
        try:
            return json.dumps(
                safe,
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError, RecursionError):
            raise SecretRedactionError(
                "Unable to serialize redacted JSON."
            ) from None

    def feed(self, chunk: str) -> str:
        if not isinstance(chunk, str):
            raise SecretRedactionError("Stream chunks must be text.")

        with self._lock:
            if self._finished:
                raise SecretRedactionError("Redactor is closed.")

            if len(chunk) > self._max_chunk_chars:
                self.abort()
                raise SecretRedactionError("Redaction stream chunk limit exceeded.")
            if len(self._buffer) + len(chunk) > self._max_buffer_chars:
                self.abort()
                raise SecretRedactionError("Redaction stream buffer limit exceeded.")
            self._stream_started = True
            self._buffer += chunk

            if self._pattern is None:
                output = self._buffer
                self._buffer = ""
                return output

            max_secret_length = max(map(len, self._variants))
            cutoff = max(0, len(self._buffer) - max_secret_length + 1)

            if cutoff:
                for match in self._pattern.finditer(self._buffer):
                    start, end = match.span(1)
                    if start < cutoff < end:
                        cutoff = start
                        break

            if cutoff == 0:
                return ""

            safe_text = self._buffer[:cutoff]
            self._buffer = self._buffer[cutoff:]
            return self._redact(safe_text)

    def feed_bytes(self, chunk: bytes) -> str:
        """Feed UTF-8 bytes across arbitrary byte boundaries."""
        if not isinstance(chunk, bytes) or len(chunk) > self._max_chunk_chars:
            self.abort()
            raise SecretRedactionError("Invalid or oversized UTF-8 chunk.")
        with self._lock:
            if self._finished:
                raise SecretRedactionError("Redactor is closed.")
            try:
                decoded = self._byte_decoder.decode(chunk, final=False)
            except UnicodeDecodeError:
                self.abort()
                raise SecretRedactionError("Invalid UTF-8 stream input.") from None
            return self.feed(decoded)

    def flush(self) -> str:
        with self._lock:
            if self._finished:
                return ""
            try:
                final_text = self._byte_decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                self.abort()
                raise SecretRedactionError("Incomplete UTF-8 stream input.") from None
            if final_text:
                self.feed(final_text)
            output = self._redact(self._buffer)
            self._buffer = ""
            self._finished = True
            self._secrets.clear()
            self._variants.clear()
            self._pattern = None
            return output

    def abort(self) -> None:
        """Discard all buffered data and permanently close this redactor."""
        with self._lock:
            self._buffer = ""
            self._secrets.clear()
            self._variants.clear()
            self._pattern = None
            self._finished = True

    def redact_chunks(
        self,
        chunks: Iterable[str],
        *,
        max_output_chars: int = 1_000_000,
    ) -> str:
        """Return a complete redacted stream, or no result on failure.

        This operation owns the stream lifecycle. It must start before any
        feed() or flush() calls. Intermediate output remains private until
        successful finalization.
        """
        if (
            isinstance(max_output_chars, bool)
            or not isinstance(max_output_chars, int)
            or max_output_chars <= 0
        ):
            raise SecretRedactionError("Invalid stream output limit.")

        if isinstance(chunks, (str, bytes)):
            raise SecretRedactionError("Stream input must be an iterable of chunks.")

        with self._lock:
            if self._stream_started or self._finished:
                raise SecretRedactionError(
                    "Complete-stream processing requires a fresh redactor."
                )

            output = []
            output_length = 0

            try:
                for chunk in chunks:
                    piece = self.feed(chunk)
                    output_length += len(piece)
                    if output_length > max_output_chars:
                        raise SecretRedactionError(
                            "Redacted stream exceeds the configured output limit."
                        )
                    output.append(piece)

                final_piece = self.flush()
                output_length += len(final_piece)
                if output_length > max_output_chars:
                    raise SecretRedactionError(
                        "Redacted stream exceeds the configured output limit."
                    )
                output.append(final_piece)

                return "".join(output)

            except BaseException:
                self.abort()
                raise

    @property
    def finished(self) -> bool:
        with self._lock:
            return self._finished

    def __repr__(self) -> str:
        return (
            "SecretRedactor("
            f"registered_secrets={len(self._secrets)}, "
            f"stream_started={self._stream_started}, "
            f"finished={self._finished}, values=[REDACTED])"
        )

    __str__ = __repr__
