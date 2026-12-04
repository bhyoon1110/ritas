from __future__ import annotations

import base64
import re
from unittest.mock import Mock, patch

from ahn.report_branding import ASSET_DIR, LOGO_NAME

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.preview_web import build_workspace_index, create_preview_app


def test_workspace_index_exposes_authenticated_account_actions() -> None:
    page = build_workspace_index()
    assert 'id="workspace-account-actions" aria-label="회원 메뉴" hidden' in page
    assert '<a href="/account" data-rist-nav="account">회원정보 관리</a>' in page
    assert '<nav class="workspace-projects" aria-label="실험 메뉴">' in page
    assert 'id="workspace-logout">로그아웃</button>' in page
    assert 'id="workspace-admin-link" href="/operations" hidden' in page
    assert '<title>RIST 분석 포털</title>' in page
    assert 'fetch(\'/api/v1/workspace/dashboard\'' in page
    assert 'fetch(\'/api/v1/auth/logout\'' in page
    assert "if(!response.ok)throw new Error('logout failed')" in page


def test_workspace_embeds_original_rist_logo_without_external_fetch() -> None:
    page = build_workspace_index()
    match = re.search(r'<img class="brand-logo" src="data:image/png;base64,([^\"]+)" width="106" height="34" alt="RIST">', page)
    assert match and "__RIST_LOGO__" not in page
    assert base64.b64decode(match[1]) == (ASSET_DIR / LOGO_NAME).read_bytes()


def test_combined_preview_app_serves_all_preview_pages() -> None:
    with TestClient(create_preview_app()) as client:
        home = client.get("/")
        ftir = client.get("/ftir")
        raman = client.get("/raman")
        xrd = client.get("/xrd")
        tem = client.get("/tem")
        health = client.get("/health")

    assert home.status_code == 200
    assert 'href="/ftir"' in home.text
    assert 'href="/raman"' in home.text
    assert 'href="/xrd"' in home.text
    assert 'href="/tem"' in home.text
    assert 'href="/operations"' in home.text
    assert ftir.status_code == 200
    assert raman.status_code == 200
    assert xrd.status_code == 200
    assert tem.status_code == 200
    assert health.json() == {"status": "ok", "mode": "preview"}


def test_edge_app_root_serves_workspace_index(tmp_path) -> None:
    settings = Settings(
        storage_root=tmp_path / "jobs",
        error_archive_root=tmp_path / "errors",
    )

    database = Mock()
    with patch("app.main.Database.from_settings", return_value=database):
        with TestClient(create_app(settings)) as client:
            home = client.get("/")
            operations = client.get("/operations")
            errors = client.get("/errors")

    assert home.status_code == 200
    assert 'href="/ftir"' in home.text
    assert 'href="/raman"' in home.text
    assert 'href="/xrd"' in home.text
    assert 'href="/tem"' in home.text
    assert operations.status_code == 200
    assert "사용 기록" in operations.text
    assert "오류 기록" in operations.text
    assert errors.status_code == 200
    assert '<a href="/" data-rist-nav="dashboard">대시보드</a>' in errors.text
