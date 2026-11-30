"""Client Groq (compatible OpenAI) pour l'agent IA + mode dégradé sans clé."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
from flask import current_app


class AgentError(Exception):
    pass


class PromptTooLarge(AgentError):
    """Le fournisseur refuse la requête car elle dépasse sa limite de jetons."""

    def __init__(self, message, limit=None, requested=None):
        super().__init__(message)
        self.limit, self.requested = limit, requested


def _error(resp):
    message = f"Erreur Groq ({resp.status_code}) : {resp.text[:500]}"
    text = resp.text or ""
    if resp.status_code == 413 or "Request too large" in text or "reduce your message size" in text:
        match = re.search(r"Limit\s+(\d+),\s*Requested\s+(\d+)", text)
        return PromptTooLarge(message, *(map(int, match.groups()) if match else ()))
    return AgentError(message)


MAX_RATE_LIMIT_RETRIES = 3
MAX_RATE_LIMIT_WAIT_SECONDS = 90


def _retry_delay(response, attempt):
    header = response.headers.get("Retry-After")
    if header:
        try:
            if header.strip().isdigit():
                return int(header)
            retry_at = parsedate_to_datetime(header)
            return max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass

    match = re.search(
        r"try again in\s+((?:\d+(?:\.\d+)?\s*(?:ms|s|m|h)\s*)+)",
        response.text, re.IGNORECASE,
    )
    if match:
        units = {"ms": .001, "s": 1, "m": 60, "h": 3600}
        return sum(float(amount) * units[unit.lower()] for amount, unit in
                   re.findall(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)", match[1], re.IGNORECASE))
    return 5 * (2 ** attempt)


def _post_with_rate_limit_retry(url, payload, headers):
    remaining_wait = MAX_RATE_LIMIT_WAIT_SECONDS
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        response = requests.post(url, json=payload, headers=headers, timeout=90)
        if response.status_code != 429 or attempt == MAX_RATE_LIMIT_RETRIES:
            return response
        # Leave a small margin beyond the provider's window.
        delay = _retry_delay(response, attempt) + 1
        if delay > remaining_wait:
            return response
        time.sleep(delay)
        remaining_wait -= delay


def is_configured() -> bool:
    return bool(current_app.config.get("GROQ_API_KEY"))


def chat_json(system: str, user: str, temperature: float = 0.2) -> dict | list:
    """Appel Groq attendu en JSON strict. Lève AgentError sinon."""
    api_key = current_app.config.get("GROQ_API_KEY")
    if not api_key:
        raise AgentError("GROQ_API_KEY non configurée")
    base = current_app.config["GROQ_BASE_URL"].rstrip("/")
    model = current_app.config.get("GROQ_MODEL") or "mimo-v2.6-flash"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        url = f"{base}/chat/completions"
        resp = _post_with_rate_limit_retry(url, payload, headers)
        if resp.status_code != 200:
            # repli sur un modèle gratuit large si le modèle demandé est indisponible
            if resp.status_code in (400, 404) and model != "llama-3.3-70b-versatile":
                payload["model"] = "llama-3.3-70b-versatile"
                resp = _post_with_rate_limit_retry(url, payload, headers)
                if resp.status_code != 200:
                    raise _error(resp)
            else:
                raise _error(resp)
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        return _parse_json(content)
    except requests.RequestException as exc:
        raise AgentError(f"Impossible de joindre Groq : {exc}") from exc


def _parse_json(content: str):
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"[\[{].*[\]}]", content, re.S)
        if match:
            return json.loads(match.group(0))
        raise AgentError("Réponse de l'IA non valide (JSON attendu)")
