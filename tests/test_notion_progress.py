from workflows.notion_progress import _changes


def _page(item_id: str, title: str, parent_id: str) -> dict:
    return {
        "id": item_id,
        "object": "page",
        "title": title,
        "parent_id": parent_id,
        "edited": "2026-10-05T00:00:00.000Z",
    }


def _base(item_id: str, title: str) -> dict:
    return {"id": item_id, "object": "data_source", "title": title, "parent_id": ""}


def test_new_pages_in_noisy_databases_are_omitted():
    bases = [
        _base("execs", "Prospect List"),
        _base("cal", "Calendrier"),
        _base("snaps", "Snapshots quotidiens — Site Analytics"),
        _base("runs", "Scraper Runs"),
        _base("deck", "Deck"),
    ]
    previous = bases
    current = [
        *bases,
        _page("p1", "Pat Lee", "execs"),
        _page("p2", "Payer quelque chose", "cal"),
        _page("p3", "2026-10-04", "snaps"),
        _page("p4", "Prospect List 2026-10-04 — 20 new prospects", "runs"),
        _page("p5", "Product Launch 2027", "deck"),
    ]

    lines = _changes(previous, current)

    assert lines == ["- Nouvelle page : **Product Launch 2027** — sous **Deck**"]


def test_edits_in_noisy_databases_are_omitted():
    bases = [
        _base("execs", "Prospect List"),
        _base("cal", "Calendrier"),
        _base("meetings", "Summary Meetings"),
        _base("deck", "Deck"),
    ]
    meetings_root = {**_page("meetings-root", "Summary Meetings", ""), "object": "page"}
    previous = [
        *bases,
        _page("p1", "Pat Lee", "execs"),
        _page("p2", "Relance Riley", "cal"),
        _page("p3", "Call Jon", "meetings"),
        _page("p4", "Deck BAN", "deck"),
        meetings_root,
    ]
    current = [{**item, "edited": "2026-10-06T00:00:00.000Z"} if item["id"] != "deck" else item for item in previous]

    lines = _changes(previous, current)

    assert lines == ["- Page : contenu modifié — sous **Deck**"]


def test_secondary_reverse_leads_edits_are_omitted_and_new_pages_kept():
    base = _base("leads", "Archive Leads")
    old = _page("p1", "Team A at Team B", "leads")
    renamed = {**old, "title": "Team B at Team A", "edited": "2026-10-08T00:00:00.000Z"}
    touched = {**_page("p2", "Team C", "leads"), "edited": "2026-10-08T00:00:00.000Z"}

    lines = _changes(
        [base, old, _page("p2", "Team C", "leads")],
        [base, renamed, touched, _page("p3", "Team D vs Team E", "leads")],
    )

    assert lines == ["- Nouvelle page : **Team D vs Team E** — sous **Archive Leads**"]


def test_new_summary_meeting_is_kept():
    base = _base("meetings", "Summary Meetings")
    lines = _changes([base], [base, _page("jon", "Jordan Hale", "meetings")])
    assert lines == ["- Nouvelle page : **Jordan Hale** — sous **Summary Meetings**"]


def test_removal_in_a_noisy_database_is_still_shown():
    base = _base("cal", "Calendrier")
    gone = _page("task", "Relancer Quinn Hall", "cal")

    lines = _changes([base, gone], [base])

    assert lines == ["- Page retirée : **Relancer Quinn Hall**"]
