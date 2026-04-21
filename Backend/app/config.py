import os
import time
import threading
import hashlib
import re
from dotenv import load_dotenv
import google.generativeai as genai
import psycopg2

load_dotenv()


class HFServerlessEmboddings:
    """Hugging Face Inference API-based embeddings using serverless feature extraction."""
    
    def __init__(self, model_name, hf_token=None):
        self.model_name = model_name
        self.hf_token = hf_token or os.getenv("HF_HUB_TOKEN")
        self._client = None
        self._fallback_mode = False

    def _get_client(self):
        if self._client is None:
            try:
                from huggingface_hub import InferenceClient
                if not self.hf_token:
                    print("[Config] ⚠️ HF_HUB_TOKEN not set; using unauthenticated mode (limited rate)")
                self._client = InferenceClient(api_key=self.hf_token)
            except Exception as exc:
                self._fallback_mode = True
                self._client = None
                print(f"[Config] ⚠️ HF Inference API unavailable: {exc}")
        return self._client

    def _fallback_encode(self, texts):
        """Simple fallback embedding using hash-based method (384-dim)."""
        if isinstance(texts, str):
            items = [texts]
            single = True
        else:
            items = list(texts)
            single = False

        vectors = []
        dim = 384
        for item in items:
            value = item or ""
            vec = [0.0] * dim
            tokens = value.split()
            if not tokens:
                vectors.append(vec)
                continue

            for token in tokens:
                digest = hashlib.sha256(token.encode("utf-8")).digest()
                idx = int.from_bytes(digest[:2], "big") % dim
                vec[idx] += 1.0

            norm = sum(x * x for x in vec) ** 0.5
            if norm > 0:
                vec = [x / norm for x in vec]
            vectors.append(vec)

        return vectors[0] if single else vectors

    def encode(self, texts, **kwargs):
        """Get embeddings from HF Inference API."""
        client = self._get_client()
        if self._fallback_mode or client is None:
            print(f"[Config] ⚠️ Using fallback hash-based embeddings (384-dim)")
            return self._fallback_encode(texts)

        try:
            result = client.feature_extraction(texts, model=self.model_name)
            # HF API returns numpy array; convert to list
            import numpy as np
            if isinstance(result, np.ndarray):
                # If single text, result is shape (1, dim); extract first row
                if result.ndim == 2 and result.shape[0] == 1:
                    return result[0].tolist()
                # If batch, return as list of lists
                return result.tolist()
            return result if isinstance(result, list) else list(result)
        except Exception as exc:
            print(f"[Config] ⚠️ HF API failed, using fallback: {exc}")
            self._fallback_mode = True
            return self._fallback_encode(texts)


EMBEDDING_MODEL = HFServerlessEmboddings("Qwen/Qwen3-Embedding-8B")

def _parse_key_list(raw_value):
    if not raw_value:
        return []
    value = raw_value.strip()
    if value.startswith('[') and value.endswith(']'):
        value = value[1:-1]
    return [item.strip().strip('"').strip("'") for item in value.split(',') if item.strip()]


def _collect_api_keys():
    keys = []
    strict_primary_pool = os.getenv("GOOGLE_API_KEYS_STRICT", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    # Preferred format: comma-separated key pool.
    # If this exists, use only this pool to avoid mixed-source failover behavior.
    pooled_keys = _parse_key_list(os.getenv("GOOGLE_API_KEYS", ""))
    legacy_pool = _parse_key_list(os.getenv("optional_api_keys", ""))

    if pooled_keys:
        keys.extend(pooled_keys)
        # Optional fallback tier for rollout safety. Set GOOGLE_API_KEYS_STRICT=true
        # to enforce primary pool only.
        if not strict_primary_pool:
            keys.extend(legacy_pool)
    else:
        # Backward compatibility for legacy format when no primary pool exists.
        keys.extend(legacy_pool)

    # Single-key fallbacks only apply when no explicit list is configured.
    if not keys:
        for key in [
            os.getenv("GOOGLE_API_KEY"),
            os.getenv("GOOGLE_GENERATIVE_AI_API_KEY"),
            os.getenv("GOOGLE_API_KEY_IMPACT"),
            os.getenv("GEMINI_API_KEY_IMPACT"),
        ]:
            if key:
                keys.append(key.strip())

    # Deduplicate while preserving order.
    deduped = []
    seen = set()
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            deduped.append(key)
    # Operate with a bounded key pool to keep failover behavior predictable.
    return deduped[:5]


def _is_rate_limited_error(error):
    message = str(error).lower()
    return (
        "429" in message
        or "rate limit" in message
        or "quota" in message
        or "resource_exhausted" in message
        or "too many requests" in message
    )


def _extract_retry_delay_seconds(error):
    message = str(error)

    decimal_match = re.search(r"retry in\s+([0-9]+(?:\.[0-9]+)?)s", message, re.IGNORECASE)
    if decimal_match:
        try:
            return max(1.0, float(decimal_match.group(1)))
        except Exception:
            pass

    seconds_match = re.search(r"retry_delay\s*\{[^}]*seconds:\s*([0-9]+)", message, re.IGNORECASE | re.DOTALL)
    if seconds_match:
        try:
            return max(1.0, float(seconds_match.group(1)))
        except Exception:
            pass

    return None


def _is_forbidden_key_error(error):
    message = str(error).lower()
    return (
        "permissiondenied" in message
        or "reported as leaked" in message
        or "api key was reported as leaked" in message
        or "403" in message
        or "forbidden" in message
        or "invalid api key" in message
    )


class RotatingGeminiLLM:
    def __init__(
        self,
        api_keys,
        model_name,
        temperature=0.3,
        cooldown_seconds=5,
        forbidden_cooldown_seconds=86400,
        max_wait_for_rate_limit_seconds=25,
    ):
        self.model_name = model_name
        self.temperature = temperature
        self.cooldown_seconds = cooldown_seconds
        self.forbidden_cooldown_seconds = forbidden_cooldown_seconds
        self.max_wait_for_rate_limit_seconds = max_wait_for_rate_limit_seconds
        self._lock = threading.Lock()
        self._next_index = 0
        self._entries = []

        for key in api_keys:
            self._entries.append({"api_key": key, "cooldown_until": 0.0})

    def _seconds_until_next_available(self):
        if not self._entries:
            return None
        now = time.time()
        waits = [max(0.0, entry["cooldown_until"] - now) for entry in self._entries]
        if not waits:
            return None
        return min(waits)

    def _pick_entry_index(self):
        if not self._entries:
            return None
        now = time.time()
        size = len(self._entries)

        for offset in range(size):
            idx = (self._next_index + offset) % size
            if now >= self._entries[idx]["cooldown_until"]:
                self._next_index = (idx + 1) % size
                return idx
        return None

    def invoke(self, prompt):
        if not self._entries:
            raise RuntimeError(
                "No Gemini API keys configured. Set GOOGLE_API_KEYS or GOOGLE_API_KEY."
            )

        last_error = None
        attempts = 0
        max_attempts = len(self._entries)
        wait_deadline = time.time() + self.max_wait_for_rate_limit_seconds

        while attempts < max_attempts or time.time() < wait_deadline:
            with self._lock:
                idx = self._pick_entry_index()

            if idx is None:
                if last_error is not None and _is_rate_limited_error(last_error):
                    next_available_in = self._seconds_until_next_available()
                    if next_available_in is not None and next_available_in > 0 and time.time() < wait_deadline:
                        time.sleep(min(2.0, max(0.2, next_available_in)))
                        continue
                break

            attempts += 1
            entry = self._entries[idx]

            try:
                genai.configure(api_key=entry["api_key"])
                model = genai.GenerativeModel(self.model_name)
                response = model.generate_content(
                    prompt,
                    generation_config={"temperature": self.temperature},
                )

                content = getattr(response, "text", None)
                if content is None:
                    candidates = getattr(response, "candidates", [])
                    if candidates:
                        parts = getattr(candidates[0], "content", None)
                        content = getattr(parts, "parts", [None])[0]
                        content = getattr(content, "text", None)

                if not content:
                    raise RuntimeError("Gemini returned an empty response")

                class _Response:
                    def __init__(self, content):
                        self.content = content

                return _Response(str(content))
            except Exception as error:
                last_error = error
                if _is_forbidden_key_error(error):
                    with self._lock:
                        entry["cooldown_until"] = time.time() + self.forbidden_cooldown_seconds
                    continue

                if _is_rate_limited_error(error):
                    retry_after = _extract_retry_delay_seconds(error)
                    with self._lock:
                        entry["cooldown_until"] = time.time() + (retry_after or self.cooldown_seconds)
                    continue
                raise

        if last_error is not None:
            next_available_in = self._seconds_until_next_available()
            raise RuntimeError(
                "All configured Gemini API keys are unavailable, rate-limited, or rejected. "
                f"Configured keys: {len(self._entries)}. "
                f"Next key availability in: {round(next_available_in, 1) if next_available_in is not None else 'n/a'}s. "
                "Please rotate to a valid key and retry."
            ) from last_error

        next_available_in = self._seconds_until_next_available()
        raise RuntimeError(
            "No available Gemini API key found. "
            f"Configured keys: {len(self._entries)}. "
            f"Next key availability in: {round(next_available_in, 1) if next_available_in is not None else 'n/a'}s."
        )


_raw_model_name = os.getenv("GEMINI_MODEL_NAME", "gemini-3-flash-preview").strip()
GEMINI_MODEL_NAME = _raw_model_name if "/" in _raw_model_name else f"models/{_raw_model_name}"
GOOGLE_API_KEYS = _collect_api_keys()
_max_wait_on_rate_limit = float(os.getenv("GEMINI_MAX_WAIT_ON_RATE_LIMIT_SECONDS", "25"))
llm = RotatingGeminiLLM(
    GOOGLE_API_KEYS,
    GEMINI_MODEL_NAME,
    max_wait_for_rate_limit_seconds=max(1.0, _max_wait_on_rate_limit),
)

class Config:
    # Database configurations
    POSTGRES_DB = os.getenv('POSTGRES_DB', 'test_case_generator')
    POSTGRES_USER = os.getenv('POSTGRES_USER', 'postgres')
    POSTGRES_PASSWORD = os.getenv('POSTGRES_PASSWORD', 'admin')
    POSTGRES_HOST = os.getenv('POSTGRES_HOST', 'localhost')
    POSTGRES_PORT = os.getenv('POSTGRES_PORT', '5432')
    
    # Use env override when provided, otherwise default to Backend/data/lance_db
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _default_lance_path = os.path.join(BASE_DIR, 'data', 'lance_db')
    LANCE_DB_PATH = os.path.normpath(_default_lance_path)
    TABLE_NAME_LANCE = os.getenv('TABLE_NAME_LANCE', 'user_stories')
    EMBEDDING_MODEL = EMBEDDING_MODEL

    GEMINI_MODEL_NAME = GEMINI_MODEL_NAME

    # Shared rotating key pool for generation and impact.
    llm = llm

    # Backward-compatible alias.
    llm_impact = llm

    # Test case generation configuration
    TEST_CASE_COUNTS = {
        "positive": int(os.getenv('TEST_CASE_COUNT_POSITIVE', '50')),  # Core functionality, happy paths
        "negative": int(os.getenv('TEST_CASE_COUNT_NEGATIVE', '30')),   # Error handling, invalid inputs
        "boundary": int(os.getenv('TEST_CASE_COUNT_BOUNDARY', '10')),   # Edge cases, limits
        "security": int(os.getenv('TEST_CASE_COUNT_SECURITY', '10')),   # Security tests
        "performance": int(os.getenv('TEST_CASE_COUNT_PERFORMANCE', '10'))  # Performance tests
    }
    
    @classmethod
    def get_postgres_connection(cls):
        return psycopg2.connect(
            dbname=cls.POSTGRES_DB,
            user=cls.POSTGRES_USER,
            password=cls.POSTGRES_PASSWORD,
            host=cls.POSTGRES_HOST,
            port=cls.POSTGRES_PORT
        )
    
    @classmethod
    def postgres_config(cls):
        return {
            'dbname': cls.POSTGRES_DB,
            'user': cls.POSTGRES_USER,
            'password': cls.POSTGRES_PASSWORD,
            'host': cls.POSTGRES_HOST,
            'port': cls.POSTGRES_PORT
        }

class DevelopmentConfig(Config):
    pass

class ProductionConfig(Config):
    pass

class TestingConfig(Config):
    TESTING = True
    POSTGRES_DB = 'test_db'
    LANCE_DB_PATH = Config.LANCE_DB_PATH

config = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'testing': TestingConfig,
    'default': DevelopmentConfig
} 