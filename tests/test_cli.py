from datetime import datetime

import pytest

from data_dog.scraper.watch import last_full_slot


def test_last_full_slot_is_the_latest_zurich_wall_clock_match():
    # 03:00 Zurich is 01:00 UTC in summer (CEST) and 02:00 UTC in winter (CET)
    assert last_full_slot("03:00", datetime(2026, 9, 29, 13, 0)) == datetime(2026, 9, 29, 1, 0)
    assert last_full_slot("03:00", datetime(2026, 9, 29, 0, 59)) == datetime(2026, 9, 28, 1, 0)
    assert last_full_slot("03:00", datetime(2026, 12, 1, 12, 0)) == datetime(2026, 12, 1, 2, 0)
    # the switch to winter time happens at 03:00 on 2026-10-25, so that slot is already CET
    assert last_full_slot("03:00", datetime(2026, 10, 26, 1, 30)) == datetime(2026, 10, 25, 2, 0)


@pytest.mark.parametrize("bad", ["3", "25:00", "ab:cd"])
def test_last_full_slot_rejects_bad_times(bad):
    with pytest.raises(ValueError):
        last_full_slot(bad, datetime(2026, 9, 29))
