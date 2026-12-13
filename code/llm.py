"""Small provider-agnostic LLM client (Anthropic, OpenAI or Gemini) with caching and token tracking.

Set ONE of these environment variables before running:
  ANTHROPIC_API_KEY   (default model: claude-haiku-5-5)
  OPENAI_API_KEY      (default model: gpt-4o-mini)
  GEMINI_API_KEY      (default model: gemini-2.5-flash)
Optional: LLM_PROVIDER=anthropic|openai|gemini and LLM_MODEL=<model name>.
"""
import hashlib
import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path

CACHE_DIR = Path(__file__).resolve().parent / ".cache"
CACHE_DIR.mkdir(exist_ok=True)

DEFAULT_MODELS = {
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
}
# USD per million tokens (input, output); edit to match your provider's price sheet.
PRICES = {
    "anthropic": (1.0, 5.0),
    "openai": (0.15, 0.60),
    "gemini": (0.30, 2.50),
}


class LLM:
    def __init__(self):
        self.provider = os.getenv("LLM_PROVIDER")
        if not self.provider:
            if os.getenv("ANTHROPIC_API_KEY"):
                self.provider = "anthropic"
            elif os.getenv("OPENAI_API_KEY"):
                self.provider = "openai"
            elif os.getenv("GEMINI_API_KEY"):
                self.provider = "gemini"
        self.model = os.getenv("LLM_MODEL") or DEFAULT_MODELS.get(self.provider or "", "")
        self.lock = threading.Lock()
        self.usage = {"calls": 0, "cached_calls": 0, "input_tokens": 0, "output_tokens": 0, "errors": 0}

    @property
    def available(self):
        return bool(self.provider)

    def _post(self, url, payload, headers):
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())

    def _call(self, system, prompt, max_tokens):
        if self.provider == "anthropic":
            d = self._post(
                "https://api.anthropic.com/v1/messages",
                {"model": self.model, "max_tokens": max_tokens, "system": system,
                 "messages": [{"role": "user", "content": prompt}]},
                {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
            )
            text = "".join(b.get("text", "") for b in d.get("content", []))
            u = d.get("usage", {})
            return text, u.get("input_tokens", 0), u.get("output_tokens", 0)
        if self.provider == "openai":
            d = self._post(
                "https://api.openai.com/v1/chat/completions",
                {"model": self.model, "max_tokens": max_tokens, "response_format": {"type": "json_object"},
                 "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]},
                {"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"], "Content-Type": "application/json"},
            )
            u = d.get("usage", {})
            return d["choices"][0]["message"]["content"], u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
        if self.provider == "gemini":
            url = (f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
                   f"?key={os.environ['GEMINI_API_KEY']}")
            d = self._post(
                url,
                {"systemInstruction": {"parts": [{"text": system}]},
                 "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                 "generationConfig": {"maxOutputTokens": max_tokens, "responseMimeType": "application/json"}},
                {"Content-Type": "application/json"},
            )
            text = "".join(p.get("text", "") for p in d["candidates"][0]["content"]["parts"])
            u = d.get("usageMetadata", {})
            return text, u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0)
        raise RuntimeError("No LLM provider configured")

    def json(self, system, prompt, max_tokens=1200):
        """Return a parsed JSON object, or None when no provider is set or the call fails."""
        if not self.available:
            return None
        key = hashlib.sha256(f"{self.provider}|{self.model}|{system}|{prompt}".encode()).hexdigest()
        cache_file = CACHE_DIR / f"{key}.json"
        if cache_file.exists():
            with self.lock:
                self.usage["cached_calls"] += 1
            return json.loads(cache_file.read_text(encoding="utf-8"))
        for attempt in range(3):
            try:
                text, tin, tout = self._call(system, prompt, max_tokens)
                with self.lock:
                    self.usage["calls"] += 1
                    self.usage["input_tokens"] += tin
                    self.usage["output_tokens"] += tout
                m = re.search(r"\{.*\}", text, re.S)
                obj = json.loads(m.group(0)) if m else None
                if obj is not None:
                    cache_file.write_text(json.dumps(obj), encoding="utf-8")
                return obj
            except Exception:  # network, rate limit or bad JSON
                time.sleep(2 * (attempt + 1))
        with self.lock:
            self.usage["errors"] += 1
        return None

    def cost_usd(self):
        pin, pout = PRICES.get(self.provider or "", (0, 0))
        return self.usage["input_tokens"] / 1e6 * pin + self.usage["output_tokens"] / 1e6 * pout
