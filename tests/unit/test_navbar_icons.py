"""SVG-пиктограммы верхнего меню (templates/_icons.html)."""

import re

import pytest

from app.auth import service as auth_service

MENU = {
    "/": "Главная",
    "/projects": "Проекты",
    "/inventory": "Склад",
    "/staff": "Персонал",
    "/transport": "Транспорт",
    "/calendar": "Календарь",
    "/guest-access": "Гостевой доступ",
    "/settings": "Настройки",
}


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


def _nav(html: str) -> str:
    return re.search(r"<nav .*?</nav>", html, re.S).group(0)


def test_every_menu_item_has_svg_icon(auth_client):
    nav = _nav(auth_client.get("/inventory").text)
    links = re.findall(r'<a class="nav-link[^"]*" href="([^"]+)">(.*?)</a>', nav, re.S)
    assert [href for href, _ in links] == list(MENU)
    for href, body in links:
        # Пиктограмма видна на телефоне и от 1400px; между ними — только текст (иначе
        # меню не помещается в ширину ноутбука).
        assert re.match(r'<svg class="mkl-icon flex-shrink-0 d-md-none d-xxl-inline"', body), href
        assert 'aria-hidden="true"' in body
        assert body.endswith(f"<span>{MENU[href]}</span>")


def test_active_item_marked(auth_client):
    nav = _nav(auth_client.get("/inventory").text)
    active = re.findall(r'<a class="nav-link[^"]*\bactive\b[^"]*" href="([^"]+)"', nav)
    assert active == ["/inventory"]
    home = _nav(auth_client.get("/").text)
    assert re.findall(r'<a class="nav-link[^"]*\bactive\b[^"]*" href="([^"]+)"', home) == ["/"]


def test_navbar_has_no_emoji_or_rare_symbols(auth_client):
    nav = _nav(auth_client.get("/inventory").text)
    assert nav.count("<svg") == len(MENU) + 1  # пункты меню + «Скан»
    # Только текст ссылок/кнопок: символы вне базовых блоков (эмодзи, U+2B8C и т.п.)
    # в шрифтах macOS может не быть — пиктограммы рисуются SVG.
    text = re.sub(r"<[^>]+>", "", nav)
    assert all(ord(ch) < 0x2000 for ch in text), [ch for ch in text if ord(ch) >= 0x2000]
