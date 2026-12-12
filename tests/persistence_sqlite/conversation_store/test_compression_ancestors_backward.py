"""The backward compression walk the gateway's roster polls: the narrow edge query must answer
exactly what the session-row walk answered, and must not read the session row at all.

The session-row walk costs a prompt/tool JOIN and a tool-pin decode per hop (and the parent's row
again for the verdict); the gateway polled it for every open session, so the walk moved to the edge
query alone. The semantics must not move with it.
"""

import pytest

from persistence.sqlite.conversation import sessions as repository_sessions
from persistence.sqlite.conversation._store import sessions as store_sessions
from persistence.sqlite.conversation._store.compression import (
    get_compression_ancestors_backward,
    publish_compression_child,
)
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


@pytest.fixture
def db(store):
    """The store's StoreHolder, shared with its repositories."""
    return store.holder()


def _row_walk(store, session_id):
    """The session-row walk the narrow walk replaces."""
    ids, current = {session_id}, session_id
    row = store.sessions.get(current)
    while row and store.lineage.is_compression_child(row) and row.parent_session_id not in ids and len(ids) < 200:
        current = row.parent_session_id
        ids.add(current)
        row = store.sessions.get(current)
    return frozenset(ids)


def _compress(db, parent, child, source="local"):
    """Publish *child* as *parent*'s compression continuation (the publication ends the parent)."""
    publish_compression_child(db, parent_session_id=parent, child_session_id=child, source=source,
                              system_prompt="p", messages=[{"role": "user", "content": "summary"}],
                              require_compression_lease=False)


class TestBackwardWalk:
    def test_a_lone_session_is_its_own_lineage(self, store, db):
        seed_session(store, "s1", "local")
        assert get_compression_ancestors_backward(db, "s1") == ["s1"]

    def test_a_compression_child_continues_its_parent(self, store, db):
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")
        assert get_compression_ancestors_backward(db, "c1") == ["c1", "p"]

    def test_a_two_hop_chain_walks_to_the_root(self, store, db):
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")
        _compress(db, "c1", "c2")
        assert get_compression_ancestors_backward(db, "c2") == ["c2", "c1", "p"]

    def test_a_branch_fork_of_a_compressed_parent_is_its_own_conversation(self, store, db):
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")
        seed_session(store, "fork", "local", parent_session_id="p", model_config={"_branched_from": "p"})
        assert get_compression_ancestors_backward(db, "fork") == ["fork"]

    def test_a_reset_fork_of_a_compressed_parent_is_its_own_conversation(self, store, db):
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")
        seed_session(store, "reset", "local", parent_session_id="p", model_config={"_reset_from": "p"})
        assert get_compression_ancestors_backward(db, "reset") == ["reset"]

    def test_a_child_of_a_parent_that_did_not_end_by_compression_is_its_own(self, store, db):
        seed_session(store, "other", "local")
        store.sessions.end("other", "tui_close")
        seed_session(store, "child", "local", parent_session_id="other")
        assert get_compression_ancestors_backward(db, "child") == ["child"]

    def test_a_tool_child_is_its_own_conversation(self, store, db):
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")
        seed_session(store, "tool", "tool", parent_session_id="p")
        assert get_compression_ancestors_backward(db, "tool") == ["tool"]

    def test_a_marker_naming_another_session_does_not_divert_the_walk(self, store, db):
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")
        seed_session(store, "c2", "local", parent_session_id="p", model_config={"_branched_from": "elsewhere"})
        assert get_compression_ancestors_backward(db, "c2") == ["c2", "p"]

    def test_it_answers_what_the_session_row_walk_answers(self, store, db):
        """The mixed graph: a two-hop chain, a fork of its root, a sibling under the root, and a
        child of a parent that ended otherwise."""
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")
        _compress(db, "c1", "c2")
        seed_session(store, "fork", "local", parent_session_id="p", model_config={"_branched_from": "p"})
        seed_session(store, "sibling", "local", parent_session_id="p")
        seed_session(store, "other", "local")
        store.sessions.end("other", "tui_close")
        seed_session(store, "child", "local", parent_session_id="other")

        for session_id in ("p", "c1", "c2", "fork", "sibling", "child", "other", "missing"):
            assert frozenset(get_compression_ancestors_backward(db, session_id)) == _row_walk(store, session_id), \
                session_id

    def test_it_never_reads_the_session_row(self, store, db, monkeypatch):
        seed_session(store, "p", "local")
        _compress(db, "p", "c1")

        def _boom(*_args, **_kwargs):
            raise AssertionError("the backward walk must not read the session row")

        monkeypatch.setattr(repository_sessions, "get_session", _boom)
        monkeypatch.setattr(store_sessions, "get_session", _boom)

        assert get_compression_ancestors_backward(db, "c1") == ["c1", "p"]
