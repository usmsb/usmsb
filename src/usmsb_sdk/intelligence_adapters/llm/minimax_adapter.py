"""
MiniMax LLM Adapter

Implementation of the ILLMAdapter interface for MiniMax M2.5 models.
Uses httpx to call MiniMax API directly with proper Authorization header.
"""

import asyncio
import json
import logging
import math
import os
from typing import Any

import httpx

from usmsb_sdk.intelligence_adapters.base import (
    ILLMAdapter,
    IntelligenceSourceConfig,
    IntelligenceSourceStatus,
    IntelligenceSourceType,
)
from usmsb_sdk.llm_telemetry import (
    LLMTraceContext,
    LLMUsage,
    platform_observation_context,
    resolve_llm_context,
)

logger = logging.getLogger(__name__)


class MiniMaxAdapter(ILLMAdapter):
    """
    MiniMax LLM Adapter.

    Provides integration with MiniMax M2.5 models through Anthropic-compatible API.
    Uses httpx directly for proper Bearer token authentication.
    """

    DEFAULT_MODEL = "MiniMax-M2.7-highspeed"
    DEFAULT_EMBEDDING_MODEL = "embo-01"
    DEFAULT_MAX_TOKENS = 4096
    DEFAULT_TEMPERATURE = 0.7
    EMBEDDING_BASE_URL = "https://api.minimaxi.com"

    # MiniMax 有两个 API 端点：
    # - Anthropic 兼容: https://api.minimaxi.com/anthropic (工具调用有问题，报错 2013)
    # - OpenAI 兼容: https://api.minimaxi.com/v1 (工具调用正常)
    # 默认使用 OpenAI 兼容端点
    OPENAI_COMPAT_BASE_URL = "https://api.minimaxi.com/v1"

    def __init__(self, config: IntelligenceSourceConfig | None = None):
        """
        Initialize MiniMax adapter.

        Args:
            config: Configuration for the adapter. If None, uses environment variables.

        Note:
            使用 OpenAI 兼容端点 (https://api.minimaxi.com/v1) 而不是 Anthropic 端点，
            因为 Anthropic 端点的工具调用功能存在问题 (错误代码 2013)。
        """
        if config is None:
            config = IntelligenceSourceConfig(
                name="minimax",
                type=IntelligenceSourceType.LLM,
                api_key=os.getenv("MINIMAX_API_KEY"),
                model=os.getenv("MINIMAX_MODEL", self.DEFAULT_MODEL),
                extra_params={
                    "base_url": os.getenv("MINIMAX_BASE_URL", self.OPENAI_COMPAT_BASE_URL),
                },
            )

        super().__init__(config)

        self.model = config.model or self.DEFAULT_MODEL
        self.embedding_model = config.extra_params.get(
            "embedding_model", self.DEFAULT_EMBEDDING_MODEL
        )
        self.max_tokens = config.extra_params.get("max_tokens", self.DEFAULT_MAX_TOKENS)
        self.temperature = config.extra_params.get("temperature", self.DEFAULT_TEMPERATURE)
        self.base_url = config.extra_params.get("base_url", self.OPENAI_COMPAT_BASE_URL)
        self.chat_path = os.getenv("MINIMAX_CHAT_PATH", "/text/chatcompletion_v2")
        self.reasoning_split = config.extra_params.get("reasoning_split")
        self.service_tier = config.extra_params.get("service_tier")
        self.embedding_api_key = config.extra_params.get(
            "embedding_api_key", os.getenv("MINIMAX_EMBEDDING_API_KEY")
        )
        if not self.embedding_api_key and self.base_url.rstrip("/") == self.OPENAI_COMPAT_BASE_URL:
            self.embedding_api_key = config.api_key

        self._client: httpx.AsyncClient | None = None
        self._embedding_client: httpx.AsyncClient | None = None

    async def initialize(self) -> bool:
        """Initialize the MiniMax client."""
        if not self.config.api_key:
            logger.error("MiniMax API key not provided")
            self.status = IntelligenceSourceStatus.ERROR
            return False

        try:
            # Create httpx client with proper Bearer token authentication
            # MiniMax requires Authorization: Bearer {api_key}
            # 增加超时时间以避免连接断开
            # 注意：trust_env=False 用于避免代理环境变量干扰
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={
                    "Authorization": f"Bearer {self.config.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=httpx.Timeout(300.0, connect=30.0),  # 增加到5分钟超时，30秒连接超时
                trust_env=False,  # 禁用环境变量代理，避免连接问题
            )

            # Create embedding client for MiniMax embedding API (uses separate key if configured)
            if self.embedding_api_key:
                self._embedding_client = httpx.AsyncClient(
                    base_url=self.EMBEDDING_BASE_URL,
                    headers={
                        "Authorization": f"Bearer {self.embedding_api_key}",
                        "Content-Type": "application/json",
                    },
                    timeout=httpx.Timeout(60.0, connect=10.0),
                    trust_env=False,
                )

            self.status = IntelligenceSourceStatus.READY
            logger.info(f"MiniMax adapter initialized with model {self.model} using Bearer auth")
            return True
        except Exception as e:
            logger.error(f"Failed to initialize MiniMax adapter: {e}")
            self.status = IntelligenceSourceStatus.ERROR
            return False

    async def shutdown(self):
        """Shutdown the MiniMax client."""
        if self._client:
            await self._client.aclose()
        if self._embedding_client:
            await self._embedding_client.aclose()
        self._client = None
        self._embedding_client = None
        self.status = IntelligenceSourceStatus.SHUTDOWN
        logger.info("MiniMax adapter shutdown complete")

    async def health_check(self) -> bool:
        """Check if MiniMax API is available."""
        if not self._client:
            return False
        probe_context = platform_observation_context(
            provider="minimax",
            operation="health_check.chat",
            default=self.invocation_recorder.default_context,
        )
        try:
            response = await self._raw_chat_request(
                messages=[{"role": "user", "content": "Hi"}],
                max_tokens=1,
                trace_context=probe_context,
                operation="health_check.chat",
            )
            if response is None:
                raise RuntimeError("MiniMax health check returned no response")
        except asyncio.CancelledError as error:
            self.invocation_recorder.task_terminal(
                context=probe_context,
                status="cancelled",
                error=error,
            )
            raise
        except Exception as e:
            self.invocation_recorder.task_terminal(
                context=probe_context,
                status="failed",
                error=e,
            )
            logger.warning(f"MiniMax API not available: {e}")
            return False
        self.invocation_recorder.task_terminal(
            context=probe_context,
            status="completed",
        )
        return True

    async def _raw_chat_request(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int | None = None,
        temperature: float | None = None,
        system: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        reasoning_split: bool | None = None,
        service_tier: str | None = None,
        trace_context: LLMTraceContext | dict[str, Any] | None = None,
        billing_context: dict[str, Any] | None = None,
        operation: str = "chat.completions",
        **extra_payload: Any,
    ) -> dict[str, Any]:
        """
        Make a raw chat request to MiniMax API.

        使用 OpenAI 兼容端点 /v1/text/chatcompletion_v2 进行请求，
        因为 Anthropic 兼容端点的工具调用功能存在问题 (错误代码 2013)。
        """
        if not self._client:
            await self.initialize()

        if not self._client:
            raise RuntimeError("MiniMax client not initialized")

        # 构建 OpenAI 兼容格式的 payload
        payload = {
            "model": self.model,
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": temperature if temperature is not None else self.temperature,
            "messages": messages,
        }
        effective_reasoning_split = self.reasoning_split if reasoning_split is None else reasoning_split
        effective_service_tier = self.service_tier if service_tier is None else service_tier
        if effective_reasoning_split is not None:
            payload["reasoning_split"] = bool(effective_reasoning_split)
        if effective_service_tier:
            payload["service_tier"] = effective_service_tier
        for key, value in extra_payload.items():
            if value is not None and key not in payload:
                payload[key] = value

        # 添加系统消息（如果有）
        if system:
            # 在 OpenAI 格式中，系统消息放在 messages 数组的开头
            payload["messages"] = [{"role": "system", "content": system}] + messages

        if tools:
            payload["tools"] = tools
            # Request content and tool schemas are captured by the controlled
            # artifact recorder.  Application logs must only contain bounded
            # metadata so user prompts and tool arguments cannot bypass Trace
            # RBAC/redaction controls.
            logger.debug("MiniMax API request includes %d tools", len(tools))

        call_context = resolve_llm_context(
            trace_context,
            default=self.invocation_recorder.default_context,
        )
        if billing_context:
            call_context = call_context.with_updates(billing=billing_context)
        call_context = call_context.for_logical_call(operation=operation)

        # Paid creation calls are deliberately single-shot.  A timeout or
        # transport/provider error is ambiguous (the provider may already have
        # accepted and billed the request), so retrying here can duplicate cost
        # and output.  Only a new explicit upper-layer invocation may call again.
        attempt_id = self.invocation_recorder.requested(
            provider="minimax",
            model=str(payload.get("model") or self.model),
            operation=operation,
            request_payload=payload,
            context=call_context,
            metadata={"transport_retry_index": 0, "retry_policy": "single_shot"},
        )
        raw_response: dict[str, Any] | None = None
        http_status: int | None = None
        try:
            response = await self._client.post(self.chat_path, json=payload)
            http_status = response.status_code

            logger.info("MiniMax status_code: %s", response.status_code)

            raw_response = response.json()
            response.raise_for_status()

            base_resp = raw_response.get("base_resp")
            if (base_resp is not None or self.chat_path == "/text/chatcompletion_v2") and (
                base_resp or {}
            ).get("status_code") != 0:
                error_msg = (base_resp or {}).get("status_msg", "Unknown error")
                logger.error(f"MiniMax API error: {error_msg}")
                raise RuntimeError(f"MiniMax API error: {error_msg}")
            if self.chat_path == "/chat/completions" and not isinstance(raw_response.get("choices"), list):
                raise RuntimeError("Compatible chat endpoint returned no choices")

            self.invocation_recorder.completed(
                attempt_id,
                response_payload=raw_response,
                usage=LLMUsage.from_value(raw_response),
                http_status=http_status,
                metadata={"transport_retry_index": 0, "retry_policy": "single_shot"},
            )
            return raw_response
        except BaseException as error:
            self.invocation_recorder.failed(
                attempt_id,
                error,
                response_payload=raw_response,
                usage=LLMUsage.from_value(raw_response),
                http_status=http_status,
                metadata={"transport_retry_index": 0, "retry_policy": "single_shot"},
            )
            raise

    def _extract_text_from_response(self, response: dict[str, Any]) -> str:
        """
        Extract text content from MiniMax response.

        支持 OpenAI 格式的响应：
        {"choices": [{"message": {"content": "..."}}]}
        """
        # OpenAI 格式
        choices = response.get("choices", [])
        if choices:
            message = choices[0].get("message", {})
            return message.get("content", "") or ""

        # 兼容旧的 Anthropic 格式
        content = response.get("content", [])
        text_parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text_parts.append(block.get("text", ""))
        return "".join(text_parts)

    async def generate_text(
        self, prompt: str, context: dict[str, Any] | None = None, **kwargs
    ) -> str:
        """
        Generate text from a prompt.

        Args:
            prompt: Input prompt
            context: Additional context
            **kwargs: Additional generation parameters

        Returns:
            Generated text
        """
        try:
            max_tokens = kwargs.get("max_tokens", self.max_tokens)
            temperature = kwargs.get("temperature", self.temperature)
            trace_context = kwargs.get("trace_context")
            billing_context = kwargs.get("billing_context")
            operation = kwargs.get("operation", "generate_text")
            passthrough = {
                key: value
                for key, value in kwargs.items()
                if key
                not in {
                    "max_tokens",
                    "temperature",
                    "trace_context",
                    "billing_context",
                    "operation",
                }
            }

            response = await self._raw_chat_request(
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_tokens,
                temperature=temperature,
                trace_context=trace_context,
                billing_context=billing_context,
                operation=operation,
                **passthrough,
            )

            return self._extract_text_from_response(response)
        except Exception as e:
            logger.error(f"MiniMax text generation failed: {e}")
            raise

    async def generate_with_system(
        self,
        system_prompt: str,
        user_prompt: str,
        context: dict[str, Any] | None = None,
        **kwargs,
    ) -> str:
        """
        Generate text with separate system and user prompts.

        Args:
            system_prompt: System-level instructions
            user_prompt: User input
            context: Additional context
            **kwargs: Additional generation parameters

        Returns:
            Generated text
        """
        trace_context = kwargs.get("trace_context")
        billing_context = kwargs.get("billing_context")
        operation = kwargs.get("operation", "generate_with_system")
        call_context = resolve_llm_context(
            trace_context,
            default=self.invocation_recorder.default_context,
        )
        if billing_context:
            call_context = call_context.with_updates(billing=billing_context)
        call_context = call_context.for_logical_call(operation=operation)

        try:
            max_tokens = kwargs.get("max_tokens", self.max_tokens)
            temperature = kwargs.get("temperature", self.temperature)
            passthrough = {
                key: value
                for key, value in kwargs.items()
                if key
                not in {
                    "max_tokens",
                    "temperature",
                    "trace_context",
                    "billing_context",
                    "operation",
                }
            }

            response = await self._raw_chat_request(
                messages=[{"role": "user", "content": user_prompt}],
                max_tokens=max_tokens,
                temperature=temperature,
                system=system_prompt,
                trace_context=call_context,
                operation=operation,
                **passthrough,
            )

            return self._extract_text_from_response(response)
        except Exception as e:
            logger.error(f"MiniMax generation with system prompt failed: {e}")
            raise

    async def chat_with_messages(
        self,
        messages: list[dict[str, str]],
        **kwargs,
    ) -> str:
        """
        Chat with a list of messages (supports multi-turn conversation).

        Args:
            messages: List of messages with 'role' and 'content' keys.
                     First message with role='system' is used as system prompt.
            **kwargs: Additional generation parameters

        Returns:
            Generated text response
        """
        if not self._client:
            try:
                await self.initialize()
            except Exception:
                pass

        if not self._client:
            return "LLM 不可用（未配置 API Key）"

        try:
            max_tokens = kwargs.get("max_tokens", self.max_tokens)
            temperature = kwargs.get("temperature", self.temperature)
            trace_context = kwargs.get("trace_context")
            billing_context = kwargs.get("billing_context")
            operation = kwargs.get("operation", "chat_with_messages")

            # Separate system prompt from messages
            system_prompt = ""
            chat_messages = []

            for msg in messages:
                role = msg.get("role", "user")
                content = msg.get("content", "")

                if role == "system":
                    system_prompt = content
                elif role in ["user", "assistant"]:
                    chat_messages.append({"role": role, "content": content})

            # If no user message, use the last one
            if not chat_messages:
                chat_messages = [{"role": "user", "content": "Hello"}]

            response = await self._raw_chat_request(
                messages=chat_messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system_prompt if system_prompt else None,
                trace_context=trace_context,
                billing_context=billing_context,
                operation=operation,
            )

            return self._extract_text_from_response(response)
        except Exception as e:
            logger.error(f"MiniMax chat with messages failed: {e}")
            raise

    async def understand_intent(
        self,
        text: str,
        schema: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        """
        Understand intent from text.

        Args:
            text: Input text
            schema: Expected output schema
            context: Additional context
            **kwargs: Additional parameters

        Returns:
            Parsed intent understanding
        """
        system_prompt = """你是一个意图分析助手。根据用户输入，提取意图和参数。
返回JSON格式，包含intent和parameters字段。"""

        if schema:
            system_prompt += f"\n期望的输出格式: {schema}"

        try:
            result = await self.generate_with_system(
                system_prompt=system_prompt, user_prompt=f"分析以下输入的意图:\n{text}", **kwargs
            )
            return {"intent": "understood", "result": result, "raw": result}
        except Exception as e:
            logger.error(f"MiniMax intent understanding failed: {e}")
            return {"intent": "error", "error": str(e)}

    async def evaluate_quality(
        self, text: str, criteria: dict[str, Any] | None = None, **kwargs
    ) -> dict[str, Any]:
        """
        Evaluate text quality.

        Args:
            text: Text to evaluate
            criteria: Evaluation criteria
            **kwargs: Additional parameters

        Returns:
            Quality evaluation results
        """
        system_prompt = "你是一个质量评估助手。评估给定文本的质量并提供评分和反馈。"

        try:
            result = await self.generate_with_system(
                system_prompt=system_prompt, user_prompt=f"评估以下文本:\n{text}", **kwargs
            )
            return {"quality": "evaluated", "result": result}
        except Exception as e:
            logger.error(f"MiniMax quality evaluation failed: {e}")
            return {"quality": "error", "error": str(e)}

    async def summarize(self, text: str, max_length: int | None = None, **kwargs) -> str:
        """
        Summarize text.

        Args:
            text: Text to summarize
            max_length: Maximum summary length
            **kwargs: Additional parameters

        Returns:
            Summary
        """
        system_prompt = "你是一个摘要助手。将给定文本精简为关键要点。"

        try:
            result = await self.generate_with_system(
                system_prompt=system_prompt, user_prompt=f"摘要以下文本:\n{text}", **kwargs
            )
            return result
        except Exception as e:
            logger.error(f"MiniMax summarization failed: {e}")
            raise

    async def translate(self, text: str, target_language: str = "Chinese", **kwargs) -> str:
        """
        Translate text.

        Args:
            text: Text to translate
            target_language: Target language
            **kwargs: Additional parameters

        Returns:
            Translated text
        """
        system_prompt = f"你是一个翻译助手。将文本翻译成{target_language}。"

        try:
            result = await self.generate_with_system(
                system_prompt=system_prompt, user_prompt=f"翻译以下文本:\n{text}", **kwargs
            )
            return result
        except Exception as e:
            logger.error(f"MiniMax translation failed: {e}")
            raise

    async def is_available(self) -> bool:
        """Check if adapter is available."""
        return await self.health_check()

    async def reason(
        self, facts: list[str], query: str, context: dict[str, Any] | None = None, **kwargs
    ) -> str:
        """Perform reasoning over facts."""
        system_prompt = "你是一个推理助手。根据给定的事实进行推理并回答问题。"
        facts_text = "\n".join([f"- {fact}" for fact in facts])
        try:
            result = await self.generate_with_system(
                system_prompt=system_prompt,
                user_prompt=f"事实:\n{facts_text}\n\n问题: {query}",
                **kwargs,
            )
            return result
        except Exception as e:
            logger.error(f"MiniMax reasoning failed: {e}")
            raise

    async def evaluate(
        self, item: Any, criteria: str, context: dict[str, Any] | None = None, **kwargs
    ) -> dict[str, Any]:
        """Evaluate an item against criteria."""
        system_prompt = "你是一个评估助手。根据标准评估给定的项目。"
        try:
            result = await self.generate_with_system(
                system_prompt=system_prompt,
                user_prompt=f"评估项目:\n{item}\n\n评估标准:\n{criteria}",
                **kwargs,
            )
            return {"evaluation": result, "criteria": criteria, "item": str(item)}
        except Exception as e:
            logger.error(f"MiniMax evaluation failed: {e}")
            return {"error": str(e)}

    async def embed(
        self, text: str, context: dict[str, Any] | None = None, **kwargs
    ) -> list[float]:
        """
        Generate embeddings for text using MiniMax embedding API.

        Args:
            text: Text to embed
            context: Additional context (unused)
            **kwargs: Additional parameters (can override embedding_model)

        Returns:
            Embedding vector
        """
        if not self._embedding_client:
            await self.initialize()

        if not self._embedding_client:
            raise RuntimeError("MiniMax embedding client not initialized")

        model = kwargs.get("embedding_model", self.embedding_model)

        # MiniMax embedding API format - requires "texts" and "type"
        # embed用于查询，用"query"类型
        payload = {
            "model": model,
            "texts": [text],  # MiniMax requires texts as array
            "type": "query",  # Required for query
        }
        trace_context = kwargs.get("trace_context")
        billing_context = kwargs.get("billing_context")
        call_context = resolve_llm_context(
            trace_context,
            default=self.invocation_recorder.default_context,
        )
        if billing_context:
            call_context = call_context.with_updates(billing=billing_context)
        call_context = call_context.for_logical_call(operation="embeddings.query")
        attempt_id = self.invocation_recorder.requested(
            provider="minimax",
            model=str(model),
            operation="embeddings.query",
            request_payload=payload,
            context=call_context,
        )
        response_payload: Any = None
        http_status: int | None = None
        provider_terminal_recorded = False

        try:
            logger.info(
                "MiniMax embed request: model=%s, text_count=%d, type=%s",
                model,
                len(payload["texts"]),
                payload["type"],
            )
            response = await self._embedding_client.post("/v1/embeddings", json=payload)
            http_status = response.status_code
            logger.info("MiniMax embed response status: %s", response.status_code)

            if response.status_code != 200:
                error_text = response.text
                response_payload = {"raw_text": error_text}
                logger.error("MiniMax embedding API error: HTTP %s", response.status_code)
                raise RuntimeError(f"MiniMax embedding API error: HTTP {response.status_code}")

            result = response.json()
            response_payload = result
            # A HTTP 200 is not sufficient evidence of a successful provider
            # attempt.  MiniMax reports application errors in ``base_resp`` and
            # malformed/empty vectors are unusable artifacts.  Validate both
            # before emitting the single terminal ``completed`` event.
            self._validate_embedding_base_response(result)
            embedding = self._extract_single_embedding(result)

            self.invocation_recorder.completed(
                attempt_id,
                response_payload=result,
                usage=LLMUsage.from_embedding(result),
                http_status=http_status,
            )
            provider_terminal_recorded = True

            logger.debug(f"Generated embedding with dimension {len(embedding)}")
            return embedding

        except httpx.HTTPError as e:
            if not provider_terminal_recorded:
                self.invocation_recorder.failed(
                    attempt_id,
                    e,
                    response_payload=response_payload,
                    usage=LLMUsage.from_embedding(response_payload),
                    http_status=http_status,
                )
            logger.error(f"MiniMax embedding HTTP error: {e}")
            raise
        except Exception as e:
            if not provider_terminal_recorded:
                self.invocation_recorder.failed(
                    attempt_id,
                    e,
                    response_payload=response_payload,
                    usage=LLMUsage.from_embedding(response_payload),
                    http_status=http_status,
                )
            raise

    async def embed_batch(
        self, texts: list[str], context: dict[str, Any] | None = None, **kwargs
    ) -> list[list[float]]:
        """
        Generate embeddings for multiple texts using MiniMax embedding API.

        Args:
            texts: List of texts to embed
            context: Additional context (unused)
            **kwargs: Additional parameters (can override embedding_model)

        Returns:
            List of embedding vectors
        """
        if not self._embedding_client:
            await self.initialize()

        if not self._embedding_client:
            raise RuntimeError("MiniMax embedding client not initialized")

        model = kwargs.get("embedding_model", self.embedding_model)

        # MiniMax embedding API format - requires "texts" and "type"
        # embed_batch用于建知识库，用"db"类型
        payload = {
            "model": model,
            "texts": texts,
            "type": "db",
        }
        trace_context = kwargs.get("trace_context")
        billing_context = kwargs.get("billing_context")
        call_context = resolve_llm_context(
            trace_context,
            default=self.invocation_recorder.default_context,
        )
        if billing_context:
            call_context = call_context.with_updates(billing=billing_context)
        call_context = call_context.for_logical_call(operation="embeddings.batch")
        attempt_id = self.invocation_recorder.requested(
            provider="minimax",
            model=str(model),
            operation="embeddings.batch",
            request_payload=payload,
            context=call_context,
        )
        response_payload: Any = None
        http_status: int | None = None
        provider_terminal_recorded = False

        try:
            response = await self._embedding_client.post("/v1/embeddings", json=payload)
            http_status = response.status_code

            if response.status_code != 200:
                error_text = response.text
                response_payload = {"raw_text": error_text}
                logger.error("MiniMax embedding API error: HTTP %s", response.status_code)
                raise RuntimeError(f"MiniMax embedding API error: HTTP {response.status_code}")

            result = response.json()
            response_payload = result
            self._validate_embedding_base_response(result)
            embeddings = self._extract_batch_embeddings(result, expected_count=len(texts))

            self.invocation_recorder.completed(
                attempt_id,
                response_payload=result,
                usage=LLMUsage.from_embedding(result),
                http_status=http_status,
            )
            provider_terminal_recorded = True

            logger.debug(
                f"Generated {len(embeddings)} embeddings with dimension {len(embeddings[0]) if embeddings else 0}"
            )
            return embeddings

        except httpx.HTTPError as e:
            if not provider_terminal_recorded:
                self.invocation_recorder.failed(
                    attempt_id,
                    e,
                    response_payload=response_payload,
                    usage=LLMUsage.from_embedding(response_payload),
                    http_status=http_status,
                )
            logger.error(f"MiniMax batch embedding HTTP error: {e}")
            raise
        except Exception as e:
            if not provider_terminal_recorded:
                self.invocation_recorder.failed(
                    attempt_id,
                    e,
                    response_payload=response_payload,
                    usage=LLMUsage.from_embedding(response_payload),
                    http_status=http_status,
                )
            raise

    @staticmethod
    def _validate_embedding_base_response(result: dict[str, Any]) -> None:
        """Reject MiniMax application errors carried inside a HTTP 200 body."""

        if "base_resp" not in result:
            return
        base_resp = result.get("base_resp")
        if not isinstance(base_resp, dict):
            raise ValueError("MiniMax embedding response has invalid base_resp")
        status_code = base_resp.get("status_code")
        if status_code not in (0, "0"):
            status_msg = base_resp.get("status_msg", "Unknown error")
            raise RuntimeError(f"MiniMax embedding API error: {status_code} - {status_msg}")

    @staticmethod
    def _validate_embedding_vector(value: Any, *, location: str) -> list[float]:
        """Return a finite, non-empty embedding vector or fail closed."""

        if not isinstance(value, list) or not value:
            raise ValueError(
                f"Invalid MiniMax embedding vector at {location}: expected non-empty list"
            )
        vector: list[float] = []
        for index, item in enumerate(value):
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ValueError(
                    f"Invalid MiniMax embedding value at {location}[{index}]: expected number"
                )
            normalized = float(item)
            if not math.isfinite(normalized):
                raise ValueError(
                    f"Invalid MiniMax embedding value at {location}[{index}]: expected finite number"
                )
            vector.append(normalized)
        return vector

    @classmethod
    def _extract_single_embedding(cls, result: dict[str, Any]) -> list[float]:
        """Normalize supported MiniMax/OpenAI response shapes after validation."""

        candidate: Any
        location: str
        if "vectors" in result:
            vectors = result["vectors"]
            if not isinstance(vectors, list) or not vectors:
                raise ValueError("Empty vectors in MiniMax embedding response")
            candidate = vectors[0] if isinstance(vectors[0], list) else vectors
            location = "vectors[0]" if isinstance(vectors[0], list) else "vectors"
        elif "data" in result:
            data = result["data"]
            if not isinstance(data, list) or not data or not isinstance(data[0], dict):
                raise ValueError("Invalid data in MiniMax embedding response")
            candidate = data[0].get("embedding")
            location = "data[0].embedding"
        elif "embeddings" in result:
            embeddings = result["embeddings"]
            if not isinstance(embeddings, list) or not embeddings:
                raise ValueError("Empty embeddings in MiniMax embedding response")
            first = embeddings[0]
            candidate = first.get("embedding") if isinstance(first, dict) else first
            location = "embeddings[0].embedding" if isinstance(first, dict) else "embeddings[0]"
        elif "vector" in result:
            candidate = result["vector"]
            location = "vector"
        else:
            raise ValueError(f"Unexpected embedding response format: {list(result.keys())}")
        return cls._validate_embedding_vector(candidate, location=location)

    @classmethod
    def _extract_batch_embeddings(
        cls,
        result: dict[str, Any],
        *,
        expected_count: int,
    ) -> list[list[float]]:
        """Normalize a batch while preserving the provider's input index mapping."""

        raw_embeddings: list[Any]
        if "vectors" in result:
            vectors = result["vectors"]
            if not isinstance(vectors, list):
                raise ValueError("Invalid vectors in MiniMax batch embedding response")
            raw_embeddings = vectors
        elif "data" in result:
            data = result["data"]
            if not isinstance(data, list):
                raise ValueError("Invalid data in MiniMax batch embedding response")
            indexed: dict[int, Any] = {}
            for fallback_index, item in enumerate(data):
                if not isinstance(item, dict):
                    raise ValueError(
                        f"Invalid MiniMax batch embedding item at data[{fallback_index}]"
                    )
                raw_index = item.get("index", fallback_index)
                if isinstance(raw_index, bool) or not isinstance(raw_index, int):
                    raise ValueError(
                        f"Invalid MiniMax batch embedding index at data[{fallback_index}]"
                    )
                if raw_index in indexed:
                    raise ValueError(f"Duplicate MiniMax batch embedding index: {raw_index}")
                indexed[raw_index] = item.get("embedding")
            expected_indexes = set(range(expected_count))
            if set(indexed) != expected_indexes:
                raise ValueError(
                    "MiniMax batch embedding indexes do not match input texts: "
                    f"expected={sorted(expected_indexes)}, actual={sorted(indexed)}"
                )
            raw_embeddings = [indexed[index] for index in range(expected_count)]
        else:
            raise ValueError(f"Unexpected batch embedding response format: {list(result.keys())}")

        if len(raw_embeddings) != expected_count:
            raise ValueError(
                "MiniMax batch embedding count does not match input texts: "
                f"expected={expected_count}, actual={len(raw_embeddings)}"
            )
        return [
            cls._validate_embedding_vector(value, location=f"embeddings[{index}]")
            for index, value in enumerate(raw_embeddings)
        ]

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **kwargs,
    ) -> dict[str, Any]:
        """
        Chat with tools/skills support.

        Args:
            messages: Message history
            tools: Tools/Skills schemas in Function Calling format

        Returns:
            Dict with 'content', 'tool_calls', and 'raw_content_blocks' for Anthropic format
        """
        if not self._client:
            try:
                await self.initialize()
            except Exception:
                pass

        if not self._client:
            return {
                "content": "LLM 不可用（未配置 API Key）",
                "tool_calls": [],
                "raw_content_blocks": [],
            }

        try:
            max_tokens = kwargs.get("max_tokens", self.max_tokens)
            temperature = kwargs.get("temperature", self.temperature)
            trace_context = kwargs.get("trace_context")
            billing_context = kwargs.get("billing_context")
            operation = kwargs.get("operation", "chat_with_tools")

            # Separate system prompt and build messages
            system_prompt = ""
            chat_messages = []

            for msg in messages:
                role = msg.get("role", "user")
                content = msg.get("content")

                if role == "system":
                    if isinstance(content, str):
                        system_prompt = content
                elif role in ["user", "assistant"]:
                    # Support both string content and list content (Anthropic format)
                    if isinstance(content, list):
                        # Convert Anthropic format to string for OpenAI endpoint
                        text_parts = []
                        for block in content:
                            if isinstance(block, dict):
                                if block.get("type") == "text":
                                    text_parts.append(block.get("text", ""))
                                elif block.get("type") == "tool_result":
                                    # Include tool result as text
                                    text_parts.append(f"Tool result: {block.get('content', '')}")
                        chat_messages.append({"role": role, "content": " ".join(text_parts)})
                    elif isinstance(content, str):
                        chat_messages.append({"role": role, "content": content})
                    else:
                        chat_messages.append(
                            {"role": role, "content": str(content) if content else ""}
                        )

            if not chat_messages:
                chat_messages = [{"role": "user", "content": "Hello"}]

            response = await self._raw_chat_request(
                messages=chat_messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system_prompt if system_prompt else None,
                tools=tools if tools else None,
                trace_context=trace_context,
                billing_context=billing_context,
                operation=operation,
            )

            # Parse OpenAI format response
            text_content = ""
            tool_calls = []
            raw_content_blocks = []

            # OpenAI 格式: {"choices": [{"message": {"content": "...", "tool_calls": [...]}}]}
            choices = response.get("choices", [])
            if choices:
                message = choices[0].get("message", {})
                text_content = message.get("content", "") or ""

                # Parse tool calls from OpenAI format
                openai_tool_calls = message.get("tool_calls", [])
                for tc in openai_tool_calls:
                    tool_call = {
                        "id": tc.get("id", f"call_{len(tool_calls)}"),
                        "function": {
                            "name": tc.get("function", {}).get("name", ""),
                            "arguments": tc.get("function", {}).get("arguments", {}),
                        },
                    }
                    tool_calls.append(tool_call)
                    raw_content_blocks.append({
                        "type": "tool_use",
                        "id": tc.get("id", ""),
                        "name": tc.get("function", {}).get("name", ""),
                        "input": tc.get("function", {}).get("arguments", {}),
                    })

                raw_content_blocks.insert(0, {"type": "text", "text": text_content})

            # Fallback: parse tool calls from text content if not in structured format
            if not tool_calls and text_content:
                tool_calls = self._parse_tool_calls_from_text(text_content)

            logger.info(
                "MiniMax chat_with_tools completed: content_len=%d, tool_calls=%d",
                len(text_content),
                len(tool_calls),
            )

            return {
                "content": text_content,
                "tool_calls": tool_calls,
                "raw_content_blocks": raw_content_blocks,
                "stop_reason": choices[0].get("finish_reason") if choices else None,
            }

        except Exception as e:
            logger.error(f"MiniMax chat with tools failed: {e}")
            return {
                "content": f"LLM 调用失败: {str(e)}",
                "tool_calls": [],
                "raw_content_blocks": [],
                "error": str(e),
            }

    def _parse_tool_calls_from_text(self, text_content: str) -> list[dict[str, Any]]:
        """Parse tool calls from text content when LLM returns them as text."""
        import re

        tool_calls = []
        try:
            # 方法1: 匹配 [TOOL_CALL] 格式
            pattern = r'\[TOOL_CALL\]\s*\{[^}]*tool\s*=>\s*"([^"]+)"[^}]*args\s*=>\s*(\{[^}]*\})\s*\}\s*\[/TOOL_CALL\]'
            matches = re.findall(pattern, text_content, re.IGNORECASE | re.DOTALL)

            for match in matches:
                tool_name = match[0]
                args_str = match[1]

                # Parse arguments
                try:
                    # Convert JS-style args to JSON
                    args_json = args_str.replace("=>", ":").replace("'", '"')
                    # Handle empty braces
                    if args_json.strip() == "{}":
                        args = {}
                    else:
                        args = json.loads(args_json)
                except json.JSONDecodeError:
                    args = {}

                tool_call = {
                    "id": f"call_{len(tool_calls)}",
                    "function": {
                        "name": tool_name,
                        "arguments": args,
                    },
                }
                tool_calls.append(tool_call)

            # 方法2: 匹配 XML 格式 <invoke name="search_web">...</invoke>
            if not tool_calls:
                try:
                    # 匹配 <invoke name="tool_name">...</invoke>
                    xml_pattern = r'<invoke\s+name="([^"]+)"[^>]*>(.*?)</invoke>'
                    xml_matches = re.findall(xml_pattern, text_content, re.DOTALL)

                    for tool_name, args_text in xml_matches:
                        # 解析参数
                        args = {}
                        # 匹配 <parameter name="key">value</parameter>
                        param_pattern = r'<parameter\s+name="([^"]+)"[^>]*>([^<]*)</parameter>'
                        param_matches = re.findall(param_pattern, args_text)

                        for param_name, param_value in param_matches:
                            args[param_name] = param_value.strip()

                        tool_call = {
                            "id": f"call_{len(tool_calls)}",
                            "function": {
                                "name": tool_name,
                                "arguments": args,
                            },
                        }
                        tool_calls.append(tool_call)

                    if tool_calls:
                        logger.info(f"Parsed {len(tool_calls)} tool calls from XML format")
                except Exception as e:
                    logger.warning(f"Failed to parse XML tool calls: {e}")

            if tool_calls:
                logger.info(f"Parsed {len(tool_calls)} tool calls from text content")

        except Exception as e:
            logger.warning(f"Failed to parse tool calls from text: {e}")

        return tool_calls
