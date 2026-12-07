# -*- coding: utf-8 -*-
"""作戦バフ（CircleBattleStrategyBuffMaster，9 种）。

全部为**局内**生效：
  - 时机：战斗开始（battle_start）
  - 持续：永续（duration=-1）
  - 可解除：否（unremovable=True）

⚠️ Type 8/9 与客户端枚举相反：
    masterdata Type 8 = 被ダメージ軽減（减伤）
    masterdata Type 9 = 与ダメージ増加（增伤）
  客户端 CircleBattleStrategyBuffTypes 是 8=DamageDealtIncrease / 9=ReceivedDamageReduction。
  必须按 masterdata 走。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

# ── Type 常量（按 masterdata）─────────────────────────────────────────────

TYPE_ATK_UP = 1            # 攻撃力UP          全体
TYPE_DEF_UP = 2            # 防御力UP          全体
TYPE_FRONT_ATK_UP = 3      # 前列のみ攻撃力UP
TYPE_BACK_ATK_UP = 4       # 後列のみ攻撃力UP
TYPE_FRONT_DEF_UP = 5      # 前列のみ防御力UP
TYPE_BACK_DEF_UP = 6       # 後列のみ防御力UP
TYPE_SPD_UP = 7            # 行動速度UP        全体
TYPE_DMG_TAKEN_DOWN = 8    # 被ダメージ軽減    ← 注意：8 是减伤
TYPE_DMG_DEALT_UP = 9      # 与ダメージ増加    ← 注意：9 是增伤

#: 作用范围为前排（Position 1~3）
FRONT_TYPES = frozenset({TYPE_FRONT_ATK_UP, TYPE_FRONT_DEF_UP})
#: 作用范围为后排（Position 4~6）
BACK_TYPES = frozenset({TYPE_BACK_ATK_UP, TYPE_BACK_DEF_UP})
#: 全体
ALL_TYPES = frozenset({
    TYPE_ATK_UP, TYPE_DEF_UP, TYPE_SPD_UP, TYPE_DMG_TAKEN_DOWN, TYPE_DMG_DEALT_UP,
})

MAX_BUFF_LEVEL = 5

# ── 生效层级（2026-12-07 实战修正）────────────────────────────────────────
#
# 实测：只有「与ダメージ増加 / 被ダメージ軽減」参与**局内伤害公式**，
# 其余七项都是**局外白值**（直接改面板，与元素协同同级，在协同之前套用）。
#
#   局外（panel）：攻/防/速 三类属性加成的 7 项
#   局内（buff） ：Type 8 减伤、Type 9 增伤 —— 进 damage_service 的乘区

#: 直接改局外面板的类型（Type 1~7）
PANEL_APPLIED_TYPES = frozenset({
    TYPE_ATK_UP, TYPE_DEF_UP,
    TYPE_FRONT_ATK_UP, TYPE_BACK_ATK_UP,
    TYPE_FRONT_DEF_UP, TYPE_BACK_DEF_UP,
    TYPE_SPD_UP,
})

#: 仍作为局内 buff 挂载的类型（Type 8/9，只影响伤害乘区）
IN_BATTLE_BUFF_TYPES = frozenset({TYPE_DMG_TAKEN_DOWN, TYPE_DMG_DEALT_UP})

#: 局外类型 → 受影响的面板属性名
_PANEL_STAT_OF_TYPE = {
    TYPE_ATK_UP: "attack",
    TYPE_FRONT_ATK_UP: "attack",
    TYPE_BACK_ATK_UP: "attack",
    TYPE_DEF_UP: "defense",
    TYPE_FRONT_DEF_UP: "defense",
    TYPE_BACK_DEF_UP: "defense",
    TYPE_SPD_UP: "speed",
}


@dataclass(frozen=True)
class StrategyBuffType:
    """一条作戦バフ定义。"""

    id: int
    type: int
    name: str
    costs: Tuple[int, ...]      # 长度 5，下标 0 = Lv0→Lv1
    effects: Tuple[float, ...]  # 长度 5，乘数（1.05 = +5%）
    description: str = ""
    open_date: Optional[str] = None

    @property
    def max_level(self) -> int:
        return MAX_BUFF_LEVEL

    @property
    def scope(self) -> str:
        if self.type in FRONT_TYPES:
            return "front"
        if self.type in BACK_TYPES:
            return "back"
        return "all"

    def effect_at(self, level: int) -> float:
        """取指定等级的乘数（1.0 表示无效果）。"""
        if level <= 0:
            return 1.0
        lv = min(int(level), self.max_level)
        return float(self.effects[lv - 1])

    def percent_at(self, level: int) -> float:
        """取指定等级的百分比变化（+25.0 表示 +25%）。"""
        return (self.effect_at(level) - 1.0) * 100.0


@dataclass(frozen=True)
class StrategyBuffSelection:
    """玩家已购买的作戦バフ。"""

    buff_id: int
    level: int          # 0 = 未购买


def build_strategy_buff_types(rows: Iterable[dict]) -> Dict[int, StrategyBuffType]:
    """从 masterdata 行构建 {id: StrategyBuffType}。"""
    out: Dict[int, StrategyBuffType] = {}
    for row in rows:
        costs = tuple(int(c or 0) for c in (row.get("costs") or [0] * 5)[:5])
        effects = tuple(float(e or 1.0) for e in (row.get("effects") or [1.0] * 5)[:5])
        while len(costs) < 5:
            costs += (costs[-1] if costs else 0,)
        while len(effects) < 5:
            effects += (effects[-1] if effects else 1.0,)
        out[row["id"]] = StrategyBuffType(
            id=row["id"],
            type=row["type"],
            name=row.get("name", ""),
            costs=costs,
            effects=effects,
            description=row.get("description", ""),
            open_date=row.get("open_date"),
        )
    return out


# ── 消耗计算 ──────────────────────────────────────────────────────────────

def total_cost(costs: Tuple[int, ...], from_level: int, to_level: int) -> int:
    """从 from_level 升到 to_level 的总消耗（逐级累加）。

    costs 下标 0 = Lv0→Lv1。
    例：Lv2→Lv4 = costs[2] + costs[3]。
    对应客户端 GetTotalCostByLevel（VA 0x181B92510）。
    """
    lo = max(0, int(from_level))
    hi = min(len(costs), int(to_level))
    if hi <= lo:
        return 0
    return sum(costs[i] for i in range(lo, hi))


def upgrade_cost(buff: StrategyBuffType, from_level: int, to_level: int) -> int:
    """某条 buff 从 from_level 升到 to_level 的消耗。"""
    return total_cost(buff.costs, from_level, to_level)


def invested_cost(buff: StrategyBuffType, current_level: int) -> int:
    """已投入的累计消耗（Lv0 → current_level）。"""
    return total_cost(buff.costs, 0, current_level)


def remaining_cost(buff: StrategyBuffType, current_level: int) -> int:
    """点满还需的消耗。"""
    return total_cost(buff.costs, current_level, buff.max_level)


def selections_total_cost(selections: Iterable[StrategyBuffSelection],
                          types: Dict[int, StrategyBuffType]) -> int:
    """全部选中 buff 的已投入总消耗。"""
    total = 0
    for sel in selections:
        t = types.get(sel.buff_id)
        if t is None or sel.level <= 0:
            continue
        total += invested_cost(t, sel.level)
    return total


def max_total_cost(types: Iterable[StrategyBuffType]) -> int:
    """九项全部点满的总消耗（第 8 赛季 = 104,000）。"""
    return sum(invested_cost(t, t.max_level) for t in types)


# ── 面板 / buff 生成 ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class BuffSpec:
    """一条待应用的作戦バフ规格。

    仅 Type 8/9（增伤/减伤）会作为局内 buff 挂载；
    Type 1~7 由 to_panel_stats() 转为局外白值，不走这里。
    """

    buff_id: str
    name: str
    effect_type: str        # SkillEffectType 的 value
    value: float            # 百分比（25.0 = +25%），减伤为负
    value_tag: int          # 0 = 百分比
    scope: str              # all / front / back
    duration: int = -1      # 永续
    unremovable: bool = True
    buff_type: int = 0      # masterdata Type（1~9），供调用方区分层级


#: Type → SkillEffectType.value 的映射（字符串，避免依赖 enums 导入顺序）
_EFFECT_OF_TYPE = {
    TYPE_ATK_UP: "StatusAttack",
    TYPE_FRONT_ATK_UP: "StatusAttack",
    TYPE_BACK_ATK_UP: "StatusAttack",
    TYPE_DEF_UP: "StatusDefense",
    TYPE_FRONT_DEF_UP: "StatusDefense",
    TYPE_BACK_DEF_UP: "StatusDefense",
    TYPE_SPD_UP: "StatusSpeed",
    TYPE_DMG_TAKEN_DOWN: "ReceivedDamage",   # 减伤 → 负值
    TYPE_DMG_DEALT_UP: "DealtDamage",        # 增伤 → 正值
}


def to_buff_specs(selections: Iterable[StrategyBuffSelection],
                  types: Dict[int, StrategyBuffType]) -> List[BuffSpec]:
    """把选中的作戦バフ转成待挂载的 buff 规格。

    符号约定（与 damage_service 一致）：
      DealtDamage    : 正值 = 增伤（result = 1 + Σbuffs）
      ReceivedDamage : **正值** = 减伤（result = 1 - Σbuffs）

    Type 1~7 的 effect_type 是 StatusAttack/StatusDefense/StatusSpeed，
    调用方据此转成局外面板属性；Type 8/9 才是真正的局内 buff。
    """
    specs: List[BuffSpec] = []
    for sel in selections:
        t = types.get(sel.buff_id)
        if t is None or sel.level <= 0:
            continue
        # 全部 9 项都返回（BuffSpec.buff_type 标明 Type），由调用方按
        # PANEL_APPLIED_TYPES / IN_BATTLE_BUFF_TYPES 分流：
        #   Type 1~7 -> 局外白值（元素协同之前乘算到面板）
        #   Type 8/9 -> 局内 buff（battle_start 挂载，进伤害乘区）
        pct = t.percent_at(sel.level)          # +25.0 / -15.0
        effect_type = _EFFECT_OF_TYPE.get(t.type)
        if effect_type is None:
            continue
        # 符号约定（已按 damage_service 实际实现核实 2026-12-04）：
        #   _get_damage_received_multiplier: result = 1 - net，net 为 buff 正值之和
        #     => buff 里「正值 = 减伤」。减伤必须存**正数**，存负数会变成易伤。
        #   _get_damage_dealt_multiplier:  result = 1 + mult，mult 为 buff 正值之和
        #     => buff 里「正值 = 增伤」。
        if t.type == TYPE_DMG_TAKEN_DOWN:
            value = abs(pct)                    # +15.0 = 受到伤害 -15%
        elif t.type == TYPE_DMG_DEALT_UP:
            value = abs(pct)                    # +15.0 = 造成伤害 +15%
        else:
            value = pct
        specs.append(BuffSpec(
            buff_id=f"CB_SB_{t.id}",
            name=t.name,
            effect_type=effect_type,
            value=value,
            value_tag=0,
            scope=t.scope,
            buff_type=t.type,
        ))
    return specs


def to_panel_stats(selections: Iterable[StrategyBuffSelection],
                   types: Dict[int, StrategyBuffType]) -> List[BuffSpec]:
    """把**局外白值**类型的作戦バフ（Type 1~7）转成面板修正规格。

    与 to_buff_specs 的分工：
      - to_panel_stats  -> Type 1~7，在元素协同**之前**乘算到面板字段
      - to_buff_specs   -> Type 8/9，battle_start 挂成局内 buff

    返回的 value 是**百分比增量**（+25.0 表示 +25%），调用方按
    ``stat = int(stat * (1 + pct/100))`` 应用。
    """
    out: List[BuffSpec] = []
    for sel in selections:
        t = types.get(sel.buff_id)
        if t is None or sel.level <= 0:
            continue
        if t.type not in PANEL_APPLIED_TYPES:
            continue
        stat = _PANEL_STAT_OF_TYPE.get(t.type)
        if stat is None:
            continue
        out.append(BuffSpec(
            buff_id=f"CB_SB_{t.id}",
            name=t.name,
            effect_type=stat,          # 这里复用字段存面板属性名
            value=t.percent_at(sel.level),   # +25.0
            value_tag=0,
            scope=t.scope,
            buff_type=t.type,
        ))
    return out


def describe(selections: Iterable[StrategyBuffSelection],
             types: Dict[int, StrategyBuffType]) -> str:
    """生成一行摘要，用于战斗日志。"""
    parts: List[str] = []
    for sel in selections:
        t = types.get(sel.buff_id)
        if t is None or sel.level <= 0:
            continue
        parts.append(f"{t.name} Lv{sel.level}({t.percent_at(sel.level):+.0f}%)")
    return ", ".join(parts)
