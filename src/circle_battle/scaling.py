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

import math
import struct
from dataclasses import dataclass
from typing import Optional


def _f32(x: float) -> float:
    """截断到 IEEE-754 单精度（客户端 Unity 用 float 运算）。"""
    return struct.unpack("f", struct.pack("f", float(x)))[0]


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
    return scaling.hp_multiplier ** n


def apply_scaling(stats: PanelStats, scaling: Optional[LevelScaling],
                  boss_level: int) -> PanelStats:
    """按 BossLevel 应用缩放。四项倍率各自独立。

    只有 boss_level > scaling.min_level 才会放大；
    boss_level <= min_level 时返回原值（缩放表语义：MinLevel 处倍率 = 1.0）。

    公式是**逐级复利**，并且必须用 **float32** 运算 + **floor 截断**::

        n          = boss_level - min_level
        multiplier = MultiplierPerLevel ** n

    取证（2026-12-07，实战面板 Lv125）
    ----------------------------------
    输入：BOSS 172141663，unit_level=200，BossLevel=125（n=25），
          威胁度 攻3/防3/速4（各 +20%），敌方 5 体同属性（协同 HP/ATK +25%）。
    实测：HP 87,542,990 / ATK 116,933 / DEF 63,156 / SPD 1,334。

    ====== =========== =========== =========== ==========
    stat   线性加算     复利f64      复利f32      实测
    ====== =========== =========== =========== ==========
    HP     84,460,192  87,542,991  87,542,990  87,542,990
    ATK    113,977     116,934     116,933     116,933
    DEF    62,722      63,157      63,156      63,156
    SPD    1,332       1,334       1,334       1,334
    ====== =========== =========== =========== ==========

    只有「复利 + float32 + floor」四项全中。逐项还原：
      HP  51,975,531 -> x1.012^25 = 70,034,392.0 -> floor 70,034,392 -> x1.25 = 87,542,990
      ATK 60,788    -> x1.01^25  = 77,956.46   -> floor 77,956    -> x1.2 -> x1.25 = 116,933
      DEF 46,461    -> x1.005^25 = 52,630.81   -> floor 52,630    -> x1.2 = 63,156
      SPD 1,045     -> x1.0025^25= 1,112.31    -> floor 1,112     -> x1.2 = 1,334

    历史备注：2026-12-04 曾误判为「线性加算」，依据是 Lv300 端点恰好
    3.4/3.0/2.0/1.5 这类整齐值。该推理不成立 —— masterdata 存的就是
    复利系数本身，端点整齐只是巧合。实战数据才是唯一判据。
    """
    if scaling is None:
        return stats
    n = max(0, int(boss_level) - scaling.min_level)
    if n == 0:
        return stats
    return PanelStats(
        hp=math.floor(_f32(stats.hp * _f32(scaling.hp_multiplier ** n))),
        attack=math.floor(_f32(stats.attack * _f32(scaling.attack_multiplier ** n))),
        defense=math.floor(_f32(stats.defense * _f32(scaling.defense_multiplier ** n))),
        speed=math.floor(_f32(stats.speed * _f32(scaling.speed_multiplier ** n))),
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
