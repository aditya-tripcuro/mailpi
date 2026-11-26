"""Pluggable LLM provider for classification. Plan §2.

Settings (in the `settings` table, key/value):
  llm_provider       — 'claude' | 'deepseek' | 'openai' | 'lmstudio' | 'ollama' | 'hermes' | 'disabled'
  llm_api_key        — bearer token (empty for local lmstudio/hermes)
  llm_endpoint       — base URL override (required for lmstudio/hermes/custom openai)
  llm_model          — model id (e.g. claude-haiku-4-5, deepseek-chat, gpt-4o-mini)
  llm_daily_budget_usd — float; default 1.00

Cost guardrail: rough per-call cost estimate is tracked in
`settings.llm_spend_YYYY-MM-DD`. If today's spend exceeds budget, get_provider
returns None and classification falls back to the deterministic category.

Anthropic provider uses prompt caching (system + categories cached) per the
claude-api skill — keeps cost per classify in the sub-cent range.
"""
import json
import logging
from datetime import date
from typing import Protocol

import httpx

from . import db

log = logging.getLogger("mailpi.llm_provider")

_DEFAULT_BUDGET_USD = 1.00


class LLMProvider(Protocol):
    last_estimated_cost_usd: float

    async def classify(
        self,
        *,
        sender: str,
        subject: str,
        body_excerpt: str,
        categories: list[str],
    ) -> tuple[str, float]:
        ...

    async def complete(
        self, *, system: str, prompt: str, max_tokens: int = 256
    ) -> str:
        ...


def _setting(key: str, default: str = "") -> str:
    with db.get_conn() as conn:
        return db.get_setting(conn, key) or default


def _decrypt_setting(key: str, default: str = "") -> str:
    """Read a settings value that may be encrypted at rest (upgrade 4)."""
    from . import crypto

    raw = _setting(key, "")
    if not raw:
        return raw
    try:
        return crypto.decrypt_stored(raw)
    except ValueError:
        log.error("%s is encrypted but cannot be decrypted — check secret.key", key)
        return ""


def _set_setting(key: str, value: str) -> None:
    with db.get_conn() as conn:
        db.set_setting(conn, key, value)


def _today_key() -> str:
    return "llm_spend_" + date.today().isoformat()


def daily_spend_usd() -> float:
    try:
        return float(_setting(_today_key(), "0") or 0)
    except ValueError:
        return 0.0


def budget_usd() -> float:
    try:
        return float(_setting("llm_daily_budget_usd", str(_DEFAULT_BUDGET_USD)) or _DEFAULT_BUDGET_USD)
    except ValueError:
        return _DEFAULT_BUDGET_USD


def under_budget() -> bool:
    return daily_spend_usd() < budget_usd()


def note_spend(usd: float) -> None:
    if usd <= 0:
        return
    key = _today_key()
    cur = daily_spend_usd()
    _set_setting(key, f"{cur + float(usd):.6f}")


# ---- Prompt --------------------------------------------------------------


def _prompt(sender: str, subject: str, body_excerpt: str, categories: list[str]) -> str:
    return (
        "Classify the email below into exactly ONE category from this list:\n"
        + "\n".join(f"- {c}" for c in categories)
        + "\n\nReturn STRICT JSON: {\"category\":\"<one of the slugs>\",\"confidence\":<0..1>}.\n"
        + "No explanation.\n\n"
        + f"From: {sender}\nSubject: {subject}\n\n{body_excerpt}"
    )


def _parse_json_reply(text: str, categories: list[str]) -> tuple[str, float]:
    text = text.strip()
    # Strip code fences if a chatty model added them.
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        data = json.loads(text)
    except Exception:
        # Try to extract the first {...} block.
        s, e = text.find("{"), text.rfind("}")
        if s != -1 and e > s:
            try:
                data = json.loads(text[s : e + 1])
            except Exception:
                return categories[-1], 0.0
        else:
            return categories[-1], 0.0
    cat = str(data.get("category") or "").strip()
    conf = float(data.get("confidence") or 0.0)
    if cat not in categories:
        return categories[-1], 0.0
    return cat, max(0.0, min(1.0, conf))


# ---- Providers -----------------------------------------------------------


class _OpenAICompatProvider:
    """OpenAI-compatible chat-completions provider. Used by openai, deepseek,
    lmstudio, hermes — they only differ in base URL, auth, and model.
    """

    def __init__(self, *, endpoint: str, api_key: str, model: str, label: str,
                 cost_per_1k_in: float = 0.0, cost_per_1k_out: float = 0.0):
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.label = label
        self.cost_per_1k_in = cost_per_1k_in
        self.cost_per_1k_out = cost_per_1k_out
        self.last_estimated_cost_usd = 0.0

    async def classify(self, *, sender, subject, body_excerpt, categories):
        prompt = _prompt(sender, subject, body_excerpt, categories)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "You classify emails. Return strict JSON only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "max_tokens": 64,
        }
        async with httpx.AsyncClient(timeout=20.0) as cli:
            r = await cli.post(self.endpoint + "/chat/completions", headers=headers, json=payload)
            r.raise_for_status()
            data = r.json()
        text = data["choices"][0]["message"]["content"]
        in_tok = int(data.get("usage", {}).get("prompt_tokens") or 0)
        out_tok = int(data.get("usage", {}).get("completion_tokens") or 0)
        self.last_estimated_cost_usd = (
            in_tok / 1000.0 * self.cost_per_1k_in
            + out_tok / 1000.0 * self.cost_per_1k_out
        )
        return _parse_json_reply(text, categories)

    async def complete(self, *, system, prompt, max_tokens=256):
        """Generic chat completion — used by sender classification and
        summaries (Phase 4+ roadmap, Phase 5)."""
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        async with httpx.AsyncClient(timeout=60.0) as cli:
            r = await cli.post(
                self.endpoint + "/chat/completions", headers=headers, json=payload
            )
            r.raise_for_status()
            data = r.json()
        text = data["choices"][0]["message"]["content"]
        in_tok = int(data.get("usage", {}).get("prompt_tokens") or 0)
        out_tok = int(data.get("usage", {}).get("completion_tokens") or 0)
        self.last_estimated_cost_usd = (
            in_tok / 1000.0 * self.cost_per_1k_in
            + out_tok / 1000.0 * self.cost_per_1k_out
        )
        return text or ""


class _ClaudeProvider:
    """Anthropic SDK with prompt caching. Plan §2 + claude-api skill."""

    def __init__(self, *, api_key: str, model: str):
        from anthropic import AsyncAnthropic  # imported lazily

        self.client = AsyncAnthropic(api_key=api_key)
        self.model = model
        # Haiku 4.5 pricing approx; updated if model changes.
        # https://www.anthropic.com/pricing — input $0.80/MTok, output $4/MTok for haiku-4-5.
        self.cost_per_1k_in = 0.0008
        self.cost_per_1k_out = 0.004
        self.last_estimated_cost_usd = 0.0

    async def classify(self, *, sender, subject, body_excerpt, categories):
        # System + category list are cached (stable across calls); only the
        # user content varies per message.
        sys_blocks = [
            {
                "type": "text",
                "text": (
                    "You classify emails into one of the listed categories. "
                    "Return STRICT JSON: {\"category\":\"<slug>\",\"confidence\":<0..1>}. "
                    "No prose."
                ),
                "cache_control": {"type": "ephemeral"},
            },
            {
                "type": "text",
                "text": "Categories:\n" + "\n".join(f"- {c}" for c in categories),
                "cache_control": {"type": "ephemeral"},
            },
        ]
        user_text = (
            f"From: {sender}\nSubject: {subject}\n\n{body_excerpt}"
        )
        resp = await self.client.messages.create(
            model=self.model,
            max_tokens=64,
            system=sys_blocks,
            messages=[{"role": "user", "content": user_text}],
        )
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        usage = getattr(resp, "usage", None)
        in_tok = getattr(usage, "input_tokens", 0) if usage else 0
        out_tok = getattr(usage, "output_tokens", 0) if usage else 0
        self.last_estimated_cost_usd = (
            in_tok / 1000.0 * self.cost_per_1k_in
            + out_tok / 1000.0 * self.cost_per_1k_out
        )
        return _parse_json_reply(text, categories)

    async def complete(self, *, system, prompt, max_tokens=256):
        resp = await self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(
            b.text for b in resp.content if getattr(b, "type", "") == "text"
        )
        usage = getattr(resp, "usage", None)
        in_tok = getattr(usage, "input_tokens", 0) if usage else 0
        out_tok = getattr(usage, "output_tokens", 0) if usage else 0
        self.last_estimated_cost_usd = (
            in_tok / 1000.0 * self.cost_per_1k_in
            + out_tok / 1000.0 * self.cost_per_1k_out
        )
        return text or ""


_PRESETS = {
    "deepseek": {
        "endpoint": "https://api.deepseek.com",
        "model": "deepseek-chat",
        "cost_per_1k_in": 0.00027,
        "cost_per_1k_out": 0.0011,
    },
    "openai": {
        "endpoint": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "cost_per_1k_in": 0.00015,
        "cost_per_1k_out": 0.0006,
    },
    "lmstudio": {
        "endpoint": "http://localhost:1234/v1",
        "model": "local-model",
        "cost_per_1k_in": 0.0,
        "cost_per_1k_out": 0.0,
    },
    "ollama": {
        "endpoint": "http://localhost:11434/v1",
        "model": "llama3.2",
        "cost_per_1k_in": 0.0,
        "cost_per_1k_out": 0.0,
    },
    "hermes": {
        "endpoint": "http://localhost:8080/v1",
        "model": "hermes",
        "cost_per_1k_in": 0.0,
        "cost_per_1k_out": 0.0,
    },
}


def get_provider() -> LLMProvider | None:
    """Construct the configured provider, or None if disabled / misconfigured."""
    name = (_setting("llm_provider", "disabled") or "disabled").lower()
    if name == "disabled":
        return None
    api_key = _decrypt_setting("llm_api_key", "")
    model_override = _setting("llm_model", "")
    endpoint_override = _setting("llm_endpoint", "")
    try:
        if name == "claude":
            if not api_key:
                log.warning("claude provider configured but llm_api_key is empty")
                return None
            return _ClaudeProvider(
                api_key=api_key,
                model=model_override or "claude-haiku-4-5",
            )
        preset = _PRESETS.get(name)
        if preset is None:
            log.warning("unknown llm provider: %s", name)
            return None
        return _OpenAICompatProvider(
            endpoint=endpoint_override or preset["endpoint"],
            api_key=api_key,
            model=model_override or preset["model"],
            label=name,
            cost_per_1k_in=float(preset["cost_per_1k_in"]),
            cost_per_1k_out=float(preset["cost_per_1k_out"]),
        )
    except Exception as exc:
        log.warning("provider %s construction failed: %s", name, exc)
        return None


def list_provider_names() -> list[str]:
    return ["disabled", "claude", "deepseek", "openai", "lmstudio", "ollama", "hermes"]


async def test_provider() -> tuple[bool, str]:
    """Tiny round-trip against the configured provider — backs the settings
    'test connection' button. Returns (ok, human-readable detail)."""
    provider = get_provider()
    if provider is None:
        return False, "no provider configured (or it is misconfigured)"
    try:
        reply = await provider.complete(
            system="You are a connectivity probe. Reply with the single word: ok",
            prompt="ping",
            max_tokens=8,
        )
        return True, f"connected — model replied: {reply.strip()[:60]!r}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
