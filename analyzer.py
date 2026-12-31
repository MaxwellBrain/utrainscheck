"""Tri, regroupement et résumé des articles par l'API Gemini.

Garde-fou central : Gemini ne renvoie **que des identifiants d'articles**.
Les URL, titres d'origine et dates proviennent toujours du collecteur, jamais
du modèle. Tout identifiant inconnu est ignoré.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from collector import Article

log = logging.getLogger(__name__)


class PermanentGeminiError(RuntimeError):
    """Erreur Gemini définitive : réessayer donnerait le même résultat."""

#: Clés renvoyées par Gemini -> libellé affiché dans Discord.
#: On fait choisir une clé simple au modèle, puis le code met l'emoji :
#: c'est plus fiable que de demander des emojis au modèle.
CATEGORY_LABELS: dict[str, str] = {
    "nouveaute": "🆕 New",
    "deprecie": "⚠️ Deprecated / Replaced",
    "securite": "🔐 Security",
    "pratique": "💡 New practice",
    "tendance": "📈 Trend",
}

#: Emoji seul, utilisé devant le titre dans la carte Discord.
CATEGORY_EMOJI: dict[str, str] = {
    key: label.split(" ", 1)[0] for key, label in CATEGORY_LABELS.items()
}

#: Domaines autorisés, dans l'ordre d'affichage du message.
DOMAINS: tuple[str, ...] = ("DevOps", "Cloud", "DevSecOps", "LLMOps")

#: Le prompt est en anglais, comme la veille publiée : le modèle n'a pas à
#: traduire, ce qui réduit les contresens sur les termes techniques.
SYSTEM_INSTRUCTION = """\
You are a senior DevOps/LLMOps engineer preparing a daily technology update for \
an engineering team.

Absolute rules:
- Work ONLY from the articles provided. Never add information from memory, \
never invent anything, never fill in gaps.
- NEVER produce URLs, source names or dates: return only the article ids given \
to you.
- Group articles covering the same event into a single topic.
- Be EXHAUSTIVE. Every article that is in scope must end up in a topic. Never shortlist, never keep only the best ones, never stop at a round number: if the input holds 25 distinct in-scope events, return 25 topics. The only articles left out are the ones the discard rule below names.
- Discard: marketing announcements with no technical content, articles outside \
the scope (DevOps, DevSecOps, Cloud, LLMOps), and purely commercial, event or \
HR content.
- Titles and summaries must be in ENGLISH, clear, free of needless jargon and \
of superlatives. The summary is exactly two sentences.
- `remplacement` is filled in ("X → Y") only when a tool, API or feature is \
deprecated or replaced; otherwise return null.
- `importance`: 5 = action needed soon (exploited vulnerability, deprecation \
with a deadline), 4 = direct impact on the team, 3 = worth knowing, \
1-2 = anecdotal.
"""

PROMPT_TEMPLATE = """\
Here are the {count} articles collected over the last 24 hours.

{articles}

Return EVERY distinct in-scope topic these articles contain, grouped by event, \
strictly following the requested JSON schema. There is no limit on the number \
of topics: return as many as the articles justify, across all four domains \
(DevOps, DevSecOps, Cloud, LLMOps). Use only the ids above.
"""


# ---------------------------------------------------------------------------
# Modèle de données
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Topic:
    """Un sujet de veille : la synthèse Gemini + les articles sources résolus."""

    titre: str
    resume: str
    categorie_key: str
    domaine: str
    importance: int
    remplacement: str | None = None
    articles: list[Article] = field(default_factory=list)

    @property
    def categorie(self) -> str:
        """Libellé complet, emoji inclus (logs, debug)."""
        return CATEGORY_LABELS.get(self.categorie_key, CATEGORY_LABELS["tendance"])

    @property
    def categorie_emoji(self) -> str:
        """Emoji de catégorie affiché devant le titre dans le message."""
        return CATEGORY_EMOJI.get(self.categorie_key, CATEGORY_EMOJI["tendance"])

    @property
    def published(self):
        """Date de publication de l'article principal (le plus pertinent)."""
        return self.articles[0].published


# ---------------------------------------------------------------------------
# Schéma de sortie imposé à Gemini
# ---------------------------------------------------------------------------

RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    required=["sujets"],
    properties={
        "sujets": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                required=["ids", "titre", "resume", "categorie", "domaine", "importance"],
                properties={
                    "ids": types.Schema(
                        type=types.Type.ARRAY,
                        description="Ids of the articles covered (e.g. a3).",
                        items=types.Schema(type=types.Type.STRING),
                    ),
                    "titre": types.Schema(
                        type=types.Type.STRING,
                        description="Short English title (90 characters max).",
                    ),
                    "resume": types.Schema(
                        type=types.Type.STRING,
                        description="Exactly two sentences, in English.",
                    ),
                    "categorie": types.Schema(
                        type=types.Type.STRING,
                        enum=list(CATEGORY_LABELS),
                    ),
                    "remplacement": types.Schema(
                        type=types.Type.STRING,
                        nullable=True,
                        description="\"X → Y\" when something is deprecated, otherwise null.",
                    ),
                    "domaine": types.Schema(type=types.Type.STRING, enum=list(DOMAINS)),
                    "importance": types.Schema(type=types.Type.INTEGER),
                },
            ),
        )
    },
)


# ---------------------------------------------------------------------------
# Appel Gemini
# ---------------------------------------------------------------------------


def resolve_models(config: dict[str, Any]) -> list[str]:
    """Liste ordonnée des modèles à essayer.

    GEMINI_MODEL (secret GitHub) passe en premier, puis les modèles de
    config.yaml. Les doublons sont retirés en conservant l'ordre.
    """
    gemini_config = config.get("gemini", {})
    candidates = [(os.environ.get("GEMINI_MODEL") or "").strip()]
    candidates += [str(model).strip() for model in gemini_config.get("models") or []]
    # Compatibilité avec l'ancienne clé default_model.
    if gemini_config.get("default_model"):
        candidates.append(str(gemini_config["default_model"]).strip())

    ordered: list[str] = []
    for model in candidates:
        if model and model not in ordered:
            ordered.append(model)
    return ordered or ["gemini-3.8-flash"]


def _render_articles(articles: Sequence[Article]) -> str:
    """Met les articles en texte brut, un bloc par article, id en tête."""
    blocks = []
    for article in articles:
        blocks.append(
            f"[{article.id}] source={article.source} | domaine={article.domain} | "
            f"date={article.published.date().isoformat()}\n"
            f"titre: {article.title}\n"
            f"contenu: {article.content}"
        )
    return "\n\n".join(blocks)


def _build_client(api_key: str, gemini_config: dict[str, Any]) -> genai.Client:
    """Client Gemini borné dans le temps, sans retry interne.

    Le SDK retente lui-même par défaut, ce qui peut immobiliser deux minutes
    sur un modèle surchargé. On lui coupe ce retry : la reprise est gérée ici,
    modèle par modèle, ce qui est à la fois plus rapide et plus lisible.
    """
    timeout_ms = int(gemini_config.get("request_timeout_s", 90)) * 1000
    try:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
    except Exception as exc:  # SDK plus ancien : on repart sur le client par défaut
        log.warning("Options HTTP non supportées par le SDK (%s) — client par défaut", exc)
        return genai.Client(api_key=api_key)


def _generate(
    client: genai.Client,
    model: str,
    prompt: str,
    temperature: float,
) -> dict[str, Any]:
    """Un appel Gemini en JSON strict. Renvoie le dict ou lève.

    `PermanentGeminiError` signale un modèle à écarter définitivement (404,
    clé refusée…). Les 429/503 remontent telles quelles : elles sont
    rattrapables, sur un autre modèle ou plus tard.
    """
    try:
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                temperature=temperature,
                response_mime_type="application/json",
                response_schema=RESPONSE_SCHEMA,
            ),
        )
    except genai_errors.ClientError as exc:
        status = getattr(exc, "code", None)
        if status == 429:  # quota : réessayable
            raise
        hint = ""
        if status == 404:
            hint = f" — le modèle « {model} » n'existe pas ou n'est plus accessible"
        raise PermanentGeminiError(f"Gemini a refusé la requête ({status}){hint} : {exc}")

    raw = (response.text or "").strip()
    if not raw:
        raise ValueError("réponse Gemini vide")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("réponse Gemini inattendue (objet JSON attendu)")
    return payload


def _available_models(client: genai.Client, limit: int = 15) -> str:
    """Modèles réellement accessibles avec cette clé, pour un message d'erreur utile."""
    try:
        names = [
            str(model.name).removeprefix("models/")
            for model in client.models.list()
            if "generateContent" in (getattr(model, "supported_actions", None) or ["generateContent"])
        ]
    except Exception as exc:  # l'API peut aussi refuser le listing
        return f"listing impossible ({exc})"
    return ", ".join(names[:limit]) or "aucun"


def _call_gemini(
    client: genai.Client,
    models: Sequence[str],
    prompt: str,
    temperature: float,
    attempts: int,
) -> tuple[str, dict[str, Any]]:
    """Essaie les modèles dans l'ordre, sur plusieurs séries, avec backoff.

    Un modèle inconnu est écarté pour de bon ; un modèle surchargé (503) ou au
    quota (429) laisse sa place au suivant, puis sera retenté à la série
    d'après. Renvoie le modèle qui a répondu et sa réponse.
    """
    discarded: set[str] = set()
    last_error: BaseException | None = None

    for series in range(1, max(1, attempts) + 1):
        for model in models:
            if model in discarded:
                continue
            try:
                payload = _generate(client, model, prompt, temperature)
                if series > 1 or model != models[0]:
                    log.info("Modèle utilisé : %s (série %d)", model, series)
                return model, payload
            except PermanentGeminiError as exc:
                log.error("%s", exc)
                discarded.add(model)
                last_error = exc
            except Exception as exc:  # 429, 503, réponse illisible…
                log.warning(
                    "Modèle %s indisponible (%s) — essai du modèle suivant",
                    model,
                    str(exc)[:160],
                )
                last_error = exc

        if len(discarded) == len(models):
            break
        if series < attempts:
            delay = min(60.0, 20.0 * series)
            log.warning(
                "Aucun modèle n'a répondu (série %d/%d) — nouvelle série dans %.0fs",
                series,
                attempts,
                delay,
            )
            time.sleep(delay)

    raise RuntimeError(
        f"Aucun modèle Gemini disponible parmi {', '.join(models)} "
        f"(dernière erreur : {last_error}). "
        f"Modèles accessibles avec cette clé : {_available_models(client)}"
    )


def _order_articles(articles: list[Article], topic_text: str) -> list[Article]:
    """Source officielle (éditeur de l'outil) d'abord, puis par date décroissante."""
    return sorted(
        articles,
        key=lambda art: (0 if art.is_official_for(topic_text) else 1, -art.published.timestamp()),
    )


def analyze(
    articles: Sequence[Article],
    config: dict[str, Any],
    api_key: str | None = None,
) -> list[Topic]:
    """Fait trier et résumer les articles par Gemini, puis revalide tout côté code."""
    if not articles:
        return []

    key = api_key or os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY manquant")

    gemini_config = config["gemini"]
    models = resolve_models(config)
    client = _build_client(key, gemini_config)
    prompt = PROMPT_TEMPLATE.format(count=len(articles), articles=_render_articles(articles))

    log.info("Analyse de %d articles — modèles essayés : %s", len(articles), ", ".join(models))
    model, payload = _call_gemini(
        client,
        models=models,
        prompt=prompt,
        temperature=float(gemini_config.get("temperature", 0.2)),
        attempts=int(gemini_config.get("max_attempts", 3)),
    )

    by_id = {article.id: article for article in articles}
    topics: list[Topic] = []

    for raw_topic in payload.get("sujets") or []:
        if not isinstance(raw_topic, dict):
            continue

        # Résolution des ids -> articles réels. Un id inventé est ignoré.
        resolved: list[Article] = []
        for article_id in raw_topic.get("ids") or []:
            article = by_id.get(str(article_id).strip())
            if article is not None and article not in resolved:
                resolved.append(article)
        if not resolved:
            log.warning("Sujet ignoré : aucun id valide (%s)", raw_topic.get("titre"))
            continue

        titre = str(raw_topic.get("titre") or "").strip()
        resume = str(raw_topic.get("resume") or "").strip()
        if not titre or not resume:
            log.warning("Sujet ignoré : titre ou résumé vide")
            continue

        category_key = str(raw_topic.get("categorie") or "tendance").strip().lower()
        if category_key not in CATEGORY_LABELS:
            category_key = "tendance"

        domaine = str(raw_topic.get("domaine") or "").strip()
        if domaine not in DOMAINS:
            domaine = resolved[0].domain if resolved[0].domain in DOMAINS else "DevOps"

        remplacement = raw_topic.get("remplacement")
        remplacement = str(remplacement).strip() if remplacement else None
        if remplacement and remplacement.lower() in {"null", "none", "-"}:
            remplacement = None

        try:
            importance = int(raw_topic.get("importance", 3))
        except (TypeError, ValueError):
            importance = 3
        importance = max(1, min(5, importance))

        topics.append(
            Topic(
                titre=titre,
                resume=resume,
                categorie_key=category_key,
                domaine=domaine,
                importance=importance,
                remplacement=remplacement,
                articles=_order_articles(resolved, f"{titre} {resume}"),
            )
        )

    # Couverture : combien d'articles ont vraiment atterri dans un sujet.
    # C'est la réponse à « pourquoi seulement N sujets ? » : soit le modèle a
    # regroupé plusieurs articles sur le même événement, soit il en a écarté.
    used = {article.id for topic in topics for article in topic.articles}
    unused = [article for article in articles if article.id not in used]
    log.info(
        "Gemini a retenu %d sujets à partir de %d/%d articles (%d regroupé(s), "
        "%d écarté(s) comme hors périmètre ou sans contenu technique)",
        len(topics),
        len(used),
        len(articles),
        len(used) - len(topics) if len(used) > len(topics) else 0,
        len(unused),
    )
    for article in unused:
        log.debug("Article non repris : [%s] %s — %s", article.id, article.source, article.title)
    return topics


# ---------------------------------------------------------------------------
# Sélection finale
# ---------------------------------------------------------------------------


def select_topics(topics: Sequence[Topic], config: dict[str, Any]) -> list[Topic]:
    """Trie les sujets et applique les seuils, s'il y en a.

    `max_topics: 0` et `min_importance: 1` (les valeurs par défaut) publient
    tout ce que Gemini a retenu : s'il y a 20 sujets, les 20 partent.
    """
    general = config["general"]
    min_importance = int(general.get("min_importance", 1))
    max_topics = int(general.get("max_topics", 0))

    eligible = [topic for topic in topics if topic.importance >= min_importance]
    eligible.sort(key=lambda topic: (-topic.importance, -topic.published.timestamp()))
    selected = eligible if max_topics <= 0 else eligible[:max_topics]

    # Au moins un sujet LLMOps si un plafond en a écarté tous les candidats.
    if selected and not any(topic.domaine == "LLMOps" for topic in selected):
        llmops = next((topic for topic in eligible if topic.domaine == "LLMOps"), None)
        if llmops is not None:
            selected[-1] = llmops
            selected.sort(key=lambda topic: (-topic.importance, -topic.published.timestamp()))
            log.info("Sujet LLMOps ajouté pour garantir la couverture du domaine")

    if len(selected) < len(topics):
        log.info(
            "%d sujet(s) écarté(s) par les seuils (importance ≥ %d, plafond %s)",
            len(topics) - len(selected),
            min_importance,
            max_topics if max_topics > 0 else "aucun",
        )

    log.info(
        "Sélection : %d sujets publiés (importance ≥ %d, plafond %s)",
        len(selected),
        min_importance,
        max_topics if max_topics > 0 else "aucun",
    )
    return selected
