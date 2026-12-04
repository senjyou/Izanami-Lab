# -*- coding: utf-8 -*-
"""局外面板计算：线性成长 × BossLevel 缩放。

局外面板 = (EnemyMaster 基础值 + 成长率 × (unit_level - 1))
         × [1 + (MultiplierPerLevel - 1) × (boss_level - min_level)]

注意：威胁度 Type 4/5/6 与作戦バフ**不在这里计算**。
  - 威胁度 Type 4/5/6 确实改白值，但由 affliction.apply_to_enemy_panel 在
    本函数之后追加（保持「线性→缩放→威胁度」的清晰分层）；
  - 作戦バフ全部是局内 buff，battle_start 才挂载。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class EnemyBaseStats:
    """EnemyMaster 的原始基础值与成长率。"""

    hp: int
    hp_per_level: int
    attack: int
    attack_per_level: int
    defense: int
    defense_per_level: int
    speed: int
    speed_per_level: int


@dataclass(frozen=True)
class LevelScaling:
    """CircleBattleBossLevelScalingMaster。只有第 100 关有。"""

    min_level: int
    max_level: int
    hp_multiplier: float
    attack_multiplier: float
    defense_multiplier: float
    speed_multiplier: float


@dataclass(frozen=True)
class PanelStats:
    """一份计算完成的面板。"""

    hp: int
    attack: int
    defense: int
    speed: int

    def __mul__(self, other: "PanelStats") -> "PanelStats":
        return PanelStats(
            hp=int(self.hp * other.hp),
            attack=int(self.attack * other.attack),
            defense=int(self.defense * other.defense),
            speed=int(self.speed * other.speed),
        )


def linear_stats(base: EnemyBaseStats, unit_level: int) -> PanelStats:
    """纯线性成长：base + per_level × (unit_level - 1)。

    与 scripts/import_circle_battle.py 的 calc_stat 口径一致。
    """
    lv = max(1, int(unit_level))
    n = lv - 1
    return PanelStats(
        hp=round(base.hp + base.hp_per_level * n),
        attack=round(base.attack + base.attack_per_level * n),
        defense=round(base.defense + base.defense_per_level * n),
        speed=round(base.speed + base.speed_per_level * n),
    )


def level_multiplier(scaling: Optional[LevelScaling], boss_level: int) -> float:
    """返回 HP 缩放倍率（其余三项倍率不同，见 apply_scaling）。

    n = boss_level - min_level，低于 min_level 时不缩放（倍率 1.0）。
    """
    if scaling is None:
        return 1.0
    n = max(0, int(boss_level) - scaling.min_level)
    return 1.0 + (scaling.hp_multiplier - 1.0) * n


def apply_scaling(stats: PanelStats, scaling: Optional[LevelScaling],
                  boss_level: int) -> PanelStats:
    """按 BossLevel 应用缩放。四项倍率各自独立。

    只有 boss_level > scaling.min_level 才会放大；
    boss_level <= min_level 时返回原值（缩放表语义：MinLevel 处倍率 = 1.0）。

    公式是**线性加算**，不是逐级复利::

        n          = boss_level - min_level
        multiplier = 1 + (MultiplierPerLevel - 1) * n

    推导依据（2026-12-04）
    ---------------------
    1. 端点整齐性：线性解释下 Lv300 端点恰为 3.4 / 3.0 / 2.0 / 1.5
       四个干净设计值；复利解释下是 10.87 / 7.32 / 2.71 / 1.65 随机小数。
    2. 同族命名：EnemyMaster.HpPerLevel、CharacterMaster.BonusHpPerLevel
       等全工程「PerLevel」字段都是线性加算语义。
    3. 难度节奏：LevelLimitMaster 在 12-10 从 Lv200 跳到 Lv300，
       而玩家最高 Lv200（零成长）。线性下 BOSS 血量 +54.5%，
       复利下 +229.6%（3.3 倍），后者在活动节奏上不成立。

    注：曾用「float32 位级反推」论证，该论证无效——
    float32(1.012) 与 float32(1+0.012) 是同一比特模式，无法区分语义。

    因此字段名虽叫 XxxMultiplierPerLevel，语义是「1 + 每级增量」，
    应用时必须线性累加。若误当复利 m^n，会严重超发：

    ======== ================ ================ ==========
    BossLv   线性（正确）      复利（错误）      偏差
    ======== ================ ================ ==========
    150      83,160,758       94,367,794       +13.5%
    200      114,345,985      171,336,019      +49.8%
    300      176,716,439      564,804,837      +219.6%
    ======== ================ ================ ==========
    """
    if scaling is None:
        return stats
    n = max(0, int(boss_level) - scaling.min_level)
    if n == 0:
        return stats
    return PanelStats(
        hp=round(stats.hp * (1.0 + (scaling.hp_multiplier - 1.0) * n)),
        attack=round(stats.attack * (1.0 + (scaling.attack_multiplier - 1.0) * n)),
        defense=round(stats.defense * (1.0 + (scaling.defense_multiplier - 1.0) * n)),
        speed=round(stats.speed * (1.0 + (scaling.speed_multiplier - 1.0) * n)),
    )


def compute_enemy_panel(base: EnemyBaseStats, unit_level: int,
                       scaling: Optional[LevelScaling],
                       boss_level: int) -> PanelStats:
    """敌方向面板：线性成长 → BossLevel 缩放。

    这是「纯面板」，不含任何威胁度或 buff。
    威胁度 Type 4/5/6 由 affliction.apply_to_enemy_panel 追加。
    """
    return apply_scaling(linear_stats(base, unit_level), scaling, boss_level)


def stage_seq_of(boss_level: int) -> int:
    """BossLevel → 关卡序号。超过 100 一律用第 100 关。

    对应客户端 MoveToHostQuestPreparation 的 min(level, 100) 逻辑。
    """
    lv = max(1, int(boss_level))
    return min(lv, 100)


def stage_seq_to_boss_level_clamp(boss_level: int, level_limit: int) -> int:
    """把 BossLevel 夹到 [1, level_limit]。

    level_limit 来自 CircleBattleLevelScalingLimitMaster 当天开放的档位。
    """
    return max(1, min(int(boss_level), int(level_limit)))


def extra_level_of(boss_level: int) -> int:
    """BossLevel 超出 100 的部分（客户端 CircleBattleSecondPhaseExtraLevel）。"""
    return max(0, int(boss_level) - 100)
