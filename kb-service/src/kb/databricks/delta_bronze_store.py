"""Delta-backed replacement for kb.bronze_storage.BronzeStore — append-only
history, which is exactly Delta's shape (unlike the review queue's
update-in-place needs, which went to Lakebase instead).

Takes a `spark` SparkSession via constructor injection rather than
creating one — on real Databricks compute (Job or Model Serving pyfunc),
`spark` is already provided globally; this module never manages its own
session. There is no meaningful way to test this locally even with pyspark
installed: no Java cluster, no Unity Catalog, no Delta runtime config here
— so unlike the other databricks/ modules, this one doesn't get an
installable-and-importable check at all, only the pure row-shaping logic
does.

# ponytail: UNTESTED, more so than the other databricks/ modules — see
# above. Written against documented `spark.sql`/DataFrame/Delta APIs.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from kb.security_validation import IngestionArtifact, ScanResult

_TABLE_DDL_TEMPLATE = """
CREATE TABLE IF NOT EXISTS {table_name} (
    artifact_id STRING,
    filename STRING,
    source STRING,
    policy_tag STRING,
    content STRING,
    verdict STRING,
    stored_at STRING
) USING DELTA
"""


def _row_from_artifact(artifact: IngestionArtifact, result: ScanResult) -> dict[str, Any]:
    return {
        "artifact_id": artifact.artifact_id,
        "filename": artifact.filename,
        "source": artifact.source,
        "policy_tag": result.policy_tag,
        "content": artifact.content.decode("utf-8", errors="replace"),
        "verdict": result.verdict.value,
        "stored_at": datetime.now(timezone.utc).isoformat(),
    }


class DeltaBronzeStore:
    def __init__(self, spark, table_name: str = "kb.bronze.cleared_artifacts"):
        self._spark = spark
        self._table_name = table_name
        self._spark.sql(_TABLE_DDL_TEMPLATE.format(table_name=table_name))

    def append(self, artifact: IngestionArtifact, result: ScanResult) -> None:
        row = _row_from_artifact(artifact, result)
        self._spark.createDataFrame([row]).write.format("delta").mode("append").saveAsTable(self._table_name)

    def read_all(self) -> list[dict[str, Any]]:
        return [row.asDict() for row in self._spark.table(self._table_name).collect()]
