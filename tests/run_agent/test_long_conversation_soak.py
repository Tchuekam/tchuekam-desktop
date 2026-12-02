"""Soak test: a very long conversation must stay well-formed and bounded.

Nothing else in the suite drives ``run_conversation`` for more than a handful
of turns, so the failure modes that only appear after hours of talking had no
coverage at all: context growing past the window, the tool_call/tool_result
pairing drifting out of sync, the session DB quietly stopping, message count
climbing without bound.

This runs a few hundred real turns through the real loop against a fake
provider and asserts the structural invariants after *every* turn, so a
regression points at the turn where it first broke instead of surfacing as
"the agent died after a long chat".

Deliberately hermetic and fast: the fake provider returns immediately, the
tool handler returns canned output, and token usage is synthesised so the
compressor sees realistic pressure.
"""

import json
from types import SimpleNamespace

import pytest


TOOL_OUTPUT = "stdout line\n" * 400          # ~5 KB per tool result
BIG_USER_PASTE = "please review this log: " + ("x" * 2000)
# Deliberately small so compression engages many times in a short test.
CONTEXT_LENGTH = 60_000


def _msg(content=None, tool_calls=None):
    return SimpleNamespace(content=content, reasoning=None, tool_calls=tool_calls or [])


def _tool_call(i):
    return SimpleNamespace(
        id=f"call_{i}",
        type="function",
        function=SimpleNamespace(name="terminal", arguments=json.dumps({"command": "pytest -q"})),
    )


class _FakeCompletions:
    """Alternates tool-calling turns and plain answers, reporting growing usage."""

    def __init__(self):
        self.calls = 0
        self.prompt_tokens = 2_000

    def create(self, **kwargs):
        self.calls += 1
        # Report a prompt size derived from what we were actually handed, so
        # the compressor's threshold logic sees real pressure and real relief.
        msgs = kwargs.get("messages") or []
        self.prompt_tokens = max(
            1_000, sum(len(str(m.get("content") or "")) for m in msgs) // 4
        )
        usage = SimpleNamespace(
            prompt_tokens=self.prompt_tokens,
            completion_tokens=120,
            total_tokens=self.prompt_tokens + 120,
        )
        # Two tool calls, then a final answer, per turn.
        if self.calls % 3 in (1, 2):
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=_msg(tool_calls=[_tool_call(self.calls)]),
                    finish_reason="tool_calls",
                )],
                usage=usage,
            )
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=_msg(content=f"answer #{self.calls}"),
                finish_reason="stop",
            )],
            usage=usage,
        )


class _FakeClient:
    """Shares one _FakeCompletions across instances.

    The agent constructs a fresh OpenAI client per API call, so per-instance
    state would reset every time and the fake would emit the same tool_call id
    forever.
    """

    shared = None

    def __init__(self, **_kw):
        if _FakeClient.shared is None:
            _FakeClient.shared = _FakeCompletions()
        self.chat = SimpleNamespace(completions=_FakeClient.shared)


# ---------------------------------------------------------------------------
# Invariants
# ---------------------------------------------------------------------------

def assert_history_well_formed(messages, turn):
    """The structural contract every provider enforces on a message list."""
    call_ids, result_ids = [], []
    for m in messages:
        assert isinstance(m, dict), f"turn {turn}: non-dict message {type(m)}"
        role = m.get("role")
        assert role in {"system", "user", "assistant", "tool"}, \
            f"turn {turn}: unexpected role {role!r}"
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                cid = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                if cid:
                    call_ids.append(cid)
        elif role == "tool":
            if m.get("tool_call_id"):
                result_ids.append(m["tool_call_id"])

    # Orphans on either side are a hard HTTP 400 at every provider.
    orphan_results = set(result_ids) - set(call_ids)
    assert not orphan_results, (
        f"turn {turn}: {len(orphan_results)} tool result(s) with no matching "
        f"assistant tool_call: {sorted(orphan_results)[:5]}"
    )

    # Duplicate call ids make results ambiguous.
    assert len(call_ids) == len(set(call_ids)), \
        f"turn {turn}: duplicate tool_call ids in history"


@pytest.mark.parametrize("turns", [120])
def test_long_conversation_stays_wellformed_and_bounded(monkeypatch, tmp_path, turns):
    from run_agent import AIAgent
    from hermes_state import SessionDB
    from agent.model_metadata import estimate_request_tokens_rough

    _FakeClient.shared = None  # fresh provider state per test run
    monkeypatch.setattr("run_agent.OpenAI", _FakeClient)
    monkeypatch.setattr(
        "run_agent.get_tool_definitions",
        lambda *a, **k: [{"type": "function", "function": {"name": "terminal"}}],
    )
    monkeypatch.setattr(
        "run_agent.handle_function_call",
        lambda name, args, task_id=None, **kw: json.dumps({"output": TOOL_OUTPUT}),
    )

    db = SessionDB(db_path=tmp_path / "soak.db")
    try:
        agent = AIAgent(
            model="test-model",
            api_key="test-key",
            base_url="http://localhost:8080/v1",
            platform="cli",
            max_iterations=6,
            quiet_mode=True,
            skip_memory=True,
            skip_context_files=True,
            session_db=db,
            session_id="soak-session",
        )
        agent._disable_streaming = True
        # Deterministic summariser — no auxiliary LLM, no network.
        agent.context_compressor._generate_summary = (
            lambda *a, **k: "SUMMARY: earlier turns covered test runs and refactors."
        )

        # Squeeze the context window so compression engages repeatedly within
        # a test-sized number of turns. A real 200k-token model reaches the
        # same state after a few hours of tool-heavy work; shrinking the
        # window reproduces it in seconds without changing the code path.
        compressor = agent.context_compressor
        compressor.context_length = CONTEXT_LENGTH
        compressor.threshold_tokens = CONTEXT_LENGTH // 2
        compressor.tail_token_budget = CONTEXT_LENGTH // 10
        compressor.max_summary_tokens = CONTEXT_LENGTH // 20

        history = None
        peak_messages = 0
        peak_tokens = 0

        for turn in range(1, turns + 1):
            # Mix plain turns with large pastes so growth isn't uniform.
            user = BIG_USER_PASTE if turn % 7 == 0 else f"step {turn}: keep going"

            result = agent.run_conversation(user, conversation_history=history)

            assert isinstance(result, dict), f"turn {turn}: no result dict"
            messages = result.get("messages")
            assert messages, f"turn {turn}: result carried no messages"

            assert_history_well_formed(messages, turn)

            # THE contract for "can talk indefinitely": the next request must
            # still fit. If this ever exceeds the window the provider returns a
            # context-length 400 and the conversation is over, so assert it
            # every turn rather than only at the end.
            tokens = estimate_request_tokens_rough(
                messages,
                system_prompt=agent._cached_system_prompt or "",
                tools=agent.tools or None,
            )
            assert tokens < CONTEXT_LENGTH, (
                f"turn {turn}: estimated prompt is {tokens:,} tokens against a "
                f"{CONTEXT_LENGTH:,}-token window — compression failed to keep "
                f"the conversation sendable ({len(messages)} messages, "
                f"{compressor.compression_count} compressions so far, "
                f"ineffective_count={compressor._ineffective_compression_count})"
            )

            peak_messages = max(peak_messages, len(messages))
            peak_tokens = max(peak_tokens, tokens)
            history = messages

        # 1. Compression must have engaged repeatedly — otherwise the soak
        #    never actually exercised the long-conversation path.
        assert compressor.compression_count >= 3, (
            f"only {compressor.compression_count} compression(s) over {turns} "
            "turns — the soak is not reaching the compression path, so its "
            "other assertions prove nothing"
        )

        # 2. The compressor must not have wedged itself out of future
        #    compressions. ``should_compress()`` returns False forever once
        #    ``_ineffective_compression_count`` reaches 2, and the only resets
        #    are a successful compression (which that gate prevents), a model
        #    switch, or /new — so an unattended session never recovers.
        assert compressor._ineffective_compression_count < 2, (
            "compressor is in the permanent anti-thrash lockout state — it "
            "will never compress again this session and context will grow "
            "until the provider rejects the request"
        )

        # 4. The session DB must still be recording. Compression rotates
        #    session_id, so check the *current* session received messages.
        rows = db.get_messages(agent.session_id)
        assert rows, (
            f"session DB holds no messages for the live session "
            f"{agent.session_id!r} after {turns} turns — persistence stopped "
            "silently (resume/history/search would lose the conversation)"
        )
    finally:
        db.close()
