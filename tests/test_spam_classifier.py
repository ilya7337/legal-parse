"""Тесты для ML-классификатора спама (SVM + TF-IDF)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from legitfeed.anomaly.spam_classifier import (
    METADATA_PATH,
    MODEL_PATH,
    VOCAB_PATH,
    SpamClassifier,
    SpamPrediction,
)


class TestSpamClassifierTrain:
    """Проверка обучения и сохранения модели."""

    def test_train_and_save(self, tmp_path: Path) -> None:
        texts = [
            "Новая версия Python вышла с улучшениями.",
            "КАЗИНО ЛУЧШЕЕ! КЛИКНИ И ПОЛУЧИ БОНУС!!!",
            "SQLAlchemy представила асинхронные драйверы.",
            "Кредит без отказа за 5 минут! Звони +7-999-123-45-67",
        ]
        labels = [0, 1, 0, 1]

        clf = SpamClassifier()
        metadata = clf.train(texts, labels)

        assert metadata["n_samples"] == 4
        assert metadata["n_features"] > 0

        # Модель и словарь сохранены
        assert MODEL_PATH.exists()
        assert VOCAB_PATH.exists()
        assert METADATA_PATH.exists()

        # Метаданные — валидный JSON
        meta = json.loads(METADATA_PATH.read_text(encoding="utf-8"))
        assert "trained_at" in meta

    def test_train_balanced_weights(self, tmp_path: Path) -> None:
        """Классификатор должен балансировать классы."""
        legit = ["хороший текст про технологии"] * 10
        spam = ["КАЗИНО БОНУС КЛИКНИ СЕЙЧАС!!!"] * 10
        labels = [0] * 10 + [1] * 10

        clf = SpamClassifier()
        clf.train(legit + spam, labels)

        # Проверка на сбалансированность
        legit_pred = clf.predict("хороший текст про технологии")
        spam_pred = clf.predict("КАЗИНО БОНУС КЛИКНИ СЕЙЧАС!!!")

        assert not legit_pred.is_spam, "Нормальный текст не должен быть определён как спам"
        assert spam_pred.is_spam, "Спам должен быть определён как спам"


class TestSpamClassifierPredict:
    """Проверка предсказаний модели."""

    def test_predict_untrained_returns_safe(self) -> None:
        clf = SpamClassifier()
        # Не обучена и не загружена
        pred = clf.predict("КАЗИНО БОНУС!!!")

        assert pred.is_spam is False
        assert pred.confidence == 0.0
        assert pred.reason == "model_not_loaded"

    def test_predict_after_train(self, tmp_path: Path) -> None:
        texts = [
            "Python 3.13 released with performance improvements.",
            "КАЗИНО ЛУЧШЕЕ! КЛИКНИ И ПОЛУЧИ БОНУС!!!",
            "Machine learning continues to develop rapidly.",
            "Кредит без отказа! Звони прямо сейчас!",
        ]
        labels = [0, 1, 0, 1]

        clf = SpamClassifier()
        clf.train(texts, labels)

        legit_pred = clf.predict("Python 3.13 released with performance improvements.")
        spam_pred = clf.predict("КАЗИНО ЛУЧШЕЕ! КЛИКНИ И ПОЛУЧИ БОНУС!!!")

        assert not legit_pred.is_spam
        assert spam_pred.is_spam

    def test_predict_confidence_range(self, tmp_path: Path) -> None:
        texts = [
            "хороший текст про технологии и программирование",
            "КАЗИНО БОНУС КЛИКНИ СЕЙЧАС!!!",
        ] * 5
        labels = [0, 1] * 5

        clf = SpamClassifier()
        clf.train(texts, labels)

        pred = clf.predict("хороший текст про технологии")
        assert 0.0 <= pred.confidence <= 1.0

    def test_predict_edge_cases(self, tmp_path: Path) -> None:
        texts = [
            "Python 3.13 released with performance improvements.",
            "КАЗИНО ЛУЧШЕЕ! КЛИКНИ И ПОЛУЧИ БОНУС!!!",
        ] * 5
        labels = [0, 1] * 5

        clf = SpamClassifier()
        clf.train(texts, labels)

        # Пустой текст
        pred_empty = clf.predict("")
        assert pred_empty.is_spam is False

        # Очень короткий текст
        pred_short = clf.predict("привет")
        assert isinstance(pred_short, SpamPrediction)


class TestSpamClassifierLoad:
    """Проверка загрузки модели с диска."""

    def test_load_fails_when_no_model(self, tmp_path: Path) -> None:
        # Переопределяем глобальные пути на временные
        import legitfeed.anomaly.spam_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "spam_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "spam_vocab.json"
            mod.METADATA_PATH = tmp_path / "spam_metadata.json"

            # Сбрасываем кэш глобального экземпляра
            mod._classifier = None

            clf = SpamClassifier()
            result = clf.load()
            assert result is False
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None

    def test_load_succeeds_after_train(self, tmp_path: Path) -> None:
        texts = ["хороший текст", "КАЗИНО БОНУС!!!"] * 10
        labels = [0, 1] * 10

        import legitfeed.anomaly.spam_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "spam_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "spam_vocab.json"
            mod.METADATA_PATH = tmp_path / "spam_metadata.json"

            clf1 = SpamClassifier()
            clf1.train(texts, labels)

            # Новый экземпляр должен загрузить модель
            clf2 = SpamClassifier()
            result = clf2.load()
            assert result is True
            assert clf2._trained is True

            # Предсказания должны работать
            pred = clf2.predict("КАЗИНО БОНУС!!!")
            assert pred.is_spam is True
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None


class TestSpamPrediction:
    """Проверка структуры SpamPrediction."""

    def test_spam_prediction_fields(self) -> None:
        pred = SpamPrediction(
            is_spam=True,
            confidence=0.85,
            reason="ml_classifier",
        )

        assert pred.is_spam is True
        assert pred.confidence == 0.85
        assert pred.reason == "ml_classifier"

    def test_legit_prediction_fields(self) -> None:
        pred = SpamPrediction(
            is_spam=False,
            confidence=0.15,
            reason="ml_classifier",
        )

        assert pred.is_spam is False
        assert pred.confidence == 0.15


class TestSpamRuleIntegration:
    """Интеграция ML-классификатора в правила детекции."""

    def test_rule_spam_ml_not_loaded(self, tmp_path: Path) -> None:
        from legitfeed.anomaly.rules import rule_spam_ml
        from legitfeed.models import CleanDoc

        import legitfeed.anomaly.spam_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "spam_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "spam_vocab.json"
            mod.METADATA_PATH = tmp_path / "spam_metadata.json"
            mod._classifier = None

            doc = CleanDoc(
                doc_id="test",
                source_id="test",
                url="http://example.com",
                canonical_url="http://example.com",
                title="Test",
                text="КАЗИНО ЛУЧШЕЕ! КЛИКНИ И ПОЛУЧИ БОНУС!!!",
            )

            # Модель не загружена → правило должно пропустить
            result = rule_spam_ml(doc)
            assert result is None
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None

    def test_rule_spam_ml_with_model(self, tmp_path: Path) -> None:
        from legitfeed.anomaly.rules import rule_spam_ml
        from legitfeed.models import CleanDoc

        import legitfeed.anomaly.spam_classifier as mod

        old_model = mod.MODEL_PATH
        old_vocab = mod.VOCAB_PATH
        old_meta = mod.METADATA_PATH

        try:
            mod.MODEL_PATH = tmp_path / "spam_classifier.joblib"
            mod.VOCAB_PATH = tmp_path / "spam_vocab.json"
            mod.METADATA_PATH = tmp_path / "spam_metadata.json"

            # Обучаем модель
            texts = ["хороший текст", "КАЗИНО БОНУС КЛИКНИ СЕЙЧАС!!!"] * 10
            labels = [0, 1] * 10

            clf = SpamClassifier()
            clf.train(texts, labels)

            # Спам-текст
            spam_doc = CleanDoc(
                doc_id="spam1",
                source_id="test",
                url="http://example.com/spam",
                canonical_url="http://example.com/spam",
                title="Spam",
                text="КАЗИНО ЛУЧШЕЕ! КЛИКНИ И ПОЛУЧИ БОНУС!!!",
            )
            result = rule_spam_ml(spam_doc)
            assert result is not None
            assert result.rule == "spam_ml"
            assert "ML-классификатор" in result.explanation

            # Нормальный текст
            legit_doc = CleanDoc(
                doc_id="legit1",
                source_id="test",
                url="http://example.com/legit",
                canonical_url="http://example.com/legit",
                title="Legit",
                text="Python 3.13 released with performance improvements.",
            )
            result = rule_spam_ml(legit_doc)
            assert result is None
        finally:
            mod.MODEL_PATH = old_model
            mod.VOCAB_PATH = old_vocab
            mod.METADATA_PATH = old_meta
            mod._classifier = None
