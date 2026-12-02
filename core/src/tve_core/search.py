"""프로젝트 문서 검색 (BM25, 인메모리).

평가 1건의 문서는 수십 개 수준이라 인메모리 색인으로 충분하다 (ADR-0006). 한국어는 형태소
분석기 없이 음절 2-gram으로 색인해 띄어쓰기·조사 차이에 강하게 만든다.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from .documents.models import Anchor, Document
from .evidence.verify import normalize

_TOKEN = re.compile(r"[가-힣]+|[A-Za-z]+|\d+(?:[.,]\d+)*")


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN.findall(normalize(text).lower()):
        if "가" <= match[0] <= "힣":
            if len(match) == 1:
                tokens.append(match)
            else:
                tokens.extend(match[i : i + 2] for i in range(len(match) - 1))
        else:
            tokens.append(match.replace(",", ""))
    return tokens


@dataclass(frozen=True)
class Hit:
    document_id: str
    block_index: int
    score: float
    text: str
    anchor: Anchor


class SearchIndex:
    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self._entries: list[tuple[str, int, str, Anchor, Counter[str], int]] = []
        self._df: Counter[str] = Counter()

    @classmethod
    def from_documents(cls, documents: Iterable[Document]) -> SearchIndex:
        index = cls()
        for doc in documents:
            index.add(doc)
        return index

    def add(self, document: Document) -> None:
        for block in document.blocks:
            tokens = tokenize(block.text)
            if not tokens:
                continue
            tf = Counter(tokens)
            self._entries.append(
                (document.id, block.index, block.text, block.anchor, tf, len(tokens))
            )
            self._df.update(tf.keys())

    def search(self, query: str, k: int = 10) -> list[Hit]:
        terms = tokenize(query)
        if not terms or not self._entries:
            return []
        n = len(self._entries)
        avg_len = sum(e[5] for e in self._entries) / n
        scored: list[Hit] = []
        for doc_id, idx, text, anchor, tf, length in self._entries:
            score = 0.0
            for term in terms:
                freq = tf.get(term, 0)
                if not freq:
                    continue
                df = self._df[term]
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                denom = freq + self.k1 * (1 - self.b + self.b * length / avg_len)
                score += idf * freq * (self.k1 + 1) / denom
            if score > 0:
                scored.append(Hit(doc_id, idx, score, text, anchor))
        scored.sort(key=lambda h: (-h.score, h.document_id, h.block_index))
        return scored[:k]
