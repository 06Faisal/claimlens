"""promptfoo provider: runs one claim through the full ClaimLens pipeline (live model) and returns the result as JSON."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.ingest import load_corpus  # noqa: E402
from app.llm import make_llm  # noqa: E402
from app.pipeline import assess  # noqa: E402
from app.schemas import AssessRequest  # noqa: E402

_corpus, _llm = load_corpus(), None


def call_api(prompt, options, context):
    global _llm
    _llm = _llm or make_llm()
    req = AssessRequest(**json.loads(prompt))
    a = assess(req, _corpus, _llm)
    return {"output": a.model_dump_json()}
