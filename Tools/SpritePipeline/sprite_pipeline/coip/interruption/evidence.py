"""Integer input shared by the native COIP observer and offline numeric replay."""
from __future__ import annotations

from typing import Annotated

from pydantic import Field, StrictInt, model_validator

from ..contracts import Contract

MAX_FRAMES = 64
MAX_POSES = 64
Index = Annotated[StrictInt, Field(ge=0, lt=MAX_POSES)]
Coordinate = Annotated[StrictInt, Field(ge=0, le=16_384_000)]


class Evidence(Contract):
    """One registered scene. Coordinates and distances are thousandths of a pixel.

    Each admitted row contains candidate *indices*. Equal working-edge coordinates
    can belong to different RGBA templates. An empty row costs one fault.
    """

    position_mpx: tuple[Coordinate, ...] = Field(min_length=2, max_length=MAX_POSES)
    admitted: tuple[tuple[Index, ...], ...] = Field(min_length=2, max_length=MAX_FRAMES)
    hand_mpx: tuple[Coordinate | None, ...]
    gap_mpx: tuple[Coordinate | None, ...]

    @model_validator(mode="after")
    def check(self):
        pos = self.position_mpx
        if pos[0] >= pos[-1] or any(x > y for x, y in zip(pos, pos[1:])):
            raise ValueError("需要单向、非零行程的工作部件")
        if len(self.admitted) != len(self.hand_mpx) or len(self.admitted) != len(self.gap_mpx):
            raise ValueError("观测时间轴不一致")
        for row in self.admitted:
            if len(set(row)) != len(row) or any(k >= len(pos) for k in row):
                raise ValueError("候选编号无效或重复")
        if any(h is None and g is not None for h, g in zip(self.hand_mpx, self.gap_mpx)):
            raise ValueError("缺少手部观测时不能提供间距")
        return self

    @property
    def progress(self) -> tuple[int, ...]:
        return tuple(x - self.position_mpx[0] for x in self.position_mpx)

    @property
    def threshold(self) -> int:
        return (self.progress[-1] + 1) // 2


class AnalysisLimit(Exception):
    """Do not report an approximate answer if the exact graph exceeds its budget."""
