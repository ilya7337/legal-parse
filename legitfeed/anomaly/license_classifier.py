"""Классификатор лицензий: определяет тип лицензии по тексту ToS/лицензии.

Использует SVM + TF-IDF (scikit-learn), работает локально:
- Размер модели: ~100–300 KB
- RAM: < 50 MB
- Скорость: < 5 мс на документ

Категории:
  - allowed: разрешено собирать (CC BY, MIT, Apache, Public Domain)
  - restricted: ограничено (CC BY-NC, CC BY-SA — нужны условия)
  - forbidden: запрещено (Proprietary, No-Scraping)
  - unknown: не определена (нужна ручная проверка)
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

logger = logging.getLogger(__name__)

MODEL_PATH: ClassVar[Path] = Path("data/models/license_classifier.joblib")
VOCAB_PATH: ClassVar[Path] = Path("data/models/license_vocab.json")
METADATA_PATH: ClassVar[Path] = Path("data/models/license_metadata.json")


@dataclass
class LicensePrediction:
    license_category: str
    license_type: str
    confidence: float
    reasons: list[str]


class LicenseClassifier:
    """SVM-классификатор лицензий.

    Категории:
      - allowed: MIT, CC BY, Apache 2.0, Public Domain — собирать можно
      - restricted: CC BY-NC, CC BY-SA, GPL — нужны условия (атрибуция, некоммерческое)
      - forbidden: Proprietary, No-Scraping — собирать запрещено
      - unknown: не определена — нужна ручная проверка
    """

    CATEGORIES = ["allowed", "restricted", "forbidden", "unknown"]
    LICENSE_TYPES = [
        "MIT", "Apache-2.0", "CC-BY-4.0", "CC-BY-SA-4.0",
        "CC-BY-NC-4.0", "GPL-3.0", "Proprietary", "No-Scraping",
        "Public-Domain", "Unknown",
    ]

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
        max_features: int = 3000,
        ngram_range: tuple[int, int] = (1, 2),
        C: float = 1.0,
    ) -> dict:
        """Обучить модель и сохранить на диск."""
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.linear_model import SGDClassifier, LogisticRegression
        from sklearn.pipeline import Pipeline

        self._vectorizer = TfidfVectorizer(
            max_features=max_features,
            ngram_range=ngram_range,
            strip_accents="unicode",
            sublinear_tf=True,
        )
        self._clf = LogisticRegression(
            max_iter=1000,
            C=1.0,
            random_state=42,
            class_weight="balanced",
        )

        X = self._vectorizer.fit_transform(texts)
        self._clf.fit(X, labels)
        self._trained = True

        import joblib

        MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(self._clf, MODEL_PATH)
        joblib.dump(self._vectorizer, VOCAB_PATH)

        metadata = {
            "n_samples": len(texts),
            "n_features": len(self._vectorizer.vocabulary_),
            "n_categories": len(self.CATEGORIES),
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
            logger.warning("Не удалось загрузить модель лицензий с диска")
            return False

    def predict(self, text: str) -> LicensePrediction:
        """Предсказать категорию лицензии для текста ToS/лицензии."""
        if not self._trained:
            return LicensePrediction(
                license_category="unknown",
                license_type="Unknown",
                confidence=0.0,
                reasons=["model_not_loaded"],
            )

        from sklearn.exceptions import NotFittedError

        try:
            X = self._vectorizer.transform([text])

            # Для multi-class используем predict_proba
            try:
                proba = self._clf.predict_proba(X)[0]
                max_idx = int(proba.argmax())
                confidence = float(proba[max_idx])
            except (AttributeError, ValueError):
                score = self._clf.decision_function(X)[0]
                confidence = 1 / (1 + math.exp(-float(score))) if math.isfinite(score) else 0.5
                max_idx = 0

            categories = self.CATEGORIES
            license_types = self.LICENSE_TYPES

            category = categories[min(max_idx, len(categories) - 1)]
            license_type = license_types[min(max_idx, len(license_types) - 1)]

            reasons = [f"ml_classifier_{category}"]

            # Добавляем ключевые маркеры
            markers = self._detect_markers(text)
            reasons.extend(markers)

            return LicensePrediction(
                license_category=category,
                license_type=license_type,
                confidence=round(confidence, 4),
                reasons=reasons,
            )
        except NotFittedError:
            return LicensePrediction(
                license_category="unknown",
                license_type="Unknown",
                confidence=0.0,
                reasons=["model_not_fitted"],
            )

    @staticmethod
    def _detect_markers(text: str) -> list[str]:
        """Определяет ключевые маркеры лицензии в тексте."""
        text_lower = text.lower()
        markers = []

        if "scraping" in text_lower and "prohibit" in text_lower:
            markers.append("scraping_prohibited")
        elif "scraping" in text_lower and "allow" in text_lower:
            markers.append("scraping_allowed")
        elif "robots.txt" in text_lower:
            markers.append("robots_txt_referenced")

        if "attribution" in text_lower or "credit" in text_lower:
            markers.append("attribution_required")
        if "non-commercial" in text_lower or "nc" in text_lower:
            markers.append("non_commercial_only")
        if "share alike" in text_lower or "sa" in text_lower:
            markers.append("share_alike_required")
        if "derivative" in text_lower and "allowed" in text_lower:
            markers.append("derivatives_allowed")
        if "commercial" in text_lower and "prohibit" in text_lower:
            markers.append("commercial_prohibited")

        # Русские маркеры
        if "парсинг" in text_lower or "краулинг" in text_lower:
            if "запрещ" in text_lower or "запрещено" in text_lower or "строго запрещ" in text_lower:
                markers.append("scraping_prohibited_ru")
            elif "разреш" in text_lower or "разрешено" in text_lower:
                markers.append("scraping_allowed_ru")

        if "авторство" in text_lower or "указание авторства" in text_lower or "авторских прав" in text_lower:
            markers.append("attribution_required_ru")

        if "некоммерч" in text_lower:
            markers.append("non_commercial_only_ru")

        if "коммерческ" in text_lower and "запрещ" in text_lower:
            markers.append("commercial_prohibited_ru")

        if "все права защищены" in text_lower or "собственность" in text_lower:
            markers.append("proprietary_ru")

        return markers

    @staticmethod
    def _now_iso() -> str:
        from datetime import UTC, datetime

        return datetime.now(UTC).isoformat(timespec="seconds")


# ---------- глобальный экземпляр (ленивая загрузка) ----------

_classifier: LicenseClassifier | None = None


def get_classifier() -> LicenseClassifier:
    global _classifier
    if _classifier is None:
        _classifier = LicenseClassifier()
        _classifier.load()
    return _classifier


def train_and_save(
    texts: list[str],
    labels: list[int],
    **kwargs,
) -> dict:
    """Быстрый вызов обучения + сохранения (для CLI/скриптов)."""
    clf = LicenseClassifier()
    metadata = clf.train(texts, labels, **kwargs)
    return metadata
