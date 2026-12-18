import base64
import contextvars
import hashlib
import io
import ipaddress
import json
import logging
import math
import os
import random
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import urlparse

import httpx
from google import genai
from google.genai import types

from .config import (
    ALLOWED_OLLAMA_HOSTS,
    DEFAULT_AI_MODE,
    EMBED_DIM,
    EMBED_LOCATION,
    EMBED_MODEL,
    FAST_MODEL,
    GEMINI_API_KEY,
    GENAI_LOCATION,
    LOCAL_AGENT_MODEL,
    LOCAL_EMBED_MODEL,
    LOCAL_FAST_MODEL,
    LOCAL_MODE,
    LOCAL_VISION_MODEL,
    OLLAMA_BASE_URL,
    PROJECT,
    TZ,
    VISION_MODEL,
)
from .firebase import get_org_context

log = logging.getLogger("saathi.ai")

if LOCAL_MODE:
    # AI Studio key if provided, otherwise None: local Ollama (Gemma + EmbeddingGemma) or offline fallbacks are used.
    client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
    embed_client = client
else:
    client = genai.Client(vertexai=True, project=PROJECT, location=GENAI_LOCATION)
    embed_client = genai.Client(vertexai=True, project=PROJECT, location=EMBED_LOCATION)
_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="embed")

NO_LLM = (
    "No AI model is configured. Activate a local Gemma model in Admin -> AI & Cost (with Ollama running) "
    "or set GEMINI_API_KEY."
)

VALID_AI_MODES = ("cloud", "smart_cost", "full_local")
OFFLINE_EMBED_ID = "hash-offline-768"

_cfg_lock = threading.Lock()
_cfg_cache: dict[str, tuple[float, dict]] = {}       # org_id -> (expires_monotonic, normalized_cfg)
_reach_cache: dict[str, tuple[float, bool]] = {}     # ollama_url -> (expires_monotonic, reachable)
_stats_lock = threading.Lock()
_runtime_stats: dict[str, dict[str, int]] = defaultdict(
    lambda: {
        "local_llm_calls": 0,
        "cloud_llm_calls": 0,
        "local_embed_calls": 0,
        "cloud_embed_calls": 0,
        "local_chars": 0,
        "cloud_chars": 0,
        "fallbacks_to_local": 0,
    }
)


def record_stat(org_id: str | None, key: str, amount: int = 1) -> None:
    org = org_id or get_org_context() or "_default"
    with _stats_lock:
        _runtime_stats[org][key] = _runtime_stats[org].get(key, 0) + amount


def get_runtime_stats(org_id: str) -> dict[str, int]:
    with _stats_lock:
        return dict(_runtime_stats[org_id])


def validate_ollama_url(raw_url: str | None) -> str:
    """Validates an Ollama / local LLM base URL and blocks SSRF targets (cloud metadata, link-local, or loopback on Cloud Run)."""
    url = (raw_url or OLLAMA_BASE_URL).strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Ollama URL must start with http:// or https:// and include a host")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in Ollama URL are not allowed")
    host = parsed.hostname.lower()
    if host in ("metadata.google.internal", "metadata", "169.254.169.254"):
        raise ValueError("Blocked metadata host in Ollama URL")
    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        pass
    if ip_obj is not None and (ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified):
        raise ValueError("Blocked link-local or reserved IP in Ollama URL")
    if os.getenv("K_SERVICE") and host not in ALLOWED_OLLAMA_HOSTS:
        if host in ("localhost", "127.0.0.1", "::1") or (ip_obj is not None and (ip_obj.is_loopback or ip_obj.is_private)):
            raise ValueError(
                "Cloud Run cannot connect to a laptop's localhost directly. Run Saathi locally (`SAATHI_LOCAL=1`) "
                "or allow-list a private VPC endpoint via ALLOWED_OLLAMA_HOSTS."
            )
    port = f":{parsed.port}" if parsed.port else ""
    base_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{parsed.scheme}://{base_host}{port}"


def default_ai_config() -> dict:
    use_local_embed = DEFAULT_AI_MODE == "full_local"
    return {
        "mode": DEFAULT_AI_MODE if DEFAULT_AI_MODE in VALID_AI_MODES else "cloud",
        "ollama_url": OLLAMA_BASE_URL,
        "agent_model": LOCAL_AGENT_MODEL,
        "fast_model": LOCAL_FAST_MODEL,
        "vision_model": LOCAL_VISION_MODEL,
        "use_local_embed": use_local_embed,
        "embed_model": LOCAL_EMBED_MODEL if use_local_embed else EMBED_MODEL,
    }


def _normalize_ai_config(raw: dict | None) -> dict:
    base = default_ai_config()
    if not isinstance(raw, dict):
        return base
    mode = raw.get("mode") if raw.get("mode") in VALID_AI_MODES else base["mode"]
    try:
        ollama_url = validate_ollama_url(raw.get("ollama_url") or base["ollama_url"])
    except ValueError:
        ollama_url = base["ollama_url"]
    use_local_embed = bool(raw.get("use_local_embed", mode == "full_local"))
    if mode == "full_local":
        use_local_embed = True
    local_embed_tag = str(raw.get("local_embed_model") or raw.get("embed_model") or LOCAL_EMBED_MODEL).strip()
    if local_embed_tag == EMBED_MODEL:
        local_embed_tag = LOCAL_EMBED_MODEL
    return {
        "mode": mode,
        "ollama_url": ollama_url,
        "agent_model": str(raw.get("agent_model") or base["agent_model"]).strip(),
        "fast_model": str(raw.get("fast_model") or base["fast_model"]).strip(),
        "vision_model": str(raw.get("vision_model") or raw.get("agent_model") or base["vision_model"]).strip(),
        "use_local_embed": use_local_embed,
        "local_embed_model": local_embed_tag,
        "embed_model": local_embed_tag if use_local_embed else EMBED_MODEL,
        "updated_at": raw.get("updated_at"),
        "updated_by": raw.get("updated_by"),
    }


def get_org_ai_config(org_id: str | None = None) -> dict:
    org = org_id or get_org_context()
    if not org:
        return _normalize_ai_config(None)
    now_m = time.monotonic()
    with _cfg_lock:
        cached = _cfg_cache.get(org)
        if cached and now_m < cached[0]:
            return dict(cached[1])
    raw = None
    try:
        from .firebase import db

        snap = db.collection("orgs").document(org).get()
        if snap.exists:
            raw = ((snap.to_dict() or {}).get("settings") or {}).get("ai_config")
    except Exception:
        log.debug("could not load ai_config for %s", org)
    cfg = _normalize_ai_config(raw)
    with _cfg_lock:
        _cfg_cache[org] = (now_m + 15.0, cfg)
    return dict(cfg)


def invalidate_ai_config(org_id: str | None = None) -> None:
    with _cfg_lock:
        if org_id:
            _cfg_cache.pop(org_id, None)
        else:
            _cfg_cache.clear()


def invalidate_ollama_cache(ollama_url: str | None = None) -> None:
    with _cfg_lock:
        if ollama_url:
            _reach_cache.pop(ollama_url.rstrip("/"), None)
        else:
            _reach_cache.clear()


def ollama_reachable(ollama_url: str | None = None, timeout: float = 1.2) -> bool:
    try:
        base = validate_ollama_url(ollama_url)
    except ValueError:
        return False
    now_m = time.monotonic()
    with _cfg_lock:
        cached = _reach_cache.get(base)
        if cached and now_m < cached[0]:
            return cached[1]
    ok = False
    try:
        r = httpx.get(f"{base}/api/tags", timeout=timeout)
        ok = r.status_code == 200
    except Exception:
        ok = False
    with _cfg_lock:
        _reach_cache[base] = (now_m + 5.0, ok)
    return ok


def has_llm(org_id: str | None = None) -> bool:
    cfg = get_org_ai_config(org_id)
    if cfg["mode"] == "full_local":
        return ollama_reachable(cfg["ollama_url"])
    if cfg["mode"] == "smart_cost":
        return client is not None or ollama_reachable(cfg["ollama_url"])
    return client is not None


def active_embed_model(org_id: str | None = None) -> str:
    """Identifier of the 768-d vector space active for `org_id` so incompatible embedding spaces are never mixed."""
    cfg = get_org_ai_config(org_id)
    if cfg["use_local_embed"] or cfg["mode"] == "full_local":
        if ollama_reachable(cfg["ollama_url"]):
            return cfg.get("local_embed_model") or LOCAL_EMBED_MODEL
        if embed_client is not None and cfg["mode"] != "full_local":
            return EMBED_MODEL
        return OFFLINE_EMBED_ID
    if embed_client is not None:
        return EMBED_MODEL
    if ollama_reachable(cfg["ollama_url"]):
        return cfg.get("local_embed_model") or LOCAL_EMBED_MODEL
    return OFFLINE_EMBED_ID


def _hash_embed(text: str) -> list[float]:
    """Offline embedding: hashed bag of words + bigrams, L2-normalised. Good enough for keyword-ish local search."""
    vec = [0.0] * EMBED_DIM
    words = re.findall(r"[a-z0-9]+", text.lower())
    for tok in words + [f"{a}_{b}" for a, b in zip(words, words[1:])]:
        h = int.from_bytes(hashlib.md5(tok.encode()).digest()[:8], "big")
        vec[h % EMBED_DIM] += 1.0 if h & (1 << 40) else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _l2_normalize(vec: list[float], dim: int = EMBED_DIM) -> list[float]:
    trimmed = list(vec[:dim]) + ([0.0] * max(0, dim - len(vec)))
    norm = math.sqrt(sum(v * v for v in trimmed)) or 1.0
    return [v / norm for v in trimmed]


def _network_errors() -> tuple:
    kinds: list = [httpx.TransportError, ConnectionError, TimeoutError]
    try:
        from google.auth.exceptions import TransportError as AuthTransportError  # token refresh hit a dropped connection

        kinds.append(AuthTransportError)
    except ImportError:
        pass
    try:
        import requests

        kinds += [requests.exceptions.ConnectionError, requests.exceptions.Timeout]
    except ImportError:
        pass
    try:
        from websockets.exceptions import ConnectionClosedError  # Gemini Live sessions run over websockets

        kinds.append(ConnectionClosedError)
    except ImportError:
        pass
    return tuple(kinds)


_NETWORK = _network_errors()


def transient(e: BaseException) -> bool:
    """Rate limits, 5xx and dropped connections (HTTP, auth refresh, websockets) are worth retrying; everything else is a real error."""
    if isinstance(e, genai.errors.APIError):
        return e.code in (408, 429, 500, 502, 503, 504)
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code in (408, 429, 500, 502, 503, 504)
    return isinstance(e, _NETWORK)


def _retry(fn, attempts: int = 6):
    """Retries rate-limit, transient server and network errors with exponential backoff and jitter."""
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            if not transient(e) or i == attempts - 1:
                raise
            time.sleep(min(30, 2 ** i) + random.random())


def _ollama_embed(texts: list[str], task: str, title: str | None, ollama_url: str, model_tag: str, org_id: str) -> list[list[float]]:
    base = validate_ollama_url(ollama_url)
    formatted = []
    for t in texts:
        clean = (t or "")[:6000].strip() or " "
        if task == "RETRIEVAL_QUERY":
            formatted.append(f"task: search result | query: {clean}")
        else:
            formatted.append(f"title: {title or 'none'} | text: {clean}")
    out: list[list[float]] = []
    for start in range(0, len(formatted), 32):
        batch = formatted[start : start + 32]
        resp = httpx.post(
            f"{base}/api/embed",
            json={"model": model_tag, "input": batch, "dimensions": EMBED_DIM},
            timeout=45.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        raw_vecs = payload.get("embeddings") or []
        if len(raw_vecs) != len(batch):
            raise RuntimeError(f"Ollama /api/embed returned {len(raw_vecs)} vectors for batch of {len(batch)}")
        out.extend(_l2_normalize(v, EMBED_DIM) for v in raw_vecs)
    record_stat(org_id, "local_embed_calls", len(texts))
    return out


def _embed_one(text: str, task: str, title: str | None) -> list[float]:
    cfg = types.EmbedContentConfig(task_type=task, output_dimensionality=EMBED_DIM, title=title if task == "RETRIEVAL_DOCUMENT" and title else None)
    r = _retry(lambda: embed_client.models.embed_content(model=EMBED_MODEL, contents=text[:6000] or " ", config=cfg))
    return list(r.embeddings[0].values)


def embed(texts: list[str], task: str = "RETRIEVAL_DOCUMENT", title: str | None = None, *, org_id: str | None = None) -> list[list[float]]:
    """Embeds into 768 dimensions via local `embeddinggemma` (Ollama) or Vertex `gemini-embedding-001`."""
    if not texts:
        return []
    org = org_id or get_org_context()
    cfg = get_org_ai_config(org)
    space = active_embed_model(org)
    if space not in (EMBED_MODEL, OFFLINE_EMBED_ID):
        try:
            return _ollama_embed(texts, task, title, cfg["ollama_url"], space, org)
        except Exception:
            log.warning("local embedding (%s) failed; checking fallback", space, exc_info=True)
            if cfg["mode"] == "full_local" or embed_client is None:
                return [_hash_embed(t[:6000]) for t in texts]
    if embed_client is None:
        return [_hash_embed(t[:6000]) for t in texts]
    record_stat(org, "cloud_embed_calls", len(texts))
    if len(texts) == 1:
        return [_embed_one(texts[0], task, title)]
    return list(_pool.map(lambda t: _embed_one(t, task, title), texts))


def _render_pdf_pages_png(pdf_bytes: bytes, max_pages: int = 3) -> tuple[str, list[str]]:
    """Extracts the PDF text layer and renders up to `max_pages` pages to base64 PNGs for local Gemma Vision."""
    extracted = ""
    try:
        from pypdf import PdfReader

        extracted = "\n".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(pdf_bytes)).pages[:8]).strip()[:6000]
    except Exception:
        pass
    images: list[str] = []
    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf_bytes)
        for idx in range(min(len(doc), max_pages)):
            page = doc[idx]
            pil_img = page.render(scale=1.75).to_pil()
            buf = io.BytesIO()
            pil_img.save(buf, format="PNG")
            images.append(base64.b64encode(buf.getvalue()).decode("ascii"))
    except Exception:
        log.debug("pypdfium2 PDF page render skipped", exc_info=True)
    return extracted, images


def _parts_for_ollama(parts: list | None) -> tuple[str, list[str], list[tuple[bytes, str]]]:
    """Splits `google.genai.types.Part` items into (extra_text, base64_images, raw_audio_tuples)."""
    extra_texts: list[str] = []
    images: list[str] = []
    audios: list[tuple[bytes, str]] = []
    for p in parts or []:
        if getattr(p, "text", None):
            extra_texts.append(p.text)
            continue
        inline = getattr(p, "inline_data", None)
        if not inline or not getattr(inline, "data", None):
            continue
        data: bytes = inline.data
        mime = (getattr(inline, "mime_type", None) or "").lower()
        if mime.startswith("image/"):
            images.append(base64.b64encode(data).decode("ascii"))
        elif mime == "application/pdf":
            pdf_text, pdf_imgs = _render_pdf_pages_png(data)
            if pdf_text:
                extra_texts.append(f"Extracted PDF text:\n{pdf_text}")
            images.extend(pdf_imgs)
        elif mime.startswith("audio/"):
            audios.append((data, mime))
    return "\n\n".join(extra_texts), images, audios


def _extract_json_object(raw: str) -> str:
    s = (raw or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\}|\[.*\])\s*```", s, re.DOTALL)
    if fence:
        return fence.group(1).strip()
    if s.startswith("{") or s.startswith("["):
        return s
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(s):
        if ch in "{[":
            try:
                _, end = decoder.raw_decode(s[idx:])
                return s[idx : idx + end]
            except json.JSONDecodeError:
                continue
    return s


def _local_model_for(cfg: dict, requested_model: str, has_media: bool) -> str:
    if has_media:
        return cfg["vision_model"]
    if requested_model == FAST_MODEL:
        return cfg["fast_model"]
    return cfg["agent_model"]


def _ollama_chat(
    prompt: str,
    *,
    ollama_url: str,
    model_tag: str,
    org_id: str,
    schema=None,
    parts: list | None = None,
    temperature: float = 0.1,
) -> str:
    base = validate_ollama_url(ollama_url)
    extra_text, images, audios = _parts_for_ollama(parts)
    full_prompt = f"{extra_text}\n\n{prompt}".strip() if extra_text else prompt
    if audios and not images and schema is None:
        # Try OpenAI-compatible multimodal audio block on Ollama/vLLM (/v1/chat/completions) for Gemma 4 native audio
        audio_bytes, mime = audios[0]
        fmt = "wav" if "wav" in mime else ("mp3" if "mp3" in mime else "ogg")
        oai_resp = httpx.post(
            f"{base}/v1/chat/completions",
            json={
                "model": model_tag.removeprefix("ollama_chat/").removeprefix("ollama/"),
                "temperature": temperature,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_audio", "input_audio": {"data": base64.b64encode(audio_bytes).decode("ascii"), "format": fmt}},
                            {"type": "text", "text": full_prompt},
                        ],
                    }
                ],
            },
            timeout=90.0,
        )
        oai_resp.raise_for_status()
        text = (((oai_resp.json().get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
        record_stat(org_id, "local_llm_calls", 1)
        record_stat(org_id, "local_chars", len(full_prompt) + len(text))
        return text

    clean_tag = model_tag.removeprefix("ollama_chat/").removeprefix("ollama/")
    msg: dict = {"role": "user", "content": full_prompt}
    if images:
        msg["images"] = images
    body: dict = {
        "model": clean_tag,
        "messages": [msg],
        "stream": False,
        "options": {"temperature": temperature},
    }
    if schema is not None:
        body["format"] = schema.model_json_schema()
    resp = httpx.post(f"{base}/api/chat", json=body, timeout=90.0)
    resp.raise_for_status()
    content = ((resp.json().get("message") or {}).get("content")) or ""
    record_stat(org_id, "local_llm_calls", 1)
    record_stat(org_id, "local_chars", len(full_prompt) + len(content))
    return content


def _prefer_local(cfg: dict, model: str, has_media: bool = False) -> bool:
    if cfg["mode"] == "full_local":
        return True
    if cfg["mode"] == "smart_cost":
        if client is None:
            return True
        if not has_media and model == FAST_MODEL and ollama_reachable(cfg["ollama_url"]):
            return True
    if client is None and ollama_reachable(cfg["ollama_url"]):
        return True
    return False


def generate_json(prompt: str, schema, model: str = FAST_MODEL, parts: list | None = None, quick: bool = False):
    """Structured Pydantic output via Local Gemma (Ollama JSON schema) or Cloud Gemini, routed per workspace cost mode."""
    org = get_org_context()
    cfg = get_org_ai_config(org)
    has_media = bool(parts)
    if _prefer_local(cfg, model, has_media):
        local_tag = _local_model_for(cfg, model, has_media)
        try:
            raw = _ollama_chat(prompt, ollama_url=cfg["ollama_url"], model_tag=local_tag, org_id=org, schema=schema, parts=parts, temperature=0.1)
            return schema.model_validate_json(_extract_json_object(raw))
        except Exception:
            if cfg["mode"] == "full_local" or client is None:
                raise
            log.warning("local Gemma JSON call (%s) failed; falling back to cloud %s", local_tag, model, exc_info=True)

    if client is None:
        raise RuntimeError(NO_LLM)
    try:
        r = _retry(lambda: client.models.generate_content(
            model=model,
            contents=[*(parts or []), prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json", response_schema=schema, temperature=0.1,
                thinking_config=types.ThinkingConfig(thinking_level="minimal") if quick else None,
            ),
        ))
        record_stat(org, "cloud_llm_calls", 1)
        record_stat(org, "cloud_chars", len(prompt) + len(r.text or ""))
        return r.parsed
    except Exception as e:
        if transient(e) and cfg["mode"] == "smart_cost" and ollama_reachable(cfg["ollama_url"]):
            local_tag = _local_model_for(cfg, model, has_media)
            log.warning("cloud %s hit %s; falling back to local %s", model, type(e).__name__, local_tag)
            record_stat(org, "fallbacks_to_local", 1)
            raw = _ollama_chat(prompt, ollama_url=cfg["ollama_url"], model_tag=local_tag, org_id=org, schema=schema, parts=parts, temperature=0.1)
            return schema.model_validate_json(_extract_json_object(raw))
        raise


def generate_json_hedged(prompt: str, schema, model: str = FAST_MODEL, hedge_after: float = 3.5, limit: float = 20.0):
    """Tail-latency guard for live answers: on local Ollama (single GPU queue) run once without duplicating load;
    on cloud Gemini fire a hedged backup call after `hedge_after` seconds."""
    from concurrent.futures import FIRST_COMPLETED, wait

    org = get_org_context()
    cfg = get_org_ai_config(org)
    if _prefer_local(cfg, model, False):
        return generate_json(prompt, schema, model, None, True)

    ctx1 = contextvars.copy_context()
    first = _pool.submit(ctx1.run, generate_json, prompt, schema, model, None, True)
    done, _ = wait([first], timeout=hedge_after)
    if done:
        return first.result()
    ctx2 = contextvars.copy_context()
    second = _pool.submit(ctx2.run, generate_json, prompt, schema, model, None, True)
    done, _ = wait([first, second], timeout=limit, return_when=FIRST_COMPLETED)
    if not done:
        raise TimeoutError("answer took too long")
    return next(iter(done)).result()


def generate_text(prompt: str, model: str = FAST_MODEL) -> str:
    org = get_org_context()
    cfg = get_org_ai_config(org)
    if _prefer_local(cfg, model, False):
        local_tag = _local_model_for(cfg, model, False)
        try:
            return _ollama_chat(prompt, ollama_url=cfg["ollama_url"], model_tag=local_tag, org_id=org, temperature=0.3)
        except Exception:
            if cfg["mode"] == "full_local" or client is None:
                raise
            log.warning("local Gemma text call (%s) failed; falling back to cloud %s", local_tag, model, exc_info=True)
    if client is None:
        raise RuntimeError(NO_LLM)
    try:
        r = _retry(lambda: client.models.generate_content(
            model=model, contents=prompt, config=types.GenerateContentConfig(temperature=0.3)
        ))
        out = r.text or ""
        record_stat(org, "cloud_llm_calls", 1)
        record_stat(org, "cloud_chars", len(prompt) + len(out))
        return out
    except Exception as e:
        if transient(e) and cfg["mode"] == "smart_cost" and ollama_reachable(cfg["ollama_url"]):
            local_tag = _local_model_for(cfg, model, False)
            record_stat(org, "fallbacks_to_local", 1)
            return _ollama_chat(prompt, ollama_url=cfg["ollama_url"], model_tag=local_tag, org_id=org, temperature=0.3)
        raise


def generate_multimodal_text(prompt: str, parts: list | None = None, model: str = VISION_MODEL, temperature: float = 0.0) -> str:
    """Unified multimodal text/transcription helper (replaces direct `ai.client.models.generate_content` calls)."""
    org = get_org_context()
    cfg = get_org_ai_config(org)
    if _prefer_local(cfg, model, bool(parts)):
        local_tag = _local_model_for(cfg, model, bool(parts))
        try:
            return _ollama_chat(prompt, ollama_url=cfg["ollama_url"], model_tag=local_tag, org_id=org, parts=parts, temperature=temperature)
        except Exception:
            if cfg["mode"] == "full_local" or client is None:
                raise
            log.warning("local multimodal text (%s) failed; falling back to cloud %s", local_tag, model, exc_info=True)
    if client is None:
        raise RuntimeError(NO_LLM)
    r = _retry(lambda: client.models.generate_content(
        model=model, contents=[*(parts or []), prompt], config=types.GenerateContentConfig(temperature=temperature)
    ))
    out = r.text or ""
    record_stat(org, "cloud_llm_calls", 1)
    record_stat(org, "cloud_chars", len(prompt) + len(out))
    return out


_CODE = re.compile(r"\b[A-Za-z]{1,6}(?:[-/][A-Za-z0-9]+)+\b|\b\d{3,}\b")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = set("the a an and or of to in on for is are was were be by with at from this that it i you we he she they me my our your what which who when where how did do does find show tell about latest last".split())


def keywords(text: str) -> list[str]:
    """Identifiers (drawing numbers, job numbers, heat numbers) plus meaningful words, lowercased."""
    toks = {m.group(0).lower() for m in _CODE.finditer(text)}
    for code in list(toks):
        toks.update(p for p in re.split(r"[-/]", code) if len(p) >= 3)
    toks.update(w for w in _WORD.findall(text.lower()) if len(w) >= 4 and w not in _STOP)
    return sorted(toks)[:40]


def fmt_ist(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.astimezone(TZ).strftime("%a %d %b %Y, %I:%M %p IST")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
