"""Кнопка «вернуться в текущий проект» в шапке (ТЗ §24)."""

import re
from datetime import date

import pytest

from app.auth import service as auth_service
from app.projects import service as proj_service
from app.projects.schemas import ProjectInput


@pytest.fixture
def auth_client(client, db_session):
    auth_service.create_user(db_session, "admin", "pass123")
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    client.post(
        "/login",
        data={"username": "admin", "password": "pass123", "csrf_token": token},
        follow_redirects=False,
    )
    return client


def _button(html: str) -> str | None:
    match = re.search(r'<a class="btn[^"]*"\s+href="/projects/\d+"[^>]*>.*?</a>', html, re.S)
    return match.group(0) if match else None


def test_no_button_before_opening_a_project(auth_client):
    assert _button(auth_client.get("/inventory").text) is None


def test_button_uses_svg_icon_not_unicode_symbol(auth_client, db_session):
    project = proj_service.create_project(
        db_session,
        ProjectInput(name="Концерт", start_date=date(2026, 7, 3), end_date=date(2026, 7, 6)),
    )
    auth_client.get(f"/projects/{project.id}")  # запоминает текущий проект в сессии

    button = _button(auth_client.get("/inventory").text)
    assert button is not None
    assert f'href="/projects/{project.id}"' in button
    # Номер виден на телефоне (меню свёрнуто) и с 1200px; между ними — только в подсказке.
    assert f'<span class="d-md-none d-xl-inline">{project.number}</span>' in button
    assert f'title="Вернуться в проект {project.number}"' in button
    assert "text-nowrap" in button
    assert "<svg" in button and 'aria-hidden="true"' in button
    # Ни эмодзи, ни редких символов вроде U+2B8C: в шрифтах macOS их может не быть.
    text = re.sub(r"<[^>]+>", "", button)
    assert all(ord(ch) < 0x2000 for ch in text), text
