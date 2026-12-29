"""Contracts and deterministic test provider for editorial evaluation."""

from dataclasses import asdict, dataclass
from typing import Protocol

CATEGORIES = (
    "tool", "technique", "affordable_access", "open_source", "workflow", "tutorial",
    "discovery", "news", "promotion", "other",
)
ACTIONS = ("discard", "review", "investigate")
SCORES = ("relevance_score", "usefulness_score", "novelty_score")
MAX_INPUT = 12_000
MAX_RULE = 1_500


@dataclass(frozen=True)
class Rules:
    version: int
    priorities: str
    depriorities: str


DEFAULT_RULES = Rules(
    1,
    "Useful AI tools, practical techniques, free or affordable access, valuable open-source projects, "
    "actionable workflows and tutorials, and novel discoveries with clear practical value.",
    "Generic AI news, promotional posts with little practical value, repetitive announcements, "
    "irrelevant advertisements, and unsupported claims.",
)

MISS_AI_PRIORITIES = (
    "Stay focused on Miss AI's 4 core pillars for Persian X and Telegram: "
    "(1) Genuinely FREE or generous free-tier AI tools — especially 1-click free web tools (video, image, voice, music, chat, "
    "translation), free Pro/Max trials, student deals, quota resets, 2x limit boosts, and free API/VPS/GPU credits; "
    "(2) Free uncensored and open-weight/local AI models & setups (Ollama, LM Studio, Unsloth, Hugging Face Spaces/weights, high-impact open-source GitHub AI apps); "
    "(3) Fresh (last 4 days) user-impact breaking AI news ONLY — major flagship model launches (GPT, Claude, Gemini, DeepSeek, Qwen, "
    "Kimi, GLM, Grok, Kling, FLUX), meaningful price drops, limit boosts, and capability unlocks; "
    "(4) Actionable AI workflows, prompt stacks, and genuinely broadly useful (100+ star) open-source AI tools. "
    "Paid-only tools should ONLY pass if they are an extraordinary flagship breakthrough or huge cost-saving advantage. "
    "Judge concrete user outcome, whether it is FREE vs paid, exact specs/quotas, freshness, bookmark potential, and credibility."
)

MISS_AI_DEPRIORITIES = (
    "Strictly DISCARD ordinary paid-only tools or SaaS plan upsells (unless truly flagship breakthrough), vendor advertisements, "
    "paid-API hosting PR, vendor SEO/glossary explainers ('What is X?', 'The Ultimate Guide to X'), livestream recaps, "
    "old classic libraries/repos from past years (e.g. MediaPipe, MetaGPT) unless announcing a brand-new major release, "
    "niche Unity/Blender/3D-pipeline/gamedev repos, generic agent '*-skill' markdown prompt packs, vague single-binary dev wrappers, "
    "non-AI finance/stock/SEC data libraries (e.g. akshare, edgartools), niche developer-only utilities or RSS/feed aggregator clones, "
    "niche enterprise/Unreal/security/WAF blogs, stale news older than 4 days, funding/valuation chatter, corporate drama, "
    "weak low-traction GitHub repos, duplicate posts covering a launch already reviewed, and unverified hype."
)


@dataclass(frozen=True)
class EvaluationInput:
    text: str
    rules: Rules
    memory: dict | None = None
    documented_workflow: bool = False


@dataclass(frozen=True)
class Evaluation:
    relevance_score: int
    usefulness_score: int
    novelty_score: int
    category: str
    summary: str
    reasons: list[str]
    claims: list[str]
    next_action: str


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None


@dataclass(frozen=True)
class ProviderResult:
    evaluation: Evaluation
    usage: Usage = Usage()


@dataclass(frozen=True)
class BatchItem:
    identifier: int
    payload: EvaluationInput


@dataclass(frozen=True)
class BatchResult:
    results: dict[int, Evaluation]
    errors: dict[int, str]
    usage: Usage = Usage()


class ProviderError(Exception):
    MESSAGES = {
        "authentication": "Codex requires ChatGPT sign-in.",
        "configuration": "The provider or its safety settings could not be initialized.",
        "limit": "The provider reported a usage or rate limit.",
        "deferred": "Shared Codex controls deferred the request.",
        "timeout": "The provider exceeded the execution deadline.",
        "transient": "The provider is temporarily unavailable.",
        "invalid_output": "The provider returned an invalid editorial result.",
        "unsafe_output": "The provider reported an unexpected tool action.",
        "code_mode_host": "Codex could not start its packaged Code Mode host inside isolation.",
        "search_unavailable": "Codex did not complete a native search call.",
        "search_empty": "Codex native search returned no usable public source URLs.",
        "search_failed": "Codex reported an error while running native search.",
        "search_budget": "Codex exceeded the requested native search event limit.",
        "interrupted": "The provider attempt was interrupted.",
        "unexpected": "The provider attempt stopped unexpectedly.",
    }

    def __init__(self, code: str, usage: Usage = Usage()):
        self.code = code
        self.usage = usage
        super().__init__(self.MESSAGES[code])


class Provider(Protocol):
    name: str

    async def evaluate(self, item: EvaluationInput) -> ProviderResult:
        """Evaluate data and report usage where the provider exposes it."""
        ...

    async def evaluate_batch(self, items: list[BatchItem]) -> BatchResult:
        """Evaluate fixtures that share one rule version."""
        ...


def response_schema() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [*SCORES, "category", "summary", "reasons", "claims", "next_action"],
        "properties": {
            **{field: {"type": "integer"} for field in SCORES},
            "category": {"type": "string", "enum": list(CATEGORIES)},
            "summary": {"type": "string"},
            "reasons": {"type": "array", "items": {"type": "string"}},
            "claims": {"type": "array", "items": {"type": "string"}},
            "next_action": {"type": "string", "enum": list(ACTIONS)},
        },
    }


def valid_evaluation(value) -> Evaluation:
    if not isinstance(value, dict) or set(value) != set(response_schema()["required"]):
        raise ProviderError("invalid_output")
    if any(type(value[field]) is not int or not 0 <= value[field] <= 100 for field in SCORES):
        raise ProviderError("invalid_output")
    if value["category"] not in CATEGORIES or value["next_action"] not in ACTIONS:
        raise ProviderError("invalid_output")
    if not valid_text(value["summary"], 800):
        raise ProviderError("invalid_output")
    for field in ("reasons", "claims"):
        items = value[field]
        if not isinstance(items, list) or len(items) > 8 or any(not valid_text(item, 400) for item in items):
            raise ProviderError("invalid_output")
    if not value["reasons"]:
        raise ProviderError("invalid_output")
    return Evaluation(**value)


def valid_text(value, limit: int) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class MockProvider:
    """Local, deterministic heuristic for tests and dry runs."""

    name = "mock"

    async def evaluate(self, item: EvaluationInput) -> ProviderResult:
        text = item.text.casefold()
        signals = (
            ("open_source", ("open source", "open-source", "github")),
            ("affordable_access", ("free tier", "free access", "affordable")),
            ("tutorial", ("tutorial", "step by step", "walkthrough")),
            ("workflow", ("workflow", "example pipeline")),
            ("technique", ("technique", "benchmark", "quantization")),
            ("tool", ("ai tool", "command-line", "local model")),
            ("discovery", ("discovery", "novel", "new method")),
            ("promotion", ("buy now", "sponsored", "limited offer", "advertisement")),
            ("news", ("announced", "announcement", "breaking news")),
        )
        category = next((category for category, terms in signals if any(term in text for term in terms)), "other")
        positive = category in CATEGORIES[:7]
        if item.rules.priorities.strip().casefold() in text:
            positive = True
        if item.rules.depriorities.strip().casefold() in text:
            positive = False
        unverified = any(word in text for word in ("guaranteed", "unverified", "unsupported", "claims"))
        result = Evaluation(
            86 if positive else 25,
            78 if positive else 15,
            64 if positive and category == "discovery" else 35 if positive else 12,
            category,
            "Synthetic fixture with practical signals." if positive else "Synthetic fixture with limited practical signals.",
            ["Matched a practical editorial criterion."] if positive else ["No actionable editorial criterion matched."],
            ["Verify the reported performance or capability before relying on it."] if unverified else [],
            ("investigate" if unverified else "review") if positive else "discard",
        )
        return ProviderResult(valid_evaluation(asdict(result)))

    async def evaluate_batch(self, items: list[BatchItem]) -> BatchResult:
        results: dict[int, Evaluation] = {}
        errors: dict[int, str] = {}
        seen: set[int] = set()
        for entry in items:
            if type(entry.identifier) is not int or entry.identifier in seen:
                errors[entry.identifier] = "invalid_output"
                results.pop(entry.identifier, None)
            else:
                seen.add(entry.identifier)
                results[entry.identifier] = (await self.evaluate(entry.payload)).evaluation
        return BatchResult(results, errors)
