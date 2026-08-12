"""Corporate policy retrieval (RAG).

The policy corpus is the ground truth the auditor cross-references clauses
against. Two interchangeable backends sit behind ``PolicyIndex``:

* **ChromaDB** with its bundled ONNX MiniLM embeddings - semantic retrieval,
  persisted to disk so seeding happens once.
* **BM25** - a lexical fallback that needs no model download, used when Chroma
  cannot initialise. Retrieval quality drops; the pipeline does not.

Which backend served a query is recorded on every result, so the evidence trail
never overstates what happened.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from contract_audit.config import get_settings
from contract_audit.observability.logging import get_logger
from contract_audit.state import PolicyHit

log = get_logger("contract_audit.tools.policy_rag")

_POLICY_ID = re.compile(r"^#\s*(POL-\d+)\s*[:\-]?\s*(.*)$", re.MULTILINE)


@dataclass
class PolicyDoc:
    policy_id: str
    title: str
    text: str


def load_policy_docs(policies_dir: Path | None = None) -> list[PolicyDoc]:
    """Read the markdown policy corpus off disk."""
    settings = get_settings()
    directory = policies_dir or settings.policies_dir
    docs: list[PolicyDoc] = []

    for path in sorted(directory.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        match = _POLICY_ID.search(raw)
        policy_id = match.group(1) if match else path.stem.upper()
        title = (match.group(2).strip() if match else path.stem.replace("_", " ").title())
        docs.append(PolicyDoc(policy_id=policy_id, title=title, text=raw.strip()))

    log.info("policy_corpus_loaded", count=len(docs), directory=str(directory))
    return docs


class _Bm25Backend:
    """Lexical retrieval fallback. No model download, no network."""

    name = "bm25"

    def __init__(self, docs: list[PolicyDoc]) -> None:
        from rank_bm25 import BM25Okapi

        self.docs = docs
        self._bm25 = BM25Okapi([self._tokenise(d.text) for d in docs])

    @staticmethod
    def _tokenise(text: str) -> list[str]:
        return re.findall(r"[a-z0-9]+", text.lower())

    def query(self, text: str, k: int) -> list[tuple[PolicyDoc, float]]:
        scores = self._bm25.get_scores(self._tokenise(text))
        ranked = sorted(zip(self.docs, scores), key=lambda pair: pair[1], reverse=True)
        return [(doc, float(score)) for doc, score in ranked[:k] if score > 0]


class _ChromaBackend:
    """Semantic retrieval over a persistent Chroma collection."""

    name = "chroma"
    COLLECTION = "corporate_policies"

    def __init__(self, docs: list[PolicyDoc]) -> None:
        import chromadb

        settings = get_settings()
        settings.ensure_dirs()
        self.client = chromadb.PersistentClient(path=str(settings.chroma_dir))
        self.collection = self.client.get_or_create_collection(
            name=self.COLLECTION, metadata={"hnsw:space": "cosine"}
        )
        self.by_id = {d.policy_id: d for d in docs}

        if self.collection.count() != len(docs):
            # Re-seed from scratch whenever the corpus size changes.
            existing = self.collection.get(include=[])
            if existing.get("ids"):
                self.collection.delete(ids=existing["ids"])
            self.collection.add(
                ids=[d.policy_id for d in docs],
                documents=[d.text for d in docs],
                metadatas=[{"title": d.title, "policy_id": d.policy_id} for d in docs],
            )
            log.info("chroma_seeded", count=len(docs))

    def query(self, text: str, k: int) -> list[tuple[PolicyDoc, float]]:
        result = self.collection.query(query_texts=[text], n_results=min(k, max(1, len(self.by_id))))
        hits: list[tuple[PolicyDoc, float]] = []
        ids = result.get("ids", [[]])[0]
        distances = result.get("distances", [[]])[0] or [0.0] * len(ids)
        for policy_id, distance in zip(ids, distances):
            doc = self.by_id.get(policy_id)
            if doc:
                hits.append((doc, max(0.0, 1.0 - float(distance))))  # cosine distance -> similarity
        return hits


class PolicyIndex:
    """Retrieval over the corporate compliance policy corpus."""

    def __init__(self, docs: list[PolicyDoc] | None = None, *, prefer: str = "chroma") -> None:
        self.docs = docs if docs is not None else load_policy_docs()
        if not self.docs:
            raise ValueError(
                "policy corpus is empty - run scripts/seed_policies.py first"
            )

        self.backend: _ChromaBackend | _Bm25Backend
        if prefer == "chroma":
            try:
                self.backend = _ChromaBackend(self.docs)
            except Exception as exc:  # noqa: BLE001 - degrade to lexical retrieval
                log.warning(
                    "chroma_unavailable", error=str(exc)[:250], falling_back_to="bm25"
                )
                self.backend = _Bm25Backend(self.docs)
        else:
            self.backend = _Bm25Backend(self.docs)

        log.info("policy_index_ready", backend=self.backend.name, policies=len(self.docs))

    @property
    def backend_name(self) -> str:
        return self.backend.name

    def search(self, query: str, *, k: int = 3, clause_id: str = "") -> list[PolicyHit]:
        """Return the top-k policies relevant to a query string."""
        results = self.backend.query(query, k)
        hits = [
            PolicyHit(
                policy_id=doc.policy_id,
                title=doc.title,
                excerpt=_excerpt(doc.text, query),
                score=round(score, 4),
                clause_id=clause_id,
            )
            for doc, score in results
        ]
        log.info(
            "policy_search",
            backend=self.backend.name,
            query=query[:120],
            clause_id=clause_id,
            hits=[h.policy_id for h in hits],
        )
        return hits

    def get(self, policy_id: str) -> PolicyDoc | None:
        return next((d for d in self.docs if d.policy_id == policy_id), None)

    @property
    def policy_ids(self) -> list[str]:
        return [d.policy_id for d in self.docs]


def _excerpt(text: str, query: str, *, width: int = 420) -> str:
    """Return the most query-relevant window of a policy document."""
    terms = set(re.findall(r"[a-z]{4,}", query.lower()))
    best_line, best_overlap = "", -1
    for line in text.splitlines():
        overlap = len(terms & set(re.findall(r"[a-z]{4,}", line.lower())))
        if overlap > best_overlap and len(line.strip()) > 30:
            best_line, best_overlap = line.strip(), overlap
    if best_line:
        start = text.find(best_line)
        return text[max(0, start - 80) : start + width].strip()
    return text[:width].strip()


_INDEX: PolicyIndex | None = None


def get_policy_index(*, prefer: str = "chroma") -> PolicyIndex:
    """Process-wide policy index singleton."""
    global _INDEX
    if _INDEX is None:
        _INDEX = PolicyIndex(prefer=prefer)
    return _INDEX


def reset_policy_index() -> None:
    global _INDEX
    _INDEX = None
