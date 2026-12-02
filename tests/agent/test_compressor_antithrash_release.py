"""The anti-thrash backoff must not be a permanent one-way gate.

``should_compress()`` returns False once ``_ineffective_compression_count``
reaches 2. The counter is cleared only by:

  * a compression that saves >=10% -- which that same gate prevents running,
  * ``on_session_reset()``  -- /new or /reset, a human action,
  * ``update_model()``      -- a model switch, a human action.

So for an unattended session (gateway, cron job, kanban worker) the gate is
permanent: context keeps growing every turn, nothing ever compresses again,
and the session eventually dies on a context-length rejection with no way
back. The backoff is the right trade while the request still fits; it is the
wrong trade once overflow is imminent, where a weak compression strictly beats
a guaranteed rejection.

These tests pin the escape hatch while keeping the backoff's actual purpose
(not burning auxiliary-LLM calls on useless passes under normal pressure).
"""

import pytest

from agent.context_compressor import ContextCompressor


@pytest.fixture
def compressor():
    c = ContextCompressor(
        model="gpt-4o", quiet_mode=True, config_context_length=100_000,
    )
    assert c.context_length == 100_000
    return c


class TestAntiThrashBackoff:
    def test_backoff_still_applies_under_normal_pressure(self, compressor):
        """Purpose of the gate is preserved: no thrashing while we still fit."""
        compressor._ineffective_compression_count = 2
        # Over the threshold but comfortably under the window.
        tokens = compressor.threshold_tokens + 10
        assert tokens < compressor.critical_tokens
        assert compressor.should_compress(tokens) is False

    def test_below_threshold_never_compresses(self, compressor):
        compressor._ineffective_compression_count = 0
        assert compressor.should_compress(compressor.threshold_tokens - 1) is False

    def test_backoff_yields_when_overflow_is_imminent(self, compressor):
        """The escape hatch: critical pressure overrides the backoff."""
        compressor._ineffective_compression_count = 2
        assert compressor.should_compress(compressor.critical_tokens) is True
        assert compressor.should_compress(compressor.context_length) is True
        assert compressor.should_compress(compressor.context_length * 10) is True

    def test_session_is_not_permanently_wedged(self, compressor):
        """Regression: growth past the window must never silently stop compressing."""
        compressor._ineffective_compression_count = 5  # deeply backed off
        for over in (1.0, 1.5, 2.0, 10.0):
            tokens = int(compressor.context_length * over)
            assert compressor.should_compress(tokens) is True, (
                f"prompt at {over}x the context window ({tokens:,} tokens) did "
                "not trigger compression — the session is wedged and will die "
                "on a context-length rejection"
            )

    def test_critical_is_never_below_threshold(self):
        """``threshold_tokens`` has a MINIMUM_CONTEXT_LENGTH floor that can sit
        above 90% of a small window; critical must not invert below it."""
        for ctx in (8_000, 32_000, 128_000, 1_000_000):
            c = ContextCompressor(
                model="gpt-4o", quiet_mode=True, config_context_length=ctx,
            )
            assert c.critical_tokens >= c.threshold_tokens, (
                f"ctx={ctx}: critical {c.critical_tokens} < threshold "
                f"{c.threshold_tokens} — the override would fire before the "
                "normal threshold and defeat the backoff entirely"
            )

    def test_effective_compression_clears_the_counter(self, compressor):
        """Sanity: the normal reset path still works."""
        compressor._ineffective_compression_count = 2
        assert compressor.should_compress(compressor.threshold_tokens + 10) is False
        compressor.on_session_reset()
        assert compressor._ineffective_compression_count == 0
        assert compressor.should_compress(compressor.threshold_tokens + 10) is True
