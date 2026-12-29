"""Explicitly a small, deterministic demo parser, not an LLM capability result."""

import re
from datetime import datetime, timedelta

from agent.service import TAIPEI

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CLOCK = re.compile(r"(?<!\d)(\d{1,2}):([0-5]\d)(?!\d)")
_SPOKEN_HOUR = re.compile(r"(上午|下午)?\s*(十|兩|二|四|\d{1,2})點")
_REFERENCE = re.compile(r"(?<![0-9a-f])[0-9a-f]{10,32}(?![0-9a-f])", re.IGNORECASE)


def _cancel_remainder(text):
    # Detect incomplete matches, e.g. the extra minutes after a recognized "10點".
    rest = text.lower().replace("編號", " ")
    for pattern in (_REFERENCE, _ISO_DATE, _CLOCK, _SPOKEN_HOUR):
        rest = pattern.sub(" ", rest)
    return rest


def _details(text, now):
    """Collect all supported references in the demo's usual order of preference."""
    services = [s for s in ("冷氣維修", "洗衣機維修") if s[:-2] in text]
    today = datetime.fromtimestamp(now, TAIPEI).date()
    dates = _ISO_DATE.findall(text)
    for label, offset in (("後天", 2), ("明天", 1), ("今天", 0)):
        if label in text:
            dates.append((today + timedelta(days=offset)).isoformat())
    times = [f"{int(hour):02d}:{minute}" for hour, minute in _CLOCK.findall(text)]
    digits = {"十": 10, "兩": 2, "二": 2, "四": 4}
    for period, value in _SPOKEN_HOUR.findall(text):
        hour = int(value) if value.isdigit() else digits[value]
        if period == "下午" and hour < 12:
            hour += 12
        times.append(f"{hour:02d}:00")
    return {"service": services, "date": dates, "time": times}


def parse(text, previous, bookings, now):
    text = text.strip()
    if any(word in text for word in ("先不要", "算了", "不用了", "取消這次操作", "放棄")):
        return {"kind": "abandon"}
    if any(word in text for word in ("查詢", "查看", "有哪些", "目前預約")):
        return {"kind": "query"}
    if re.search(r"下[週周]|[週周]末|星期|禮拜|下個月", text):
        return {
            "kind": "help",
            "text": "免費示範尚不支援這種日期說法。請用今天、明天、後天或 YYYY-MM-DD，或用表單選時間。目前尚未修改預約。",
        }
    active = [b for b in bookings if b["status"] == "active"]
    pending = previous and previous["status"] in ("draft", "waiting_confirmation", "executing")
    payload = dict(previous["payload"]) if pending else {}
    if "取消" in text:
        payload = {"action": "cancel"}
    elif any(word in text for word in ("改期", "改成", "改到")):
        if not pending or payload.get("action") not in ("create", "reschedule"):
            payload = {"action": "reschedule"}
    elif "預約" in text and (
        payload.get("action") != "cancel"
        or re.match(
            r"(?:請)?(?:幫我|我要|我想要?|新增|建立|重新|再)\s*預約(?!的)|預約\s*(?:冷氣|洗衣機)",
            text,
        )
    ):
        if payload.get("action") not in (None, "create"):
            payload = {"action": "create"}
        else:
            payload.setdefault("action", "create")
    if not payload:
        return {"kind": "help"}
    cancelling = payload["action"] == "cancel"
    details = _details(text, now)
    # Require an explicit booking selection, but retain any independently supplied
    # constraints: correcting an invalid ID must not silently discard a valid time.
    ambiguous = False
    if cancelling:
        rest = _cancel_remainder(text)
        uncertain_hour = re.search(
            r"[零〇一二兩三四五六七八九十百點時分刻半早晚夜晨]|中午|下午", rest
        )
        uncertain_date_or_id = re.search(r"[\da-z年月日號週周]|大後天|前天|昨天", rest)
        ambiguous = bool(uncertain_hour or uncertain_date_or_id)
        # A partial match such as 十點 in 十點半 is not the requested time.
        # A bad ID alone does not invalidate a correctly parsed spoken hour.
        if uncertain_hour and _SPOKEN_HOUR.search(text):
            details["time"] = [f"{int(h):02d}:{m}" for h, m in _CLOCK.findall(text)]
            payload["time"] = payload["slot"] = None
        if "大後天" in text:
            details["date"] = _ISO_DATE.findall(text)
            payload["date"] = payload["slot"] = None
    for field, values in details.items():
        if cancelling and len(set(values)) > 1:
            ambiguous = True
            payload[field] = None
            if field in ("date", "time"):
                payload["slot"] = None
        elif values:
            payload[field] = values[0]
    if payload["action"] != "create":
        # Booking cards show only the start of an id, so accept a prefix; skip mobile numbers.
        ids = [i for i in _REFERENCE.findall(text.lower()) if not re.fullmatch(r"09\d{8}", i)]
        mentioned = [
            b for b in active if b["id"] in text or any(b["id"].startswith(i) for i in ids)
        ]
        services = details["service"]
        missing_id = "編號" in text and not ids
        if cancelling and (ambiguous or missing_id or len(set(ids)) > 1):
            payload["booking_id"] = None
        elif len(mentioned) == 1:
            payload["booking_id"] = mentioned[0]["id"]
        elif (
            cancelling
            and pending
            and previous["payload"].get("action") == "cancel"
            and not previous["payload"].get("booking_id")
        ):
            # Once asked to select a booking, a service or time alone cannot replace its ID.
            payload["booking_id"] = None
        else:
            # Never swap in another booking when the user named one that does not match.
            candidates = [
                b["id"] for b in active if not ids and services in ([], [b.get("service")])
            ]
            if (ids or services) and payload.get("booking_id") not in candidates:
                payload.pop("booking_id", None)
            if len(active) == 1 and candidates:
                payload.setdefault("booking_id", candidates[0])
    day = payload.get("date")
    hour = minute = None
    if payload.get("time"):
        hour, minute = map(int, payload["time"].split(":"))
    old_slot = payload.get("slot")
    if day and hour is None and old_slot:
        hour, minute = datetime.fromisoformat(old_slot).hour, 0
    if hour is not None and not day and old_slot:
        day = old_slot[:10]
    if day and hour is not None:
        payload["slot"] = f"{day}T{hour:02d}:{minute:02d}:00+08:00"
    return {"kind": "proposal", "proposal": payload}


def describe(op):
    if op["status"] == "waiting_confirmation":
        return "已整理好操作內容。請查看確認單；確認後才會修改預約。"
    if op["action"] == "cancel":
        if op["payload"].get("booking_id"):
            return "取消條件與原預約不符。請核對日期、時段和維修項目，再補上正確內容。目前尚未修改預約。"
        return "請核對預約編號、日期和時段，再輸入一筆預約編號，或使用預約卡上的「取消預約」。目前尚未修改預約。"
    missing = []
    payload = op["payload"]
    if op["action"] != "create" and not payload.get("booking_id"):
        missing.append("要操作的預約（可使用預約卡上的按鈕）")
    if op["action"] == "create" and not payload.get("service"):
        missing.append("維修項目：冷氣或洗衣機")
    if op["action"] != "cancel" and not payload.get("slot"):
        missing.append("日期與時段，例如：明天 14:00")
    return "請補上" + "、".join(missing) + "。目前尚未修改預約。"
