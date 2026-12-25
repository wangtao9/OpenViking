# Copyright (c) 2026 Beijing Volcano Engine Co., Ltd.
# SPDX-License-Identifier: AGPL-3.0
"""Directory tree engine configuration."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class TreeConfig(BaseModel):
    engine: Literal["fs", "auto"] = Field(default="fs", description="Directory tree engine")
    indexed_prefixes: list[str] = Field(
        default_factory=list,
        description="Resource subtrees with a complete context index, eligible for indexed tree",
    )
    max_records: int = Field(
        default=10000,
        ge=1,
        description="Maximum number of records to retrieve for one indexed tree",
    )

    @field_validator("indexed_prefixes")
    @classmethod
    def _normalize_prefixes(cls, prefixes: list[str]) -> list[str]:
        normalized = [prefix.rstrip("/") for prefix in prefixes]
        for prefix in normalized:
            if not prefix.startswith("viking://resources/"):
                raise ValueError("indexed tree prefixes must be resource subtrees")
        return normalized
