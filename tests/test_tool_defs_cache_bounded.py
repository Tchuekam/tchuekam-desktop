"""Regression: get_tool_definitions()'s memo cache must be bounded.

``model_tools._tool_defs_cache`` is keyed on
``(enabled, disabled, registry._generation, config_fingerprint, ...)``.

Two of those components rotate during normal operation of a long-lived
process:

* ``registry._generation`` bumps on every ``register()`` / ``deregister()`` /
  ``register_toolset_alias()`` — i.e. on plugin and toolset churn.
* the config fingerprint is ``(st_mtime_ns, st_size)`` of config.yaml, which
  changes on every ``save_config_value()`` — /model, /skin, tool toggles,
  skill installs, and ~30 other call sites.

Each entry holds a full tool-schema list (tens to hundreds of KiB), and
``_clear_tool_defs_cache()`` is only wired to a couple of explicit
invalidation hooks — nothing evicts on key rotation. As a plain dict the
cache therefore leaked one whole schema list per rotation for the lifetime of
the process (measured: 6.3 MiB after 100 rotations with only 29 tools
available; far worse with a full toolset), which is a slow memory leak in
exactly the long-running gateway / cron / kanban-worker case.

The repo already has this eviction idiom in two other places —
``_SKILLS_PROMPT_CACHE`` (agent/prompt_builder.py, LRU max 8) and
``_client_cache`` (agent/auxiliary_client.py, FIFO max 64). This test pins the
invariant rather than any specific bound value.
"""

import model_tools
from tools.registry import registry


class TestToolDefsCacheBounded:
    def test_generation_churn_does_not_grow_cache_without_bound(self):
        model_tools._clear_tool_defs_cache()
        cap = model_tools._TOOL_DEFS_CACHE_MAX

        # Far more distinct cache keys than the cap allows.
        for _ in range(cap * 4):
            registry._generation += 1
            model_tools.get_tool_definitions(quiet_mode=True)

        assert len(model_tools._tool_defs_cache) <= cap, (
            f"cache grew to {len(model_tools._tool_defs_cache)} entries with a "
            f"cap of {cap} — each entry is a full tool-schema list, so an "
            "unbounded cache is a per-key-rotation memory leak"
        )

    def test_cache_still_serves_hits_for_the_live_key(self):
        """Bounding must not defeat the memoization the cache exists for."""
        model_tools._clear_tool_defs_cache()

        first = model_tools.get_tool_definitions(quiet_mode=True)
        entries_after_first = len(model_tools._tool_defs_cache)
        second = model_tools.get_tool_definitions(quiet_mode=True)

        assert entries_after_first == 1
        assert len(model_tools._tool_defs_cache) == 1, "repeat call must hit, not re-insert"
        assert [t["function"]["name"] for t in first] == [
            t["function"]["name"] for t in second
        ]

    def test_recent_key_is_retained_under_churn(self):
        """LRU, not random: the most recent key must survive eviction."""
        model_tools._clear_tool_defs_cache()

        for _ in range(model_tools._TOOL_DEFS_CACHE_MAX * 2):
            registry._generation += 1
            model_tools.get_tool_definitions(quiet_mode=True)

        before = len(model_tools._tool_defs_cache)
        # Same generation as the last insert -> must be a cache hit.
        model_tools.get_tool_definitions(quiet_mode=True)
        assert len(model_tools._tool_defs_cache) == before

    def test_callers_get_an_independent_list(self):
        """Mutating a returned list must not poison the cached entry.

        run_agent appends memory/LCM schemas to ``agent.tools``; if that
        mutated the cached list, a long-lived gateway would accumulate
        duplicate tool names and providers that enforce uniqueness
        (DeepSeek, Kimi, MiMo) reject the request with HTTP 400 (issue #17335).
        """
        model_tools._clear_tool_defs_cache()

        first = model_tools.get_tool_definitions(quiet_mode=True)
        n = len(first)
        first.append({"type": "function", "function": {"name": "_injected_"}})

        second = model_tools.get_tool_definitions(quiet_mode=True)
        assert len(second) == n, "cached schema list was mutated by a caller"
        assert "_injected_" not in [t["function"]["name"] for t in second]
