"""Ollama client for local LLM inference.

Fixed endpoint, model, and parameters per spec.
Structured JSON output with Pydantic validation.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.config import get_config
from agent.models import Action, ModelOutput, RiskLevel
from agent.logging_config import get_logger

_logger = get_logger("ollama")


class OllamaResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    response: str
    done: bool


def call_ollama(
    prompt: str,
    max_retries: int = 1,
) -> ModelOutput | None:
    """Call Ollama with structured JSON output. Returns ModelOutput or None on failure."""
    config = get_config().ollama

    url = f"{config.host.rstrip('/')}/api/generate"
    payload = {
        "model": config.model,
        "prompt": prompt,
        "stream": config.stream,
        "think": config.think,
        "options": {
            "temperature": config.temperature,
            "top_p": config.top_p,
            "num_ctx": config.num_ctx,
            "num_predict": config.max_tokens,
        },
        "format": "json",
    }

    last_error = None
    retry_instruction = ""
    for attempt in range(1, max_retries + 2):
        try:
            request_payload = {
                **payload,
                "prompt": prompt + retry_instruction,
                "options": dict(payload["options"]),
            }
            if retry_instruction:
                request_payload["options"]["temperature"] = min(
                    config.temperature,
                    0.1,
                )

            start = time.monotonic()
            with httpx.Client(timeout=config.timeout_seconds) as client:
                response = client.post(url, json=request_payload)
                response.raise_for_status()
                data = response.json()
            elapsed = time.monotonic() - start
            _logger.debug(
                "Ollama call completed in %.2fs (attempt %d)", elapsed, attempt
            )

            if data.get("done_reason") == "length":
                _logger.warning(
                    "Ollama response was truncated by the generation limit "
                    "(attempt %d)",
                    attempt,
                )
                last_error = "truncated_response"
                retry_instruction = (
                    "\n\n[RETRY CORRECTION]\n"
                    "The previous output was truncated. Return exactly one complete "
                    "JSON object. Keep reply under 800 characters, keep code concise, "
                    "and ensure all JSON strings are properly closed."
                )
                continue

            raw = data.get("response", "").strip()
            if not raw:
                _logger.warning("Empty response from Ollama (attempt %d)", attempt)
                last_error = "empty_response"
                continue

            return _parse_model_output(raw)

        except httpx.TimeoutException:
            _logger.warning("Ollama timeout (attempt %d)", attempt)
            last_error = "timeout"
        except httpx.HTTPStatusError as exc:
            _logger.warning(
                "Ollama HTTP %d (attempt %d): %s",
                exc.response.status_code,
                attempt,
                exc.response.text[:200],
            )
            last_error = f"http_{exc.response.status_code}"
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            _logger.warning("Ollama parse error (attempt %d): %s", attempt, exc)
            last_error = "parse_error"
            retry_instruction = (
                "\n\n[RETRY CORRECTION]\n"
                "The previous output was invalid JSON. Return exactly one complete "
                "JSON object. Keep reply under 800 characters, keep code concise, "
                "and ensure newlines and quotes inside reply are JSON-escaped."
            )
        except Exception as exc:
            _logger.warning("Ollama unexpected error (attempt %d): %s", attempt, exc)
            last_error = "unexpected"

    _logger.error("Ollama failed after retries: %s", last_error)
    return None


def _parse_model_output(raw: str) -> ModelOutput:
    """Parse and validate model output. Raises on invalid JSON or schema violation."""
    # Extract JSON from possible markdown code block
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned).strip()

    data = json.loads(cleaned)
    return ModelOutput(**data)


def check_ollama_available() -> bool:
    """Check if Ollama service is reachable and model is available."""
    config = get_config().ollama
    try:
        with httpx.Client(timeout=5.0) as client:
            # Check service
            resp = client.get(f"{config.host.rstrip('/')}/api/tags")
            resp.raise_for_status()
            tags = resp.json()
            models = [m.get("name", "") for m in tags.get("models", [])]
            if config.model not in models:
                _logger.error(
                    "Model '%s' not found. Available: %s. Run: ollama pull %s",
                    config.model,
                    ", ".join(models) or "none",
                    config.model,
                )
                return False
        return True
    except Exception as exc:
        _logger.error("Ollama not available: %s", exc)
        return False
