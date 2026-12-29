import shutil
import subprocess
from datetime import date

import pytest

from core.notion_client import PageBlock, PageContent
from workflows.project_coffre import ProjectCoffreError, ensure_coffre, read_project, render

TODAY = date(2026, 10, 20)


def _write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _coffre(tmp_path):
    _write(tmp_path, "01-Projet/Tâches.md", """\
# Tâches

- [ ] Relancer [[Casey Martin]] #alex 📅 2026-10-19
- [x] Répondre à [[Riley Chen]] #alex ✅ 2026-10-18
- [ ] 25 mails par jour #alex 📅 2026-10-24
- [ ] Préparer l'export des lots #alex
- [ ] Mail à [[Morgan Blake]] #sam 📅 2026-10-19
- [ ] Intros de Jordan #sam #alex 📅 2026-10-20
- [ ] Bien plus tard #alex 📅 2026-12-01
""")
    _write(tmp_path, "99-Templates/Project - Contact.md", "- [ ] ne pas prendre #alex 📅 2026-10-19\n")
    _write(tmp_path, "04-Reunions/2026-10-20 Prépa call Jordan.md", """\
---
type: réunion
date: 2026-10-20
avec: Jordan Hale
statut: préparation
---
Call booked for 2026-10-20, pushed to Tuesday 2026-10-27.
> pitch à ne pas recopier en entier
""")
    _write(tmp_path, "04-Reunions/2026-10-16 Taylor.md", """\
---
date: 2026-10-16
avec: Taylor
---
Trop ancien pour la fenêtre.
""")
    _write(tmp_path, "05-Decisions/2026-10-19 Tous à fond.md", """\
---
date: 2026-10-19
---
**Décision** : les quatre fondateurs se mettent à fond sur Project jusqu'au 2026-10-30.
""")
    _write(tmp_path, "02-Contacts/Riley Chen.md", """\
---
statut: en discussion
prochaine_action: relancer le 2026-10-25
---
## Pourquoi
Une offre de vidéos.
""")
    _write(tmp_path, "02-Contacts/Loin.md", """\
---
statut: à contacter
prochaine_action: rappeler le 2026-12-01
---
""")
    _write(tmp_path, "00-Inbox/note-rapide.md", "Une idée brute qui n'a pas encore de dossier dans le coffre.\n")
    _write(tmp_path, "00-Inbox/vide.md", "court\n")
    return tmp_path


def test_render_keeps_willems_open_tasks_and_drops_the_rest(tmp_path):
    text = render(_coffre(tmp_path), TODAY)

    assert "en retard 19/10 — Relancer Casey Martin" in text
    assert "20/10 — Intros de Jordan" in text
    assert "24/10 — 25 mails par jour" in text
    assert "sans date — Préparer l'export des lots" in text
    assert "Répondre à Taylor" not in text
    assert "ne pas prendre" not in text
    assert "Mail à Morgan Blake" not in text
    assert "Bien plus tard" not in text
    assert "Alex 5 (1 en retard)" in text
    assert "Sam 2 (1 en retard)" in text


def test_render_includes_nearby_notes_only(tmp_path):
    text = render(_coffre(tmp_path), TODAY)

    assert "Prépa call Jordan" in text
    assert "pushed to Tuesday 2026-10-27" in text
    assert "pitch à ne pas recopier" not in text
    assert "Trop ancien" not in text
    assert "19/10 — les quatre fondateurs se mettent à fond" in text
    assert "Riley Chen (en discussion)" in text
    assert "25/10" in text
    assert "Loin" not in text
    assert "note-rapide" in text
    assert "vide" not in text.split("Inbox")[-1]


def test_notion_page_is_used_when_the_coffre_is_missing():
    class FakeNotion:
        def search_by_title(self, title):
            assert title == "Project"
            return [{"id": "project", "parent": {"type": "workspace"}}]

        def read_page(self, page_id):
            assert page_id == "project"
            return PageContent("project", "Project", None, [PageBlock("b", "paragraph", "Call Jordan déplacé au 27/10.")])

    text = read_project(TODAY, FakeNotion(), root=__import__("pathlib").Path("/chemin/qui/nexiste/pas"))

    assert text.startswith("Source : page Notion « Project »")
    assert "déplacé au 27/10" in text


def test_missing_coffre_and_notion_raise():
    try:
        read_project(TODAY, None, root=__import__("pathlib").Path("/chemin/qui/nexiste/pas"))
    except ProjectCoffreError as exc:
        assert "introuvable" in str(exc)
    else:
        raise AssertionError("une erreur était attendue")


def _git(cwd, *args):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "HOME": str(cwd), "PATH": "/usr/bin:/bin:/opt/homebrew/bin", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(shutil.which("git") is None, reason="git absent")
def test_shallow_copy_is_realigned_on_origin_main_even_when_it_diverged(tmp_path, monkeypatch):
    monkeypatch.delenv("PROJECT_COFFRE_DIR", raising=False)
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _write(origin, "01-Projet/Tâches.md", "v1\n")
    _write(origin, ".notion-sync/state/meta.json", '{"v": 1}\n')
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "v1")
    copy = tmp_path / "copie"
    _git(tmp_path, "clone", "-q", "--depth", "1", origin.as_uri(), str(copy))

    # L'origine avance (historique continu) pendant que la copie diverge : commit local et .notion-sync/ modifié.
    for n in (2, 3):
        _write(origin, "01-Projet/Tâches.md", f"v{n}\n")
        _write(origin, ".notion-sync/state/meta.json", f'{{"v": {n}}}\n')
        _git(origin, "commit", "-q", "-am", f"v{n}")
    _write(copy, "01-Projet/Tâches.md", "local\n")
    _git(copy, "commit", "-q", "-am", "local")
    _write(copy, ".notion-sync/state/meta.json", '{"v": "local"}\n')

    path, note = ensure_coffre(copy)

    assert (path, note) == (copy, "")
    assert _git(copy, "rev-parse", "HEAD") == _git(origin, "rev-parse", "HEAD")
    assert (copy / "01-Projet/Tâches.md").read_text(encoding="utf-8") == "v3\n"
    assert (copy / ".notion-sync/state/meta.json").read_text(encoding="utf-8") == '{"v": 3}\n'
    assert _git(copy, "status", "--porcelain") == ""
    assert (copy / ".git/shallow").exists()  # la copie reste superficielle
