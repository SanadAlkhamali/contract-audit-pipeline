"""Seed the corporate policy index and upload the sample contracts to object storage.

Run once before the first audit:

    python scripts/seed_policies.py

Seeding is idempotent - the policy collection is rebuilt only when the corpus size
changes, and uploads overwrite by key.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from contract_audit.config import get_settings  # noqa: E402
from contract_audit.tools.policy_rag import get_policy_index, load_policy_docs  # noqa: E402
from contract_audit.tools.storage import get_object_store  # noqa: E402


def main() -> int:
    settings = get_settings()
    settings.ensure_dirs()

    docs = load_policy_docs()
    if not docs:
        print(f"ERROR: no policy documents found in {settings.policies_dir}")
        return 1

    index = get_policy_index()
    print(f"policy index ready  backend={index.backend_name}  policies={len(index.policy_ids)}")
    for policy_id in index.policy_ids:
        doc = index.get(policy_id)
        print(f"  {policy_id}  {doc.title if doc else ''}")

    store = get_object_store()
    print(f"\nobject store driver: {store.scheme}")

    uploaded = 0
    for pdf in sorted(settings.contracts_dir.glob("*.pdf")):
        key = f"incoming/{pdf.name}"
        uri = store.put(key, pdf.read_bytes(), content_type="application/pdf")
        print(f"  uploaded {pdf.name} -> {uri}")
        uploaded += 1

    if uploaded == 0:
        print("  no contracts found - run scripts/generate_sample_contracts.py first")

    # Prove retrieval actually works rather than just reporting that it was built.
    probe = "vendor may store personal data in any jurisdiction it chooses"
    hits = index.search(probe, k=3)
    print(f"\nretrieval probe: {probe!r}")
    for hit in hits:
        print(f"  {hit.policy_id}  score={hit.score}  {hit.title}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
