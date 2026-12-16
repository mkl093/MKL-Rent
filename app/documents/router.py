"""Маршруты PDF-документов внутри проекта (ТЗ §26)."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.audit.events import EventType
from app.audit.service import log as audit_log
from app.auth.models import User
from app.config import get_settings
from app.database import get_db
from app.dependencies import redirect, render, require_login, verify_csrf
from app.documents import builder
from app.documents.enums import DocumentType, Language
from app.estimates import versions as estimate_versions
from app.estimates.service import get_project_estimate
from app.packing import carnet, combined
from app.packing.service import backfill_quantity_barcodes, list_packings
from app.projects.service import get_project
from app.templating import flash
from app.transport import service as transport_service

router = APIRouter(prefix="/projects/{project_id}/documents", tags=["documents"])


def _project_packing(db: Session, project, packing_id: int):
    """Packing-лист площадки этого проекта по id."""
    return next((pl for pl in list_packings(db, project) if pl.id == packing_id), None)


@router.get("")
def documents_page(
    request: Request,
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    project = get_project(db, project_id)
    if project is None:
        flash(request, "Проект не найден.", "danger")
        return redirect("/projects")
    estimate_versions.ensure_default_section(db, project)
    packings = list_packings(db, project)
    packing_by_section = {pl.section_id: pl for pl in packings}
    # По каждой площадке: PDF активной версии сметы (неактивные — со страницы сметы),
    # packing-лист и лист комплектации его packing-листа, carnet.
    section_blocks = []
    for section in estimate_versions.list_sections(db, project):
        packing = packing_by_section.get(section.id)
        section_blocks.append(
            {
                "section": section,
                "estimate": builder.estimate_status(db, project, section.active_version)
                if section.active_version is not None
                else [],
                "packing": packing,
                "packing_docs": builder.packing_status(db, project, packing) if packing else [],
            }
        )
    return render(
        request,
        "documents/page.html",
        {
            "page_title": "Документы",
            "project": project,
            "section_blocks": section_blocks,
            "statuses": builder.status(db, project),
            # Packing-листы отдельных машин (краткий и полный формат).
            "vehicle_docs": builder.vehicle_status(db, project),
            # Общий packing-лист проекта — только при нескольких листах площадок.
            "combined_docs": builder.combined_status(db, project) if len(packings) > 1 else [],
        },
        db=db,
        user=user,
    )


def _carnet_response(db: Session, project, packings: list):
    """Carnet листа площадки (один лист) или общий по проекту (строки одной модели слиты)."""
    if not project.is_archived:
        for pl in packings:
            backfill_quantity_barcodes(db, pl)
    if len(packings) == 1:
        packing = packings[0]
        rows = carnet.build_rows(db, packing)
        title, name = f"Packing-лист: {packing.number}", packing.number
    else:
        rows = carnet.build_rows(db, combined.combine_lines(packings))
        title = "Packing-листы: " + ", ".join(
            f"{pl.number} ({pl.section.name})" for pl in packings
        )
        name = f"{project.number}_all"
    wb = carnet.build_workbook(project, title, rows)
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="carnet_{name}.xlsx"'},
    )


@router.get("/carnet")
def carnet_export(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    """ATA Carnet General List (Excel) по проекту: общий по всем листам площадок
    (при одном листе — carnet этого листа)."""
    project = get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404)
    packings = list_packings(db, project)
    if not packings:
        raise HTTPException(status_code=404)
    return _carnet_response(db, project, packings)


@router.get("/carnet/{packing_id}")
def carnet_export_packing(
    project_id: int,
    packing_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    """Экспорт packing-листа площадки в ATA Carnet General List (Excel)."""
    project = get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404)
    packing = _project_packing(db, project, packing_id)
    if packing is None:
        raise HTTPException(status_code=404)
    return _carnet_response(db, project, [packing])


def _safe_back(project_id: int, back: str | None) -> str:
    """Куда вернуться после генерации: только внутрь этого проекта."""
    prefix = f"/projects/{project_id}/"
    if back and back.startswith(prefix) and "//" not in back and "\\" not in back:
        return back
    return f"/projects/{project_id}/documents"


def _resolve_object(db: Session, project, dt: DocumentType, object_id: int | None):
    """(estimate, packing, vehicle) для документа: версия сметы, packing-лист площадки
    или машина проекта.

    Без явного id — смета активной версии первой площадки (старые ссылки); для
    packing-листа и листа комплектации — общий лист проекта при нескольких листах
    (packing=None) или лист единственной площадки; для packing-листа по машинам —
    все машины одним файлом (vehicle=None).
    Возвращает None, если объекта нет или он не принадлежит проекту.
    """
    if dt == DocumentType.ESTIMATE:
        estimate = (
            get_project_estimate(db, project, object_id)
            if object_id is not None
            else builder.default_estimate(db, project)
        )
        return None if estimate is None else (estimate, None, None)
    if dt in (DocumentType.PACKING, DocumentType.PICKING):
        if object_id is None:
            packings = list_packings(db, project)
            if not packings:
                return None
            return (None, packings[0] if len(packings) == 1 else None, None)
        packing = _project_packing(db, project, object_id)
        return None if packing is None else (None, packing, None)
    if dt in builder.TRANSPORT_DOCS and object_id is not None:
        vehicle = transport_service.get_project_vehicle(db, project, object_id)
        return None if vehicle is None else (None, None, vehicle)
    return (None, None, None)


def _vehicle_title(vehicle) -> str:
    return vehicle.name + (f" ({vehicle.plate_number})" if vehicle.plate_number else "")


def _transport_type(doc_type: str) -> DocumentType | None:
    """Тип packing-листа по машинам из формы (краткий / полный), иначе None."""
    try:
        dt = DocumentType(doc_type)
    except ValueError:
        return None
    return dt if dt in builder.TRANSPORT_DOCS else None


@router.post("/generate", dependencies=[Depends(verify_csrf)])
def documents_generate(
    request: Request,
    project_id: int,
    doc_type: str = Form(...),
    language: str = Form(...),
    estimate_id: str | None = Form(None),
    packing_id: str | None = Form(None),
    vehicle_id: str | None = Form(None),
    back: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    project = get_project(db, project_id)
    if project is None:
        return redirect("/projects")
    back_url = _safe_back(project_id, back)
    try:
        dt = DocumentType(doc_type)
        lang = Language(language).value
    except ValueError:
        return redirect(back_url)
    if dt == DocumentType.ESTIMATE:
        raw_id = estimate_id
    elif dt in builder.TRANSPORT_DOCS:
        raw_id = vehicle_id
    else:
        raw_id = packing_id
    object_id = int(raw_id) if raw_id and raw_id.strip().isdigit() else None
    resolved = _resolve_object(db, project, dt, object_id)
    if resolved is None:
        missing = "машина не найдена" if dt in builder.TRANSPORT_DOCS else "Packing-лист не создан"
        flash(request, f"PDF не сформирован: {missing}", "danger")
        return redirect(back_url)
    estimate, packing, vehicle = resolved
    try:
        builder.generate(
            db, project, dt, lang, estimate=estimate, packing=packing, vehicle=vehicle
        )
        what = dt.label
        if vehicle is not None:
            what = f"{dt.label} — {_vehicle_title(vehicle)}"
        elif estimate is not None:
            what = f"{dt.label} {estimate.display_number} («{estimate.section.name}»)"
        elif packing is not None:
            what = f"{dt.label} {packing.number} («{packing.section.name}»)"
        elif dt in (DocumentType.PACKING, DocumentType.PICKING):
            what = f"{dt.label} — все площадки"
        audit_log(
            db,
            user,
            EventType.DOCUMENT_GENERATE,
            f"Сформирован PDF: {what} ({lang.upper()}) для {project.number}",
            object_type="project",
            object_id=project.id,
        )
        flash(request, f"PDF сформирован: {what} ({lang.upper()}).", "success")
    except builder.PdfUnavailable as exc:
        flash(request, f"PDF не сформирован: {exc}", "danger")
    return redirect(back_url)


@router.post("/generate-vehicles", dependencies=[Depends(verify_csrf)])
def documents_generate_vehicles(
    request: Request,
    project_id: int,
    doc_type: str = Form(...),
    language: str = Form(...),
    back: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    """Сформировать packing-лист каждой машины (с назначенным оборудованием) отдельным PDF."""
    project = get_project(db, project_id)
    if project is None:
        return redirect("/projects")
    back_url = _safe_back(project_id, back)
    dt = _transport_type(doc_type)
    try:
        lang = Language(language).value
    except ValueError:
        return redirect(back_url)
    if dt is None:
        return redirect(back_url)
    board, vehicles = _loaded_vehicles(db, project)
    if not vehicles:
        flash(request, "PDF не сформирован: оборудование не распределено по машинам", "danger")
        return redirect(back_url)
    done: list = []
    try:
        for vehicle in vehicles:
            builder.generate(db, project, dt, lang, vehicle=vehicle, board=board)
            done.append(vehicle)
    except builder.PdfUnavailable as exc:
        flash(request, f"PDF не сформирован: {exc}", "danger")
        return redirect(back_url)
    finally:
        _log_vehicle_docs(db, user, project, dt, lang, done)
    flash(
        request,
        f"PDF сформированы: {dt.label}, отдельные файлы машин — {len(done)} ({lang.upper()}).",
        "success",
    )
    return redirect(back_url)


@router.post("/vehicles-zip", dependencies=[Depends(verify_csrf)])
def documents_vehicles_zip(
    request: Request,
    project_id: int,
    doc_type: str = Form(...),
    language: str = Form(...),
    back: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    """ZIP с PDF packing-листов всех машин: устаревшие и несформированные PDF
    формируются заново перед упаковкой."""
    project = get_project(db, project_id)
    if project is None:
        return redirect("/projects")
    back_url = _safe_back(project_id, back)
    dt = _transport_type(doc_type)
    try:
        lang = Language(language).value
    except ValueError:
        return redirect(back_url)
    if dt is None:
        return redirect(back_url)
    board, vehicles = _loaded_vehicles(db, project)
    if not vehicles:
        flash(request, "PDF не сформирован: оборудование не распределено по машинам", "danger")
        return redirect(back_url)
    storage = Path(get_settings().storage_path)
    buffer = io.BytesIO()
    regenerated: list = []
    try:
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for num, vehicle in enumerate(vehicles, start=1):
                doc, generated = builder.ensure_current(
                    db, project, dt, lang, vehicle=vehicle, board=board
                )
                if generated:
                    regenerated.append(vehicle)
                name = f"{num:02d}_" + _download_name(project, dt, lang, vehicle=vehicle)
                zf.write(storage / doc.file_path, arcname=name)
    except builder.PdfUnavailable as exc:
        flash(request, f"PDF не сформирован: {exc}", "danger")
        return redirect(back_url)
    finally:
        _log_vehicle_docs(db, user, project, dt, lang, regenerated, " (выгрузка ZIP)")
    buffer.seek(0)
    filename = _download_name(project, dt, lang, ext="zip")
    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@router.post("/vehicle-pdf", dependencies=[Depends(verify_csrf)])
def documents_vehicle_pdf(
    request: Request,
    project_id: int,
    vehicle_id: int = Form(...),
    variant: str = Form(...),
    back: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    """Открыть актуальный PDF packing-листа машины (с доски транспорта): устаревший
    или несформированный PDF формируется заново. ``variant`` — «{тип}:{язык}»."""
    project = get_project(db, project_id)
    if project is None:
        return redirect("/projects")
    back_url = _safe_back(project_id, back)
    doc_type, _, language = variant.partition(":")
    dt = _transport_type(doc_type)
    vehicle = transport_service.get_project_vehicle(db, project, vehicle_id)
    try:
        lang = Language(language).value
    except ValueError:
        return redirect(back_url)
    if dt is None or vehicle is None:
        return redirect(back_url)
    try:
        doc, generated = builder.ensure_current(db, project, dt, lang, vehicle=vehicle)
    except builder.PdfUnavailable as exc:
        flash(request, f"PDF не сформирован: {exc}", "danger")
        return redirect(back_url)
    if generated:
        _log_vehicle_docs(db, user, project, dt, lang, [vehicle], " (с доски транспорта)")
    return FileResponse(
        str(Path(get_settings().storage_path) / doc.file_path),
        media_type="application/pdf",
        filename=_download_name(project, dt, lang, vehicle=vehicle),
        content_disposition_type="inline",
    )


def _loaded_vehicles(db: Session, project):
    """Доска распределения и машины проекта, в которые назначено оборудование."""
    if not list_packings(db, project):
        return None, []
    board = transport_service.board(db, project)
    return board, [vb.project_vehicle for vb in board.vehicles if vb.assignments]


def _log_vehicle_docs(db: Session, user, project, dt: DocumentType, lang: str, vehicles, how=""):
    """Запись в журнал о PDF, сформированных по машинам (если они есть)."""
    if not vehicles:
        return
    audit_log(
        db,
        user,
        EventType.DOCUMENT_GENERATE,
        f"Сформированы PDF{how}: {dt.label} ({lang.upper()}) для {project.number}: "
        + ", ".join(_vehicle_title(v) for v in vehicles),
        object_type="project",
        object_id=project.id,
    )


def _content_disposition(filename: str) -> str:
    """attachment с именем файла в UTF-8 (RFC 6266) — как у FileResponse."""
    quoted = quote(filename)
    if quoted == filename:
        return f'attachment; filename="{filename}"'
    return f"attachment; filename*=utf-8''{quoted}"


_UNSAFE_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')


def _filename_part(value: str) -> str:
    """Убрать символы, недопустимые в имени файла (Windows/заголовок Content-Disposition)."""
    return _UNSAFE_FILENAME_CHARS.sub("_", value).strip() or "-"


def _vehicle_parts(vehicle) -> list[str]:
    """Машина в имени файла: название и гос. номер."""
    parts = [_filename_part(vehicle.name)]
    if vehicle.plate_number:
        parts.append(_filename_part(vehicle.plate_number))
    return parts


def _download_name(project, dt: DocumentType, lang: str, *, vehicle=None, ext: str = "pdf") -> str:
    """Имя файла packing-листа по машинам: тип, проект, машина (если одна), язык."""
    parts = [dt.value, _filename_part(project.number), _filename_part(project.name)]
    if vehicle is not None:
        parts += _vehicle_parts(vehicle)
    return "_".join(parts) + f"_{lang}.{ext}"


def _serve(
    db: Session,
    project_id: int,
    doc_type: str,
    language: str,
    *,
    download: bool,
    object_id: int | None = None,
):
    try:
        dt = DocumentType(doc_type)
        lang = Language(language).value
    except ValueError:
        return redirect(f"/projects/{project_id}/documents")
    project = get_project(db, project_id)
    if project is None:
        return redirect(f"/projects/{project_id}/documents")
    resolved = _resolve_object(db, project, dt, object_id)
    if resolved is None:
        return redirect(f"/projects/{project_id}/documents")
    estimate, packing, vehicle = resolved
    doc = builder.get_document(
        db, project_id, dt, lang, builder.doc_scope(dt, estimate, packing, vehicle)
    )
    if doc is None:
        return redirect(f"/projects/{project_id}/documents")
    path = Path(get_settings().storage_path) / doc.file_path
    if not path.exists():
        return redirect(f"/projects/{project_id}/documents")
    parts = [dt.value, _filename_part(project.number), _filename_part(project.name)]
    multi_section = len(estimate_versions.list_sections(db, project)) > 1
    if estimate is not None:
        section = estimate.section
        if multi_section:
            parts.append(_filename_part(section.name))
        if len(section.versions) > 1:
            parts.append(f"v{estimate.version_no}")
    elif packing is not None and multi_section:
        parts.append(_filename_part(packing.section.name))
    elif vehicle is not None:
        parts += _vehicle_parts(vehicle)
    elif dt in (DocumentType.PACKING, DocumentType.PICKING):
        parts.append("all")
    filename = "_".join(parts) + f"_{lang}.pdf"
    return FileResponse(
        str(path),
        media_type="application/pdf",
        filename=filename,
        content_disposition_type="attachment" if download else "inline",
    )


# Документ конкретного объекта: /estimate/{id_версии}/…, /packing|picking/{id_листа}/…
# или /transport|transport_full/{id_машины_проекта}/…
@router.get("/{doc_type}/{object_id}/{language}/view")
def object_document_view(
    project_id: int,
    doc_type: str,
    object_id: int,
    language: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    return _serve(db, project_id, doc_type, language, download=False, object_id=object_id)


@router.get("/{doc_type}/{object_id}/{language}/download")
def object_document_download(
    project_id: int,
    doc_type: str,
    object_id: int,
    language: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    return _serve(db, project_id, doc_type, language, download=True, object_id=object_id)


@router.get("/{doc_type}/{language}/view")
def documents_view(
    project_id: int,
    doc_type: str,
    language: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    return _serve(db, project_id, doc_type, language, download=False)


@router.get("/{doc_type}/{language}/download")
def documents_download(
    project_id: int,
    doc_type: str,
    language: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_login),
):
    return _serve(db, project_id, doc_type, language, download=True)
