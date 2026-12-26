"""Intent Routing Engine.

A request is split into clauses (one per action), and each clause is classified into one of the
intents in intents.py by a TF-IDF (word 1-2 grams + character 3-5 grams) logistic-regression
model trained on the synthetic corpus. The router is local and free (no LLM call); it is used
1) by the offline rule planner, 2) as a cross-check on the LLM planner's routing, and 3) in the
routing-accuracy study (eval/).
"""
from __future__ import annotations

import re
import threading
import time

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score
from sklearn.pipeline import FeatureUnion, Pipeline

from .intents import INTENTS, corpus

ACTION_VERBS = ("email", "mail", "send", "notify", "inform", "let", "run", "process", "post", "give", "grant", "provision", "create", "set",
                "check", "show", "list", "find", "look", "get", "draft", "compose", "write", "prepare", "reply", "respond", "answer",
                "reconcile", "match", "calculate", "compute", "work", "add", "onboard", "register", "summarise", "summarize", "review",
                "analyse", "analyze", "scan", "audit", "apply", "book", "file", "mark", "generate", "open", "search", "tell", "pull",
                "share", "forward", "cc", "enable", "close", "disburse", "kick", "update", "report", "flag", "how", "what", "which", "who")
STRONG_SPLIT = re.compile(r"\s*(?:;|\?\s*|\.\s+|\band then\b|\bthen\b|\bafter that\b|\band also\b|\balso\b|\band finally\b|\bfinally\b|\bplus\b|\n)\s*", re.I)
AND_SPLIT = re.compile(r",?\s+and\s+|,\s+", re.I)


def split_clauses(text: str) -> list[str]:
    parts = [p.strip(" ,.") for p in STRONG_SPLIT.split(text or "") if p and p.strip(" ,.")]
    out = []
    for p in parts:
        pieces = AND_SPLIT.split(p)
        cur = pieces[0]
        for nxt in pieces[1:]:
            first = nxt.strip().split(" ", 1)[0].lower().strip(",")
            if first in ACTION_VERBS:
                out.append(cur.strip())
                cur = nxt
            else:
                cur = f"{cur}, {nxt}" if "," in p else f"{cur} and {nxt}"
        out.append(cur.strip())
    return [c for c in out if len(c) > 2]


class Router:
    def __init__(self):
        self.pipe: Pipeline | None = None
        self.labels: list[str] = []
        self.metrics: dict = {}
        self._lock = threading.Lock()

    def train(self) -> dict:
        t0 = time.time()
        train = corpus("train")
        test = corpus("test")
        X, y = [s for s, _ in train], [i for _, i in train]
        pipe = Pipeline([
            ("feats", FeatureUnion([
                ("word", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)),
                ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True, min_df=2)),
            ])),
            ("clf", LogisticRegression(C=8.0, max_iter=3000)),
        ])
        pipe.fit(X, y)
        Xt, yt = [s for s, _ in test], [i for _, i in test]
        pred = pipe.predict(Xt)
        per = {}
        for intent in INTENTS:
            idx = [k for k, v in enumerate(yt) if v == intent]
            if idx:
                per[intent] = round(float(np.mean([pred[k] == intent for k in idx])), 3)
        errors = [{"text": Xt[k], "expected": yt[k], "predicted": pred[k]} for k in range(len(yt)) if pred[k] != yt[k]]
        with self._lock:
            self.pipe = pipe
            self.labels = list(pipe.classes_)
            self.metrics = {"train_size": len(X), "test_size": len(Xt), "intents": len(INTENTS),
                            "accuracy": round(float(accuracy_score(yt, pred)), 4),
                            "macro_f1": round(float(f1_score(yt, pred, average="macro")), 4),
                            "per_intent": per, "errors": errors[:40], "train_seconds": round(time.time() - t0, 2),
                            "model": "TF-IDF (word 1-2 + char 3-5 grams) + logistic regression", "data": "synthetic, held-out test phrasings"}
        return self.metrics

    def classify(self, clause: str) -> tuple[str, float, list]:
        if self.pipe is None:
            self.train()
        proba = self.pipe.predict_proba([clause])[0]
        order = np.argsort(-proba)
        top = [(self.labels[i], round(float(proba[i]), 3)) for i in order[:3]]
        return top[0][0], top[0][1], top

    def _resplit(self, clause: str) -> list[str]:
        """Split 'X and Y' when both halves are confidently different intents (e.g. 'revenue by region and the KPI summary')."""
        parts = re.split(r"\s+and\s+|,\s+", clause)
        if len(parts) < 2:
            return [clause]
        for k in range(1, len(parts)):
            left, right = ", ".join(parts[:k]), ", ".join(parts[k:])
            if len(left.split()) < 2 or len(right.split()) < 2:
                continue
            li, lc, _ = self.classify(left)
            ri, rc, _ = self.classify(right)
            if li != ri and lc >= 0.4 and rc >= 0.4:
                return self._resplit(left) + self._resplit(right)
        return [clause]

    def route(self, text: str, threshold: float = 0.18) -> list[dict]:
        out = []
        clauses = [c2 for c in split_clauses(text) for c2 in self._resplit(c)]
        for c in clauses:
            intent, conf, top = self.classify(c)
            out.append({"clause": c, "intent": intent if conf >= threshold else None, "confidence": conf,
                        "agent": INTENTS[intent]["agent"] if conf >= threshold else None, "alternatives": top})
        return out


router = Router()
