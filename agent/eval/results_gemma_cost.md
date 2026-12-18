# Enterprise Local Gemma & EmbeddingGemma Cost-Optimizer Eval

**Result: 17/17 passed**

| Case | Status | Detail |
|---|---|---|
| 8 GB laptop selects ultra-light gemma4:e2b + embeddinggemma within 60% RAM | ✅ | model=gemma4:e2b, ram=2.9 GB |
| 16 GB Apple Silicon laptop selects gemma4:e4b + embeddinggemma and detects installed tags | ✅ | model=gemma4:e4b |
| 24 GB vision/QA-heavy plant selects multimodal gemma4:12b | ✅ | model=gemma4:12b |
| 32+ GB research-heavy org selects gemma4:26b-a4b MoE | ✅ | model=gemma4:26b-a4b |
| Cost estimator computes 100% full_local savings and >=70% smart_cost savings on chat-heavy workloads | ✅ | chat: cloud=$1.61 -> smart=$0.26 (84% saved) -> local=$0 |
| SSRF guard: blocks AWS/GCP link-local metadata IP | ✅ | http://169.254.169.254/latest/meta-data |
| SSRF guard: blocks metadata.google.internal | ✅ | http://metadata.google.internal |
| SSRF guard: blocks non-http scheme | ✅ | file:///etc/passwd |
| SSRF guard: blocks embedded URL credentials | ✅ | http://admin:secret@localhost:11434 |
| SSRF guard: blocks localhost when K_SERVICE (Cloud Run) is set | ✅ |  |
| GET /api/admin/ai/status connects to Ollama and recommends gemma4:e4b | ✅ | status=200, rec=gemma4:e4b |
| POST /api/admin/ai/activate persists full_local config and switches active_embed_space to embeddinggemma | ✅ | "embeddinggemma" |
| Vector index health flags legacy chunk needing re-index into embeddinggemma | ✅ | {"active_embed_space": "embeddinggemma", "total_chunks": 1, "by_model": {"hash-offline-768": 1}, "needs_reindex": true,  |
| Re-indexer converts chunks to 768-d embeddinggemma with task prefixes and search retrieves them | ✅ | re_res=done, hits=['msg:grp_eng/m1'] |
| Local Gemma generate_json parses Pydantic schemas and renders PDF pages via pypdfium2 ($0 DocAI) | ✅ | heat=H-78120, rendered_pdf_pages=1 |
| POST /api/assistant runs ADK tool loop on local Gemma and records `gemma4:e4b (local · $0)` provenance | ✅ | model=gemma4:e4b (local · $0), tools=['revision_status'] |
| POST /api/admin/ai/pull enforces catalog allow-list and dispatches valid Gemma pull | ✅ | bad=400, ok=200, pulled=['gemma4:e4b'] |
