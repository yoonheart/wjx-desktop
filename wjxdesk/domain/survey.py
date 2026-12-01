"""问卷结构模型。

这里是全系统的「唯一真相源」：解析层产出它，生成层消费它，编码层读取它。
任何地方都不允许绕过它直接操作原始 HTML 或原始 JSON。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from wjxdesk.domain.enums import ItemKind


@dataclass(frozen=True, slots=True)
class Option:
    """一个选项。序号从 1 开始，与线上编码保持一致。"""

    index: int
    label: str
    value: str = ""
    requires_text: bool = False


@dataclass(frozen=True, slots=True)
class Gate:
    """一道题的显示条件。

    any_of：前置题选中其中之一才显示（问卷星的「显示逻辑」）
    none_of：前置题选中其中之一就隐藏（问卷星的「跳转逻辑」——
             选了该选项会跳过本题，等价于「本题只在没选它时出现」）
    """

    item_number: int
    any_of: tuple[int, ...] = ()
    none_of: tuple[int, ...] = ()

    def satisfied_by(self, picked: tuple[int, ...]) -> bool:
        chosen = set(picked)
        if self.any_of and not (set(self.any_of) & chosen):
            return False
        if self.none_of and (set(self.none_of) & chosen):
            return False
        if not self.any_of and not self.none_of:
            return bool(picked)
        return True


@dataclass(frozen=True, slots=True)
class Item:
    number: int
    kind: ItemKind
    title: str = ""
    required: bool = False
    options: tuple[Option, ...] = ()
    rows: tuple[Option, ...] = ()
    blanks: int = 0
    min_choices: int = 0
    max_choices: int | None = None
    low: float | None = None
    high: float | None = None
    page: int = 0
    gate: Gate | None = None
    # 跳转逻辑产生的额外条件（可能来自多道前置题，需全部满足才显示）
    extra_gates: tuple[Gate, ...] = ()
    # 显示逻辑（问卷星 relation 属性）：满足其中任意一条就显示
    display_gates: tuple[Gate, ...] = ()
    raw_type: str = ""

    @property
    def option_count(self) -> int:
        return len(self.options)

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def effective_blanks(self) -> int:
        if self.blanks:
            return self.blanks
        return 1 if self.kind is ItemKind.BLANK else 0

    def choice_bounds(self) -> tuple[int, int]:
        """多选的合法选择数量区间。"""
        n = self.option_count
        low = self.min_choices or 1
        high = self.max_choices or n
        return max(1, min(low, n)), max(1, min(high, n))

    def is_visible(self, answers: Mapping[int, "object"]) -> bool:
        """按已生成的答案判断本题是否展示。

        未挂载条件的题一律可见；挂载条件但前置题缺席时按「不可见」处理，
        避免生成无法自洽的答案。
        """
        def picked_of(gate: Gate) -> tuple[int, ...] | None:
            prev = answers.get(gate.item_number)
            if prev is None:
                return None
            return tuple(getattr(prev, "picks", ()) or ())

        # AND 组：显示逻辑之外的硬条件，缺一不可
        for gate in ([self.gate] if self.gate is not None else []) + list(self.extra_gates):
            picks = picked_of(gate)
            if picks is None or not gate.satisfied_by(picks):
                return False

        # OR 组：显示逻辑，满足其中一条即可；全都不满足才隐藏
        if self.display_gates:
            for gate in self.display_gates:
                picks = picked_of(gate)
                if picks is not None and gate.satisfied_by(picks):
                    return True
            return False

        return True


@dataclass(frozen=True, slots=True)
class Survey:
    """一份问卷。"""

    token: str
    title: str = ""
    items: tuple[Item, ...] = ()
    page_count: int = 1
    extra: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        numbers = [it.number for it in self.items]
        if len(numbers) != len(set(numbers)):
            raise ValueError("题目序号重复，解析结果不可信")

    @property
    def size(self) -> int:
        return len(self.items)

    def item(self, number: int) -> Item:
        for it in self.items:
            if it.number == number:
                return it
        raise KeyError(f"题号不存在：{number}")

    def by_kind(self, kind: ItemKind) -> tuple[Item, ...]:
        return tuple(it for it in self.items if it.kind is kind)

    def kind_map(self) -> dict[int, ItemKind]:
        return {it.number: it.kind for it in self.items}

    def matrix_row_map(self) -> dict[int, int]:
        return {it.number: it.row_count for it in self.items if it.kind is ItemKind.MATRIX}
