"""Token counting using tiktoken's cl100k_base encoding.

cl100k_base is GPT-4's tokenizer and gives a reliable approximation (within
~10-15%) for all major local model families (Qwen, Llama, CodeLlama, Mistral)
since they all use BPE variants with similar token densities for code.
"""

import logging

logger = logging.getLogger(__name__)

# Characters per token for the offline fallback. Code and English average
# about 4 characters per BPE token, which keeps budgets in the same range.
_APPROX_CHARS_PER_TOKEN = 4


class _ApproxEncoding:
    """Offline stand-in for a tiktoken encoding.

    tiktoken downloads the cl100k_base vocab the first time it is used, so on
    a machine with no internet (the setup this project targets) importing the
    backend used to fail. This fallback splits text into fixed-size chunks,
    which is enough for budgeting and truncation: encode/decode round-trip
    exactly, and len(encode(text)) approximates the real token count.
    """

    name = "approx-chars"

    def encode(self, text: str, disallowed_special=()) -> list[str]:
        n = _APPROX_CHARS_PER_TOKEN
        return [text[i : i + n] for i in range(0, len(text), n)]

    def decode(self, tokens: list[str]) -> str:
        return "".join(tokens)


def get_encoding():
    """Return the cl100k_base encoding, or an offline approximation.

    Shared by every module that counts or truncates tokens, so the vocab is
    loaded once and all budgets use the same encoder.
    """
    global _CACHED
    if _CACHED is None:
        try:
            import tiktoken

            _CACHED = tiktoken.get_encoding("cl100k_base")
        except Exception as exc:  # noqa: BLE001 — network error, missing cache, etc.
            logger.warning(
                "tiktoken vocab unavailable (%s); using approximate token "
                "counts. Run once with internet, or set TIKTOKEN_CACHE_DIR, "
                "for exact counts.",
                exc.__class__.__name__,
            )
            _CACHED = _ApproxEncoding()
    return _CACHED


_CACHED = None
_ENC = get_encoding()


def count(text: str) -> int:
    """Count tokens in a single string."""
    return len(_ENC.encode(text, disallowed_special=()))


def count_messages(messages: list[dict]) -> int:
    """Count total tokens across a list of {role, content} message dicts."""
    total = 0
    for msg in messages:
        total += count(msg.get("content") or "")
        total += 4  # per-message overhead: role token + framing tokens
    return total


def budget_remaining(
    messages: list[dict], context_length: int, reserve_pct: float = 0.15
) -> int:
    """Return how many tokens are left before hitting the soft cap.

    reserve_pct reserves space for the model's own output and tool call text.
    """
    used = count_messages(messages)
    cap = int(context_length * (1 - reserve_pct))
    return max(0, cap - used)


def exceeds_budget(
    messages: list[dict], context_length: int, reserve_pct: float = 0.15
) -> bool:
    return budget_remaining(messages, context_length, reserve_pct) == 0
