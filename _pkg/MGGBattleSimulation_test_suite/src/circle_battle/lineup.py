# -*- coding: utf-8 -*-
"""敌方阵容组装：(season, boss_level) → 5 体敌方配置。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, List, Optional

from .affliction import (
    AfflictionSelection,
    AfflictionType,
    apply_to_enemy_panel,
    fear_multiplier,
)
from .scaling import (
    EnemyBaseStats,
    LevelScaling,
    PanelStats,
    apply_scaling,
    linear_stats,
    stage_seq_of,
)


#: BOSS 判定：HP 达到「同阵营中位数 × 此倍率」即视为 BOSS。
#: 赛季 8 实测 BOSS/随从 ≈ 51,975,531 / 242,683 ≈ 214 倍，取 4.0 有充足余量。
BOSS_HP_RATIO = 4.0


def _pick_boss_index(raw) -> int:
    """在 [(stage_enemy, base, linear_panel), ...] 中挑出 BOSS 的下标。

    按 HP 判定而非 slot：`slot == 5` 在现版本所有关卡都成立，但游戏在早期
    赛季出现过非 5 号位的 BOSS，位置规则会静默把随从当 BOSS。
    全场 HP 相近（没有明显 BOSS）时返回 -1，表示不做缩放。
    """
    if not raw:
        return -1
    hps = sorted(p.hp for _, _, p in raw)
    median = hps[len(hps) // 2]
    if median <= 0:
        return -1
    best_idx, best_hp = -1, 0
    for idx, (_, _, panel) in enumerate(raw):
        if panel.hp >= median * BOSS_HP_RATIO and panel.hp > best_hp:
            best_idx, best_hp = idx, panel.hp
    return best_idx

if TYPE_CHECKING:
    pass


@dataclass(frozen=True)
class EnemyUnitConfig:
    """一个敌方单位的完整配置（已算好局外面板）。"""

    slot: int
    enemy_id: int
    name: str
    model_asset_id: str
    unit_level: int
    panel: PanelStats
    critical_rate: float
    attribute: int
    type: int
    role_type: int
    rarity: int
    action_point: int
    passive_point: int
    skill_ids: List[int]
    skill_levels: Dict[int, int]


@dataclass(frozen=True)
class StageLineup:
    """一关的完整阵容 + 环境参数。"""

    stage_seq: int
    quest_id: int
    boss_level: int
    max_turn: int
    weakness_attribute: Optional[int]
    scaling: Optional[LevelScaling]
    enemies: List[EnemyUnitConfig]
    fear_mult: float = 1.0          # 我方白值乘数（恐怖心）


def parse_scaling(raw: Optional[dict]) -> Optional[LevelScaling]:
    if not raw:
        return None
    return LevelScaling(
        min_level=int(raw["min_level"]),
        max_level=int(raw["max_level"]),
        hp_multiplier=float(raw["hp_multiplier"]),
        attack_multiplier=float(raw["attack_multiplier"]),
        defense_multiplier=float(raw["defense_multiplier"]),
        speed_multiplier=float(raw["speed_multiplier"]),
    )


def parse_base(raw: dict) -> EnemyBaseStats:
    return EnemyBaseStats(
        hp=int(raw.get("hp", 0)),
        hp_per_level=int(raw.get("hp_per_level", 0)),
        attack=int(raw.get("attack", 0)),
        attack_per_level=int(raw.get("attack_per_level", 0)),
        defense=int(raw.get("defense", 0)),
        defense_per_level=int(raw.get("defense_per_level", 0)),
        speed=int(raw.get("speed", 0)),
        speed_per_level=int(raw.get("speed_per_level", 0)),
    )


def build_lineup(season_data: dict, boss_level: int,
                 affliction_selections: Optional[List[AfflictionSelection]] = None,
                 affliction_types: Optional[Dict[int, AfflictionType]] = None,
                 ) -> Optional[StageLineup]:
    """按 BossLevel 组装阵容。

    流程：
      1. stage_seq = min(boss_level, 100)
      2. 取该关的敌方单位与预置等级
      3. 每个单位：线性成长 → BossLevel 缩放 → 威胁度 Type4/5/6 白值修正
      4. 恐怖心只影响我方，记录为 fear_mult 供调用方使用
    """
    stages = season_data.get("stages") or {}
    seq = stage_seq_of(boss_level)
    stage = stages.get(str(seq))
    if not stage:
        return None

    scaling = parse_scaling(stage.get("scaling"))
    selections = affliction_selections or []
    types = affliction_types or {}

    # ── 先算全部单位的**线性面板**，再判定谁是 BOSS ────────────────────
    # 实测（2026-12-08）：Lv101+ 的复利缩放**只作用于 BOSS**，
    # 四个随从的局外面板与 Lv100 完全一致（不随 BossLevel 变化）。
    raw = []
    for e in stage.get("enemies") or []:
        base = parse_base(e.get("base") or {})
        raw.append((e, base, linear_stats(base, int(e["unit_level"]))))

    boss_idx = _pick_boss_index(raw)

    units: List[EnemyUnitConfig] = []
    for idx, (e, base, lin) in enumerate(raw):
        if idx == boss_idx:
            panel = apply_scaling(lin, scaling, boss_level)
        else:
            # 随从不参与 BossLevel 缩放
            panel = lin
        # 威胁度 Type 4/5/6 是局外白值修正（BOSS 与随从都吃）
        panel = apply_to_enemy_panel(panel, selections, types)
        units.append(EnemyUnitConfig(
            slot=int(e["slot"]),
            enemy_id=int(e["enemy_id"]),
            name=e.get("name", "???"),
            model_asset_id=e.get("model_asset_id", ""),
            unit_level=int(e["unit_level"]),
            panel=panel,
            critical_rate=float(e.get("critical_rate", 0.0)),
            attribute=int(e.get("attribute", 1)),
            type=int(e.get("type", 1)),
            role_type=int(e.get("role_type", 0)),
            rarity=int(e.get("rarity", 1)),
            action_point=int(e.get("action_point", 2)),
            passive_point=int(e.get("passive_point", 2)),
            skill_ids=[int(s) for s in (e.get("skill_ids") or [])],
            skill_levels={int(k): int(v) for k, v in (e.get("skill_levels") or {}).items()},
        ))

    return StageLineup(
        stage_seq=seq,
        quest_id=int(stage["quest_id"]),
        boss_level=int(boss_level),
        max_turn=int(stage.get("max_turn") or 5),
        weakness_attribute=stage.get("weakness_attribute"),
        scaling=scaling,
        enemies=units,
        fear_mult=fear_multiplier(selections, types),
    )
