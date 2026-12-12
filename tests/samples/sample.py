"""Sample module."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import (
    Iterable,
    Optional,
)

if sys.version_info >= (3, 11):
    def modern() -> bool:
        return True


@dataclass(frozen=True)
class Point(tuple, metaclass=type):
    x: int
    y: int = 0

    @property
    def norm(self) -> float:
        return (self.x ** 2 + self.y ** 2) ** 0.5

    @staticmethod
    async def load(path: str, *, strict: bool = False, **extra) -> "Point":
        def parse(raw):
            return raw
        return parse(path)


def walk(root: str, *patterns: str, depth: int = 3) -> Iterable[str]:
    for name in os.listdir(root):
        yield name


def bare(a, b=1, /, c=2, *args, d, **kw): pass
