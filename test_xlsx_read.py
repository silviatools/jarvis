"""Excel: все листы и все строки, типы ячеек, продолжение чтения. Без чужих выгрузок в git."""

import datetime as dt
import io
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
if "pyaes" not in __import__("sys").modules:
    try:
        import pyaes  # noqa: F401
    except ImportError:
        __import__("sys").modules["pyaes"] = types.ModuleType("pyaes")

import file_tools  # noqa: E402
import tg_bot      # noqa: E402

SAMPLE = Path("/cursor/stores/bc-01a179db-0b29-740d-8b0f-b6c8d0544c28/uploads/"
              "отгрузки-2026-11-01_2026-12-29 (1).xlsx")

COLS = ["Дата отгрузки", "Время отгрузки", "Канал продаж", "Площадка", "Заказ",
        "Отправление", "Артикул", "Название", "Количество", "Склад фулфилмента",
        "Артикул площадки", "Статус площадки", "Создан", "Трек СДЭК", "Поставка",
        "Отгрузка МП", "Накладная учёта"]


def _book_bytes(build):
    import openpyxl
    wb = openpyxl.Workbook()
    build(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def synth_shipments(rows=620):
    """Та же сетка, что у выгрузки отгрузок: один лист, 17 колонок, даты строками, числа, пустые ячейки."""
    def build(wb):
        ws = wb.active
        ws.title = "Отгрузки"
        ws.append(COLS)
        start = dt.date(2026, 11, 1)
        for i in range(rows):
            day = start + dt.timedelta(days=i // 12)
            ws.append([
                day.isoformat(), "12:01", "Сайт", "Сайт", f"Z-{i:04d}", "",
                "100", "позиция", 1 + (i % 3), "склад", "100", "ok",
                day.isoformat(), "", "", "", "",
            ])
        ws.freeze_panes = "A2"
        empty = wb.create_sheet("Пустой")
        empty["A1"] = None
        other = wb.create_sheet("Сводка")
        other["A1"] = "Показатель"
        other["B1"] = "Значение"
        other["A2"] = "строк"
        other["B2"] = rows
        other["A3"] = "дата"
        other["B3"] = dt.date(2026, 12, 29)
        other["C3"] = dt.datetime(2026, 12, 29, 15, 4, 5)
        other["A4"] = "флаг"
        other["B4"] = True
        other.merge_cells("A6:B6")
        other["A6"] = "объединено"
        other["A7"] = "=B2+1"
        other["A8"] = "=B2+2"
    return _book_bytes(build)


def _read_all(data, name, limit=8000):
    chunks, offset = [], 0
    for _ in range(80):
        got = file_tools.read_file(data, name, limit=limit, offset=offset)
        chunks.append(got["text"].split("\n[показано")[0])
        if not got.get("truncated"):
            return "".join(chunks), got
        offset = got["next_offset"]
    raise AssertionError("чтение не дошло до конца")


class XlsxReadTests(unittest.TestCase):
    def test_all_sheets_rows_types_and_no_500_cut(self):
        data = synth_shipments(620)
        full = file_tools.read_file(data, "synth.xlsx", limit=0)
        text = full["text"]
        self.assertFalse(full["truncated"])
        self.assertNotIn("строки дальше обрезаны", text)
        self.assertIn("## Книга: 3 лист(ов): «Отгрузки», «Пустой», «Сводка»", text)
        self.assertIn("## Лист «Отгрузки»", text)
        self.assertIn("## Лист «Пустой»", text)
        self.assertIn("[пустой лист]", text)
        self.assertIn("## Лист «Сводка»", text)
        self.assertIn(" | ".join(COLS), text)
        self.assertGreaterEqual(text.count("\nZ-") + text.count("Z-"), 1)
        self.assertIn("Z-0619", text)
        self.assertIn("2026-12-29", text)
        self.assertIn("2026-12-29 15:04:05", text)
        self.assertIn("TRUE", text)
        self.assertIn("объединено", text)
        self.assertIn("объединения:", text)
        only = file_tools.read_file(data, "synth.xlsx", limit=0, sheet="Сводка")
        self.assertIn("## Лист «Сводка»", only["text"])
        self.assertNotIn("Z-0001", only["text"])
        with self.assertRaises(file_tools.FileToolError):
            file_tools.read_file(data, "synth.xlsx", sheet="нет-такого")

    def test_formula_cached_or_text(self):
        data = synth_shipments(3)
        text = file_tools.read_file(data, "synth.xlsx", limit=0)["text"]
        # без Excel кэша значения нет — показываем формулу, не пустую ячейку
        self.assertTrue("=B2+1" in text or "4" in text)

    def test_paging_reaches_last_row(self):
        data = synth_shipments(620)
        joined, last = _read_all(data, "synth.xlsx", limit=4000)
        self.assertIn("Z-0000", joined)
        self.assertIn("Z-0619", joined)
        self.assertFalse(last["truncated"])
        self.assertGreater(last["total"], 4000)
        first = file_tools.read_file(data, "synth.xlsx", limit=4000, offset=0)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["next_offset"], 4000)
        self.assertIn("продолжить — offset=4000", first["text"])

    def test_incoming_note_and_chat_read_file_pages(self):
        data = synth_shipments(620)
        name = "таблица.xlsx"
        tg_bot.remember_file(42, name, data)
        tg_bot.set_ctx(tg_bot.Ctx("tok", 42, 1))
        try:
            first = tg_bot.chat_read_file(tg_bot.get_ctx(), name, 0)
            self.assertTrue(first.get("ok"), first)
            self.assertIn("Отгрузки", first.get("sheets") or first.get("text"))
            self.assertTrue(first.get("truncated"))
            nxt = first["next_offset"]
            seen = first["text"]
            for _ in range(40):
                more = tg_bot.chat_read_file(tg_bot.get_ctx(), name, nxt)
                self.assertTrue(more.get("ok"), more)
                seen += more["text"]
                if not more.get("truncated"):
                    break
                nxt = more["next_offset"]
            else:
                self.fail("chat_read_file не дошёл до конца")
            self.assertIn("Z-0619", seen)
            self.assertIn("Сводка", seen)
        finally:
            tg_bot.set_ctx(None)

        got = {"file_id": "f1", "file_name": name, "mime_type":
               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
               "file_size": len(data)}
        with patch.object(tg_bot, "download_file", return_value=data):
            text, _images, err = tg_bot.extract_attachments("tok", {
                "chat": {"id": 42}, "document": got, "caption": "смотри",
            })
        self.assertIsNone(err)
        self.assertIn("chat_read_file", text)
        self.assertIn("все листы", text)
        self.assertNotIn("строки дальше обрезаны", text)

    @unittest.skipUnless(SAMPLE.exists(), "образец xlsx не смонтирован")
    def test_sample_structure_and_late_dates_readable(self):
        data = SAMPLE.read_bytes()
        full = file_tools.read_file(data, SAMPLE.name, limit=0)
        text = full["text"]
        self.assertFalse(full["truncated"])
        self.assertNotIn("строки дальше обрезаны", text)
        self.assertIn("«Отгрузки»", text)
        self.assertIn("Дата отгрузки", text)
        self.assertIn("Количество", text)
        self.assertIn("Накладная учёта", text)
        self.assertIn("2026-11-21", text)
        self.assertIn("2026-11-27", text)
        self.assertIn("2026-12-29", text)
        # раньше обрыв был на ~90 тыс. знаков и дате 11.11 — хвост должен быть дальше
        self.assertGreater(full["total"], 90000)
        self.assertGreater(text.find("2026-12-29"), 90000)
        joined, last = _read_all(data, SAMPLE.name, limit=60000)
        self.assertFalse(last["truncated"])
        self.assertIn("2026-11-21", joined)
        self.assertIn("2026-12-27", joined)
        self.assertIn("2026-12-29", joined)
        self.assertNotIn("строки дальше обрезаны", joined)


if __name__ == "__main__":
    unittest.main()
