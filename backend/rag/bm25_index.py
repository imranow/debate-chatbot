import csv
import os
import pickle
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

from backend.rag.retrieval import RetrievedChunk

# Speeches shorter than this never come back from a keyword search. BM25 favours
# short texts, so moderator prompts and cut-off fragments ("Yes, we did.") would
# otherwise take the place of passages that say something.
MIN_SPEECH_WORDS = 11

# Ignored in questions, so that "How did the candidates ..." does not match every
# speech containing "how did". Includes the pieces _tokenize makes of contractions
# ("what's" -> "what", "s") and words nearly every question about a debate uses.
# Words that can carry the meaning of a question ("no", "not", "us") are left out.
STOP_WORDS = frozenset("""
    a an and are as at be been by can could did do does for from had has have he
    her him his how i if in into is it its me my of on or our she should so than
    that the their them there these they this those to was we were what when
    where which who whom whose why will with would you your
    d ll m re s t ve
    about candidate candidates say saying said says
""".split())


def _tokenize(text: str) -> List[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _open_csv_with_guess(path: str) -> Tuple[Any, str]:
    encodings = ["utf-8-sig", "utf-8", "cp1252", "latin-1"]
    for enc in encodings:
        try:
            f = open(path, "r", encoding=enc, newline="")
            f.read(4096)
            f.seek(0)
            return f, enc
        except UnicodeDecodeError:
            continue
    f = open(path, "r", encoding="utf-8", errors="replace", newline="")
    return f, "utf-8(replace)"


@dataclass
class BM25Document:
    id: str
    tokens: List[str]
    fields: Dict[str, Any]


class BM25Index:

    def __init__(self, documents: List[BM25Document]):
        from rank_bm25 import BM25Okapi  # type: ignore

        self._documents = documents
        self._id_to_idx = {d.id: i for i, d in enumerate(documents)}
        corpus = [d.tokens for d in documents]
        self._bm25 = BM25Okapi(corpus)

    @classmethod
    def from_csv(cls, csv_path: str, embed_field: str = "chunk_text") -> "BM25Index":
        documents: List[BM25Document] = []
        f, _enc = _open_csv_with_guess(csv_path)
        with f:
            reader = csv.DictReader(f)
            row_id = 0
            for row in reader:
                row_id += 1
                speech = (row.get("speech") or "").strip()
                if not speech:
                    continue
                speaker = (row.get("speaker") or "").strip()
                chunk_text = ("%s: %s" % (speaker, speech)).strip() if speaker else speech

                fields: Dict[str, Any] = {
                    embed_field: chunk_text,
                    "speech": speech,
                    "speaker": speaker,
                    "date": (row.get("date") or "").strip(),
                    "debate_name": (row.get("debate_name") or "").strip(),
                    "debate_section": (row.get("debate_section") or "").strip(),
                    "source_file": os.path.basename(csv_path),
                }
                sts = (row.get("speaking_time_seconds") or "").strip()
                if sts:
                    try:
                        fields["speaking_time_seconds"] = float(sts)
                    except Exception:
                        fields["speaking_time_seconds"] = sts

                documents.append(BM25Document(
                    id="row-%d" % row_id,
                    tokens=_tokenize(chunk_text),
                    fields=fields,
                ))
        if not documents:
            raise ValueError("No speeches found in %s: is it the transcript CSV?" % csv_path)
        return cls(documents)

    @classmethod
    def load(cls, pickle_path: str) -> "BM25Index":
        with open(pickle_path, "rb") as f:
            return pickle.load(f)

    def save(self, pickle_path: str) -> None:
        os.makedirs(os.path.dirname(pickle_path) or ".", exist_ok=True)
        with open(pickle_path, "wb") as f:
            pickle.dump(self, f)

    def search(self, query: str, top_k: int = 20) -> List[RetrievedChunk]:
        tokens = [t for t in _tokenize(query) if t not in STOP_WORDS]
        if not tokens:
            return []
        scores = self._bm25.get_scores(tokens)

        # Best first, passing over speeches that are too short. They stay in the
        # index because the knowledge graph looks documents up by ID.
        top: List[int] = []
        for idx in sorted(range(len(scores)), key=lambda i: scores[i], reverse=True):
            if scores[idx] <= 0 or len(top) >= top_k:
                break
            if len(_tokenize(self._documents[idx].fields.get("speech") or "")) >= MIN_SPEECH_WORDS:
                top.append(idx)

        return [
            RetrievedChunk(
                id=self._documents[idx].id,
                score=scores[idx] / scores[top[0]],  # normalize to [0, 1]
                fields=dict(self._documents[idx].fields),
            )
            for idx in top
        ]

    def get_document_by_id(self, doc_id: str) -> Optional[BM25Document]:
        idx = self._id_to_idx.get(doc_id)
        if idx is None:
            return None
        return self._documents[idx]

    @property
    def num_documents(self) -> int:
        return len(self._documents)
