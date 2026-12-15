import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "devtools", "lib"))

import kb as KB  # noqa: E402


@pytest.mark.guard            # docs-only pushes run the guard subset; the lint must be in it
def test_knowledge_base_structure_is_clean():
    assert KB.scan(ROOT) == [], "\n".join(KB.scan(ROOT))


def test_required_docs():
    assert KB.required_docs("docs/design/core.md") == ["AGENTS.md"]
    assert KB.required_docs("harness/leakguard/scan.py") == ["AGENTS.md", "REVIEW_GUIDE.md", "docs/README.md",
                                                            "docs/design/push-gates.md"]
    assert KB.required_docs("tests/test_receipt_runner.py")[-2:] == ["docs/design/pipeline.md",
                                                                    "docs/design/push-gates.md"]


def test_lint_catches_its_findings(tmp_path):
    files = ["harness/new_area/x.py", "docs/design/stray.md", "docs/pitfalls/nowhere/card.md",
             "docs/pitfalls/core/unlinked-card.md"]
    found = "\n".join(KB.scan(ROOT, files=sorted(set(KB.walk(ROOT)) | set(files))))
    for want in ("unrouted: harness/new_area/x.py", "orphan-doc: docs/design/stray.md",
                 "unknown-area-dir: docs/pitfalls/nowhere/card.md", "unlinked-pitfall: docs/pitfalls/core/unlinked-card.md"):
        assert want in found
    assert "dead-route" in "\n".join(KB.scan(ROOT, files=["harness/core/x.py"]))
