from datetime import datetime, timedelta, timezone

import pytest

from event_conversation import EventDraft


@pytest.mark.parametrize(
    "start, end, expected_start, expected_end",
    [
        ("2026-12-11T18:50:15+00:00", "2026-12-11T21:05:45+01:00",
         "2026-12-11T18:50:15+00:00", "2026-12-11T20:05:45+00:00"),
        ("2026-12-12T00:15:00+05:30", "2026-12-12T01:15:00+05:30",
         "2026-12-11T18:45:00+00:00", "2026-12-11T19:45:00+00:00"),
        ("2026-07-08T10:00:00", "2026-07-08T11:00:00",
         "2026-07-08T08:00:00+00:00", "2026-07-08T09:00:00+00:00"),
        ("11/12/2026 18:50", "11/12/2026 20:05",
         "2026-12-11T17:50:00+00:00", "2026-12-11T19:05:00+00:00"),
        ("2026-12-11T18:50:15Z", "2026-12-11T19:51:01Z",
         "2026-12-11T18:50:15+00:00", "2026-12-11T19:51:01+00:00"),
    ],
    ids=["iso-jour-mois-ambigus", "decalage-avec-changement-de-jour",
         "iso-naif-paris-ete", "francais-paris-hiver", "utc-z"],
)
def test_event_draft_calendar_and_offsets(start, end, expected_start, expected_end):
    draft = EventDraft.from_json({"start_time": start, "end_time": end, "max_slots": 10})
    assert draft.start_time == datetime.fromisoformat(expected_start)
    assert draft.end_time == datetime.fromisoformat(expected_end)
    assert draft.start_time.utcoffset() == draft.end_time.utcoffset() == timedelta(0)
    assert draft.max_slots == 8


def test_event_draft_keeps_french_text_parser(monkeypatch):
    def parse(text, *, languages, settings):
        assert text == "le 11 décembre à 18 h 50"
        assert languages == ["fr"]
        assert settings["TIMEZONE"] == "Europe/Paris"
        return datetime(2026, 12, 11, 18, 50)

    monkeypatch.setattr("event_conversation.dateparser.parse", parse)
    draft = EventDraft.from_json({"start_time": "le 11 décembre à 18 h 50"})
    assert draft.start_time == datetime(2026, 12, 11, 17, 50, tzinfo=timezone.utc)
    assert draft.end_time - draft.start_time == timedelta(hours=1)
