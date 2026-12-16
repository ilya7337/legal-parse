"""Тесты API редактирования конфигов и запуска парсинга.

Все изменения пишутся в изолированную копию config/, рабочие файлы не трогаем.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from config.settings import reset_settings_cache
from legitfeed.api import configs as cfg_service
from legitfeed.api.app import app

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """TestClient, у которого config_dir и data_dir указывают в tmp_path.

    Изоляция достигается подменой функций, читающих конфиги: ``configs``
    берёт ``config_dir`` через ``config.settings.get_settings``, а ``load_policy``
    / ``load_registry`` — через тот же ``get_settings``. Чтобы не потерять
    изоляцию после ``_reset_caches()`` (который зовёт ``get_settings.cache_clear``),
    подменяем ``get_settings`` в обоих модулях на возврат изолированного объекта.
    """
    from config.settings import Settings

    cfg_copy = tmp_path / "config"
    shutil.copytree(PROJECT_ROOT / "config", cfg_copy)
    isolated = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'test.db').as_posix()}",
        data_dir=tmp_path / "data",
        config_dir=cfg_copy,
        offline=True,
    )

    for mod in (
        "config.settings",
        "legitfeed.api.configs",
        "legitfeed.api.app",
        "legitfeed.legal.registry",
        "legitfeed.legal.policy",
        "legitfeed.legal.auditor",
        "legitfeed.collect.specs",
        "legitfeed.pipeline.runner",
    ):
        monkeypatch.setattr(f"{mod}.get_settings", lambda: isolated, raising=False)

    # Первый вызов заполнит кэш с изолированными путями; после каждого
    # _reset_caches() он снова вернёт изолированный settings.
    monkeypatch.setattr(
        "config.settings.get_settings",
        lambda: isolated,
    )
    monkeypatch.setattr(
        "config.settings.reset_settings_cache",
        lambda: None,
    )
    cfg_service._reset_caches()
    yield TestClient(app)
    cfg_service._reset_caches()


def test_list_configs(client):
    resp = client.get("/api/configs")
    assert resp.status_code == 200
    names = {c["name"] for c in resp.json()}
    assert names >= {"sources", "feeds", "apis", "pages", "datasets", "crawl", "legal_policy"}
    feeds = next(c for c in resp.json() if c["name"] == "feeds")
    assert feeds["item_id"] == "source_id"
    assert "revision" in feeds


def test_get_config_feeds(client):
    resp = client.get("/api/configs/feeds")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "feeds"
    assert isinstance(body["items"], list)
    assert body["revision"]


def test_get_config_legal_policy_object(client):
    resp = client.get("/api/configs/legal_policy")
    assert resp.status_code == 200
    body = resp.json()
    assert "data" in body
    assert "forbidden_actions" in body["data"]


def test_get_unknown_config_404(client):
    resp = client.get("/api/configs/does_not_exist")
    assert resp.status_code == 404


def test_patch_item_toggle_enabled(client):
    before = client.get("/api/configs/feeds").json()
    item = before["items"][0]
    sid = item["source_id"]
    new_enabled = not item.get("enabled", True)

    resp = client.patch(
        f"/api/configs/feeds/items/{sid}",
        json={"enabled": new_enabled},
        params={"revision": before["revision"]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["enabled"] is new_enabled

    # Изменение попало на диск и revision изменился
    after = client.get("/api/configs/feeds").json()
    assert after["revision"] != before["revision"]
    assert next(i for i in after["items"] if i["source_id"] == sid)["enabled"] is new_enabled


def test_patch_item_stale_revision_409(client):
    before = client.get("/api/configs/feeds").json()
    sid = before["items"][0]["source_id"]
    resp = client.patch(
        f"/api/configs/feeds/items/{sid}",
        json={"enabled": False},
        params={"revision": "deadbeefdeadbeef"},
    )
    assert resp.status_code == 409


def test_patch_item_unknown_item_404(client):
    resp = client.patch("/api/configs/feeds/items/nope", json={"enabled": False})
    assert resp.status_code == 404


def test_patch_invalid_value_422(client):
    before = client.get("/api/configs/feeds").json()
    sid = before["items"][0]["source_id"]
    resp = client.patch(f"/api/configs/feeds/items/{sid}", json={"limit": "not-a-number"})
    assert resp.status_code == 422
    assert "errors" in resp.json()



def test_create_and_delete_source(client):
    src = {
        "id": "new_test_source",
        "name": "New Test Source",
        "site_url": "https://example.org",
        "license": "MIT",
    }
    create = client.post("/api/configs/sources/items", json=src)
    assert create.status_code == 201, create.text
    assert create.json()["id"] == "new_test_source"

    # дубликат id — 422
    dup = client.post("/api/configs/sources/items", json=src)
    assert dup.status_code == 422

    listed = client.get("/api/configs/sources").json()
    assert any(i["id"] == "new_test_source" for i in listed["items"])

    delete = client.delete("/api/configs/sources/items/new_test_source")
    assert delete.status_code == 200
    listed2 = client.get("/api/configs/sources").json()
    assert not any(i["id"] == "new_test_source" for i in listed2["items"])


def test_replace_config(client):
    current = client.get("/api/configs/pages").json()
    # в рабочем pages.yaml может быть дубликат source_id — дедуплицируем для теста
    seen: set[str] = set()
    items = []
    for it in current["items"]:
        if it["source_id"] not in seen:
            seen.add(it["source_id"])
            items.append(it)
    new_items = items + [
        {
            "source_id": "extra_page",
            "url": "https://example.org/page",
            "enabled": False,
            "render_js": False,
        }
    ]
    resp = client.put(
        "/api/configs/pages",
        json={"items": new_items},
        params={"revision": current["revision"]},
    )
    assert resp.status_code == 200, resp.text
    assert any(i["source_id"] == "extra_page" for i in resp.json()["items"])


def test_replace_config_invalid_422_does_not_write(client):
    before = client.get("/api/configs/pages").json()
    resp = client.put("/api/configs/pages", json={"items": [{"source_id": "x"}]})
    assert resp.status_code == 422
    after = client.get("/api/configs/pages").json()
    assert after["revision"] == before["revision"]


def test_patch_legal_policy(client):
    current = client.get("/api/configs/legal_policy").json()
    resp = client.patch(
        "/api/configs/legal_policy",
        json={"attribution": {"max_excerpt_chars": 500}},
        params={"revision": current["revision"]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["attribution"]["max_excerpt_chars"] == 500



def test_path_traversal_rejected(client):
    resp = client.post(
        "/api/configs/sources/items",
        json={
            "id": "evil",
            "name": "../etc/passwd",
            "site_url": "https://example.org",
            "license": "MIT",
        },
    )
    assert resp.status_code == 422


def test_schemas_endpoint(client):
    resp = client.get("/api/configs/schemas")
    assert resp.status_code == 200
    body = resp.json()
    assert "sources" in body and "apis" in body
    assert body["sources"].get("properties", {}).get("id")


def test_pipeline_run_offline_without_sources(client):
    resp = client.post("/api/pipeline/run", params={"offline": True, "live_log": True})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "run_id" in body
    assert "stages" in body


def test_pipeline_run_with_collect_types(client):
    resp = client.post(
        "/api/pipeline/run",
        params={"offline": True, "collect_types": "pages", "strict_audit": False},
    )
    assert resp.status_code == 200, resp.text


def test_pipeline_run_restrict_source_ids(client):
    resp = client.post(
        "/api/pipeline/run",
        params={
            "offline": True,
            "collect_types": "pages",
            "source_ids": "wikipedia_ml",
            "strict_audit": False,
        },
    )
    assert resp.status_code == 200, resp.text
