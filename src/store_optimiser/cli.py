from __future__ import annotations

import argparse
from pathlib import Path

from .extractor import extract_store_layout, write_extraction_json


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="store-plan-extractor",
        description="Extract shelves, product labels, table mappings and coordinates from store floor plan PDFs.",
    )
    parser.add_argument("--input", required=True, help="Path to the input floor plan PDF.")
    parser.add_argument("--output", required=True, help="Path to output JSON file.")
    parser.add_argument("--store-id", default=None, help="Optional store id override.")
    parser.add_argument("--page", type=int, default=1, help="1-based page number to process (default: 1).")
    parser.add_argument(
        "--adjacency-threshold",
        type=float,
        default=14.0,
        help="Max distance (PDF points) for two storage objects to be considered adjacent.",
    )
    parser.add_argument(
        "--opposite-min-gap",
        type=float,
        default=10.0,
        help="Minimum gap (PDF points) for opposite shelf detection.",
    )
    parser.add_argument(
        "--opposite-max-gap",
        type=float,
        default=140.0,
        help="Maximum gap (PDF points) for opposite shelf detection.",
    )
    parser.add_argument(
        "--include-generic-tables",
        action="store_true",
        help="Include all detected page tables as `detected_tables` in the output JSON.",
    )
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    data = extract_store_layout(
        input_pdf=Path(args.input),
        store_id=args.store_id,
        page_number=args.page,
        adjacency_threshold=args.adjacency_threshold,
        opposite_min_gap=args.opposite_min_gap,
        opposite_max_gap=args.opposite_max_gap,
        include_generic_tables=args.include_generic_tables,
    )
    output_path = write_extraction_json(data, Path(args.output))

    storage_count = len(data.get("storage_objects", []))
    product_count = len(data.get("products", []))
    table_count = len(data.get("product_table", []))
    print(f"Wrote {output_path}")
    print(f"storage_objects={storage_count} products={product_count} product_table_rows={table_count}")


if __name__ == "__main__":
    main()
