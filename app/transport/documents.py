"""Полный packing-лист машины: строки packing-листа в доле, назначенной в машину.

``VehicleLine`` повторяет атрибуты ``PackingLine`` (как ``combined.CombinedLine``),
но план, факт и «в упаковке» — это доля строки в этой машине (см.
``transport.calc.allocate``). Поэтому лист машины выводится тем же шаблоном, что и
общий packing-лист, а расчёты упаковок, веса, объёма, разбивки по категориям и
аксессуаров (``compute_line``, ``compute_category_breakdown``,
``accessory_totals_for_lines``) работают по доле без отдельной логики.

Штрих-коды к машинам не привязаны: у разделённой между машинами строки выводятся
все коды позиции с пометкой «N из M» (``split_of``).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.packing.calc import (
    CategoryTotal,
    LineCalc,
    PackingTotals,
    compute_category_breakdown,
    compute_line,
    compute_totals,
)
from app.packing.models import PackingLine
from app.packing.service import AccessoryGroup, accessory_totals_for_lines
from app.transport.service import Board, VehicleBoard


class VehicleLine:
    """Доля строки packing-листа в одной машине."""

    def __init__(
        self, source: PackingLine, quantity: int, packed: int, section_name: str | None
    ) -> None:
        self.source = source
        self.quantity = quantity
        self.packed = packed
        self.section_name = section_name
        self.calc: LineCalc = compute_line(self)

    def __getattr__(self, name: str):
        # Снимки модели, штрих-коды, комментарий, признаки строки — как у источника.
        if name == "source":
            raise AttributeError(name)
        return getattr(self.source, name)

    @property
    def planned_quantity(self) -> int:
        return self.quantity

    @property
    def fact_quantity(self) -> int:
        return self.quantity

    @property
    def packed_quantity(self) -> int:
        return self.packed

    @property
    def split_of(self) -> int | None:
        """Факт всей строки, если в машину назначена только её часть, иначе None."""
        total = self.source.fact_quantity
        return total if self.quantity < total else None

    def stands_lines(self, plan_fact: bool = False) -> list[str]:
        return [self.section_name] if self.section_name else []


@dataclass
class VehicleSheet:
    """Лист одной машины в формате общего packing-листа."""

    vehicle: VehicleBoard
    lines: list[VehicleLine]
    totals: PackingTotals
    breakdown: list[CategoryTotal]
    accessories: list[AccessoryGroup]

    @property
    def project_vehicle(self):
        return self.vehicle.project_vehicle

    @property
    def rows(self) -> list[tuple[VehicleLine, LineCalc]]:
        """Строки для шаблона packing-листа: (строка, расчёт)."""
        return [(ln, ln.calc) for ln in self.lines]


def sheet(
    db: Session, board: Board, vehicle: VehicleBoard, **breakdown_labels: str
) -> VehicleSheet:
    """Лист машины: строки по категориям (как в общем листе), итоги и аксессуары её доли."""
    multi = board.multi_section
    section_pos = {name: pos for pos, name in enumerate(board.sections)}
    lines = [
        VehicleLine(row.line, row.assignment.quantity, row.calc.packed, row.section_name)
        for row in vehicle.assignments
    ]
    lines.sort(
        key=lambda ln: (
            ln.is_custom,
            ln.category_name or "",
            ln.subcategory_name or "",
            # Несколько площадок — порядок общего листа (по имени, затем площадка);
            # одна площадка — порядок строк её packing-листа.
            ln.name.casefold() if multi else "",
            section_pos.get(ln.section_name, 0),
            ln.sort_order,
            ln.id,
        )
    )
    return VehicleSheet(
        vehicle=vehicle,
        lines=lines,
        totals=compute_totals(lines),
        breakdown=compute_category_breakdown(lines, **breakdown_labels),
        accessories=accessory_totals_for_lines(db, lines),
    )
