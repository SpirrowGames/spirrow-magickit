"""Adapter for Lexora LLM service."""

from typing import Any

import httpx

from magickit.adapters.base import BaseAdapter
from magickit.utils.logging import get_logger

logger = get_logger(__name__)


class LexoraAdapter(BaseAdapter):
    """Adapter for Lexora LLM service.

    Provides methods for text generation and LLM-based operations.
    """

    async def health_check(self) -> bool:
        """Check if Lexora service is healthy.

        Returns:
            True if the service is healthy, False otherwise.
        """
        try:
            response = await self._get("/health")
            return response.status_code == 200
        except httpx.HTTPError as e:
            logger.warning("Lexora health check failed", error=str(e))
            return False

    async def generate(
        self,
        prompt: str,
        max_tokens: int = 1000,
        temperature: float = 0.7,
        model: str = "medium",
        **kwargs: Any,
    ) -> str:
        """Generate text using the LLM.

        Args:
            prompt: Input prompt for generation.
            max_tokens: Maximum tokens to generate.
            temperature: Sampling temperature (0.0-1.0).
            model: Tier name (light/medium/heavy) or model name.
            **kwargs: Additional generation parameters.

        Returns:
            Generated text.

        Raises:
            httpx.HTTPError: If the request fails.
        """
        # Use OpenAI-compatible /v1/completions endpoint
        payload = {
            "model": model,
            "prompt": prompt,
            "max_tokens": max_tokens,
            "temperature": temperature,
            **kwargs,
        }

        logger.info("Generating text", prompt_length=len(prompt), max_tokens=max_tokens, model=model)
        response = await self._post("/v1/completions", json=payload)
        result = response.json()

        # OpenAI format: {"choices": [{"text": "..."}]}
        choices = result.get("choices", [])
        if choices:
            return choices[0].get("text", "")
        return ""

    async def chat(
        self,
        messages: list[dict[str, str]],
        max_tokens: int = 1000,
        temperature: float = 0.7,
        model: str = "medium",
        **kwargs: Any,
    ) -> str:
        """Chat with the LLM using message format.

        Args:
            messages: List of chat messages with 'role' and 'content'.
            max_tokens: Maximum tokens to generate.
            temperature: Sampling temperature (0.0-1.0).
            model: Tier name (light/medium/heavy) or model name.
            **kwargs: Additional chat parameters.

        Returns:
            Assistant response text.

        Raises:
            httpx.HTTPError: If the request fails.
        """
        # Use OpenAI-compatible /v1/chat/completions endpoint
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            **kwargs,
        }

        logger.info("Chat request", message_count=len(messages), max_tokens=max_tokens, model=model)
        response = await self._post("/v1/chat/completions", json=payload)
        result = response.json()

        # OpenAI format: {"choices": [{"message": {"content": "..."}}]}
        choices = result.get("choices", [])
        if choices:
            message = choices[0].get("message", {})
            return message.get("content", "")
        return ""

    async def chat_with_served_model(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        max_tokens: int = 4000,
        temperature: float = 0.0,
    ) -> tuple[str, str | None]:
        """``chat`` と同じ呼び出しで、本文と応答の ``model`` を返す (``model`` が無ければ None)。

        spirrow-lexora 57727e2 では、この ``model`` は Lexora が backend に送った名前
        (vllm は ``backends/vllm.py:590`` で応答をそのまま返し、anthropic は
        ``backends/anthropic.py:287`` で送った名前を書く)。応答した上流の自己申告ではない。
        """
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        response = await self._post("/v1/chat/completions", json=payload)
        result = response.json()
        served = result.get("model")
        choices = result.get("choices", [])
        text = choices[0].get("message", {}).get("content", "") if choices else ""
        return text or "", served if isinstance(served, str) else None

    async def analyze_intent(
        self,
        query: str,
        context: str = "",
    ) -> dict[str, Any]:
        """Analyze the intent of a query.

        Args:
            query: User query to analyze.
            context: Additional context.

        Returns:
            Intent analysis result with 'intent', 'entities', and 'confidence'.

        Raises:
            httpx.HTTPError: If the request fails.
        """
        payload = {
            "query": query,
            "context": context,
        }

        logger.info("Analyzing intent", query_length=len(query))
        response = await self._post("/analyze/intent", json=payload)

        return response.json()

    async def get_model_capabilities(self) -> dict[str, Any]:
        """Get all available models and their capabilities from Lexora.

        Returns:
            Dict with models, available_capabilities, and default_model_for_unknown_task.

        Raises:
            httpx.HTTPError: If the request fails.
        """
        logger.info("Fetching model capabilities")
        response = await self._get("/v1/models/capabilities")
        return response.json()

    async def classify_task(self, task_description: str) -> dict[str, Any]:
        """Classify a task and get recommended model using LLM.

        Args:
            task_description: The task to classify.

        Returns:
            Dict with recommended_model, task_type, confidence, reasoning, alternatives.

        Raises:
            httpx.HTTPError: If the request fails.
        """
        payload = {"task_description": task_description}

        logger.info("Classifying task", task_length=len(task_description))
        response = await self._post("/v1/classify-task", json=payload)
        return response.json()
