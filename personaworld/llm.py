"""LLM client for OpenAI, Anthropic, Google and Groq, plus a replay provider for tests."""

import json
import os
import re
import sys
import time


class LLMClient:
    """Thin wrapper that dispatches to the right SDK."""

    def __init__(self, provider: str, model: str, temperature: float = 0.9):
        self.provider = provider.lower()
        self.model = model
        self.temperature = temperature

        if self.provider == "openai":
            self._init_openai()
        elif self.provider == "anthropic":
            self._init_anthropic()
        elif self.provider == "google":
            self._init_google()
        elif self.provider == "groq":
            self._init_groq()
        elif self.provider == "replay":
            self.responses = []
        else:
            raise ValueError(
                f"Unknown provider '{provider}'. "
                "Choose 'openai', 'anthropic', 'google', or 'groq'."
            )


    def _init_openai(self):
        from openai import OpenAI

        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise EnvironmentError("Set OPENAI_API_KEY environment variable.")
        base_url = os.environ.get("OPENAI_BASE_URL") or None
        if api_key.startswith("elm-") and not base_url:
            base_url = "https://elm.edina.ac.uk/api/v1"
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self.restricted_sampling = False

    def _init_anthropic(self):
        import anthropic

        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise EnvironmentError("Set ANTHROPIC_API_KEY environment variable.")
        self.client = anthropic.Anthropic(api_key=api_key)

    def _init_google(self):
        from google import genai

        api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise EnvironmentError("Set GOOGLE_API_KEY or GEMINI_API_KEY.")
        self.client = genai.Client(api_key=api_key)

    def _init_groq(self):
        from openai import OpenAI

        api_key = os.environ.get("GROQ_API_KEY")
        if not api_key:
            raise EnvironmentError("Set GROQ_API_KEY environment variable.")
        self.client = OpenAI(
            api_key=api_key,
            base_url="https://api.groq.com/openai/v1",
        )


    def generate(self, prompt: str, max_tokens: int = 8192) -> str:
        """Send a prompt and return the text response."""
        return strip_thinking(self._generate(prompt, max_tokens))

    def _generate(self, prompt: str, max_tokens: int = 4096) -> str:
        self.calls = getattr(self, "calls", 0) + 1
        self.chars_in = getattr(self, "chars_in", 0) + len(prompt)
        if self.provider == "replay":
            if not self.responses:
                raise RuntimeError("replay provider has no response left")
            r = self.responses.pop(0)
            return r(prompt) if callable(r) else r
        if self.provider == "openai":
            return self._generate_openai(prompt, max_tokens)
        elif self.provider == "anthropic":
            return self._generate_anthropic(prompt, max_tokens)
        elif self.provider == "google":
            return self._generate_google(prompt, max_tokens)
        elif self.provider == "groq":
            return self._generate_groq(prompt, max_tokens)

    def _generate_openai(self, prompt: str, max_tokens: int) -> str:
        import openai
        messages = [{"role": "user", "content": prompt}]
        for attempt in range(6):
            if self.restricted_sampling:
                kwargs = {"max_completion_tokens": max_tokens}
            else:
                kwargs = {"max_tokens": max_tokens, "temperature": self.temperature}
            try:
                response = self.client.chat.completions.create(model=self.model, messages=messages, **kwargs)
                choice = response.choices[0]
                if choice.finish_reason == "length":
                    print(f"   ⚠️ response cut at {max_tokens} tokens (finish_reason=length): "
                          "raise max_tokens", file=sys.stderr)
                return (choice.message.content or "").strip()
            except openai.BadRequestError as e:
                msg = str(e).lower()
                if not self.restricted_sampling and any(
                        k in msg for k in ("max_tokens", "temperature", "unsupported")):
                    self.restricted_sampling = True
                    continue
                raise
            except (openai.RateLimitError, openai.APIConnectionError, openai.InternalServerError):
                if attempt == 5:
                    raise
                time.sleep(min(60, 5 * 2 ** attempt))
        raise RuntimeError("OpenAI request failed")

    def _generate_anthropic(self, prompt: str, max_tokens: int) -> str:
        message = self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            temperature=self.temperature,
            messages=[{"role": "user", "content": prompt}],
        )
        return message.content[0].text.strip()

    def _generate_google(self, prompt: str, max_tokens: int) -> str:
        from google.genai import types

        response = self.client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=self.temperature,
                max_output_tokens=max_tokens,
            ),
        )
        return response.text.strip()

    def _generate_groq(self, prompt: str, max_tokens: int) -> str:
        """Groq free-tier has a per-minute token limit (TPM). On 413/429 errors, wait and retry instead of failing."""
        from openai import APIStatusError

        max_retries = 5
        for attempt in range(max_retries):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    temperature=self.temperature,
                    max_tokens=min(max_tokens, 8192),
                    messages=[{"role": "user", "content": prompt}],
                )
                return response.choices[0].message.content.strip()

            except APIStatusError as e:
                if e.status_code in (413, 429) and attempt < max_retries - 1:
                    wait = 30 * (attempt + 1)
                    print(f"      ⏳ Groq rate limit hit, waiting {wait}s "
                          f"(attempt {attempt + 1}/{max_retries})...")
                    time.sleep(wait)
                else:
                    raise


def parse_json(text):
    """First JSON object or array in an LLM response (fences and prose tolerated)."""
    text = re.sub(r"^```(?:json)?\s*|\s*```\s*$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON in the response")
    obj, _ = json.JSONDecoder().raw_decode(text[min(starts):])
    return obj


def strip_thinking(text):
    """Remove <think>...</think> blocks that reasoning models put before the answer."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S | re.I)
    if re.match(r"\s*<think>", text, flags=re.I):
        text = text.split("</think>")[-1] if "</think>" in text else ""
    return text.strip()
