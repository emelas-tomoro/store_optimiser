# store-optimiser

Deployable floor-plan extraction pipeline for store layouts.  
It produces structured JSON containing:

- Storage objects (shelves/areas) with polygons
- Product codes/names linked to those objects
- Object adjacency/opposite relationships
- Zone assignment per object (`front/middle/rear` + `left/center/right`)
- Major anchor points detected from labels (entrance, checkout, etc.)

## Documentation

- Technical architecture and extraction logic: `docs/ARCHITECTURE.md`
- Pipeline flow diagram: `docs/ARCHITECTURE.md` (`Pipeline Diagram` section)

## Tech stack

- `uv` for Python dependency and environment management
- Docker for containerized deployment
- Makefile for repeatable commands
- `PyMuPDF` + `Shapely` for PDF geometry/text extraction and spatial relationships

## Quick start (local)

```bash
make sync
make extract \
  INPUT="docs/7969_Apeldoorn_Plattegrond_Warenindeling DEF.pdf" \
  OUTPUT="output/7969_apeldoorn_layout.json" \
  STORE_ID="7969_apeldoorn"
```

To also export all detected page tables:

```bash
make extract EXTRA_ARGS="--include-generic-tables"
```

## Quick start (Docker)

```bash
make docker-build
make docker-extract \
  INPUT="docs/7969_Apeldoorn_Plattegrond_Warenindeling DEF.pdf" \
  OUTPUT="output/7969_apeldoorn_layout.json" \
  STORE_ID="7969_apeldoorn"
```

The Docker target mounts:

- `./docs` -> `/app/docs` (read-only input)
- `./output` -> `/app/output` (JSON output)

## CLI usage

```bash
uv run store-plan-extractor --input <plan.pdf> --output <result.json> [options]
```

Options:

- `--store-id`: logical store id override
- `--page`: 1-based page number (default: `1`)
- `--adjacency-threshold`: max distance for adjacency relation
- `--opposite-min-gap`: min distance for opposite relation
- `--opposite-max-gap`: max distance for opposite relation
- `--include-generic-tables`: include all detected page tables in `detected_tables`

## Output schema (high level)

Top-level fields in output JSON:

- `store_id`
- `source_pdf`
- `page_number`
- `page_size`
- `layout_bounds`
- `table_top_y`
- `drawing_metadata` (title block + PDF metadata)
- `anchors`
- `storage_objects`
- `layout_labels` (non-product numeric layout references like section anchors)
- `virtual_fixtures` (anchor-linked fixtures without explicit shelf polygons)
- `products`
- `product_table`
- `unmapped_product_table_entries`
- `detected_tables` (optional; only when `--include-generic-tables` is enabled)

## Notes

- The parser is heuristic and designed for CAD-like retail layout PDFs.
- Shelf/object segmentation quality depends on source drawing conventions.
- For plans with no text anchors (for example no explicit entrance label), zone assignment is marked as estimated.
- Results are deterministic for the same PDF + parameters, but can vary across drawing conventions or noisy exports.
