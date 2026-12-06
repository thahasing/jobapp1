"""One interface for every AI provider. Set ANY of these keys and the app uses it:

  GEMINI_API_KEY     Google Gemini (free tier at aistudio.google.com)    <- recommended, free
  GROQ_API_KEY       Groq, open models (free tier at console.groq.com)
  ANTHROPIC_API_KEY  Claude (paid, best quality)

Several set? Order is LLM_PROVIDER (if set), then gemini -> groq -> anthropic; if one fails
(quota, outage) the next one is tried. If all fail, callers fall back to rule-based mode.
"""
import os
import time

import httpx

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

# Model names change often; we try the configured one first, then fall back down this list on "model not found".
GEMINI_MODELS = [m for m in [os.getenv("GEMINI_MODEL")] if m] + ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-2.5-flash", "gemini-2.0-flash"]
GROQ_MODELS = [m for m in [os.getenv("GROQ_MODEL")] if m] + ["llama-3.3-70b-versatile", "openai/gpt-oss-120b", "llama-3.1-8b-instant"]

_good_model: dict[str, str] = {}
LAST = {"provider": "", "model": ""}


class AIError(Exception):
    pass


def providers() -> list[str]:
    have = {"gemini": bool(os.getenv("GEMINI_API_KEY")), "groq": bool(os.getenv("GROQ_API_KEY")),
            "anthropic": bool(os.getenv("ANTHROPIC_API_KEY"))}
    order = ["gemini", "groq", "anthropic"]
    pref = (os.getenv("LLM_PROVIDER") or "").lower()
    if pref in order:
        order.remove(pref)
        order.insert(0, pref)
    return [p for p in order if have[p]]


def available() -> bool:
    return bool(providers())


def _openai_compat(url: str, key: str, models: list[str], name: str, prompt: str, max_tokens: int) -> str:
    tried = []
    for model in ([_good_model[name]] if name in _good_model else []) + [m for m in models if m != _good_model.get(name)]:
        for attempt in range(3):
            r = httpx.post(url, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                           json={"model": model, "max_tokens": max_tokens, "temperature": 0.3,
                                 "messages": [{"role": "user", "content": prompt}]}, timeout=120)
            if r.status_code == 429 and attempt < 2:   # free tiers have tight per-minute limits: back off and retry
                time.sleep(4 * (attempt + 1))
                continue
            break
        if r.status_code == 200:
            _good_model[name] = model
            LAST.update(provider=name, model=model)
            msg = r.json()["choices"][0]["message"]
            return msg.get("content") or ""
        body = r.text[:300]
        if r.status_code in (401, 403):
            raise AIError(f"{name}: {r.status_code} invalid API key ({body})")
        if r.status_code == 404 or "not found" in body.lower() or "does not exist" in body.lower() or "decommissioned" in body.lower():
            tried.append(model)
            continue                                    # try the next model name
        raise AIError(f"{name}: {r.status_code} {body}")
    raise AIError(f"{name}: no available model (tried {', '.join(tried)}); set {name.upper()}_MODEL")


def _anthropic(prompt: str, max_tokens: int) -> str:
    import anthropic
    model = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
    c = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    msg = c.messages.create(model=model, max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}])
    LAST.update(provider="anthropic", model=model)
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def text(prompt: str, max_tokens: int = 4000) -> str:
    """Returns the model's reply. Tries each configured provider in order; raises AIError if all fail."""
    errors = []
    for p in providers():
        try:
            if p == "gemini":
                return _openai_compat(GEMINI_URL, os.getenv("GEMINI_API_KEY"), GEMINI_MODELS, "gemini", prompt, max_tokens)
            if p == "groq":
                return _openai_compat(GROQ_URL, os.getenv("GROQ_API_KEY"), GROQ_MODELS, "groq", prompt, max_tokens)
            if p == "anthropic":
                return _anthropic(prompt, max_tokens)
        except Exception as e:
            errors.append(f"{p}: {str(e)[:200]}")
            print("AI provider failed:", errors[-1])
    raise AIError(" | ".join(errors) or "no AI provider configured")
