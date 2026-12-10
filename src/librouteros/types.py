# -*- coding: UTF-8 -*-

from collections.abc import (
    AsyncGenerator,
    Iterable,
    Iterator,
)
from typing import Union

ROSType = Union[str, int, bool]  # noqa: UP007
ReplyDict = dict[str, ROSType]
ResponseIter = Iterator[ReplyDict]
AsyncResponseIter = AsyncGenerator[ReplyDict]
Response = list[ReplyDict]
QueryGen = Iterable[str]
