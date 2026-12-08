"""Client OpenRouter (SDK OpenAI) + helper d'appel JSON validé Pydantic."""
from __future__ import annotations

import json
import re
from typing import Type, TypeVar

from openai import OpenAI
from pydantic import BaseModel, ValidationError

import config

_client: OpenAI | None = None
T = TypeVar("T", bound=BaseModel)

_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def _strip_fences(raw: str) -> str:
    """Retire un éventuel bloc ```json ... ``` (certains modèles n'honorent pas
    strictement response_format)."""
    s = (raw or "").strip()
    m = _FENCE.match(s)
    return m.group(1).strip() if m else s


def client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(
            base_url=config.OPENROUTER_BASE_URL,
            api_key=config.require("OPENROUTER_API_KEY", config.OPENROUTER_API_KEY),
            default_headers={
                # Attribution OpenRouter (facultatif mais recommandé).
                "HTTP-Referer": "https://le-declic.ghost.io",
                "X-Title": "Newsletter BRVM",
            },
        )
    return _client


# Raison de fin du dernier appel texte ("stop", "length", "error"…) — diagnostic des
# sorties invalides (troncature, erreur fournisseur renvoyée en 200 avec contenu vide).
last_finish_reason: str | None = None
# Consommation du dernier appel texte (tokens entrée/sortie/réflexion, coût) — pour les logs.
last_usage = None


def _fixed_sampling(model: str) -> bool:
    """Modèles Claude récents (Sonnet/Opus/Haiku 5.x, Fable) : ils refusent toute
    température non par défaut (erreur 400) et réfléchissent avant de répondre —
    on règle alors la profondeur de réflexion (effort) au lieu de la température."""
    return model.startswith(config.FIXED_SAMPLING_MODEL_PREFIXES)


def _sampling_kwargs(model: str, temperature: float, reasoning_effort: str | None) -> dict:
    body = {"usage": {"include": True}}  # OpenRouter renvoie le coût réel dans usage.cost
    if not _fixed_sampling(model):
        return {"temperature": temperature, "extra_body": body}
    if reasoning_effort:
        # Paramètre unifié OpenRouter : réflexion réduite = moins de tokens facturés.
        body["reasoning"] = {"effort": reasoning_effort}
    return {"extra_body": body}


def complete_text(model: str, system: str, user: str, temperature: float = 0.7,
                  max_tokens: int = 16000, reasoning_effort: str | None = None) -> str:
    """Appel texte libre (utilisé pour la rédaction HTML).

    max_tokens explicite : un numéro complet fait ~6k tokens ; sans plafond fixé,
    certains fournisseurs OpenRouter appliquent un défaut bas qui tronque le HTML.
    `temperature` est ignorée et `reasoning_effort` appliqué pour les modèles Claude 5.x."""
    global last_finish_reason, last_usage
    resp = client().chat.completions.create(
        model=model,
        max_tokens=max_tokens,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        **_sampling_kwargs(model, temperature, reasoning_effort),
    )
    last_usage = getattr(resp, "usage", None)
    if not resp.choices:  # erreur fournisseur renvoyée sans choix
        last_finish_reason = "no_choices"
        return ""
    last_finish_reason = resp.choices[0].finish_reason
    return resp.choices[0].message.content or ""


def complete_json(
    model: str,
    system: str,
    user: str,
    schema: Type[T],
    temperature: float = 0.2,
    retries: int = 2,
) -> T:
    """Appel structuré : force un objet JSON, valide contre `schema`.

    Réessaie en réinjectant l'erreur de parsing/validation dans le prompt.
    """
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    last_err = ""
    for attempt in range(retries + 1):
        resp = client().chat.completions.create(
            model=model,
            response_format={"type": "json_object"},
            messages=messages,
            **_sampling_kwargs(model, temperature, None),
        )
        raw = _strip_fences(resp.choices[0].message.content or "")
        try:
            return schema.model_validate_json(raw)
        except (ValidationError, json.JSONDecodeError) as e:
            last_err = str(e)
            messages.append({"role": "assistant", "content": raw})
            messages.append({
                "role": "user",
                "content": (
                    f"La réponse précédente est invalide : {last_err}\n"
                    f"Renvoie UNIQUEMENT un objet JSON conforme au schéma demandé, "
                    f"sans texte autour."
                ),
            })
    raise RuntimeError(f"Sortie JSON invalide après {retries + 1} tentatives : {last_err}")
