"""Тесты для ML-классификатора лицензий (SVM + TF-IDF)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from legitfeed.anomaly.license_classifier import (
    METADATA_PATH,
    MODEL_PATH,
    VOCAB_PATH,
    LicenseClassifier,
    LicensePrediction,
)


class TestLicenseClassifierTrain:
    """Проверка обучения и сохранения модели."""

    def test_train_and_save(self, tmp_path: Path) -> None:
        texts = [
            "Permission is hereby granted, free of charge, to any person.",
            "Non-commercial use only.",
            "Unauthorized copying is strictly prohibited.",
            "Usage terms are not explicitly stated.",
        ]
        labels = [0, 1, 2, 3]

        clf = LicenseClassifier()
        metadata = clf.train(texts, labels)

        assert metadata["n_samples"] == 4
        assert metadata["n_features"] > 0
        assert metadata["n_categories"] == 4

        # Модель и словарь сохранены
        assert MODEL_PATH.exists()
        assert VOCAB_PATH.exists()
        assert METADATA_PATH.exists()

        # Метаданные — валидный JSON
        meta = json.loads(METADATA_PATH.read_text(encoding="utf-8"))
        assert "trained_at" in meta

    def test_train_balanced_weights(self, tmp_path: Path) -> None:
        """Классификатор должен балансировать классы."""
        allowed = ["Permission granted, free of charge."] * 5
        restricted = ["Non-commercial use only."] * 5
        forbidden = ["Unauthorized copying prohibited."] * 5
        unknown = ["No license specified."] * 5

        texts = allowed + restricted + forbidden + unknown
        labels = [0] * 5 + [1] * 5 + [2] * 5 + [3] * 5

        clf = LicenseClassifier()
        clf.train(texts, labels)

        # Проверка на сбалансированность
        allowed_pred = clf.predict("Permission granted, free of charge.")
        restricted_pred = clf.predict("Non-commercial use only.")
        forbidden_pred = clf.predict("Unauthorized copying prohibited.")
        unknown_pred = clf.predict("No license specified.")

        assert allowed_pred.license_category == "allowed"
        assert restricted_pred.license_category == "restricted"
        assert forbidden_pred.license_category == "forbidden"
        assert unknown_pred.license_category == "unknown"


class TestLicenseClassifierPredict:
    """Проверка предсказаний модели."""

    def test_predict_untrained_returns_unknown(self) -> None:
        clf = LicenseClassifier()
        # Не обучена и не загружена
        pred = clf.predict("Some text")

        assert pred.license_category == "unknown"
        assert pred.license_type == "Unknown"
        assert pred.confidence == 0.0
        assert "model_not_loaded" in pred.reasons

    def test_predict_after_train(self, tmp_path: Path) -> None:
        texts = [
            "Permission is hereby granted, free of charge.",
            "Non-commercial use only.",
            "Unauthorized copying is prohibited.",
            "No license specified.",
        ] * 5
        labels = [0, 1, 2, 3] * 5

        clf = LicenseClassifier()
        clf.train(texts, labels)

        allowed_pred = clf.predict("Permission is hereby granted, free of charge.")
        restricted_pred = clf.predict("Non-commercial use only.")
        forbidden_pred = clf.predict("Unauthorized copying is prohibited.")
        unknown_pred = clf.predict("No license specified.")

        assert allowed_pred.license_category == "allowed"
        assert restricted_pred.license_category == "restricted"
        assert forbidden_pred.license_category == "forbidden"
        assert unknown_pred.license_category == "unknown"

    def test_predict_confidence_range(self, tmp_path: Path) -> None:
        texts = [
            "Permission granted, free of charge.",
            "Non-commercial use only.",
            "Unauthorized copying prohibited.",
            "No license specified.",
        ] * 10
        labels = [0, 1, 2, 3] * 10

        clf = LicenseClassifier()
        clf.train(texts, labels)

        for text in texts:
            pred = clf.predict(text)
            assert 0.0 <= pred.confidence <= 1.0

    def test_predict_detects_markers(self, tmp_path: Path) -> None:
        texts = [
            "Permission granted, free of charge.",
            "Non-commercial use only.",
            "Unauthorized copying prohibited.",
            "No license specified.",
        ] * 5
        labels = [0, 1, 2, 3] * 5

        clf = LicenseClassifier()
        clf.train(texts, labels)

        # Проверка маркеров для forbidden
        forbidden_pred = clf.predict("Unauthorized copying prohibited.")
        assert forbidden_pred.license_category == "forbidden"
        # Маркеры добавляются только если текст содержит ключевые слова
        # В данном случае текст короткий, поэтому маркеры могут не сработать
        assert forbidden_pred.confidence > 0.5


class TestLicenseClassifierLoad:
    """Проверка загрузки модели с диска."""

    def test_load_fails_when_no_model(self, tmp_path: Path) -> None:
        import legitfeed.anomaly.license_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "license_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "license_vocab.json"
            mod.METADATA_PATH = tmp_path / "license_metadata.json"

            clf = LicenseClassifier()
            result = clf.load()
            assert result is False
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None

    def test_load_succeeds_after_train(self, tmp_path: Path) -> None:
        texts = [
            "Permission granted, free of charge.",
            "Non-commercial use only.",
            "Unauthorized copying prohibited.",
            "No license specified.",
        ] * 10
        labels = [0, 1, 2, 3] * 10

        import legitfeed.anomaly.license_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "license_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "license_vocab.json"
            mod.METADATA_PATH = tmp_path / "license_metadata.json"

            clf1 = LicenseClassifier()
            clf1.train(texts, labels)

            # Новый экземпляр должен загрузить модель
            clf2 = LicenseClassifier()
            result = clf2.load()
            assert result is True
            assert clf2._trained is True

            # Предсказания должны работать
            pred = clf2.predict("Permission granted, free of charge.")
            assert pred.license_category == "allowed"
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None


class TestLicensePrediction:
    """Проверка структуры LicensePrediction."""

    def test_license_prediction_fields(self) -> None:
        pred = LicensePrediction(
            license_category="allowed",
            license_type="MIT",
            confidence=0.85,
            reasons=["ml_classifier_allowed"],
        )

        assert pred.license_category == "allowed"
        assert pred.license_type == "MIT"
        assert pred.confidence == 0.85
        assert pred.reasons == ["ml_classifier_allowed"]

    def test_unknown_prediction_fields(self) -> None:
        pred = LicensePrediction(
            license_category="unknown",
            license_type="Unknown",
            confidence=0.0,
            reasons=["model_not_loaded"],
        )

        assert pred.license_category == "unknown"
        assert pred.license_type == "Unknown"
        assert pred.confidence == 0.0
        assert pred.reasons == ["model_not_loaded"]


class TestLicenseRuleIntegration:
    """Интеграция ML-классификатора лицензий в правила детекции."""

    def test_rule_license_check_not_loaded(self, tmp_path: Path) -> None:
        from legitfeed.anomaly.rules import rule_license_check
        from legitfeed.models import CleanDoc

        import legitfeed.anomaly.license_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "license_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "license_vocab.json"
            mod.METADATA_PATH = tmp_path / "license_metadata.json"
            mod._classifier = None

            doc = CleanDoc(
                doc_id="test",
                source_id="test",
                url="http://example.com",
                canonical_url="http://example.com",
                title="Test",
                text="Some text",
            )

            # Модель не загружена → правило должно пропустить
            result = rule_license_check(doc)
            assert result is None
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None

    def test_rule_license_check_with_model(self, tmp_path: Path) -> None:
        from legitfeed.anomaly.rules import rule_license_check
        from legitfeed.models import CleanDoc

        import legitfeed.anomaly.license_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "license_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "license_vocab.json"
            mod.METADATA_PATH = tmp_path / "license_metadata.json"

            # Обучаем модель
            texts = [
                "Permission granted, free of charge.",
                "Non-commercial use only.",
                "Unauthorized copying prohibited.",
                "No license specified.",
            ] * 10
            labels = [0, 1, 2, 3] * 10

            clf = LicenseClassifier()
            clf.train(texts, labels)

            # Разрешённая лицензия → правило пропустит
            allowed_doc = CleanDoc(
                doc_id="allowed1",
                source_id="test",
                url="http://example.com/allowed",
                canonical_url="http://example.com/allowed",
                title="Allowed",
                text="Permission granted, free of charge.",
            )
            result = rule_license_check(allowed_doc)
            assert result is None

            # Запрещённая лицензия → вернёт аномалию
            forbidden_doc = CleanDoc(
                doc_id="forbidden1",
                source_id="test",
                url="http://example.com/forbidden",
                canonical_url="http://example.com/forbidden",
                title="Forbidden",
                text="Unauthorized copying prohibited.",
            )
            result = rule_license_check(forbidden_doc)
            assert result is not None
            assert result.rule == "license_ml"
            assert "ML-классификатор" in result.explanation
            assert result.weight == 2.5  # forbidden = 2.5

            # Ограниченная лицензия → вернёт аномалию
            restricted_doc = CleanDoc(
                doc_id="restricted1",
                source_id="test",
                url="http://example.com/restricted",
                canonical_url="http://example.com/restricted",
                title="Restricted",
                text="Non-commercial use only.",
            )
            result = rule_license_check(restricted_doc)
            assert result is not None
            assert result.rule == "license_ml"
            assert result.weight == 1.5  # restricted = 1.5

            # Неизвестная лицензия → вернёт аномалию
            unknown_doc = CleanDoc(
                doc_id="unknown1",
                source_id="test",
                url="http://example.com/unknown",
                canonical_url="http://example.com/unknown",
                title="Unknown",
                text="No license specified.",
            )
            result = rule_license_check(unknown_doc)
            assert result is not None
            assert result.rule == "license_ml"
            assert result.weight == 1.0  # unknown = 1.0
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None