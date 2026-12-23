# -*- coding: utf-8 -*-
"""贡献度 PT 预估。

**只实现「难度基准 PT」**，即客户端 GetExpectedContributionPoints 的原值：

    base + perEnemyLevel × bossLevel + perAfflictionLevel × Σ威胁度Level

**不实现伤害返点与分配**：
  - 讨伐失败/逃亡时「按已造成伤害折算 PT」的公式在服务端，客户端零痕迹；
  - EqualDistributionRate 在客户端 xref = 0。
  详见 docs/circle_battle_v2/09_模拟器开发文档.md §15。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ContributionMultiplier:
    """CircleBattleContributionMultiplierMaster。"""

    base_contribution: int
    contribution_per_enemy_level: int
    contribution_per_affliction_level: int
    equal_distribution_rate: float = 0.0


@dataclass(frozen=True)
class PtBreakdown:
    """PT 分项拆解，供 UI 显示。"""

    base: int
    from_level: int
    from_affliction: int

    @property
    def total(self) -> int:
        return self.base + self.from_level + self.from_affliction


def preview_pt(mult: ContributionMultiplier, boss_level: int,
               threat_sum: int) -> PtBreakdown:
    """难度基准 PT（客户端公式原值）。

    注意：这不是实际到账值。实际还取决于伤害与是否讨伐成功（服务端未知）。
    """
    lv = max(1, int(boss_level))
    ts = max(0, int(threat_sum))
    return PtBreakdown(
        base=int(mult.base_contribution),
        from_level=int(mult.contribution_per_enemy_level) * lv,
        from_affliction=int(mult.contribution_per_affliction_level) * ts,
    )


def preview_damage_ratio_pt(base_pt: int, dealt_damage: int,
                            boss_max_hp: int) -> Optional[int]:
    """按伤害折算的 PT。

    **无法实现**：客户端无任何换算痕迹（ContributionPerDamage 等常量 0 处），
    服务端公式未知。返回 None 表示不可计算。

    留此桩函数是为了：
      1. 文档化「这里本该有一个公式」；
      2. 将来拿到实战数据（CircleBattleRewardResult 的 DealDamage + GainedContribution）
         后可在此处补上。
    """
    return None
