"""Layout assertions shared by the dashboard tests."""

from typing import Any


def assert_panels_do_not_overlap(panels: list[dict[str, Any]]) -> None:
    """Fail on the first panel whose gridPos shares a cell with an earlier one.

    Grafana repacks overlapping panels on load rather than rejecting them, so
    an overlap ships as a silently rearranged dashboard.
    """
    occupied: set[tuple[int, int]] = set()
    for panel in panels:
        pos = panel["gridPos"]
        cells = {
            (x, y)
            for x in range(pos["x"], pos["x"] + pos["w"])
            for y in range(pos["y"], pos["y"] + pos["h"])
        }
        assert not occupied & cells, panel["title"]
        occupied |= cells
