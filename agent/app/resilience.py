"""Model resilience and dynamic Cloud/Local Gemma cost routing shared by every Saathi ADK agent.

Supports three per-workspace operating modes (`orgs/{org_id}.settings.ai_config.mode`):
- `cloud`: Primary Gemini (`AGENT_MODEL`) with an 8 s interactive first-token deadline, 60 s circuit breaker, and
  fallback to `AGENT_FALLBACK_MODEL`.
- `smart_cost`: Routes prefetched everyday Q&A turns directly to the enterprise's local laptop Gemma (`$0` API cost) and
  uses local Gemma as a zero-429 fallback whenever Cloud Gemini rate-limits or times out.
- `full_local`: Routes 100% of ADK agent & Research turns to local Gemma (`LiteLlm("ollama_chat/gemma4:...")` for Gemma 4
  native tool calling, or `Gemma3Ollama` for Gemma 3 prompt-injected tool calling).
"""
import asyncio
import contextvars
import logging
import re
import time

from google.adk.models import Gemini
from google.adk.models._capabilities import LlmCapabilities
from google.adk.models._fallback_model import _RequestSnapshot
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import errors, types

from .config import AGENT_FALLBACK_MODEL, AGENT_MODEL
from .firebase import get_org_context

log = logging.getLogger("saathi.resilience")

TRANSIENT = (408, 429, 500, 502, 503, 504)
RETRY = types.HttpRetryOptions(attempts=5, initial_delay=1.0, max_delay=16.0, exp_base=2.0, jitter=1.0, http_status_codes=list(TRANSIENT))
FAST_RETRY = types.HttpRetryOptions(attempts=3, initial_delay=0.5, max_delay=2.0, exp_base=2.0, jitter=0.5, http_status_codes=list(TRANSIENT))
FIRST_RESPONSE_S = 8.0        # cloud Gemini interactive first-token budget
LOCAL_FIRST_RESPONSE_S = 45.0 # local Ollama may cold-load model weights into RAM on the first turn
FALLBACK_S = 20.0
BREAKER_S = 60.0
BREAKER_CODES = (429, 503)

_skip_until: dict[str, float] = {}
# Holds a per-request 1-element list so child ADK asyncio Tasks can write the served model back to the parent `ask()` task
_served_box: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("saathi_served_box", default=None)

# Prompts matching these analytical/multi-tool intents prefer Cloud Gemini in `smart_cost` mode when available
_COMPLEX_TURN = re.compile(
    r"\b(should we|help me decide|decision brief|compare|vs\b|versus|trend|chart|by month|by vendor|most hours|"
    r"on-time rate|prep me|catch up|what did i miss)\b",
    re.I,
)


class FirstResponseTimeout(Exception):
    """The primary model sent nothing within the interactive deadline."""


class PrimaryCoolingDown(FirstResponseTimeout):
    """The primary recently missed its deadline or hit 429/503, so this call goes straight to the fallback."""


def get_served_model() -> str:
    box = _served_box.get()
    return box[0] if box else ""


def clear_served_model() -> None:
    _served_box.set([])


def _record_served(label: str) -> None:
    box = _served_box.get()
    if box is not None:
        box[:] = [label]


def _trip(name: str, why: str) -> None:
    if time.monotonic() >= _skip_until.get(name, 0):
        log.warning("circuit breaker: skipping %s for %.0f s (%s)", name, BREAKER_S, why)
    _skip_until[name] = time.monotonic() + BREAKER_S


def cooling_down(name: str) -> bool:
    return time.monotonic() < _skip_until.get(name, 0)


def _build_local_adk_llm(tag: str, ollama_url: str) -> BaseLlm:
    clean = tag.removeprefix("ollama_chat/").removeprefix("ollama/").removeprefix("openai/").strip()
    if clean.startswith("gemma3"):
        from google.adk.models.gemma_llm import Gemma3Ollama

        return Gemma3Ollama(model=f"ollama/{clean}", api_base=ollama_url, drop_params=True)
    from google.adk.models.lite_llm import LiteLlm

    # Route Gemma 4+ through Ollama's built-in OpenAI-compatible `/v1` endpoint (also compatible with vLLM / llama.cpp),
    # avoiding LiteLLM's `ollama_chat` streaming Delta bug where `tool_call.type` is omitted during SSE tool calls.
    v1_base = ollama_url.rstrip("/")
    if not v1_base.endswith("/v1"):
        v1_base = f"{v1_base}/v1"
    return LiteLlm(model=f"openai/{clean}", api_base=v1_base, api_key="ollama", drop_params=True)


def _is_simple_prefetched_turn(llm_request) -> bool:
    texts = []
    for c in llm_request.contents or []:
        if c.role == "user":
            for p in c.parts or []:
                if getattr(p, "text", None):
                    texts.append(p.text)
    joined = "\n".join(texts[-2:])
    if "Saathi already ran search_workspace" not in joined:
        return False
    user_line = joined.rsplit("User's latest message:", 1)[-1]
    return not bool(_COMPLEX_TURN.search(user_line))


class DeadlineGemini(Gemini):
    """Gemini whose first response must arrive within `first_response_s`, SDK retries included."""

    first_response_s: float = FIRST_RESPONSE_S

    async def generate_content_async(self, llm_request, stream=False):
        if cooling_down(self.model):
            raise PrimaryCoolingDown(f"{self.model} is being skipped after recent timeouts or rate limits")
        responses = super().generate_content_async(llm_request, stream=stream)
        try:
            first = await asyncio.wait_for(responses.__anext__(), self.first_response_s)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            try:
                await responses.aclose()
            except Exception:
                pass
            _trip(self.model, f"no response within {self.first_response_s:.0f} s")
            raise FirstResponseTimeout(f"{self.model} sent nothing within {self.first_response_s:.0f} s") from None
        except errors.APIError as e:
            if e.code in BREAKER_CODES:
                _trip(self.model, f"HTTP {e.code}")
            raise
        yield first
        async for response in responses:
            yield response


class DynamicSaathiLlm(BaseLlm):
    """Per-request ADK model router resolving Cloud Gemini vs Local Gemma (`LiteLlm` / `Gemma3Ollama`) from `orgs.settings.ai_config`."""

    interactive: bool = False

    @property
    def capabilities(self) -> LlmCapabilities:
        return LlmCapabilities(output_schema_and_tools=False)

    async def _stream_delegate(self, delegate: BaseLlm, llm_request, stream: bool, is_local: bool, label: str, org: str):
        from . import ai

        snapshot = _RequestSnapshot.of(llm_request)
        try:
            llm_request.model = delegate.model
            if is_local and llm_request.config is not None:
                # ThinkingConfig is Vertex/Gemini-specific; clear it on the local copy before LiteLLM translates the request
                llm_request.config.thinking_config = None
            deadline = LOCAL_FIRST_RESPONSE_S if is_local else (FIRST_RESPONSE_S if self.interactive else None)
            responses = delegate.generate_content_async(llm_request, stream=stream)
            if deadline is not None:
                try:
                    first = await asyncio.wait_for(responses.__anext__(), deadline)
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    try:
                        await responses.aclose()
                    except Exception:
                        pass
                    if not is_local:
                        _trip(delegate.model, f"no response within {deadline:.0f} s")
                    raise FirstResponseTimeout(f"{delegate.model} sent nothing within {deadline:.0f} s") from None
                _record_served(label)
                ai.record_stat(org, "local_llm_calls" if is_local else "cloud_llm_calls", 1)
                yield first
                async for response in responses:
                    yield response
            else:
                recorded = False
                async for response in responses:
                    if not recorded:
                        recorded = True
                        _record_served(label)
                        ai.record_stat(org, "local_llm_calls" if is_local else "cloud_llm_calls", 1)
                    yield response
        except Exception:
            snapshot.restore(llm_request)
            raise

    async def generate_content_async(self, llm_request, stream=False):
        from . import ai

        org = get_org_context()
        cfg = ai.get_org_ai_config(org)
        mode = cfg["mode"]
        local_tag = cfg["agent_model"]
        local_label = f"{local_tag} (local · $0)"

        if mode == "full_local" or (ai.client is None and ai.ollama_reachable(cfg["ollama_url"])):
            delegate = _build_local_adk_llm(local_tag, cfg["ollama_url"])
            async for r in self._stream_delegate(delegate, llm_request, stream, True, local_label, org):
                yield r
            return

        if mode == "smart_cost" and self.interactive and ai.ollama_reachable(cfg["ollama_url"]) and _is_simple_prefetched_turn(llm_request):
            try:
                delegate = _build_local_adk_llm(local_tag, cfg["ollama_url"])
                async for r in self._stream_delegate(delegate, llm_request, stream, True, local_label, org):
                    yield r
                return
            except Exception:
                log.warning("smart_cost local Gemma turn (%s) failed; escalating to cloud %s", local_tag, self.model, exc_info=True)
                if ai.client is None:
                    raise

        cloud_delegate: BaseLlm = (
            DeadlineGemini(model=self.model, retry_options=FAST_RETRY)
            if self.interactive
            else Gemini(model=self.model, retry_options=RETRY)
        )
        async for r in self._stream_delegate(cloud_delegate, llm_request, stream, False, self.model, org):
            yield r


def model(name: str = AGENT_MODEL) -> BaseLlm:
    """The dynamic ADK model router for background/research agents."""
    return DynamicSaathiLlm(model=name, interactive=False)


def interactive_model(name: str = AGENT_MODEL) -> BaseLlm:
    """The dynamic ADK model router for answers a person is waiting on."""
    return DynamicSaathiLlm(model=name, interactive=True)


def transient(error: BaseException) -> bool:
    from .ai import transient as is_transient

    return is_transient(error)


def on_model_error(degrade_text: str | None = None, *, interactive: bool = False):
    """An ADK on_model_error_callback: try fallback model(s) — including Local Gemma in smart_cost mode — before degrading."""

    async def callback(callback_context, llm_request, error):
        from . import ai

        org = get_org_context()
        cfg = ai.get_org_ai_config(org)
        if cfg["mode"] == "full_local":
            if degrade_text is None:
                return None
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=degrade_text)]))

        timed_out = isinstance(error, FirstResponseTimeout)
        if not (timed_out or transient(error)):
            return None
        primary = llm_request.model
        retry_primary = not timed_out and not isinstance(error, errors.APIError)

        candidates: list[tuple[str, bool]] = []
        if retry_primary and ai.client is not None:
            candidates.append((primary, False))
        if ai.client is not None:
            candidates.append((AGENT_FALLBACK_MODEL, False))
        if cfg["mode"] == "smart_cost" and ai.ollama_reachable(cfg["ollama_url"]):
            candidates.append((cfg["agent_model"], True))

        async def attempt(name: str, is_local: bool):
            last = None
            snap = _RequestSnapshot.of(llm_request)
            try:
                llm_request.model = name
                if is_local:
                    if llm_request.config is not None:
                        llm_request.config.thinking_config = None
                    llm = _build_local_adk_llm(name, cfg["ollama_url"])
                else:
                    llm = Gemini(model=name, retry_options=FAST_RETRY if interactive else RETRY)
                async for response in llm.generate_content_async(llm_request, stream=False):
                    last = response
                return last
            except Exception:
                snap.restore(llm_request)
                raise

        for name, is_local in candidates:
            log.log(
                logging.INFO if isinstance(error, PrimaryCoolingDown) else logging.WARNING,
                "model call failed (%s); retrying with %s",
                getattr(error, "code", type(error).__name__),
                name,
            )
            try:
                budget = LOCAL_FIRST_RESPONSE_S if is_local else (FALLBACK_S if interactive else None)
                last = await asyncio.wait_for(attempt(name, is_local), budget)
                if last is not None:
                    label = f"{name} (local · $0)" if is_local else name
                    _record_served(label)
                    if is_local:
                        ai.record_stat(org, "fallbacks_to_local", 1)
                        ai.record_stat(org, "local_llm_calls", 1)
                    else:
                        ai.record_stat(org, "cloud_llm_calls", 1)
                    if label != primary:
                        callback_context.state["fallback_model"] = label
                    return last
            except Exception:
                log.exception("retry with %s failed", name)
        if degrade_text is None:
            return None
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=degrade_text)]))

    return callback
