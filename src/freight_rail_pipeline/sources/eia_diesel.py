from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any

import requests
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential_jitter

from ..config import PipelineConfig
from ..models import FreightIndicator
from ..models.normalizer import DataNormalizer
from .base import BaseSource, SourceResult, retry_if_transient

log = logging.getLogger(__name__)

# EIA Open Data API v2 -- no. 2 diesel (ULSD) prices, the dominant trucking
# and rail fuel cost input. Two routes are fetched and merged into the
# freight_indicators table so diesel prices across BTS and EIA land in one
# queryable series:
#   - petroleum/pri/gnd  weekly retail pump prices by PADD region (product
#     EPD2D, process PTE "Retail Sales"), $/gal
#   - petroleum/pri/spt  daily spot FOB prices for ultra-low-sulfur no 2
#     diesel (series EER_EPD2DXL0_PF4_*), $/gal
# Requires a free EIA_API_KEY. Without it the source validates with a warning
# and fetches nothing, mirroring the FRED key-gating pattern.
# Verified live 2026-09-16: duoarea codes R10/R20/R30/R40/R50 map to PADD
# districts on the retail route; spot series EER_EPD2DXL0_PF4_RGC_DPG etc.
EIA_BASE = "https://api.eia.gov/v2"
EIA_PAGE_SIZE = 5000
REQUEST_INTERVAL = 0.25

# Weekly retail no 2 diesel (on-highway) pump price by region.
RETAIL_PRODUCT = "EPD2D"  # No 2 Diesel
RETAIL_PROCESS = "PTE"    # Retail Sales
RETAIL_DUOAREAS: dict[str, str] = {
    "NUS": "U.S. National Average",
    "R10": "East Coast (PADD 1)",
    "R20": "Midwest (PADD 2)",
    "R30": "Gulf Coast (PADD 3)",
    "R40": "Rocky Mountain (PADD 4)",
    "R50": "West Coast (PADD 5)",
}

# Daily spot FOB ULSD diesel prices by market.
SPOT_SERIES: dict[str, str] = {
    "EER_EPD2DXL0_PF4_Y35NY_DPG": "Ultra-Low Sulfur Diesel, NY Harbor",
    "EER_EPD2DXL0_PF4_RGC_DPG": "Ultra-Low Sulfur Diesel, Gulf Coast",
    "EER_EPD2DC_PF4_Y05LA_DPG": "Ultra-Low Sulfur Diesel, Los Angeles",
}


class EIADieselSource(BaseSource):
    def __init__(self, config: PipelineConfig) -> None:
        super().__init__(config)
        self.api_key = (config.eia_api_key or "").strip()

    @property
    def name(self) -> str:
        return "eia_diesel"

    def validate(self) -> list[str]:
        warnings: list[str] = []
        if not self.api_key:
            warnings.append(
                "EIA requires an API key (EIA_API_KEY) -- free/instant at "
                "eia.gov/opendata/register.php; no diesel prices collected until set"
            )
        return warnings

    def fetch(
        self, snapshot_date: date | None = None, **kwargs: Any
    ) -> SourceResult[FreightIndicator]:
        if not self.api_key:
            self.log.warning("EIA_API_KEY not set; skipping EIA diesel collection")
            return SourceResult(
                records=[],
                source_name=self.name,
                record_count=0,
                success=True,
                metadata={"skipped": "EIA_API_KEY not set"},
            )

        self.log.info("Fetching EIA diesel prices (retail by PADD + spot by market)...")
        raw_results: list[dict[str, Any]] = []
        try:
            raw_results.extend(self._fetch_retail(snapshot_date))
            time.sleep(REQUEST_INTERVAL)
            raw_results.extend(self._fetch_spot(snapshot_date))
        except Exception as exc:
            self.log.warning("Failed to fetch some EIA diesel series: %s", exc)

        normalizer = DataNormalizer()
        normalized: list[FreightIndicator] = []
        for raw in raw_results:
            record = normalizer.normalize_freight_indicator(raw)
            if record is not None:
                normalized.append(record)

        return SourceResult(
            records=normalized,
            source_name=self.name,
            record_count=len(normalized),
            metadata={
                "retail_series": len(RETAIL_DUOAREAS),
                "spot_series": len(SPOT_SERIES),
                "raw_count": len(raw_results),
                "snapshot_date": str(snapshot_date or date.today()),
            },
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=2, max=30, jitter=2),
        before_sleep=before_sleep_log(log, logging.WARNING),
        reraise=True,
        retry=retry_if_transient,
    )
    def _fetch_retail(self, snapshot_date: date | None = None) -> list[dict[str, Any]]:
        params = {
            "api_key": self.api_key,
            "data[0]": "value",
            "frequency": "weekly",
            "sort[0][column]": "period",
            "sort[0][direction]": "asc",
            "facets[duoarea][]": list(RETAIL_DUOAREAS.keys()),
            "facets[product][]": RETAIL_PRODUCT,
            "facets[process][]": RETAIL_PROCESS,
        }

        raw = self._get(f"{EIA_BASE}/petroleum/pri/gnd/data/", params)
        return self._to_freight_indicators(
            raw,
            "EIA Retail No 2 Diesel Price",
            RETAIL_DUOAREAS,
            "weekly",
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential_jitter(initial=2, max=30, jitter=2),
        before_sleep=before_sleep_log(log, logging.WARNING),
        reraise=True,
        retry=retry_if_transient,
    )
    def _fetch_spot(self, snapshot_date: date | None = None) -> list[dict[str, Any]]:
        params = {
            "api_key": self.api_key,
            "data[0]": "value",
            "frequency": "daily",
            "sort[0][column]": "period",
            "sort[0][direction]": "asc",
            "facets[series][]": list(SPOT_SERIES.keys()),
        }

        raw = self._get(f"{EIA_BASE}/petroleum/pri/spt/data/", params)
        return self._to_freight_indicators(
            raw,
            "EIA Spot ULSD Diesel Price",
            SPOT_SERIES,
            "daily",
        )

    def _get(self, url: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        all_rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            page_params = {**params, "offset": str(offset), "length": str(EIA_PAGE_SIZE)}
            resp = requests.get(
                url, params=page_params, timeout=self.config.request_timeout_seconds
            )
            resp.raise_for_status()
            data = resp.json().get("response", {}).get("data", [])
            all_rows.extend(data)
            if len(data) < EIA_PAGE_SIZE:
                break
            offset += EIA_PAGE_SIZE
            time.sleep(REQUEST_INTERVAL)
            if len(all_rows) > 250_000:
                self.log.warning("EIA pagination exceeded 250k rows; stopping")
                break
        return all_rows

    def _to_freight_indicators(
        self,
        raw_rows: list[dict[str, Any]],
        indicator_prefix: str,
        labels: dict[str, str],
        frequency: str,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in raw_rows:
            period = row.get("period")
            value = row.get("value")
            if not period or value in (None, ""):
                continue
            series = row.get("series") or row.get("series_id") or ""
            area = row.get("duoarea") or ""
            market = ""
            if series in labels:
                market = labels[series]
            elif area in labels:
                market = labels[area]

            try:
                float(value)
            except (TypeError, ValueError):
                continue

            out.append(
                {
                    "id": f"EIA_{series}_{period}",
                    "indicator": f"{indicator_prefix} ({frequency})",
                    "date": period,
                    "value1": value,
                    "measure1": market or area or series,
                    "measure2": None,
                    "units": row.get("units", "$/gal"),
                    "source": "EIA",
                }
            )
        return out
