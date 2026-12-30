"""Policy search: BM25 keywords plus sentence vectors, merged with reciprocal rank fusion (RRF)."""
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from . import config

STOP = set("a an and any are as at be by can do does for from get have how i if in is it me my not of on or our "
           "that the their there they this to was we what when which who will with you your much many long am "
           "would should could tell please about has had did its so but then than up out".split())


@dataclass(frozen=True)
class Section:
    id: str            # "REF §2", which is also the citation label
    title: str         # "Refund Policy"
    heading: str
    effective: str
    text: str


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [_stem(w) for w in words if w not in STOP]


def _stem(word: str) -> str:
    """Rough suffix stripping: returned/returns -> return, shipping/shipped -> ship."""
    if len(word) <= 4:
        return word
    word = re.sub(r"(ing|ed|es|s)$", "", word)
    return word[:-1] if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "ls" else word


def load_sections() -> list[Section]:
    out = []
    for path in sorted((config.ROOT / "kb").glob("*.md")):
        _, front, body = path.read_text(encoding="utf-8").split("---", 2)
        info = dict(line.split(": ", 1) for line in front.strip().splitlines())
        for number, heading, text in re.findall(r"^## §(\d+) (.+?)\n(.+?)(?=^## |\Z)", body, re.S | re.M):
            out.append(Section(f"{info['code']} §{number}", info["title"], heading, info["effective"], text.strip()))
    return out


class KnowledgeBase:
    def __init__(self, mode: str = config.RETRIEVAL):
        self.sections = load_sections()
        self.by_id = {s.id: s for s in self.sections}
        self.mode = mode
        docs = [f"{s.title}. {s.heading}. {s.text}" for s in self.sections]
        self.terms = [Counter(tokens(d)) for d in docs]
        self.avg_len = sum(sum(t.values()) for t in self.terms) / len(docs)
        df = Counter(w for t in self.terms for w in t)
        self.idf = {w: math.log(1 + (len(docs) - n + 0.5) / (n + 0.5)) for w, n in df.items()}
        self.max_idf = math.log(1 + (len(docs) + 0.5) / 0.5)          # weight of a word no document contains
        if mode == "hybrid":
            self.embedder = load_embedder()
            self.vectors = self._embed(docs)

    def _embed(self, texts: list[str]) -> np.ndarray:
        v = self.embedder.encode(texts)
        return v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-9)

    def _bm25(self, query: list[str], k1=1.5, b=0.75) -> list[float]:
        scores = []
        for t in self.terms:
            norm = k1 * (1 - b + b * sum(t.values()) / self.avg_len)
            scores.append(sum(self.idf[w] * t[w] * (k1 + 1) / (t[w] + norm) for w in query if w in t))
        return scores

    def search(self, query: str, k: int = 5) -> list[dict]:
        """Top k sections. `coverage` is the share of the question's meaning-carrying words (weighted by
        rarity) found in that section: low coverage everywhere means the documents don't answer it."""
        q = tokens(query)
        bm25 = self._bm25(q)
        rankings = [_rank(bm25, floor=0.0)]
        cosine = [0.0] * len(self.sections)
        if self.mode == "hybrid":
            cosine = (self.vectors @ self._embed([query])[0]).tolist()
            rankings.append(_rank(cosine, floor=0.15))
        fused = Counter()
        for ranking in rankings:
            for position, i in enumerate(ranking[:20]):
                fused[i] += 1 / (60 + position + 1)                    # RRF with the usual constant 60
        total = sum(self.idf.get(w, self.max_idf) for w in set(q)) or 1.0
        hits = []
        for i, score in fused.most_common(k):
            s = self.sections[i]
            covered = sum(self.idf[w] for w in set(q) if w in self.terms[i])
            hits.append({"id": s.id, "title": s.title, "heading": s.heading, "effective": s.effective, "text": s.text,
                         "scores": {"bm25": round(bm25[i], 2), "cosine": round(cosine[i], 3),
                                    "rrf": round(score, 4), "coverage": round(covered / total, 2)}})
        return hits

    def is_strong(self, query: str, hits: list[dict]) -> bool:
        """Do the documents plausibly answer this? Thresholds were set by looking at real scores."""
        # A name the documents never mention ("delivery to Brazil") means a good-looking match is about something else.
        names = re.findall(r"(?<=[a-z,] )[A-Z][a-z]{2,}", query)
        if any(_stem(n.lower()) not in self.idf for n in names if n.lower() not in STOP):
            return False
        return any(h["scores"]["coverage"] >= 0.5 or h["scores"]["cosine"] >= 0.6 for h in hits)


def _rank(scores: list[float], floor: float) -> list[int]:
    return sorted((i for i, s in enumerate(scores) if s > floor), key=lambda i: -scores[i])


def load_embedder():
    from model2vec import StaticModel
    if not (config.EMBED_DIR / "model.safetensors").exists():
        from huggingface_hub import snapshot_download
        snapshot_download(config.EMBED_REPO, revision=config.EMBED_REVISION, local_dir=config.EMBED_DIR,
                          allow_patterns=["config.json", "model.safetensors", "tokenizer*.json", "modules.json"])
    return StaticModel.from_pretrained(config.EMBED_DIR, force_download=False)


@lru_cache
def get_kb(mode: str = config.RETRIEVAL) -> KnowledgeBase:
    return KnowledgeBase(mode)
