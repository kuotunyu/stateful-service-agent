"""Old confirmed work must not undo a later cancellation in a second session."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from test_service import commit, draft

from agent.service import BookingService, Conflict


@pytest.mark.parametrize("fault", ["before_commit", "after_commit"])
def test_recovery_after_another_session_cancels(tmp_path, fault):
    path = tmp_path / "cross-session.db"
    svc = BookingService(path)
    a, b = (svc.new_session("alice")["id"] for _ in range(2))
    original = commit(svc, a, draft(svc, a))["receipt"]["booking"]
    move = draft(svc, a, "reschedule", "2030-01-09T14:00:00+08:00", booking_id=original["id"])
    assert commit(svc, a, move, fault)["delivery"] == "unknown"
    cancel = draft(svc, b, "cancel", booking_id=original["id"])
    final = commit(svc, b, cancel)["receipt"]["booking"]
    assert final["status"] == "cancelled"
    assert final["version"] == (2 if fault == "before_commit" else 3)
    reopened = BookingService(path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: reopened.recover(), range(2)))
    if fault == "before_commit":
        assert reopened.operation(a, move["id"])["status"] == "failed"
        with pytest.raises(Conflict):
            commit(reopened, a, move)
    else:
        # Retrying a committed request returns its historical receipt only.
        assert commit(reopened, a, move)["receipt"]["booking"]["version"] == 2
    assert reopened.recover() == []
    for session in (a, b):
        assert reopened.snapshot(session)["bookings"] == [final]
