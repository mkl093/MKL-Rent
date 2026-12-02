"""Пересчитать бронь всех проектов по активным версиям смет.

Бронь (ProjectReservation) создаётся только app.estimates.service.sync_reservations —
по активным версиям смет площадок и комплектам аксессуаров проекта. Приложение
пересчитывает её при каждом изменении сметы; этот скрипт делает то же самое разом
для всех проектов, включая архивные. Нужен, чтобы убрать бронь, «зависшую» из-за
старых ошибок (например, строка удалена из сметы, а бронь осталась).

По умолчанию — только показывает расхождения, ничего не меняя. С --apply — сохраняет.
Повторный запуск после --apply расхождений не находит. Каждый проект сохраняется
отдельно: при сбое посреди прогона просто запустите скрипт ещё раз.

В журнал аудита изменения брони не пишутся — сохраните вывод прогона с --apply.

Пример:
    python -m scripts.resync_reservations
    python -m scripts.resync_reservations --apply | tee resync.log
"""

from __future__ import annotations

import argparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

# Регистрируем все модели: связи (Estimate → User и т.п.) резолвятся по имени класса.
from app.accessory_kits import models as _accessory_kit_models  # noqa: F401
from app.audit import models as _audit_models  # noqa: F401
from app.auth import models as _auth_models  # noqa: F401
from app.database import SessionLocal
from app.documents import models as _documents_models  # noqa: F401
from app.estimates.service import ReservationChange, reservation_changes, sync_reservations
from app.guests import models as _guests_models  # noqa: F401
from app.inventory.models import EquipmentModel, Kit
from app.numbering import models as _numbering_models  # noqa: F401
from app.packing import models as _packing_models  # noqa: F401
from app.projects.models import Project, ProjectReservation
from app.returns import models as _returns_models  # noqa: F401
from app.settings import models as _settings_models  # noqa: F401
from app.staff import models as _staff_models  # noqa: F401
from app.transport import models as _transport_models  # noqa: F401


def _qty(value: int | None) -> str:
    return "—" if value is None else str(value)


def _describe(db: Session, change: ReservationChange) -> str:
    if change.model_id is not None:
        model = db.get(EquipmentModel, change.model_id)
        name = model.name if model else f"модель #{change.model_id}"
    else:
        kit = db.get(Kit, change.kit_id)
        name = f"комплект «{kit.name}»" if kit else f"комплект #{change.kit_id}"
    return f"{name}: {_qty(change.before)} -> {_qty(change.after)}"


def _removes_all(db: Session, project: Project, changes: list[ReservationChange]) -> bool:
    """Синхронизация снимет всю бронь проекта (в сметах не осталось складских позиций)."""
    if any(change.after is not None for change in changes):
        return False
    existing = db.scalar(
        select(func.count())
        .select_from(ProjectReservation)
        .where(ProjectReservation.project_id == project.id)
    )
    return existing == len(changes)


def run(db: Session, *, apply: bool) -> tuple[int, int]:
    """Пройти по всем проектам. Вернуть (затронуто проектов, всего изменений)."""
    project_ids = db.execute(select(Project.id).order_by(Project.id)).scalars().all()
    touched = 0
    total = 0
    for project_id in project_ids:
        # Сессия живёт весь прогон (expire_on_commit=False): сбрасываем кеш объектов,
        # чтобы сметы и бронь каждого проекта читались из БД свежими, а не остались
        # в памяти с предыдущих итераций (пользователи могут править сметы параллельно).
        db.expire_all()
        project = db.get(Project, project_id)
        if project is None:  # удалён во время прогона
            continue
        changes = reservation_changes(db, project)
        if not changes:
            continue
        touched += 1
        total += len(changes)
        note = " — снимается ВСЯ бронь проекта" if _removes_all(db, project, changes) else ""
        print(f"{project.number} «{project.name}» ({project.status.value}){note}:")
        for change in changes:
            print(f"  {_describe(db, change)}")
        if apply:
            sync_reservations(db, project)
    return touched, total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Пересчитать бронь всех проектов по сметам")
    parser.add_argument("--apply", action="store_true", help="Сохранить изменения")
    args = parser.parse_args(argv)

    db = SessionLocal()
    try:
        touched, total = run(db, apply=args.apply)
        print(f"\nПроектов с расхождениями: {touched}, изменений брони: {total}")
        if args.apply:
            print("Изменения сохранены.")
        else:
            db.rollback()
            if touched:
                print("Ничего не изменено. Для применения: --apply")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
