"""Utrains Pulse — point d'entrée.

Enchaînement : collecte des flux → analyse Gemini → sélection → publication
sur les destinations activées (Discord, Google Chat). Un seul script, pas de
base de données : l'état tient dans sent.json (anti-doublon + date de
dernière exécution).

Usage :
    python main.py                 # collecte, analyse et envoie
    python main.py --dry-run       # affiche le message, n'envoie rien
    python main.py --since-hours 48 --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import gchat
import notifier
from analyzer import analyze, resolve_models, select_topics
from collector import collect, fetch_missing_images, load_config, normalize_url

log = logging.getLogger("utrains_pulse")


# ---------------------------------------------------------------------------
# Environnement et journalisation
# ---------------------------------------------------------------------------


def load_dotenv(path: Path = Path(".env")) -> None:
    """Charge un .env local (pratique en dev ; en CI, ce sont les secrets)."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def setup_logging(verbose: bool) -> None:
    """Logs lisibles dans la console GitHub Actions."""
    try:  # emojis et accents sur un terminal Windows
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):  # pragma: no cover
        pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-7s %(name)s  %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# État (sent.json)
# ---------------------------------------------------------------------------


def load_state(path: Path) -> dict[str, Any]:
    """Lit sent.json. Un fichier absent ou corrompu repart d'un état vide."""
    if not path.is_file():
        return {"last_run": None, "urls": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("structure inattendue")
        data.setdefault("last_run", None)
        urls = data.get("urls")
        data["urls"] = urls if isinstance(urls, dict) else {}
        return data
    except (OSError, ValueError) as exc:
        log.warning("%s illisible (%s) — on repart d'un état vide", path, exc)
        return {"last_run": None, "urls": {}}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    """Écrit le JSON en LF, pour que le fichier soit identique local et CI."""
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def save_state(
    path: Path,
    state: dict[str, Any],
    new_urls: list[str],
    now: datetime,
    retention_days: int,
) -> None:
    """Ajoute les URL envoyées, purge au-delà de la rétention, écrit le fichier."""
    urls: dict[str, str] = dict(state.get("urls") or {})
    today = now.date().isoformat()
    for url in new_urls:
        urls[url] = today

    limit = (now - timedelta(days=retention_days)).date().isoformat()
    kept = {url: seen for url, seen in urls.items() if seen >= limit}
    removed = len(urls) - len(kept)

    payload = {"last_run": now.isoformat(), "urls": dict(sorted(kept.items()))}
    _write_json(path, payload)
    log.info(
        "État enregistré : %d URL mémorisées (+%d, -%d purgées)",
        len(kept),
        len(new_urls),
        removed,
    )


def should_skip(
    state: dict[str, Any], config: dict[str, Any], now: datetime
) -> str | None:
    """Dit s'il faut s'abstenir, et pourquoi. None = on y va.

    GitHub Actions ne respecte pas l'heure des crons (retards de 8 à 14 heures
    observés, journées entières sautées). Plutôt que de viser un créneau, on
    déclare beaucoup de créneaux et on tranche ici, sur deux règles simples :

    1. une seule veille par journée locale ;
    2. pas avant `earliest_hour_local` (personne ne lit une veille à 3h du matin).

    Le premier créneau réellement exécuté après cette heure fait la veille,
    même avec plusieurs heures de retard, et les suivants ne font rien.
    """
    general = config["general"]
    tz = notifier.get_timezone(str(general.get("timezone", "UTC")))
    local_now = now.astimezone(tz)

    last_run = state.get("last_run")
    if general.get("one_per_local_day", True) and last_run:
        try:
            parsed = datetime.fromisoformat(str(last_run))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed.astimezone(tz).date() == local_now.date():
                return (
                    f"veille déjà publiée aujourd'hui "
                    f"({parsed.astimezone(tz):%H:%M} heure locale)"
                )

    earliest = int(general.get("earliest_hour_local", 8))
    if 0 < earliest <= 23 and local_now.hour < earliest:
        return (
            f"il est {local_now:%H:%M} heure locale, la veille ne part pas "
            f"avant {earliest}h00"
        )
    return None


def merge_state(source: Path, target: Path) -> int:
    """Fusionne deux sent.json (union des URL, date la plus récente).

    Utilisé par le workflow quand la branche a bougé pendant la veille : on
    repart de l'état distant et on y réinjecte les URL du run, plutôt que de
    laisser un rebase échouer sur un conflit JSON.
    """
    incoming = load_state(source)
    current = load_state(target)
    urls = {**(current.get("urls") or {}), **(incoming.get("urls") or {})}

    dates = []
    for value in (current.get("last_run"), incoming.get("last_run")):
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            continue
        dates.append(parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc))

    payload = {
        "last_run": max(dates).isoformat() if dates else None,
        "urls": dict(sorted(urls.items())),
    }
    _write_json(target, payload)
    log.info(
        "État fusionné : %d URL (%d locales + %d distantes)",
        len(urls),
        len(incoming.get("urls") or {}),
        len(current.get("urls") or {}),
    )
    return 0


def compute_since(state: dict[str, Any], config: dict[str, Any], now: datetime) -> datetime:
    """Fenêtre de collecte : depuis la dernière exécution, bornée par la config."""
    general = config["general"]
    default_window = now - timedelta(hours=int(general.get("lookback_hours", 24)))
    hard_limit = now - timedelta(hours=int(general.get("max_lookback_hours", 72)))

    last_run = state.get("last_run")
    if not last_run:
        return default_window
    try:
        parsed = datetime.fromisoformat(str(last_run))
    except ValueError:
        log.warning("last_run illisible (%s) — fenêtre par défaut", last_run)
        return default_window
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    # Si le job n'a pas tourné depuis plusieurs jours, on rattrape le retard,
    # mais jamais au-delà de max_lookback_hours.
    return max(parsed, hard_limit)


# ---------------------------------------------------------------------------
# Destinations
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Destination:
    """Un canal de publication : son module et son webhook."""

    name: str
    label: str
    module: Any
    env_var: str
    webhook: str = ""


#: Canaux connus. Chacun expose build_payloads / payloads_to_text / send /
#: send_error, ce qui permet d'en ajouter un sans toucher au reste du code.
KNOWN_DESTINATIONS: tuple[tuple[str, str, Any, str], ...] = (
    ("discord", "Discord", notifier, "DISCORD_WEBHOOK_URL"),
    ("google_chat", "Google Chat", gchat, "GOOGLE_CHAT_WEBHOOK_URL"),
)


def _ci_warning(message: str) -> None:
    """Annotation visible dans le résumé du run GitHub Actions."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{message}", flush=True)


def resolve_destinations(
    config: dict[str, Any], require: bool = True
) -> list[Destination]:
    """Canaux activés dans config.yaml dont le webhook est présent.

    `require=False` (dry-run) garde les canaux sans webhook : rien n'est
    envoyé, on veut seulement afficher le rendu.
    """
    configured = config.get("destinations") or {"discord": {"enabled": True}}
    active: list[Destination] = []

    for name, label, module, env_var in KNOWN_DESTINATIONS:
        settings = configured.get(name)
        if settings is None or not settings.get("enabled", True):
            continue
        webhook = (os.environ.get(env_var) or "").strip()
        if not webhook and require:
            message = (
                f"{label} est activé dans config.yaml mais {env_var} est vide "
                "— destination ignorée"
            )
            log.warning("%s", message)
            _ci_warning(message)
            continue
        active.append(Destination(name, label, module, env_var, webhook))

    if require and not active:
        raise RuntimeError(
            "aucune destination utilisable : activez-en une dans config.yaml "
            "et renseignez son secret ("
            + ", ".join(env for _, _, _, env in KNOWN_DESTINATIONS)
            + ")"
        )
    return active


# ---------------------------------------------------------------------------
# Exécution
# ---------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    general = config["general"]
    state_path = Path(args.state or general.get("state_file", "sent.json"))

    now = datetime.now(timezone.utc)
    state = load_state(state_path)

    # Garde « une veille par jour ». GitHub Actions ne garantit pas l'heure de
    # déclenchement d'un cron (retards de plusieurs heures observés) : plutôt
    # que de viser un créneau horaire, on laisse chaque créneau tenter sa
    # chance et c'est l'écart depuis la dernière veille qui tranche.
    reason = should_skip(state, config, now)
    if reason is not None and not (args.force or args.since_hours):
        log.info("Rien à faire : %s. (--force pour passer outre.)", reason)
        return 0

    if args.since_hours:
        since = now - timedelta(hours=args.since_hours)
    else:
        since = compute_since(state, config, now)
    log.info(
        "Fenêtre de collecte : %s → %s (UTC)",
        since.strftime("%Y-%m-%d %H:%M"),
        now.strftime("%Y-%m-%d %H:%M"),
    )

    # 1) Collecte
    collected = collect(config, since=since, now=now, already_sent=state["urls"].keys())

    # 2) Analyse Gemini (seulement s'il y a de la matière)
    if collected.articles:
        log.info("Modèles Gemini : %s", ", ".join(resolve_models(config)))
        topics = analyze(collected.articles, config)
    else:
        log.info("Aucun article nouveau : pas d'appel à Gemini")
        topics = []

    # 3) Sélection finale
    selected = select_topics(topics, config)
    for topic in selected:
        log.info(
            "  [%d] %-9s %s — %s",
            topic.importance,
            topic.domaine,
            topic.categorie,
            topic.titre,
        )

    # 4) Illustrations : uniquement pour les articles réellement publiés.
    if selected:
        fetch_missing_images(
            [article for topic in selected for article in topic.articles], config
        )

    # 5) Messages, pour chaque destination activée
    stats = notifier.RunStats(
        articles_analyzed=len(collected.articles),
        sources_ok=collected.sources_ok,
        failed_sources=tuple(collected.failed_sources),
    )
    if not selected and not general.get("send_when_empty", True):
        log.info("Aucun sujet et send_when_empty: false — rien n'est publié aujourd'hui")
        if not args.dry_run:
            save_state(
                state_path,
                state,
                [normalize_url(article.url) for article in collected.articles],
                now,
                int(general.get("state_retention_days", 30)),
            )
        return 0

    destinations = resolve_destinations(config, require=not args.dry_run)
    built = [
        (destination, destination.module.build_payloads(selected, stats, config, now=now))
        for destination in destinations
    ]

    if args.dry_run:
        for destination, payloads in built:
            print(f"\n######## {destination.label} ########\n")
            print(destination.module.payloads_to_text(payloads))
        log.info("--dry-run : rien n'a été envoyé, sent.json inchangé")
        return 0

    delivered, failed = [], []
    for destination, payloads in built:
        try:
            destination.module.send(destination.webhook, payloads, config)
            delivered.append(destination.label)
        except Exception as exc:
            # Une destination en panne ne doit pas faire perdre les autres ni
            # rejouer la veille demain : on journalise et on continue.
            log.error("Envoi %s en échec : %s", destination.label, exc)
            _ci_warning(f"Envoi {destination.label} en échec : {exc}")
            failed.append(destination.label)

    if not delivered:
        raise RuntimeError(
            "aucune destination n'a reçu la veille (" + ", ".join(failed) + ")"
        )
    log.info("Veille publiée sur : %s", ", ".join(delivered))

    # 6) Anti-doublon : on mémorise tout ce qui a été analysé.
    save_state(
        state_path,
        state,
        [normalize_url(article.url) for article in collected.articles],
        now,
        int(general.get("state_retention_days", 30)),
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="utrains-pulse",
        description="Veille quotidienne DevOps / LLMOps vers Discord.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="affiche le message dans le terminal sans l'envoyer",
    )
    parser.add_argument("--config", default="config.yaml", help="chemin de config.yaml")
    parser.add_argument("--state", default=None, help="chemin du fichier d'état (sent.json)")
    parser.add_argument(
        "--since-hours",
        type=int,
        default=None,
        help="force la fenêtre de collecte (en heures) au lieu de la dernière exécution",
    )
    parser.add_argument(
        "--merge-state",
        metavar="FICHIER",
        default=None,
        help="fusionne un sent.json dans celui du dépôt, puis quitte (usage CI)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="exécute la veille même si la précédente est récente (min_interval_hours)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="logs de debug")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    setup_logging(args.verbose)
    load_dotenv()

    # Fusion d'état : opération de maintenance, aucun secret nécessaire.
    if args.merge_state:
        config = load_config(args.config)
        target = Path(args.state or config["general"].get("state_file", "sent.json"))
        return merge_state(Path(args.merge_state), target)

    # Vérifications avant tout traitement : on échoue vite et clairement.
    if not os.environ.get("GEMINI_API_KEY"):
        log.error("GEMINI_API_KEY manquant (voir .env.example)")
        return 2

    try:
        destinations = resolve_destinations(load_config(args.config), require=not args.dry_run)
    except Exception as exc:
        log.error("%s", exc)
        return 2
    if destinations:
        log.info("Destinations : %s", ", ".join(dest.label for dest in destinations))

    started = datetime.now(timezone.utc)
    try:
        code = run(args)
    except Exception as exc:  # échec global : on prévient sur chaque canal
        log.exception("Échec de la veille")
        if not args.dry_run:
            for destination in destinations:
                destination.module.send_error(
                    destination.webhook, f"{type(exc).__name__} : {exc}"
                )
        return 1
    duration = (datetime.now(timezone.utc) - started).total_seconds()
    log.info("Terminé en %.1fs", duration)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
