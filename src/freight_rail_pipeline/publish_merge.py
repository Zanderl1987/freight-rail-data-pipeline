"""Merge a freshly exported table with the copy already published on Hugging Face.

The export is rebuilt from the local partition files, and a run overwrites a
partition with whatever the source returns today. When a source shrinks (BTS
drops series from a dataset, a carrier leaves the FMCSA census, USDA trims old
weeks) the export loses rows that are already public, and uploading it alone
would delete that history from the dataset. Found 2026-12-11: a December run
would have removed ~10k freight_indicators rows, 2k grain inspection
certificates and 32k census carriers.

``merge_with_published`` appends to the export every published row the export
does not account for. A published row is accounted for when:

* the export has the same record (its identity: every column except the fetch
  time and the raw JSON, plus the raw fields in ``RAW_KEY_FIELDS``), as many
  times as the published copy has it; or
* its key matches exactly one published row and exactly one export row, so the
  export row is a revision of it (a newer value for the same week, an updated
  carrier).

The key is a natural key for some tables (``KEY_COLUMNS``) and otherwise the
identity minus the values a source restates (``VALUE_COLUMNS``). A key shared by
several rows is not a record: USDA publishes one row per ship certificate and
several ships load the same grain at the same port the same day. Those rows are
matched by identity only, so a ship the source no longer lists stays published.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

# Columns that never identify a record: when it was fetched, and the source's
# raw JSON, whose key order and formatting vary between runs.
NON_IDENTITY_COLUMNS = frozenset({"ingested_at", "raw_record"})
RAW_COLUMN = "raw_record"

# Tables with a natural key.
KEY_COLUMNS: dict[str, tuple[str, ...]] = {
    "motor_carrier_census": ("dot_number",),
    "freight_indicators": ("external_id",),
}

# Tables keyed on every identity column except these measured values, which
# the source revises in place (USDA restates recent weeks).
VALUE_COLUMNS: dict[str, frozenset[str]] = {
    "grain_transport": frozenset({"value"}),
    "rail_service_metrics": frozenset({"metric_value"}),
}

# Fields of the raw JSON that tell records apart where the typed columns don't:
# the ship and certificate of a grain inspection, the state of a USDA rail
# service figure, and the train of a multi-train FRA accident report.
RAW_KEY_FIELDS: dict[str, tuple[str, ...]] = {
    "grain_transport": (
        "carrier_name",
        "cert_date",
        "destination",
        "grade",
        "class",
        "type_carrier",
        "field_office",
        "state",
        "type_shipm",
    ),
    "rail_service_metrics": ("subvariable",),
    "rail_safety_incidents": ("jointcd", "firstcarinitials", "firstcarnumber"),
}

BATCH_ROWS = 500_000


def key_columns(table: str, export_columns: list[str], published_columns: list[str]) -> list[str]:
    """Typed columns of the key that matches a revised record of ``table``."""
    if table in KEY_COLUMNS:
        keys = list(KEY_COLUMNS[table])
        missing = [k for k in keys if k not in export_columns or k not in published_columns]
        if missing:
            raise ValueError(f"{table}: key column(s) {missing} missing from one of the copies")
        return keys
    excluded = VALUE_COLUMNS.get(table, frozenset())
    return [c for c in identity_columns(export_columns, published_columns) if c not in excluded]


def identity_columns(export_columns: list[str], published_columns: list[str]) -> list[str]:
    """Typed columns that identify a record in both copies."""
    # A column added since the last publish is null in every published row, so
    # it can't be part of the identity or no published row would ever match.
    return [c for c in export_columns if c not in NON_IDENTITY_COLUMNS and c in published_columns]


def _raw_fields(raw: pa.ChunkedArray | pa.Array, fields: tuple[str, ...]) -> pd.DataFrame:
    records = []
    for text in raw.to_pylist():
        try:
            record = json.loads(text) if text else {}
        except json.JSONDecodeError:
            record = {}
        records.append(record if isinstance(record, dict) else {})
    return pd.DataFrame(
        {f"raw.{f}": [json.dumps(r.get(f), sort_keys=True) for r in records] for f in fields}
    )


def _row_hashes(
    table: pa.Table, columns: list[str], raw_fields: tuple[str, ...] = ()
) -> np.ndarray:
    frame = table.select(columns).to_pandas()
    if raw_fields:
        frame = pd.concat([frame, _raw_fields(table.column(RAW_COLUMN), raw_fields)], axis=1)
    hashes: np.ndarray = pd.util.hash_pandas_object(frame, index=False).to_numpy()
    return hashes


def _conform(table: pa.Table, schema: pa.Schema) -> pa.Table:
    """Give a published table the export's columns and types."""
    columns = [
        table.column(field.name).cast(field.type)
        if field.name in table.column_names
        else pa.chunked_array([pa.nulls(len(table), field.type)])
        for field in schema
    ]
    return pa.Table.from_arrays(columns, schema=schema)


def _counts_of(values: np.ndarray, uniques: np.ndarray, counts: np.ndarray) -> np.ndarray:
    """How many times each of ``values`` occurs, given np.unique's output."""
    if len(uniques) == 0:
        return np.zeros(len(values), dtype=np.int64)
    pos = np.minimum(np.searchsorted(uniques, values), len(uniques) - 1)
    return np.where(uniques[pos] == values, counts[pos], 0)


def _occurrence(values: np.ndarray) -> np.ndarray:
    """0 for the first row with each value, 1 for the second, and so on."""
    order = np.argsort(values, kind="stable")
    ordered = values[order]
    starts = np.r_[True, ordered[1:] != ordered[:-1]]
    first = np.maximum.accumulate(np.where(starts, np.arange(len(ordered)), 0))
    rank = np.empty(len(values), dtype=np.int64)
    rank[order] = np.arange(len(ordered)) - first
    return rank


def _hash_file(
    pf: pq.ParquetFile,
    schema: pa.Schema,
    keys: list[str],
    ident: list[str],
    raw_fields: tuple[str, ...],
) -> tuple[np.ndarray, np.ndarray]:
    read = sorted(set(keys) | set(ident) | ({RAW_COLUMN} if raw_fields else set()))
    key_parts, ident_parts = [], []
    for batch in pf.iter_batches(BATCH_ROWS, columns=read):
        rows = _conform(pa.Table.from_batches([batch]), pa.schema([schema.field(c) for c in read]))
        key_parts.append(_row_hashes(rows, keys, raw_fields))
        ident_parts.append(_row_hashes(rows, ident, raw_fields))
    empty = [np.empty(0, dtype=np.uint64)]
    return np.concatenate(key_parts or empty), np.concatenate(ident_parts or empty)


def merge_with_published(export_path: Path, published_path: Path, table: str) -> tuple[int, int]:
    """Append to ``export_path`` the published rows it doesn't account for.

    Returns (published rows kept, total rows now in ``export_path``). Reads
    both files in batches and keeps two hashes per row in memory, so tables of
    tens of millions of rows fit. Raises ValueError if the published copy has a
    column the export lacks: dropping it would lose data, so that needs a
    decision by hand.
    """
    raw_fields = RAW_KEY_FIELDS.get(table, ())
    with pq.ParquetFile(published_path) as published, pq.ParquetFile(export_path) as export:
        schema = export.schema_arrow
        published_names = published.schema_arrow.names
        extra = sorted(set(published_names) - set(schema.names))
        if extra:
            raise ValueError(
                f"{table}: the published copy has column(s) {extra} that the export "
                "lacks; merge it by hand"
            )
        if raw_fields and not (RAW_COLUMN in schema.names and RAW_COLUMN in published_names):
            raise ValueError(f"{table}: {RAW_COLUMN} is needed to tell records apart")
        keys = key_columns(table, schema.names, published_names)
        ident = identity_columns(schema.names, published_names)
        export_keys, export_ident = _hash_file(export, schema, keys, ident, raw_fields)
        pub_keys, pub_ident = _hash_file(published, schema, keys, ident, raw_fields)
        export_rows = export.metadata.num_rows

    ek_u, ek_c = np.unique(export_keys, return_counts=True)
    ei_u, ei_c = np.unique(export_ident, return_counts=True)
    pk_u, pk_c = np.unique(pub_keys, return_counts=True)
    pi_u, pi_c = np.unique(pub_ident, return_counts=True)
    del export_keys, export_ident

    revised = (_counts_of(pub_keys, pk_u, pk_c) == 1) & (_counts_of(pub_keys, ek_u, ek_c) == 1)
    surplus = _counts_of(pub_ident, pi_u, pi_c) - _counts_of(pub_ident, ei_u, ei_c)
    keep = ~revised & (_occurrence(pub_ident) < surplus)
    n_kept = int(keep.sum())
    if n_kept == 0:
        return 0, export_rows

    merging = export_path.with_name(export_path.stem + ".merging.parquet")
    with pq.ParquetFile(export_path) as export, pq.ParquetFile(published_path) as published:
        with pq.ParquetWriter(merging, schema, compression="zstd") as writer:
            for batch in export.iter_batches(BATCH_ROWS):
                writer.write_batch(batch)
            start = 0
            for batch in published.iter_batches(BATCH_ROWS):
                mask = keep[start : start + batch.num_rows]
                start += batch.num_rows
                if mask.any():
                    rows = _conform(pa.Table.from_batches([batch]), schema)
                    writer.write_table(rows.filter(pa.array(mask)))
    merging.replace(export_path)
    return n_kept, export_rows + n_kept
