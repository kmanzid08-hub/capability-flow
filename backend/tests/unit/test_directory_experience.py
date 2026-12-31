from datetime import date

from app.services.directory_experience import consultancy_role, recorded_period, union_days


def test_deduplicate_and_merge() -> None:
    a = (date(2020, 1, 1), date(2022, 1, 1))
    b = (date(2021, 1, 1), date(2023, 1, 1))
    c = (date(2024, 1, 1), date(2025, 1, 1))
    assert union_days([b, a, a, c]) == 1096 + 366
    assert union_days([]) == 0


def test_conservative_dates() -> None:
    today = date(2025, 1, 1)
    assert recorded_period("2020", "2023", False, today) == (
        date(2020, 12, 31), date(2023, 1, 1),
    )
    assert recorded_period("2020", None, False, today) is None
    assert recorded_period("2020-01-01", None, True, today) == (date(2020, 1, 1), today)
    assert recorded_period("2026", None, True, today) is None
    assert recorded_period("bad", "2023", False, today) is None


def test_explicit_consultancy() -> None:
    assert consultancy_role("Senior Consultant")
    assert consultancy_role("Team leader", "Consulting")
    assert not consultancy_role("Lecturer")
    assert not consultancy_role("Research Lead")
    assert not consultancy_role("Non-consultant")
