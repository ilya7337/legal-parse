"""SVM-классификатор спама на TF-IDF (scikit-learn).

Работает локально, без GPU, без тяжёлых зависимостей.
Модель кэшируется в ``data/models/spam_classifier.joblib``.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

import yaml

logger = logging.getLogger(__name__)

MODEL_PATH: ClassVar[Path] = Path("data/models/spam_classifier.joblib")
VOCAB_PATH: ClassVar[Path] = Path("data/models/spam_vocab.json")
METADATA_PATH: ClassVar[Path] = Path("data/models/spam_metadata.json")


@dataclass
class SpamPrediction:
    is_spam: bool
    confidence: float
    reason: str


class SpamClassifier:
    """SVM + TF-IDF для детекции спама.

    Используется ``scikit-learn``, работает на любом ноутбуке:
    - Размер модели: ~100–500 KB
    - RAM: < 50 MB
    - Скорость: < 5 мс на документ
    """

    def __init__(self, threshold: float = 0.5):
        self.threshold = threshold
        self._vectorizer: object | None = None
        self._clf: object | None = None
        self._trained = False

    # ---------- обучение ----------

    def train(
        self,
        texts: list[str],
        labels: list[int],
        *,
        max_features: int = 5000,
        ngram_range: tuple[int, int] = (1, 2),
        C: float = 1.0,
    ) -> dict:
        """Обучить модель и сохранить на диск."""
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.linear_model import SGDClassifier
        from sklearn.pipeline import Pipeline

        self._vectorizer = TfidfVectorizer(
            max_features=max_features,
            ngram_range=ngram_range,
            strip_accents="unicode",
            sublinear_tf=True,
        )
        self._clf = SGDClassifier(
            loss="hinge",           # linear SVM
            max_iter=1000,
            tol=1e-3,
            random_state=42,
            class_weight="balanced",
        )

        X = self._vectorizer.fit_transform(texts)
        self._clf.fit(X, labels)
        self._trained = True

        # Сохраняем
        import joblib

        MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(self._clf, MODEL_PATH)
        joblib.dump(self._vectorizer, VOCAB_PATH)

        metadata = {
            "n_samples": len(texts),
            "n_features": len(self._vectorizer.vocabulary_),
            "ngram_range": list(ngram_range),
            "C": C,
            "trained_at": self._now_iso(),
        }
        METADATA_PATH.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")

        return metadata

    def load(self) -> bool:
        """Загрузить модель с диска. Возвращает True если успешно."""
        try:
            import joblib

            if not MODEL_PATH.exists() or not VOCAB_PATH.exists():
                return False

            self._clf = joblib.load(MODEL_PATH)
            self._vectorizer = joblib.load(VOCAB_PATH)
            self._trained = True
            return True
        except Exception:  # noqa: BLE001
            logger.warning("Не удалось загрузить модель спама с диска")
            return False

    def predict(self, text: str) -> SpamPrediction:
        """Предсказать спам для одного текста."""
        if not self._trained:
            return SpamPrediction(is_spam=False, confidence=0.0, reason="model_not_loaded")

        from sklearn.exceptions import NotFittedError

        try:
            X = self._vectorizer.transform([text])
            score = self._clf.decision_function(X)[0]
            is_spam = score >= self.threshold

            # confidence = сигмоида от decision_function
            confidence = 1 / (1 + math.exp(-score)) if math.isfinite(score) else 0.5

            return SpamPrediction(
                is_spam=bool(is_spam),
                confidence=round(confidence, 4),
                reason="ml_classifier" if is_spam else "ml_classifier",
            )
        except NotFittedError:
            return SpamPrediction(is_spam=False, confidence=0.0, reason="model_not_fitted")

    @staticmethod
    def _now_iso() -> str:
        from datetime import UTC, datetime

        return datetime.now(UTC).isoformat(timespec="seconds")


# ---------- глобальный экземпляр (ленивая загрузка) ----------

_classifier: SpamClassifier | None = None


def get_classifier() -> SpamClassifier:
    global _classifier
    if _classifier is None:
        _classifier = SpamClassifier()
        _classifier.load()
    return _classifier


def train_and_save(
    texts: list[str],
    labels: list[int],
    **kwargs,
) -> dict:
    """Быстрый вызов обучения + сохранения (для CLI/скриптов)."""
    clf = SpamClassifier()
    metadata = clf.train(texts, labels, **kwargs)
    return metadata
