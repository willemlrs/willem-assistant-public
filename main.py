"""Point d'entrée CLI de willem-assistant.

    python main.py --check                 # vérifie tous les accès, compte par compte
    python main.py --auth travail          # connecte un compte déclaré dans config/accounts.toml
    python main.py --auth google           # connecte tous les comptes Google, l'un après l'autre
    python main.py --auth all              # connecte tous les comptes, l'un après l'autre
    python main.py --morning --dry-run     # briefing sans écrire dans Notion
    python main.py --morning               # briefing complet
    python main.py --evening --dry-run     # triage du soir sans brouillon ni écriture Notion
    python main.py --evening               # triage du soir complet
    python main.py --test-alert            # alerte de test dans la base Notion « Alertes »
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from core import alerts, providers, settings, state
from core.accounts import PROVIDERS, Account, find_account, load_accounts
from core.ai_engine import AIEngine
from core.notion_client import NotionConfig, WillemNotionClient

logger = logging.getLogger("willem.main")

LAUNCHD_LABELS = {
    "morning": "com.willem.assistant.morning",
    "evening": "com.willem.assistant.evening",
}
# Plages des lancements automatiques (heures incluses). Les créneaux launchd sont
# 6h/8h/10h/12h le matin et 19h/21h/23h le soir ; un réveil tardif rattrape le
# créneau manqué, mais jamais hors de la plage.
WINDOWS = {"morning": (0, 12), "evening": (19, 23)}


def scheduled_should_run(now: datetime, routine: str = "morning") -> Optional[str]:
    """Raison de ne pas lancer la routine planifiée, ou None s'il faut la lancer."""
    first, last = WINDOWS[routine]
    if state.is_done(routine, now.date()):
        return "routine du jour déjà réussie"
    if now.hour > last:
        return f"après {last}h59, plus de tentative automatique aujourd'hui"
    if now.hour < first:
        return f"avant {first}h, hors de la plage automatique"
    return None


def _first_line(exc: BaseException) -> str:
    text = str(exc)
    return text.splitlines()[0] if text else type(exc).__name__


def _check_step(label: str, fn: Callable[[], str]) -> bool:
    try:
        print(f"  OK    {label} — {fn()}")
        return True
    except Exception as exc:
        print(f"  ÉCHEC {label} — {_first_line(exc)}")
        return False


def _check_account(account: Account) -> List[bool]:
    tz = settings.timezone()
    now = datetime.now(tz)
    day_start = datetime.combine(now.date(), time.min, tzinfo=tz)
    name = f"[{account.label}] {account.email}"
    results = []
    if account.mail:
        results.append(_check_step(
            f"{name} : e-mails",
            lambda: f"{len(providers.mail_provider(account).list_messages(now - timedelta(hours=24), unread_only=True))} non lu(s) sur 24 h",
        ))
    if account.calendar:
        results.append(_check_step(
            f"{name} : agenda",
            lambda: f"{len(providers.calendar_provider(account).get_events(day_start, day_start + timedelta(days=1)))} événement(s) aujourd'hui",
        ))
    return results


def run_check() -> int:
    print("Vérification des accès willem-assistant\n")
    results = [_check_step(".env", lambda: "présent" if (settings.PROJECT_ROOT / ".env").exists() else _raise("absent : copier .env.example en .env"))]

    try:
        notion: Optional[WillemNotionClient] = WillemNotionClient(NotionConfig.from_env(dry_run=True))
    except Exception as exc:
        print(f"  ÉCHEC Notion — {_first_line(exc)}")
        notion = None
        results.append(False)
    if notion is not None:
        n = notion
        results += [
            _check_step("Notion : Règles de l'assistant", lambda: f"{len(n.read_rules().blocks)} blocs"),
            _check_step("Notion : Inbox", lambda: f"{len(n.read_inbox().items)} élément(s)"),
            _check_step("Notion : Calendrier", lambda: f"{len(n.get_entries_for_day())} entrée(s) aujourd'hui"),
            _check_step("Notion : page Briefings", lambda: n.briefing_parent_page_id),
        ]

    try:
        accounts = load_accounts()
        print(f"  OK    Comptes — {len(accounts)} déclaré(s) : {', '.join(a.label for a in accounts)}")
    except Exception as exc:
        print(f"  ÉCHEC Comptes — {_first_line(exc)}")
        accounts = []
        results.append(False)
    for account in accounts:
        results += _check_account(account)

    results += [
        _check_step("Anthropic", lambda: AIEngine.from_env().check()),
        _check_step("Tâche launchd du matin", lambda: _launchd_status("morning")),
        _check_step("Tâche launchd du soir", lambda: _launchd_status("evening")),
    ]
    ok = all(results)
    print(f"\n{'Tout est prêt.' if ok else 'Certains accès manquent (voir ci-dessus).'}")
    return 0 if ok else 1


def run_auth(target: str) -> int:
    accounts = load_accounts()
    if target == "all":
        selected = accounts
    elif target in PROVIDERS:
        selected = [a for a in accounts if a.provider == target]
    else:
        selected = [find_account(target, accounts)]
    failures = 0
    for account in selected:
        print(f"\n=== [{account.label}] {account.email} ({account.provider}) ===")
        try:
            providers.authenticate(account)
            print(f"OK : {account.email} connecté.")
        except Exception as exc:
            failures += 1
            print(f"ÉCHEC : {_first_line(exc)}")
    return 1 if failures else 0


CLAUDE_PREFERENCE = """\
Quand une conversation aboutit à quelque chose de fait, décidé ou planifié (pro ou perso), ajoute
à la fin une entrée dans ma page Notion « Journal Claude » (espace Assistant perso) : un titre
« AAAA-MM-JJ — sujet », puis trois listes courtes « Fait », « Décidé », « À faire » (avec échéance
si connue). N'ajoute rien pour les questions ponctuelles. Si un élément de ma base « Objectifs de
la semaine » avance ou se termine, propose-moi de mettre à jour son statut."""


def run_setup_journal(dry_run: bool) -> int:
    from workflows import memory

    notion = WillemNotionClient(NotionConfig.from_env(dry_run=dry_run))
    page_id = memory.setup_journal(notion)
    print(f"Page « {memory.JOURNAL_TITLE} » : {'simulée (dry-run)' if page_id is None else page_id}")
    print("\nÀ coller dans claude.ai > Paramètres > Profil > préférences personnelles :\n")
    print(CLAUDE_PREFERENCE)
    return 0


def run_import_claude(path: Path, days: int, dry_run: bool) -> int:
    from workflows import memory

    notion = WillemNotionClient(NotionConfig.from_env(dry_run=dry_run))
    objectives = "\n".join(f"- {o.summary()}" for o in notion.get_objectives())
    result = memory.import_export(path, engine=AIEngine.from_env(), notion=notion, days=days, objectives=objectives)
    print(result.memory)
    print("—" * 60)
    print(f"{result.chats} conversation(s) Claude Chat et {result.code_sessions} session(s) Claude Code sur {days} jours.")
    print(f"Mémoire Notion : {result.notion_url or 'non écrite (dry-run)'}")
    print(f"Copie locale : {result.local_path}")
    if result.missing:
        print(f"Archives non trouvées à côté du manifeste (ignorées) : {', '.join(result.missing)}")
    return 0


def _raise(message: str) -> str:
    raise FileNotFoundError(message)


def _launchd_status(routine: str) -> str:
    result = subprocess.run(
        ["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABELS[routine]}"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError("non installée : lancer scripts/install_launchd.sh")
    return "installée"


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="willem-assistant")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--morning", action="store_true", help="Routine du matin (briefing).")
    action.add_argument("--evening", action="store_true", help="Routine du soir (tri des e-mails).")
    action.add_argument("--check", action="store_true", help="Vérifie tous les accès.")
    action.add_argument(
        "--import-claude", metavar="EXPORT", type=Path,
        help="Importe l'export claude.ai (.zip, dossier ou conversations.json) dans la mémoire de l'assistant.",
    )
    action.add_argument(
        "--setup-journal", action="store_true",
        help="Crée la page Notion « Journal Claude » et affiche la consigne à coller dans claude.ai.",
    )
    action.add_argument(
        "--test-alert", action="store_true",
        help="Crée une alerte de test dans la base Notion « Alertes ».",
    )
    action.add_argument(
        "--auth", metavar="COMPTE", help="Connecte un compte : son label, « google », « microsoft » ou « all »."
    )
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="Lancement automatique : ne fait rien si la routine du jour a déjà réussi ou hors de sa plage horaire.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Simule les écritures dans les API externes.")
    parser.add_argument("--day", type=date.fromisoformat, help="Jour ciblé (YYYY-MM-DD), défaut : aujourd'hui.")
    parser.add_argument(
        "--days", type=int, default=120, help="Avec --import-claude : ancienneté maximale des conversations (jours)."
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def run_test_alert() -> int:
    alert = alerts.Alert("test", "alerte de test, aucune routine n'a échoué", "rien à faire")
    outcome = alerts.post(alert, routine_name="test", dedupe=False)
    print(f"Alerte de test : {outcome}.")
    print(f"Base « Alertes » : {alerts.title(alert, 'test')}")
    return 0 if outcome == "envoyée" else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    log_file = settings.setup_logging(args.verbose)
    dry_run = args.dry_run or settings.env_bool("DRY_RUN")
    routine = "evening" if args.evening else "morning" if args.morning else None
    if routine is None:
        return _dispatch(args, dry_run, log_file)
    alerts.start(routine, dry_run=dry_run)
    try:
        return _dispatch(args, dry_run, log_file)
    except Exception as exc:  # toute routine qui plante : alerte, puis l'erreur suit son cours (logs, launchd)
        logger.exception("Routine %s : plantage", routine)
        alerts.report(exc)
        raise


def _dispatch(args: argparse.Namespace, dry_run: bool, log_file) -> int:
    if args.test_alert:
        return run_test_alert()
    if args.check:
        return run_check()
    if args.auth:
        return run_auth(args.auth.lower())
    if args.setup_journal:
        return run_setup_journal(dry_run)
    if args.import_claude:
        return run_import_claude(args.import_claude.expanduser(), args.days, dry_run)
    routine = "evening" if args.evening else "morning"
    if args.scheduled:
        skip = scheduled_should_run(datetime.now(settings.timezone()), routine)
        if skip:
            logger.info("Routine %s planifiée ignorée : %s.", routine, skip)
            return 0
    if args.evening:
        return _run_evening(dry_run, args.scheduled, log_file)

    from workflows.morning_briefing import run

    result = run(args.day, dry_run=dry_run)
    if result.complete and not result.dry_run:
        state.mark_done("morning", result.day)
    elif args.scheduled:
        logger.warning("Briefing incomplet : nouvelle tentative au prochain créneau (8h, 10h ou 12h).")
    print(result.local_path.read_text(encoding="utf-8"))
    print("—" * 60)
    print(f"Mode : {'DRY-RUN (rien écrit dans Notion)' if result.dry_run else 'réel'}")
    print(f"Fichier local : {result.local_path}")
    if result.notion_url:
        print(f"Notion : {result.notion_url}")
    for record in result.journal:
        print(f"Journal : {record}")
    for warning in result.warnings:
        print(f"Attention : {warning}")
    print(f"Logs : {log_file}")
    return 0


def _run_evening(dry_run: bool, scheduled: bool, log_file) -> int:
    from workflows.evening_triage import run, summary_for_terminal

    result = run(dry_run=dry_run)
    if result.complete and not result.dry_run:
        state.mark_done("evening", result.started.date())
    elif scheduled:
        logger.warning("Triage incomplet : nouvelle tentative au prochain créneau (21h ou 23h).")
    print(result.markdown)
    print("—" * 60)
    print(f"Mode : {'DRY-RUN (aucune écriture)' if result.dry_run else 'réel'}")
    print(summary_for_terminal(result))
    print(f"Logs : {log_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
