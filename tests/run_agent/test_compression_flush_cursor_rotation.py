"""Regression: the session-DB flush cursor must never survive a session rotation.

``_flush_messages_to_session_db`` treats ``_last_flushed_db_idx`` as a
high-water mark *into the current messages list*::

    flush_from = max(start_idx, self._last_flushed_db_idx)
    for idx in range(flush_from, len(messages)): ...

Context compression replaces ``messages`` with a much shorter summarised list
and rotates ``agent.session_id`` to a brand-new row. The cursor reset that
makes the new (short) list writable lives at the *end* of the DB-split block
in ``agent/conversation_compression.py``, several DB calls after the id has
already been rotated. If any of those calls raises (SQLite lock contention,
disk full, a corrupted row) the handler only logs a warning — leaving
``session_id`` rotated but the cursor stale and far beyond ``len(messages)``.

``range(stale_cursor, len(short_list))`` is then empty forever, so every
message for the rest of the session is silently dropped: the conversation
continues in memory while the session DB is frozen, and resume / history /
FTS search lose everything after the compression point.

Compression only happens in long conversations, so this is precisely the
"talked for a long time and the transcript stops" failure.
"""

import os
from unittest.mock import patch

import pytest


def _make_agent(session_db, session_id):
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
        from run_agent import AIAgent

        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            model="test/model",
            quiet_mode=True,
            session_db=session_db,
            session_id=session_id,
            skip_context_files=True,
            skip_memory=True,
        )
    agent._ensure_db_session()
    return agent


class TestFlushCursorSurvivesRotation:
    def test_stale_cursor_after_rotation_drops_every_later_message(self, tmp_path):
        """A cursor left over from the pre-compression list must not wedge writes."""
        from hermes_state import SessionDB

        db = SessionDB(db_path=tmp_path / "rot.db")
        try:
            agent = _make_agent(db, "sess-pre-rotation")

            # A long pre-compression history, fully flushed.
            long_history = [
                {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
                for i in range(40)
            ]
            agent._flush_messages_to_session_db(long_history, None)
            assert len(db.get_messages(agent.session_id)) == 40
            assert agent._last_flushed_db_idx == 40

            # Compression rotates to a new session row and hands back a SHORT list.
            new_sid = "sess-post-rotation"
            db.create_session(session_id=new_sid, source="cli", model="test/model")
            agent.session_id = new_sid
            agent._session_db_created = True
            compressed = [
                {"role": "user", "content": "[context summary]"},
                {"role": "assistant", "content": "understood"},
                {"role": "user", "content": "what next?"},
            ]

            # The cursor reset is what makes this writable. Simulate the
            # documented failure: the DB-split block raised after the id
            # rotation, so the reset never ran.
            agent._flush_messages_to_session_db(compressed, None)

            rows = db.get_messages(new_sid)
            assert len(rows) == len(compressed), (
                "compressed messages were silently dropped: a stale flush cursor "
                f"({agent._last_flushed_db_idx}) exceeded len(messages) "
                f"({len(compressed)}), so range() was empty and nothing was "
                "written to the rotated session"
            )

            # And the session must keep accepting new messages afterwards.
            compressed.append({"role": "assistant", "content": "next step"})
            agent._flush_messages_to_session_db(compressed, None)
            assert len(db.get_messages(new_sid)) == len(compressed)
        finally:
            db.close()

    def test_compression_db_failure_still_leaves_session_writable(self, tmp_path):
        """Drive the real compress_context() with a failing create_session."""
        from hermes_state import SessionDB
        from agent import conversation_compression

        db = SessionDB(db_path=tmp_path / "fail.db")
        try:
            agent = _make_agent(db, "sess-compress-fail")

            long_history = [{"role": "system", "content": "sys"}] + [
                {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " * 40}
                for i in range(40)
            ]
            agent._flush_messages_to_session_db(long_history, None)
            pre_cursor = agent._last_flushed_db_idx
            assert pre_cursor == len(long_history)

            # Deterministic summary so no auxiliary LLM is needed.
            agent.context_compressor._generate_summary = (
                lambda *a, **k: "SUMMARY: earlier turns."
            )

            # create_session fails *after* session_id has already rotated.
            orig_create = db.create_session

            def boom(*a, **k):
                raise RuntimeError("database is locked")

            with patch.object(db, "create_session", side_effect=boom):
                compressed, _sys = conversation_compression.compress_context(
                    agent, list(long_history), "sys", task_id="default",
                )

            # Compression still returned a shorter list and rotated the id.
            assert len(compressed) < len(long_history)

            # Whatever happened to the DB, the flush cursor must not be
            # stranded beyond the new list length -- otherwise every
            # subsequent message in this session is silently discarded.
            assert agent._last_flushed_db_idx <= len(compressed), (
                f"flush cursor {agent._last_flushed_db_idx} is beyond the "
                f"compressed list ({len(compressed)}) after a failed DB split — "
                "all later messages in this session would be silently dropped"
            )
        finally:
            db.close()
