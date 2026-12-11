"""Run a reproducible Codex benchmark on Scout-authored synthetic fixtures only."""

import argparse
import asyncio
import json
from dataclasses import asdict
from time import monotonic

from scout.codex_provider import INSTRUCTIONS, CodexProvider
from scout.providers import DEFAULT_RULES, BatchItem, EvaluationInput, ProviderError, response_schema, valid_evaluation


FIXTURES = (
    ("An open-source AI toolkit adds a tiny offline transcription workflow. Clone the example, "
     "convert a WAV file to 16 kHz, and run the sample on a laptop CPU. The README includes timing and memory trade-offs.", True),
    ("Major AI news today: a well-known startup announced its intention to announce an announcement. "
     "The post contains no feature, release, model, example, pricing or benchmark.", False),
    ("Tutorial: turn OCR text into structured invoices. The notebook shows how to normalize dates, "
     "validate a JSON schema, and run known fixtures before enabling a local model.", True),
    ("Sponsored: buy access to the future of AI. The site says it is revolutionary and ends with a purchase button. "
     "Neither a working example nor information about price or capabilities is supplied.", False),
    ("The Pulley project offers an MIT-licensed small reranker for personal search. Its documentation compares "
     "CPU throughput against a baseline and gives two reproducible search examples.", True),
    ("A founder repeats a previously public roadmap slide. It lists the same aspirational milestones "
     "and provides no new release, usage example or evidence.", False),
    ("A provider published a permanent free tier for local embedding development. The post explains the "
     "daily cap, export format, locally hosted fallback, and how to test on a small file.", True),
    ("An unrelated advertisement promotes running shoes with a single AI buzzword in a tag. "
     "It describes no AI feature or method.", False),
    ("An independent workflow uses a small local model to label accessibility issues. "
     "The author shares prompt examples, a gold set and an abstention threshold.", True),
    ("A graphic claims its AI writes perfect analysis at 200 times human speed. "
     "It offers no definition, source, demo, evaluation, or way to try it.", False),
    ("A converter exports model conversation logs into a plain CSV to review tool failures. "
     "The permissively licensed code ships an offline fixture and a small command-line walkthrough.", True),
    ("A newsletter republishes an old AI acquisition headline, adding only applause and a request to subscribe. "
     "The draft contains no novel evidence or instructions.", False),
    ("A practical technique creates small negative examples before testing prompt changes. "
     "The author shows the fixtures, the scoring function, and a side-by-side error review.", True),
    ("A vague teaser promises a secret AI launch next month. Everything actionable remains behind a sign-up form, "
     "with no demonstration or documented access.", False),
    ("A public dataset tool helps clean multilingual OCR artifacts. The repository contains tests, "
     "cleaning rules, examples and a comparison of retaining versus dropping layout markers.", True),
    ("An influencer announces a one-time promotional sticker commemorating a year in AI. "
     "There is no workflow, technical result or open-source code.", False),
    ("A lab reports a novel rule for selecting context chunks under a strict latency cap. "
     "Its synthetic benchmark and script let readers check the claimed performance themselves.", True),
    ("A post republishes a branded investor quote without attribution, implementation detail, "
     "or information that can inform anyone's use of AI.", False),
    ("A tutorial runs a small CPU-only vision model in a batch of toy photos, explains trade-offs, "
     "and shows how to detect low confidence without cloud services.", True),
    ("An unsourced roundup lists familiar AI product names in alphabetical order. It adds no comparison, "
     "new access terms, exercises, or supporting evidence.", False),
)


async def timed(request):
    start = monotonic()
    try:
        return await request, round(monotonic() - start, 2), None
    except ProviderError as error:
        return error.usage, round(monotonic() - start, 2), error.code


async def ablate(provider):
    empty = json.dumps({"fixture": ""})
    with_rules = json.dumps({
        "fixture": "", "editorial_priorities": DEFAULT_RULES.priorities,
        "editorial_depriorities": DEFAULT_RULES.depriorities,
    })
    for name, prompt in (
        ("minimal", "Return a valid discard evaluation for empty synthetic text.\n" + empty),
        ("instructions", INSTRUCTIONS + "\n" + empty),
        ("instructions+rules", INSTRUCTIONS + "\n" + with_rules),
    ):
        value, seconds, error = await timed(provider._request(response_schema(), prompt))
        usage = value if error else value[1]
        print(json.dumps({"ablation": name, **asdict(usage), "duration": seconds, "error": error}), flush=True)
        if error in ("limit", "authentication", "configuration", "unsafe_output"):
            return False
    return True


async def benchmark(provider):
    requested = [BatchItem(index, EvaluationInput(text, DEFAULT_RULES))
                 for index, (text, _) in enumerate(FIXTURES, 1)]
    runs = {}
    for size in (1, 5, 10, 20):
        if size == 1:
            result, seconds, error = await timed(provider.evaluate(requested[0].payload))
            actual = {} if error else {requested[0].identifier: result.evaluation}
        else:
            result, seconds, error = await timed(provider.evaluate_batch(requested[:size]))
            actual = {} if error else result.results
        usage = result if error else result.usage
        agreement = {
            count: {
                "shared": len(actual.keys() & previous.keys()),
                "same_action": sum(actual[key].next_action == previous[key].next_action for key in actual.keys() & previous.keys()),
                "same_category": sum(actual[key].category == previous[key].category for key in actual.keys() & previous.keys()),
            } for count, previous in runs.items()
        }
        runs[size] = actual
        for value in actual.values():
            valid_evaluation(asdict(value))
        matched = sum((value.next_action != "discard") == FIXTURES[key - 1][1] for key, value in actual.items())
        print(json.dumps({
            "size": size, "valid": len(actual), "gold_match": matched, **asdict(usage),
            "duration": seconds, "agreement": agreement, "error": error,
            "invalid_items": {} if error or size == 1 else result.errors,
        }), flush=True)
        if error in ("limit", "authentication", "configuration", "unsafe_output"):
            break


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-ablation", action="store_true")
    args = parser.parse_args()
    provider = CodexProvider(timeout=120)
    if args.skip_ablation or await ablate(provider):
        await benchmark(provider)


if __name__ == "__main__":
    asyncio.run(main())
