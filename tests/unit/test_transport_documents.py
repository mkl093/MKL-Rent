"""Packing-лист по машинам: полный формат, отдельные файлы машин, ZIP."""

import io
import re
import zipfile
from datetime import date
from decimal import Decimal

import pytest

from app.audit.models import AuditLog
from app.auth import service as auth_service
from app.documents import builder
from app.documents.enums import DocumentType
from app.documents.models import GeneratedDocument
from app.estimates import service as est_service
from app.estimates import versions
from app.inventory.enums import AccountingType, PackingType
from app.inventory.schemas import EquipmentItemInput, EquipmentModelCreate, PackingRuleInput
from app.inventory.services import categories as cat_service
from app.inventory.services import equipment as eq_service
from app.inventory.services import items as item_service
from app.packing import service as packing_service
from app.projects.schemas import ProjectInput
from app.projects.service import create_project
from app.transport import documents as transport_documents
from app.transport import service as transport_service

FULL = DocumentType.TRANSPORT_FULL


class _FakeSettings:
    def __init__(self, path):
        self.storage_path = str(path)
        self.pdf_engine = "xhtml2pdf"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    """PDF — заглушка; файлы и storage_path — во временном каталоге."""

    def storage_dir(pid):
        path = tmp_path / "documents" / f"project_{pid}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(builder, "_html_to_pdf", lambda html: b"%PDF-1.4 test")
    monkeypatch.setattr(builder, "_storage_dir", storage_dir)
    monkeypatch.setattr("app.documents.builder.get_settings", lambda: _FakeSettings(tmp_path))
    monkeypatch.setattr("app.documents.router.get_settings", lambda: _FakeSettings(tmp_path))
    return tmp_path


def _model(db, cat, name, accounting, barcodes, **extra):
    model = eq_service.create_model(
        db,
        EquipmentModelCreate(
            category_id=cat.id,
            name=name,
            accounting_type=accounting,
            total_quantity=len(barcodes) if accounting == AccountingType.QUANTITY else 0,
            **extra,
        ),
    )
    for bc in barcodes:
        item_service.create_item(db, model, EquipmentItemInput(barcode=bc), user_id=None)
    return model


@pytest.fixture
def env(db_session):
    """Колонка (количественная, со штрих-кодами, кейс на 4 шт., 10 кг + кейс 5 кг) — 8 шт.:
    5 в «Газель», 3 в «Бус» (35 кг при грузоподъёмности 30 — перегруз 5 кг).
    Микшер (серийный) — 2 шт., оба в «Газель»."""
    db = db_session
    cat = cat_service.create_category(db, "Звук")
    speaker = _model(
        db,
        cat,
        "Колонка",
        AccountingType.QUANTITY,
        [f"S{i}" for i in range(1, 9)],
        weight_kg=Decimal("10"),
        packing=PackingRuleInput(
            packing_type=PackingType.CASE, capacity=4, empty_weight_kg=Decimal("5")
        ),
    )
    mixer = _model(db, cat, "Микшер", AccountingType.SERIAL, ["M1", "M2"])
    project = create_project(
        db, ProjectInput(name="Тур", start_date=date(2026, 7, 1), end_date=date(2026, 7, 5))
    )
    estimate = est_service.get_or_create_estimate(db, project)
    est_service.add_model(db, estimate, project, speaker, 8)
    est_service.add_model(db, estimate, project, mixer, 2)
    packing = packing_service.create_from_estimate(db, project)
    packing_service.scan(db, packing, "M1")
    packing_service.scan(db, packing, "M2")
    db.expire_all()
    spk = next(ln for ln in packing.lines if ln.model_id == speaker.id)
    mix = next(ln for ln in packing.lines if ln.model_id == mixer.id)
    assert (spk.fact_quantity, mix.fact_quantity) == (8, 2)

    van = transport_service.add_vehicle_to_project(
        db,
        project,
        transport_service.create_vehicle(
            db, name="Газель", plate_number="А1", max_weight_kg=Decimal("1000"), comment=None
        ),
    )
    bus = transport_service.add_vehicle_to_project(
        db,
        project,
        transport_service.create_vehicle(
            db, name="Бус", plate_number=None, max_weight_kg=Decimal("30"), comment=None
        ),
    )
    transport_service.assign(db, project, van, spk, 5)
    transport_service.assign(db, project, bus, spk, 3)
    transport_service.assign(db, project, van, mix, 2)
    return db, project, van, bus, spk, mix


def _sheet(db, project, pv):
    board = transport_service.board(db, project)
    vb = next(v for v in board.vehicles if v.project_vehicle.id == pv.id)
    return transport_documents.sheet(db, board, vb)


def _by_name(sheet, name):
    return next(ln for ln in sheet.lines if ln.name == name)


# --- Доля строки в машине ---------------------------------------------------


def test_vehicle_line_share_and_packaging(env):
    db, project, van, bus, spk, mix = env
    van_sheet, bus_sheet = _sheet(db, project, van), _sheet(db, project, bus)

    van_spk = _by_name(van_sheet, "Колонка")
    assert (van_spk.fact_quantity, van_spk.packed_quantity) == (5, 5)
    # Кейс разделён: 5 шт. → 2 кейса в «Газели», 3 шт. → 1 кейс в «Бусе».
    assert van_spk.calc.packages == 2
    assert van_spk.calc.total_weight == Decimal("60.0")  # 5 × 10 + 2 × 5
    assert _by_name(bus_sheet, "Колонка").calc.total_weight == Decimal("35.0")
    assert van_spk.split_of == 8

    van_mix = _by_name(van_sheet, "Микшер")
    assert van_mix.split_of is None  # строка целиком в одной машине
    assert {si.barcode for si in van_mix.shown_serial_items} == {"M1", "M2"}

    assert van_sheet.totals.total_weight == Decimal("60.0")
    assert sum(b.total_weight for b in van_sheet.breakdown) == van_sheet.totals.total_weight
    assert [ln.name for ln in bus_sheet.lines] == ["Колонка"]


# --- Рендер ----------------------------------------------------------------


def test_full_render_single_vehicle(env):
    db, project, van, bus, spk, mix = env
    html, fp = builder.render_html(db, project, FULL, "ru", vehicle=van)
    assert "Газель" in html and "Бус" not in html
    assert html.count('class="sheet') == 1
    assert "в машине 5 из 8; коды — всей позиции" in html
    assert "M1" in html and "M2" in html
    assert "Не распределено" not in html
    # Формат общего листа: габариты, разбивка по категориям, итоги.
    assert "Итого" in html and "Габариты" in html
    assert fp

    html_en, _ = builder.render_html(db, project, FULL, "en", vehicle=bus)
    assert "3 of 8 in this vehicle" in html_en


def test_full_render_all_vehicles_and_unassigned(env):
    db, project, van, bus, spk, mix = env
    html, _ = builder.render_html(db, project, FULL, "ru")
    assert html.count('class="sheet') == 2
    assert html.count('class="sheet page-break"') == 1
    assert "Не распределено" not in html

    assignment = transport_service.get_assignment_for(db, bus, spk)
    transport_service.unassign(db, assignment, 1)
    html, _ = builder.render_html(db, project, FULL, "ru")
    assert html.count('class="sheet') == 3  # + лист нераспределённого
    assert "Не распределено" in html


def test_full_real_pdf_xhtml2pdf(env):
    """Реальная сборка PDF (xhtml2pdf): лист каждой машины с новой страницы."""
    from pypdf import PdfReader

    db, project, van, bus, spk, mix = env
    html, _ = builder.render_html(db, project, FULL, "ru", fontface=False)
    reader = PdfReader(io.BytesIO(builder._render_xhtml2pdf(html)))
    texts = [page.extract_text() for page in reader.pages]
    assert len(texts) == 2
    assert "Газель" in texts[0] and "Бус" in texts[1]


def test_overload_label(env):
    """Перегруз подписан как перегруз (а не «общий вес») в обоих форматах."""
    db, project, van, bus, spk, mix = env
    for doc_type in (FULL, DocumentType.TRANSPORT):
        html, _ = builder.render_html(db, project, doc_type, "ru", vehicle=bus)
        assert "перегруз 5,0 кг" in html
        html_de, _ = builder.render_html(db, project, doc_type, "de", vehicle=bus)
        assert "Überladung" in html_de
        html_van, _ = builder.render_html(db, project, doc_type, "ru", vehicle=van)
        assert "перегруз" not in html_van


def test_all_vehicles_file_skips_empty_vehicles(env):
    db, project, van, bus, spk, mix = env
    transport_service.add_vehicle_to_project(
        db,
        project,
        transport_service.create_vehicle(
            db, name="Пустая", plate_number=None, max_weight_kg=Decimal("500"), comment=None
        ),
    )
    for doc_type in (FULL, DocumentType.TRANSPORT):
        html, _ = builder.render_html(db, project, doc_type, "ru")
        assert html.count('class="sheet') == 2
        assert "Пустая" not in html


def test_statuses_build_board_once(env, monkeypatch):
    """Статусы по машинам строят доску распределения один раз, а не на каждый рендер."""
    db, project, van, bus, spk, mix = env
    calls = []
    original = transport_service.board
    monkeypatch.setattr(
        transport_service, "board", lambda *a, **kw: calls.append(1) or original(*a, **kw)
    )
    builder.vehicle_status(db, project)
    assert len(calls) == 1
    calls.clear()
    builder.status(db, project)
    assert len(calls) == 1


def test_brief_render_single_vehicle(env):
    db, project, van, bus, spk, mix = env
    transport_service.unassign(db, transport_service.get_assignment_for(db, bus, spk), 1)
    html, _ = builder.render_html(db, project, DocumentType.TRANSPORT, "ru", vehicle=bus)
    assert "Бус" in html and "Газель" not in html
    assert html.count('class="sheet') == 1  # без листа нераспределённого


def test_empty_vehicle_unavailable(env):
    db, project, van, bus, spk, mix = env
    transport_service.unassign(db, transport_service.get_assignment_for(db, bus, spk))
    with pytest.raises(builder.PdfUnavailable):
        builder.render_html(db, project, FULL, "ru", vehicle=bus)
    docs = {vd.vehicle.id: vd for vd in builder.vehicle_status(db, project)}
    assert docs[van.id].available and not docs[bus.id].available


def test_multi_section_full_render_shows_stands(db_session):
    db = db_session
    cat = cat_service.create_category(db, "Свет")
    lamp = _model(db, cat, "Прожектор", AccountingType.QUANTITY, ["L1", "L2", "L3", "L4"])
    project = create_project(
        db, ProjectInput(name="Выставка", start_date=date(2026, 9, 1), end_date=date(2026, 9, 5))
    )
    a = versions.create_section(db, project, "Зал A")
    b = versions.create_section(db, project, "Зал B")
    est_service.add_model(db, a.active_version, project, lamp, 2)
    est_service.add_model(db, b.active_version, project, lamp, 2)
    pa = packing_service.create_from_estimate(db, project, a)
    pb = packing_service.create_from_estimate(db, project, b)
    van = transport_service.add_vehicle_to_project(
        db,
        project,
        transport_service.create_vehicle(
            db, name="Газель", plate_number=None, max_weight_kg=Decimal("1000"), comment=None
        ),
    )
    transport_service.assign(db, project, van, pa.lines[0], 2)
    transport_service.assign(db, project, van, pb.lines[0], 2)

    sheet = _sheet(db, project, van)
    assert [ln.stands_lines() for ln in sheet.lines] == [["Зал A"], ["Зал B"]]
    html, _ = builder.render_html(db, project, FULL, "ru", vehicle=van)
    assert "Зал A" in html and "Зал B" in html
    assert "<th>Площадки</th>" in html


# --- Хранение, устаревание, удаление -------------------------------------------


def test_generate_per_vehicle_scope_and_staleness(env, storage):
    db, project, van, bus, spk, mix = env
    doc_van = builder.generate(db, project, FULL, "ru", vehicle=van)
    doc_bus = builder.generate(db, project, FULL, "ru", vehicle=bus)
    doc_all = builder.generate(db, project, FULL, "ru")
    assert doc_van.scope == f"vehicle:{van.id}"
    assert doc_van.file_path.endswith(f"transport_full_v{van.id}_ru.pdf")
    assert doc_all.scope == "project"
    assert len({doc_van.file_path, doc_bus.file_path, doc_all.file_path}) == 3

    def stale():
        return {
            vd.vehicle.id: next(
                s.stale for s in vd.statuses if s.doc_type == FULL and s.language.value == "ru"
            )
            for vd in builder.vehicle_status(db, project)
        }

    assert stale() == {van.id: False, bus.id: False}
    # Микшер едет только в «Газели» — устаревает только её PDF.
    mix.comment = "хрупкое"
    db.commit()
    assert stale() == {van.id: True, bus.id: False}


def test_ensure_current_reuses_fresh_pdf(env, storage, monkeypatch):
    db, project, van, bus, spk, mix = env
    first, generated = builder.ensure_current(db, project, FULL, "ru", vehicle=van)
    assert generated
    generated_at = first.generated_at
    calls = []
    monkeypatch.setattr(builder, "_html_to_pdf", lambda html: calls.append(1) or b"%PDF")
    again, generated = builder.ensure_current(db, project, FULL, "ru", vehicle=van)
    assert again.generated_at == generated_at and not calls and not generated
    mix.comment = "хрупкое"
    db.commit()
    _, generated = builder.ensure_current(db, project, FULL, "ru", vehicle=van)
    assert calls == [1] and generated


def test_remove_vehicle_deletes_its_documents(env, storage):
    db, project, van, bus, spk, mix = env
    doc = builder.generate(db, project, FULL, "ru", vehicle=van)
    kept = builder.generate(db, project, FULL, "ru", vehicle=bus)
    path = storage / doc.file_path
    assert path.exists()

    transport_service.remove_project_vehicle(db, van)
    assert not path.exists()
    scopes = {d.scope for d in db.query(GeneratedDocument).all()}
    assert f"vehicle:{van.id}" not in scopes and kept.scope in scopes


# --- Веб ----------------------------------------------------------------------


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


def _csrf(client, url) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(url).text).group(1)


def test_documents_page_lists_vehicle_documents(auth_client, env, storage):
    db, project, van, bus, spk, mix = env
    page = auth_client.get(f"/projects/{project.id}/documents").text
    assert "Packing-листы отдельных машин" in page
    assert "Packing-лист по машинам (полный)" in page
    assert f'name="vehicle_id" value="{van.id}"' in page
    assert "/documents/vehicles-zip" in page


def test_generate_single_vehicle_and_download(auth_client, env, storage):
    db, project, van, bus, spk, mix = env
    url = f"/projects/{project.id}/documents"
    token = _csrf(auth_client, url)
    resp = auth_client.post(
        f"{url}/generate",
        data={
            "csrf_token": token,
            "doc_type": "transport_full",
            "language": "de",
            "vehicle_id": str(van.id),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = auth_client.get(f"{url}/transport_full/{van.id}/de/download")
    assert resp.status_code == 200
    assert "transport_full" in resp.headers["content-disposition"]
    assert "%D0%93%D0%B0%D0%B7%D0%B5%D0%BB%D1%8C" in resp.headers["content-disposition"]  # Газель


def test_generate_all_vehicles_and_zip(auth_client, env, storage):
    db, project, van, bus, spk, mix = env
    url = f"/projects/{project.id}/documents"
    token = _csrf(auth_client, url)
    resp = auth_client.post(
        f"{url}/generate-vehicles",
        data={"csrf_token": token, "doc_type": "transport", "language": "ru"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    scopes = {
        d.scope for d in db.query(GeneratedDocument).filter_by(doc_type="transport", language="ru")
    }
    assert scopes == {f"vehicle:{van.id}", f"vehicle:{bus.id}"}

    resp = auth_client.post(
        f"{url}/vehicles-zip",
        data={"csrf_token": token, "doc_type": "transport_full", "language": "en"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()
    assert len(names) == 2
    assert names[0].startswith("01_transport_full_") and "_en.pdf" in names[0]

    # Журнал: массовое формирование и PDF, сформированные для ZIP.
    entries = [e.description for e in db.query(AuditLog).order_by(AuditLog.id)]
    assert any("краткий" in e and "Газель (А1)" in e and "Бус" in e for e in entries)
    assert any("(выгрузка ZIP)" in e and "(полный)" in e for e in entries)

    # Повторный ZIP — PDF актуальны, заново не формируются и в журнал не пишутся.
    before = db.query(AuditLog).count()
    auth_client.post(
        f"{url}/vehicles-zip",
        data={"csrf_token": token, "doc_type": "transport_full", "language": "en"},
    )
    assert db.query(AuditLog).count() == before


def test_vehicle_pdf_from_board(auth_client, env, storage):
    db, project, van, bus, spk, mix = env
    board = auth_client.get(f"/projects/{project.id}/transport").text
    assert "/documents/vehicle-pdf" in board
    token = _csrf(auth_client, f"/projects/{project.id}/transport")
    resp = auth_client.post(
        f"/projects/{project.id}/documents/vehicle-pdf",
        data={"csrf_token": token, "vehicle_id": str(bus.id), "variant": "transport_full:ru"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.headers["content-disposition"].startswith("inline")
    assert db.query(AuditLog).filter(AuditLog.description.contains("доски транспорта")).count() == 1


def test_foreign_vehicle_rejected(auth_client, env, storage, db_session):
    db, project, van, bus, spk, mix = env
    other = create_project(
        db, ProjectInput(name="Другой", start_date=date(2026, 7, 1), end_date=date(2026, 7, 5))
    )
    url = f"/projects/{other.id}/documents"
    token = _csrf(auth_client, url)
    resp = auth_client.post(
        f"{url}/generate",
        data={
            "csrf_token": token,
            "doc_type": "transport_full",
            "language": "ru",
            "vehicle_id": str(van.id),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert db.query(GeneratedDocument).count() == 0
    resp = auth_client.get(f"{url}/transport_full/{van.id}/ru/view", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)


# --- Отпечатки уже сформированных PDF не меняются ------------------------------
# Формат данных отпечатка — как до появления полного формата и файлов машин
# (master до b992d7c): иначе все ранее сформированные PDF стали бы «устаревшими».


def _old_hash(data) -> str:
    import json

    return builder._hash(json.dumps(data, ensure_ascii=False, sort_keys=True))


def _company(db):
    from app.settings.service import get_company_settings

    company = get_company_settings(db)
    return [company.company_name, company.address, company.pdf_footer]


def test_brief_all_vehicles_fingerprint_unchanged(env):
    db, project, van, bus, spk, mix = env
    transport_service.unassign(db, transport_service.get_assignment_for(db, bus, spk), 1)
    board = transport_service.board(db, project)
    packings = packing_service.list_packings(db, project)
    expected = _old_hash(
        {
            "company": _company(db),
            "project": [project.number, project.name],
            "packing": [pl.number for pl in packings],
            "vehicles": [
                [
                    v.project_vehicle.name,
                    v.project_vehicle.plate_number,
                    str(v.project_vehicle.max_weight_kg),
                    [[a.line.name, a.assignment.quantity, []] for a in v.assignments],
                ]
                for v in board.vehicles
            ],
            "unassigned": [[u.line.name, u.remaining] for u in board.unassigned],
        }
    )
    _, fp = builder.render_html(db, project, DocumentType.TRANSPORT, "ru")
    assert fp == expected


def test_stand_packing_fingerprint_unchanged(env):
    db, project, van, bus, spk, mix = env
    (packing,) = packing_service.list_packings(db, project)
    ordered = builder._packing_ordered_lines(packing)
    expected = _old_hash(
        {
            "company": _company(db),
            "project": [
                project.number,
                project.name,
                str(project.start_date),
                str(project.end_date),
                str(project.shipped_date),
                str(project.returned_date),
            ],
            "packing": [packing.number, packing.status.value, packing.shortage_comment],
            "accessories": [
                [g.category_name, g.items] for g in packing_service.accessory_totals(db, packing)
            ],
            "lines": [
                [
                    ln.name,
                    ln.planned_quantity,
                    ln.fact_quantity,
                    ln.packed_quantity,
                    str(ln.unit_weight_kg),
                    ln.length_mm,
                    ln.width_mm,
                    ln.height_mm,
                    ln.has_packing,
                    ln.pack_length_mm,
                    ln.pack_width_mm,
                    ln.pack_height_mm,
                    ln.has_power,
                    ln.power_peak_w,
                    ln.power_nominal_w,
                    sorted((si.barcode, si.confirmed_by_scan) for si in ln.serial_items),
                    [],
                    [],
                ]
                for ln in ordered
            ],
        }
    )
    _, fp = builder.render_html(db, project, DocumentType.PACKING, "ru", packing=packing)
    assert fp == expected
