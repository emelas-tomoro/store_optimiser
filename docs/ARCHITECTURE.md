# Architecture

## Purpose

`store-optimiser` extracts structured layout data from CAD-like store plan PDFs.

The main orchestration function is:

- `extract_store_layout(...)` in `src/store_optimiser/extractor.py`

It returns one JSON document for one page, containing geometry, product mappings, spatial relations, anchors, and metadata.

## Pipeline Overview

### Pipeline Diagram

```mermaid
flowchart LR
    A[Input PDF page] --> B[Extract words, line labels, drawings]
    B --> C[Detect table boundary and plan bounds]
    C --> D[Detect fixture rectangles]
    B --> E[Parse Warenindeling table]
    E --> F[Normalize codes and build aliases]
    D --> G[Attach nearby numeric/text labels]
    F --> G
    G --> H[Reclassify non-product codes 2610/2024/1560]
    H --> I[Infer fixtures from orphan labels]
    I --> J[Detect anchors and title metadata]
    J --> K[Compute adjacency/opposites and zones]
    K --> L[Build products with dedupe and provenance]
    L --> M[Emit output JSON]

    M --> O1[storage_objects]
    M --> O2[products]
    M --> O3[product_table]
    M --> O4[layout_labels]
    M --> O5[virtual_fixtures]
    M --> O6[drawing_metadata]
```

1. Read PDF page and extract primitives

- words via `page.get_text("words")`
- line labels via `page.get_text("dict")`
- drawing primitives via `page.get_drawings()`

2. Detect table boundary and plan bounds

- `table_top_y` is estimated from table header words (`warenindeling`, `worpcode`, etc.) with a dense-text fallback.
- plan bounds are inferred to avoid title-block/metadata areas.

3. Detect storage fixtures

- rectangle candidates are taken from drawing primitives.
- geometric filtering removes tiny/noisy/oversized/non-plan rectangles.
- rectangles are deduplicated and emitted as `storage_objects` with polygon and normalized coordinates.

4. Parse product table (`Warenindeling`)

- primary extraction uses `page.find_tables()`.
- fallback extraction groups table-region words by row.
- rows are parsed to: `worpgroep`, `product_code`, `product_name`, `metrage`, `i.c.m.` fields.
- entries are merged by canonical code and aliases are generated.
- optional generic-table capture (`--include-generic-tables`) stores every detected table in `detected_tables`.

5. Normalize and canonicalize table codes

- canonical value is stored in `product_code`.
- original extracted value is preserved in `product_code_raw`.
- if code formatting is truncated/misaligned, code is normalized from `worpgroep + last 3 digits`.
  Example:
  - `worpgroep=723`, extracted `23101` -> canonical `723101`
  - `worpgroep=224`, extracted `24202` -> canonical `224202`

6. Attach labels to fixtures

- nearby numeric labels become `nearby_product_codes` + `nearby_product_code_labels`.
- nearby text labels can become `product_group_label`.
- `table_product_matches` enriches fixture context from parsed table rows.

7. Reclassify non-product numeric references

- known layout references are excluded from product assignment:
  - `2610` -> `section_anchor`
  - `2024` -> `year_marker`
  - `1560` -> `category_hint`
- these are emitted in:
  - `storage_objects[*].nearby_layout_references`
  - top-level `layout_labels`

8. Infer additional fixtures from orphan labels

- numeric labels not attached to detected rectangles can spawn `inferred_from_label` fixtures.
- these inferred fixtures go through the same label attach/enrichment flow.
- known layout-reference codes are excluded from this inference trigger.

9. Detect anchors and metadata

- anchors are classified from labels: `entrance`, `checkout`, `payment`, `scan_go`, `service`, `door`, etc.
- title-block metadata is extracted from right-side rows (`project_number`, `status`, `version`, dates, address lines, and PDF metadata).

10. Compute spatial relations and zones

- `adjacent_storage_ids` based on geometry distance threshold.
- `opposite_storage_ids` using orientation, overlap, and gap logic.
- `zone` based on layout bounds and detected entrance side:
  - depth: `front` / `middle` / `rear`
  - lateral: `left` / `center` / `right`

11. Build final entities

- `products`: deduplicated per `(storage_id, product_code)`.
- source provenance:
  - `source` (preferred source)
  - `sources` (all contributing sources)
- table-backed values are preferred when both drawing and table evidence exist.
- `virtual_fixtures` adds non-polygon fixtures linked via anchors (currently `kassameter` -> code `100601`).

## Output Model

### Top level

- `store_id`, `source_pdf`, `page_number`
- `page_size`, `layout_bounds`, `table_top_y`
- `drawing_metadata`
- `anchors`
- `storage_objects`
- `layout_labels`
- `virtual_fixtures`
- `products`
- `product_table`
- `unmapped_product_table_entries`
- `detected_tables` (optional, full rows for all detected tables)

### `storage_objects[*]`

- Geometry: `polygon`, `polygon_normalized`, `centroid`
- Classification: `storage_type`, `zone`
- Label context: `product_group_label`, `nearby_product_codes`, `nearby_product_code_labels`
- Layout refs: `nearby_layout_references`
- Table enrichment: `table_product_matches`
- Relations: `adjacent_storage_ids`, `opposite_storage_ids`

### `products[*]`

- Mapping key: `storage_id` + `product_code`
- Semantics: `product_name`, `worpgroep`, `metrage`, `i.c.m.` fields
- Provenance: `source`, `sources`, `label_bbox`

### `product_table[*]`

- canonical code: `product_code`
- raw code: `product_code_raw`
- aliases: `product_code_aliases`
- semantic fields: `worpgroep`, `product_name`, `metrage`, `icm_*`

## Heuristics And Limits

- The parser is heuristic and tuned for CAD-like retail plans with Dutch `Warenindeling` tables.
- Different drawing conventions can change rectangle detection and label proximity behavior.
- OCR/extraction noise may still produce ambiguous mappings in dense regions.
- Zone quality depends on reliable entrance-anchor detection.

## Runtime Interfaces

CLI entrypoint:

- `store-plan-extractor` in `src/store_optimiser/cli.py`

Main options:

- `--input`, `--output`, `--store-id`, `--page`
- `--adjacency-threshold`
- `--opposite-min-gap`
- `--opposite-max-gap`
- `--include-generic-tables`

Automation:

- local: `make extract`
- docker: `make docker-extract`
