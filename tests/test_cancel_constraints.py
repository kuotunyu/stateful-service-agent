"""A cancellation must match the existing booking before confirmation is offered."""

import pytest
from test_api import client_for, send


def confirm(client, op):
    return client.post(
        f"/api/operations/{op['id']}/confirm", json={"confirmation": op["confirmation"]}
    )


@pytest.fixture
def booked(tmp_path):
    client = client_for(tmp_path)
    client.app.state.service.clock = lambda: 1893456000  # 2030-01-01 08:00 in Taipei
    op = send(client, "預約冷氣維修 明天 10:00", "create")["operation"]
    booking = confirm(client, op).json()["receipt"]["booking"]
    assert booking["slot"] == "2030-01-02T10:00:00+08:00"
    return client, booking


def assert_clarification(client, booking, result):
    assert result["operation"]["status"] == "draft"
    assert not result["operation"]["confirmation"]
    assert "請" in result["text"] and "預約" in result["text"]
    state = client.get("/api/state").json()
    assert state["bookings"] == [booking]
    assert not any(op["status"] == "waiting_confirmation" for op in state["operations"])


@pytest.mark.parametrize("with_id", [False, True])
@pytest.mark.parametrize(
    "constraint, matches",
    [
        ("明天 10:00", True),
        ("明天 14:00", False),
        ("後天 10:00", False),
        ("後天 14:00", False),
        ("後天", False),
        ("下午兩點", False),
        ("洗衣機維修", False),
    ],
)
def test_cancel_checks_all_supplied_details(booked, with_id, constraint, matches):
    client, booking = booked
    prefix = booking["id"][:10] if with_id else ""
    result = send(client, f"取消預約 {prefix} {constraint}", "cancel")
    if not matches:
        assert_clarification(client, booking, result)
        return
    op = result["operation"]
    assert op["action"] == "cancel" and op["status"] == "waiting_confirmation"
    assert op["payload"]["booking_id"] == booking["id"]
    assert op["payload"]["slot"] == booking["slot"] and op["confirmation"]
    assert client.get("/api/state").json()["bookings"] == [booking]


def test_cancel_correction_replaces_old_confirmation_and_keeps_unresolved_date(booked):
    client, booking = booked
    old = send(client, "取消明天的預約", "cancel")["operation"]
    conflict = send(client, "後天", "wrong-day")
    assert_clarification(client, booking, conflict)
    assert confirm(client, old).status_code == 409
    assert_clarification(client, booking, send(client, "10:00", "time"))
    corrected = send(client, "明天", "correct-day")["operation"]
    assert corrected["action"] == "cancel"
    assert send(client, "後天", "wrong-day") == conflict
    receipt = confirm(client, corrected).json()["receipt"]
    assert receipt["booking"]["status"] == "cancelled"
    assert confirm(client, corrected).json()["receipt"] == receipt


def test_unknown_id_cannot_fall_back_to_only_booking_on_followup(booked):
    client, booking = booked
    unknown = "a" * 10 if booking["id"][0] != "a" else "b" * 10
    assert_clarification(client, booking, send(client, f"取消 {unknown}", "unknown"))
    assert_clarification(client, booking, send(client, "明天 10:00", "time"))
    assert_clarification(client, booking, send(client, "冷氣 明天 10:00", "service"))
    assert_clarification(
        client, booking, send(client, f"取消 {unknown} {booking['id']}", "ambiguous")
    )
    resolved = send(client, booking["id"], "correct-id")["operation"]
    assert resolved["status"] == "waiting_confirmation" and resolved["action"] == "cancel"


@pytest.mark.parametrize("bad_id", ["ABC", "12345", "XYZ1234567", ""])
def test_explicit_invalid_id_does_not_mean_no_id(booked, bad_id):
    client, booking = booked
    result = send(client, f"取消預約編號 {bad_id}", "invalid")
    assert_clarification(client, booking, result)
    assert "編號" in result["text"]
    corrected = send(client, f"編號：{booking['id']}", "correct")["operation"]
    assert corrected["action"] == "cancel" and corrected["status"] == "waiting_confirmation"
    assert corrected["payload"]["booking_id"] == booking["id"]


@pytest.mark.parametrize("reference", ["", "0912345678", "編號：{id}"])
def test_optional_id_or_mobile_number_preserves_single_booking_selection(booked, reference):
    client, booking = booked
    result = send(client, "取消預約 " + reference.format(id=booking["id"]), "cancel")
    op = result["operation"]
    assert op["action"] == "cancel" and op["status"] == "waiting_confirmation"
    assert op["payload"]["booking_id"] == booking["id"]


@pytest.mark.parametrize(
    "alternatives, field",
    [
        ("明天或今天", "date"),
        ("2030-01-02 或後天", "date"),
        ("2030-01-02 或 2030-01-03", "date"),
        ("10:00 或 14:00", "time"),
        ("上午十點或下午兩點", "time"),
        ("10:00 或下午兩點", "time"),
        ("冷氣或洗衣機", "service"),
    ],
)
def test_cancel_never_chooses_one_of_multiple_details(booked, alternatives, field):
    client, booking = booked
    result = send(client, f"取消 {booking['id']} {alternatives}", "ambiguous")
    assert_clarification(client, booking, result)
    # The next turn must not silently inherit one of the alternatives.
    assert result["operation"]["payload"][field] is None
    assert_clarification(client, booking, send(client, "冷氣", "service"))


def test_cancel_accepts_equivalent_date_and_time_repeated_in_different_formats(booked):
    client, booking = booked
    result = send(client, "取消明天 2030-01-02 上午十點（10:00）的預約", "equivalent")
    op = result["operation"]
    assert op["action"] == "cancel" and op["status"] == "waiting_confirmation"
    assert op["payload"]["booking_id"] == booking["id"]


@pytest.mark.parametrize(
    "details",
    [
        {"date": "2030-01-03"},
        {"time": "14:00"},
        {"service": "洗衣機維修"},
        {"slot": "2030-01-03T10:00:00+08:00"},
        {"slot": "2030-01-02T10:00:00+08:00", "time": "14:00"},
    ],
)
def test_form_cannot_bypass_cancel_checks(booked, details):
    client, booking = booked
    response = client.post(
        "/api/proposals",
        json={
            "request_id": "form",
            "proposal": {"action": "cancel", "booking_id": booking["id"], **details},
        },
    )
    assert_clarification(client, booking, response.json())


def test_reschedule_uses_destination_slot_even_after_cancel_conflict(booked):
    client, booking = booked
    send(client, "取消後天的預約", "cancel")
    move = send(client, "改期到後天 14:00", "move")["operation"]
    assert move["action"] == "reschedule"
    updated = confirm(client, move).json()["receipt"]["booking"]
    assert updated["id"] == booking["id"] and updated["slot"] == "2030-01-03T14:00:00+08:00"


@pytest.mark.parametrize(
    "request_text",
    [
        "取消1月3日的預約",
        "取消下午三點的預約",
        "取消明天10點30分的預約",
        "取消明天上午十點半",
        "取消明天二十點",
        "取消明天十點三十",
        "取消明天晚上十點的預約",
        "取消明天 14：00 的預約",
        "取消 abcd1234",
        "取消 {id} 明天10點半",
    ],
)
def test_cancel_does_not_drop_unrecognized_details(booked, request_text):
    client, booking = booked
    result = send(client, request_text.format(id=booking["id"]), "unsupported")
    assert result["operation"]["action"] == "cancel"
    assert_clarification(client, booking, result)
    assert result["operation"]["payload"]["time"] is None
    assert result["operation"]["payload"]["slot"] is None


def test_longer_relative_date_is_not_a_matching_substring(booked):
    client, _ = booked
    move = send(client, "改期到後天 10:00", "move")["operation"]
    updated = confirm(client, move).json()["receipt"]["booking"]
    assert updated["slot"] == "2030-01-03T10:00:00+08:00"
    result = send(client, "取消大後天的預約", "unsupported")
    assert_clarification(client, updated, result)
    assert result["operation"]["payload"]["date"] is None


@pytest.mark.parametrize("text", ["取消", "取消冷氣", "取消明天上午十點"])
def test_supported_cancel_requests_still_allow_confirmation(booked, text):
    client, booking = booked
    op = send(client, text, "cancel")["operation"]
    assert op["action"] == "cancel" and op["status"] == "waiting_confirmation"
    assert op["payload"]["booking_id"] == booking["id"] and op["confirmation"]


def test_unsupported_weekday_does_not_reuse_pending_cancellation(booked):
    client, booking = booked
    old = send(client, "取消明天 10:00", "cancel")["operation"]
    unsupported = send(client, "下週一的冷氣預約", "unsupported")
    assert unsupported["show_form"] and "operation" not in unsupported
    assert confirm(client, old).status_code == 409
    assert client.get("/api/state").json()["bookings"] == [booking]


@pytest.mark.parametrize("time", ["14:00", "下午兩點"])
def test_repairing_a_short_id_does_not_discard_a_conflicting_time(booked, time):
    client, booking = booked
    result = send(client, f"取消明天 {time} abcd1234", "short-id")
    assert_clarification(client, booking, result)
    result = send(client, f"編號：{booking['id']}", "id")
    assert_clarification(client, booking, result)
    assert result["operation"]["payload"]["time"] == "14:00"
    corrected = send(client, "10:00", "time")["operation"]
    assert corrected["action"] == "cancel" and corrected["status"] == "waiting_confirmation"


@pytest.mark.parametrize(
    "text", ["我是說後天 10:00 的冷氣預約", "我是說你幫我預約的後天 10:00 冷氣"]
)
def test_booking_noun_in_a_correction_does_not_start_a_new_booking(booked, text):
    client, booking = booked
    send(client, "取消明天 14:00", "cancel")
    correction = send(client, text, "clarify")
    assert correction["operation"]["action"] == "cancel"
    assert_clarification(client, booking, correction)
    op = send(client, "明天 10:00 的預約", "correct")["operation"]
    assert op["action"] == "cancel" and op["status"] == "waiting_confirmation"
    assert op["payload"]["booking_id"] == booking["id"]


def test_explicit_create_can_replace_a_cancel_draft(booked):
    client, booking = booked
    send(client, "取消明天 14:00", "cancel")
    op = send(client, "幫我預約洗衣機 後天 14:00", "new")["operation"]
    assert op["action"] == "create" and op["status"] == "waiting_confirmation"
    assert op["payload"]["service"] == "洗衣機維修" and op["payload"]["booking_id"] is None
    assert client.get("/api/state").json()["bookings"] == [booking]
