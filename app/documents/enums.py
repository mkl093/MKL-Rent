"""Перечисления документов (ТЗ §26)."""

from __future__ import annotations

import enum


class DocumentType(enum.StrEnum):
    ESTIMATE = "estimate"  # PDF-смета (A4 книжная)
    PACKING = "packing"  # PDF packing-листа (A4 альбомная)
    PICKING = "picking"  # Упрощённый лист комплектации для склада (A4 книжная)
    TRANSPORT = "transport"  # Packing-лист по машинам, краткий (A4 альбомная)
    TRANSPORT_FULL = "transport_full"  # Packing-лист по машинам в формате общего листа

    @property
    def label(self) -> str:
        return {
            "estimate": "Смета",
            "packing": "Packing-лист",
            "picking": "Лист комплектации",
            "transport": "Packing-лист по машинам (краткий)",
            "transport_full": "Packing-лист по машинам (полный)",
        }[self.value]


class Language(enum.StrEnum):
    RU = "ru"
    EN = "en"
    DE = "de"

    @property
    def label(self) -> str:
        return {"ru": "Русский", "en": "English", "de": "Deutsch"}[self.value]
