# -*- coding: utf-8 -*-
"""对抗压制战（サークル対抗制圧戦）后半战模拟支持。

模块划分：
  assumptions    - 所有客户端无证据的推断常量（集中便于校准）
  scaling        - 局外面板：线性成长 × BossLevel 缩放
  affliction     - 7 种威胁度（Type 4/5/6/7 局外，1/2/9 局内）
  strategy_buff  - 9 种作戦バフ（全部局内，战斗开始挂载）
  contribution   - 难度基准 PT 预估（不含伤害返点）
  lineup         - (season, boss_level) → 敌方配置
"""

from .assumptions import (  # noqa: F401
    BOSS_REGEN_BASE,
    STRATEGY_BUFF_STACKING,
    FEAR_APPLIES_TO_BASE_STATS,
)
