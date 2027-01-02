"""复用路径参数的中文说明和编号范围，避免不同接口使用不一致的约束。"""

from typing import Annotated

from fastapi import Path
from pydantic import Field, StrictInt

# SQLite 的 INTEGER 主键是有符号 64 位整数。JSON 中的 true 也不能当作编号 1。
MAX_ID = 2**63 - 1
BodyId = Annotated[StrictInt, Field(gt=0, le=MAX_ID)]
CheckerId = Annotated[
    int, Path(description="检票员的用户编号", examples=[6], gt=0, le=MAX_ID)
]
EventId = Annotated[
    int,
    Path(description="演出编号，来自演出列表的 event", examples=[1], gt=0, le=MAX_ID),
]
ItemId = Annotated[
    int,
    Path(
        description="订单明细编号，取电子票的 item；不是电子票编号",
        examples=[1],
        gt=0,
        le=MAX_ID,
    ),
]
OrderId = Annotated[
    int, Path(description="订单编号，来自订单列表的 id", examples=[1], gt=0, le=MAX_ID)
]
PlanId = Annotated[
    int, Path(description="预约编号，来自预约列表的 id", examples=[1], gt=0, le=MAX_ID)
]
PostId = Annotated[
    int, Path(description="投稿编号，来自投稿记录的 id", examples=[1], gt=0, le=MAX_ID)
]
ReportId = Annotated[
    int, Path(description="举报编号，来自审核队列", examples=[1], gt=0, le=MAX_ID)
]
ShowId = Annotated[
    int,
    Path(description="场次编号，来自演出列表的 show", examples=[1], gt=0, le=MAX_ID),
]
UserId = Annotated[int, Path(description="用户编号", examples=[2], gt=0, le=MAX_ID)]
