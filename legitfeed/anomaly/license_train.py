"""Скрипт обучения и сохранения классификатора лицензий.

Использует встроенные обучающие данные из ``license_train_data.yaml``.
Модель сохраняется в ``data/models/license_classifier.joblib``.

Использование:
    python -m legitfeed.anomaly.license_train
    python -m legitfeed.anomaly.license train
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# Категории лицензий и их метки
CATEGORIES = ["allowed", "restricted", "forbidden", "unknown"]


def load_train_data(path: str | None = None) -> tuple[list[str], list[int]]:
    """Загрузить обучающие данные из YAML-файла."""
    p = Path(path) if path else Path(__file__).parent / "license_train_data.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8"))

    texts: list[str] = list(data["texts"])
    n_total = len(texts)
    n_allowed = data.get("metadata", {}).get("n_allowed", 0)
    n_restricted = data.get("metadata", {}).get("n_restricted", 0)
    n_forbidden = data.get("metadata", {}).get("n_forbidden", 0)
    n_unknown = data.get("metadata", {}).get("n_unknown", 0)

    labels = [0] * n_allowed + [1] * n_restricted + [2] * n_forbidden + [3] * n_unknown
    return texts, labels


def train(
    path: str | None = None,
    max_features: int = 3000,
    ngram_range: tuple[int, int] = (1, 2),
    C: float = 1.0,
) -> dict:
    """Обучить модель, сохранить на диск и вернуть метаданные."""
    from legitfeed.anomaly.license_classifier import (
        METADATA_PATH,
        VOCAB_PATH,
        MODEL_PATH,
        LicenseClassifier,
    )

    texts, labels = load_train_data(path)

    n_allowed = sum(1 for l in labels if l == 0)
    n_restricted = sum(1 for l in labels if l == 1)
    n_forbidden = sum(1 for l in labels if l == 2)
    n_unknown = sum(1 for l in labels if l == 3)

    print(f"Загружено {len(texts)} текстов:")
    print(f"  allowed: {n_allowed}")
    print(f"  restricted: {n_restricted}")
    print(f"  forbidden: {n_forbidden}")
    print(f"  unknown: {n_unknown}")

    clf = LicenseClassifier()
    metadata = clf.train(texts, labels, max_features=max_features, ngram_range=ngram_range, C=C)

    print(f"\nМодель сохранена в {MODEL_PATH}")
    print(f"Словарь сохранён в {VOCAB_PATH}")
    print(f"Метаданные: {json.dumps(metadata, indent=2, ensure_ascii=False)}")

    # Быстрая проверка
    test_texts = [
        "Permission is hereby granted, free of charge, to any person obtaining a copy of this software.",
        "This work is licensed under the Creative Commons Attribution-NonCommercial 4.0 International License.",
        "Unauthorized copying, distribution, modification of this software is strictly prohibited.",
        "This content is provided as-is. Usage terms are not explicitly stated.",
    ]
    print("\n--- Проверка на тестовых текстах ---")
    for t in test_texts:
        pred = clf.predict(t)
        label = pred.license_category
        print(f"  [{label}] {t[:60]}... (confidence={pred.confidence:.2f})")

    return metadata


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    metadata = train()
    print(f"\nГотово! Модель лицензий обучена и сохранена.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
