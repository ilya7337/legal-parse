"""Скрипт обучения и сохранения SVM-классификатора спама.

Использует встроенные обучающие данные из ``train_data.yaml``.
Модель сохраняется в ``data/models/spam_classifier.joblib``.

Использование:
    python -m legitfeed.anomaly.train
    python -m legitfeed.anomaly train
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


def load_train_data(path: str | None = None) -> tuple[list[str], list[int]]:
    """Загрузить обучающие данные из YAML-файла.

    Метки выводятся автоматически: первые N текстов — нормальные (0),
    остальные — спам (1). N определяется из metadata.n_spam.
    """
    p = Path(path) if path else Path(__file__).parent / "train_data.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8"))

    texts: list[str] = list(data["texts"])
    n_total = len(texts)
    n_spam = data.get("metadata", {}).get("n_spam", 0)
    n_legit = n_total - n_spam

    labels = [0] * n_legit + [1] * n_spam
    return texts, labels


def train(
    path: str | None = None,
    max_features: int = 5000,
    ngram_range: tuple[int, int] = (1, 2),
    C: float = 1.0,
) -> dict:
    """Обучить модель, сохранить на диск и вернуть метаданные."""
    from legitfeed.anomaly.spam_classifier import (
        MODEL_PATH,
        VOCAB_PATH,
        METADATA_PATH,
        SpamClassifier,
    )

    texts, labels = load_train_data(path)

    n_spam = sum(labels)
    n_legit = len(labels) - n_spam

    print(f"Загружено {len(texts)} текстов: {n_legit} нормальных, {n_spam} спама")

    clf = SpamClassifier()
    metadata = clf.train(texts, labels, max_features=max_features, ngram_range=ngram_range, C=C)

    print(f"Модель сохранена в {MODEL_PATH}")
    print(f"Словарь сохранён в {VOCAB_PATH}")
    print(f"Метаданные: {json.dumps(metadata, indent=2, ensure_ascii=False)}")

    # Быстрая проверка
    test_texts = [
        "КАЗИНО ЛУЧШЕЕ! КЛИКНИ СЕЙЧАС И ПОЛУЧИ БОНУС!!!",
        "Новая версия Python 3.13 вышла с улучшенной производительностью.",
        "Кредит без отказа за 5 минут! Звоните +7-999-123-45-67",
        "SQLAlchemy 2.0 представила новый стиль работы с сессиями.",
    ]
    print("\n--- Проверка на тестовых текстах ---")
    for t in test_texts:
        pred = clf.predict(t)
        label = "СПАМ" if pred.is_spam else "норма"
        print(f"  [{label}] {t[:60]}... (confidence={pred.confidence:.2f})")

    return metadata


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    metadata = train()
    print(f"\nГотово! Модель обучена и сохранена.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
