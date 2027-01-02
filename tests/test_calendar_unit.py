"""日历子功能，测试 UTC 边界、文本转义、中文折行和提醒规则。"""

import pytest

from encore.calendar_feed import calendar, escape, fold, utc_stamp


@pytest.mark.parametrize(
    "stamp,expected",
    [(0, "19700101T000000Z"), (86399, "19700101T235959Z"), (86400, "19700102T000000Z")],
)
def test_utc(stamp, expected):
    assert utc_stamp(stamp) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("a,b", "a\\,b"),
        ("a;b", "a\\;b"),
        ("a\r\nb", "a\\nb"),
        ("a\rb", "a\\nb"),
        ("a\\b", "a\\\\b"),
    ],
)
def test_escape(text, expected):
    assert escape(text) == expected


@pytest.mark.parametrize(
    "text,count",
    [
        ("a" * 75, 1),
        ("a" * 76, 2),
        ("安" * 25, 1),
        ("安" * 26, 2),
        ("a" * 74 + "安", 2),
    ],
)
def test_bytes(text, count):
    lines = list(fold(text))
    assert len(lines) == count
    assert all(len(line.encode()) <= 75 for line in lines)
    assert "".join(line.lstrip(" ") for line in lines) == text
    assert all(line.startswith(" ") for line in lines[1:])


@pytest.mark.parametrize(
    "state,minutes,alarm",
    [("open", None, False), ("open", 0, True), ("paid", 5, False)],
)
def test_alarm(state, minutes, alarm):
    row = {
        "state": state,
        "minutes": minutes,
        "sale": 1,
        "start": 90,
        "finish": 120,
        "id": 1,
        "owner": 1,
        "title": "音乐会",
        "venue": "A",
        "city": "南京",
    }
    result = calendar([row], 0)
    assert ("BEGIN:VALARM" in result) == alarm
    assert result.endswith("END:VCALENDAR\r\n")
