from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fitz
from shapely.geometry import box

CODE_PATTERN = re.compile(r"^\d{4,6}$")
CODE_TOKEN_PATTERN = re.compile(r"\b\d{4,6}\b")
SHORT_CODE_PATTERN = re.compile(r"^\d{4}$")
GROUP_PATTERN = re.compile(r"^\d{1,3}$")
DATE_PATTERN = re.compile(r"\b\d{2}-\d{2}-\d{4}\b")
ALPHA_PATTERN = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")

ANCHOR_KEYWORDS: dict[str, tuple[str, ...]] = {
    "entrance": ("entree", "ingang", "entrance"),
    "checkout": ("kassa", "cashier", "checkout"),
    "payment": ("pin/cash", "pin", "cash"),
    "scan_go": ("scan&go", "scan go", "scango"),
    "service": ("service",),
    "escalator": ("roltrap", "escalator"),
    "window": ("raam", "window", "pui"),
    "door": ("deur", "door"),
    "obstruction": ("kolom", "pillar"),
}

IGNORE_LABEL_KEYWORDS = {
    "warenindeling",
    "weggroep",
    "wegcode",
    "naam",
    "schap",
    "locatie",
    "aantal",
}

METADATA_KEY_MAP: dict[str, str] = {
    "projectnummer": "project_number",
    "onderwerp": "subject",
    "fase": "phase",
    "status": "status",
    "formaat": "format",
    "getekend": "drawn_by",
    "gecontr": "checked_by",
    "schaal": "scale",
    "ontwerper": "designer",
    "versie": "version",
    "inmeting": "survey_date",
    "opdrachtgever": "client",
}

LAYOUT_REFERENCE_CODE_META: dict[str, dict[str, str]] = {
    "2610": {"type": "layout_reference", "semantic_role": "section_anchor"},
    "2024": {"type": "layout_reference", "semantic_role": "year_marker"},
    "1560": {"type": "layout_reference", "semantic_role": "category_hint"},
}

KASSAMETER_PRODUCT_CODE = "100601"


@dataclass(frozen=True)
class Word:
    text: str
    bbox: tuple[float, float, float, float]
    block_no: int
    line_no: int
    word_no: int

    @property
    def cx(self) -> float:
        return (self.bbox[0] + self.bbox[2]) / 2.0

    @property
    def cy(self) -> float:
        return (self.bbox[1] + self.bbox[3]) / 2.0


@dataclass(frozen=True)
class LineLabel:
    text: str
    bbox: tuple[float, float, float, float]

    @property
    def cx(self) -> float:
        return (self.bbox[0] + self.bbox[2]) / 2.0

    @property
    def cy(self) -> float:
        return (self.bbox[1] + self.bbox[3]) / 2.0


def _round(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def _extract_code_tokens(text: str) -> list[str]:
    return CODE_TOKEN_PATTERN.findall(text or "")


def _extract_first_code(text: str) -> str | None:
    tokens = _extract_code_tokens(text)
    return tokens[0] if tokens else None


def _normalize_table_code(worpgroep: str, code: str) -> str:
    clean_code = (code or "").strip()
    clean_group = (worpgroep or "").strip()
    if not (clean_code.isdigit() and GROUP_PATTERN.match(clean_group)):
        return clean_code

    if len(clean_group) >= 2:
        # Standard 4-digit shorthand (e.g. group=72 + code=0051 -> 72051).
        if SHORT_CODE_PATTERN.match(clean_code):
            return f"{clean_group}{clean_code[-3:]}"

        # Fix truncated/misaligned prefixes seen in extracted tables
        # (e.g. group=723 + code=23101 should be 723101).
        if len(clean_code) >= 5 and not clean_code.startswith(clean_group):
            return f"{clean_group}{clean_code[-3:]}"

    return clean_code


def _drop_leading_token(text: str, token: str) -> str:
    clean = (text or "").strip()
    if not clean or not token:
        return clean
    pattern = re.compile(rf"^\s*{re.escape(token)}\b[\s\-:,/]*", re.IGNORECASE)
    return pattern.sub("", clean).strip()


def _sanitize_name(name: str, worpgroep: str, code: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        return ""
    if code:
        cleaned = re.sub(rf"\b{re.escape(code)}\b", "", cleaned).strip()
    # In some merged cells the first code digits leak into the name.
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    trailing_group = re.search(r"\s(\d{1,2})$", cleaned)
    if trailing_group and worpgroep and GROUP_PATTERN.match(worpgroep):
        cleaned = cleaned[: trailing_group.start()].strip()
    return cleaned


def _likely_layout_note(text: str) -> bool:
    lowered = text.lower().strip()
    if not lowered:
        return True
    if lowered.startswith("- "):
        return True
    if "\\\\" in lowered or ".rvt" in lowered or "t:\\" in lowered:
        return True
    return False


def _bbox_distance(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    dx = max(bx0 - ax1, ax0 - bx1, 0.0)
    dy = max(by0 - ay1, ay0 - by1, 0.0)
    return (dx * dx + dy * dy) ** 0.5


def _bbox_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(1e-6, (ax1 - ax0) * (ay1 - ay0))
    area_b = max(1e-6, (bx1 - bx0) * (by1 - by0))
    return inter / (area_a + area_b - inter)


def _bbox_center(bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    return ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)


def _expand_bbox(bbox: tuple[float, float, float, float], pad: float) -> tuple[float, float, float, float]:
    return (bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad)


def _bbox_contains(container: tuple[float, float, float, float], other: tuple[float, float, float, float]) -> bool:
    return (
        container[0] <= other[0]
        and container[1] <= other[1]
        and container[2] >= other[2]
        and container[3] >= other[3]
    )


def _rect_to_polygon(rect_bbox: tuple[float, float, float, float]) -> list[list[float]]:
    x0, y0, x1, y1 = rect_bbox
    return [[_round(x0), _round(y0)], [_round(x1), _round(y0)], [_round(x1), _round(y1)], [_round(x0), _round(y1)]]


def _normalize_polygon(polygon: list[list[float]], width: float, height: float) -> list[list[float]]:
    return [[_round(pt[0] / width, 6), _round(pt[1] / height, 6)] for pt in polygon]


def _new_storage_object(
    storage_id: str,
    bbox: tuple[float, float, float, float],
    page_width: float,
    page_height: float,
    storage_type: str,
) -> dict[str, Any]:
    polygon = _rect_to_polygon(bbox)
    return {
        "storage_id": storage_id,
        "storage_type": storage_type,
        "bbox": bbox,
        "polygon": polygon,
        "polygon_normalized": _normalize_polygon(polygon, page_width, page_height),
        "centroid": [_round((bbox[0] + bbox[2]) / 2.0), _round((bbox[1] + bbox[3]) / 2.0)],
        "width": _round(bbox[2] - bbox[0]),
        "height": _round(bbox[3] - bbox[1]),
        "product_group_label": None,
        "nearby_product_codes": [],
        "nearby_product_code_labels": [],
        "nearby_layout_references": [],
        "table_product_matches": [],
        "adjacent_storage_ids": [],
        "opposite_storage_ids": [],
        "zone": None,
    }


def _extract_words(page: fitz.Page) -> list[Word]:
    words: list[Word] = []
    for raw in page.get_text("words"):
        text = str(raw[4]).strip()
        if not text:
            continue
        words.append(
            Word(
                text=text,
                bbox=(float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])),
                block_no=int(raw[5]),
                line_no=int(raw[6]),
                word_no=int(raw[7]),
            )
        )
    return words


def _extract_line_labels(page: fitz.Page) -> list[LineLabel]:
    labels: list[LineLabel] = []
    text_dict = page.get_text("dict")
    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = [span for span in line.get("spans", []) if str(span.get("text", "")).strip()]
            if not spans:
                continue
            text = " ".join(str(span.get("text", "")).strip() for span in spans).strip()
            if not text:
                continue
            x0 = min(float(span["bbox"][0]) for span in spans)
            y0 = min(float(span["bbox"][1]) for span in spans)
            x1 = max(float(span["bbox"][2]) for span in spans)
            y1 = max(float(span["bbox"][3]) for span in spans)
            labels.append(LineLabel(text=text, bbox=(x0, y0, x1, y1)))
    return labels


def _detect_table_top(words: list[Word], page_height: float) -> float:
    markers = {"warenindeling", "weggroep", "wegcode", "naam", "locatie"}
    marker_ys = [word.bbox[1] for word in words if word.text.lower() in markers]
    if marker_ys:
        return max(0.0, min(marker_ys) - 10.0)

    bin_size = max(8.0, page_height / 120.0)
    bins: dict[int, int] = {}
    for word in words:
        bucket = int(word.cy / bin_size)
        bins[bucket] = bins.get(bucket, 0) + 1
    if bins:
        # Use dense text rows in lower half as a fallback table signal.
        dense_rows = sorted(bins.items(), key=lambda item: item[1], reverse=True)[:8]
        candidates = [bucket * bin_size for bucket, _ in dense_rows if bucket * bin_size >= page_height * 0.45]
        if candidates:
            return max(0.0, min(candidates) - 8.0)
    return page_height * 0.62


def _detect_plan_bounds(
    words: list[Word], page_width: float, table_top: float
) -> tuple[float, float, float, float]:
    metadata_markers = {
        "projectnummer:",
        "onderwerp:",
        "fase:",
        "status:",
        "formaat:",
        "versie:",
        "opdrachtgever:",
    }
    metadata_x = [word.bbox[0] for word in words if word.bbox[1] <= table_top and word.text.lower() in metadata_markers]
    if metadata_x:
        x_max = max(0.0, min(metadata_x) - 10.0)
    else:
        x_max = page_width * 0.84
    return (0.0, 0.0, x_max, table_top)


def _dedupe_rectangles(candidates: list[tuple[float, float, float, float]]) -> list[tuple[float, float, float, float]]:
    deduped: list[tuple[float, float, float, float]] = []
    for rect in sorted(candidates, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), reverse=True):
        rect_area = max(1e-6, (rect[2] - rect[0]) * (rect[3] - rect[1]))
        skip = False
        for keep in deduped:
            if _bbox_overlap(rect, keep) > 0.92:
                skip = True
                break
            if _bbox_contains(keep, rect):
                keep_area = max(1e-6, (keep[2] - keep[0]) * (keep[3] - keep[1]))
                if rect_area / keep_area < 0.42:
                    skip = True
                    break
        if skip:
            continue
        deduped.append(rect)
    return deduped


def _detect_storage_rectangles(
    page: fitz.Page,
    plan_bounds: tuple[float, float, float, float],
    page_width: float,
    page_height: float,
) -> list[dict[str, Any]]:
    x_min, y_min, x_max, y_max = plan_bounds
    candidates: list[tuple[float, float, float, float]] = []
    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        if rect is None:
            continue
        bbox = (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
        if not _bbox_contains(plan_bounds, bbox):
            continue

        width = bbox[2] - bbox[0]
        height = bbox[3] - bbox[1]
        area = width * height
        if width < 10 or height < 10:
            continue
        if area < 220:
            continue
        if area > page_width * page_height * 0.08:
            continue
        ratio = max(width / max(height, 1e-6), height / max(width, 1e-6))
        if ratio > 45:
            continue
        if bbox[1] < y_min or bbox[3] > y_max:
            continue
        if bbox[0] < x_min or bbox[2] > x_max:
            continue
        candidates.append(bbox)

    shelves: list[dict[str, Any]] = []
    for idx, bbox in enumerate(_dedupe_rectangles(candidates), start=1):
        shelves.append(_new_storage_object(f"S{idx:03d}", bbox, page_width, page_height, "detected_fixture"))
    return shelves


def _find_table_header_index(clean_rows: list[list[str]]) -> int:
    for idx, row in enumerate(clean_rows[:6]):
        lowered = " ".join(row).lower()
        if any(marker in lowered for marker in ("worpgroep", "orpgroep", "worpcode", "metrage")):
            return idx
    return 0


def _clean_table_rows(rows: list[list[str]]) -> list[list[str]]:
    return [[(cell or "").strip() for cell in row] for row in rows if any((cell or "").strip() for cell in row)]


def _serialize_detected_table(
    table_index: int,
    table: Any,
    clean_rows: list[list[str]],
    table_top: float,
) -> dict[str, Any]:
    bbox = getattr(table, "bbox", [0.0, 0.0, 0.0, 0.0])
    y0 = float(bbox[1]) if bbox else 0.0
    row_count = len(clean_rows)
    column_count = max((len(row) for row in clean_rows), default=0)
    classification = "warenindeling" if _looks_like_warenindeling_table(clean_rows, y0, table_top) else "generic"
    return {
        "table_id": f"T{table_index:03d}",
        "classification": classification,
        "bbox": [_round(float(value)) for value in bbox],
        "region": "table_region" if y0 >= table_top else "plan_region",
        "row_count": row_count,
        "column_count": column_count,
        "header_row": clean_rows[0] if clean_rows else [],
        "rows": clean_rows,
    }


def _best_value(current: str, candidate: str) -> str:
    if not candidate:
        return current
    if not current:
        return candidate
    return candidate if len(candidate) > len(current) else current


def _entry_score(entry: dict[str, Any]) -> int:
    score = 0
    if entry.get("product_name"):
        score += 3
    if entry.get("metrage"):
        score += 2
    if entry.get("worpgroep"):
        score += 2
    if entry.get("icm_assortimentsgroep") or entry.get("icm_toebehoren"):
        score += 1
    return score


def _generate_code_aliases(worpgroep: str, product_code: str) -> list[str]:
    aliases: set[str] = set()
    clean_group = (worpgroep or "").strip()
    clean_code = (product_code or "").strip()
    if clean_code:
        aliases.add(clean_code)
    if clean_group.isdigit() and clean_code.isdigit() and len(clean_group) >= 2 and len(clean_code) >= 4:
        aliases.add(f"{clean_group}{clean_code[-3:]}")
    return sorted(aliases)


def _merge_entries(entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, dict[str, Any]]]:
    by_code: dict[str, dict[str, Any]] = {}
    for entry in entries:
        code = entry.get("product_code", "")
        if not code:
            continue
        existing = by_code.get(code)
        if existing is None:
            by_code[code] = entry
            continue

        if _entry_score(entry) > _entry_score(existing):
            best = dict(existing)
            best.update(entry)
            best["raw_row"] = existing.get("raw_row") or entry.get("raw_row")
            by_code[code] = best
            continue

        existing["product_name"] = _best_value(existing.get("product_name", ""), entry.get("product_name", ""))
        existing["metrage"] = _best_value(existing.get("metrage", ""), entry.get("metrage", ""))
        existing["worpgroep"] = _best_value(existing.get("worpgroep", ""), entry.get("worpgroep", ""))
        existing["icm_assortimentsgroep"] = _best_value(
            existing.get("icm_assortimentsgroep", ""), entry.get("icm_assortimentsgroep", "")
        )
        existing["icm_toebehoren"] = _best_value(existing.get("icm_toebehoren", ""), entry.get("icm_toebehoren", ""))
        existing["icm_assortimentsgroep_codes"] = sorted(
            set(existing.get("icm_assortimentsgroep_codes", [])) | set(entry.get("icm_assortimentsgroep_codes", []))
        )
        existing["icm_toebehoren_codes"] = sorted(
            set(existing.get("icm_toebehoren_codes", [])) | set(entry.get("icm_toebehoren_codes", []))
        )

    merged_entries = list(by_code.values())
    for entry in merged_entries:
        entry["product_code_aliases"] = _generate_code_aliases(entry.get("worpgroep", ""), entry.get("product_code", ""))
    merged_entries.sort(key=lambda item: (int(item["product_code"]) if item["product_code"].isdigit() else 10**9))
    code_to_name = {code: entry.get("product_name", "") for code, entry in by_code.items() if entry.get("product_name")}
    return merged_entries, code_to_name, by_code


def _parse_table_rows(rows: list[list[str]]) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, dict[str, Any]]]:
    clean_rows = _clean_table_rows(rows)
    if not clean_rows:
        return [], {}, {}

    header_idx = _find_table_header_index(clean_rows)
    header = [cell.lower() for cell in clean_rows[header_idx]]

    def _find_idx(*markers: str) -> int | None:
        for idx, cell in enumerate(header):
            if any(marker in cell for marker in markers):
                return idx
        return None

    group_idx = _find_idx("worpgroep", "orpgroep", "group")
    name_idx = _find_idx("naam", "name")
    code_idx = _find_idx("worpcode", "code")
    metrage_idx = _find_idx("metrage")
    icm_assort_idx = _find_idx("assort")
    icm_toebehoren_idx = _find_idx("toebehoren")

    parsed_entries: list[dict[str, Any]] = []
    for row in clean_rows[header_idx + 1 :]:
        lowered = " ".join(row).lower()
        if "warenindeling" in lowered:
            continue
        if lowered.strip() in {"-", ""}:
            continue

        worpgroep = row[group_idx].strip() if group_idx is not None and group_idx < len(row) else ""
        name_cell = row[name_idx].strip() if name_idx is not None and name_idx < len(row) else ""
        code_cell = row[code_idx].strip() if code_idx is not None and code_idx < len(row) else ""
        metrage_cell = row[metrage_idx].strip() if metrage_idx is not None and metrage_idx < len(row) else ""
        icm_assort = row[icm_assort_idx].strip() if icm_assort_idx is not None and icm_assort_idx < len(row) else ""
        icm_toebehoren = (
            row[icm_toebehoren_idx].strip() if icm_toebehoren_idx is not None and icm_toebehoren_idx < len(row) else ""
        )

        code_raw = _extract_first_code(code_cell) or _extract_first_code(name_cell) or _extract_first_code(" ".join(row))
        if not code_raw:
            continue
        product_code = _normalize_table_code(worpgroep, code_raw)

        product_name = _sanitize_name(name_cell, worpgroep, code_raw)
        if not product_name:
            alpha_cells = [cell for cell in row if ALPHA_PATTERN.search(cell) and "i.c.m" not in cell.lower()]
            if alpha_cells:
                product_name = _sanitize_name(alpha_cells[0], worpgroep, code_raw)

        if not worpgroep and product_name:
            trailing_group = re.search(r"\s(\d{1,3})$", product_name)
            if trailing_group:
                worpgroep = trailing_group.group(1)
                product_name = product_name[: trailing_group.start()].strip()

        metrage = metrage_cell.strip() or code_cell.strip()
        if metrage:
            metrage = _drop_leading_token(metrage, code_raw)
            if worpgroep:
                metrage = _drop_leading_token(metrage, worpgroep)
        if metrage:
            metrage = re.sub(r"\s{2,}", " ", metrage).strip()

        parsed_entries.append(
            {
                "worpgroep": worpgroep,
                "product_code": product_code,
                "product_code_raw": code_raw,
                "product_name": product_name,
                "metrage": metrage,
                "icm_assortimentsgroep": icm_assort,
                "icm_toebehoren": icm_toebehoren,
                "icm_assortimentsgroep_codes": _extract_code_tokens(icm_assort),
                "icm_toebehoren_codes": _extract_code_tokens(icm_toebehoren),
                "raw_row": row,
            }
        )

    return _merge_entries(parsed_entries)


def _fallback_table_from_words(words: list[Word], table_top: float) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, dict[str, Any]]]:
    rows: dict[tuple[int, int], list[Word]] = {}
    for word in words:
        if word.bbox[1] < table_top:
            continue
        key = (word.block_no, word.line_no)
        rows.setdefault(key, []).append(word)

    entries: list[dict[str, Any]] = []
    for row_words in rows.values():
        ordered = sorted(row_words, key=lambda word: (word.bbox[0], word.word_no))
        texts = [word.text for word in ordered]
        row_text = " ".join(texts)
        code = _extract_first_code(row_text)
        if not code:
            continue
        name_tokens = [text for text in texts if not CODE_PATTERN.match(text) and ALPHA_PATTERN.search(text)]
        if not name_tokens:
            continue
        name = " ".join(name_tokens[:10]).strip()
        entries.append(
            {
                "worpgroep": "",
                "product_code": code,
                "product_code_raw": code,
                "product_name": name,
                "metrage": "",
                "icm_assortimentsgroep": "",
                "icm_toebehoren": "",
                "icm_assortimentsgroep_codes": [],
                "icm_toebehoren_codes": [],
                "raw_row": texts,
            }
        )
    return _merge_entries(entries)


def _looks_like_warenindeling_table(rows: list[list[str]], table_y0: float, table_top: float) -> bool:
    if table_y0 < table_top + 70:
        return False
    lowered = " ".join((cell or "").strip().lower() for row in rows[:3] for cell in row)
    if "warenindeling" in lowered and ("worpgroep" in lowered or "orpgroep" in lowered):
        return True
    return "worpcode" in lowered and "metrage" in lowered


def _extract_product_table(
    page: fitz.Page,
    words: list[Word],
    table_top: float,
    *,
    include_generic_tables: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    detected_tables: list[dict[str, Any]] = []

    try:
        table_finder = page.find_tables()
        for table_index, table in enumerate(getattr(table_finder, "tables", []), start=1):
            extracted_rows = table.extract()
            if not extracted_rows:
                continue
            clean_rows = _clean_table_rows(extracted_rows)
            if include_generic_tables and clean_rows:
                detected_tables.append(_serialize_detected_table(table_index, table, clean_rows, table_top))
            if not _looks_like_warenindeling_table(extracted_rows, float(table.bbox[1]), table_top):
                continue
            parsed_entries, _, _ = _parse_table_rows(extracted_rows)
            entries.extend(parsed_entries)
    except Exception:
        pass

    if len(entries) < 20:
        fallback_entries, _, _ = _fallback_table_from_words(words, table_top)
        entries.extend(fallback_entries)

    merged_entries, code_to_name, by_code = _merge_entries(entries)
    lookup = dict(by_code)
    for entry in merged_entries:
        for alias in entry.get("product_code_aliases", []):
            lookup.setdefault(alias, entry)
            if entry.get("product_name"):
                code_to_name.setdefault(alias, entry["product_name"])
    return merged_entries, code_to_name, lookup, detected_tables


def _detect_anchors(
    labels: list[LineLabel],
    table_top: float,
    plan_bounds: tuple[float, float, float, float],
    page_width: float,
    page_height: float,
) -> list[dict[str, Any]]:
    anchors: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    _, _, plan_x_max, _ = plan_bounds
    for label in labels:
        if label.bbox[1] > table_top:
            continue
        if label.bbox[0] > plan_x_max:
            continue
        width = label.bbox[2] - label.bbox[0]
        height = label.bbox[3] - label.bbox[1]
        if height > 70 and width < 20:
            continue
        if _likely_layout_note(label.text):
            continue
        lowered = label.text.lower()
        for anchor_type, keywords in ANCHOR_KEYWORDS.items():
            if anchor_type == "door":
                matched = bool(re.search(r"\b(deur|door)\b", lowered))
            elif anchor_type == "payment":
                matched = bool(re.search(r"(pin\s*/\s*cash)|\bpin\b|\bcash\b", lowered))
            elif anchor_type == "scan_go":
                matched = bool(re.search(r"scan\s*&?\s*go", lowered))
            elif anchor_type == "checkout":
                matched = bool(re.search(r"\bkassa(?:meter)?\b|\bcheckout\b|\bcashier\b", lowered))
            elif anchor_type == "service":
                matched = bool(re.search(r"\bservice\b", lowered))
            else:
                matched = any(keyword in lowered for keyword in keywords)
            if matched:
                center = _bbox_center(label.bbox)
                key = (anchor_type, int(center[0]), int(center[1]))
                if key in seen:
                    continue
                seen.add(key)
                anchors.append(
                    {
                        "anchor_type": anchor_type,
                        "label": label.text,
                        "bbox": [_round(value) for value in label.bbox],
                        "center": [_round(center[0]), _round(center[1])],
                        "center_normalized": [_round(center[0] / page_width, 6), _round(center[1] / page_height, 6)],
                    }
                )
                break
    deduped: list[dict[str, Any]] = []
    seen_text_keys: set[tuple[str, str]] = set()
    for anchor in anchors:
        text_key = (anchor["anchor_type"], anchor["label"].strip().lower())
        if text_key in seen_text_keys:
            continue
        seen_text_keys.add(text_key)
        deduped.append(anchor)
    return deduped


def _find_table_entry_for_code(code: str, table_entries_by_code: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    direct = table_entries_by_code.get(code)
    if direct is not None:
        return direct
    for candidate_code, entry in table_entries_by_code.items():
        if candidate_code.endswith(code):
            return entry
    return None


def _add_inferred_storage_objects(
    shelves: list[dict[str, Any]],
    words: list[Word],
    labels: list[LineLabel],
    table_top: float,
    plan_bounds: tuple[float, float, float, float],
    page_width: float,
    page_height: float,
) -> list[dict[str, Any]]:
    _, _, plan_x_max, _ = plan_bounds
    plan_code_words = [
        word
        for word in words
        if word.bbox[3] <= table_top + 3.0 and CODE_PATTERN.match(word.text) and word.text not in LAYOUT_REFERENCE_CODE_META
    ]
    inferred: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    assigned_codes = {code for shelf in shelves for code in shelf.get("nearby_product_codes", [])}
    next_idx = len(shelves) + 1

    for word in sorted(plan_code_words, key=lambda item: (item.bbox[1], item.bbox[0])):
        key = (word.text, int(word.cx // 20), int(word.cy // 20))
        if key in seen:
            continue
        seen.add(key)
        if word.text in assigned_codes:
            continue
        if word.bbox[0] > plan_x_max:
            continue
        if any(_bbox_distance(word.bbox, shelf["bbox"]) <= 10.0 for shelf in shelves + inferred):
            continue
        x0, y0, x1, y1 = _expand_bbox(word.bbox, 10.0)
        nearby_labels = [
            label
            for label in labels
            if label.bbox[3] <= table_top
            and not _likely_layout_note(label.text)
            and ALPHA_PATTERN.search(label.text)
            and _bbox_distance(word.bbox, label.bbox) <= 24.0
        ]
        if nearby_labels:
            best = min(nearby_labels, key=lambda item: _bbox_distance(word.bbox, item.bbox))
            x0 = min(x0, best.bbox[0] - 4.0)
            y0 = min(y0, best.bbox[1] - 3.0)
            x1 = max(x1, best.bbox[2] + 4.0)
            y1 = max(y1, best.bbox[3] + 3.0)

        bbox = (max(0.0, x0), max(0.0, y0), min(page_width, x1), min(page_height, y1))
        if (bbox[2] - bbox[0]) < 8.0 or (bbox[3] - bbox[1]) < 8.0:
            continue
        if any(_bbox_overlap(bbox, shelf["bbox"]) > 0.45 for shelf in shelves + inferred):
            continue

        inferred.append(_new_storage_object(f"S{next_idx:03d}", bbox, page_width, page_height, "inferred_from_label"))
        next_idx += 1
        if len(inferred) >= 40:
            break

    return shelves + inferred


def _attach_labels_to_shelves(
    shelves: list[dict[str, Any]],
    words: list[Word],
    labels: list[LineLabel],
    code_to_name: dict[str, str],
    table_entries_by_code: dict[str, dict[str, Any]],
    table_top: float,
) -> list[dict[str, Any]]:
    plan_words = [word for word in words if word.bbox[3] <= table_top + 3.0]
    code_words = [word for word in plan_words if CODE_PATTERN.match(word.text)]
    text_labels = [label for label in labels if label.bbox[3] <= table_top and ALPHA_PATTERN.search(label.text)]

    for shelf in shelves:
        bbox = shelf["bbox"]
        expanded = _expand_bbox(bbox, 28.0)
        nearby_code_words: list[tuple[float, Word]] = []
        for word in code_words:
            if _bbox_distance(expanded, word.bbox) > 16.0 and _bbox_overlap(expanded, word.bbox) == 0.0:
                continue
            distance = _bbox_distance(bbox, word.bbox)
            nearby_code_words.append((distance, word))
        nearby_code_words.sort(key=lambda item: item[0])

        seen_codes: set[str] = set()
        code_labels: list[dict[str, Any]] = []
        for distance, word in nearby_code_words:
            if word.text in seen_codes:
                continue
            seen_codes.add(word.text)
            code_labels.append(
                {
                    "product_code": word.text,
                    "bbox": [_round(value) for value in word.bbox],
                    "distance_to_storage": _round(distance),
                }
            )
            if len(code_labels) >= 6:
                break
        product_code_labels: list[dict[str, Any]] = []
        layout_references: list[dict[str, Any]] = []
        for item in code_labels:
            code = item["product_code"]
            if code in LAYOUT_REFERENCE_CODE_META:
                meta = LAYOUT_REFERENCE_CODE_META[code]
                layout_references.append(
                    {
                        "code": code,
                        "type": meta.get("type", "layout_reference"),
                        "semantic_role": meta.get("semantic_role", ""),
                        "bbox": item["bbox"],
                        "distance_to_storage": item["distance_to_storage"],
                    }
                )
            else:
                product_code_labels.append(item)

        shelf["nearby_product_codes"] = [item["product_code"] for item in product_code_labels]
        shelf["nearby_product_code_labels"] = product_code_labels
        shelf["nearby_layout_references"] = layout_references
        shelf["table_product_matches"] = []
        for code in shelf["nearby_product_codes"]:
            table_entry = _find_table_entry_for_code(code, table_entries_by_code)
            if table_entry:
                shelf["table_product_matches"].append(
                    {
                        "product_code": table_entry.get("product_code", code),
                        "product_name": table_entry.get("product_name", ""),
                        "worpgroep": table_entry.get("worpgroep", ""),
                        "metrage": table_entry.get("metrage", ""),
                        "icm_assortimentsgroep": table_entry.get("icm_assortimentsgroep", ""),
                        "icm_toebehoren": table_entry.get("icm_toebehoren", ""),
                    }
                )

        nearby_labels: list[tuple[float, LineLabel]] = []
        for label in text_labels:
            lowered = label.text.lower()
            if lowered in IGNORE_LABEL_KEYWORDS or CODE_PATTERN.match(label.text):
                continue
            distance = _bbox_distance(bbox, label.bbox)
            if distance > 36.0:
                continue
            nearby_labels.append((distance, label))
        nearby_labels.sort(key=lambda item: item[0])
        if nearby_labels:
            shelf["product_group_label"] = nearby_labels[0][1].text.strip()

        if not shelf["product_group_label"] and shelf["nearby_product_codes"]:
            for code in shelf["nearby_product_codes"]:
                mapped_name = code_to_name.get(code)
                if not mapped_name:
                    table_entry = _find_table_entry_for_code(code, table_entries_by_code)
                    mapped_name = table_entry.get("product_name", "") if table_entry else ""
                if mapped_name:
                    shelf["product_group_label"] = mapped_name
                    break

    return shelves


def _filter_storage_objects(shelves: list[dict[str, Any]]) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for shelf in shelves:
        area = max(0.0, (shelf["bbox"][2] - shelf["bbox"][0]) * (shelf["bbox"][3] - shelf["bbox"][1]))
        if (
            shelf.get("nearby_product_codes")
            or shelf.get("nearby_layout_references")
            or shelf.get("product_group_label")
            or area >= 1200.0
        ):
            filtered.append(shelf)
    if len(filtered) >= 20:
        return filtered
    return shelves


def _is_opposite(
    bbox_a: tuple[float, float, float, float],
    bbox_b: tuple[float, float, float, float],
    min_gap: float,
    max_gap: float,
) -> bool:
    a_width = bbox_a[2] - bbox_a[0]
    a_height = bbox_a[3] - bbox_a[1]
    b_width = bbox_b[2] - bbox_b[0]
    b_height = bbox_b[3] - bbox_b[1]

    a_horizontal = a_width >= a_height
    b_horizontal = b_width >= b_height
    if a_horizontal != b_horizontal:
        return False

    if a_horizontal:
        overlap = max(0.0, min(bbox_a[2], bbox_b[2]) - max(bbox_a[0], bbox_b[0]))
        overlap_ratio = overlap / max(1e-6, min(a_width, b_width))
        gap = min(abs(bbox_b[1] - bbox_a[3]), abs(bbox_a[1] - bbox_b[3]))
        return overlap_ratio >= 0.4 and min_gap <= gap <= max_gap

    overlap = max(0.0, min(bbox_a[3], bbox_b[3]) - max(bbox_a[1], bbox_b[1]))
    overlap_ratio = overlap / max(1e-6, min(a_height, b_height))
    gap = min(abs(bbox_b[0] - bbox_a[2]), abs(bbox_a[0] - bbox_b[2]))
    return overlap_ratio >= 0.4 and min_gap <= gap <= max_gap


def _compute_relationships(
    shelves: list[dict[str, Any]],
    adjacency_threshold: float,
    opposite_min_gap: float,
    opposite_max_gap: float,
) -> None:
    shapes = {shelf["storage_id"]: box(*shelf["bbox"]) for shelf in shelves}
    for idx, left in enumerate(shelves):
        left_shape = shapes[left["storage_id"]]
        for right in shelves[idx + 1 :]:
            right_shape = shapes[right["storage_id"]]
            distance = float(left_shape.distance(right_shape))
            if distance <= adjacency_threshold:
                left["adjacent_storage_ids"].append(right["storage_id"])
                right["adjacent_storage_ids"].append(left["storage_id"])
                continue
            if _is_opposite(left["bbox"], right["bbox"], opposite_min_gap, opposite_max_gap):
                left["opposite_storage_ids"].append(right["storage_id"])
                right["opposite_storage_ids"].append(left["storage_id"])

    for shelf in shelves:
        shelf["adjacent_storage_ids"] = sorted(set(shelf["adjacent_storage_ids"]))
        shelf["opposite_storage_ids"] = sorted(set(shelf["opposite_storage_ids"]))


def _layout_bounds(
    shelves: list[dict[str, Any]],
    default_width: float,
    default_height: float,
) -> tuple[float, float, float, float]:
    if not shelves:
        return (0.0, 0.0, default_width, default_height)
    x0 = min(shelf["bbox"][0] for shelf in shelves)
    y0 = min(shelf["bbox"][1] for shelf in shelves)
    x1 = max(shelf["bbox"][2] for shelf in shelves)
    y1 = max(shelf["bbox"][3] for shelf in shelves)
    return (x0, y0, x1, y1)


def _front_side(bounds: tuple[float, float, float, float], entrance: tuple[float, float] | None) -> str:
    if entrance is None:
        return "top"
    x0, y0, x1, y1 = bounds
    ex, ey = entrance
    distances = {
        "left": abs(ex - x0),
        "right": abs(x1 - ex),
        "top": abs(ey - y0),
        "bottom": abs(y1 - ey),
    }
    return min(distances, key=distances.get)


def _zone_bucket(value: float) -> str:
    if value < 1.0 / 3.0:
        return "left"
    if value > 2.0 / 3.0:
        return "right"
    return "center"


def _depth_bucket(
    side: str,
    center_x: float,
    center_y: float,
    bounds: tuple[float, float, float, float],
) -> str:
    x0, y0, x1, y1 = bounds
    width = max(1e-6, x1 - x0)
    height = max(1e-6, y1 - y0)
    if side == "left":
        depth = (center_x - x0) / width
    elif side == "right":
        depth = (x1 - center_x) / width
    elif side == "bottom":
        depth = (y1 - center_y) / height
    else:
        depth = (center_y - y0) / height
    if depth < 1.0 / 3.0:
        return "front"
    if depth > 2.0 / 3.0:
        return "rear"
    return "middle"


def _assign_zones(shelves: list[dict[str, Any]], anchors: list[dict[str, Any]], bounds: tuple[float, float, float, float]) -> None:
    entrance_anchor = next((anchor for anchor in anchors if anchor["anchor_type"] == "entrance"), None)
    entrance_point = tuple(entrance_anchor["center"]) if entrance_anchor else None
    front = _front_side(bounds, entrance_point)
    x0, y0, x1, y1 = bounds
    width = max(1e-6, x1 - x0)

    for shelf in shelves:
        cx, cy = shelf["centroid"]
        lateral = _zone_bucket((cx - x0) / width)
        depth = _depth_bucket(front, cx, cy, bounds)
        if entrance_anchor:
            shelf["zone"] = f"{depth}-{lateral}"
        else:
            shelf["zone"] = f"{depth}-{lateral} (estimated)"


def _cluster_words_by_y(words: list[Word], tolerance: float = 2.4) -> list[list[Word]]:
    clusters: list[dict[str, Any]] = []
    for word in sorted(words, key=lambda item: (item.cy, item.bbox[0])):
        if clusters and abs(word.cy - clusters[-1]["y"]) <= tolerance:
            clusters[-1]["words"].append(word)
            ws = clusters[-1]["words"]
            clusters[-1]["y"] = sum(w.cy for w in ws) / len(ws)
        else:
            clusters.append({"y": word.cy, "words": [word]})
    return [cluster["words"] for cluster in clusters]


def _normalize_metadata_key(raw_key: str) -> str:
    normalized = re.sub(r"[^a-z]", "", raw_key.lower())
    for candidate, mapped in METADATA_KEY_MAP.items():
        if normalized.startswith(candidate):
            return mapped
    return ""


def _extract_title_block_metadata(words: list[Word], table_top: float, page_width: float) -> dict[str, Any]:
    region_words = [word for word in words if word.bbox[0] >= page_width * 0.78 and word.bbox[1] >= table_top - 20]
    if not region_words:
        return {}

    rows = _cluster_words_by_y(region_words, tolerance=2.6)
    line_records: list[dict[str, Any]] = []
    metadata_fields: dict[str, str] = {}
    unresolved_keys: list[tuple[str, float, float]] = []

    for row_words in rows:
        ordered = sorted(row_words, key=lambda item: item.bbox[0])
        row_text = " ".join(word.text for word in ordered).strip()
        if not row_text:
            continue
        line_records.append(
            {
                "text": row_text,
                "x0": _round(min(word.bbox[0] for word in ordered)),
                "y0": _round(min(word.bbox[1] for word in ordered)),
            }
        )

        key_positions = [idx for idx, word in enumerate(ordered) if ":" in word.text]
        if not key_positions:
            continue

        for key_idx_pos, word_idx in enumerate(key_positions):
            key_word = ordered[word_idx]
            raw_key = key_word.text.split(":", 1)[0]
            mapped_key = _normalize_metadata_key(raw_key)
            if not mapped_key:
                continue
            next_key_x = ordered[key_positions[key_idx_pos + 1]].bbox[0] if key_idx_pos + 1 < len(key_positions) else None

            value_words = []
            for candidate in ordered[word_idx + 1 :]:
                if ":" in candidate.text:
                    break
                if next_key_x is not None and candidate.bbox[0] >= next_key_x:
                    break
                value_words.append(candidate.text)
            value = " ".join(value_words).strip()
            if value:
                metadata_fields[mapped_key] = value
            else:
                unresolved_keys.append((mapped_key, key_word.cy, key_word.bbox[0]))

    # Resolve keys whose values are rendered on separate nearby rows.
    for mapped_key, key_y, key_x in unresolved_keys:
        if metadata_fields.get(mapped_key):
            continue
        candidates: list[tuple[float, str]] = []
        for row in line_records:
            text = row["text"]
            if ":" in text:
                continue
            if abs(row["y0"] - key_y) > 28:
                continue
            if row["x0"] < key_x:
                continue
            if _likely_layout_note(text):
                continue
            candidates.append((abs(row["y0"] - key_y), text))
        if candidates:
            candidates.sort(key=lambda item: item[0])
            metadata_fields[mapped_key] = candidates[0][1]

    all_text = " ".join(record["text"] for record in line_records)
    dates = sorted(set(DATE_PATTERN.findall(all_text)))
    if dates:
        metadata_fields["dates"] = dates
        metadata_fields.setdefault("drawing_date", dates[0])

    # Common address / client snippets from title block.
    address_lines = [record["text"] for record in line_records if any(token in record["text"] for token in ("Apeldoorn", "Adelaarslaan"))]
    if address_lines:
        metadata_fields["address_lines"] = address_lines

    if line_records:
        metadata_fields["title_block_lines"] = [record["text"] for record in line_records]

    return metadata_fields


def _build_product_records(
    shelves: list[dict[str, Any]],
    code_to_name: dict[str, str],
    table_entries_by_code: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    products_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    table_fields = (
        "worpgroep",
        "metrage",
        "icm_assortimentsgroep",
        "icm_toebehoren",
        "icm_assortimentsgroep_codes",
        "icm_toebehoren_codes",
    )

    for shelf in shelves:
        code_labels_by_code = {item["product_code"]: item for item in shelf.get("nearby_product_code_labels", [])}
        for drawing_code in shelf.get("nearby_product_codes", []):
            if drawing_code in LAYOUT_REFERENCE_CODE_META:
                continue

            table_entry = _find_table_entry_for_code(drawing_code, table_entries_by_code)
            canonical_code = table_entry.get("product_code", drawing_code) if table_entry else drawing_code
            if canonical_code in LAYOUT_REFERENCE_CODE_META:
                continue

            mapped_name = table_entry.get("product_name", "") if table_entry else code_to_name.get(canonical_code, "")
            if not mapped_name:
                mapped_name = code_to_name.get(drawing_code, "")
            if not mapped_name:
                mapped_name = shelf.get("product_group_label") or ""

            sources = {"drawing_label"}
            if table_entry:
                sources.add("table")

            code_label = code_labels_by_code.get(drawing_code, {})
            candidate = {
                "storage_id": shelf["storage_id"],
                "product_code": canonical_code,
                "product_name": mapped_name,
                "worpgroep": table_entry.get("worpgroep", "") if table_entry else "",
                "metrage": table_entry.get("metrage", "") if table_entry else "",
                "icm_assortimentsgroep": table_entry.get("icm_assortimentsgroep", "") if table_entry else "",
                "icm_toebehoren": table_entry.get("icm_toebehoren", "") if table_entry else "",
                "icm_assortimentsgroep_codes": table_entry.get("icm_assortimentsgroep_codes", []) if table_entry else [],
                "icm_toebehoren_codes": table_entry.get("icm_toebehoren_codes", []) if table_entry else [],
                "source": "table" if table_entry else "drawing_label",
                "sources": sorted(sources),
                "label_bbox": code_label.get("bbox"),
            }
            key = (candidate["storage_id"], candidate["product_code"])
            existing = products_by_key.get(key)
            if existing is None:
                products_by_key[key] = candidate
                continue

            merged_sources = set(existing.get("sources", [])) | sources
            existing["sources"] = sorted(merged_sources)
            existing["source"] = "table" if "table" in merged_sources else "drawing_label"

            existing_has_table = "table" in set(existing.get("sources", []))
            candidate_has_table = table_entry is not None

            if candidate_has_table and candidate.get("product_name"):
                existing["product_name"] = candidate["product_name"]
            elif not existing.get("product_name") and candidate.get("product_name"):
                existing["product_name"] = candidate["product_name"]

            if candidate_has_table:
                for field in table_fields:
                    existing[field] = candidate[field]
            else:
                for field in table_fields:
                    if not existing.get(field):
                        existing[field] = candidate[field]

            existing["icm_assortimentsgroep_codes"] = sorted(
                set(existing.get("icm_assortimentsgroep_codes", [])) | set(candidate.get("icm_assortimentsgroep_codes", []))
            )
            existing["icm_toebehoren_codes"] = sorted(
                set(existing.get("icm_toebehoren_codes", [])) | set(candidate.get("icm_toebehoren_codes", []))
            )
            if not existing.get("label_bbox") and candidate.get("label_bbox"):
                existing["label_bbox"] = candidate["label_bbox"]
            if not existing.get("product_name") and not candidate_has_table and not existing_has_table:
                existing["product_name"] = shelf.get("product_group_label") or ""

    products = list(products_by_key.values())
    products.sort(
        key=lambda item: (
            item.get("storage_id", ""),
            int(item["product_code"]) if str(item.get("product_code", "")).isdigit() else 10**9,
        )
    )
    return products


def _build_layout_labels(
    shelves: list[dict[str, Any]],
    page_width: float,
    page_height: float,
) -> list[dict[str, Any]]:
    labels: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, int]] = set()
    for shelf in shelves:
        for ref in shelf.get("nearby_layout_references", []):
            bbox = ref.get("bbox") or []
            if len(bbox) == 4:
                center_x = _round((bbox[0] + bbox[2]) / 2.0)
                center_y = _round((bbox[1] + bbox[3]) / 2.0)
            else:
                center_x, center_y = shelf.get("centroid", [0.0, 0.0])
            key = (shelf["storage_id"], ref.get("code", ""), int(center_x), int(center_y))
            if key in seen:
                continue
            seen.add(key)
            labels.append(
                {
                    "storage_id": shelf["storage_id"],
                    "code": ref.get("code", ""),
                    "type": ref.get("type", "layout_reference"),
                    "semantic_role": ref.get("semantic_role", ""),
                    "bbox": bbox,
                    "center": [center_x, center_y],
                    "center_normalized": [_round(center_x / page_width, 6), _round(center_y / page_height, 6)],
                    "distance_to_storage": ref.get("distance_to_storage"),
                    "zone": shelf.get("zone"),
                }
            )
    labels.sort(
        key=lambda item: (
            int(item.get("code", "999999")) if str(item.get("code", "")).isdigit() else 10**9,
            item.get("storage_id", ""),
        )
    )
    return labels


def _build_virtual_fixtures(
    anchors: list[dict[str, Any]],
    table_entries_by_code: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    checkout_anchors = [anchor for anchor in anchors if anchor.get("anchor_type") == "checkout"]
    kassameter_anchor = next(
        (anchor for anchor in checkout_anchors if "kassameter" in anchor.get("label", "").lower()),
        None,
    )
    if kassameter_anchor is None:
        kassameter_anchor = next(
            (anchor for anchor in checkout_anchors if "kassa" in anchor.get("label", "").lower()),
            None,
        )
    if kassameter_anchor is None:
        return []

    table_entry = _find_table_entry_for_code(KASSAMETER_PRODUCT_CODE, table_entries_by_code)
    return [
        {
            "fixture_id": "VF001",
            "type": "kassameter",
            "product_code": KASSAMETER_PRODUCT_CODE,
            "product_name": table_entry.get("product_name", "") if table_entry else "",
            "worpgroep": table_entry.get("worpgroep", "") if table_entry else "",
            "metrage": table_entry.get("metrage", "") if table_entry else "",
            "anchor_ref": kassameter_anchor.get("label", ""),
            "anchor_type": kassameter_anchor.get("anchor_type", ""),
            "anchor_center": kassameter_anchor.get("center"),
            "anchor_center_normalized": kassameter_anchor.get("center_normalized"),
        }
    ]


def _clean_shelf_for_output(shelf: dict[str, Any]) -> dict[str, Any]:
    return {
        "storage_id": shelf["storage_id"],
        "storage_type": shelf.get("storage_type", "detected_fixture"),
        "polygon": shelf["polygon"],
        "polygon_normalized": shelf["polygon_normalized"],
        "centroid": shelf["centroid"],
        "zone": shelf["zone"],
        "product_group_label": shelf["product_group_label"],
        "nearby_product_codes": shelf["nearby_product_codes"],
        "nearby_product_code_labels": shelf["nearby_product_code_labels"],
        "nearby_layout_references": shelf.get("nearby_layout_references", []),
        "table_product_matches": shelf.get("table_product_matches", []),
        "adjacent_storage_ids": shelf["adjacent_storage_ids"],
        "opposite_storage_ids": shelf["opposite_storage_ids"],
    }


def extract_store_layout(
    input_pdf: str | Path,
    *,
    store_id: str | None = None,
    page_number: int = 1,
    adjacency_threshold: float = 14.0,
    opposite_min_gap: float = 10.0,
    opposite_max_gap: float = 140.0,
    include_generic_tables: bool = False,
) -> dict[str, Any]:
    pdf_path = Path(input_pdf)
    if not pdf_path.exists():
        raise FileNotFoundError(f"Input PDF not found: {pdf_path}")

    document = fitz.open(str(pdf_path))
    if page_number < 1 or page_number > document.page_count:
        raise ValueError(f"Page number must be between 1 and {document.page_count}, got {page_number}")

    page = document[page_number - 1]
    page_width = float(page.rect.width)
    page_height = float(page.rect.height)

    words = _extract_words(page)
    labels = _extract_line_labels(page)
    table_top = _detect_table_top(words, page_height)
    plan_bounds = _detect_plan_bounds(words, page_width, table_top)

    shelves = _detect_storage_rectangles(page, plan_bounds, page_width, page_height)
    product_table_entries, code_to_name, table_entries_by_code, detected_tables = _extract_product_table(
        page,
        words,
        table_top,
        include_generic_tables=include_generic_tables,
    )
    shelves = _attach_labels_to_shelves(shelves, words, labels, code_to_name, table_entries_by_code, table_top)
    shelves = _add_inferred_storage_objects(shelves, words, labels, table_top, plan_bounds, page_width, page_height)
    shelves = _attach_labels_to_shelves(shelves, words, labels, code_to_name, table_entries_by_code, table_top)
    shelves = _filter_storage_objects(shelves)
    anchors = _detect_anchors(labels, table_top, plan_bounds, page_width, page_height)
    _compute_relationships(shelves, adjacency_threshold, opposite_min_gap, opposite_max_gap)
    bounds = _layout_bounds(shelves, page_width, table_top)
    _assign_zones(shelves, anchors, bounds)
    products = _build_product_records(shelves, code_to_name, table_entries_by_code)
    layout_labels = _build_layout_labels(shelves, page_width, page_height)
    virtual_fixtures = _build_virtual_fixtures(anchors, table_entries_by_code)
    mapped_codes = {item["product_code"] for item in products if item.get("product_code")}
    unmapped_table_entries = []
    for entry in product_table_entries:
        aliases = entry.get("product_code_aliases", []) or [entry.get("product_code", "")]
        if not any(alias in mapped_codes for alias in aliases):
            unmapped_table_entries.append(entry)
    drawing_metadata = _extract_title_block_metadata(words, table_top, page_width)
    pdf_metadata = {key: value for key, value in (document.metadata or {}).items() if value}
    if pdf_metadata:
        drawing_metadata["pdf_metadata"] = pdf_metadata

    output = {
        "store_id": store_id or pdf_path.stem,
        "source_pdf": str(pdf_path),
        "page_number": page_number,
        "page_size": {"width": _round(page_width), "height": _round(page_height)},
        "layout_bounds": {
            "x0": _round(bounds[0]),
            "y0": _round(bounds[1]),
            "x1": _round(bounds[2]),
            "y1": _round(bounds[3]),
        },
        "table_top_y": _round(table_top),
        "drawing_metadata": drawing_metadata,
        "anchors": anchors,
        "storage_objects": [_clean_shelf_for_output(shelf) for shelf in shelves],
        "layout_labels": layout_labels,
        "virtual_fixtures": virtual_fixtures,
        "products": products,
        "product_table": product_table_entries,
        "unmapped_product_table_entries": unmapped_table_entries,
    }
    if include_generic_tables:
        output["detected_tables"] = detected_tables

    document.close()
    return output


def write_extraction_json(data: dict[str, Any], output_path: str | Path) -> Path:
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return target
