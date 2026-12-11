"""Central application settings, loaded from the project-root .env file."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from services.common.config import default_address

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BACKEND_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Provider keys ---
    groq_api_key: str = ""
    # Optional keys from other Groq organisations: each model moves to the next key when its limit on the current
    # one is used up (limits are per organisation, so extra keys from the same account add nothing).
    groq_api_key_2: str = ""
    groq_api_key_3: str = ""
    groq_api_key_4: str = ""
    gemini_api_key: str = ""
    # Optional embedding keys (backend/config/gemini.py): a request refused on one key goes to the next. Gemini's free
    # quota is per Google Cloud project, so each key must come from a different project to add anything.
    gemini_api_key_2: str = ""
    gemini_api_key_3: str = ""
    gemini_api_key_4: str = ""
    tavily_api_key: str = ""  # optional but recommended; DuckDuckGo/Wikipedia are used otherwise
    voyage_api_key: str = ""
    # Wikimedia requires automated clients to identify themselves with a contact URL or email.
    # Set this to your project's repo URL or a contact address.
    bot_contact: str = "https://github.com/"

    # --- LLMs (Groq) ---
    llm_model: str = "openai/gpt-oss-120b"        # answer generation
    fast_llm_model: str = "openai/gpt-oss-20b"    # routing and other short decisions
    # Memory extraction: its own Groq rate limit, and no hidden reasoning tokens (gpt-oss always reasons).
    memory_llm_model: str = "qwen/qwen3.8-27b"
    # Care-first safety classifier (backend/graph/sensitivity.py): Qwen by default, swappable on its own.
    sensitivity_model: str = "qwen/qwen3.8-27b"
    llm_temperature: float = 0.0
    # Small talk and open questions (opinions, personal scenarios): a warmer, less repetitive voice.
    # Factual answers keep LLM_TEMPERATURE.
    chat_temperature: float = 0.8

    # --- Embeddings (Gemini) ---
    embedding_model: str = "models/gemini-embedding-001"
    embedding_dim: int = 768

    # --- Memory embeddings (Voyage AI) ---
    voyage_memory_model: str = "voyage-4-lite"
    voyage_memory_dimensions: int = 1024
    voyage_memory_collection: str = "user_memories"

    # --- Vector store (Qdrant) ---
    qdrant_url: str = ""  # e.g. http://localhost:6333 ; empty => embedded on-disk store
    qdrant_api_key: str = ""
    qdrant_path: str = str(BACKEND_DIR / "vector_db" / "qdrant_data")
    # v2 stores a named dense vector plus a BM25 sparse vector per chunk (hybrid search).
    collection_name: str = "agentic_rag_docs_v2"

    # --- Ingestion ---
    chunk_size: int = 1000
    chunk_overlap: int = 200
    max_upload_mb: int = 20

    # --- Retrieval / agent loop ---
    retrieval_k: int = 6
    # "hybrid" = dense + BM25 fused with Reciprocal Rank Fusion; "dense" = meaning-only search (old behaviour).
    retrieval_mode: str = "hybrid"
    hybrid_candidates: int = 20         # results taken from EACH search list before fusion
    rrf_k: int = 60                     # RRF constant: score = sum(1 / (rrf_k + rank)); 60 is the standard value
    bm25_k1: float = 1.2                # term-frequency saturation
    bm25_b: float = 0.75                # document-length normalisation
    bm25_avg_len: float = 120.0         # typical chunk length in tokens (after stop-word removal)

    # --- Stage 2: reranking + MMR (replaces the LLM relevance grader and the cosine cut-off)
    rerank_enabled: bool = True
    # Calibrated 2026-11-02 (benchmark/calibrate_reranker.py, all 74 benchmark questions): rerank-2.5 put the
    # right passage in its top 5 for 67/67 answerable questions (top-1 88%, MRR 0.930; local MiniLM: top-1 76%,
    # MRR 0.830). On the first 35 questions it also beat rerank-2.5-lite (top-1 100% vs 97%) at the same cost.
    voyage_rerank_model: str = "rerank-2.5"
    voyage_rerank_timeout: float = 15.0  # seconds; a slow call falls back instead of holding up the answer
    # One limit for all Voyage calls (reranking, memory recall, episode saves; backend/config/voyage.py). The free
    # tier without a payment method allows 3 requests a minute; with one, raise this.
    voyage_requests_per_minute: int = 3
    voyage_rerank_reserve: int = 1      # of the per-minute total, the share for the Document service (rerank and find); the Memory service gets the rest
    voyage_rerank_max_wait: float = 10.0  # seconds a rerank waits for a slot before the LLM relevance check
    voyage_find_max_wait: float = 0.0     # the document agent's find: busy means cosine scores at once
    voyage_recall_max_wait: float = 3.0   # seconds memory recall waits, then answers without past conversations
    voyage_save_max_wait: float = 120.0   # seconds a background episode save waits
    # rerank-2.5's score scale: unrelated passages still score ~0.3. Measured best scores (74 questions):
    # answerable 0.58-0.99; out of scope 0.34-0.51, except one near-miss at 0.81 (K2 vs a passage on Everest's first
    # ascent). With these values all 67 answerable questions are answered from the documents, 5/7 out-of-scope go
    # straight to the next source, 1 gets one extra search first. Recalibrate if VOYAGE_RERANK_MODEL changes.
    voyage_relevance_high: float = 0.55  # best relevance >= this: the documents answer it
    voyage_relevance_low: float = 0.45   # best relevance < this: the documents don't cover it
    rerank_candidates: int = 20         # fused candidates scored by the reranker
    rerank_top_n: int = 12              # best-scored candidates MMR chooses from
    mmr_lambda: float = 0.7             # 1.0 = pure relevance, 0.0 = pure diversity
    weak_match_retries: int = 1         # extra reworded searches allowed in the "mid" zone
    # Used only when the reranker is unavailable (disabled, or failed to load), together with
    # RAG_SKIP_SCORE below: then the cosine score decides relevance and an LLM grades the passages.
    min_relevance_score: float = 0.45   # cosine floor before LLM grading
    # Documents are searched ONCE per question. In testing, re-searching with reworded queries never found
    # anything the first search missed (embeddings already match meaning, so unrelated content stays
    # unrelated). Vague questions are still reworded BEFORE that single search.
    max_retrieval_attempts: int = 1
    max_web_attempts: int = 2           # web search rounds before falling back to model knowledge

    # Reranker unavailable only (see MIN_RELEVANCE_SCORE).
    # If the best document match scores below this, the documents don't cover the question:
    # skip grading/retries and go straight to the next source. Measured on sample data:
    # answerable questions scored 0.58-0.76, unrelated ones 0.47-0.59.
    rag_skip_score: float = 0.52

    # --- Answer check
    # Check document answers in code first (backend/evaluation/citations.py: every claim cited, citations exist,
    # cited passages contain the claim). When that passes and the reranker rated the evidence "high", the large
    # model's check is skipped (~1,000-1,900 tokens). Anything the code flags still goes to the large model.
    # Benchmarked 2026-11-03 (benchmark/run_checker.py, 43 answers): no problem the large model found was missed;
    # 37/43 answers would skip the large-model check; 187/190 deliberately broken answers were caught.
    citation_precheck: bool = True

    # --- Decision verification loop (large model reviews the small model's decisions)
    verify_decisions: bool = True
    max_review_rounds: int = 2
    review_only_uncertain: bool = True  # review only decisions the small model isn't sure about (saves tokens)

    # gpt-oss models reason before answering; "low" makes the small model's decisions faster and cheaper.
    fast_llm_reasoning_effort: str = "low"
    judge_reasoning_effort: str = "low"  # large model when reviewing/evaluating (answer writing keeps the default)
    web_results: int = 5
    tavily_search_depth: str = "basic"   # basic = 1 credit/search, advanced = 2 (free plan: 1,000 credits/month)
    web_cache_ttl_seconds: int = 3600    # identical searches within this window reuse results (saves credits)
    history_turns: int = 6
    # Fact extraction is batched per conversation pause (backend/memory/batching.py): the user's messages that may
    # hold a fact are extracted together after this many idle seconds, or once this many are waiting.
    memory_batch_idle_seconds: float = 90
    memory_batch_max: int = 3

    # --- gRPC services (backend/clients.py; defaults and env names live in services/common/config.py) ---
    user_service_addr: str = default_address("user")
    conversation_service_addr: str = default_address("conversation")
    memory_service_addr: str = default_address("memory")
    document_service_addr: str = default_address("document")
    grpc_timeout_seconds: float = 5.0          # deadline on every unary call to a service
    grpc_search_margin_seconds: float = 10.0   # on top of the Voyage wait + call for Search, Rerank and memory calls
    document_stream_timeout_seconds: float = 3600.0   # reading or indexing one file (it waits for embedding limits)
    grpc_health_timeout_seconds: float = 2.0   # deadline on a health probe
    # Shared secret on every gRPC call (services/common/auth.py). Required for a service to listen on anything but
    # localhost (Docker Compose, another host); any long random string, the same for the orchestrator and services.
    service_token: str = ""

    # --- Auth / persistence ---
    database_path: str = str(BACKEND_DIR / "data" / "app.db")
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    # Web hardening (backend/security.py). The public name(s) the site answers to besides local addresses, e.g.
    # "laptop.tailnet.ts.net" or "*.ts.net"; any other Host header is refused.
    allowed_hosts: str = "*.ts.net"
    api_docs: bool = False   # /docs, /redoc and /openapi.json: development only
    # The login cookie's Secure flag (HTTPS only). On unless turned off for plain-HTTP development over a LAN IP
    # (browsers already accept Secure cookies on http://localhost). Not inferred from the Host header, which a proxy
    # may pass through from the client.
    cookie_secure: bool = True
    # Chat messages per account (backend/chat_limits.py; 0 turns a window off). The model quota is shared: Groq allows
    # about 200k tokens a day per key for the 120B, about 800k with four keys, and a message costs about 4.3k tokens,
    # so about 185 messages a day for everyone; a day's cap of 60 keeps one account to a third of that.
    chat_limit_window_seconds: int = 300
    chat_limit_per_window: int = 15
    chat_limit_per_day: int = 60
    # Embedding (backend/library/embed_budget.py; 0 turns a limit off): Gemini's free tier allows about 1,000 embedding
    # requests a day per key (per Google project), one per new or changed passage. The site's day is what the keys
    # have left (EMBED_PER_KEY_DAY each, none for a key Google refused for the day), unless EMBED_SITE_PER_DAY is set:
    # then it is that fixed total. Each account may index this many passages a day, and indexing stops at this share
    # of the site's day, leaving the rest for the questions chats search with.
    embed_per_user_day: int = 800
    embed_per_key_day: int = 1000
    embed_site_per_day: int | None = None
    embed_index_share: float = 0.8
    # OCR of PDF pages without a text layer, for the index only (backend/rag/ocr.py; needs the tesseract program).
    ocr_enabled: bool = True
    ocr_tesseract: str = ""            # the program's path; empty: found on the PATH or in its usual Windows place
    ocr_language: str = "eng"
    ocr_dpi: int = 300
    ocr_max_pixels: int = 25_000_000   # a page is rendered smaller than OCR_DPI rather than past this
    ocr_page_timeout: int = 60         # seconds per page
    ocr_max_pages: int = 60            # per document
    # Untrusted PDFs (services/document/ingestion.py, backend/library/pdf_edit.py): a longer PDF is refused, and reading
    # one (text and OCR) stops at the time limit. Upload size is MAX_UPLOAD_MB; pypdf caps each decompressed stream.
    pdf_max_pages: int = 1000
    pdf_job_seconds: int = 300

    # --- Document library (backend/library) ---
    library_data_dir: str = str(BACKEND_DIR / "data")   # library/<user_id>/, versions/, logs/, catalog
    # S3-compatible object storage (Neon, R2, MinIO, AWS) for the library's files and their edit/undo versions. Empty
    # s3_bucket: files stay on local disk. Logs stay local either way.
    s3_endpoint_url: str = ""            # empty: AWS itself
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = "auto"
    s3_prefix: str = ""                  # optional folder inside the bucket
    signup_code: str = ""                # needed for every sign-up after the first; empty: sign-ups closed
    # The first account needs the code too (set it where storage can be wiped, e.g. a free host with no disk: after
    # a wipe, whoever signed up first could otherwise take an ADMIN_USERNAMES name)
    signup_code_for_first: bool = False
    # Accounts that can open the Admin page (API key usage), comma-separated usernames; empty: no one. A listed name
    # can't be signed up for: list accounts that already exist.
    admin_usernames: str = ""
    library_agent_model: str = "openai/gpt-oss-120b"
    library_backup_model: str = "openai/gpt-oss-20b"   # takes over when the 120B is rate-limited
    library_agent_reasoning: str = "low"
    library_tpm_limit: int = 8000         # Groq free tier, tokens per minute, 120B
    library_backup_tpm_limit: int = 8000  # the 20B's own limit


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
