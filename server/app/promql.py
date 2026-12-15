"""Bounded instant and range queries against the enrolled Prometheus-compatible API."""

import math
from typing import Annotated, ClassVar

from pydantic import Field, StringConstraints, model_validator

from .connector_schemas import Args
from .service_reads import ReadAccount, ReadService, invalid_response

Timestamp = Annotated[int, Field(strict=True, ge=0, le=253402300799, description="Unix time in seconds.")]
MAX_SAMPLES = 360


class PromQL(Args):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
    limit: int = Field(default=10, ge=1, le=50, strict=True, description="Maximum returned series.")


class InstantQuery(PromQL):
    time: Timestamp | None = None


class RangeQuery(PromQL):
    start: Timestamp
    end: Timestamp
    step: int = Field(ge=1, le=604800, strict=True, description="Seconds between samples. At most 360 points per series.")

    @model_validator(mode="after")
    def bounded_window(self):
        span = self.end - self.start
        if not 0 <= span <= 604800 or span // self.step >= MAX_SAMPLES:
            raise ValueError("Choose up to seven days and at most 360 points per series.")
        return self


def _sample(pair):
    if (not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) not in (int, float)
            or not math.isfinite(pair[0]) or not isinstance(pair[1], str) or not 1 <= len(pair[1]) <= 64):
        raise invalid_response()
    return pair


def _histogram(pair):
    if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[1], dict):
        raise invalid_response()
    stamp, histogram = pair
    count = _sample([stamp, histogram.get("count")])[1]
    total = _sample([stamp, histogram.get("sum")])[1]
    buckets = histogram.get("buckets", [])
    if not isinstance(buckets, list) or len(buckets) > 512:
        raise invalid_response()
    for bucket in buckets:
        if (not isinstance(bucket, list) or len(bucket) != 4 or type(bucket[0]) is not int
                or not 0 <= bucket[0] <= 3 or not all(isinstance(s, str) and 0 < len(s) <= 64 for s in bucket[1:])):
            raise invalid_response()
    return [stamp, {"count": count, "sum": total, "buckets": buckets}]


def _series(row, matrix, account):
    if not isinstance(row, dict) or not isinstance(row.get("metric"), dict):
        raise invalid_response()
    labels = row["metric"]
    account.check_output(list(labels))
    if not all(isinstance(value, str) for value in labels.values()):
        raise invalid_response()
    if not matrix:
        if "histogram" in row and "value" not in row:
            return {"metric": labels, "histogram": _histogram(row["histogram"])}
        return {"metric": labels, "value": _sample(row.get("value"))}
    points, histograms = row.get("values", []), row.get("histograms", [])
    if (not isinstance(points, list) or not isinstance(histograms, list)
            or not 1 <= len(points) + len(histograms) <= MAX_SAMPLES):
        raise invalid_response()
    series = {"metric": labels, "values": [_sample(pair) for pair in points]}
    if histograms:
        series["histograms"] = [_histogram(pair) for pair in histograms]
    return series


class Prometheus(ReadService):
    provider = "prometheus"
    title = "Prometheus"
    operations: ClassVar = {
        "query": (InstantQuery, "Evaluate a PromQL expression now or at a Unix timestamp. Check partial and truncated."),
        "query_range": (RangeQuery, "Read PromQL time series for a bounded window. Times and step are in seconds."),
    }
    probe = ("query", {"query": "vector(1)", "limit": 1})

    def check_result(self, result: dict, account: ReadAccount) -> None:
        # result_type is a closed enumeration, not free provider text.
        account.check_output(result["result"])

    async def read(self, operation: str, args: dict, account: ReadAccount) -> dict:
        limit = args["limit"]
        params = {key: value for key, value in args.items() if value is not None}
        # Fetch one extra series so a provider-side cap does not look like a complete answer.
        params.update(limit=limit + 1, timeout="10s")
        response = await self.request("GET", f"/api/v1/{operation}", account=account, params=params)
        packet = response.data
        if not isinstance(packet, dict) or packet.get("status") != "success" or not isinstance(packet.get("data"), dict):
            raise invalid_response()
        data = packet["data"]
        kind, values = data.get("resultType"), data.get("result")
        if not isinstance(values, list) or (operation == "query_range" and kind != "matrix"):
            raise invalid_response()
        truncated = False
        if kind in ("scalar", "string"):
            result = _sample(values)
        elif kind in ("vector", "matrix"):
            result = [_series(item, kind == "matrix", account) for item in values[:limit]]
            truncated = len(values) > limit
        else:
            raise invalid_response()
        return {"result_type": kind, "result": result, "truncated": truncated,
                "partial": bool(packet.get("isPartial") or packet.get("warnings"))}


class VictoriaMetrics(Prometheus):
    provider = "victoriametrics"
    title = "VictoriaMetrics"
