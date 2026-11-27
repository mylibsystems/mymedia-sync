"""Free-space monitoring of the disks the run writes to (shown in the UI, aborts the run when one is full)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DiskInfo:
    label: str
    path: str
    free: int
    total: int
    low: bool


class SpaceWatch:
    """targets: (label, path) pairs. Paths on the same filesystem are reported once, under joined labels."""

    def __init__(self, targets: list[tuple[str, Path]], min_free: int):
        self.min_free = max(0, int(min_free))
        self.targets: list[tuple[str, Path]] = []
        by_dev: dict[int, int] = {}
        for label, path in targets:
            try:
                dev = os.stat(path).st_dev
            except OSError:
                continue
            if dev in by_dev:
                i = by_dev[dev]
                old, p = self.targets[i]
                if label not in old.split("+"):
                    self.targets[i] = (f"{old}+{label}", p)
                continue
            by_dev[dev] = len(self.targets)
            self.targets.append((label, Path(path)))

    def sample(self) -> list[DiskInfo]:
        out = []
        for label, path in self.targets:
            try:
                v = os.statvfs(path)
            except OSError:
                continue
            free, total = v.f_bavail * v.f_frsize, v.f_blocks * v.f_frsize
            out.append(DiskInfo(label, str(path), free, total, self.min_free > 0 and free < self.min_free))
        return out
