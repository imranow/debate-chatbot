import os
from dataclasses import dataclass
from typing import Optional, Tuple


def _load_dotenv_if_available() -> None:
    # Local dev convenience. In production, prefer real environment variables.
    try:
        from dotenv import load_dotenv  # type: ignore
    except Exception:
        return
    load_dotenv()


_load_dotenv_if_available()


@dataclass(frozen=True)
class Settings:
    pinecone_api_key: str
    pinecone_index_name: str
    pinecone_namespace: str
    pinecone_cloud: str
    pinecone_region: str
    pinecone_index_host: Optional[str]
    pinecone_embed_model: str
    pinecone_embed_field: str
    anthropic_api_key: str
    anthropic_model: str
    top_k: int
    max_context_chars: int
    hybrid_alpha: float
    enable_knowledge_graph: bool
    csv_path: str
    bm25_index_path: str
    require_bm25: bool
    knowledge_graph_path: str
    api_key: Optional[str]
    per_source_limit: int
    max_tokens: int
    llm_temperature: float
    # Questions one visitor may ask. Both numbers are a starting guess, not
    # measured from real traffic. 0 switches a limit off.
    rate_limit_per_hour: int = 20
    rate_limit_per_day: int = 50
    # "memory" counts per process; "firestore" shares counts across instances.
    rate_limit_store: str = "memory"
    # Proxies in front of the app that append to X-Forwarded-For. 1 on Cloud Run.
    trusted_proxy_hops: int = 0


def _require(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError("Missing required environment variable: %s" % name)
    return v


def _get_int(name: str, default: int) -> int:
    v = os.getenv(name)
    if not v:
        return default
    try:
        return int(v)
    except ValueError as e:
        raise RuntimeError("Invalid int for %s: %r" % (name, v)) from e


def _get_float(name: str, default: float) -> float:
    v = os.getenv(name)
    if not v:
        return default
    try:
        return float(v)
    except ValueError as e:
        raise RuntimeError("Invalid float for %s: %r" % (name, v)) from e


def _get_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if not v:
        return default
    return v.lower() in ("1", "true", "yes")


def _get_choice(name: str, default: str, choices: Tuple[str, ...]) -> str:
    v = os.getenv(name) or default
    if v not in choices:
        raise RuntimeError("Invalid value for %s: %r (use %s)" % (name, v, " or ".join(choices)))
    return v


def get_settings() -> Settings:
    return Settings(
        pinecone_api_key=_require("PINECONE_API_KEY"),
        pinecone_index_name=os.getenv("PINECONE_INDEX_NAME", "dem-debates-transcripts"),
        pinecone_namespace=os.getenv("PINECONE_NAMESPACE", "debates"),
        pinecone_cloud=os.getenv("PINECONE_CLOUD", "aws"),
        pinecone_region=os.getenv("PINECONE_REGION", "us-east-1"),
        pinecone_index_host=os.getenv("PINECONE_INDEX_HOST") or None,
        pinecone_embed_model=os.getenv("PINECONE_EMBED_MODEL", "multilingual-e5-large"),
        pinecone_embed_field=os.getenv("PINECONE_EMBED_FIELD", "chunk_text"),
        anthropic_api_key=_require("ANTHROPIC_API_KEY"),
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
        top_k=_get_int("TOP_K", 8),
        max_context_chars=_get_int("MAX_CONTEXT_CHARS", 12000),
        hybrid_alpha=_get_float("HYBRID_ALPHA", 0.5),
        enable_knowledge_graph=_get_bool("ENABLE_KNOWLEDGE_GRAPH", False),
        csv_path=os.getenv("CSV_PATH", "debate_transcripts_v3_2020-02-26.csv"),
        bm25_index_path=os.getenv("BM25_INDEX_PATH", "data/bm25_index.pkl"),
        require_bm25=_get_bool("REQUIRE_BM25", False),
        knowledge_graph_path=os.getenv("KNOWLEDGE_GRAPH_PATH", "data/knowledge_graph.json"),
        api_key=os.getenv("API_KEY") or None,
        per_source_limit=_get_int("PER_SOURCE_LIMIT", 1200),
        max_tokens=_get_int("LLM_MAX_TOKENS", 900),
        llm_temperature=_get_float("LLM_TEMPERATURE", 0.2),
        rate_limit_per_hour=_get_int("RATE_LIMIT_PER_HOUR", Settings.rate_limit_per_hour),
        rate_limit_per_day=_get_int("RATE_LIMIT_PER_DAY", Settings.rate_limit_per_day),
        rate_limit_store=_get_choice(
            "RATE_LIMIT_STORE", Settings.rate_limit_store, ("memory", "firestore")
        ),
        trusted_proxy_hops=_get_int("TRUSTED_PROXY_HOPS", Settings.trusted_proxy_hops),
    )

