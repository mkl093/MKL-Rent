"""Веб-маршруты склада (ТЗ §6–§9, §21, §25)."""

import re

import pytest

from app.auth import service as auth_service


@pytest.fixture
def auth_client(client, db_session):
    """Залогиненный клиент."""
    auth_service.create_user(db_session, "admin", "pass123")
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    client.post(
        "/login",
        data={"username": "admin", "password": "pass123", "csrf_token": token},
        follow_redirects=False,
    )
    return client


def _csrf(client, url="/inventory/categories") -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(url).text).group(1)


def test_inventory_requires_login(client):
    resp = client.get("/inventory", follow_redirects=False)
    assert resp.status_code == 303


def test_inventory_list_empty(auth_client):
    resp = auth_client.get("/inventory")
    assert resp.status_code == 200
    assert "Склад" in resp.text


def test_create_category_and_model_and_item(auth_client):
    # Категория
    token = _csrf(auth_client)
    auth_client.post(
        "/inventory/categories",
        data={"name": "Звук", "csrf_token": token},
        follow_redirects=False,
    )
    # Получаем id категории со страницы (через форму создания модели)
    new_page = auth_client.get("/inventory/models/new").text
    cat_id = re.search(r'name="category_id"[^>]*>\s*<option value="(\d+)"', new_page).group(1)

    # Создаём посерийную модель
    token = _csrf(auth_client, "/inventory/models/new")
    resp = auth_client.post(
        "/inventory/models",
        data={
            "name": "Микшер X32",
            "category_id": cat_id,
            "accounting_type": "serial",
            "base_price_eur": "150,00",
            "weight_kg": "21,5",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    model_url = resp.headers["location"]
    assert "/inventory/models/" in model_url
    model_id = model_url.rsplit("/", 1)[-1]

    # Добавляем экземпляр
    token = _csrf(auth_client, model_url)
    auth_client.post(
        f"/inventory/models/{model_id}/items",
        data={"barcode": "BC-100", "csrf_token": token},
        follow_redirects=False,
    )
    detail = auth_client.get(model_url).text
    assert "BC-100" in detail

    # Глобальный поиск по штрих-коду → редирект на экземпляр
    found = auth_client.get("/inventory/scan", params={"barcode": "BC-100"}, follow_redirects=False)
    assert found.status_code == 303
    assert "/inventory/items/" in found.headers["location"]

    # Несуществующий штрих-код
    miss = auth_client.get("/inventory/scan", params={"barcode": "NOPE"})
    assert "не найден" in miss.text


def test_repair_page_lists_items_in_repair(auth_client):
    token = _csrf(auth_client)
    auth_client.post(
        "/inventory/categories",
        data={"name": "Свет", "csrf_token": token},
        follow_redirects=False,
    )
    new_page = auth_client.get("/inventory/models/new").text
    cat_id = re.search(r'name="category_id"[^>]*>\s*<option value="(\d+)"', new_page).group(1)

    token = _csrf(auth_client, "/inventory/models/new")
    resp = auth_client.post(
        "/inventory/models",
        data={
            "name": "Прожектор LED",
            "category_id": cat_id,
            "accounting_type": "serial",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    model_url = resp.headers["location"]
    model_id = model_url.rsplit("/", 1)[-1]

    token = _csrf(auth_client, model_url)
    auth_client.post(
        f"/inventory/models/{model_id}/items",
        data={"barcode": "BC-REPAIR-1", "csrf_token": token},
        follow_redirects=False,
    )
    item_id = re.search(r"/inventory/items/(\d+)", auth_client.get(model_url).text).group(1)

    token = _csrf(auth_client, f"/inventory/items/{item_id}")
    auth_client.post(
        f"/inventory/items/{item_id}/status",
        data={"new_status": "repair", "comment": "сломался", "csrf_token": token},
        follow_redirects=False,
    )

    # Карточка на главной кликабельна и ведёт на список.
    home = auth_client.get("/").text
    assert 'href="/inventory/repair"' in home

    repair_page = auth_client.get("/inventory/repair").text
    assert "BC-REPAIR-1" in repair_page
    assert "Прожектор LED" in repair_page


def test_create_quantity_model_and_adjust(auth_client):
    token = _csrf(auth_client)
    auth_client.post(
        "/inventory/categories",
        data={"name": "Кабели", "csrf_token": token},
        follow_redirects=False,
    )
    new_page = auth_client.get("/inventory/models/new").text
    cat_id = re.search(r'name="category_id"[^>]*>\s*<option value="(\d+)"', new_page).group(1)

    token = _csrf(auth_client, "/inventory/models/new")
    resp = auth_client.post(
        "/inventory/models",
        data={
            "name": "XLR 5м",
            "category_id": cat_id,
            "accounting_type": "quantity",
            "total_quantity": "20",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    model_url = resp.headers["location"]
    model_id = model_url.rsplit("/", 1)[-1]

    token = _csrf(auth_client, model_url)
    auth_client.post(
        f"/inventory/models/{model_id}/quantity",
        data={"new_quantity": "25", "comment": "приход", "csrf_token": token},
        follow_redirects=False,
    )
    detail = auth_client.get(model_url).text
    assert "25" in detail
    assert "приход" in detail


def test_warehouse_availability_by_dates(auth_client, db_session):
    """Фильтр по датам показывает доступность с учётом брони (ТЗ §15)."""
    from datetime import date
    from decimal import Decimal

    from app.inventory.enums import AccountingType
    from app.inventory.schemas import EquipmentModelCreate
    from app.inventory.services import categories as cat_service
    from app.inventory.services import equipment as eq_service
    from app.projects import service as proj_service
    from app.projects.enums import ProjectStatus
    from app.projects.models import ProjectReservation
    from app.projects.schemas import ProjectInput

    cat = cat_service.create_category(db_session, "Звук")
    model = eq_service.create_model(
        db_session,
        EquipmentModelCreate(
            category_id=cat.id,
            name="Колонка",
            accounting_type=AccountingType.QUANTITY,
            total_quantity=20,
            base_price_eur=Decimal("0"),
        ),
    )
    # Забронированный проект держит 5 шт на пересекающийся период.
    neighbor = proj_service.create_project(
        db_session,
        ProjectInput(name="Сосед", start_date=date(2026, 7, 1), end_date=date(2026, 7, 5)),
    )
    neighbor.status = ProjectStatus.BOOKED
    db_session.add(ProjectReservation(project_id=neighbor.id, model_id=model.id, quantity=5))
    db_session.commit()

    # Три колонки состояния (доступно/зарезервировано/в работе) присутствуют всегда.
    home = auth_client.get("/inventory").text
    assert "Доступно</th>" in home
    assert "В работе</th>" in home

    # На пересекающийся период доступно 20 − 5 = 15.
    page = auth_client.get(
        "/inventory", params={"avail_start": "2026-07-03", "avail_end": "2026-07-04"}
    ).text
    assert ">15<" in page
    # В раскрывающемся перечне занятости — имя занимающего проекта.
    assert "Сосед" in page

    # На непересекающийся период — все 20 доступны.
    page2 = auth_client.get(
        "/inventory", params={"avail_start": "2026-08-01", "avail_end": "2026-08-05"}
    ).text
    assert ">20<" in page2


def test_planboard_renders_and_cell_shows_project(auth_client, db_session):
    """Календарь склада отображается, клик по ячейке даёт список проектов (§15.2)."""
    from datetime import date
    from decimal import Decimal

    from app.inventory.enums import AccountingType
    from app.inventory.schemas import EquipmentModelCreate
    from app.inventory.services import categories as cat_service
    from app.inventory.services import equipment as eq_service
    from app.projects import service as proj_service
    from app.projects.enums import ProjectStatus
    from app.projects.models import ProjectReservation
    from app.projects.schemas import ProjectInput

    cat = cat_service.create_category(db_session, "Звук")
    model = eq_service.create_model(
        db_session,
        EquipmentModelCreate(
            category_id=cat.id,
            name="Колонка",
            accounting_type=AccountingType.QUANTITY,
            total_quantity=8,
            base_price_eur=Decimal("0"),
        ),
    )
    proj = proj_service.create_project(
        db_session,
        ProjectInput(name="Концерт", start_date=date(2026, 7, 3), end_date=date(2026, 7, 6)),
    )
    proj.status = ProjectStatus.BOOKED
    db_session.add(ProjectReservation(project_id=proj.id, model_id=model.id, quantity=3))
    db_session.commit()

    page = auth_client.get("/inventory/planboard", params={"start": "2026-07-01", "span": 14})
    assert page.status_code == 200
    assert "Календарь склада" in page.text
    assert "Колонка" in page.text

    # Фрагмент занятости за день брони содержит проект.
    cell = auth_client.get(
        "/inventory/planboard/cell", params={"model_id": model.id, "d": "2026-07-04"}
    )
    assert cell.status_code == 200
    assert "Концерт" in cell.text


def test_filter_empty_params_ok(auth_client):
    """Пустые значения фильтра (выбор «Все») не вызывают 422 (regression)."""
    resp = auth_client.get(
        "/inventory",
        params={"q": "", "category_id": "", "subcategory_id": "", "accounting_type": ""},
    )
    assert resp.status_code == 200


def test_filter_by_subcategory(auth_client, db_session):
    """Фильтр «Подкатегория» показывает только модели выбранной подкатегории."""
    from decimal import Decimal

    from app.inventory.enums import AccountingType
    from app.inventory.schemas import EquipmentModelCreate
    from app.inventory.services import categories as cat_service
    from app.inventory.services import equipment as eq_service

    cat = cat_service.create_category(db_session, "Свет")
    wash = cat_service.create_subcategory(db_session, cat, "Заливной")
    beam = cat_service.create_subcategory(db_session, cat, "Лучевой")
    for name, sub in (("LED PAR", wash), ("Beam 230", beam)):
        eq_service.create_model(
            db_session,
            EquipmentModelCreate(
                category_id=cat.id,
                subcategory_id=sub.id,
                name=name,
                accounting_type=AccountingType.QUANTITY,
                total_quantity=2,
                base_price_eur=Decimal("0"),
            ),
        )

    # Список подкатегорий присутствует в форме фильтра.
    page = auth_client.get("/inventory").text
    assert 'name="subcategory_id"' in page
    assert "Свет / Заливной" in page

    # Фильтр по подкатегории «Заливной» оставляет только LED PAR.
    filtered = auth_client.get("/inventory", params={"subcategory_id": wash.id}).text
    assert "LED PAR" in filtered
    assert "Beam 230" not in filtered


def test_unit_view_and_tree(auth_client, db_session):
    """Карточка единиц для количественной модели и режим дерева (пункты 1, 3)."""
    from decimal import Decimal

    from app.inventory.enums import AccountingType
    from app.inventory.schemas import EquipmentModelCreate
    from app.inventory.services import categories as cat_service
    from app.inventory.services import equipment as eq_service

    cat = cat_service.create_category(db_session, "Кабели")
    sub = cat_service.create_subcategory(db_session, cat, "XLR")
    model = eq_service.create_model(
        db_session,
        EquipmentModelCreate(
            category_id=cat.id,
            subcategory_id=sub.id,
            name="XLR 5м",
            accounting_type=AccountingType.QUANTITY,
            total_quantity=4,
            base_price_eur=Decimal("0"),
        ),
    )
    # Карточка количественной модели показывает единицы
    page = auth_client.get(f"/inventory/models/{model.id}").text
    assert "Единицы (4)" in page
    assert "Активных единиц" in page

    # Добавляем единицу без штрих-кода
    token = _csrf(auth_client, f"/inventory/models/{model.id}")
    auth_client.post(
        f"/inventory/models/{model.id}/items",
        data={"barcode": "", "inventory_number": "INV-9", "csrf_token": token},
        follow_redirects=False,
    )
    assert "Единицы (5)" in auth_client.get(f"/inventory/models/{model.id}").text

    # Дерево склада
    tree = auth_client.get("/inventory", params={"view": "tree"})
    assert tree.status_code == 200
    assert "XLR 5м" in tree.text


def test_edit_item_without_barcode_ok(auth_client, db_session):
    """Редактирование единицы количественного оборудования без штрих-кода
    не должно требовать его заполнения (regression, ТЗ §38)."""
    from decimal import Decimal

    from app.inventory.enums import AccountingType
    from app.inventory.schemas import EquipmentModelCreate
    from app.inventory.services import categories as cat_service
    from app.inventory.services import equipment as eq_service

    cat = cat_service.create_category(db_session, "Кабели")
    model = eq_service.create_model(
        db_session,
        EquipmentModelCreate(
            category_id=cat.id,
            name="XLR 5м",
            accounting_type=AccountingType.QUANTITY,
            total_quantity=1,
            base_price_eur=Decimal("0"),
        ),
    )
    detail = auth_client.get(f"/inventory/models/{model.id}").text
    item_id = re.search(r"/inventory/items/(\d+)", detail).group(1)

    token = _csrf(auth_client, f"/inventory/items/{item_id}")
    resp = auth_client.post(
        f"/inventory/items/{item_id}",
        data={"barcode": "", "inventory_number": "INV-1", "comment": "", "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    updated = auth_client.get(f"/inventory/items/{item_id}").text
    assert "INV-1" in updated


_bulk_test_seq = [0]


def _make_serial_model_with_items(auth_client, db_session, count=3):
    """Создать посерийную модель с count единицами, вернуть (model_id, [item_id, ...])."""
    from decimal import Decimal

    from app.inventory.enums import AccountingType
    from app.inventory.schemas import EquipmentModelCreate
    from app.inventory.services import categories as cat_service
    from app.inventory.services import equipment as eq_service
    from app.inventory.services import items as item_service

    _bulk_test_seq[0] += 1
    n = _bulk_test_seq[0]
    cat = cat_service.create_category(db_session, f"Массовые тесты {n}")
    model = eq_service.create_model(
        db_session,
        EquipmentModelCreate(
            category_id=cat.id,
            name=f"Bulk Test Model {n}",
            accounting_type=AccountingType.SERIAL,
            base_price_eur=Decimal("0"),
        ),
    )
    items = item_service.create_items_bulk(db_session, model, count, None, None)
    return model.id, [it.id for it in items]


def test_bulk_change_status(auth_client, db_session):
    from app.audit.models import AuditLog
    from app.inventory.enums import ItemStatus
    from app.inventory.services import items as item_service

    model_id, item_ids = _make_serial_model_with_items(auth_client, db_session, 2)
    token = _csrf(auth_client, f"/inventory/models/{model_id}")
    resp = auth_client.post(
        f"/inventory/models/{model_id}/items/bulk-status",
        data={
            "item_ids": [str(i) for i in item_ids],
            "new_status": "repair",
            "comment": "профилактика",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    for item_id in item_ids:
        item = item_service.get_item(db_session, item_id)
        assert item.status == ItemStatus.REPAIR
        assert item.status_history[0].comment == "профилактика"

    entries = (
        db_session.query(AuditLog).filter(AuditLog.event_type == "inventory_item_status").all()
    )
    assert len(entries) == 1


def test_bulk_retire(auth_client, db_session):
    from app.inventory.enums import ItemStatus
    from app.inventory.services import items as item_service

    model_id, item_ids = _make_serial_model_with_items(auth_client, db_session, 2)
    token = _csrf(auth_client, f"/inventory/models/{model_id}")
    auth_client.post(
        f"/inventory/models/{model_id}/items/bulk-retire",
        data={"item_ids": [str(i) for i in item_ids], "csrf_token": token},
        follow_redirects=False,
    )
    for item_id in item_ids:
        assert item_service.get_item(db_session, item_id).status == ItemStatus.RETIRED


def test_bulk_status_usable_despite_defect(auth_client, db_session):
    from app.inventory.enums import ItemStatus
    from app.inventory.services import items as item_service

    model_id, item_ids = _make_serial_model_with_items(auth_client, db_session, 2)
    # Первую единицу переводим в «дефект» заранее — статус для неё не изменится,
    # но флаг usable_despite_defect всё равно должен примениться.
    first = item_service.get_item(db_session, item_ids[0])
    item_service.change_status(db_session, first, ItemStatus.DEFECT, None)

    token = _csrf(auth_client, f"/inventory/models/{model_id}")
    auth_client.post(
        f"/inventory/models/{model_id}/items/bulk-status",
        data={
            "item_ids": [str(i) for i in item_ids],
            "new_status": "defect",
            "usable_despite_defect": "1",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    db_session.expire_all()
    for item_id in item_ids:
        item = item_service.get_item(db_session, item_id)
        assert item.status == ItemStatus.DEFECT
        assert item.usable_despite_defect is True


def test_bulk_status_usable_despite_defect_already_defect(auth_client, db_session):
    """Обе единицы уже в статусе «Есть дефект» — отметка флага должна засчитаться
    как изменение (regression: раньше выдавало «Статус изменён у 0 из N»)."""
    from app.inventory.enums import ItemStatus
    from app.inventory.services import items as item_service

    model_id, item_ids = _make_serial_model_with_items(auth_client, db_session, 2)
    for item_id in item_ids:
        item = item_service.get_item(db_session, item_id)
        item_service.change_status(db_session, item, ItemStatus.DEFECT, None)

    token = _csrf(auth_client, f"/inventory/models/{model_id}")
    resp = auth_client.post(
        f"/inventory/models/{model_id}/items/bulk-status",
        data={
            "item_ids": [str(i) for i in item_ids],
            "new_status": "defect",
            "usable_despite_defect": "1",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    flash_page = auth_client.get(resp.headers["location"]).text
    assert "Статус изменён у 2 из 2." in flash_page

    db_session.expire_all()
    for item_id in item_ids:
        item = item_service.get_item(db_session, item_id)
        assert item.usable_despite_defect is True


def test_bulk_delete_skips_kit_items(auth_client, db_session):
    from app.audit.models import AuditLog
    from app.inventory.schemas import KitInput
    from app.inventory.services import items as item_service
    from app.inventory.services import kits as kit_service

    model_id, item_ids = _make_serial_model_with_items(auth_client, db_session, 3)
    kit = kit_service.create_kit(db_session, KitInput(name="Тестовый комплект"))
    kit_service.add_items(db_session, kit, [item_ids[0]])

    token = _csrf(auth_client, f"/inventory/models/{model_id}")
    resp = auth_client.post(
        f"/inventory/models/{model_id}/items/bulk-delete",
        data={"item_ids": [str(i) for i in item_ids], "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    flash_page = auth_client.get(resp.headers["location"]).text
    assert "Удалено: 2" in flash_page
    assert "Пропущено: 1" in flash_page

    assert item_service.get_item(db_session, item_ids[0]) is not None
    assert item_service.get_item(db_session, item_ids[1]) is None
    assert item_service.get_item(db_session, item_ids[2]) is None

    entries = (
        db_session.query(AuditLog).filter(AuditLog.event_type == "inventory_item_delete").all()
    )
    assert len(entries) == 1


def test_bulk_actions_empty_selection_noop(auth_client, db_session):
    model_id, _ = _make_serial_model_with_items(auth_client, db_session, 1)
    token = _csrf(auth_client, f"/inventory/models/{model_id}")
    resp = auth_client.post(
        f"/inventory/models/{model_id}/items/bulk-delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_bulk_actions_ignore_foreign_model_items(auth_client, db_session):
    from app.inventory.enums import ItemStatus
    from app.inventory.services import items as item_service

    model_id, item_ids = _make_serial_model_with_items(auth_client, db_session, 1)
    other_model_id, other_item_ids = _make_serial_model_with_items(auth_client, db_session, 1)

    token = _csrf(auth_client, f"/inventory/models/{model_id}")
    auth_client.post(
        f"/inventory/models/{model_id}/items/bulk-retire",
        data={"item_ids": [str(other_item_ids[0])], "csrf_token": token},
        follow_redirects=False,
    )
    assert item_service.get_item(db_session, other_item_ids[0]).status == ItemStatus.ACTIVE


# --- Упаковка в карточке модели ------------------------------------------------


def _card_text(auth_client, db_session, *, weight_kg="0", packing=None) -> str:
    """Текст карточки модели без разметки и лишних пробелов."""
    from decimal import Decimal

    from app.inventory.enums import AccountingType
    from app.inventory.schemas import EquipmentModelCreate, PackingRuleInput
    from app.inventory.services import categories as cat_service
    from app.inventory.services import equipment as eq_service

    cat = cat_service.create_category(db_session, "Экраны")
    model = eq_service.create_model(
        db_session,
        EquipmentModelCreate(
            category_id=cat.id,
            name="LAMP 3.91",
            accounting_type=AccountingType.QUANTITY,
            total_quantity=72,
            weight_kg=Decimal(weight_kg),
            packing=PackingRuleInput(**packing) if packing else None,
        ),
    )
    resp = auth_client.get(f"/inventory/models/{model.id}")
    assert resp.status_code == 200
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", resp.text))


def test_model_card_shows_case_weight_and_size(auth_client, db_session):
    text = _card_text(
        auth_client,
        db_session,
        weight_kg="13.75",
        packing={
            "packing_type": "case",
            "capacity": 6,
            "empty_weight_kg": "64.35",
            "length_mm": 1200,
            "width_mm": 800,
            "height_mm": 650,
        },
    )
    assert "Кейс для LAMP 3.91 · вместимость 6 шт." in text
    assert "Вес кейса (пустого) 64.350 кг" in text
    # 64.35 + 6 × 13.75
    assert "Вес кейса с содержимым 146.850 кг · 64.350 + 6 × 13.750" in text
    assert "Размеры кейса (Д×Ш×В) 1200×800×650 мм" in text


def test_model_card_rack_without_size(auth_client, db_session):
    text = _card_text(
        auth_client,
        db_session,
        weight_kg="10",
        packing={"packing_type": "rack", "capacity": 2, "empty_weight_kg": "30"},
    )
    assert "Вес рэка (пустого) 30.000 кг" in text
    assert "Вес рэка с содержимым 50.000 кг" in text
    assert "Размеры рэка (Д×Ш×В) не указаны" in text


@pytest.mark.parametrize(
    ("unit", "empty", "reason"),
    [
        ("0", "30", "не указан вес единицы"),
        ("10", "0", "не указан вес кейса"),
        ("0", "0", "не указаны вес единицы и вес кейса"),
    ],
)
def test_model_card_full_weight_needs_both_weights(auth_client, db_session, unit, empty, reason):
    """Без одного из весов сумма занижена — вместо неё причина."""
    text = _card_text(
        auth_client,
        db_session,
        weight_kg=unit,
        packing={"packing_type": "case", "capacity": 2, "empty_weight_kg": empty},
    )
    assert f"Вес кейса с содержимым не рассчитан: {reason} Размеры" in text


def test_model_card_partial_case_size(auth_client, db_session):
    """Незаполненный размер — прочерк, а не ноль."""
    text = _card_text(
        auth_client,
        db_session,
        packing={"packing_type": "case", "capacity": 2, "length_mm": 1200, "height_mm": 650},
    )
    assert "Размеры кейса (Д×Ш×В) 1200×—×650 мм" in text


def test_model_card_without_packing(auth_client, db_session):
    text = _card_text(auth_client, db_session, weight_kg="10")
    assert "с содержимым" not in text and "(Д×Ш×В)" not in text
