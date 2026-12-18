"""Enterprise Local Gemma & EmbeddingGemma Cost Optimizer (`Admin -> AI & Cost`).

Profiles a workspace's real 30-day usage history (`audit_log`, `files`, `records`, `research_runs`, `shortcuts`,
`decisions`, `chunks`), probes the laptop/host hardware and local Ollama daemon, recommends the optimal Gemma +
`embeddinggemma` (768-d) configuration to minimize Cloud AI spend, and manages model pull, runtime activation, and
idempotent 768-d workspace vector re-indexing.
"""
import logging
import os
import platform
import re
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import ai, archive, demo
from .admin import admin_user
from .config import EMBED_MODEL, LOCAL_EMBED_MODEL, LOCAL_MODE, OLLAMA_BASE_URL, TZ
from .firebase import FieldFilter, Vector, audit, db, set_org_context

log = logging.getLogger("saathi.gemma")
router = APIRouter(prefix="/api/admin/ai")

# Curated Gemma models for laptop & workstation deployment via Ollama
GEMMA_CATALOG: list[dict] = [
    {
        "tag": "gemma4:e2b",
        "name": "Gemma 4 E2B",
        "tier": "Ultra-Light Cost Saver",
        "params": "2.3B effective",
        "ram_gb": 2.5,
        "min_host_ram_gb": 8,
        "context_k": 128,
        "modalities": ["text", "image", "audio"],
        "tool_tier": "basic",
        "speed": "~90 tok/s on Apple Silicon",
        "best_for": "Fast scope checks, promise/decision classifiers, session titles, and simple Q&A on 8 GB+ laptops.",
    },
    {
        "tag": "gemma4:e4b",
        "name": "Gemma 4 E4B",
        "tier": "Everyday Plant Copilot",
        "params": "4.5B effective",
        "ram_gb": 4.8,
        "min_host_ram_gb": 12,
        "context_k": 128,
        "modalities": ["text", "image", "audio"],
        "tool_tier": "native",
        "speed": "~60 tok/s on 16 GB laptop",
        "best_for": "Balanced Hinglish Q&A, 17-tool ADK turns, Shortcuts, and Snap-to-Record on 16 GB laptops.",
    },
    {
        "tag": "gemma4:12b",
        "name": "Gemma 4 12B",
        "tier": "Multimodal Engineering & QA",
        "params": "12B unified",
        "ram_gb": 8.8,
        "min_host_ram_gb": 16,
        "context_k": 256,
        "modalities": ["text", "image", "audio"],
        "tool_tier": "strong",
        "speed": "~32 tok/s on 24 GB+ laptop",
        "best_for": "Workspaces heavy on engineering drawings, MTC Spec Check PDFs, defect photos, and multi-tool flows.",
    },
    {
        "tag": "gemma4:26b-a4b",
        "name": "Gemma 4 26B-A4B (MoE)",
        "tier": "Full Agentic & Research",
        "params": "25.2B total · 3.8B active",
        "ram_gb": 17.0,
        "min_host_ram_gb": 32,
        "context_k": 256,
        "modalities": ["text", "image"],
        "tool_tier": "frontier",
        "speed": "~55 tok/s (4B active MoE)",
        "best_for": "32 GB+ laptops/workstations running multi-agent Saathi Research, decision briefs, and complex synthesis.",
    },
    {
        "tag": "gemma3:4b",
        "name": "Gemma 3 4B",
        "tier": "Legacy Compact",
        "params": "4B dense",
        "ram_gb": 3.3,
        "min_host_ram_gb": 8,
        "context_k": 128,
        "modalities": ["text", "image"],
        "tool_tier": "prompt_mixin",
        "speed": "~65 tok/s",
        "best_for": "Existing Gemma 3 Ollama installations on 8–16 GB machines (uses ADK Gemma3Ollama tool adapter).",
    },
    {
        "tag": "gemma3:12b",
        "name": "Gemma 3 12B",
        "tier": "Legacy Workstation",
        "params": "12B dense",
        "ram_gb": 8.5,
        "min_host_ram_gb": 16,
        "context_k": 128,
        "modalities": ["text", "image"],
        "tool_tier": "prompt_mixin",
        "speed": "~30 tok/s",
        "best_for": "Existing Gemma 3 12B Ollama installations (uses ADK Gemma3Ollama tool adapter).",
    },
]

EMBED_CATALOG: list[dict] = [
    {
        "tag": "embeddinggemma",
        "name": "EmbeddingGemma 300M",
        "ram_gb": 0.4,
        "dimensions": 768,
        "languages": "100+ languages (English, Hindi, Hinglish)",
        "best_for": "Drop-in 768-d local vector embeddings for chats, drawings, knowledge hub, and plant memory at $0 cost.",
    }
]

ALLOWED_MODEL_TAGS = {m["tag"] for m in GEMMA_CATALOG} | {m["tag"] for m in EMBED_CATALOG}

# Transparent unit cost assumptions (USD) used to estimate monthly Cloud API spend vs Local Gemma savings.
# Shown directly in the UI alongside estimates (same transparency principle as impact.py ASSUME).
COST_ASSUMPTIONS_USD = {
    "fast_op_usd": 0.00035,         # scope check / promise classifier / session title / shortcut draft
    "simple_qa_usd": 0.0022,        # 1-turn prefetched Gemini Flash answer (~4.5k input + 400 output tokens)
    "agentic_qa_usd": 0.0065,       # multi-tool Gemini Flash turn (~12k tokens across 2-4 tool calls)
    "vision_doc_usd": 0.0140,       # Document AI OCR (~3 pages) + multimodal Gemini Vision extraction
    "research_run_usd": 0.0650,     # 5-6 parallel researcher waves + verifying critic
    "embed_per_1k_ops_usd": 0.12,   # document chunk + query embeddings + vector serving overhead
}

_HINGLISH_RE = re.compile(
    r"\b(kya|hai|hain|mein|aur|nahi|karo|bhej|kal|subah|shaam|kaise|kab|kaun|kitna|batao|dikhao|chahiye)\b|[\u0900-\u097F]",
    re.I,
)

_pull_lock = threading.Lock()
_pull_jobs: dict[tuple[str, str], dict] = {}      # (org_id, tag) -> {status, detail, started_at, updated_at}
_reindex_lock = threading.Lock()
_reindex_jobs: dict[str, dict] = {}               # org_id -> {status, done, total, embed_model, error, updated_at}


def _writable_admin(admin=Depends(admin_user)) -> dict:
    """Protects the shared public demo workspace on Cloud Run, while allowing local laptop (`SAATHI_LOCAL=1`) admins to activate models."""
    if not LOCAL_MODE:
        demo.guard(admin)
    return admin


def _org_q(col: str, org_id: str):
    return db.collection(col).where(filter=FieldFilter("org_id", "==", org_id))


def analyze_usage(org_id: str, days: int = 30) -> dict:
    """Profiles the enterprise's real historical workload mix from Firestore / LocalDB."""
    days = max(7, min(int(days), 365))
    since = datetime.now(TZ) - timedelta(days=days)

    def _in_window(ts) -> bool:
        if not isinstance(ts, datetime):
            return False
        ts_tz = ts if ts.tzinfo else ts.replace(tzinfo=TZ)
        return ts_tz >= since

    asks = [s.to_dict() for s in _org_q("audit_log", org_id).where(filter=FieldFilter("kind", "==", "assistant")).stream()]
    recent_asks = [a for a in asks if _in_window(a.get("ts"))]

    simple_qa = 0
    agentic_ops = 0
    hinglish_queries = 0
    tool_counts: Counter = Counter()
    for a in recent_asks:
        tools = [t for t in (a.get("tools") or []) if t != "scope_check"]
        tool_counts.update(tools)
        q = a.get("query") or ""
        if _HINGLISH_RE.search(q):
            hinglish_queries += 1
        if len(tools) >= 2 or any(t in ("plant_data", "spec_check", "standards_library", "find_decisions") for t in tools):
            agentic_ops += 1
        else:
            simple_qa += 1

    files = [s.to_dict() for s in _org_q("files", org_id).stream()]
    recent_files = [f for f in files if _in_window(f.get("ts"))]
    vision_docs = sum(
        1 for f in (recent_files or files)
        if (f.get("mime") or "").startswith("image/") or (f.get("mime") == "application/pdf")
    )

    records = [s.to_dict() for s in _org_q("records", org_id).stream()]
    recent_records = [r for r in records if _in_window(r.get("created_at")) and not r.get("demo_history")]

    decisions = [s.to_dict() for s in _org_q("decisions", org_id).stream()]
    recent_decisions = [d for d in decisions if _in_window(d.get("decided_at"))]

    tasks = [s.to_dict() for s in _org_q("tasks", org_id).stream()]
    promises = [t for t in tasks if t.get("kind") == "promise" and _in_window(t.get("created_at"))]

    research_runs = [s.to_dict() for s in _org_q("research_runs", org_id).stream()]
    recent_research = [r for r in research_runs if _in_window(r.get("created_at") or r.get("started_at"))]

    chunks = [s.to_dict() for s in _org_q("chunks", org_id).stream()]
    embed_breakdown: Counter = Counter()
    default_legacy_space = ai.OFFLINE_EMBED_ID if (LOCAL_MODE and ai.embed_client is None) else EMBED_MODEL
    for c in chunks:
        embed_breakdown[c.get("embed_model") or default_legacy_space] += 1

    # Every ask runs 1 scope check + ~0.4 session titles; promises + decisions reflect background chat signal classifiers
    fast_ops = len(recent_asks) + int(len(recent_asks) * 0.4) + (len(promises) + len(recent_decisions)) * 3 + len(recent_records)
    vision_ops = len(recent_files) + sum(1 for r in recent_records if r.get("media"))
    research_ops = len(recent_research)
    embed_ops = len(chunks) + len(recent_asks) * 2 + research_ops * 8

    total_weighted = simple_qa + agentic_ops + vision_ops + research_ops + max(1, fast_ops // 3)
    is_cold_start = (len(recent_asks) + vision_ops + research_ops) < 5

    if is_cold_start:
        # Inspect total seeded/historical footprint if recent 30d window is quiet
        if len(files) >= 4 and len(records) >= 3:
            profile_kind = "vision_and_quality"
            profile_label = "Manufacturing QA & Drawings Profile"
        else:
            profile_kind = "cold_start"
            profile_label = "Starter Team Profile (Low Initial Volume)"
    elif research_ops >= 4 or (agentic_ops > 0 and agentic_ops >= simple_qa and agentic_ops >= vision_ops):
        profile_kind = "agentic_and_research"
        profile_label = "Multi-Tool Agentic & Research Heavy"
    elif vision_ops >= max(5, (simple_qa + agentic_ops) // 2):
        profile_kind = "vision_and_quality"
        profile_label = "Engineering Drawings, MTCs & Vision Heavy"
    else:
        profile_kind = "chat_and_tasks"
        profile_label = "Everyday Chat, Promises & Quick Lookup Heavy"

    return {
        "window_days": days,
        "profile_kind": profile_kind,
        "profile_label": profile_label,
        "is_cold_start": is_cold_start,
        "counts": {
            "fast_ops": fast_ops,
            "simple_qa": simple_qa,
            "agentic_ops": agentic_ops,
            "vision_ops": vision_ops,
            "research_ops": research_ops,
            "embed_ops": embed_ops,
            "total_questions": len(recent_asks),
            "total_files": len(files),
            "indexed_chunks": len(chunks),
        },
        "shares_pct": {
            "fast_and_simple": round((( max(1, fast_ops // 3) + simple_qa) / max(1, total_weighted)) * 100),
            "agentic": round((agentic_ops / max(1, total_weighted)) * 100),
            "vision": round((vision_ops / max(1, total_weighted)) * 100),
            "research": round((research_ops / max(1, total_weighted)) * 100),
        },
        "hinglish_pct": round((hinglish_queries / len(recent_asks)) * 100) if recent_asks else 0,
        "top_tools": [name for name, _ in tool_counts.most_common(5)],
        "chunk_embed_models": dict(embed_breakdown),
    }


def _host_hardware(client_ram_gb: float | None = None) -> dict:
    """Detects laptop/server RAM & CPU locally; on Cloud Run (`K_SERVICE`), uses `client_ram_gb` from the admin's browser."""
    on_cloud_run = bool(os.getenv("K_SERVICE"))
    ram_gb: float | None = None
    cpu_brand = platform.processor() or platform.machine() or "CPU"
    cores = os.cpu_count() or 4

    if not on_cloud_run:
        sys_name = platform.system()
        if sys_name == "Darwin":
            try:
                mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=1.5).strip())
                ram_gb = round(mem_bytes / (1024 ** 3), 1)
            except Exception:
                pass
            try:
                brand = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True, timeout=1.5).strip()
                if brand:
                    cpu_brand = brand
            except Exception:
                pass
        elif sys_name == "Linux" and os.path.exists("/proc/meminfo"):
            try:
                with open("/proc/meminfo", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            kb = int(line.split()[1])
                            ram_gb = round(kb / (1024 ** 2), 1)
                            break
            except Exception:
                pass

    effective_ram = ram_gb if (ram_gb and not on_cloud_run) else (client_ram_gb or 16.0)
    return {
        "on_cloud_run": on_cloud_run,
        "detected_ram_gb": ram_gb if not on_cloud_run else None,
        "effective_ram_gb": round(float(effective_ram), 1),
        "usable_model_ram_gb": round(float(effective_ram) * 0.60, 1),
        "cpu": cpu_brand if not on_cloud_run else "Browser / Laptop Target",
        "cores": cores if not on_cloud_run else None,
    }


def inspect_ollama(ollama_url: str) -> dict:
    try:
        base = ai.validate_ollama_url(ollama_url)
    except ValueError as e:
        return {"url": ollama_url, "reachable": False, "installed": [], "error": str(e)}
    try:
        r = httpx.get(f"{base}/api/tags", timeout=1.8)
        r.raise_for_status()
        models = []
        for m in r.json().get("models") or []:
            name = (m.get("name") or "").removesuffix(":latest")
            raw_name = m.get("name") or ""
            size_gb = round((m.get("size") or 0) / (1024 ** 3), 2)
            models.append({"name": raw_name, "short": name, "size_gb": size_gb})
        return {"url": base, "reachable": True, "installed": models, "error": None}
    except Exception as e:
        return {"url": base, "reachable": False, "installed": [], "error": f"Could not reach Ollama at {base} ({type(e).__name__})"}


def estimate_costs(usage: dict) -> dict:
    """Computes transparent 30-day Cloud API cost vs Smart Hybrid vs Full Local Gemma ($0)."""
    c = usage["counts"]
    scale_note = None
    # When a workspace was just created or seeded with <10 queries, also show a realistic 25-person plant monthly projection
    # alongside the exact measured numbers so admins can plan real monthly TCO.
    if c["total_questions"] < 10 and c["vision_ops"] < 5:
        q_fast, q_simple, q_agentic, q_vision, q_research, q_embed = 1800, 650, 250, 120, 18, 25000
        scale_note = "Projected for an active 25-member plant team (current 30-day history has fewer than 10 queries)."
    else:
        scale = 30.0 / max(1, usage["window_days"])
        q_fast = int(c["fast_ops"] * scale)
        q_simple = int(c["simple_qa"] * scale)
        q_agentic = int(c["agentic_ops"] * scale)
        q_vision = int(c["vision_ops"] * scale)
        q_research = int(c["research_ops"] * scale)
        q_embed = int(c["embed_ops"] * scale)

    a = COST_ASSUMPTIONS_USD
    cloud_fast = q_fast * a["fast_op_usd"]
    cloud_simple = q_simple * a["simple_qa_usd"]
    cloud_agentic = q_agentic * a["agentic_qa_usd"]
    cloud_vision = q_vision * a["vision_doc_usd"]
    cloud_research = q_research * a["research_run_usd"]
    cloud_embed = (q_embed / 1000.0) * a["embed_per_1k_ops_usd"]

    cloud_total = round(cloud_fast + cloud_simple + cloud_agentic + cloud_vision + cloud_research + cloud_embed, 2)
    # Smart Cost offloads 100% of fast_ops + ~85% of simple_qa + embeddings (when local embed enabled) to local Gemma
    smart_without_local_embed = round(cloud_simple * 0.15 + cloud_agentic + cloud_vision + cloud_research + cloud_embed, 2)
    smart_with_local_embed = round(cloud_simple * 0.15 + cloud_agentic + cloud_vision + cloud_research, 2)
    full_local_total = 0.0

    def _pct(new_val: float) -> int:
        if cloud_total <= 0:
            return 100 if new_val == 0 else 0
        return max(0, min(100, round(((cloud_total - new_val) / cloud_total) * 100)))

    return {
        "cloud_monthly_usd": cloud_total,
        "smart_cost_monthly_usd": smart_with_local_embed,
        "smart_cost_cloud_embed_usd": smart_without_local_embed,
        "full_local_monthly_usd": full_local_total,
        "smart_savings_usd": round(max(0.0, cloud_total - smart_with_local_embed), 2),
        "smart_savings_pct": _pct(smart_with_local_embed),
        "full_local_savings_usd": cloud_total,
        "full_local_savings_pct": 100,
        "scale_note": scale_note,
        "assumptions_usd": a,
        "monthly_volume": {
            "fast_ops": q_fast,
            "simple_qa": q_simple,
            "agentic_ops": q_agentic,
            "vision_ops": q_vision,
            "research_ops": q_research,
            "embed_ops": q_embed,
        },
    }


def recommend_stack(usage: dict, hw: dict, ollama: dict) -> dict:
    """Deterministically selects the best-fit laptop Gemma + EmbeddingGemma stack from usage history & host RAM."""
    ram = hw["effective_ram_gb"]
    usable = hw["usable_model_ram_gb"]  # 60% ceiling leaves >=40% RAM for OS, browser, and Saathi
    kind = usage["profile_kind"]
    installed_names = {m["short"] for m in ollama.get("installed") or []} | {m["name"] for m in ollama.get("installed") or []}

    # 1. Pick highest-capability model that fits safely inside `usable` RAM and matches `profile_kind`
    embed_ram = EMBED_CATALOG[0]["ram_gb"]
    budget = max(2.5, usable - embed_ram)

    if budget < 4.6:
        agent_tag = "gemma4:e2b"
        fast_tag = "gemma4:e2b"
        vision_tag = "gemma4:e2b"
    elif budget < 8.6:
        agent_tag = "gemma4:e4b"
        fast_tag = "gemma4:e2b"
        vision_tag = "gemma4:e4b"
    elif budget < 17.0:
        if kind in ("vision_and_quality", "agentic_and_research"):
            agent_tag = "gemma4:12b"
            vision_tag = "gemma4:12b"
        else:
            agent_tag = "gemma4:e4b"
            vision_tag = "gemma4:e4b"
        fast_tag = "gemma4:e4b" if budget >= 11.0 else "gemma4:e2b"
    else:
        if kind == "agentic_and_research":
            agent_tag = "gemma4:26b-a4b"
            vision_tag = "gemma4:12b"
        elif kind == "vision_and_quality":
            agent_tag = "gemma4:12b"
            vision_tag = "gemma4:12b"
        else:
            agent_tag = "gemma4:e4b"
            vision_tag = "gemma4:e4b"
        fast_tag = "gemma4:e4b"

    # Recommend full_local ($0) for laptops/local mode or light-research orgs; smart_cost when heavy multi-agent research runs on cloud
    if LOCAL_MODE and ai.client is None:
        rec_mode = "full_local"
    elif kind == "agentic_and_research" and usage["counts"]["research_ops"] >= 4 and ai.client is not None:
        rec_mode = "smart_cost"
    else:
        rec_mode = "full_local"

    meta = next(m for m in GEMMA_CATALOG if m["tag"] == agent_tag)
    total_ram_needed = round(meta["ram_gb"] + embed_ram, 1)

    reasons: list[str] = [
        f"Usage profile is “{usage['profile_label']}” ({usage['shares_pct']['fast_and_simple']}% fast signals & quick Q&A, "
        f"{usage['shares_pct']['agentic']}% multi-tool, {usage['shares_pct']['vision']}% drawings/vision).",
        f"{meta['name']} + EmbeddingGemma uses ~{total_ram_needed} GB RAM, staying safely within your {usable} GB "
        f"model budget (60% of {ram} GB laptop RAM).",
    ]
    if usage["hinglish_pct"] >= 15:
        reasons.append(
            f"{usage['hinglish_pct']}% of workspace questions use Hindi/Hinglish — {meta['name']} and EmbeddingGemma (100+ languages) handle Hinglish natively."
        )
    if kind == "vision_and_quality":
        reasons.append(
            f"Detected {usage['counts']['total_files']} workspace documents — local PDF rasterization + {vision_tag} Vision eliminates paid Document AI OCR calls in Full Local mode."
        )
    if agent_tag in installed_names and LOCAL_EMBED_MODEL in installed_names:
        reasons.append(f"Both `{agent_tag}` and `{LOCAL_EMBED_MODEL}` are already downloaded in your local Ollama and ready to activate immediately.")
    else:
        missing = [t for t in dict.fromkeys([agent_tag, fast_tag, LOCAL_EMBED_MODEL]) if t not in installed_names]
        reasons.append(f"One-line setup to download missing local weights: `{' && '.join(f'ollama pull {t}' for t in missing)}`.")

    return {
        "recommended_mode": rec_mode,
        "agent_model": agent_tag,
        "fast_model": fast_tag,
        "vision_model": vision_tag,
        "embed_model": LOCAL_EMBED_MODEL,
        "use_local_embed": True,
        "total_ram_gb": total_ram_needed,
        "reasons": reasons,
        "cli_setup": " && ".join(f"ollama pull {t}" for t in dict.fromkeys([agent_tag, LOCAL_EMBED_MODEL])),
    }


def reindex_status(org_id: str) -> dict:
    with _reindex_lock:
        st = _reindex_jobs.get(org_id)
        return dict(st) if st else {"status": "idle", "done": 0, "total": 0, "embed_model": None, "error": None}


def reindex_workspace_embeddings(org_id: str) -> dict:
    """Idempotent synchronous worker that re-embeds all `chunks` and `record_vecs` for `org_id` into `active_embed_model(org_id)`."""
    set_org_context(org_id)
    target_space = ai.active_embed_model(org_id)
    chunk_snaps = list(_org_q("chunks", org_id).stream())
    rec_snaps = [
        s for s in _org_q("records", org_id).stream()
        if (s.to_dict() or {}).get("type") in ("ncr", "downtime")
    ]
    total = len(chunk_snaps) + len(rec_snaps)
    with _reindex_lock:
        _reindex_jobs[org_id] = {
            "status": "running",
            "done": 0,
            "total": total,
            "embed_model": target_space,
            "error": None,
            "updated_at": datetime.now(TZ).isoformat(),
        }

    done = 0
    try:
        # 1. Re-embed chunks in batches of 32 using their stored context/text
        for start in range(0, len(chunk_snaps), 32):
            batch = chunk_snaps[start : start + 32]
            texts = []
            for snap in batch:
                d = snap.to_dict() or {}
                prefix = " | ".join(x for x in (d.get("file_name"), d.get("section"), d.get("chat_name")) if x)
                body = d.get("text") or ""
                texts.append(f"{prefix}\n{body}".strip() if prefix else body)
            vecs = ai.embed(texts, task="RETRIEVAL_DOCUMENT", org_id=org_id)
            wb = db.batch()
            for snap, vec in zip(batch, vecs):
                wb.update(snap.reference, {"embedding": Vector(vec), "embed_model": target_space})
                d = snap.to_dict() or {}
                d["embedding"] = vec
                d["embed_model"] = target_space
                archive.mirror(snap.id, d, org_id)
            wb.commit()
            done += len(batch)
            with _reindex_lock:
                _reindex_jobs[org_id].update({"done": done, "updated_at": datetime.now(TZ).isoformat()})

        # 2. Re-embed plant memory lessons (`record_vecs`)
        if rec_snaps:
            from .memory import lesson_text

            r_dicts = [s.to_dict() or {} for s in rec_snaps]
            r_vecs = ai.embed([lesson_text(r) for r in r_dicts], task="RETRIEVAL_DOCUMENT", org_id=org_id)
            wb = db.batch()
            for snap, r, vec in zip(rec_snaps, r_dicts, r_vecs):
                wb.set(
                    db.collection("record_vecs").document(snap.id),
                    {"org_id": org_id, "type": r.get("type"), "vec": vec, "embed_model": target_space},
                )
            wb.commit()
            done += len(rec_snaps)

        result = {
            "status": "done",
            "done": done,
            "total": total,
            "embed_model": target_space,
            "error": None,
            "updated_at": datetime.now(TZ).isoformat(),
        }
        with _reindex_lock:
            _reindex_jobs[org_id] = result
        return result
    except Exception as e:
        log.exception("workspace embedding reindex failed for %s", org_id)
        err_state = {
            "status": "failed",
            "done": done,
            "total": total,
            "embed_model": target_space,
            "error": str(e)[:240],
            "updated_at": datetime.now(TZ).isoformat(),
        }
        with _reindex_lock:
            _reindex_jobs[org_id] = err_state
        return err_state


def start_background_reindex(org_id: str) -> dict:
    cur = reindex_status(org_id)
    if cur.get("status") == "running":
        return cur
    with _reindex_lock:
        _reindex_jobs[org_id] = {
            "status": "running",
            "done": 0,
            "total": 0,
            "embed_model": ai.active_embed_model(org_id),
            "error": None,
            "updated_at": datetime.now(TZ).isoformat(),
        }
    threading.Thread(target=reindex_workspace_embeddings, args=(org_id,), daemon=True, name=f"reindex-{org_id}").start()
    return reindex_status(org_id)


# ---------------- Request / Response Schemas & Routes ----------------

class ActivateAiIn(BaseModel):
    mode: Literal["cloud", "smart_cost", "full_local"]
    ollama_url: str = OLLAMA_BASE_URL
    agent_model: str = "gemma4:e4b"
    fast_model: str = "gemma4:e2b"
    vision_model: str | None = None
    use_local_embed: bool = True
    local_embed_model: str = LOCAL_EMBED_MODEL
    reindex: bool = True


class PullModelIn(BaseModel):
    model: str = Field(description="Allow-listed Gemma or EmbeddingGemma tag, e.g. gemma4:e4b or embeddinggemma")
    ollama_url: str | None = None


@router.get("/status")
def ai_status(
    days: int = Query(default=30, ge=7, le=365),
    client_ram_gb: float | None = Query(default=None, ge=2.0, le=512.0),
    ollama_url: str | None = Query(default=None),
    admin=Depends(admin_user),
):
    org_id = admin["org_id"]
    active = ai.get_org_ai_config(org_id)
    probe_url = (ollama_url or active.get("ollama_url") or OLLAMA_BASE_URL).strip()
    ai.invalidate_ollama_cache(probe_url)
    usage = analyze_usage(org_id, days=days)
    hw = _host_hardware(client_ram_gb=client_ram_gb)
    ollama = inspect_ollama(probe_url)
    rec = recommend_stack(usage, hw, ollama)
    costs = estimate_costs(usage)
    active_space = ai.active_embed_model(org_id)
    chunk_models = usage["chunk_embed_models"]
    mismatched_chunks = sum(cnt for m, cnt in chunk_models.items() if m != active_space)

    with _pull_lock:
        pulls = {tag: dict(info) for (o, tag), info in _pull_jobs.items() if o == org_id}

    return {
        "active_config": {**active, "active_embed_space": active_space},
        "catalog": {"llm": GEMMA_CATALOG, "embed": EMBED_CATALOG},
        "usage": usage,
        "hardware": hw,
        "ollama": ollama,
        "recommendation": rec,
        "costs": costs,
        "runtime_stats": ai.get_runtime_stats(org_id),
        "vector_index": {
            "active_embed_space": active_space,
            "total_chunks": usage["counts"]["indexed_chunks"],
            "by_model": chunk_models,
            "needs_reindex": mismatched_chunks > 0,
            "mismatched_chunks": mismatched_chunks,
            "reindex": reindex_status(org_id),
        },
        "pulls": pulls,
        "can_modify": LOCAL_MODE or not demo.is_demo(admin),
    }


@router.post("/pull")
def pull_model(body: PullModelIn, admin=Depends(_writable_admin)):
    org_id = admin["org_id"]
    tag = body.model.strip()
    if tag not in ALLOWED_MODEL_TAGS:
        raise HTTPException(400, f"Model “{tag}” is not in the approved Gemma / EmbeddingGemma catalog")
    active = ai.get_org_ai_config(org_id)
    try:
        base = ai.validate_ollama_url(body.ollama_url or active["ollama_url"])
    except ValueError as e:
        raise HTTPException(400, str(e))

    key = (org_id, tag)
    with _pull_lock:
        if (_pull_jobs.get(key) or {}).get("status") == "pulling":
            return {"ok": True, "pull": _pull_jobs[key]}
        _pull_jobs[key] = {
            "model": tag,
            "status": "pulling",
            "detail": f"Downloading {tag} via Ollama…",
            "updated_at": datetime.now(TZ).isoformat(),
        }

    def _run_pull():
        try:
            r = httpx.post(f"{base}/api/pull", json={"name": tag, "stream": False}, timeout=1800.0)
            r.raise_for_status()
            ai.invalidate_ollama_cache(base)
            with _pull_lock:
                _pull_jobs[key] = {
                    "model": tag,
                    "status": "done",
                    "detail": f"{tag} is installed and ready.",
                    "updated_at": datetime.now(TZ).isoformat(),
                }
        except Exception as e:
            log.warning("ollama pull %s failed", tag, exc_info=True)
            with _pull_lock:
                _pull_jobs[key] = {
                    "model": tag,
                    "status": "failed",
                    "detail": f"Pull failed: {str(e)[:200]}",
                    "updated_at": datetime.now(TZ).isoformat(),
                }

    threading.Thread(target=_run_pull, daemon=True, name=f"pull-{tag}").start()
    audit(admin, "workspace.ai_model_pull", tag, ollama_url=base)
    return {"ok": True, "pull": _pull_jobs[key]}


@router.post("/activate")
def activate_ai_config(body: ActivateAiIn, admin=Depends(_writable_admin)):
    org_id = admin["org_id"]
    for label, tag in (("agent_model", body.agent_model), ("fast_model", body.fast_model)):
        if tag.strip() not in ALLOWED_MODEL_TAGS:
            raise HTTPException(400, f"Unsupported {label}: {tag}")
    vision_tag = (body.vision_model or body.agent_model).strip()
    if vision_tag not in ALLOWED_MODEL_TAGS:
        raise HTTPException(400, f"Unsupported vision_model: {vision_tag}")
    embed_tag = body.local_embed_model.strip()
    if embed_tag not in ALLOWED_MODEL_TAGS:
        raise HTTPException(400, f"Unsupported local_embed_model: {embed_tag}")

    try:
        validated_url = ai.validate_ollama_url(body.ollama_url)
    except ValueError as e:
        raise HTTPException(400, str(e))

    use_local_embed = True if body.mode == "full_local" else bool(body.use_local_embed and body.mode != "cloud")
    if body.mode == "full_local" and not ai.ollama_reachable(validated_url, timeout=1.8):
        raise HTTPException(
            400,
            f"Ollama isn't reachable at {validated_url} yet. Start `ollama serve` on your laptop (and pull {body.agent_model}) "
            "or choose Smart Hybrid / Cloud mode.",
        )

    prev_space = ai.active_embed_model(org_id)
    saved_cfg = {
        "mode": body.mode,
        "ollama_url": validated_url,
        "agent_model": body.agent_model.strip(),
        "fast_model": body.fast_model.strip(),
        "vision_model": vision_tag,
        "use_local_embed": use_local_embed,
        "local_embed_model": embed_tag,
        "embed_model": embed_tag if use_local_embed else EMBED_MODEL,
        "updated_at": datetime.now(TZ).isoformat(),
        "updated_by": admin["name"],
    }
    db.collection("orgs").document(org_id).update({"settings.ai_config": saved_cfg})
    ai.invalidate_ai_config(org_id)
    ai.invalidate_ollama_cache(validated_url)

    new_space = ai.active_embed_model(org_id)
    reindex_job = None
    if body.reindex and new_space != prev_space:
        reindex_job = start_background_reindex(org_id)

    audit(admin, "workspace.ai_config_updated", body.mode, agent_model=saved_cfg["agent_model"], embed_model=saved_cfg["embed_model"])
    return {"ok": True, "ai_config": saved_cfg, "active_embed_space": new_space, "reindex": reindex_job or reindex_status(org_id)}


@router.post("/reindex")
def trigger_reindex(admin=Depends(_writable_admin)):
    org_id = admin["org_id"]
    job = start_background_reindex(org_id)
    audit(admin, "workspace.ai_reindex_started", job.get("embed_model") or "")
    return {"ok": True, "reindex": job}
