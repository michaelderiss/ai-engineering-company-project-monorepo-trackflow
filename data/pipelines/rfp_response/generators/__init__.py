"""One generator agent per TrackFlow department (BRIEFING §2.1)."""

from __future__ import annotations

from typing import Any, Callable

from data.pipelines.rfp_response.generators import lastmile, reverse, warehouse

Generator = Callable[..., dict[str, Any]]

GENERATORS: dict[str, Generator] = {
    warehouse.DEPARTMENT_ID: warehouse.generate,
    lastmile.DEPARTMENT_ID: lastmile.generate,
    reverse.DEPARTMENT_ID: reverse.generate,
}
