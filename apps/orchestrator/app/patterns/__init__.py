"""Pattern detection package: episodes, clustering, matching, service.

This package turns telemetry rollups into awareness episodes. Detection is
read-only and deterministic: rerunning it over the same window produces the
same ``dedupe_key`` values, so persistence can upsert instead of duplicate.
"""
