"""Print the harness's note kind registry, for note_kinds.json beside this file.

Run in an ol-llm checkout's environment (see README.md). The registry is the
released one, plus ol-llm's conformance kinds for its live run against the
harness, plus the kinds test_isolation.py writes, which take open subjects so
the tests do not depend on the subjects the released kinds list.
"""

import json

from ol_llm.memory import load_note_kinds
from ol_llm.memory.conformance import conformance_kinds
from ol_llm.memory.kinds import NoteKinds

APPS = ("learn-ai", "mit-learn")
GENERAL_WRITERS = ["learn-ai", "catalog-indexer"]

common = {"max_chars": 500, "model_check": False, "open_subjects": True}
harness = NoteKinds.from_mapping(
    {
        "harness-note": {
            **common,
            "meaning": "A note the harness's tests write.",
            "source": "stated",
            "apps": list(APPS),
            "scope": "learner",
            "course": False,
        },
        "harness-observation": {
            **common,
            "meaning": "A course note the harness's tests write.",
            "source": "observed",
            "apps": list(APPS),
            "scope": "learner",
            "course": True,
        },
        "harness-fact": {
            **common,
            "meaning": "A general note the harness's tests write.",
            "source": "observed",
            "apps": GENERAL_WRITERS,
            "scope": "general",
            "course": False,
        },
    }
)
kinds: dict[str, object] = {}
for registry in (load_note_kinds(), conformance_kinds(APPS, APPS[0]), harness):
    kinds |= json.loads(registry.to_json())["kinds"]
print(json.dumps({"kinds": kinds}, indent=2, sort_keys=True))
