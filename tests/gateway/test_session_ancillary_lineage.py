"""The gateway's roster walk of a session's compression lineage must not read the session row.

The roster polls the lineage for every open session, and the session row costs a prompt/tool JOIN
and a tool-pin decode per hop — so the walk moved to the lineage edge query alone.
"""

import pytest

from gateway.session_ancillary import _compression_lineage
from persistence.conversation.sessions import NewSession
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.fixture
def db(tmp_path):
    """A persistence handle on a profile home."""
    return storage_handle(tmp_path)


def _seed(db, session_id, source="local", parent=None, model_config=None):
    db.sessions.create(NewSession(session_id=session_id, source=source, parent_session_id=parent,
                                  model_config=model_config))


def test_the_walk_answers_the_compression_continuation_chain(db):
    _seed(db, "p")
    db.sessions.end("p", "compression")
    _seed(db, "c1", parent="p")
    _seed(db, "c2", parent="c1")
    db.sessions.end("c1", "compression")

    assert _compression_lineage(db, "c2") == frozenset({"c2", "c1", "p"})


def test_the_walk_stops_at_a_fork_of_a_compressed_parent(db):
    _seed(db, "p")
    db.sessions.end("p", "compression")
    _seed(db, "fork", parent="p", model_config={"_branched_from": "p"})

    assert _compression_lineage(db, "fork") == frozenset({"fork"})


def test_the_walk_never_reads_the_session_row(db, monkeypatch):
    _seed(db, "p")
    db.sessions.end("p", "compression")
    _seed(db, "c1", parent="p")

    def _boom(*_args, **_kwargs):
        raise AssertionError("the lineage walk must not read the session row")

    monkeypatch.setattr(type(db.sessions), "get", _boom)

    assert _compression_lineage(db, "c1") == frozenset({"c1", "p"})
