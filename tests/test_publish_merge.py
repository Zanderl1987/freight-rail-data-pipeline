from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from freight_rail_pipeline.publish_merge import merge_with_published


def _write(path: Path, rows: list[dict]) -> Path:
    pd.DataFrame(rows).to_parquet(path, index=False)
    return path


def _merge(tmp_path: Path, table: str, export: list[dict], published: list[dict]) -> pd.DataFrame:
    export_path = _write(tmp_path / f"{table}.parquet", export)
    published_path = _write(tmp_path / "published.parquet", published)
    kept, total = merge_with_published(export_path, published_path, table)
    merged = pd.read_parquet(export_path)
    assert total == len(merged)
    assert kept == len(merged) - len(export)
    return merged


def _indicator(series: str, value: float, ingested: str, raw: str = "{}") -> dict:
    return {
        "external_id": f"{series}_2026-08-01",
        "indicator": series,
        "value": value,
        "raw_record": raw,
        "ingested_at": pd.Timestamp(ingested, tz="UTC"),
    }


def test_keeps_published_rows_the_export_no_longer_has(tmp_path: Path) -> None:
    # BTS dropped a series from its dataset; the published history stays.
    merged = _merge(
        tmp_path,
        "freight_indicators",
        export=[_indicator("rail cars", 1.0, "2026-12-11")],
        published=[
            _indicator("rail cars", 1.0, "2026-08-25"),
            _indicator("port truck speed", 30.0, "2026-08-25"),
        ],
    )
    assert sorted(merged.indicator) == ["port truck speed", "rail cars"]


def test_same_record_fetched_again_is_not_published_twice(tmp_path: Path) -> None:
    # Only the fetch time and the raw JSON's formatting differ.
    row = {"origin": "IL", "destination": "TX", "cars": 120}
    merged = _merge(
        tmp_path,
        "rail_carloadings",
        export=[
            {
                **row,
                "raw_record": '{"b":1,"a":2}',
                "ingested_at": pd.Timestamp("2026-12-11", tz="UTC"),
            }
        ],
        published=[
            {
                **row,
                "raw_record": '{"a":2,"b":1}',
                "ingested_at": pd.Timestamp("2026-08-25", tz="UTC"),
            }
        ],
    )
    assert len(merged) == 1
    assert merged.ingested_at.iloc[0] == pd.Timestamp("2026-12-11", tz="UTC")


def test_revised_indicator_value_replaces_the_published_one(tmp_path: Path) -> None:
    merged = _merge(
        tmp_path,
        "freight_indicators",
        export=[_indicator("rail cars", 2.0, "2026-12-11")],
        published=[_indicator("rail cars", 1.0, "2026-08-25")],
    )
    assert merged.value.tolist() == [2.0]


def test_census_updates_carriers_and_keeps_ones_that_left(tmp_path: Path) -> None:
    merged = _merge(
        tmp_path,
        "motor_carrier_census",
        export=[{"dot_number": "1", "power_units": 95.0}],
        published=[
            {"dot_number": "1", "power_units": 91.0},
            {"dot_number": "2", "power_units": 3.0},
        ],
    )
    assert dict(zip(merged.dot_number, merged.power_units, strict=True)) == {"1": 95.0, "2": 3.0}


def test_grain_week_restated_by_usda_replaces_the_published_value(tmp_path: Path) -> None:
    week = {
        "series": "grain_inspections",
        "location": "N. TEXAS",
        "commodity": "CORN",
        "week_number": 31,
        "raw_record": "{}",
    }
    merged = _merge(
        tmp_path,
        "grain_transport",
        export=[{**week, "value": 36600.0}],
        published=[{**week, "value": 36543.0}, {**week, "week_number": 30, "value": 35000.0}],
    )
    assert sorted(zip(merged.week_number, merged.value, strict=True)) == [
        (30, 35000.0),
        (31, 36600.0),
    ]


def test_column_added_since_last_publish_does_not_duplicate_rows(tmp_path: Path) -> None:
    merged = _merge(
        tmp_path,
        "rail_carloadings",
        export=[{"origin": "IL", "cars": 120, "railroad": "BNSF"}],
        published=[{"origin": "IL", "cars": 120}, {"origin": "OH", "cars": 80}],
    )
    assert sorted(merged.origin) == ["IL", "OH"]
    assert merged.loc[merged.origin == "OH", "railroad"].isna().all()


def test_nothing_to_keep_leaves_the_export_alone(tmp_path: Path) -> None:
    export_path = _write(tmp_path / "t.parquet", [{"origin": "IL", "cars": 120}])
    before = export_path.read_bytes()
    published_path = _write(tmp_path / "published.parquet", [{"origin": "IL", "cars": 120}])
    assert merge_with_published(export_path, published_path, "rail_carloadings") == (0, 1)
    assert export_path.read_bytes() == before


def test_published_column_missing_from_export_raises(tmp_path: Path) -> None:
    export_path = _write(tmp_path / "t.parquet", [{"origin": "IL"}])
    published_path = _write(tmp_path / "published.parquet", [{"origin": "IL", "cars": 120}])
    with pytest.raises(ValueError, match="cars"):
        merge_with_published(export_path, published_path, "rail_carloadings")


def test_merges_across_many_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("freight_rail_pipeline.publish_merge.BATCH_ROWS", 7)
    published = [{"id": i, "v": float(i)} for i in range(50)]
    merged = _merge(tmp_path, "rail_carloadings", export=published[10:40], published=published)
    assert sorted(merged.id) == list(range(50))


def _ship(name: str, tons: float) -> dict:
    return {
        "series": "grain_inspections",
        "location": "COLUMBIA R.",
        "commodity": "BARLEY",
        "snapshot_date": "1983-02-03",
        "value": tons,
        "raw_record": json.dumps({"carrier_name": name, "mt": str(int(tons))}),
    }


def test_ship_the_source_no_longer_lists_stays_published(tmp_path: Path) -> None:
    # Two ships share the port, grain and date; only the raw record tells them
    # apart. USDA no longer lists one: it must not be taken for a revision.
    merged = _merge(
        tmp_path,
        "grain_transport",
        export=[_ship("ORCHID II", 13266.0)],
        published=[_ship("GLORIOUS SPICA", 14885.0), _ship("ORCHID II", 13266.0)],
    )
    assert sorted(merged.value) == [13266.0, 14885.0]


def test_revised_tonnage_of_a_ship_replaces_the_published_one(tmp_path: Path) -> None:
    merged = _merge(
        tmp_path,
        "grain_transport",
        export=[_ship("ORCHID II", 13300.0), _ship("TENOCH", 14419.0)],
        published=[_ship("ORCHID II", 13266.0), _ship("TENOCH", 14419.0)],
    )
    assert sorted(merged.value) == [13300.0, 14419.0]


def test_certificates_that_differ_only_in_tonnage_are_matched_by_count(tmp_path: Path) -> None:
    # A ship can load twice the same day; the copies differ only by tonnage.
    merged = _merge(
        tmp_path,
        "grain_transport",
        export=[_ship("ORCHID II", 591.0)],
        published=[_ship("ORCHID II", 591.0), _ship("ORCHID II", 13266.0)],
    )
    assert sorted(merged.value) == [591.0, 13266.0]


def test_state_dropped_from_a_service_metric_stays_published(tmp_path: Path) -> None:
    # The state lives only in the raw record, and both states report 0 cars.
    def state(code: str) -> dict:
        return {
            "railroad": "BNSF",
            "metric_name": "grain_cars_loaded",
            "metric_value": 0.0,
            "raw_record": json.dumps({"subvariable": code}),
        }

    merged = _merge(
        tmp_path,
        "rail_service_metrics",
        export=[state("VA")],
        published=[state("UT"), state("VA")],
    )
    assert len(merged) == 2


def test_train_dropped_from_a_joint_accident_report_stays_published(tmp_path: Path) -> None:
    def train(joint: str, car: str) -> dict:
        return {
            "external_id": "ABS231128003202311",
            "category": "Derailment",
            "raw_record": json.dumps({"jointcd": joint, "firstcarnumber": car}),
        }

    merged = _merge(
        tmp_path,
        "rail_safety_incidents",
        export=[train("1", "631701")],
        published=[train("1", "631701"), train("3", "728435")],
    )
    assert len(merged) == 2


def test_identical_published_rows_are_kept_as_often_as_the_export_lacks_them(
    tmp_path: Path,
) -> None:
    row = {"origin": "IL", "cars": 120}
    merged = _merge(tmp_path, "rail_carloadings", export=[row], published=[row, row, row])
    assert len(merged) == 3
    merged = _merge(tmp_path, "rail_carloadings", export=[row, row], published=[row])
    assert len(merged) == 2


def test_table_that_needs_raw_fields_raises_without_raw_record(tmp_path: Path) -> None:
    export_path = _write(tmp_path / "t.parquet", [{"railroad": "BNSF"}])
    published_path = _write(tmp_path / "published.parquet", [{"railroad": "BNSF"}])
    with pytest.raises(ValueError, match="raw_record"):
        merge_with_published(export_path, published_path, "rail_service_metrics")


def test_dropped_ship_is_not_covered_by_a_new_ship_of_the_same_tonnage(tmp_path: Path) -> None:
    merged = _merge(
        tmp_path,
        "grain_transport",
        export=[_ship("ORCHID II", 13266.0), _ship("TENOCH", 14885.0)],
        published=[_ship("ORCHID II", 13266.0), _ship("GLORIOUS SPICA", 14885.0)],
    )
    assert len(merged) == 3


def test_dropped_train_is_not_covered_by_a_new_train_alike_in_typed_columns(
    tmp_path: Path,
) -> None:
    def train(joint: str, car: str) -> dict:
        return {
            "external_id": "ABS231128003202311",
            "category": "Derailment",
            "raw_record": json.dumps({"jointcd": joint, "firstcarnumber": car}),
        }

    merged = _merge(
        tmp_path,
        "rail_safety_incidents",
        export=[train("1", "631701"), train("2", "500000")],
        published=[train("1", "631701"), train("3", "728435")],
    )
    assert len(merged) == 3


def test_revised_figure_for_one_state_replaces_only_that_state(tmp_path: Path) -> None:
    def state(code: str, cars: float, week: str) -> dict:
        return {
            "railroad": "BNSF",
            "snapshot_date": week,
            "metric_name": "grain_cars_loaded",
            "metric_value": cars,
            "raw_record": json.dumps({"subvariable": code}),
        }

    merged = _merge(
        tmp_path,
        "rail_service_metrics",
        export=[state("UT", 5.0, "2014-10-17"), state("VA", 0.0, "2014-10-17")],
        published=[state("UT", 0.0, "2014-10-17"), state("VA", 0.0, "2014-10-17")],
    )
    assert sorted(zip(merged.metric_value, merged.raw_record, strict=True)) == [
        (0.0, json.dumps({"subvariable": "VA"})),
        (5.0, json.dumps({"subvariable": "UT"})),
    ]
