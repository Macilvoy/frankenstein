import pytest

from core.credentials.providers import CredentialValue
from core.credentials.redaction import (
    REDACTION_MARKER,
    SecretRedactionError,
    SecretRedactor,
)


def make_redactor(*secrets):
    redactor = SecretRedactor()
    redactor.register_many(
        CredentialValue(secret) for secret in secrets
    )
    return redactor


def test_exact_secret_is_redacted():
    redactor = make_redactor("secret-token")
    assert redactor.redact_text(
        "Authorization: secret-token"
    ) == f"Authorization: {REDACTION_MARKER}"


def test_multiple_secrets_are_redacted():
    redactor = make_redactor("alpha-secret", "beta-secret")
    result = redactor.redact_text("alpha-secret and beta-secret")
    assert result == f"{REDACTION_MARKER} and {REDACTION_MARKER}"


def test_longest_overlapping_secret_is_matched_first():
    redactor = make_redactor("secret", "secret-value")
    assert redactor.redact_text("secret-value") == REDACTION_MARKER


def test_secret_split_across_two_chunks_is_redacted():
    redactor = make_redactor("super-secret")
    output = redactor.feed("prefix super-")
    output += redactor.feed("secret suffix")
    output += redactor.flush()
    assert output == f"prefix {REDACTION_MARKER} suffix"
    assert "super-secret" not in output


def test_secret_split_across_many_chunks_is_redacted():
    redactor = make_redactor("abcdefghi")
    output = "".join(redactor.feed(part) for part in (
        "ab", "cd", "ef", "gh", "i"
    ))
    output += redactor.flush()
    assert output == REDACTION_MARKER


def test_match_crossing_safe_cutoff_is_held_intact():
    redactor = make_redactor("12345678")
    output = redactor.feed("prefix-12345")
    assert "12345" not in output
    output += redactor.feed("678-suffix")
    output += redactor.flush()
    assert output == f"prefix-{REDACTION_MARKER}-suffix"


def test_unrelated_stream_text_is_preserved():
    redactor = make_redactor("hidden")
    output = redactor.feed("ordinary ")
    output += redactor.feed("text")
    output += redactor.flush()
    assert output == "ordinary text"


def test_empty_chunks_are_safe():
    redactor = make_redactor("secret")
    assert redactor.feed("") == ""
    output = redactor.feed("sec")
    output += redactor.feed("ret")
    output += redactor.flush()
    assert output == REDACTION_MARKER


def test_registration_after_stream_start_is_rejected():
    redactor = make_redactor("first")
    redactor.feed("output")
    with pytest.raises(SecretRedactionError):
        redactor.register(CredentialValue("second"))


def test_invalid_batch_does_not_partially_register():
    redactor = SecretRedactor()
    with pytest.raises(SecretRedactionError):
        redactor.register_many((
            CredentialValue("valid-secret"),
            "not-a-credential",
        ))
    assert redactor.redact_text("valid-secret") == "valid-secret"


def test_empty_secret_rejected():
    with pytest.raises(ValueError):
        CredentialValue("")


def test_duplicate_registration_is_safe():
    redactor = make_redactor("secret", "secret")
    assert redactor.redact_text("secret") == REDACTION_MARKER


def test_flush_redacts_remaining_buffer():
    redactor = make_redactor("secret")
    output = redactor.feed("prefix secret")
    output += redactor.flush()
    assert output == f"prefix {REDACTION_MARKER}"


def test_flush_is_idempotent():
    redactor = make_redactor("secret")
    redactor.feed("secret")
    assert redactor.flush() == REDACTION_MARKER
    assert redactor.flush() == ""
    assert redactor.finished


def test_feed_after_flush_is_rejected():
    redactor = make_redactor("secret")
    redactor.flush()
    with pytest.raises(SecretRedactionError):
        redactor.feed("more output")


def test_repr_does_not_expose_secrets():
    redactor = make_redactor("highly-sensitive-value")
    rendered = repr(redactor) + str(redactor)
    assert "highly-sensitive-value" not in rendered
    assert REDACTION_MARKER in rendered


def test_non_text_input_is_rejected():
    redactor = make_redactor("secret")
    with pytest.raises(SecretRedactionError):
        redactor.redact_text(b"secret")
    with pytest.raises(SecretRedactionError):
        redactor.feed(None)


def test_no_secrets_registered_preserves_stream():
    redactor = SecretRedactor()
    output = redactor.feed("first ")
    output += redactor.feed("second")
    output += redactor.flush()
    assert output == "first second"


def test_registration_after_flush_is_rejected():
    redactor = make_redactor("secret")
    redactor.flush()
    with pytest.raises(SecretRedactionError):
        redactor.register(CredentialValue("another"))


def test_secret_is_not_emitted_before_full_match_is_known():
    redactor = make_redactor("top-secret")
    first = redactor.feed("top-sec")
    assert "top-sec" not in first
    second = redactor.feed("ret")
    final = redactor.flush()
    assert first + second + final == REDACTION_MARKER

import json
def test_url_encoded_secret_is_redacted():
    redactor = make_redactor("token value/with+symbols")
    encoded = "token%20value%2Fwith%2Bsymbols"
    assert redactor.redact_text(encoded) == REDACTION_MARKER


def test_form_encoded_secret_is_redacted():
    redactor = make_redactor("token value")
    assert redactor.redact_text("token+value") == REDACTION_MARKER


def test_base64_secret_is_redacted():
    import base64
    secret = "sensitive-token"
    encoded = base64.b64encode(secret.encode()).decode()
    redactor = make_redactor(secret)
    assert redactor.redact_text(encoded) == REDACTION_MARKER


def test_urlsafe_base64_secret_is_redacted():
    import base64
    secret = "sensitive-token"
    encoded = base64.urlsafe_b64encode(secret.encode()).decode()
    redactor = make_redactor(secret)
    assert redactor.redact_text(encoded) == REDACTION_MARKER


def test_unpadded_base64_secret_is_redacted():
    import base64
    secret = "secret!!"
    encoded = base64.b64encode(secret.encode()).decode().rstrip("=")
    redactor = make_redactor(secret)
    assert redactor.redact_text(encoded) == REDACTION_MARKER


def test_json_escaped_secret_is_redacted():
    redactor = make_redactor('secret"with\\\\quotes')
    escaped = json.dumps('secret"with\\\\quotes')[1:-1]
    assert redactor.redact_text(escaped) == REDACTION_MARKER


def test_structured_dictionary_values_are_redacted():
    redactor = make_redactor("private-token")
    data = {
        "authorization": "Bearer private-token",
        "nested": {"value": "private-token"},
    }
    result = redactor.redact_structured(data)
    assert result["authorization"] == f"Bearer {REDACTION_MARKER}"
    assert result["nested"]["value"] == REDACTION_MARKER
    assert data["nested"]["value"] == "private-token"


def test_structured_list_and_tuple_are_redacted():
    redactor = make_redactor("private-token")
    result = redactor.redact_structured(
        ["private-token", ("private-token", 42)]
    )
    assert result == [REDACTION_MARKER, (REDACTION_MARKER, 42)]


def test_structured_dictionary_keys_are_redacted():
    redactor = make_redactor("private-token")
    result = redactor.redact_structured({
        "private-token": "safe",
        "other": "value",
    })
    assert REDACTION_MARKER in result
    assert result[REDACTION_MARKER] == "safe"


def test_structured_key_collision_fails_closed():
    redactor = make_redactor("private-token")
    with pytest.raises(SecretRedactionError):
        redactor.redact_structured({
            "private-token": "first",
            REDACTION_MARKER: "second",
        })


def test_json_text_remains_valid_after_redaction():
    import json
    redactor = make_redactor("private-token")
    result = redactor.redact_json(
        '{"token":"private-token","count":3,"items":["private-token"]}'
    )
    parsed = json.loads(result)
    assert parsed == {
        "token": REDACTION_MARKER,
        "count": 3,
        "items": [REDACTION_MARKER],
    }


def test_json_object_keys_are_redacted():
    import json
    redactor = make_redactor("private-token")
    result = json.loads(
        redactor.redact_json('{"private-token":"value"}')
    )
    assert result == {REDACTION_MARKER: "value"}


def test_invalid_json_fails_closed():
    redactor = make_redactor("private-token")
    with pytest.raises(SecretRedactionError):
        redactor.redact_json('{"token":')


def test_non_string_structured_key_fails_closed():
    redactor = make_redactor("private-token")
    with pytest.raises(SecretRedactionError):
        redactor.redact_structured({1: "private-token"})


def test_unsupported_structured_value_fails_closed():
    redactor = make_redactor("private-token")
    with pytest.raises(SecretRedactionError):
        redactor.redact_structured({"value": object()})


def test_encoded_secret_split_across_stream_chunks():
    import base64
    secret = "private-token"
    encoded = base64.b64encode(secret.encode()).decode()
    redactor = make_redactor(secret)
    output = ""
    for part in (encoded[:3], encoded[3:7], encoded[7:]):
        output += redactor.feed(part)
    output += redactor.flush()
    assert output == REDACTION_MARKER


def test_encoded_secret_registration_is_redacted_in_text():
    redactor = make_redactor("a/b cdef")
    assert redactor.redact_text("a%2Fb%20cdef") == REDACTION_MARKER


def test_structured_redaction_after_stream_start_remains_available():
    redactor = make_redactor("private-token")
    redactor.feed("ordinary output")
    result = redactor.redact_structured({"value": "private-token"})
    assert result["value"] == REDACTION_MARKER
    redactor.flush()



def test_overlapping_secrets_are_all_redacted():
    redactor = make_redactor("abc", "bcde")
    assert redactor.redact_text("abcde") == REDACTION_MARKER


def test_overlapping_secrets_inside_larger_text():
    redactor = make_redactor("abc", "bcde")
    assert redactor.redact_text("prefix abcde suffix") == (
        f"prefix {REDACTION_MARKER} suffix"
    )


def test_overlapping_secrets_are_redacted_in_stream():
    redactor = make_redactor("abc", "bcde")
    output = redactor.feed("prefix abc")
    output += redactor.feed("de suffix")
    output += redactor.flush()
    assert output == f"prefix {REDACTION_MARKER} suffix"


def test_unicode_secret_is_redacted():
    redactor = make_redactor("пароль秘密🔐")
    assert redactor.redact_text("value=пароль秘密🔐") == (
        f"value={REDACTION_MARKER}"
    )


def test_unicode_secret_split_at_every_character_boundary():
    secret = "пароль秘密🔐"
    for split in range(len(secret) + 1):
        redactor = make_redactor(secret)
        output = redactor.feed(secret[:split])
        output += redactor.feed(secret[split:])
        output += redactor.flush()
        assert output == REDACTION_MARKER, f"Failed split {split}"


def test_encoded_unicode_secret_is_redacted():
    from urllib.parse import quote
    secret = "пароль秘密🔐"
    redactor = make_redactor(secret)
    assert redactor.redact_text(quote(secret, safe="")) == REDACTION_MARKER


def test_circular_structured_data_fails_closed():
    redactor = make_redactor("private-token")
    value = {"safe": "value"}
    value["self"] = value
    with pytest.raises(SecretRedactionError):
        redactor.redact_structured(value)


def test_excessively_nested_structured_data_fails_closed():
    redactor = make_redactor("private-token")
    value = "private-token"
    for _ in range(105):
        value = [value]
    with pytest.raises(SecretRedactionError):
        redactor.redact_structured(value)


def test_non_finite_structured_float_fails_closed():
    redactor = make_redactor("private-token")
    with pytest.raises(SecretRedactionError):
        redactor.redact_structured({"value": float("nan")})


def test_nonstandard_nan_json_fails_closed():
    redactor = make_redactor("private-token")
    with pytest.raises(SecretRedactionError):
        redactor.redact_json('{"value": NaN}')


def test_nonstandard_infinity_json_fails_closed():
    redactor = make_redactor("private-token")
    with pytest.raises(SecretRedactionError):
        redactor.redact_json('{"value": Infinity}')


def test_json_excessive_nesting_fails_closed():
    redactor = make_redactor("private-token")
    text = "[" * 1100 + '"private-token"' + "]" * 1100
    with pytest.raises(SecretRedactionError):
        redactor.redact_json(text)



def test_short_secret_does_not_generate_common_encoded_variants():
    redactor = make_redactor("a")
    assert redactor.redact_text("a") == REDACTION_MARKER
    assert redactor.redact_text("YQ==") == "YQ=="


def test_short_secret_still_redacts_exact_form_in_stream():
    redactor = make_redactor("abc")
    output = redactor.feed("prefix ")
    output += redactor.feed("abc")
    output += redactor.flush()
    assert output == f"prefix {REDACTION_MARKER}"


def test_short_secret_does_not_generate_url_encoded_variant():
    redactor = make_redactor("a/b")
    assert redactor.redact_text("a%2Fb") == "a%2Fb"


def test_eight_byte_secret_generates_encoded_variants():
    import base64
    secret = "12345678"
    redactor = make_redactor(secret)
    encoded = base64.b64encode(secret.encode()).decode()
    assert redactor.redact_text(encoded) == REDACTION_MARKER


def test_unicode_secret_threshold_uses_utf8_bytes():
    secret = "秘密秘密"
    assert len(secret) < 8
    assert len(secret.encode("utf-8")) >= 8

    import base64
    encoded = base64.b64encode(secret.encode()).decode()
    redactor = make_redactor(secret)
    assert redactor.redact_text(encoded) == REDACTION_MARKER

def test_abort_discards_buffer_and_closes_redactor():
    redactor = make_redactor("private-token")
    redactor.feed("private-token pending")
    redactor.abort()

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()
    assert redactor._variants == set()
    assert redactor._pattern is None

    with pytest.raises(SecretRedactionError):
        redactor.feed("more")


def test_abort_is_idempotent():
    redactor = make_redactor("private-token")
    redactor.abort()
    redactor.abort()
    assert redactor.finished


def test_redact_chunks_returns_only_complete_redacted_output():
    redactor = make_redactor("private-token")
    result = redactor.redact_chunks([
        "prefix private-",
        "token suffix",
    ])

    assert result == f"prefix {REDACTION_MARKER} suffix"
    assert redactor.finished


def test_redact_chunks_handles_empty_input():
    redactor = make_redactor("private-token")
    assert redactor.redact_chunks([]) == ""
    assert redactor.finished


def test_redact_chunks_aborts_on_invalid_chunk():
    redactor = make_redactor("private-token")

    with pytest.raises(SecretRedactionError):
        redactor.redact_chunks([
            "safe provisional output",
            None,
        ])

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()


def test_redact_chunks_aborts_when_iterator_raises():
    redactor = make_redactor("private-token")

    def failing_chunks():
        yield "safe provisional output"
        raise RuntimeError("upstream failure")

    with pytest.raises(RuntimeError, match="upstream failure"):
        redactor.redact_chunks(failing_chunks())

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()


def test_redact_chunks_aborts_when_output_limit_is_exceeded():
    redactor = make_redactor("private-token")

    with pytest.raises(SecretRedactionError, match="output limit"):
        redactor.redact_chunks(
            ["12345", "67890"],
            max_output_chars=8,
        )

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "10", None])
def test_redact_chunks_rejects_invalid_output_limit(limit):
    redactor = make_redactor("private-token")

    with pytest.raises(SecretRedactionError):
        redactor.redact_chunks([], max_output_chars=limit)

    assert not redactor.finished


def test_redact_chunks_requires_fresh_redactor():
    redactor = make_redactor("private-token")
    redactor.feed("provisional")

    with pytest.raises(SecretRedactionError, match="fresh redactor"):
        redactor.redact_chunks(["more"])

    assert not redactor.finished
    redactor.abort()


def test_redact_chunks_does_not_return_partial_output_on_failure():
    redactor = make_redactor("private-token")
    returned = []

    def consume():
        returned.append(
            redactor.redact_chunks([
                "safe provisional output",
                object(),
            ])
        )

    with pytest.raises(SecretRedactionError):
        consume()

    assert returned == []
    assert redactor.finished
def test_utf8_byte_stream_redacts_secret_split_at_every_byte_boundary():
    secret = "\u79d8\u5bc6\u79d8\u5bc6\u79d8\u5bc6"
    redactor = make_redactor(secret)
    payload = f"prefix {secret} suffix".encode("utf-8")

    output = ""
    for byte in payload:
        output += redactor.feed_bytes(bytes([byte]))
    output += redactor.flush()

    assert output == f"prefix {REDACTION_MARKER} suffix"
    assert secret not in output


def test_utf8_byte_stream_rejects_malformed_input_and_aborts():
    redactor = make_redactor("private-token")

    with pytest.raises(SecretRedactionError):
        redactor.feed_bytes(b"\xff")

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()


def test_utf8_byte_stream_rejects_incomplete_sequence_on_flush():
    redactor = make_redactor("private-token")
    redactor.feed_bytes(bytes([0xE7]))

    with pytest.raises(SecretRedactionError, match="Incomplete UTF-8"):
        redactor.flush()

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()

def test_stream_buffer_limit_aborts_and_clears_sensitive_state():
    redactor = SecretRedactor(max_buffer_chars=8, max_chunk_chars=8)
    redactor.register(CredentialValue("private-token"))

    redactor.feed("12345")
    with pytest.raises(SecretRedactionError, match="buffer"):
        redactor.feed("6789")

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()
    assert redactor._variants == set()


def test_stream_chunk_limit_aborts_and_clears_sensitive_state():
    redactor = SecretRedactor(max_buffer_chars=16, max_chunk_chars=4)
    redactor.register(CredentialValue("private-token"))

    with pytest.raises(SecretRedactionError, match="chunk"):
        redactor.feed("12345")

    assert redactor.finished
    assert redactor._buffer == ""
    assert redactor._secrets == set()
    assert redactor._variants == set()

