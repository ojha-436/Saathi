"""End-to-end evaluation & verification suite for Enterprise Local Gemma & EmbeddingGemma Cost Optimizer.

Runs completely offline in an isolated temporary `SAATHI_LOCAL=1` directory with an in-process mock Ollama server — never
touches live Firestore or local `.local/` data.

Run:
    cd agent && uv run python -m eval.gemma_cost_eval
"""
import hashlib
import json
import math
import os
import sys
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Configure isolated local mode BEFORE importing `app.*`
_TMP_DIR = tempfile.mkdtemp(prefix="saathi_gemma_eval_")
os.environ["SAATHI_LOCAL"] = "1"
os.environ["LOCAL_DATA_DIR"] = _TMP_DIR
os.environ["GEMINI_API_KEY"] = ""
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import ai, gemma_advisor  # noqa: E402
from app.config import EMBED_DIM, TZ  # noqa: E402
from app.firebase import Vector, auth, db, set_org_context  # noqa: E402
from app.ingest import Signal  # noqa: E402
from app.main import app  # noqa: E402
from app.search import search  # noqa: E402
from app.specs import MtcOut  # noqa: E402


def _mock_vec(text: str) -> list[float]:
    vec = [0.0] * EMBED_DIM
    for tok in text.lower().split():
        h = int.from_bytes(hashlib.sha256(tok.encode()).digest()[:8], "big")
        vec[h % EMBED_DIM] += 1.5 if (h & 1) else -1.5
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class _MockOllamaHandler(BaseHTTPRequestHandler):
    """Implements Ollama's `/api/tags`, `/api/pull`, `/api/embed`, and `/api/chat` endpoints (including LiteLLM tool calls)."""

    seen_embed_prefixes: list[str] = []
    seen_pdf_images: int = 0
    pulled_models: list[str] = []

    def log_message(self, format, *args):  # silence test HTTP logs
        return

    def _send(self, code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/tags"):
            self._send(
                200,
                {
                    "models": [
                        {"name": "gemma4:e4b", "size": int(4.8 * 1024 ** 3)},
                        {"name": "gemma4:e2b", "size": int(2.5 * 1024 ** 3)},
                        {"name": "embeddinggemma:latest", "size": int(0.38 * 1024 ** 3)},
                    ]
                },
            )
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")

        if self.path == "/api/show":
            self._send(200, {"capabilities": ["completion", "tools", "vision"], "model_info": {}})
            return

        if self.path == "/api/pull":
            _MockOllamaHandler.pulled_models.append(body.get("name", ""))
            self._send(200, {"status": "success"})
            return

        if self.path == "/api/embed":
            inputs = body.get("input") or []
            if isinstance(inputs, str):
                inputs = [inputs]
            _MockOllamaHandler.seen_embed_prefixes.extend(inputs)
            self._send(200, {"model": body.get("model"), "embeddings": [_mock_vec(t) for t in inputs]})
            return

        if self.path == "/v1/chat/completions":
            msgs = body.get("messages") or []
            all_text = json.dumps(msgs)
            has_tool_result = any(m.get("role") == "tool" for m in msgs) or "Bogie Side Frame GA" in all_text
            tools_offered = body.get("tools") or []
            model_name = body.get("model") or "gemma4:e4b"

            if tools_offered and not has_tool_result and "SRC-BF-2041" in all_text:
                if body.get("stream"):
                    sse1 = {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_rev_1",
                                            "type": "function",
                                            "function": {
                                                "name": "revision_status",
                                                "arguments": '{"drawing_no":"SRC-BF-2041"}',
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                    sse2 = {
                        "id": "chatcmpl-1",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                    payload = (f"data: {json.dumps(sse1)}\n\ndata: {json.dumps(sse2)}\n\ndata: [DONE]\n\n").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self._send(
                    200,
                    {
                        "id": "chatcmpl-1",
                        "object": "chat.completion",
                        "created": 1700000000,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_rev_1",
                                            "type": "function",
                                            "function": {"name": "revision_status", "arguments": '{"drawing_no":"SRC-BF-2041"}'},
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                    },
                )
                return

            final_text = "Drawing **SRC-BF-2041** is currently at **Rev C** (approved by Amit Sharma); Rev B is superseded [file:file_rev_c]."
            if body.get("stream"):
                sse1 = {
                    "id": "chatcmpl-2",
                    "object": "chat.completion.chunk",
                    "created": 1700000001,
                    "model": model_name,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": final_text}, "finish_reason": None}],
                }
                sse2 = {
                    "id": "chatcmpl-2",
                    "object": "chat.completion.chunk",
                    "created": 1700000001,
                    "model": model_name,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                payload = (f"data: {json.dumps(sse1)}\n\ndata: {json.dumps(sse2)}\n\ndata: [DONE]\n\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self._send(
                200,
                {
                    "id": "chatcmpl-2",
                    "object": "chat.completion",
                    "created": 1700000001,
                    "model": model_name,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": final_text}, "finish_reason": "stop"}],
                },
            )
            return

        if self.path == "/api/chat":
            msgs = body.get("messages") or []
            last_msg = msgs[-1] if msgs else {}
            content_str = str(last_msg.get("content") or "")
            if last_msg.get("images"):
                _MockOllamaHandler.seen_pdf_images += len(last_msg["images"])

            # 1. Structured JSON schema requests (`ai.generate_json`)
            fmt = body.get("format")
            if isinstance(fmt, dict):
                props = set((fmt.get("properties") or {}).keys())
                if "about_work" in props:  # scope.Verdict
                    reply = json.dumps({"about_work": True, "kind": "work", "hinglish": False})
                elif "is_commitment" in props:  # ingest.Signal
                    reply = json.dumps({
                        "is_commitment": True,
                        "committer": "Rahul",
                        "action": "Send updated casting PO",
                        "due_at": "2026-12-19T18:00:00+05:30",
                        "confidence": 0.92,
                        "is_decision": False,
                        "decision": None,
                    })
                elif "is_certificate" in props:  # specs.MtcOut
                    reply = json.dumps({
                        "is_certificate": True,
                        "certificate_no": "OSC/MTC/2210",
                        "heat_no": "H-78120",
                        "grade": "S355J2",
                        "thickness_mm": 32.0,
                        "vendor": "Om Castings",
                        "po_no": "PO-SRC-2026-0412",
                        "drawing_no": "SRC-BF-2041",
                        "values": [{"property": "C", "value": 0.23, "unit": "%", "test_temp_c": None}],
                    })
                else:
                    reply = "{}"
                self._send(200, {"model": body.get("model"), "message": {"role": "assistant", "content": reply}, "done": True})
                return

            # 2. ADK / LiteLLM `ollama_chat` agent turn (tool call -> final cited response)
            all_text = json.dumps(msgs)
            has_tool_result = any(m.get("role") == "tool" for m in msgs) or "Bogie Side Frame GA" in all_text or "Invoking tool" in all_text
            tools_offered = body.get("tools") or []
            if tools_offered and not has_tool_result and "SRC-BF-2041" in all_text:
                msg_out = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "revision_status",
                                "arguments": {"drawing_no": "SRC-BF-2041"},
                            }
                        }
                    ],
                }
            else:
                msg_out = {
                    "role": "assistant",
                    "content": "Drawing **SRC-BF-2041** is currently at **Rev C** (approved by Amit Sharma); Rev B is superseded [file:file_rev_c].",
                }

            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                frame1 = json.dumps({"model": body.get("model"), "message": msg_out, "done": False}) + "\n"
                frame2 = json.dumps({"model": body.get("model"), "message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop"}) + "\n"
                self.wfile.write((frame1 + frame2).encode("utf-8"))
                return

            self._send(200, {"model": body.get("model"), "message": msg_out, "done": True, "done_reason": "stop"})
            return

        self._send(404, {"error": "unknown route"})


def run_suite() -> tuple[int, list[dict]]:
    cases: list[dict] = []

    def check(name: str, ok: bool, detail: str = ""):
        cases.append({"case": name, "ok": bool(ok), "detail": detail})

    # ---------------- 1. Recommendation Matrix ----------------
    u_chat = {
        "window_days": 30,
        "profile_kind": "chat_and_tasks",
        "profile_label": "Everyday Chat, Promises & Quick Lookup Heavy",
        "counts": {"fast_ops": 900, "simple_qa": 300, "agentic_ops": 20, "vision_ops": 2, "research_ops": 0, "embed_ops": 4000, "total_questions": 320, "total_files": 2, "indexed_chunks": 450},
        "shares_pct": {"fast_and_simple": 92, "agentic": 6, "vision": 2, "research": 0},
        "hinglish_pct": 40,
    }
    rec_8gb = gemma_advisor.recommend_stack(
        u_chat,
        {"effective_ram_gb": 8.0, "usable_model_ram_gb": 4.8},
        {"installed": []},
    )
    check(
        "8 GB laptop selects ultra-light gemma4:e2b + embeddinggemma within 60% RAM",
        rec_8gb["agent_model"] == "gemma4:e2b" and rec_8gb["embed_model"] == "embeddinggemma" and rec_8gb["total_ram_gb"] <= 4.8,
        f"model={rec_8gb['agent_model']}, ram={rec_8gb['total_ram_gb']} GB",
    )

    rec_16gb = gemma_advisor.recommend_stack(
        u_chat,
        {"effective_ram_gb": 16.0, "usable_model_ram_gb": 9.6},
        {"installed": [{"short": "gemma4:e4b", "name": "gemma4:e4b"}, {"short": "embeddinggemma", "name": "embeddinggemma:latest"}]},
    )
    check(
        "16 GB Apple Silicon laptop selects gemma4:e4b + embeddinggemma and detects installed tags",
        rec_16gb["agent_model"] == "gemma4:e4b" and any("already downloaded" in r for r in rec_16gb["reasons"]),
        f"model={rec_16gb['agent_model']}",
    )

    u_vision = {
        **u_chat,
        "profile_kind": "vision_and_quality",
        "profile_label": "Engineering Drawings, MTCs & Vision Heavy",
        "counts": {**u_chat["counts"], "vision_ops": 140, "total_files": 85},
        "shares_pct": {"fast_and_simple": 45, "agentic": 20, "vision": 35, "research": 0},
    }
    rec_24gb = gemma_advisor.recommend_stack(u_vision, {"effective_ram_gb": 24.0, "usable_model_ram_gb": 14.4}, {"installed": []})
    check(
        "24 GB vision/QA-heavy plant selects multimodal gemma4:12b",
        rec_24gb["agent_model"] == "gemma4:12b" and rec_24gb["vision_model"] == "gemma4:12b",
        f"model={rec_24gb['agent_model']}",
    )

    u_research = {
        **u_chat,
        "profile_kind": "agentic_and_research",
        "profile_label": "Multi-Tool Agentic & Research Heavy",
        "counts": {**u_chat["counts"], "agentic_ops": 260, "research_ops": 14},
        "shares_pct": {"fast_and_simple": 30, "agentic": 50, "vision": 10, "research": 10},
    }
    rec_32gb = gemma_advisor.recommend_stack(u_research, {"effective_ram_gb": 36.0, "usable_model_ram_gb": 21.6}, {"installed": []})
    check(
        "32+ GB research-heavy org selects gemma4:26b-a4b MoE",
        rec_32gb["agent_model"] == "gemma4:26b-a4b",
        f"model={rec_32gb['agent_model']}",
    )

    costs_chat = gemma_advisor.estimate_costs(u_chat)
    costs_res = gemma_advisor.estimate_costs(u_research)
    check(
        "Cost estimator computes 100% full_local savings and >=70% smart_cost savings on chat-heavy workloads",
        costs_res["full_local_monthly_usd"] == 0.0
        and costs_res["full_local_savings_pct"] == 100
        and costs_chat["smart_savings_pct"] >= 70,
        f"chat: cloud=${costs_chat['cloud_monthly_usd']} -> smart=${costs_chat['smart_cost_monthly_usd']} ({costs_chat['smart_savings_pct']}% saved) -> local=$0",
    )

    # ---------------- 2. SSRF Guard ----------------
    for label, bad_url in (
        ("blocks AWS/GCP link-local metadata IP", "http://169.254.169.254/latest/meta-data"),
        ("blocks metadata.google.internal", "http://metadata.google.internal"),
        ("blocks non-http scheme", "file:///etc/passwd"),
        ("blocks embedded URL credentials", "http://admin:secret@localhost:11434"),
    ):
        blocked = False
        try:
            ai.validate_ollama_url(bad_url)
        except ValueError:
            blocked = True
        check(f"SSRF guard: {label}", blocked, bad_url)

    os.environ["K_SERVICE"] = "saathi-api"
    try:
        blocked_cloud_localhost = False
        try:
            ai.validate_ollama_url("http://localhost:11434")
        except ValueError:
            blocked_cloud_localhost = True
        check("SSRF guard: blocks localhost when K_SERVICE (Cloud Run) is set", blocked_cloud_localhost)
    finally:
        os.environ.pop("K_SERVICE", None)

    # ---------------- 3. Mocked Ollama End-to-End Runtime ----------------
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockOllamaHandler)
    port = server.server_address[1]
    mock_url = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    try:
        # Seed a minimal local workspace (`shakti-eval`) with an admin, a drawing, and legacy hash-embedded chunks
        org_id = "shakti-eval"
        uid = "admin_eval"
        auth.create_user(uid=uid, email="admin@shaktirail.in", password="Password123!", display_name="Prince Eval")
        db.collection("orgs").document(org_id).set({"name": "Shakti Eval Plant", "domains": ["shaktirail.in"], "settings": {"ai_enabled": True}})
        db.collection("users").document(uid).set({
            "name": "Prince Eval",
            "email": "admin@shaktirail.in",
            "role": "Engineering Lead",
            "org_id": org_id,
            "org_role": "owner",
            "memberships": {org_id: {"org_role": "owner"}},
        })
        db.collection("chats").document("grp_eng").set({
            "type": "channel",
            "name": "Engineering",
            "org_id": org_id,
            "members": [uid],
            "owners": [uid],
            "ai_excluded": False,
        })
        db.collection("files").document("file_rev_c").set({
            "name": "SRC-BF-2041_RevC.pdf",
            "org_id": org_id,
            "chat_id": "grp_eng",
            "members": [uid],
            "mime": "application/pdf",
            "ts": datetime.now(TZ),
            "doc": {
                "doc_type": "engineering_drawing",
                "drawing_no": "SRC-BF-2041",
                "revision": "C",
                "approved_by": "Amit Sharma",
                "title": "Bogie Side Frame GA",
                "revisions": [
                    {"rev": "B", "date": "2026-08-01", "description": "Initial release", "approved_by": "Amit Sharma"},
                    {"rev": "C", "date": "2026-10-10", "description": "Updated bolster weld", "approved_by": "Amit Sharma"},
                ],
            },
        })
        from app import drawings

        drawings.rebuild_for_file("file_rev_c")
        # Pre-existing legacy chunk in `hash-offline-768` space
        legacy_vec = ai._hash_embed("SRC-BF-2041 Rev C side frame weld specification approved")
        db.collection("chunks").document("c_legacy_1").set({
            "org_id": org_id,
            "chat_id": "grp_eng",
            "chat_name": "Engineering",
            "members": [uid],
            "source_type": "message",
            "sender_name": "Amit Sharma",
            "text": "SRC-BF-2041 Rev C side frame weld specification approved",
            "keywords": ai.keywords("SRC-BF-2041 Rev C side frame weld specification"),
            "embedding": Vector(legacy_vec),
            "embed_model": ai.OFFLINE_EMBED_ID,
            "ref": "msg:grp_eng/m1",
            "ts": datetime.now(TZ),
        })

        token = auth.issue_token(uid)
        headers = {"Authorization": f"Bearer {token}"}
        tc = TestClient(app)

        # 3a. Admin status endpoint probes mock Ollama and detects mismatch before re-index
        st_res = tc.get(f"/api/admin/ai/status?ollama_url={mock_url}&client_ram_gb=16", headers=headers)
        st_json = st_res.json()
        check(
            "GET /api/admin/ai/status connects to Ollama and recommends gemma4:e4b",
            st_res.status_code == 200 and st_json["ollama"]["reachable"] and st_json["recommendation"]["agent_model"] == "gemma4:e4b",
            f"status={st_res.status_code}, rec={st_json.get('recommendation', {}).get('agent_model')}",
        )

        # 3b. Activate `full_local` with `gemma4:e4b` + `embeddinggemma` (reindex=False first to verify mismatch detection)
        act_res = tc.post(
            "/api/admin/ai/activate",
            headers=headers,
            json={
                "mode": "full_local",
                "ollama_url": mock_url,
                "agent_model": "gemma4:e4b",
                "fast_model": "gemma4:e2b",
                "vision_model": "gemma4:e4b",
                "use_local_embed": True,
                "local_embed_model": "embeddinggemma",
                "reindex": False,
            },
        )
        check(
            "POST /api/admin/ai/activate persists full_local config and switches active_embed_space to embeddinggemma",
            act_res.status_code == 200 and act_res.json()["active_embed_space"] == "embeddinggemma",
            json.dumps(act_res.json().get("active_embed_space")),
        )

        st_after = tc.get("/api/admin/ai/status", headers=headers).json()
        check(
            "Vector index health flags legacy chunk needing re-index into embeddinggemma",
            st_after["vector_index"]["needs_reindex"] is True and st_after["vector_index"]["mismatched_chunks"] == 1,
            json.dumps(st_after["vector_index"]),
        )

        # 3c. Run synchronous workspace re-indexer and verify 768-d EmbeddingGemma prefixes + search accuracy
        re_res = gemma_advisor.reindex_workspace_embeddings(org_id)
        chunk_doc = db.collection("chunks").document("c_legacy_1").get().to_dict() or {}
        hits = search(uid, "SRC-BF-2041 weld specification")
        check(
            "Re-indexer converts chunks to 768-d embeddinggemma with task prefixes and search retrieves them",
            re_res["status"] == "done"
            and chunk_doc.get("embed_model") == "embeddinggemma"
            and len(chunk_doc.get("embedding") or []) == EMBED_DIM
            and any(p.startswith("title:") for p in _MockOllamaHandler.seen_embed_prefixes)
            and any(p.startswith("task: search result | query:") for p in _MockOllamaHandler.seen_embed_prefixes)
            and any(h["ref"] == "msg:grp_eng/m1" for h in hits),
            f"re_res={re_res['status']}, hits={[h['ref'] for h in hits]}",
        )

        # 3d. Structured JSON + PDF-to-PNG local multimodal extraction (`pypdfium2`)
        set_org_context(org_id)
        sig = ai.generate_json("Rahul: I will send the updated PO tomorrow", Signal)
        mtc_pdf_path = ROOT / "seed" / "files" / "MTC_H-78120_SideFrame_Lot2.pdf"
        from google.genai import types

        pdf_bytes = mtc_pdf_path.read_bytes()
        mtc = ai.generate_json(
            "Extract MTC values",
            MtcOut,
            parts=[types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")],
        )
        check(
            "Local Gemma generate_json parses Pydantic schemas and renders PDF pages via pypdfium2 ($0 DocAI)",
            sig.is_commitment is True
            and mtc.heat_no == "H-78120"
            and _MockOllamaHandler.seen_pdf_images >= 1,
            f"heat={mtc.heat_no}, rendered_pdf_pages={_MockOllamaHandler.seen_pdf_images}",
        )

        # 3e. Full ADK `/api/assistant` turn with native tool calling (`revision_status`) on Local Gemma!
        ask_res = tc.post("/api/assistant", headers=headers, json={"text": "Which revision of SRC-BF-2041 is current?"})
        ask_json = ask_res.json()
        tools_called = [c["tool"] for c in ask_json.get("tool_calls") or []]
        check(
            "POST /api/assistant runs ADK tool loop on local Gemma and records `gemma4:e4b (local · $0)` provenance",
            ask_res.status_code == 200
            and "revision_status" in tools_called
            and "Rev C" in ask_json.get("text", "")
            and "gemma4:e4b (local · $0)" in (ask_json.get("model") or ""),
            f"model={ask_json.get('model')}, tools={tools_called}",
        )

        # 3f. Pull model endpoint validation
        import time

        pull_bad = tc.post("/api/admin/ai/pull", headers=headers, json={"model": "unapproved:99b", "ollama_url": mock_url})
        pull_ok = tc.post("/api/admin/ai/pull", headers=headers, json={"model": "gemma4:e4b", "ollama_url": mock_url})
        for _ in range(20):
            if "gemma4:e4b" in _MockOllamaHandler.pulled_models:
                break
            time.sleep(0.05)
        check(
            "POST /api/admin/ai/pull enforces catalog allow-list and dispatches valid Gemma pull",
            pull_bad.status_code == 400 and pull_ok.status_code == 200 and "gemma4:e4b" in _MockOllamaHandler.pulled_models,
            f"bad={pull_bad.status_code}, ok={pull_ok.status_code}, pulled={_MockOllamaHandler.pulled_models}",
        )
    finally:
        server.shutdown()

    passed = sum(1 for c in cases if c["ok"])
    return passed, cases


def main() -> int:
    passed, cases = run_suite()
    total = len(cases)
    out = {"ran_at": datetime.now(TZ).isoformat(), "passed": passed, "total": total, "cases": cases}
    (HERE / "results_gemma_cost.json").write_text(json.dumps(out, indent=2))
    lines = [
        "# Enterprise Local Gemma & EmbeddingGemma Cost-Optimizer Eval",
        "",
        f"**Result: {passed}/{total} passed**",
        "",
        "| Case | Status | Detail |",
        "|---|---|---|",
    ]
    for c in cases:
        lines.append(f"| {c['case']} | {'✅' if c['ok'] else '❌'} | {c['detail'][:120].replace('|', '/')} |")
    (HERE / "results_gemma_cost.md").write_text("\n".join(lines) + "\n")

    print(f"gemma_cost_eval: {passed}/{total} passed")
    for c in cases:
        status = "PASS" if c["ok"] else "FAIL"
        print(f"  [{status}] {c['case']} — {c['detail']}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
