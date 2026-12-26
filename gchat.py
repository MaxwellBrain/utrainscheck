"""Construction et envoi des messages Google Chat (webhook entrant d'un espace).

Même contenu et mêmes règles que la sortie Discord (`notifier.py`) : un message
par sujet, la source, sa date de publication et un lien cliquable vers
l'article d'origine, illustration quand on en a trouvé une.

Les différences sont de format : Google Chat utilise des cartes `cardsV2`, un
sous-ensemble de HTML dans les paragraphes, et limite une requête à 32 Ko.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from analyzer import DOMAINS, Topic
from collector import USER_AGENT, retry_call
from notifier import BOT_NAME, DOMAIN_EMOJI, RunStats, get_timezone, long_date, short_date

log = logging.getLogger(__name__)

#: Limite d'une requête Google Chat (32 Ko), marge comprise côté config.
MAX_PAYLOAD_BYTES = 32000
MAX_TEXT_CHARS = 4000
MAX_TITLE = 200

#: Paragraphes et titres acceptent un petit sous-ensemble HTML : <b>, <i>,
#: <a href>, <br>. Tout le reste doit être échappé.
_TAG_RE = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------------------
# Formatage
# ---------------------------------------------------------------------------


def _esc(text: str) -> str:
    """Échappe le texte avant insertion dans une carte (qui accepte du HTML)."""
    return html.escape(text, quote=False)


def _trim(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _sources_html(topic: Topic, tz: Any) -> str:
    """Lignes « source — date — lien », source officielle en premier."""
    lines = []
    for article in topic.articles:
        lines.append(
            f"🔗 <b>{_esc(article.source)}</b> — {short_date(article.published, tz)} "
            f'· <a href="{html.escape(article.url, quote=True)}">Read article</a>'
        )
    return "<br>".join(lines)


def _topic_message(topic: Topic, tz: Any, index: int, image_style: str) -> dict[str, Any]:
    """Un sujet = une carte Google Chat."""
    main = topic.articles[0]

    summary = _esc(topic.resume)
    if topic.remplacement:
        summary += f"<br><b>Replaces:</b> {_esc(topic.remplacement)}"

    widgets: list[dict[str, Any]] = [{"textParagraph": {"text": _trim(summary, MAX_TEXT_CHARS)}}]

    image = next((article.image for article in topic.articles if article.image), None)
    if image and image_style != "none":
        widgets.append({"image": {"imageUrl": image, "altText": _trim(topic.titre, 120)}})

    widgets.append({"textParagraph": {"text": _sources_html(topic, tz)}})
    widgets.append(
        {
            "buttonList": {
                "buttons": [
                    {
                        "text": "Read article",
                        "onClick": {"openLink": {"url": main.url}},
                    }
                ]
            }
        }
    )

    return {
        "cardsV2": [
            {
                "cardId": f"utrains-pulse-{index}",
                "card": {
                    "header": {
                        "title": _trim(f"{topic.categorie_emoji} {topic.titre}", MAX_TITLE),
                        "subtitle": (
                            f"{DOMAIN_EMOJI.get(topic.domaine, '•')} {topic.domaine} · "
                            f"importance {topic.importance}/5"
                        ),
                    },
                    "sections": [{"widgets": widgets}],
                },
            }
        ]
    }


def _header_text(stats: RunStats, moment: datetime, count: int) -> str:
    """Message d'en-tête, en texte simple (Google Chat : *gras*, _italique_)."""
    topics = f"{count} topic" + ("s" if count > 1 else "")
    text = (
        f"📡 *{BOT_NAME}* — Daily update, {long_date(moment)}\n"
        f"_{topics} · {stats.articles_analyzed} articles from {stats.sources_ok} sources_"
    )
    if stats.failed_sources:
        text += "\n⚠️ Unavailable sources: " + ", ".join(stats.failed_sources)
    return _trim(text, MAX_TEXT_CHARS)


def payload_size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def build_payloads(
    topics: Sequence[Topic],
    stats: RunStats,
    config: dict[str, Any],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Construit les messages Google Chat du jour : en-tête puis un par sujet."""
    general = config["general"]
    settings = (config.get("destinations") or {}).get("google_chat") or {}
    image_style = str(settings.get("image_style", "large"))
    max_bytes = min(int(settings.get("max_payload_bytes", 28000)), MAX_PAYLOAD_BYTES)

    tz = get_timezone(str(general.get("timezone", "UTC")))
    moment = (now or datetime.now(timezone.utc)).astimezone(tz)

    if not topics:
        return [
            {
                "text": (
                    f"📡 *{BOT_NAME}* — Daily update, {long_date(moment)}\n"
                    "Nothing major today ✅\n"
                    f"_{stats.articles_analyzed} articles from {stats.sources_ok} sources_"
                )
            }
        ]

    # Même ordre de lecture que sur Discord : par domaine, puis par importance.
    ordered = sorted(
        topics,
        key=lambda topic: (
            DOMAINS.index(topic.domaine) if topic.domaine in DOMAINS else len(DOMAINS),
            -topic.importance,
        ),
    )

    payloads: list[dict[str, Any]] = []
    if settings.get("send_header", True):
        payloads.append({"text": _header_text(stats, moment, len(ordered))})

    for index, topic in enumerate(ordered, start=1):
        payload = _topic_message(topic, tz, index, image_style)
        if payload_size(payload) > max_bytes:
            # Un sujet seul ne dépasse jamais 32 Ko en pratique ; si cela
            # arrivait, on retombe sur un message texte plutôt que d'échouer.
            payload = {
                "text": _trim(
                    f"{topic.categorie_emoji} *{topic.titre}*\n{topic.resume}\n"
                    f"{topic.articles[0].source} — {topic.articles[0].url}",
                    MAX_TEXT_CHARS,
                )
            }
        payloads.append(payload)

    log.info("Google Chat : %d message(s), un par sujet", len(payloads))
    return payloads


# ---------------------------------------------------------------------------
# Rendu terminal (--dry-run)
# ---------------------------------------------------------------------------


def payloads_to_text(payloads: Sequence[dict[str, Any]]) -> str:
    """Rendu lisible des messages, pour vérifier sans rien envoyer."""
    out: list[str] = []
    for position, payload in enumerate(payloads, start=1):
        out.append(f"===== Google Chat {position}/{len(payloads)} ({payload_size(payload)} octets) =====")
        if "text" in payload:
            out.append(payload["text"].replace("*", "").replace("_", ""))
        for entry in payload.get("cardsV2", []):
            card = entry["card"]
            header = card.get("header", {})
            out.append(f"\n{header.get('subtitle', '')}")
            out.append(header.get("title", ""))
            for widget in card.get("sections", [{}])[0].get("widgets", []):
                if "textParagraph" in widget:
                    text = widget["textParagraph"]["text"].replace("<br>", "\n")
                    text = re.sub(r'<a href="([^"]+)">([^<]*)</a>', r"\2 (\1)", text)
                    out.append(html.unescape(_TAG_RE.sub("", text)))
                elif "image" in widget:
                    out.append(f"🖼️  image : {widget['image']['imageUrl']}")
                elif "buttonList" in widget:
                    button = widget["buttonList"]["buttons"][0]
                    out.append(f"[ {button['text']} → {button['onClick']['openLink']['url']} ]")
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Envoi
# ---------------------------------------------------------------------------


class PermanentWebhookError(RuntimeError):
    """Erreur non récupérable côté Google Chat (URL ou payload en cause)."""


def _with_thread(webhook_url: str, thread_key: str | None) -> str:
    """Ajoute threadKey pour regrouper la veille du jour dans un seul fil."""
    if not thread_key:
        return webhook_url
    parts = urlsplit(webhook_url)
    query = dict(parse_qsl(parts.query))
    query["threadKey"] = thread_key
    query["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def _post(webhook_url: str, payload: dict[str, Any], timeout: int, attempts: int) -> None:
    """POST du message avec retry/backoff et respect du quota Google Chat."""

    def _do() -> None:
        response = requests.post(
            webhook_url,
            json=payload,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Content-Type": "application/json; charset=UTF-8"},
        )
        if response.status_code == 429:
            wait = float(response.headers.get("Retry-After", 5))
            log.warning("Google Chat : quota atteint, pause de %.1fs", wait)
            time.sleep(min(wait, 30.0))
            raise requests.HTTPError("429 rate limit", response=response)
        if 400 <= response.status_code < 500:
            raise PermanentWebhookError(
                f"Google Chat a refusé le message ({response.status_code}) : "
                f"{response.text[:300]}"
            )
        response.raise_for_status()

    retry_call(
        _do,
        attempts=attempts,
        base_delay=2.0,
        max_delay=30.0,
        exceptions=(requests.RequestException,),
        label="webhook Google Chat",
    )


def send(
    webhook_url: str,
    payloads: Sequence[dict[str, Any]],
    config: dict[str, Any],
    now: datetime | None = None,
) -> None:
    """Envoie les messages dans l'ordre, avec une pause entre chacun."""
    general = config["general"]
    settings = (config.get("destinations") or {}).get("google_chat") or {}
    timeout = int(general.get("http_timeout", 20))
    attempts = int(settings.get("max_attempts", 4))

    thread_key = None
    if settings.get("thread_per_day", False):
        tz = get_timezone(str(general.get("timezone", "UTC")))
        moment = (now or datetime.now(timezone.utc)).astimezone(tz)
        thread_key = f"utrains-pulse-{moment:%Y-%m-%d}"
    url = _with_thread(webhook_url, thread_key)

    for position, payload in enumerate(payloads, start=1):
        _post(url, payload, timeout, attempts)
        log.info("Google Chat : message %d/%d envoyé", position, len(payloads))
        if position < len(payloads):
            # Un espace accepte environ un message par seconde.
            time.sleep(1.0)


def send_error(webhook_url: str, message: str, timeout: int = 15) -> None:
    """Envoie un message d'erreur court (deux essais maximum)."""
    payload = {"text": _trim(f"🔴 *{BOT_NAME}* — daily update failed\n```{message}```", MAX_TEXT_CHARS)}
    try:
        retry_call(
            lambda: requests.post(
                webhook_url,
                json=payload,
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
            ).raise_for_status(),
            attempts=2,
            base_delay=2.0,
            exceptions=(requests.RequestException,),
            label="webhook Google Chat (message d'erreur)",
        )
    except Exception as exc:  # on ne masque jamais l'erreur d'origine
        log.error("Impossible d'envoyer le message d'erreur sur Google Chat : %s", exc)
