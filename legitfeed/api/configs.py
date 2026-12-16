"""CRUD-сервис для редактирования YAML-конфигов из API.

Безопасность:
* редактируется только whitelist-файл из ``REGISTRY`` (имя приходит из URL и
  никогда не подставляется в путь напрямую);
* перед записью данные валидируются теми же pydantic-моделями, что использует
  пайплайн (невалидный конфиг не попадёт на диск);
* запрещены ``..`` в строках и NUL-байты (защита от path traversal в полях);
* запись атомарная: ``<file>.bak`` (предыдущая версия) + tmp + ``os.replace``;
* оптимистичная блокировка через ``revision`` (sha256 исходного файла):
  параллельное редактирование не «затрёт» чужие правки молча;
* после записи сбрасываются кэши: ``get_settings``, ``load_policy``,
  ``_registry_from_paths`` — иначе пайплайн увидит старый конфиг.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

import yaml

ConfigName = str

# --- описание редактируемых конфигов -------------------------------------------
# key            — корневой ключ списка в YAML (None — файл-объект целиком)
# item_id        — поле, уникальное в пределах списка
# model          — pydantic-модель элемента (валидация до записи)
# doc            — краткое описание для фронтенда
REGISTRY: dict[str, dict[str, Any]] = {
    "sources": {
        "file": "sources.yaml",
        "key": "sources",
        "item_id": "id",
        "model": "legitfeed.legal.registry.Source",
        "doc": "Реестр источников: правовой профиль, лицензия, rate limit",
    },
    "feeds": {
        "file": "feeds.yaml",
        "key": "feeds",
        "item_id": "source_id",
        "model": "legitfeed.legal.registry.FeedEntry",
        "doc": "RSS/Atom-фиды: source_id -> sources.yaml, limit, fixture",
    },
    "apis": {
        "file": "apis.yaml",
        "key": "apis",
        "item_id": "source_id",
        "model": "legitfeed.collect.specs.APISpec",
        "doc": "Публичные JSON API: endpoint, items_path, маппинг полей, пагинация",
    },
    "pages": {
        "file": "pages.yaml",
        "key": "pages",
        "item_id": "source_id",
        "model": "legitfeed.collect.specs.PageSpec",
        "doc": "HTML-страницы: url, urls, render_js, wait_selector",
    },
    "datasets": {
        "file": "datasets.yaml",
        "key": "datasets",
        "item_id": "source_id",
        "model": "legitfeed.collect.specs.DatasetSpec",
        "doc": "Готовые датасеты по URL: path, fmt, маппинг полей",
    },
    "crawl": {
        "file": "crawl.yaml",
        "key": "crawl",
        "item_id": "source_id",
        "model": "legitfeed.collect.specs.CrawlSpec",
        "doc": "Краулер: start_url, max_pages (в пределах одного домена)",
    },
    "legal_policy": {
        "file": "legal_policy.yaml",
        "key": None,
        "item_id": None,
        "model": "legitfeed.legal.policy.LegalPolicy",
        "doc": "Машиночитаемая юридическая политика (объект целиком)",
    },
}


class ConfigError(Exception):
    """Базовая ошибка сервиса конфигов."""


class ConfigNotFound(ConfigError):
    """Конфиг/элемент не найден."""


class ConfigConflict(ConfigError):
    """Ревизия не совпадает (файл изменён параллельно)."""


class ConfigValidationError(ConfigError):
    """Данные не прошли валидацию pydantic."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        super().__init__(_format_errors(errors))


def _format_errors(errors: list[dict[str, Any]]) -> str:
    lines = []
    for e in errors:
        loc = ".".join(str(p) for p in e.get("loc", ())) or "(root)"
        lines.append(f"{loc}: {e.get('msg', 'invalid value')}")
    return "; ".join(lines)


# --- утилиты -------------------------------------------------------------------


def _import_model(spec: str):
    module_name, cls_name = spec.rsplit(".", 1)
    module = __import__(module_name, fromlist=[cls_name])
    return getattr(module, cls_name)


def _check_strings(value: Any, path: str = "") -> None:
    """Запретить ``..``/NUL в строках — базовая защита от path traversal."""
    if isinstance(value, str):
        if "\x00" in value:
            raise ConfigValidationError(
                [{"loc": path.split(".") if path else ["(root)"], "msg": "NUL-байт в строке"}]
            )
        if ".." in value:
            raise ConfigValidationError(
                [{"loc": path.split(".") if path else ["(root)"], "msg": "недопустимый '..' в значении"}]
            )
    elif isinstance(value, dict):
        for k, v in value.items():
            _check_strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _check_strings(v, f"{path}.{i}")


def _read_file(path) -> tuple[str, Any]:
    """Прочитать YAML -> (revision, data)."""
    if not path.exists():
        return "", {}
    text = path.read_text(encoding="utf-8")
    revision = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        return revision, {}
    return revision, data


def _write_file(path, data: dict) -> str:
    """Атомарная запись: .bak предыдущей версии + tmp + os.replace."""
    if path.exists():
        backup = path.with_suffix(path.suffix + ".bak")
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    rendered = yaml.safe_dump(
        data, allow_unicode=True, sort_keys=False, default_flow_style=False
    )
    tmp.write_text(rendered, encoding="utf-8")
    os.replace(tmp, path)
    return _read_file(path)[0]



def _config_path(name: str):
    from config.settings import get_settings

    if name not in REGISTRY:
        raise ConfigNotFound(f"неизвестный конфиг: {name}")
    config_dir = get_settings().config_dir
    path = (config_dir / REGISTRY[name]["file"]).resolve()
    if path.parent != config_dir.resolve():
        raise ConfigNotFound(f"недопустимый путь конфига: {name}")
    return path


def _validate_items(name: str, items: list[dict]) -> list[dict]:
    """Валидировать список элементов через модель пайплайна; вернуть нормализованные dict."""
    spec = REGISTRY[name]
    model = _import_model(spec["model"])
    out: list[dict] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ConfigValidationError(
                [{"loc": [i], "msg": "элемент должен быть объектом"}]
            )
        try:
            parsed = model.model_validate(item)
        except Exception as exc:  # pydantic.ValidationError
            errors = []
            for err in getattr(exc, "errors", lambda: [])():
                loc = [i, *err.get("loc", ())]
                errors.append({"loc": loc, "msg": err.get("msg", str(exc))})
            if not errors:
                errors = [{"loc": [i], "msg": str(exc)}]
            raise ConfigValidationError(errors) from exc
        out.append(parsed.model_dump(mode="json"))
    return out


def _validate_object(name: str, data: dict) -> dict:
    """Валидировать файл-объект (legal_policy) через модель."""
    model = _import_model(REGISTRY[name]["model"])
    try:
        parsed = model.model_validate(data)
    except Exception as exc:
        errors = []
        for err in getattr(exc, "errors", lambda: [])():
            errors.append(
                {"loc": list(err.get("loc", ())), "msg": err.get("msg", str(exc))}
            )
        if not errors:
            errors = [{"loc": [], "msg": str(exc)}]
        raise ConfigValidationError(errors) from exc
    return parsed.model_dump(mode="json")


def _check_item_ids(name: str, items: list[dict]) -> None:
    """Проверить уникальность item_id."""
    id_field = REGISTRY[name]["item_id"]
    seen: set[str] = set()
    errors = []
    for i, item in enumerate(items):
        value = item.get(id_field)
        if not value:
            errors.append({"loc": [i, id_field], "msg": f"обязательное поле {id_field}"})
            continue
        if value in seen:
            errors.append({"loc": [i, id_field], "msg": f"дубликат {id_field}={value!r}"})
        seen.add(value)
    if errors:
        raise ConfigValidationError(errors)


def _find_item(items: list[dict], item_id: str, id_field: str) -> int:
    for i, item in enumerate(items):
        if str(item.get(id_field, "")) == item_id:
            return i
    raise ConfigNotFound(f"элемент {item_id!r} не найден")



# --- публичный API сервиса -----------------------------------------------------


def list_configs() -> list[dict[str, Any]]:
    """Список редактируемых конфигов: имя, файл, число элементов, описание."""
    from config.settings import get_settings

    out = []
    config_dir = get_settings().config_dir
    for name, spec in REGISTRY.items():
        path = config_dir / spec["file"]
        revision, data = _read_file(path)
        if spec["key"] is None:
            count = 1 if data else 0
            ids: list[str] = []
        else:
            raw = data.get(spec["key"], []) or []
            items = raw if isinstance(raw, list) else []
            count = len(items)
            ids = [str(i.get(spec["item_id"], "")) for i in items if isinstance(i, dict)]
        out.append(
            {
                "name": name,
                "file": spec["file"],
                "item_id": spec["item_id"],
                "revision": revision,
                "exists": path.exists(),
                "count": count,
                "ids": ids,
                "doc": spec["doc"],
            }
        )
    return out


def get_config(name: str) -> dict[str, Any]:
    """Прочитать конфиг: {name, revision, ...данные}.

    Для списковых конфигов возвращает ``{"name", "revision", "items": [...]}``,
    для ``legal_policy`` — ``{"name", "revision", "data": {...}}``.
    """
    spec = REGISTRY.get(name)
    if spec is None:
        raise ConfigNotFound(f"неизвестный конфиг: {name}")
    path = _config_path(name)
    revision, data = _read_file(path)
    if spec["key"] is None:
        return {"name": name, "revision": revision, "data": data}
    items = data.get(spec["key"], []) or []
    if not isinstance(items, list):
        items = []
    return {"name": name, "revision": revision, "items": items}


def replace_config(name: str, payload: dict[str, Any], revision: str | None = None) -> dict[str, Any]:
    """Полностью заменить конфиг (проверка ревизии + валидация перед записью)."""
    spec = REGISTRY.get(name)
    if spec is None:
        raise ConfigNotFound(f"неизвестный конфиг: {name}")
    path = _config_path(name)
    current_revision, current = _read_file(path)
    if revision is not None and revision != current_revision:
        raise ConfigConflict(
            f"конфиг {name} изменён параллельно (ожидалась ревизия {revision!r}, "
            f"сейчас {current_revision!r})"
        )
    if spec["key"] is None:
        if not isinstance(payload, dict):
            raise ConfigValidationError([{"loc": ["(root)"], "msg": "ожидался объект"}])
        _check_strings(payload)
        validated = _validate_object(name, payload)
        _write_file(path, validated)
        _reset_caches()
        return {"name": name, "revision": _read_file(path)[0], "data": validated}
    items = payload.get("items", payload if isinstance(payload, list) else None)
    if items is None:
        raise ConfigValidationError([{"loc": ["items"], "msg": "ожидался список items"}])
    if not isinstance(items, list):
        raise ConfigValidationError([{"loc": ["items"], "msg": "items должен быть списком"}])
    _check_strings(items)
    validated_items = _validate_items(name, items)
    _check_item_ids(name, validated_items)
    # сохраняем прочие ключи файла (если есть), заменяем только список
    new_data = dict(current) if isinstance(current, dict) else {}
    new_data[spec["key"]] = validated_items
    _write_file(path, new_data)
    _reset_caches()
    return {"name": name, "revision": _read_file(path)[0], "items": validated_items}


def create_item(name: str, item: dict[str, Any]) -> dict[str, Any]:
    """Добавить элемент в список."""
    spec = REGISTRY.get(name)
    if spec is None:
        raise ConfigNotFound(f"неизвестный конфиг: {name}")
    if spec["key"] is None:
        raise ConfigValidationError(
            [{"loc": ["(root)"], "msg": f"конфиг {name} — объект, используйте PUT /api/configs/{name}"}]
        )
    if not isinstance(item, dict):
        raise ConfigValidationError([{"loc": ["(root)"], "msg": "ожидался объект"}])
    _check_strings(item)
    [validated] = _validate_items(name, [item])
    path = _config_path(name)
    _, data = _read_file(path)
    items = list(data.get(spec["key"], []) or [])
    _check_item_ids(name, [*items, validated])
    items.append(validated)
    data = dict(data) if isinstance(data, dict) else {}
    data[spec["key"]] = items
    _write_file(path, data)
    _reset_caches()
    return validated


def patch_item(
    name: str, item_id: str, patch: dict[str, Any], revision: str | None = None
) -> dict[str, Any]:
    """Точечно обновить поля элемента (например, ``{"enabled": false}``)."""
    spec = REGISTRY.get(name)
    if spec is None:
        raise ConfigNotFound(f"неизвестный конфиг: {name}")
    if not isinstance(patch, dict):
        raise ConfigValidationError([{"loc": ["(root)"], "msg": "ожидался объект"}])
    _check_strings(patch)
    path = _config_path(name)
    if spec["key"] is None:
        current_revision, current = _read_file(path)
        if revision is not None and revision != current_revision:
            raise ConfigConflict(f"конфиг {name} изменён параллельно")
        merged = {**current, **patch}
        validated = _validate_object(name, merged)
        _write_file(path, validated)
        _reset_caches()
        return {"name": name, "revision": _read_file(path)[0], "data": validated}
    current_revision, data = _read_file(path)
    if revision is not None and revision != current_revision:
        raise ConfigConflict(f"конфиг {name} изменён параллельно")
    items = list(data.get(spec["key"], []) or [])
    idx = _find_item(items, item_id, spec["item_id"])
    merged_item = {**items[idx], **patch}
    [validated] = _validate_items(name, [merged_item])
    if validated.get(spec["item_id"]) != items[idx].get(spec["item_id"]):
        raise ConfigValidationError(
            [{"loc": ["item_id"], "msg": "нельзя менять идентификатор через PATCH"}]
        )
    items[idx] = validated
    _check_item_ids(name, items)
    new_data = dict(data)
    new_data[spec["key"]] = items
    _write_file(path, new_data)
    _reset_caches()
    return validated


def delete_item(name: str, item_id: str) -> dict[str, Any]:
    """Удалить элемент из списка."""
    spec = REGISTRY.get(name)
    if spec is None:
        raise ConfigNotFound(f"неизвестный конфиг: {name}")
    if spec["key"] is None:
        raise ConfigValidationError(
            [{"loc": ["(root)"], "msg": f"конфиг {name} нельзя удалить по элементу"}]
        )
    path = _config_path(name)
    _, data = _read_file(path)
    items = list(data.get(spec["key"], []) or [])
    idx = _find_item(items, item_id, spec["item_id"])
    removed = items.pop(idx)
    new_data = dict(data)
    new_data[spec["key"]] = items
    _write_file(path, new_data)
    _reset_caches()
    return {"deleted": removed}


def _reset_caches() -> None:
    """Сбросить все кэши загрузки конфигов, чтобы пайплайн увидел изменения."""
    from config.settings import reset_settings_cache
    from legitfeed.legal import policy as policy_mod
    from legitfeed.legal import registry as registry_mod

    reset_settings_cache()
    policy_mod.load_policy.cache_clear()
    registry_mod._registry_from_paths.cache_clear()


def describe_models() -> dict[str, Any]:
    """JSON-схемы pydantic-моделей конфигов — для генерации форм на фронтенде."""
    out: dict[str, Any] = {}
    for name, spec in REGISTRY.items():
        model = _import_model(spec["model"])
        try:
            out[name] = model.model_json_schema()
        except Exception:  # noqa: BLE001 - схема не критична
            out[name] = {}
    return out
