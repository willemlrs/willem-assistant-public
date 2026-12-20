from datetime import date

from core.dates import correct_date_labels, day_stamp, upcoming_calendar

TODAY = date(2026, 10, 2)


def test_day_stamp_uses_the_real_weekday():
    assert day_stamp(date(2026, 10, 6)) == "Mardi 06/10"
    assert day_stamp(date(2026, 10, 7)) == "Mercredi 07/10"
    assert "Vendredi 02/10/2026 — aujourd'hui" in upcoming_calendar(TODAY)
    assert "Samedi 03/10/2026 — demain" in upcoming_calendar(TODAY)


def test_wrong_weekdays_in_the_briefing_are_rewritten():
    text = """**Dimanche 06/10**
- 18:00–20:00 — School seminar 3: Customer Discovery Continued — Zoom
Jordan (Example Org) : call lundi 07/10 09h.
**Lundi 07/10**
**Mardi 08/10**
**Mercredi 11/10**
**Samedi 14/10**
deadline demain (02/10 23h59)
"""
    fixed = correct_date_labels(text, TODAY)
    assert "**Mardi 06/10**" in fixed
    assert "call mercredi 07/10 09h." in fixed
    assert "**Mercredi 07/10**" in fixed
    assert "**Jeudi 08/10**" in fixed
    assert "**Dimanche 11/10**" in fixed
    assert "**Mercredi 14/10**" in fixed
    assert "deadline aujourd'hui (02/10 23h59)" in fixed
    assert "Dimanche 06/10" not in fixed
    assert "lundi 07/10" not in fixed


def test_correct_labels_are_left_alone():
    text = "Vendredi 02/10, demain (03/10), hier 01/10, vendredi 2 octobre 2026."
    assert correct_date_labels(text, TODAY) == text
