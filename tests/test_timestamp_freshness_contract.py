from datetime import datetime, timedelta, timezone

import pytest

from tools.timestamp_freshness import age_seconds, parse_utc_timestamp


NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("value,expected", [
    ("2026-12-16T11:59:00+00:00", 60.0),
    ("2026-12-16T13:00:00+01:00", 0.0),
    (int(NOW.timestamp()), 0.0),
    (int(NOW.timestamp() * 1000), 0.0),
])
def test_aware_utc_offsets_and_epoch_units(value, expected):
    assert age_seconds(value, now=NOW) == pytest.approx(expected)


def test_fresh_transaction_is_within_300_seconds():
    assert age_seconds(NOW - timedelta(seconds=299), now=NOW) == pytest.approx(299)


def test_old_transaction_is_not_fresh():
    assert age_seconds(NOW - timedelta(seconds=301), now=NOW) == pytest.approx(301)


@pytest.mark.parametrize("value", [None, "", "not-a-timestamp", float("nan"), float("inf"), True])
def test_missing_invalid_and_nonfinite_timestamps_are_rejected(value):
    assert parse_utc_timestamp(value) is None
    assert age_seconds(value, now=NOW) is None


def test_naive_timestamp_is_rejected_not_assumed_utc():
    assert parse_utc_timestamp("2026-12-16T12:00:00") is None


def test_utc_offset_is_normalized_to_utc():
    parsed = parse_utc_timestamp("2026-12-16T13:00:00+01:00")
    assert parsed == NOW
    assert parsed.utcoffset() == timedelta(0)


def test_future_timestamp_and_negative_age_are_rejected():
    future = NOW + timedelta(seconds=1)
    assert parse_utc_timestamp(future, now=NOW) is None
    assert age_seconds(future, now=NOW) is None


def test_epoch_milliseconds_are_not_misread_as_seconds():
    parsed = parse_utc_timestamp(int(NOW.timestamp() * 1000))
    assert parsed == NOW


@pytest.mark.parametrize("value", [123456789, 123456789000, 99999999999999])
def test_ambiguous_or_out_of_range_epoch_values_are_rejected(value):
    assert parse_utc_timestamp(value) is None



def test_future_epoch_seconds_and_milliseconds_are_rejected():
    future = NOW + timedelta(seconds=60)
    assert parse_utc_timestamp(int(future.timestamp()), now=NOW) is None
    assert parse_utc_timestamp(int(future.timestamp() * 1000), now=NOW) is None



def test_future_deadline_can_be_parsed_without_becoming_fresh_data():
    deadline = NOW + timedelta(minutes=5)
    assert parse_utc_timestamp(deadline, now=NOW, reject_future=False) == deadline
    assert age_seconds(deadline, now=NOW) is None
