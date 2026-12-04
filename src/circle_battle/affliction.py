# -*- coding: utf-8 -*-
"""威胁度（CircleBattleAfflictionMaster，7 种）。

层级划分（判据 = 文案是否含「基礎」）：
  Type 4/5/6/7  含「基礎」→ 局外，改白值面板
  Type 1/2/9    不含      → 局内，固定阶段触发
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

from .scaling import PanelStats

# ── Type 常量 ─────────────────────────────────────────────────────────────

TYPE_AP_REDUCTION = 1        # AP減少      局内 battle_start
TYPE_PP_REDUCTION = 2        # PP減少      局内 battle_start
TYPE_ENEMY_ATK_UP = 4        # 敵攻 UP     局外 白值
TYPE_ENEMY_DEF_UP = 5        # 敵防 UP     局外 白值
TYPE_ENEMY_SPD_UP = 6        # 敵速 UP     局外 白值
TYPE_FEAR = 7                # 恐怖心      局外 白值（我方）
TYPE_BOSS_REGEN = 9          # BOSS回血    局内 turn_start

#: 改白值的类型（局外）
OUT_OF_BATTLE_TYPES = frozenset({
    TYPE_ENEMY_ATK_UP, TYPE_ENEMY_DEF_UP, TYPE_ENEMY_SPD_UP, TYPE_FEAR,
})

#: 固定阶段触发的类型（局内）
IN_BATTLE_TYPES = frozenset({
    TYPE_AP_REDUCTION, TYPE_PP_REDUCTION, TYPE_BOSS_REGEN,
})


@dataclass(frozen=True)
class AfflictionType:
    """一条威胁度定义（来自 masterdata）。"""

    id: int
    type: int
    name: str
    min_level: int
    max_level: int
    values: Dict[int, float]   # level -> 数值（百分比或固定值）
    description: str = ""

    @property
    def is_out_of_battle(self) -> bool:
        return self.type in OUT_OF_BATTLE_TYPES

    @property
    def is_in_battle(self) -> bool:
        return self.type in IN_BATTLE_TYPES

    @property
    def is_fixed_level(self) -> bool:
        """AP/PP 减少固定 Lv5，UI 不给档位选择。"""
        return self.min_level == self.max_level

    def value_at(self, level: int) -> float:
        """取指定等级的值。超出范围时取最近端点。"""
        if not self.values:
            return 0.0
        lv = max(self.min_level, min(int(level), self.max_level))
        if lv in self.values:
            return self.values[lv]
        # 容错：取不超过 lv 的最大键
        candidates = [k for k in self.values if k <= lv]
        return self.values[max(candidates)] if candidates else 0.0


@dataclass(frozen=True)
class AfflictionSelection:
    """玩家选中的一条威胁度。"""

    affliction_id: int
    level: int


def build_affliction_types(rows: Iterable[dict]) -> Dict[int, AfflictionType]:
    """从 masterdata 行构建 {id: AfflictionType}。"""
    out: Dict[int, AfflictionType] = {}
    for row in rows:
        values = {}
        for lv in range(int(row.get("min_level") or 1),
                        int(row.get("max_level") or 0) + 1):
            v = (row.get("values") or {}).get(str(lv))
            if v is not None:
                values[lv] = float(v)
        out[row["id"]] = AfflictionType(
            id=row["id"],
            type=row["type"],
            name=row.get("name", ""),
            min_level=int(row.get("min_level") or 1),
            max_level=int(row.get("max_level") or 1),
            values=values,
            description=row.get("description", ""),
        )
    return out


def resolve_value(affliction: AfflictionType, level: int) -> float:
    """解析某条威胁度在指定等级的数值（百分比形式，5.0 表示 5%）。"""
    return affliction.value_at(level)


def total_level(selections: Iterable[AfflictionSelection]) -> int:
    """威胁度合计 Lv（用于 PT 公式与 UI 显示）。

    注意：AP/PP 减少虽然固定 Lv5，也计入合计。
    """
    return sum(int(s.level) for s in selections)


def max_total_level(types: Iterable[AfflictionType]) -> int:
    """理论最大合计等级（7 种全满 = 30）。"""
    return sum(t.max_level for t in types)


def apply_to_enemy_panel(panel: PanelStats,
                         selections: Iterable[AfflictionSelection],
                         types: Dict[int, AfflictionType]) -> PanelStats:
    """把「敌方」类威胁度（Type 4/5/6）应用到敌方面板。

    这是局外修正，必须在建立 UnitState 之前调用。
    不加算到 base 会让局内 buff 的基准值出错。
    """
    atk_mult = 1.0
    def_mult = 1.0
    spd_mult = 1.0

    for sel in selections:
        t = types.get(sel.affliction_id)
        if t is None:
            continue
        v = resolve_value(t, sel.level) / 100.0
        if t.type == TYPE_ENEMY_ATK_UP:
            atk_mult += v
        elif t.type == TYPE_ENEMY_DEF_UP:
            def_mult += v
        elif t.type == TYPE_ENEMY_SPD_UP:
            spd_mult += v

    return PanelStats(
        hp=panel.hp,
        attack=round(panel.attack * atk_mult),
        defense=round(panel.defense * def_mult),
        speed=round(panel.speed * spd_mult),
    )


def fear_multiplier(selections: Iterable[AfflictionSelection],
                    types: Dict[int, AfflictionType]) -> float:
    """恐怖心对我方白值的乘数（1 - Σpct/100）。

    文案写「味方の基礎ステータス…ダウンする」，属局外白值修正。
    返回 1.0 表示无影响。
    """
    total_pct = 0.0
    for sel in selections:
        t = types.get(sel.affliction_id)
        if t is None or t.type != TYPE_FEAR:
            continue
        total_pct += resolve_value(t, sel.level)
    return max(0.0, 1.0 - total_pct / 100.0)


def boss_regen_pct(selections: Iterable[AfflictionSelection],
                   types: Dict[int, AfflictionType]) -> float:
    """BOSS 回血百分比（每回合，基数为 max_hp）。0 表示无。"""
    for sel in selections:
        t = types.get(sel.affliction_id)
        if t is not None and t.type == TYPE_BOSS_REGEN:
            return resolve_value(t, sel.level)
    return 0.0


def has_ap_reduction(selections: Iterable[AfflictionSelection],
                     types: Dict[int, AfflictionType]) -> bool:
    return any((types.get(s.affliction_id) or AfflictionType(0, 0, "", 1, 1, {})).type
               == TYPE_AP_REDUCTION for s in selections)


def has_pp_reduction(selections: Iterable[AfflictionSelection],
                     types: Dict[int, AfflictionType]) -> bool:
    return any((types.get(s.affliction_id) or AfflictionType(0, 0, "", 1, 1, {})).type
               == TYPE_PP_REDUCTION for s in selections)


def describe(selections: Iterable[AfflictionSelection],
             types: Dict[int, AfflictionType]) -> str:
    """生成战斗日志用的一行摘要。"""
    parts: List[str] = []
    for sel in selections:
        t = types.get(sel.affliction_id)
        if t is None:
            continue
        v = resolve_value(t, sel.level)
        if t.type in (TYPE_AP_REDUCTION, TYPE_PP_REDUCTION):
            parts.append(f"{t.name}")
        else:
            parts.append(f"{t.name} Lv{sel.level}({v:g}%)")
    return ", ".join(parts)
