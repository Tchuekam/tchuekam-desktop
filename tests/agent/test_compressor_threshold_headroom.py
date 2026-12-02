"""The compression threshold must always leave headroom below the window.

``threshold_tokens`` floors at ``MINIMUM_CONTEXT_LENGTH`` (64K) so large-window
models don't compress prematurely. That floor used to be applied with no
relation to the window, so small-but-allowed windows got a threshold flush
against their own limit:

    window 65,536  ->  threshold 64,000  (97.7% of the window, 1,536 headroom)
    window 64,000  ->  threshold 64,000  (100%, zero headroom)

65,536 is not hypothetical: it is the value Hermes' own Ollama guidance
recommends (``OLLAMA_CONTEXT_LENGTH=65536``, ``model.ollama_num_ctx: 65536``),
and it passes the ``_ctx < MINIMUM_CONTEXT_LENGTH`` rejection in
``agent/agent_init.py`` because it is above the minimum. With 1,536 tokens of
headroom, compression fires only once the prompt is already at the limit, and a
single ordinary tool result (one file read or test-suite log, ~15K tokens)
overshoots the window before the next preflight check — the provider rejects
the request and the conversation dies a few turns in.

The ceiling only binds when ``0.75 * window < 64K`` (windows under ~85,300), so
every larger window must keep byte-identical behaviour.
"""

import pytest

from agent.context_compressor import (
    _THRESHOLD_CEILING_FRACTION,
    ContextCompressor,
)
from agent.model_metadata import MINIMUM_CONTEXT_LENGTH


def _compressor(ctx, pct=0.50):
    return ContextCompressor(
        model="m", quiet_mode=True, threshold_percent=pct, config_context_length=ctx,
    )


class TestThresholdHeadroom:
    @pytest.mark.parametrize("ctx", [64_000, 65_536, 70_000, 80_000, 85_333])
    def test_small_windows_keep_headroom(self, ctx):
        """The previously broken range must leave room to grow past the trigger."""
        c = _compressor(ctx)
        assert c.threshold_tokens < ctx, (
            f"window {ctx:,}: threshold {c.threshold_tokens:,} is at or above "
            "the window — compression can only fire once the request is "
            "already unsendable"
        )
        headroom = ctx - c.threshold_tokens
        assert headroom >= ctx * 0.2, (
            f"window {ctx:,}: only {headroom:,} tokens of headroom between the "
            "threshold and the window; one ordinary tool result (~15K tokens) "
            "would overshoot before the next preflight check"
        )

    @pytest.mark.parametrize(
        "ctx,expected",
        [
            (85_334, MINIMUM_CONTEXT_LENGTH),   # first window where the floor wins
            (100_000, MINIMUM_CONTEXT_LENGTH),
            (128_000, MINIMUM_CONTEXT_LENGTH),
            (200_000, 100_000),
            (1_000_000, 500_000),
        ],
    )
    def test_large_windows_are_unchanged(self, ctx, expected):
        """No behaviour change above the ceiling's binding range."""
        assert _compressor(ctx).threshold_tokens == expected

    @pytest.mark.parametrize("ctx", [64_000, 65_536, 100_000, 200_000])
    def test_threshold_never_exceeds_ceiling(self, ctx):
        c = _compressor(ctx)
        assert c.threshold_tokens <= int(ctx * _THRESHOLD_CEILING_FRACTION)

    def test_floor_still_prevents_premature_compression(self):
        """The floor's purpose survives: a big window doesn't compress at 1%."""
        c = _compressor(1_000_000, pct=0.01)
        assert c.threshold_tokens == MINIMUM_CONTEXT_LENGTH

    @pytest.mark.parametrize("ctx", [64_000, 65_536, 100_000, 200_000])
    def test_update_model_applies_the_same_cap(self, ctx):
        """A model switch must not reintroduce the flush-against-window state.

        ``update_model`` recomputes the threshold independently (the 200K
        long-context-tier step-down calls it), so it needs the same clamp.
        """
        c = _compressor(200_000)
        c.update_model(model="m2", context_length=ctx)
        assert c.threshold_tokens == _compressor(ctx).threshold_tokens
        assert c.threshold_tokens < ctx

    @pytest.mark.parametrize("ctx", [64_000, 65_536, 128_000, 200_000])
    def test_compression_can_actually_fire_below_the_window(self, ctx):
        """should_compress() must say yes while the request is still sendable."""
        c = _compressor(ctx)
        sendable = int(ctx * 0.80)
        assert c.should_compress(sendable) is True, (
            f"window {ctx:,}: a {sendable:,}-token prompt (80% of the window, "
            "still sendable) did not trigger compression"
        )
