"""Faux client Notion en mémoire pour les tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional


def rich(text: str) -> List[Dict[str, Any]]:
    return [{"plain_text": text}]


def calendar_page(
    page_id: str,
    title: str,
    start: Optional[str],
    *,
    status: str = "À faire",
    entry_type: str = "Rappel",
    linked_to: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "object": "page",
        "id": page_id,
        "url": f"https://notion.example/{page_id}",
        "last_edited_time": "2026-09-25T10:00:00.000Z",
        "properties": {
            "Titre": {"type": "title", "title": rich(title)},
            "Date": {"type": "date", "date": {"start": start, "end": None} if start else None},
            "Type": {"type": "select", "select": {"name": entry_type}},
            "Statut": {"type": "select", "select": {"name": status}},
            "Lié à": {"type": "rich_text", "rich_text": rich(linked_to) if linked_to else []},
            "Notes": {"type": "rich_text", "rich_text": []},
        },
    }


def titled_page(page_id: str, title: str) -> Dict[str, Any]:
    return {
        "object": "page",
        "id": page_id,
        "url": f"https://notion.example/{page_id}",
        "properties": {"title": {"type": "title", "title": rich(title)}},
    }


def objective_page(page_id: str, title: str, status: str, edited: str = "2026-09-24T10:00:00.000Z") -> Dict[str, Any]:
    return {
        "object": "page",
        "id": page_id,
        "url": f"https://notion.example/{page_id}",
        "last_edited_time": edited,
        "properties": {
            "Objectif": {"type": "title", "title": rich(title)},
            "Statut": {"type": "select", "select": {"name": status}},
            "Échéance": {"type": "date", "date": None},
            "Résultat": {"type": "rich_text", "rich_text": []},
        },
    }


def child_page(page_id: str, title: str) -> Dict[str, Any]:
    return {"id": page_id, "type": "child_page", "has_children": False, "child_page": {"title": title}}


SCHEMA = {
    name: {"type": kind}
    for name, kind in {
        "Titre": "title", "Date": "date", "Type": "select",
        "Statut": "select", "Lié à": "rich_text", "Notes": "rich_text",
    }.items()
}


class FakeNotion:
    """Imite la surface de `notion_client.Client` utilisée par le module."""

    def __init__(self, entries: List[Dict[str, Any]], pages: Dict[str, Dict[str, Any]],
                 blocks: Dict[str, List[Dict[str, Any]]]) -> None:
        self.entries = entries
        self.page_store = pages
        self.block_store = blocks
        self.writes: List[tuple[str, Dict[str, Any]]] = []
        self.objectives: List[Dict[str, Any]] = []
        self.counter = 0
        self.pages = SimpleNamespace(retrieve=self._retrieve_page, create=self._create, update=self._update)
        self.blocks = SimpleNamespace(
            children=SimpleNamespace(list=self._list_blocks, append=self._append), delete=self._delete_block
        )
        self.databases = SimpleNamespace(retrieve=lambda database_id: {"data_sources": [{"id": "ds-cal", "name": "Cal"}]})
        self.data_sources = SimpleNamespace(retrieve=lambda data_source_id: {"properties": SCHEMA}, query=self._query)
        self.search = self._search

    @staticmethod
    def _paged(results: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {"results": results, "has_more": False, "next_cursor": None}

    def _search(self, query: str = "", filter: Optional[Dict[str, Any]] = None, **_: Any) -> Dict[str, Any]:
        if filter["value"] == "data_source":
            found = [
                {"object": "data_source", "id": "ds-cal", "title": rich("Calendrier")},
                {"object": "data_source", "id": "ds-obj", "title": rich("Objectifs de la semaine")},
            ]
        else:
            found = list(self.page_store.values())
        return self._paged(found)

    def _retrieve_page(self, page_id: str) -> Dict[str, Any]:
        if page_id in self.page_store:
            return self.page_store[page_id]
        return next(e for e in self.entries if e["id"] == page_id)

    def _list_blocks(self, block_id: str, **_: Any) -> Dict[str, Any]:
        return self._paged(self.block_store.get(block_id, []))

    def _query(self, data_source_id: str, **kwargs: Any) -> Dict[str, Any]:
        if data_source_id == "ds-obj":
            return self._paged(self.objectives)
        wanted_title = _find_title_filter(kwargs.get("filter", {}))
        rows = [e for e in self.entries if wanted_title is None or
                e["properties"]["Titre"]["title"][0]["plain_text"] == wanted_title]
        return self._paged(rows)

    def _create(self, **kwargs: Any) -> Dict[str, Any]:
        self.writes.append(("create", kwargs))
        if kwargs.get("parent", {}).get("type") == "page_id":
            title = kwargs["properties"]["title"]["title"][0]["text"]["content"]
            self.page_store.setdefault("new-page", titled_page("new-page", title))
            self.block_store["new-page"] = [
                {**b, "id": f"new-page-{i}", "has_children": False} for i, b in enumerate(kwargs.get("children", []))
            ]
            # La nouvelle page apparaît parmi les enfants de son parent, comme dans Notion.
            self.block_store.setdefault(kwargs["parent"]["page_id"], []).append(
                {"id": "new-page", "type": "child_page", "has_children": True, "child_page": {"title": title}}
            )
        return {**calendar_page("new-page", "créée", None), "url": "https://notion.example/new-page"}

    def _update(self, **kwargs: Any) -> Dict[str, Any]:
        self.writes.append(("update", kwargs))
        if kwargs.get("in_trash"):
            return {"id": kwargs["page_id"]}
        return self._retrieve_page(kwargs["page_id"])

    def _append(self, **kwargs: Any) -> Dict[str, Any]:
        self.writes.append(("append", kwargs))
        children = self.block_store.setdefault(kwargs["block_id"], [])
        added = []
        for block in kwargs.get("children", []):
            self.counter += 1
            added.append({**block, "id": f"new-{self.counter}", "has_children": False})
        after = kwargs.get("after")
        position = kwargs.get("position") or {}
        if position.get("type") == "after_block":
            after = position["after_block"]["id"]
        index = next((i + 1 for i, b in enumerate(children) if b["id"] == after), len(children))
        if position.get("type") == "start":
            index = 0
        children[index:index] = added
        return {"results": added}

    def _delete_block(self, block_id: str) -> Dict[str, Any]:
        self.writes.append(("delete", {"block_id": block_id}))
        for children in self.block_store.values():
            children[:] = [b for b in children if b["id"] != block_id]
        return {"id": block_id, "in_trash": True}


def _find_title_filter(node: Any) -> Optional[str]:
    if isinstance(node, dict):
        if "title" in node and isinstance(node["title"], dict):
            return node["title"].get("equals")
        for value in node.values():
            found = _find_title_filter(value)
            if found:
                return found
    if isinstance(node, list):
        for item in node:
            found = _find_title_filter(item)
            if found:
                return found
    return None


def default_fake() -> FakeNotion:
    return FakeNotion(
        entries=[
            calendar_page("p1", "Call Example Co", "2026-09-25T09:00:00.000+02:00", entry_type="RDV"),
            calendar_page("p2", "Préparer deck", "2026-09-25"),
            calendar_page("p3", "Veille tardive", "2026-09-24T23:30:00.000+02:00"),
            calendar_page("p4", "Relance Alex Doe", "2026-09-23T10:00:00.000+02:00",
                          entry_type="Email à envoyer", linked_to="Alex Doe / Example Co"),
        ],
        pages={
            "rules": {**titled_page("rules", "Règles de l\u2019assistant"), "parent": {"type": "page_id", "page_id": "root"}},
            "inbox": titled_page("inbox", "Inbox"),
            "briefings": titled_page("briefings", "Briefings"),
            "other": titled_page("other", "Inbox archive"),
        },
        blocks={
            "rules": [
                {"id": "r1", "type": "heading_2", "has_children": False, "heading_2": {"rich_text": rich("Ton")}},
                {"id": "r2", "type": "bulleted_list_item", "has_children": True,
                 "bulleted_list_item": {"rich_text": rich("Vouvoyer Example Co")}},
            ],
            "r2": [{"id": "r3", "type": "to_do", "has_children": False,
                    "to_do": {"rich_text": rich("Jamais d'envoi"), "checked": True}}],
            "inbox": [{"id": "i1", "type": "paragraph", "has_children": False,
                       "paragraph": {"rich_text": rich("Idée : podcast projet")}}],
        },
    )
