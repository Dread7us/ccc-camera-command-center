"""Small, dependency-free motion evidence shared by Pi and MaixCAM.

Coordinates describe the unrotated detector grid, not an AI object identity.
The exact sampled before/after values are kept with the event, never recomputed
from the current camera frame when somebody opens historical evidence.
"""

def compare_luma(before, after, columns, rows, pixel_delta=24):
    size = columns * rows
    if size < 1 or size > 4096 or len(after) != size:
        raise ValueError("Invalid motion grid")
    after = [max(0, min(255, int(value))) for value in after]
    if before is None or len(before) != size:
        return None
    before = [max(0, min(255, int(value))) for value in before]
    deltas = [now - old for old, now in zip(before, after)]
    ordered = sorted(deltas)
    shift = ordered[size // 2]
    raw = sum(abs(delta) >= pixel_delta for delta in deltas)
    candidates = {i for i, delta in enumerate(deltas)
                  if abs(delta - shift) >= pixel_delta}
    regions, mask = [], []
    # Ignore isolated noisy grid cells. Keep spatially coherent changes.
    while candidates:
        pending = [candidates.pop()]
        component = []
        while pending:
            index = pending.pop()
            component.append(index)
            x, y = index % columns, index // columns
            neighbors = []
            if x: neighbors.append(index - 1)
            if x + 1 < columns: neighbors.append(index + 1)
            if y: neighbors.append(index - columns)
            if y + 1 < rows: neighbors.append(index + columns)
            for neighbor in neighbors:
                if neighbor in candidates:
                    candidates.remove(neighbor)
                    pending.append(neighbor)
        if len(component) < 3:
            continue
        mask.extend(component)
        xs, ys = [i % columns for i in component], [i // columns for i in component]
        regions.append({"x": min(xs) / columns, "y": min(ys) / rows,
                        "w": (max(xs) - min(xs) + 1) / columns,
                        "h": (max(ys) - min(ys) + 1) / rows,
                        "cells": len(component)})
    return {"version": 1, "columns": columns, "rows": rows,
            "before": before, "after": after, "mask": sorted(mask),
            "regions": sorted(regions, key=lambda region: -region["cells"])[:20],
            "changedPercent": round(len(mask) * 100.0 / size, 2),
            "rawChangedPercent": round(raw * 100.0 / size, 2),
            "brightnessShift": shift, "pixelDelta": pixel_delta,
            "lightingCompensated": abs(shift) >= pixel_delta,
            "note": "Saved low-resolution detector samples; amber marks changed areas, not identified objects."}


class MotionGate:
    """One alert per movement episode; rearm only after two quiet samples."""
    def __init__(self):
        self.hits = 0
        self.quiet = 0
        self.latched = False

    def update(self, percent, threshold, required=2):
        if percent < threshold * 0.5:
            self.quiet += 1
            if self.quiet >= 2:
                self.latched = False
            self.hits = 0
        else:
            self.quiet = 0
            self.hits = self.hits + 1 if percent >= threshold else 0
        if not self.latched and self.hits >= required:
            self.latched = True
            self.hits = 0
            return True
        return False
