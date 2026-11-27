#!/usr/bin/env python3
"""
Парсер расписания ОГАПОУ «ВИТ» из Word-документов (.docx / .doc).

Преобразует таблицы Word в формат сайта:
  - groups.js (список групп, сохраняя DAILY_NOTE и BELLS)
  - groups/<id>.js (недели расписания каждой группы, слияние с существующими)
  - version.json (версия и время последнего обновления для PWA-уведомлений)

Без сторонних зависимостей (только стандартная библиотека Python 3).
Для устаревших .doc автоматически используется LibreOffice (soffice), если установлен.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"

MOSCOW_TZ = datetime.timezone(datetime.timedelta(hours=3))

MONTHS_RU = {
    "январ": 1,
    "феврал": 2,
    "март": 3,
    "апрел": 4,
    "ма": 5,
    "июн": 6,
    "июл": 7,
    "август": 8,
    "сентябр": 9,
    "октябр": 10,
    "ноябр": 11,
    "декабр": 12,
}

MONTHS_GEN_SHORT = [
    "янв", "фев", "мар", "апр", "мая", "июн",
    "июл", "авг", "сен", "окт", "ноя", "дек",
]

DAYS_FULL = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота"]

DAY_PATTERNS = [
    (0, re.compile(r"^(?:понедельник|пн)\b", re.I)),
    (1, re.compile(r"^(?:вторник|вт)\b", re.I)),
    (2, re.compile(r"^(?:среда|ср)\b", re.I)),
    (3, re.compile(r"^(?:четверг|чт)\b", re.I)),
    (4, re.compile(r"^(?:пятница|пт)\b", re.I)),
    (5, re.compile(r"^(?:суббота|сб)\b", re.I)),
]

TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

DEFAULT_PAIR_TIMES = {
    1: ["8.30-9.15", "9.20-10.05"],
    2: ["10.15-11.00", "11.20-12.05"],
    3: ["12.25-13.10", "13.15-14.00"],
    4: ["14.10-14.55", "15.00-15.45"],
}

DEFAULT_MONDAY_PAIR_TIMES = {
    1: ["9.20-10.05", "10.15-11.00"],
    2: ["11.20-12.05", "12.20-13.05"],
    3: ["13.15-14.00", "14.10-14.55"],
    4: ["15.00-15.45", "15.55-16.40"],
}


def norm_key(s: str) -> str:
    return re.sub(r"[\s\-–—.,«»\"()]+", "", str(s or "").lower().replace("ё", "е"))


def slugify_group(name: str) -> str:
    out = []
    for ch in name.lower().strip():
        if ch in TRANSLIT:
            out.append(TRANSLIT[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return slug or "group"


def natural_sort_key(s: str) -> list[Any]:
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s)]


def clean_spaces(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


# ---------- минимальный парсер JS-литералов (groups.js и groups/*.js) ----------

def js_literal_to_python(src: str) -> Any:
    """Преобразует JS-литерал массива/объекта (с комментариями, ключами без кавычек и висячими запятыми) в Python."""
    out: list[str] = []
    i, n = 0, len(src)

    def next_non_ws(pos: int) -> str:
        while pos < n and src[pos] in " \t\r\n":
            pos += 1
        return src[pos] if pos < n else ""

    while i < n:
        ch = src[i]
        # Однострочный комментарий
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            continue
        # Многострочный комментарий
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
            continue
        # Строка в двойных или одинарных кавычках
        if ch in ('"', "'"):
            quote = ch
            buf = ['"']
            i += 1
            while i < n:
                c = src[i]
                if c == "\\" and i + 1 < n:
                    nxt = src[i + 1]
                    if quote == "'" and nxt == "'":
                        buf.append("'")
                    elif nxt in ('"', "\\", "/", "b", "f", "n", "r", "t", "u"):
                        buf.append("\\" + nxt)
                    else:
                        buf.append(nxt)
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    break
                if c == '"' and quote == "'":
                    buf.append('\\"')
                elif c == "\n":
                    buf.append("\\n")
                elif c == "\r":
                    pass
                else:
                    buf.append(c)
                i += 1
            buf.append('"')
            out.append("".join(buf))
            continue
        # Висячая запятая перед ] или }
        if ch == ",":
            # Посмотрим вперёд, пропуская пробелы и комментарии
            j = i + 1
            while j < n:
                if src[j] in " \t\r\n":
                    j += 1
                elif src[j] == "/" and j + 1 < n and src[j + 1] == "/":
                    j += 2
                    while j < n and src[j] != "\n":
                        j += 1
                elif src[j] == "/" and j + 1 < n and src[j + 1] == "*":
                    j += 2
                    while j + 1 < n and not (src[j] == "*" and src[j + 1] == "/"):
                        j += 1
                    j += 2
                else:
                    break
            if j < n and src[j] in "]}":
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        # Ключ объекта без кавычек (идентификатор перед ':')
        if ch.isalpha() or ch in ("_", "$"):
            start = i
            while i < n and (src[i].isalnum() or src[i] in ("_", "$")):
                i += 1
            word = src[start:i]
            if next_non_ws(i) == ":":
                out.append(json.dumps(word))
            elif word == "undefined":
                out.append("null")
            else:
                out.append(word)
            continue
        out.append(ch)
        i += 1

    return json.loads("".join(out))


def extract_balanced_bracket(text: str, open_pos: int, open_ch: str, close_ch: str) -> str:
    depth = 0
    i, n = open_pos, len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'"):
            q = ch
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[open_pos : i + 1]
        i += 1
    raise ValueError("Не удалось найти закрывающую скобку в JS-файле")


def load_groups_js(path: Path) -> tuple[list[dict[str, Any]], str]:
    if not path.exists():
        return [], ""
    text = path.read_text(encoding="utf-8")
    m = re.search(r"\bvar\s+GROUPS\s*=\s*\[", text)
    if not m:
        return [], text
    arr_str = extract_balanced_bracket(text, m.end() - 1, "[", "]")
    return js_literal_to_python(arr_str), text


def load_group_schedule_js(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    m = re.search(r"addSchedule\s*\([^,]+,\s*\[", text)
    if not m:
        return []
    arr_str = extract_balanced_bracket(text, m.end() - 1, "[", "]")
    return js_literal_to_python(arr_str)


# ---------- чтение .docx (XML с учётом gridSpan, vMerge и цвета шрифта) ----------

@dataclass
class CellInfo:
    lines: list[str] = field(default_factory=list)
    is_red: bool = False
    v_continue: bool = False

    @property
    def text(self) -> str:
        return "\n".join(self.lines).strip()

    @property
    def flat(self) -> str:
        return clean_spaces(" ".join(self.lines))


def _is_red_hex(hex_color: str) -> bool:
    c = (hex_color or "").strip().lstrip("#")
    if len(c) != 6 or not all(ch in "0123456789abcdefABCDEF" for ch in c):
        return False
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return r >= 160 and g <= 95 and b <= 95 and (r - max(g, b)) >= 80


def _extract_paragraph(p_el: ET.Element) -> tuple[str, bool]:
    parts: list[str] = []
    has_red = False
    for el in p_el.iter():
        tag = el.tag
        if tag == f"{W}t" and el.text:
            parts.append(el.text)
        elif tag == f"{W}tab":
            parts.append(" ")
        elif tag in (f"{W}br", f"{W}cr"):
            parts.append("\n")
        elif tag == f"{W}color":
            val = el.attrib.get(f"{W}val", "")
            if _is_red_hex(val):
                has_red = True
    raw = "".join(parts)
    # Если внутри абзаца были w:br, оставим переносы
    cleaned_lines = [clean_spaces(line) for line in raw.split("\n")]
    joined = "\n".join(l for l in cleaned_lines if l)
    return joined, has_red


def _parse_table(tbl_el: ET.Element) -> list[list[CellInfo]]:
    raw_rows: list[list[tuple[CellInfo, int, str | None]]] = []
    max_cols = 0

    for tr in tbl_el.findall(f"{W}tr"):
        row_cells: list[tuple[CellInfo, int, str | None]] = []
        col_count = 0
        for tc in tr.findall(f"{W}tc"):
            tc_pr = tc.find(f"{W}tcPr")
            grid_span = 1
            v_merge: str | None = None
            if tc_pr is not None:
                gs = tc_pr.find(f"{W}gridSpan")
                if gs is not None:
                    try:
                        grid_span = max(1, int(gs.attrib.get(f"{W}val", "1")))
                    except ValueError:
                        grid_span = 1
                vm = tc_pr.find(f"{W}vMerge")
                if vm is not None:
                    val = vm.attrib.get(f"{W}val", "continue")
                    v_merge = "restart" if val == "restart" else "continue"

            lines: list[str] = []
            cell_red = False
            for p in tc.findall(f"{W}p"):
                txt, is_red = _extract_paragraph(p)
                if txt:
                    for sub in txt.split("\n"):
                        if sub:
                            lines.append(sub)
                    if is_red:
                        cell_red = True

            cell = CellInfo(lines=lines, is_red=cell_red, v_continue=(v_merge == "continue"))
            row_cells.append((cell, grid_span, v_merge))
            col_count += grid_span

        max_cols = max(max_cols, col_count)
        raw_rows.append(row_cells)

    grid: list[list[CellInfo]] = []
    for row_cells in raw_rows:
        expanded: list[CellInfo] = []
        for cell, span, _vm in row_cells:
            expanded.append(cell)
            for _ in range(span - 1):
                # Остальные колонки объединённой по горизонтали ячейки не дублируем текстом
                expanded.append(CellInfo(lines=[], is_red=cell.is_red, v_continue=False))
        while len(expanded) < max_cols:
            expanded.append(CellInfo())
        grid.append(expanded)

    return grid


def read_docx_blocks(docx_path: Path) -> list[tuple[str, Any]]:
    """Возвращает последовательность блоков документа: ('p', text) и ('tbl', grid)."""
    with zipfile.ZipFile(docx_path, "r") as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{W}body")
    if body is None:
        return []

    blocks: list[tuple[str, Any]] = []
    for child in body:
        if child.tag == f"{W}p":
            txt, _ = _extract_paragraph(child)
            if txt:
                blocks.append(("p", txt))
        elif child.tag == f"{W}tbl":
            grid = _parse_table(child)
            if grid:
                blocks.append(("tbl", grid))
    return blocks


def convert_doc_to_docx(doc_path: Path, tmp_dir: Path) -> Path:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise RuntimeError(
            f"Файл {doc_path.name} имеет старый формат .doc, а LibreOffice (soffice) не найден. "
            "Сохраните документ в формате .docx или запустите парсер через GitHub Actions."
        )
    res = subprocess.run(
        [soffice, "--headless", "--convert-to", "docx", "--outdir", str(tmp_dir), str(doc_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    out_path = tmp_dir / f"{doc_path.stem}.docx"
    if res.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"Ошибка конвертации {doc_path.name} в .docx: {res.stderr or res.stdout}")
    return out_path


# ---------- распознавание заголовков, дат и времени ----------

def infer_year(month: int, day: int, ref_date: datetime.date) -> datetime.date:
    candidates: list[datetime.date] = []
    for y in (ref_date.year - 1, ref_date.year, ref_date.year + 1):
        try:
            candidates.append(datetime.date(y, month, day))
        except ValueError:
            pass
    if not candidates:
        raise ValueError(f"Некорректная дата: {day}.{month}")
    # Выбираем ближайшую к текущей дате (если разница близка, отдаём приоритет понедельнику)
    candidates.sort(key=lambda d: (abs((d - ref_date).days), 0 if d.weekday() == 0 else 1))
    return candidates[0]


def parse_start_monday(text: str, ref_date: datetime.date) -> datetime.date | None:
    s = clean_spaces(text)
    if not s:
        return None

    # 1. ISO YYYY-MM-DD
    m = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", s)
    if m:
        d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return d - datetime.timedelta(days=d.weekday())

    # 2. «с 26 октября [2026]»
    for m in re.finditer(
        r"(?:^|[\s,(])(?:с|на|от)?\s*(\d{1,2})\s+([а-яёА-ЯЁ]+)(?:\s+(\d{4}))?",
        s,
        re.I,
    ):
        day = int(m.group(1))
        mon_word = m.group(2).lower().replace("ё", "е")
        year_str = m.group(3)
        month = None
        for prefix, num in MONTHS_RU.items():
            if mon_word.startswith(prefix):
                month = num
                break
        if month and 1 <= day <= 31:
            if year_str:
                d = datetime.date(int(year_str), month, day)
            else:
                d = infer_year(month, day, ref_date)
            return d - datetime.timedelta(days=d.weekday())

    # 3. «с 26.10[.2026]»
    for m in re.finditer(r"(?:^|[\s,(])(?:с|на|от)?\s*(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\b", s):
        day, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            if m.group(3):
                y = int(m.group(3))
                if y < 100:
                    y += 2000
                d = datetime.date(y, month, day)
            else:
                d = infer_year(month, day, ref_date)
            return d - datetime.timedelta(days=d.weekday())

    return None


@dataclass
class HeaderMeta:
    group_name: str | None = None
    course: int | None = None
    start_monday: datetime.date | None = None


def parse_header_meta(text: str, ref_date: datetime.date) -> HeaderMeta:
    s = clean_spaces(text)
    meta = HeaderMeta()

    m_course = re.search(r"(\d)\s*[-]?\s*(?:курс|к\b)", s, re.I)
    if m_course:
        meta.course = int(m_course.group(1))

    meta.start_monday = parse_start_monday(s, ref_date)

    m_grp = re.search(r"(?:групп[аы]|гр\.?)\s*[:№]?\s*([^\n,;()]+)", s, re.I)
    if m_grp:
        raw = m_grp.group(1)
        # Отрезаем дату и хвосты вроде «с 26 октября», «на 26.10», «3 курс»
        raw = re.split(
            r"\s+(?:с|на|от|по)\s+\d|\s+\d{1,2}\.\d{1,2}|\s+\d\s*[-]?\s*курс|\s+20\d{2}\b",
            raw,
            maxsplit=1,
            flags=re.I,
        )[0]
        raw = clean_spaces(raw).strip(".,:;–—- ")
        if raw:
            meta.group_name = raw

    return meta


def _format_time_point(token: str) -> str | None:
    t = token.strip().replace(":", ".").replace(",", ".")
    if "." in t:
        parts = t.split(".")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        h, m = int(parts[0]), int(parts[1])
    elif t.isdigit() and len(t) in (3, 4):
        h, m = int(t[:-2]), int(t[-2:])
    else:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return f"{h}.{m:02d}"


def parse_time_slots(text: str) -> list[str]:
    s = (text or "").replace("–", "-").replace("—", "-").replace("−", "-")
    # Ловим как «8.30-9.15», «8:30 - 9:15», так и опечатки вроде «1500-15.45»
    pattern = re.compile(r"(\d{1,2}[.:,]\d{2}|\d{3,4})\s*-\s*(\d{1,2}[.:,]\d{2}|\d{3,4})")
    slots: list[str] = []
    for m in pattern.finditer(s):
        a = _format_time_point(m.group(1))
        b = _format_time_point(m.group(2))
        if a and b:
            slots.append(f"{a}-{b}")
    return slots


def detect_weekday(text: str) -> int | None:
    s = clean_spaces(text)
    if not s:
        return None
    for idx, pat in DAY_PATTERNS:
        if pat.match(s):
            return idx
    return None


def detect_columns(row: list[CellInfo]) -> dict[str, int] | None:
    texts = [c.flat.lower() for c in row]
    joined = " ".join(texts)
    if not (("дни" in joined or "день" in joined) and ("дисциплин" in joined or "предмет" in joined)):
        return None

    cols: dict[str, int] = {}
    for idx, t in enumerate(texts):
        if not t:
            continue
        if "дн" in t or "день" in t:
            cols.setdefault("day", idx)
        elif "время" in t or "часы" in t or "звонк" in t:
            cols.setdefault("time", idx)
        elif "пара" in t or t in ("№", "n"):
            cols.setdefault("pair", idx)
        elif "дисциплин" in t or "предмет" in t:
            cols.setdefault("subj", idx)
        elif "каб" in t or "ауд" in t:
            cols.setdefault("room", idx)
        elif "препод" in t or "фио" in t:
            cols.setdefault("teacher", idx)

    if "time" not in cols:
        # В типовом шаблоне ВИТ колонка времени находится между «Дни недели» и «Пара занятий» без заголовка
        day_i = cols.get("day", 0)
        pair_i = cols.get("pair", 2)
        for cand in range(day_i + 1, pair_i):
            if cand not in cols.values():
                cols["time"] = cand
                break
        if "time" not in cols:
            cols["time"] = 1

    cols.setdefault("day", 0)
    cols.setdefault("pair", 2)
    cols.setdefault("subj", 3)
    cols.setdefault("room", 4)
    cols.setdefault("teacher", 5)
    return cols


def clean_room(cell: CellInfo) -> str:
    parts = []
    for line in cell.lines:
        s = re.sub(r"^\s*каб\.?\s*", "", line, flags=re.I).strip()
        if s:
            parts.append(s)
    return " / ".join(parts)


def clean_teacher(cell: CellInfo) -> str:
    parts = []
    for line in cell.lines:
        s = clean_spaces(line)
        if s:
            parts.append(s)
    joined = " / ".join(parts)
    # Если два преподавателя написаны в одной строке через пробел («Стороженко А.А. Панферова М.Ю.»)
    joined = re.sub(r"([А-ЯЁ]\.\s*[А-ЯЁ]\.)\s+(?=[А-ЯЁ][а-яё])", r"\1 / ", joined)
    # Нормализуем разделители, если уже был «/»
    joined = re.sub(r"\s*/\s*", " / ", joined)
    return joined


def clean_subject(cell: CellInfo) -> str:
    return clean_spaces(" ".join(cell.lines))


def is_exam_subject(subject: str, cell: CellInfo) -> bool:
    if cell.is_red:
        return True
    return bool(re.search(r"экзамен|квалификац|диф\.?\s*зач[её]т", subject, re.I))


def trim_day_pairs(pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Убирает пустые строки в начале и конце дня, оставляя окна только между реальными парами."""
    first = next((i for i, p in enumerate(pairs) if p.get("subject")), None)
    if first is None:
        return []
    last = max(i for i, p in enumerate(pairs) if p.get("subject"))
    return pairs[first : last + 1]


# ---------- разбор расписаний из документа ----------

@dataclass
class ParsedWeek:
    group_name: str
    course: int | None
    start: str  # YYYY-MM-DD (понедельник)
    days: list[list[dict[str, Any]]]
    warnings: list[str] = field(default_factory=list)


def parse_docx_file(
    path: Path,
    ref_date: datetime.date,
    fallback_date: datetime.date | None = None,
) -> tuple[list[ParsedWeek], list[str]]:
    blocks = read_docx_blocks(path)
    results: list[ParsedWeek] = []
    warnings: list[str] = []

    file_meta = parse_header_meta(path.stem, ref_date)
    recent_paragraphs: list[str] = []
    doc_date: datetime.date | None = file_meta.start_monday or fallback_date

    for btype, payload in blocks:
        if btype == "p":
            recent_paragraphs.append(payload)
            if len(recent_paragraphs) > 6:
                recent_paragraphs.pop(0)
            p_date = parse_start_monday(payload, ref_date)
            if p_date:
                doc_date = p_date
            continue

        grid: list[list[CellInfo]] = payload
        para_meta = parse_header_meta(" ".join(recent_paragraphs), ref_date)
        if para_meta.start_monday:
            doc_date = para_meta.start_monday

        # Одна таблица может содержать одну группу или несколько подряд
        cur_meta = HeaderMeta(
            group_name=para_meta.group_name or file_meta.group_name,
            course=para_meta.course or file_meta.course,
            start_monday=para_meta.start_monday or doc_date,
        )
        cols = {"day": 0, "time": 1, "pair": 2, "subj": 3, "room": 4, "teacher": 5}
        days: list[list[dict[str, Any]]] = [[] for _ in range(6)]
        current_day: int | None = None
        has_any_rows = False
        block_warnings: list[str] = []

        def flush_current() -> None:
            nonlocal days, current_day, has_any_rows, block_warnings
            if not has_any_rows:
                return
            trimmed = [trim_day_pairs(d) for d in days]
            if not any(trimmed):
                days = [[] for _ in range(6)]
                current_day = None
                has_any_rows = False
                block_warnings = []
                return
            if not cur_meta.group_name:
                warnings.append(f"{path.name}: найдена таблица расписания, но не удалось определить название группы.")
            elif not cur_meta.start_monday:
                warnings.append(f"{path.name} ({cur_meta.group_name}): не удалось определить дату начала недели.")
            else:
                results.append(
                    ParsedWeek(
                        group_name=cur_meta.group_name,
                        course=cur_meta.course,
                        start=cur_meta.start_monday.isoformat(),
                        days=trimmed,
                        warnings=list(block_warnings),
                    )
                )
            days = [[] for _ in range(6)]
            current_day = None
            has_any_rows = False
            block_warnings = []

        for row in grid:
            row_text = clean_spaces(" ".join(c.flat for c in row if c.flat))
            if not row_text:
                continue

            # 1. Заголовок колонок («Дни недели | ... | Дисциплина ...»)
            detected = detect_columns(row)
            if detected is not None:
                cols = detected
                continue

            # 2. Строка-шапка группы («3 курс, группа 12 Э с 26 октября»)
            if re.search(r"\b(?:групп[аы]|гр\.?)\s*[:№]?\s*\S", row_text, re.I) and detect_weekday(row[0].flat) is None:
                new_meta = parse_header_meta(row_text, ref_date)
                if new_meta.group_name:
                    flush_current()
                    if new_meta.start_monday:
                        doc_date = new_meta.start_monday
                    cur_meta = HeaderMeta(
                        group_name=new_meta.group_name,
                        course=new_meta.course or cur_meta.course,
                        start_monday=new_meta.start_monday or doc_date,
                    )
                    continue

            # 3. Ежедневный урок безопасности («ежед | 8.15-8.30 | Урок безопасности»)
            if re.search(r"\bежед", row_text, re.I) or (
                current_day is None and re.search(r"урок\s+безопасности", row_text, re.I)
            ):
                continue

            def cell_at(key: str) -> CellInfo:
                idx = cols.get(key, -1)
                return row[idx] if 0 <= idx < len(row) else CellInfo()

            day_cell = cell_at("day")
            wd = detect_weekday(day_cell.flat)
            if wd is not None:
                current_day = wd

            if current_day is None:
                # Ещё не дошли до понедельника — возможно, строка с датой над шапкой
                extra_date = parse_start_monday(row_text, ref_date)
                if extra_date and not cur_meta.start_monday:
                    cur_meta.start_monday = extra_date
                continue

            time_cell = cell_at("time")
            pair_cell = cell_at("pair")
            subj_cell = cell_at("subj")
            room_cell = cell_at("room")
            teacher_cell = cell_at("teacher")

            subject = clean_subject(subj_cell)
            room = clean_room(room_cell)
            teacher = clean_teacher(teacher_cell)
            times = parse_time_slots(time_cell.text)

            raw_n = pair_cell.flat
            pair_n: int | str = ""
            m_n = re.match(r"^(\d+)$", raw_n)
            if m_n:
                pair_n = int(m_n.group(1))
            elif raw_n:
                pair_n = raw_n

            # Если строка целиком пустая по предмету и времени — пропускаем
            if not subject and not times:
                continue

            if subject and not times:
                defaults = DEFAULT_MONDAY_PAIR_TIMES if current_day == 0 else DEFAULT_PAIR_TIMES
                if isinstance(pair_n, int) and pair_n in defaults:
                    times = list(defaults[pair_n])
                    block_warnings.append(
                        f"{DAYS_FULL[current_day]}, пара {pair_n}: время не указано, подставлено стандартное."
                    )
                else:
                    block_warnings.append(
                        f"{DAYS_FULL[current_day]}: пропущена строка без времени («{subject[:40]}»)."
                    )
                    continue

            if not times:
                continue

            item: dict[str, Any] = {
                "n": pair_n,
                "time": times,
                "subject": subject,
                "room": room,
                "teacher": teacher,
            }
            if subject and is_exam_subject(subject, subj_cell):
                item["exam"] = True

            days[current_day].append(item)
            has_any_rows = True

        flush_current()
        recent_paragraphs = []

    return results, warnings


# ---------- запись groups.js, groups/<id>.js и version.json ----------

def format_pair_js(p: dict[str, Any]) -> str:
    parts = [
        f"n: {json.dumps(p.get('n', ''), ensure_ascii=False)}",
        f"time: {json.dumps(p.get('time', []), ensure_ascii=False)}",
        f"subject: {json.dumps(p.get('subject', ''), ensure_ascii=False)}",
        f"room: {json.dumps(p.get('room', ''), ensure_ascii=False)}",
        f"teacher: {json.dumps(p.get('teacher', ''), ensure_ascii=False)}",
    ]
    if p.get("exam"):
        parts.append("exam: true")
    return "{ " + ", ".join(parts) + " }"


def write_group_schedule_js(path: Path, group: dict[str, Any], weeks: list[dict[str, Any]]) -> None:
    lines = [
        "/*",
        f"  Расписание группы {group['name']} ({group['course']} курс).",
        "  start — дата понедельника. days — Пн, Вт, Ср, Чт, Пт, Сб. Нет пар — [].",
        "  exam: true — выделить пару красным.",
        "*/",
        f'addSchedule({json.dumps(group["id"], ensure_ascii=False)}, [',
    ]
    for w in weeks:
        lines.append("  {")
        lines.append(f'    start: {json.dumps(w["start"], ensure_ascii=False)},')
        lines.append("    days: [")
        for di, dname in enumerate(DAYS_FULL):
            day_pairs = w["days"][di] if di < len(w["days"]) else []
            lines.append(f"      // {dname}")
            if not day_pairs:
                lines.append("      [],")
            else:
                lines.append("      [")
                for p in day_pairs:
                    lines.append(f"        {format_pair_js(p)},")
                lines.append("      ],")
        lines.append("    ],")
        lines.append("  },")
    lines.append("]);")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_groups_js(path: Path, groups: list[dict[str, Any]], original_text: str) -> None:
    sorted_groups = sorted(groups, key=lambda g: (int(g.get("course", 1)), natural_sort_key(g["name"])))
    group_lines = ["["]
    for g in sorted_groups:
        group_lines.append(
            f'  {{ id: {json.dumps(g["id"], ensure_ascii=False)}, '
            f'name: {json.dumps(g["name"], ensure_ascii=False)}, '
            f'course: {int(g["course"])} }},'
        )
    group_lines.append("]")
    new_arr = "\n".join(group_lines)

    m = re.search(r"\bvar\s+GROUPS\s*=\s*\[", original_text)
    if m:
        old_arr = extract_balanced_bracket(original_text, m.end() - 1, "[", "]")
        start_pos = m.end() - 1
        end_pos = start_pos + len(old_arr)
        updated = original_text[:start_pos] + new_arr + original_text[end_pos:]
        path.write_text(updated, encoding="utf-8")
    else:
        path.write_text(f"var GROUPS = {new_arr};\n", encoding="utf-8")


def week_range_ru(start_iso: str) -> str:
    d0 = datetime.date.fromisoformat(start_iso)
    d1 = d0 + datetime.timedelta(days=5)
    if d0.month == d1.month:
        return f"{d0.day}–{d1.day} {MONTHS_GEN_SHORT[d0.month - 1]}"
    return f"{d0.day} {MONTHS_GEN_SHORT[d0.month - 1]} – {d1.day} {MONTHS_GEN_SHORT[d1.month - 1]}"


def count_real_pairs(days: list[list[dict[str, Any]]]) -> int:
    return sum(1 for d in days for p in d if p.get("subject"))


def diff_weeks(old_days: list[list[dict[str, Any]]], new_days: list[list[dict[str, Any]]]) -> int:
    changes = 0
    for di in range(6):
        a = old_days[di] if di < len(old_days) else []
        b = new_days[di] if di < len(new_days) else []
        if json.dumps(a, sort_keys=True, ensure_ascii=False) != json.dumps(b, sort_keys=True, ensure_ascii=False):
            changes += 1
    return changes


def process_files(
    files: list[Path],
    repo_root: Path,
    ref_date: datetime.date,
    keep_weeks: int = 16,
    dry_run: bool = False,
) -> dict[str, Any]:
    groups_js_path = repo_root / "groups.js"
    groups_dir = repo_root / "groups"
    groups, original_groups_text = load_groups_js(groups_js_path)

    all_parsed: list[ParsedWeek] = []
    all_warnings: list[str] = []
    errors: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for fpath in files:
            try:
                target = fpath
                if fpath.suffix.lower() == ".doc":
                    target = convert_doc_to_docx(fpath, tmp_dir)
                elif fpath.suffix.lower() != ".docx":
                    all_warnings.append(f"{fpath.name}: пропущен (поддерживаются .docx и .doc).")
                    continue
                parsed, warns = parse_docx_file(target, ref_date=ref_date)
                all_parsed.extend(parsed)
                all_warnings.extend(warns)
                for p in parsed:
                    all_warnings.extend(f"{p.group_name}: {w}" for w in p.warnings)
                if not parsed:
                    errors.append(f"{fpath.name}: не удалось найти таблицы с расписанием.")
            except Exception as exc:
                errors.append(f"{fpath.name}: {exc}")

    updated_items: list[dict[str, Any]] = []
    groups_by_norm = {norm_key(g["name"]): g for g in groups}
    used_ids = {g["id"] for g in groups}

    # Объединяем повторные записи одной и той же группы и недели (последняя побеждает)
    for pw in all_parsed:
        nk = norm_key(pw.group_name)
        if nk in groups_by_norm:
            grp = groups_by_norm[nk]
            if pw.course is not None:
                grp["course"] = pw.course
        else:
            base_id = slugify_group(pw.group_name)
            gid = base_id
            suffix = 2
            while gid in used_ids:
                gid = f"{base_id}-{suffix}"
                suffix += 1
            used_ids.add(gid)
            course = pw.course if pw.course is not None else 1
            if pw.course is None:
                all_warnings.append(
                    f"Группа «{pw.group_name}»: курс не указан в документе, установлен 1 курс."
                )
            grp = {"id": gid, "name": pw.group_name, "course": course}
            groups.append(grp)
            groups_by_norm[nk] = grp

        gpath = groups_dir / f"{grp['id']}.js"
        existing_weeks = load_group_schedule_js(gpath)
        by_start = {w["start"]: w for w in existing_weeks if "start" in w}

        if pw.start in by_start:
            changed_days = diff_weeks(by_start[pw.start].get("days", []), pw.days)
            action = "unchanged" if changed_days == 0 else "updated"
        else:
            changed_days = sum(1 for d in pw.days if d)
            action = "added"

        by_start[pw.start] = {"start": pw.start, "days": pw.days}
        merged_weeks = [by_start[k] for k in sorted(by_start.keys())]
        if keep_weeks > 0 and len(merged_weeks) > keep_weeks:
            merged_weeks = merged_weeks[-keep_weeks:]

        if not dry_run:
            write_group_schedule_js(gpath, grp, merged_weeks)

        updated_items.append(
            {
                "id": grp["id"],
                "name": grp["name"],
                "course": grp["course"],
                "start": pw.start,
                "range": week_range_ru(pw.start),
                "pairs": count_real_pairs(pw.days),
                "action": action,
                "changedDays": changed_days,
            }
        )

    now_msk = datetime.datetime.now(MOSCOW_TZ)
    version_data: dict[str, Any] | None = None

    if updated_items and not dry_run:
        write_groups_js(groups_js_path, groups, original_groups_text)
        digest_src = json.dumps(updated_items, ensure_ascii=False, sort_keys=True) + now_msk.isoformat()
        short_hash = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:8]
        summary_parts = [f"{it['name']} ({it['range']})" for it in updated_items[:4]]
        if len(updated_items) > 4:
            summary_parts.append(f"и ещё {len(updated_items) - 4}")
        version_data = {
            "version": f"{now_msk.strftime('%Y%m%d-%H%M%S')}-{short_hash}",
            "updatedAt": now_msk.isoformat(timespec="seconds"),
            "summary": ", ".join(summary_parts),
        }
        (repo_root / "version.json").write_text(
            json.dumps(version_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return {
        "ok": len(updated_items) > 0 and len(errors) == 0,
        "updated": updated_items,
        "warnings": all_warnings,
        "errors": errors,
        "version": version_data,
    }


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    m10, m100 = n % 10, n % 100
    if m10 == 1 and m100 != 11:
        return one
    if 2 <= m10 <= 4 and not (10 <= m100 < 20):
        return few
    return many


def format_telegram_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    updated = report.get("updated") or []
    errors = report.get("errors") or []
    warnings = report.get("warnings") or []

    if updated and not errors:
        lines.append("✅ Расписание обновлено!")
    elif updated and errors:
        lines.append("⚠️ Расписание обновлено частично")
    else:
        lines.append("❌ Не удалось обновить расписание")

    if updated:
        lines.append("")
        for it in updated:
            if it["action"] == "added":
                tag = "новая неделя"
            elif it["action"] == "unchanged":
                tag = "без изменений"
            else:
                tag = f"изменено дн.: {it['changedDays']}"
            pword = plural_ru(it["pairs"], "пара", "пары", "пар")
            lines.append(
                f"• {it['name']} ({it['course']} курс) — {it['range']}: {it['pairs']} {pword} ({tag})"
            )

    if warnings:
        lines.append("")
        lines.append("⚠️ Предупреждения:")
        for w in warnings[:8]:
            lines.append(f"• {w}")

    if errors:
        lines.append("")
        lines.append("🚫 Ошибки:")
        for e in errors[:8]:
            lines.append(f"• {e}")

    if updated:
        lines.append("")
        lines.append("⏱ Сайт на GitHub Pages обновится через 30–60 секунд.")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Парсер Word-расписания ОГАПОУ «ВИТ»")
    parser.add_argument("paths", nargs="*", help="Файлы .docx/.doc или папки (по умолчанию inbox/)")
    parser.add_argument("--root", default=".", help="Корень репозитория сайта")
    parser.add_argument("--ref-date", default="", help="Опорная дата YYYY-MM-DD (для вывода года)")
    parser.add_argument("--keep-weeks", type=int, default=16, help="Сколько последних недель хранить на группу")
    parser.add_argument("--dry-run", action="store_true", help="Проверить без записи файлов")
    parser.add_argument("--report-json", default="", help="Сохранить отчёт в JSON")
    parser.add_argument("--report-text", default="", help="Сохранить текстовый отчёт для Telegram")
    args = parser.parse_args(argv)

    repo_root = Path(args.root).resolve()
    ref_date = (
        datetime.date.fromisoformat(args.ref_date)
        if args.ref_date
        else datetime.datetime.now(MOSCOW_TZ).date()
    )

    inputs = [Path(p) for p in args.paths] if args.paths else [repo_root / "inbox"]
    files: list[Path] = []
    for p in inputs:
        if p.is_dir():
            files.extend(
                sorted(
                    f for f in p.iterdir()
                    if f.is_file() and f.suffix.lower() in (".docx", ".doc") and not f.name.startswith("~$")
                )
            )
        elif p.is_file():
            files.append(p)

    if not files:
        report = {
            "ok": False,
            "updated": [],
            "warnings": [],
            "errors": ["Не найдено ни одного .docx/.doc файла для обработки."],
            "version": None,
        }
    else:
        report = process_files(files, repo_root=repo_root, ref_date=ref_date, keep_weeks=args.keep_weeks, dry_run=args.dry_run)

    text_report = format_telegram_report(report)
    print(text_report)

    if args.report_json:
        Path(args.report_json).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.report_text:
        Path(args.report_text).write_text(text_report, encoding="utf-8")

    return 0 if report["updated"] else 1


if __name__ == "__main__":
    sys.exit(main())
