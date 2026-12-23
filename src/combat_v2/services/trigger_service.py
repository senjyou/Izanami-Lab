from typing import List, Optional, Any, Dict, Set, Callable
from dataclasses import dataclass, field

from ...entities_v2.unit_state import UnitState
from ...entities_v2.battlefield_state import BattlefieldState
from ...entities_v2.enums import (
    TriggerTiming, SkillType, Position, SkillEffectType, Side,
    ATTACK_DAMAGE_EFFECT_TYPES,
)
from ..battle_logger import battle_logger

_log = battle_logger()

TRIGGER_TYPE_MAP: Dict[str, TriggerTiming] = {
    "before_skill_use": TriggerTiming.BEFORE_SKILL_USE,
    "after_as_attack": TriggerTiming.AFTER_SKILL_USE,
    "after_own_action": TriggerTiming.AFTER_SKILL_USE,
    "after_enemy_skill_use": TriggerTiming.AFTER_SKILL_USE,
    "after_ps_use": TriggerTiming.AFTER_SKILL_USE,
    "before_as_attacked": TriggerTiming.BEFORE_AS_ATTACKED,
    "before_any_attacked": TriggerTiming.BEFORE_ANY_ATTACKED,
    "before_enemy_as_attack": TriggerTiming.BEFORE_ENEMY_AS_ATTACK,
    "before_ally_as_attack": TriggerTiming.BEFORE_ALLY_AS_ATTACK,
    "after_as_attacked": TriggerTiming.AFTER_AS_ATTACKED,
    "after_ally_attacked": TriggerTiming.AFTER_ALLY_ATTACKED,
    "after_self_attacked": TriggerTiming.AFTER_SELF_ATTACKED,
    "after_as_attacked_ally": TriggerTiming.AFTER_AS_ATTACKED_ALLY,
    "after_ally_as_attack": TriggerTiming.AFTER_ALLY_AS_ATTACK,
    "on_battle_start": TriggerTiming.BATTLE_START,
    "on_turn_start": TriggerTiming.TURN_START,
    "on_turn_end": TriggerTiming.TURN_END,
    "on_ally_killed": TriggerTiming.PAWN_DIED,
    "on_linked_enemy_killed": TriggerTiming.PAWN_DIED,
    "on_pawn_died": TriggerTiming.PAWN_DIED,
    "on_kill": TriggerTiming.PAWN_KILLED,
    # 230248 アニマサージ: 「自身が敵を倒した際」= on_kill と同じく PAWN_KILLED。
    # PAWN_KILLED の owner==actor(killer) 判定により、他人・敵の撃破では発動しない。
    "on_pawn_killed": TriggerTiming.PAWN_KILLED,
    "on_any_kill": TriggerTiming.PAWN_ANY_KILL,
    "on_critical": TriggerTiming.PAWN_CAUSED_CRITICAL,
    # 「味方（同陣営、自身を含む）の攻撃が会心攻撃になるたびに発動」
    # （152301 PS1 130192「ご指名」状態の敵への味方の攻撃が会心攻撃になるたびに発動）
    "on_ally_critical": TriggerTiming.PAWN_CAUSED_CRITICAL,
    # 「敵の攻撃が会心攻撃になるたびに発動」（230567 会心くじき）
    "on_enemy_critical": TriggerTiming.PAWN_CAUSED_CRITICAL,
    "on_debuff_applied": TriggerTiming.PAWN_RECEIVED_AURA,
    "on_hp_below": TriggerTiming.HP_BELOW,
    "on_skill_use_count": TriggerTiming.SKILL_USE_COUNT,
    "on_unit_count_below": TriggerTiming.UNIT_COUNT_BELOW,
    "on_ally_charge_use": TriggerTiming.ALLY_CHARGE_USE,
    "on_cumulative_damage": TriggerTiming.CUMULATIVE_DAMAGE,
    "after_ps_received": TriggerTiming.AFTER_PS_RECEIVED,
}


# HP割合しきい値を持つ global_condition。value 欠落時のみ pct を読む
# （230011 は {"type":"ally_hp_below_exists","pct":50} のように pct だけを持つ）。
# 明示 value が常に優先。mark_count 等の非HP条件へ pct フォールバックを広げない。
_HP_PERCENT_CONDITION_TYPES = frozenset({
    "self_hp_percent", "front_ally_hp_below", "ally_hp_below",
    "ally_hp_below_exists", "hp_below", "enemy_hp_percent",
})
# ally_hp_below_exists は説明上「pct%未満」= 既定は厳格 <。
# データが inclusive:true を明示した場合だけ <= にする（230011 の境界用）。
# 旧来の HP 条件は既存動作を維持する。
_HP_STRICT_DEFAULT_CONDITION_TYPES = frozenset({"ally_hp_below_exists"})


def _hp_condition_threshold(condition: Dict, default: float = 40.0) -> float:
    """HP割合条件のしきい値を読む。明示 value 優先、欠落時のみ適格な条件で pct。

    返却値は割合（50 = 50%）。不正な型/欠落時は従来の既定値へフォールバックする。
    """
    if not isinstance(condition, dict):
        return float(default)
    raw = condition.get('value')
    if raw is None and condition.get('type') in _HP_PERCENT_CONDITION_TYPES:
        raw = condition.get('pct')
    if raw is None:
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _hp_condition_inclusive(condition: Dict, cond_type: str) -> bool:
    """HP『以下』条件が境界を含むか。

    優先順: 明示 operator (< / <=) > 明示 inclusive フラグ > cond_type 既定。
    既定は ally_hp_below_exists のみ厳格 (<)、その他は従来どおり (<=)。
    """
    operator = condition.get('operator')
    if operator in ('<', '<='):
        return operator == '<='
    inclusive = condition.get('inclusive')
    if inclusive is not None:
        return bool(inclusive)
    return cond_type not in _HP_STRICT_DEFAULT_CONDITION_TYPES


def _hp_condition_operator(condition: Dict, cond_type: str) -> str:
    """_check_condition 用の実効演算子。明示 operator を優先する。"""
    operator = condition.get('operator')
    if operator:
        return operator
    return '<=' if _hp_condition_inclusive(condition, cond_type) else '<'


def _hp_threshold_crossed(prev_pct: float, current_pct: float,
                          threshold: float, operator: str) -> bool:
    """HP割合がしきい値の境界を『今回のイベントで』跨いだか。

    <= : 上から境界へ到達（prev > T かつ current <= T）。
    <  : 境界ちょうどから下へ離脱（prev >= T かつ current < T）。
    """
    if operator == '<=':
        return prev_pct > threshold and current_pct <= threshold
    if operator == '<':
        return prev_pct >= threshold and current_pct < threshold
    return False


@dataclass
class TriggerContext:
    """触发器上下文"""
    timing: TriggerTiming
    battlefield: BattlefieldState

    actor: Optional[UnitState] = None
    targets: List[UnitState] = field(default_factory=list)
    triggered_by: Optional[UnitState] = None
    primary_target: Optional[UnitState] = None
    # 真正**挨打**的目标（damage/hp_ratio_damage/damage_special 的索敌结果）。
    # targets 可能被扩展进「非伤害效果的敌方目标」（如 spd_down 的索敌结果）以便
    # target_is_self 之类的条件能看到全部效果目标；但「身边的人是否挨打」这类判定
    # （target_is_front_ally）只能看真正挨打的人，否则会给没挨打的单位白挂 Evade。
    # 为空时回退到 targets（兼容旧调用）。
    attack_targets: List[UnitState] = field(default_factory=list)

    skill: Optional[Any] = None
    damage_map: Dict[str, int] = field(default_factory=dict)
    heal_map: Dict[str, int] = field(default_factory=dict)
    total_damage: int = 0  # 触发技能的总伤害（用于after_as_attack的total_damage_le条件）

    tags: Set[str] = field(default_factory=set)
    # For on_debuff_applied: set of target_ids that received a NEW knockout (not a refresh)
    new_knockout_target_ids: Set[str] = field(default_factory=set)
    # For on_debuff_applied: set of debuff effect types applied in this trigger
    # (used when target's debuffs may have been cleared by revival, e.g. tactical exercise)
    applied_debuff_types: Set[str] = field(default_factory=set)


@dataclass
class TriggerAction:
    """触发器产生的动作"""
    skill_id: int
    owner_id: str
    action_type: str
    parameters: Dict[str, Any] = field(default_factory=dict)
    instance: Any = None


@dataclass
class TriggerInstance:
    """待执行的触发器实例"""
    skill_id: int
    owner: UnitState
    priority: int


class TriggerService:
    """
    触发器服务
    负责全局扫描、条件检查和执行顺序排序
    """

    def __init__(self):
        self.data_loader = None
        self.skill_service = None
        self.damage_service = None
        # 同時発動制限新机制：5类战斗流程时机各自维护全局标志位
        # 当某时机内触发1个simultaneous_limit PS后设置True，该时机内其他simultaneous_limit PS不可触发
        # 由battle_flow_controller在时机开始时重置为False，PS成功执行后设置为True
        self._simultaneous_limit_triggered_in_phase: bool = False
        # 技能对级别互斥（exclusive_group）：同一group内的PS在该时机内只可触发1个
        # 与simultaneous_limit独立，不影响其他simultaneous_limit PS
        self._exclusive_group_triggered: Set[str] = set()
        # 130159 アクア・セービング: PS互斥机制（self_ps_lower_priority_than）
        # 记录当前phase内已成功执行的PS skill_id集合
        # 低优先级PS通过 self_ps_lower_priority_than 条件检查高优先级PS是否已触发
        self._triggered_ps_ids_in_phase: Set[int] = set()

    def set_data_loader(self, loader: Any):
        self.data_loader = loader

    def set_skill_service(self, skill_svc: Any):
        self.skill_service = skill_svc

    def set_damage_service(self, damage_svc: Any):
        self.damage_service = damage_svc

    def trigger_battle_start(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(TriggerTiming.BATTLE_START, battlefield)
        return self.check_triggers(TriggerTiming.BATTLE_START, ctx)

    def trigger_wave_start(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(TriggerTiming.WAVE_START, battlefield)
        return self.check_triggers(TriggerTiming.WAVE_START, ctx)

    def trigger_wave_end(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(TriggerTiming.WAVE_END, battlefield)
        return self.check_triggers(TriggerTiming.WAVE_END, ctx)

    def trigger_turn_start(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(TriggerTiming.TURN_START, battlefield)
        return self.check_triggers(TriggerTiming.TURN_START, ctx)

    def trigger_turn_start_preemptive(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        """Phase 1: 收集TURN_START先制技能（优先于非先制技能执行）"""
        ctx = TriggerContext(TriggerTiming.TURN_START, battlefield)
        return self.check_triggers(TriggerTiming.TURN_START, ctx, preemptive_filter=True)

    def trigger_turn_start_non_preemptive(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        """Phase 2: 收集TURN_START非先制技能（在先制技能执行后重新检查状态）"""
        ctx = TriggerContext(TriggerTiming.TURN_START, battlefield)
        return self.check_triggers(TriggerTiming.TURN_START, ctx, preemptive_filter=False)

    def trigger_turn_end(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(TriggerTiming.TURN_END, battlefield)
        return self.check_triggers(TriggerTiming.TURN_END, ctx)

    def trigger_before_skill_use(self, actor: UnitState, skill_id: int,
                                  battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.BEFORE_SKILL_USE, battlefield,
            actor=actor, skill=skill_id,
        )
        return self.check_triggers(TriggerTiming.BEFORE_SKILL_USE, ctx)

    def trigger_after_skill_use(self, actor: UnitState, skill_id: int,
                                 result: Dict, battlefield: BattlefieldState,
                                 primary_target: Optional[UnitState] = None) -> List[TriggerAction]:
        total_damage = result.get("total_damage", 0) if result else 0
        ctx = TriggerContext(
            TriggerTiming.AFTER_SKILL_USE, battlefield,
            actor=actor, skill=skill_id, primary_target=primary_target,
            total_damage=total_damage,
        )
        return self.check_triggers(TriggerTiming.AFTER_SKILL_USE, ctx)

    def trigger_after_own_action(self, actor: UnitState, skill_id: int,
                                  result: Dict, battlefield: BattlefieldState,
                                  primary_target: Optional[UnitState] = None) -> List[TriggerAction]:
        """自身行動後発動（after_own_action）：自身使用主动技能时触发（不依赖攻击行为）。
        与被攻撃反応同属 Phase1 按速度排序（如 夜会のプレリュード vs フレンジーキャノン）。
        """
        total_damage = result.get("total_damage", 0) if result else 0
        ctx = TriggerContext(
            TriggerTiming.AFTER_SKILL_USE, battlefield,
            actor=actor, skill=skill_id, primary_target=primary_target,
            total_damage=total_damage,
        )
        return self.check_triggers(TriggerTiming.AFTER_SKILL_USE, ctx,
                                    trigger_type_filter={'after_own_action'})

    def trigger_after_as_attack(self, actor: UnitState, skill_id: int,
                                 result: Dict, battlefield: BattlefieldState,
                                 primary_target: Optional[UnitState] = None) -> List[TriggerAction]:
        """AS攻撃後発動（after_as_attack）：自身用主动技能攻击后触发（依赖攻击行为）。
        属于 Phase3（主动技能结束后），在所有伤害相关触发器（on_critical/on_cumulative_damage/
        after_self_attacked 等）结算完之后执行（如 ハロウィン・オブ・ザ・デッド）。
        """
        total_damage = result.get("total_damage", 0) if result else 0
        ctx = TriggerContext(
            TriggerTiming.AFTER_SKILL_USE, battlefield,
            actor=actor, skill=skill_id, primary_target=primary_target,
            total_damage=total_damage,
        )
        return self.check_triggers(TriggerTiming.AFTER_SKILL_USE, ctx,
                                    trigger_type_filter={'after_as_attack', 'after_enemy_skill_use'})

    def trigger_after_ps_use(self, actor: UnitState, skill_id: int,
                              battlefield: BattlefieldState) -> List[TriggerAction]:
        """after_ps_use（101302 セントリフレイン130173）:「パッシブスキルを使用した後に発動」。

        自身がPSを実行した直後に触发（owner==actor、仅skill_type=2）。
        调用方（skill_service._run_after_ps_use_hook）负责排除刚执行的PS自身（防递归）。
        """
        ctx = TriggerContext(
            TriggerTiming.AFTER_SKILL_USE, battlefield,
            actor=actor, skill=skill_id,
        )
        return self.check_triggers(TriggerTiming.AFTER_SKILL_USE, ctx,
                                    trigger_type_filter={'after_ps_use'})

    def trigger_before_as_attacked(self, targets: List[UnitState],
                                     battlefield: BattlefieldState,
                                     attacker: Optional[UnitState] = None,
                                     skill_id: Optional[int] = None,
                                     attack_targets: Optional[List[UnitState]] = None) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.BEFORE_AS_ATTACKED, battlefield,
            targets=targets,
            actor=attacker,
            skill=skill_id,
            attack_targets=list(attack_targets) if attack_targets is not None else [],
        )
        return self.check_triggers(TriggerTiming.BEFORE_AS_ATTACKED, ctx)

    def trigger_before_any_attacked(self, targets: List[UnitState],
                                      battlefield: BattlefieldState,
                                      attacker: Optional[UnitState] = None,
                                      attack_targets: Optional[List[UnitState]] = None) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.BEFORE_ANY_ATTACKED, battlefield,
            targets=targets,
            actor=attacker,
            attack_targets=list(attack_targets) if attack_targets is not None else [],
        )
        return self.check_triggers(TriggerTiming.BEFORE_ANY_ATTACKED, ctx)

    def trigger_before_enemy_as_attack(self, actor: UnitState, skill_id: int,
                                        targets: List[UnitState],
                                        battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.BEFORE_ENEMY_AS_ATTACK, battlefield,
            actor=actor, skill=skill_id, targets=targets,
        )
        return self.check_triggers(TriggerTiming.BEFORE_ENEMY_AS_ATTACK, ctx)

    def trigger_before_ally_as_attack(self, actor: UnitState, skill_id: int,
                                        battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.BEFORE_ALLY_AS_ATTACK, battlefield,
            actor=actor, skill=skill_id,
        )
        return self.check_triggers(TriggerTiming.BEFORE_ALLY_AS_ATTACK, ctx)

    def trigger_after_as_attacked(self, targets: List[UnitState],
                                    battlefield: BattlefieldState,
                                    actor: Optional[UnitState] = None,
                                    primary_target: Optional[UnitState] = None) -> List[TriggerAction]:
        # triggered_by=primary_target: 被AS攻击的主目标（受伤单位）
        # 供 damage_taken_in_action_percent 条件读取 _damage_taken_in_action
        # (130158 ヒートアップ・ラブ / 230426 ヒートアップ・ラブ+)
        ctx = TriggerContext(
            TriggerTiming.AFTER_AS_ATTACKED, battlefield,
            targets=targets,
            actor=actor,
            primary_target=primary_target,
            triggered_by=primary_target,
        )
        return self.check_triggers(TriggerTiming.AFTER_AS_ATTACKED, ctx)

    def trigger_after_ally_attacked(self, targets: List[UnitState],
                                      battlefield: BattlefieldState,
                                      actor: Optional[UnitState] = None,
                                      primary_target: Optional[UnitState] = None) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.AFTER_ALLY_ATTACKED, battlefield,
            targets=targets,
            actor=actor,
            primary_target=primary_target,
        )
        return self.check_triggers(TriggerTiming.AFTER_ALLY_ATTACKED, ctx)

    def trigger_after_self_attacked(self, targets: List[UnitState],
                                      battlefield: BattlefieldState,
                                      actor: Optional[UnitState] = None,
                                      primary_target: Optional[UnitState] = None,
                                      triggered_by: Optional[UnitState] = None) -> List[TriggerAction]:
        """自身被攻击后触发：owner必须是被攻击的主目标
        triggered_by: 攻击发起者（用于 counter_damage 的 trigger_attacker 定位）
        """
        ctx = TriggerContext(
            TriggerTiming.AFTER_SELF_ATTACKED, battlefield,
            targets=targets,
            actor=actor,
            primary_target=primary_target,
            triggered_by=triggered_by,
        )
        return self.check_triggers(TriggerTiming.AFTER_SELF_ATTACKED, ctx)

    def trigger_after_as_attacked_ally(self, targets: List[UnitState],
                                         battlefield: BattlefieldState,
                                         actor: Optional[UnitState] = None,
                                         primary_target: Optional[UnitState] = None) -> List[TriggerAction]:
        """友方被AS技能攻击后触发（仅AS技能+主目标条件）"""
        ctx = TriggerContext(
            TriggerTiming.AFTER_AS_ATTACKED_ALLY, battlefield,
            targets=targets,
            actor=actor,
            primary_target=primary_target,
        )
        return self.check_triggers(TriggerTiming.AFTER_AS_ATTACKED_ALLY, ctx)

    def trigger_after_ally_as_attack(self, actor: UnitState, skill_id: int,
                                       targets: List[UnitState],
                                       battlefield: BattlefieldState,
                                       primary_target: Optional[UnitState] = None) -> List[TriggerAction]:
        """其他友方AS攻击后触发（同阵营、非自身、AS技能）

        追撃型PS（如 チェイスブレイダー）仅追击AS主目标：primary_target 阵亡时
        由 _match_trigger_timing 判定不触发。若调用方未显式传入 primary_target，
        从 targets[0] 推导（保持向后兼容）。
        """
        if primary_target is None and targets:
            primary_target = targets[0]
        ctx = TriggerContext(
            TriggerTiming.AFTER_ALLY_AS_ATTACK, battlefield,
            actor=actor, skill=skill_id,
            targets=targets,
            primary_target=primary_target,
        )
        return self.check_triggers(TriggerTiming.AFTER_ALLY_AS_ATTACK, ctx)

    def trigger_pawn_died(self, dead_units: List[UnitState],
                            battlefield: BattlefieldState,
                            killer: Optional[UnitState] = None) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.PAWN_DIED, battlefield,
            targets=dead_units,
            actor=killer,
        )
        return self.check_triggers(TriggerTiming.PAWN_DIED, ctx)

    def trigger_pawn_killed(self, killer: UnitState,
                              battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.PAWN_KILLED, battlefield,
            actor=killer,
        )
        return self.check_triggers(TriggerTiming.PAWN_KILLED, ctx)

    def trigger_pawn_any_kill(self, killer: UnitState,
                               battlefield: BattlefieldState) -> List[TriggerAction]:
        """敌方被击倒时触发：同阵营任意单位击杀均可触发（不限击杀者）"""
        ctx = TriggerContext(
            TriggerTiming.PAWN_ANY_KILL, battlefield,
            actor=killer,
        )
        return self.check_triggers(TriggerTiming.PAWN_ANY_KILL, ctx)

    def trigger_pawn_caused_critical(self, caster: UnitState,
                                     battlefield: BattlefieldState,
                                     count: int = 1,
                                     crit_target: Optional[UnitState] = None) -> List[TriggerAction]:
        caster.crit_counter += count
        _log.info("[TRIGGER] %s: crit_counter += %d => %d", caster.name, count, caster.crit_counter)
        ctx = TriggerContext(
            TriggerTiming.PAWN_CAUSED_CRITICAL, battlefield,
            actor=caster,
            primary_target=crit_target,
        )
        return self.check_triggers(TriggerTiming.PAWN_CAUSED_CRITICAL, ctx)

    def trigger_hp_below(self, battlefield: BattlefieldState,
                         damaged_units: Optional[List[UnitState]] = None) -> List[TriggerAction]:
        actions = []
        units_to_check = damaged_units if damaged_units else battlefield.get_all_units()
        
        # 收集所有跨越了阈值的单位，按PS owner分组
        # {owner_unit_id: [crossed_units]}
        crossed_by_owner: Dict[str, List[UnitState]] = {}
        
        for unit in units_to_check:
            if not unit.is_alive:
                continue
            
            current_hp_percent = (unit.current_hp / unit.max_hp) * 100
            thresholds = self._get_all_hp_below_thresholds(unit, battlefield)
            
            for threshold in sorted(thresholds, reverse=True):
                # <= 条件: 上から境界へ到達した時。 < 条件: 境界から下へ離脱した時。
                # 同じ閾値に <= と < の owner が混在しても、各条件の境界規則を守る。
                inclusive_crossed = unit.prev_hp_percent > threshold and current_hp_percent <= threshold
                strict_crossed = unit.prev_hp_percent >= threshold and current_hp_percent < threshold
                owner_ids = []
                crossed_modes = []
                if inclusive_crossed:
                    _inc_ids = self._get_hp_below_owners(unit, battlefield, threshold,
                                                         inclusive=True)
                    if _inc_ids:
                        owner_ids.extend(_inc_ids)
                        crossed_modes.append('<=')
                if strict_crossed:
                    _strict_ids = self._get_hp_below_owners(unit, battlefield, threshold,
                                                            inclusive=False)
                    if _strict_ids:
                        owner_ids.extend(_strict_ids)
                        crossed_modes.append('<')
                if owner_ids:
                    _log.info("[HP_BELOW] %s: HP从%.1f%%降至%.1f%%（阈值%.0f%%，%s），触发阈值跨越",
                              unit.name, unit.prev_hp_percent, current_hp_percent, threshold,
                              '/'.join(crossed_modes))
                    # 为每个owner记录跨阈值的unit（去重保序）
                    for oid in owner_ids:
                        if oid not in crossed_by_owner:
                            crossed_by_owner[oid] = []
                        if unit not in crossed_by_owner[oid]:
                            crossed_by_owner[oid].append(unit)
                    break  # 每个单位每次伤害事件只触发一次
        
        # 所有单位的prev_hp_percent必须在trigger condition检查前保持在受伤前状态
        # 因此延后到所有trigger action创建后再统一更新
        _prev_hp_updates = []  # [(unit, new_hp_percent), ...]
        for unit in units_to_check:
            if unit.is_alive:
                current_pct = (unit.current_hp / unit.max_hp) * 100 if unit.max_hp > 0 else 0
                if abs(unit.prev_hp_percent - current_pct) > 0.001:
                    _prev_hp_updates.append((unit, current_pct))
        
        # 为每个PS owner，从跨阈值的unit中选择最近的一个，创建单个trigger action
        for owner_id, crossed_units in crossed_by_owner.items():
            owner = next((u for u in battlefield.get_all_units() if u.unit_id == owner_id), None)
            if not owner or not owner.is_alive:
                continue
            # 选择最近的跨阈值单位（自身优先级最高，然后按曼哈顿距离排序）
            if len(crossed_units) > 1:
                def _dist_from_owner(u):
                    if u.unit_id == owner.unit_id:
                        return (0, 0)
                    # 用position name的FRONT/BACK和LEFT/CENTER/RIGHT计算大致距离
                    o_name = owner.position.name
                    u_name = u.position.name
                    o_row = 0 if 'FRONT' in o_name else 1
                    o_col = 0 if 'LEFT' in o_name else (1 if 'CENTER' in o_name else 2)
                    u_row = 0 if 'FRONT' in u_name else 1
                    u_col = 0 if 'LEFT' in u_name else (1 if 'CENTER' in u_name else 2)
                    return (abs(o_row - u_row) + abs(o_col - u_col), 0)
                crossed_units.sort(key=_dist_from_owner)
            nearest = crossed_units[0]
            _log.info("[HP_BELOW] %s: selected nearest crossed unit %s among %d",
                      owner.name, nearest.name, len(crossed_units))
            ctx = TriggerContext(TriggerTiming.HP_BELOW, battlefield, triggered_by=nearest)
            actions.extend(self.check_triggers(TriggerTiming.HP_BELOW, ctx))
        
        # trigger condition检查完成后，更新prev_hp_percent
        for unit, new_pct in _prev_hp_updates:
            unit.prev_hp_percent = new_pct
        
        return actions

    def _get_hp_below_owners(self, unit: UnitState, battlefield: BattlefieldState,
                             threshold: float, inclusive: Optional[bool] = None) -> List[str]:
        """返回跨越了指定HP阈值时应该触发的PS技能持有者unit_id列表
        
        根据各PS技能的global_condition.ally_filter字段和特殊条件类型决定：
        - ally_filter=ally(默认): 己方阵营持有者
        - ally_filter=enemy: 敌方阵营持有者
        - self_hp_percent: 仅当受伤单位就是PS持有者
        - front_ally_hp_below: 仅当受伤单位是PS持有者正前方友方
        """
        owner_ids = []
        for other_unit in battlefield.get_all_units():
            if not other_unit.is_alive or not self.data_loader:
                continue
            char_skills = self.data_loader.get_character_skills(other_unit.character_id)
            if not char_skills:
                if hasattr(other_unit, 'skills') and other_unit.skills:
                    char_skills = []
                    for sid in other_unit.skills:
                        sk = self.data_loader.get_skill_by_id(sid)
                        if sk:
                            char_skills.append(sk)
            if not char_skills:
                continue
            for skill in char_skills:
                if skill.skill_type != SkillType.PS.value:
                    continue
                parsed = self.data_loader.get_parsed_skill_data(skill.skill_id)
                if not parsed:
                    continue
                trigger_type = parsed.get('trigger_type')
                if trigger_type != 'on_hp_below':
                    continue
                condition = parsed.get('global_condition')
                if not isinstance(condition, dict):
                    continue
                cond_type = condition.get('type', '')
                val = _hp_condition_threshold(condition, 40.0)
                if abs(val - threshold) > 0.01:
                    continue
                # trigger_hp_below からは境界mode付きで呼ばれ、同じ閾値でも
                # <= の owner と < の owner を取り違えない。
                if inclusive is not None and _hp_condition_inclusive(condition, cond_type) != inclusive:
                    continue
                ally_filter = condition.get('ally_filter', 'ally')
                if ally_filter == 'ally' and other_unit.side != unit.side:
                    continue
                if ally_filter == 'enemy' and other_unit.side == unit.side:
                    continue
                # self_hp_percent: 仅当受伤单位就是PS持有者
                if cond_type == 'self_hp_percent':
                    if other_unit.unit_id == unit.unit_id:
                        owner_ids.append(other_unit.unit_id)
                # front_ally_hp_below: 仅当受伤单位是PS持有者正前方友方
                elif cond_type == 'front_ally_hp_below':
                    front_pos = _get_front_position(other_unit.position)
                    if front_pos and unit.position == front_pos:
                        owner_ids.append(other_unit.unit_id)
                else:
                    owner_ids.append(other_unit.unit_id)
        return owner_ids

    def _get_hp_below_threshold(self, unit: UnitState) -> float:
        """从单位拥有的PS技能配置中读取on_hp_below的HP阈值"""
        if not self.data_loader:
            return 40.0  # 默认值
        char_skills = self.data_loader.get_character_skills(unit.character_id)
        if not char_skills:
            if hasattr(unit, 'skills') and unit.skills:
                char_skills = []
                for sid in unit.skills:
                    sk = self.data_loader.get_skill_by_id(sid)
                    if sk:
                        char_skills.append(sk)
        if not char_skills:
            return 40.0
        for skill in char_skills:
            if skill.skill_type != SkillType.PS.value:
                continue
            parsed = self.data_loader.get_parsed_skill_data(skill.skill_id)
            if not parsed:
                continue
            trigger_type = parsed.get('trigger_type')
            if trigger_type == 'on_hp_below':
                condition = parsed.get('global_condition')
                if isinstance(condition, dict):
                    return _hp_condition_threshold(condition, 40.0)
        return 40.0  # 默认值

    def _get_all_hp_below_thresholds(self, unit: UnitState, battlefield: BattlefieldState) -> set:
        """收集所有相关PS技能的on_hp_below阈值，确保每个阈值都能被检测到跨越事件

        例如：受伤单位自身PS阈值为40%，但友方PS（再起律動）阈值为50%。
        如果HP从55%降到45%，只检查40%阈值不会触发，但50%阈值应该触发。

        根据各PS技能的global_condition.ally_filter字段决定收集哪个阵营的持有者阈值：
        - ally_filter=ally(默认): 收集己方阵营持有者的阈值
        - ally_filter=enemy: 收集敌方阵营持有者的阈值
        """
        thresholds = set()
        for other_unit in battlefield.get_all_units():
            if not other_unit.is_alive:
                continue
            if not self.data_loader:
                continue
            char_skills = self.data_loader.get_character_skills(other_unit.character_id)
            if not char_skills:
                if hasattr(other_unit, 'skills') and other_unit.skills:
                    char_skills = []
                    for sid in other_unit.skills:
                        sk = self.data_loader.get_skill_by_id(sid)
                        if sk:
                            char_skills.append(sk)
            if not char_skills:
                continue
            for skill in char_skills:
                if skill.skill_type != SkillType.PS.value:
                    continue
                parsed = self.data_loader.get_parsed_skill_data(skill.skill_id)
                if not parsed:
                    continue
                trigger_type = parsed.get('trigger_type')
                if trigger_type == 'on_hp_below':
                    condition = parsed.get('global_condition')
                    if isinstance(condition, dict):
                        cond_type = condition.get('type', '')
                        val = _hp_condition_threshold(condition, 40.0)
                        ally_filter = condition.get('ally_filter', 'ally')
                        # 根据ally_filter决定该持有者的阈值是否适用
                        if ally_filter == 'ally' and other_unit.side != unit.side:
                            continue
                        if ally_filter == 'enemy' and other_unit.side == unit.side:
                            continue
                        # self_hp_percent: 仅当受伤单位就是PS持有者时才相关
                        if cond_type == 'self_hp_percent':
                            if other_unit.unit_id == unit.unit_id:
                                thresholds.add(float(val))
                        # front_ally_hp_below: 仅当受伤单位是PS持有者正前方友方时才相关
                        elif cond_type == 'front_ally_hp_below':
                            front_pos = _get_front_position(other_unit.position)
                            if front_pos and unit.position == front_pos:
                                thresholds.add(float(val))
                        else:
                            thresholds.add(float(val))
        if not thresholds:
            thresholds.add(40.0)
        return thresholds

    def trigger_skill_use_count(self, actor: UnitState,
                                  battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(
            TriggerTiming.SKILL_USE_COUNT, battlefield,
            actor=actor,
        )
        return self.check_triggers(TriggerTiming.SKILL_USE_COUNT, ctx)

    def trigger_unit_count_below(self, battlefield: BattlefieldState) -> List[TriggerAction]:
        ctx = TriggerContext(TriggerTiming.UNIT_COUNT_BELOW, battlefield)
        return self.check_triggers(TriggerTiming.UNIT_COUNT_BELOW, ctx)

    def trigger_ally_charge_use(self, charger: UnitState, battlefield: BattlefieldState) -> List[TriggerAction]:
        """友方使用充能技能时触发"""
        ctx = TriggerContext(TriggerTiming.ALLY_CHARGE_USE, battlefield)
        ctx.actor = charger
        return self.check_triggers(TriggerTiming.ALLY_CHARGE_USE, ctx)

    def trigger_cumulative_damage(self, battlefield: BattlefieldState,
                                   damaged_units: Optional[List[UnitState]] = None,
                                   per_hit_reset_values: Optional[Dict[str, int]] = None) -> List[TriggerAction]:
        """累计伤害达到阈值时触发

        检查指定单位（或所有单位）的累计HP伤害是否达到阈值。
        阈值从PS技能配置的global_condition.value读取（百分比形式，如10表示10%最大HP）。
        计数器清除时机：
        - PS成功执行后：在_execute_trigger_actions/_execute_global_trigger_actions中清除
        - PP不足无法执行时：同样在上述方法中check_skill_cost失败分支清除
        per_hit_reset_values: Dict[unit_id, reset_value] — per-hit replay結果による
        PP不足時のリセット値（中間hit→excess、最終hit→0）。Noneの場合は従来通り0にリセット。
        """
        actions = []
        units_to_check = damaged_units if damaged_units else battlefield.get_all_units()
        # 同一イベント（同じtrigger_cumulative_damage呼び出し）内で同じPSを1回だけ収集する。
        # 複数味方が同時に閾値到達（複数同時倒下等）しても発動は1回のみ
        # （シャドウグー230491: 複数同時倒下でも暗闇は1体にだけ付与）。
        _ally_ps_actions = {}  # (owner_id, skill_id) -> 既に収集済みのaction
        for unit in units_to_check:
            # 直接型on_cumulative_damage（自身の累計）：死亡単位はPSを発動できないためスキップ。
            # 味方累計型（他の味方が累計…、シャドウグー230491等）：被弾味方が一撃で死亡しても
            # ダメージは「受けた」ものであり、PSオーナーが生存していれば発動する
            # （死亡した被弾単位のスキップは味方累計スキャンのみに限定）。
            if unit.is_alive:
                # 从PS技能配置中读取累计伤害阈值
                threshold = self._get_cumulative_damage_threshold(unit)
                if threshold is not None:
                    # 检查累计HP伤害是否达到阈值
                    threshold_value = unit.max_hp * threshold / 100
                    _log.info("[CUMULATIVE_DMG_CHECK] %s: cumulative_hp_damage=%d, threshold=%.0f (max_hp=%d * %d%%), exceeded=%s",
                              unit.name, unit.cumulative_hp_damage, threshold_value, unit.max_hp, threshold,
                              unit.cumulative_hp_damage >= threshold_value)
                    if unit.cumulative_hp_damage >= threshold_value:
                        _log.info("[CUMULATIVE_DMG] %s: cumulative_hp_damage=%d >= threshold=%.0f (max_hp=%d * %d%%), triggering",
                                  unit.name, unit.cumulative_hp_damage, threshold_value, unit.max_hp, threshold)
                        # per-hit reset valueをaction.parametersに付与
                        _reset_val = 0  # デフォルト（単hit等）
                        if per_hit_reset_values and unit.unit_id in per_hit_reset_values:
                            _reset_val = per_hit_reset_values[unit.unit_id]
                        ctx = TriggerContext(TriggerTiming.CUMULATIVE_DAMAGE, battlefield, triggered_by=unit)
                        _new_actions = self.check_triggers(TriggerTiming.CUMULATIVE_DAMAGE, ctx)
                        for _a in _new_actions:
                            _a.parameters['cumulative_pp_zero_reset'] = _reset_val
                        actions.extend(_new_actions)

            # 130159 アクア・セービング: 检查同阵营友方的 on_cumulative_damage PS
            # （ally_cumulative_damage_percent 条件，triggered_by=damaged_unit）
            # 被弾単位が死亡していても走査する（一撃死でも累計閾値到達は発動条件）
            _ally_triggers = self._get_ally_cumulative_damage_triggers(unit, battlefield)
            for (_ps_owner, _ally_threshold, _mark_name) in _ally_triggers:
                # 检查damaged_unit是否持有指定mark（若mark_name为None则不检查）
                _mark_ok = True
                if _mark_name:
                    _mark_ok = any(
                        b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == _mark_name
                        for b in unit.buffs
                    ) or any(
                        d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == _mark_name
                        for d in unit.debuffs
                    )
                if not _mark_ok:
                    _log.info("[ALLY_CUMULATIVE_DMG] %s: lacks mark '%s', skip (ps_owner=%s)",
                              unit.name, _mark_name, _ps_owner.name)
                    continue
                # 检查累计伤害是否达到阈值
                if unit.cumulative_hp_damage >= _ally_threshold:
                    _log.info("[ALLY_CUMULATIVE_DMG] %s: cumulative_hp_damage=%d >= threshold=%.0f, triggering (ps_owner=%s, mark='%s')",
                              unit.name, unit.cumulative_hp_damage, _ally_threshold, _ps_owner.name, _mark_name or 'any')
                    _reset_val = 0
                    if per_hit_reset_values and unit.unit_id in per_hit_reset_values:
                        _reset_val = per_hit_reset_values[unit.unit_id]
                    ctx = TriggerContext(TriggerTiming.CUMULATIVE_DAMAGE, battlefield, triggered_by=unit)
                    _new_actions = self.check_triggers(TriggerTiming.CUMULATIVE_DAMAGE, ctx)
                    for _a in _new_actions:
                        _a.parameters['cumulative_pp_zero_reset'] = _reset_val
                        _ps_key = (_a.owner_id, _a.skill_id)
                        _kept = _ally_ps_actions.get(_ps_key)
                        if _kept is not None:
                            # 同一イベント内に同一PSを既に収集済み（複数味方が同時に閾値到達）：
                            # 発動は1回のみ。追加で越えた被弾単位をmergedリストに記録し、
                            # PS実行後に全員分のカウンターをリセットする（残留すると
                            # 次回の全スキャンで再収集されてしまう）。
                            _kept.parameters.setdefault('cumulative_triggered_by', []).append(unit)
                            _log.info("[ALLY_CUMULATIVE_DMG] %s: PS[%s] already collected in this event, merged into single trigger (ps_owner=%s)",
                                      unit.name, _a.skill_id, _ps_owner.name)
                            continue
                        # 味方累計型：被弾単位リスト（triggered_by）を記録し、PS成功後に
                        # 全員のカウンターをリセットして「たびに」の再装填を実現
                        _a.parameters['cumulative_triggered_by'] = [unit]
                        _ally_ps_actions[_ps_key] = _a
                        actions.append(_a)

        return actions

    def _get_cumulative_damage_threshold(self, unit: UnitState) -> Optional[float]:
        """从单位拥有的PS技能配置中读取on_cumulative_damage的阈值（百分比）"""
        if not self.data_loader:
            _log.info("[CUMULATIVE_DMG_THRESHOLD] %s: no data_loader", unit.name)
            return None
        char_skills = self.data_loader.get_character_skills(unit.character_id)
        if not char_skills:
            if hasattr(unit, 'skills') and unit.skills:
                char_skills = []
                for sid in unit.skills:
                    sk = self.data_loader.get_skill_by_id(sid)
                    if sk:
                        char_skills.append(sk)
        if not char_skills:
            _log.info("[CUMULATIVE_DMG_THRESHOLD] %s: no char_skills (character_id=%s)", unit.name, unit.character_id)
            return None
        for skill in char_skills:
            if skill.skill_type != SkillType.PS.value:
                continue
            parsed = self.data_loader.get_parsed_skill_data(skill.skill_id)
            if not parsed:
                _log.info("[CUMULATIVE_DMG_THRESHOLD] %s: no parsed data for skill %d", unit.name, skill.skill_id)
                continue
            trigger_type = parsed.get('trigger_type')
            if trigger_type == 'on_cumulative_damage':
                condition = parsed.get('global_condition')
                if isinstance(condition, dict):
                    cond_type = condition.get('type')
                    # 直接型: cumulative_damage_percent
                    if cond_type == 'cumulative_damage_percent':
                        val = condition.get('value', 10)
                        _log.info("[CUMULATIVE_DMG_THRESHOLD] %s: skill %d threshold=%s%%", unit.name, skill.skill_id, val)
                        return float(val)
                    # 复合型: condition_list 中查找 cumulative_damage_percent 子条件
                    if cond_type == 'condition_list':
                        for sub in condition.get('conditions', []):
                            if isinstance(sub, dict) and sub.get('type') == 'cumulative_damage_percent':
                                val = sub.get('value', 10)
                                _log.info("[CUMULATIVE_DMG_THRESHOLD] %s: skill %d threshold=%s%% (from condition_list)", unit.name, skill.skill_id, val)
                                return float(val)
        _log.info("[CUMULATIVE_DMG_THRESHOLD] %s: no on_cumulative_damage PS found among %d skills", unit.name, len(char_skills))
        return None

    def _get_ally_cumulative_damage_triggers(self, unit: UnitState, battlefield: BattlefieldState) -> List[tuple]:
        """130159 アクア・セービング: 扫描同阵营友方（含自身）的 on_cumulative_damage PS，
        检查是否含 ally_cumulative_damage_percent 条件。

        返回 [(ps_owner, threshold_value, mark_name), ...] 列表：
        - ps_owner: 持有PS的友方单位
        - threshold_value: 阈值（绝对值，= max_hp * pct / 100）
        - mark_name: 需要damaged_unit持有的mark名称（从 check_other_allies_with_mark 条件提取）
        """
        from ...entities_v2.enums import Side as _SideAC
        results = []
        if not self.data_loader:
            return results
        ally_team = (battlefield.friend_team
                     if unit.side == _SideAC.ALLY
                     else battlefield.enemy_team)
        for ally in ally_team:
            if not ally.is_alive:
                continue
            char_skills = self.data_loader.get_character_skills(ally.character_id)
            if not char_skills:
                if hasattr(ally, 'skills') and ally.skills:
                    char_skills = []
                    for sid in ally.skills:
                        sk = self.data_loader.get_skill_by_id(sid)
                        if sk:
                            char_skills.append(sk)
            if not char_skills:
                continue
            for skill in char_skills:
                if skill.skill_type != SkillType.PS.value:
                    continue
                parsed = self.data_loader.get_parsed_skill_data(skill.skill_id)
                if not parsed:
                    continue
                if parsed.get('trigger_type') != 'on_cumulative_damage':
                    continue
                gc = parsed.get('global_condition')
                if not isinstance(gc, dict):
                    continue
                # 从 and/condition_list 中提取 ally_cumulative_damage_percent 和 check_other_allies_with_mark
                _conds = []
                if gc.get('type') == 'and':
                    _conds = gc.get('conditions', [])
                elif gc.get('type') == 'condition_list':
                    _conds = gc.get('conditions', [])
                elif gc.get('type') == 'ally_cumulative_damage_percent':
                    _conds = [gc]
                _threshold_pct = None
                _mark_name = None
                for sub in _conds:
                    if not isinstance(sub, dict):
                        continue
                    if sub.get('type') == 'ally_cumulative_damage_percent':
                        _threshold_pct = float(sub.get('value', 0))
                    elif sub.get('type') in ('check_other_allies_with_mark',
                                             'check_allies_with_mark'):
                        _mark_name = sub.get('mark_name', '')
                if _threshold_pct is None:
                    continue
                # threshold_value 基于damaged unit的max_hp（unit参数），而非PS owner的max_hp
                threshold_value = unit.max_hp * _threshold_pct / 100
                results.append((ally, threshold_value, _mark_name))
                _log.info("[ALLY_CUMULATIVE_DMG] PS owner=%s, damaged=%s, threshold=%.0f (%.0f%% of %s max_hp=%d), mark='%s'",
                          ally.name, unit.name, threshold_value, _threshold_pct, unit.name, unit.max_hp, _mark_name or 'any')
        return results

    def trigger_pawn_received_aura(self, battlefield: BattlefieldState,
                                   affected_unit_ids: List[str] = None,
                                   actor: Optional[UnitState] = None,
                                   new_knockout_target_ids: Set[str] = None,
                                   applied_debuff_types: Set[str] = None) -> List[TriggerAction]:
        ctx = TriggerContext(TriggerTiming.PAWN_RECEIVED_AURA, battlefield)
        if affected_unit_ids:
            ctx.targets = [u for u in battlefield.get_all_units() if u.unit_id in affected_unit_ids]
        if actor:
            ctx.actor = actor
        if new_knockout_target_ids:
            ctx.new_knockout_target_ids = new_knockout_target_ids
            # Set primary_target to the first new knockout target (for PS2 damage targeting)
            for t in ctx.targets:
                if t.unit_id in new_knockout_target_ids:
                    ctx.primary_target = t
                    break
        elif ctx.targets:
            # For on_debuff_applied (non-knockout): set primary_target to the first target
            # so debuff_applied_target can resolve correctly.
            # 优先选择非actor自身的目标（避免130125等"其他友方被上debuff"类技能
            # 把primary_target误设为施法者自身，导致remove_debuff作用于自身）
            if actor:
                non_actor_targets = [t for t in ctx.targets if t.unit_id != actor.unit_id]
                ctx.primary_target = non_actor_targets[0] if non_actor_targets else ctx.targets[0]
            else:
                ctx.primary_target = ctx.targets[0]
        if applied_debuff_types:
            ctx.applied_debuff_types = applied_debuff_types
        return self.check_triggers(TriggerTiming.PAWN_RECEIVED_AURA, ctx)

    def trigger_after_ps_received(self, ps_caster: UnitState,
                                  received_targets: List[UnitState],
                                  battlefield: BattlefieldState) -> List[TriggerAction]:
        """自身が他の味方からパッシブスキルを受けた後トリガー (130040 エクストラ・パワーアップ！)

        Args:
            ps_caster: PSを発動した元の味方(「他の味方」)
            received_targets: PSの非damage効果の対象となった味方のリスト
        """
        if not received_targets:
            return []
        actions: List[TriggerAction] = []
        # 各対象unit毎に個別にトリガー(各々のunitが自身にPSを受けたかを判定)
        for target_unit in received_targets:
            if not target_unit.is_alive:
                continue
            # ctx.actor = ps_caster(発動者)、ctx.targets = [target_unit](受け取った自身)
            # トリガー候補はtarget_unit自身が持つafter_ps_received型PS
            ctx = TriggerContext(TriggerTiming.AFTER_PS_RECEIVED, battlefield,
                                 actor=ps_caster, targets=[target_unit],
                                 primary_target=target_unit)
            actions.extend(self.check_triggers(TriggerTiming.AFTER_PS_RECEIVED, ctx))
        return actions

    def check_triggers(self, timing: TriggerTiming, context: TriggerContext,
                        preemptive_filter: Optional[bool] = None,
                        trigger_type_filter: Optional[Set[str]] = None) -> List[TriggerAction]:
        if not self.data_loader:
            return []

        candidates: List[TriggerInstance] = []

        for unit in context.battlefield.get_all_units():
            if not unit.is_alive:
                continue
            if unit.is_stunned or unit.is_frozen or unit.is_charging:
                continue
            # 混乱/幻惑中：PS触发器完全不评估（技能被过滤不能使用）
            if getattr(unit, 'is_confused', False) or getattr(unit, 'is_genwaku', False):
                continue

            char_skills = self.data_loader.get_character_skills(unit.character_id)
            if not char_skills:
                # 回退：部分敌方单位（如战术演习）的character_id不在character_skills
                # 或enemy_skills中，但unit.skills已正确填充。从unit.skills解析技能数据。
                if hasattr(unit, 'skills') and unit.skills:
                    char_skills = []
                    for sid in unit.skills:
                        sk = self.data_loader.get_skill_by_id(sid)
                        if sk:
                            char_skills.append(sk)
                if not char_skills:
                    continue

            for skill in char_skills:
                if skill.skill_type != SkillType.PS.value:
                    continue

                parsed = self.data_loader.get_parsed_skill_data(skill.skill_id)
                if not parsed:
                    continue

                # trigger_type_filter: 仅匹配指定的 trigger_type（用于区分 after_as_attack/after_own_action）
                if trigger_type_filter is not None:
                    tt = parsed.get('trigger_type')
                    if tt not in trigger_type_filter:
                        continue

                if unit.skill_cooldowns.get(skill.skill_id, 0) > 0:
                    _log.info("[TRIGGER_CD] %s PS[%s](id=%d) on cooldown: %s",
                              unit.name, skill.name, skill.skill_id, dict(unit.skill_cooldowns))
                    continue

                # once_per_battle: 整个战斗中只触发一次的PS（如130165 いっしょにがんばる）
                if parsed.get('once_per_battle') and skill.skill_id in unit.once_per_battle_triggered:
                    _log.info("[TRIGGER_ONCE_PER_BATTLE] %s PS[%s](id=%d) already triggered this battle, skip",
                              unit.name, skill.name, skill.skill_id)
                    continue

                # once_per_action: 同一「行动」内只发动一次的PS（如230500 ランパートシャッター+）。
                # 「一次行动」= 行动单位不变（该单位开始行动 → 下一个单位开始行动），
                # 因此同一行动内其他单位追击再次命中时不得重复发动、也不得重复生效格挡。
                # 计数在 _execute_unit_action 开始时清空；仅成功执行后标记。
                if parsed.get('once_per_action') and skill.skill_id in unit.once_per_action_triggered:
                    _log.info("[TRIGGER_ONCE_PER_ACTION] %s PS[%s](id=%d) already triggered this action, skip",
                              unit.name, skill.name, skill.skill_id)
                    continue

                if not self._match_trigger_timing(parsed, timing, context, unit):
                    continue

                if not self._check_condition(parsed, unit, timing, context):
                    continue

                prio = self.calculate_priority(unit)
                candidates.append(TriggerInstance(
                    skill_id=skill.skill_id,
                    owner=unit,
                    priority=prio,
                ))
                _log.info("[TRIGGER] %s PS[%s] (id=%d) matched timing=%s",
                          unit.name, skill.name, skill.skill_id, timing.name)

        # 先制效果分阶段过滤：TURN_START时，先制技能先于非先制技能分两阶段收集
        # Phase 1: 收集先制技能 → 执行 → Phase 2: 重新收集非先制技能（状态可能已变化）
        if preemptive_filter is not None and timing == TriggerTiming.TURN_START:
            filtered: List[TriggerInstance] = []
            for cand in candidates:
                parsed = self.data_loader.get_parsed_skill_data(cand.skill_id)
                is_pre = False
                if parsed:
                    for block in parsed.get('effect_blocks', []):
                        for eff in block.get('effects', []):
                            if eff.get('flags', {}).get('is_preemptive'):
                                is_pre = True
                                break
                        if is_pre:
                            break
                if is_pre == preemptive_filter:
                    filtered.append(cand)
            candidates = filtered

        return self._process_candidates(candidates, context)

    def _match_trigger_timing(self, parsed: Dict, timing: TriggerTiming,
                               context: TriggerContext, owner: UnitState) -> bool:
        trigger_type = parsed.get('trigger_type')
        if not trigger_type:
            return False

        expected = TRIGGER_TYPE_MAP.get(trigger_type)
        if expected is None:
            try:
                expected = TriggerTiming(trigger_type)
            except ValueError:
                _log.info("[TRIGGER_MATCH] %s: unknown trigger_type=%s", owner.name, trigger_type)
                return False

        if expected != timing:
            return False

        if timing == TriggerTiming.BEFORE_SKILL_USE:
            if context.actor is None:
                return False
            if owner.unit_id != context.actor.unit_id:
                return False
            # before_skill_use仅限AS技能(skill_type=1)触发，EX/PS技能不触发
            if context.skill is not None and self.data_loader:
                skill_data = self.data_loader.get_skill_by_id(context.skill)
                if skill_data and skill_data.skill_type != SkillType.AS.value:
                    _log.info("[TRIGGER_MATCH] %s: BEFORE_SKILL_USE blocked (skill %d is not AS type=%d)",
                              owner.name, context.skill, skill_data.skill_type if skill_data else -1)
                    return False
            return True

        if timing == TriggerTiming.AFTER_SKILL_USE:
            if context.actor is None:
                return False
            # after_enemy_skill_use: 「観察」状態の敵がアクティブスキルを使用した後に発動
            # （130170 コーリングナース）: ownerの逆阵营单位がASを使用した直後に触发
            if parsed.get('trigger_type') == 'after_enemy_skill_use':
                if context.actor.side == owner.side:
                    _log.info("[TRIGGER_MATCH] %s: AFTER_SKILL_USE blocked (after_enemy_skill_use but actor %s is same side)",
                              owner.name, context.actor.name)
                    return False
            elif owner.unit_id != context.actor.unit_id:
                return False
            # after_as_attack仅限AS技能(skill_type=1)触发，EX/PS技能不触发
            # 除非PS配置了allow_ex_trigger: true（如「徹底的にやってやろうじゃん！」）
            # after_ps_use（101302 セントリフレイン）仅限PS技能(skill_type=2)触发
            allow_ex = parsed.get('allow_ex_trigger', False) if parsed else False
            if context.skill is not None and self.data_loader:
                skill_data = self.data_loader.get_skill_by_id(context.skill)
                if skill_data:
                    if parsed.get('trigger_type') == 'after_ps_use':
                        if skill_data.skill_type != SkillType.PS.value:
                            _log.info("[TRIGGER_MATCH] %s: AFTER_SKILL_USE blocked (after_ps_use but skill %d is not PS type=%d)",
                                      owner.name, context.skill, skill_data.skill_type)
                            return False
                    elif skill_data.skill_type == SkillType.AS.value:
                        pass  # AS always allowed
                    elif skill_data.skill_type == SkillType.EX.value and allow_ex:
                        pass  # EX allowed when flag set
                    else:
                        _log.info("[TRIGGER_MATCH] %s: AFTER_SKILL_USE blocked (skill %d is not AS type=%d, allow_ex=%s)",
                                  owner.name, context.skill, skill_data.skill_type, allow_ex)
                        return False
            # after_as_attack（自身AS攻撃後）要求触发的技能为「攻击技能」（含伤害效果）。
            # 支援型AS（纯护盾/治疗/增益，无 damage 效果）不属于「攻撃」，不应触发追击型PS
            # （如敌方 230498 ストレラ+ 在使用 ヴォルコワの血脈∞ 加盾回血后被误触发）。
            # after_ps_use / after_enemy_skill_use 语义不同（PS使用後 / 敵のAS使用後），不适用此限制。
            if (parsed.get('trigger_type') == 'after_as_attack'
                    and context.skill is not None and self.data_loader):
                trigger_skill_parsed = self.data_loader.get_parsed_skill_data(context.skill)
                has_damage_effect = any(
                    e.get('effect_type') in ATTACK_DAMAGE_EFFECT_TYPES
                    for block in (trigger_skill_parsed or {}).get('effect_blocks', [])
                    for e in block.get('effects', [])
                )
                if not has_damage_effect:
                    _log.info("[TRIGGER_MATCH] %s: AFTER_SKILL_USE blocked "
                              "(after_as_attack but skill %d has no damage effect)",
                              owner.name, context.skill)
                    return False
            # debuff_applied_target 类型的 PS（如「アーマー・ジャム」130027/230076/230315）
            # 依赖 AS 主目标（primary_target）作为 debuff 施加对象。
            # 技能描述「自身が攻撃した対象」明确要求目标是 AS 攻击对象，
            # 若 AS 击杀目标（primary_target 死亡），则无有效施加对象，PS 不应触发
            # （不消耗 PP、不进冷却、不执行），而非触发后跳过效果。
            if parsed and context.primary_target is not None:
                for block in parsed.get('effect_blocks', []):
                    for eff in block.get('effects', []):
                        if eff.get('target_type') == 'debuff_applied_target':
                            if not context.primary_target.is_alive:
                                _log.info("[TRIGGER_MATCH] %s: AFTER_SKILL_USE blocked (debuff_applied_target primary_target %s is dead)",
                                          owner.name, context.primary_target.name)
                                return False
            return True

        if timing == TriggerTiming.BEFORE_AS_ATTACKED:
            if not context.targets:
                return False
            # 只有敌方攻击己方时才触发：攻击者与PS owner不同阵营
            if context.actor is not None:
                if context.actor.side == owner.side:
                    _log.info("[TRIGGER_MATCH] %s: BEFORE_AS_ATTACKED blocked (attacker %s is same side)",
                              owner.name, context.actor.name)
                    return False
            # before_as_attacked仅限AS技能(skill_type=1)触发，EX/PS技能不触发
            # （针对性修复：技能「油断は禁物ですよ」等防御反应型PS不应在EX技能前触发）
            # 除非PS配置了allow_ex_trigger: true（保留扩展性）
            allow_ex = parsed.get('allow_ex_trigger', False) if parsed else False
            if context.skill is not None and self.data_loader:
                skill_data = self.data_loader.get_skill_by_id(context.skill)
                if skill_data:
                    if skill_data.skill_type == SkillType.AS.value:
                        pass  # AS always allowed
                    elif skill_data.skill_type == SkillType.EX.value and allow_ex:
                        pass  # EX allowed when flag set
                    else:
                        _log.info("[TRIGGER_MATCH] %s: BEFORE_AS_ATTACKED blocked (skill %d is not AS type=%d, allow_ex=%s)",
                                  owner.name, context.skill, skill_data.skill_type, allow_ex)
                        return False
            # 援护类PS技能：如果攻击目标只有PS持有者本人，没有其他友方可保护，则不触发
            if self._is_cover_ps(parsed):
                has_other_ally = any(t.unit_id != owner.unit_id and t.side == owner.side
                                     for t in context.targets)
                if not has_other_ally:
                    _log.info("[TRIGGER_MATCH] %s: BEFORE_AS_ATTACKED blocked (cover PS but no ally to protect)",
                              owner.name)
                    return False
            return True

        if timing == TriggerTiming.BEFORE_ANY_ATTACKED:
            if not context.targets:
                return False
            # 只有敌方攻击己方时才触发：攻击者与PS owner不同阵营
            if context.actor is not None:
                if context.actor.side == owner.side:
                    _log.info("[TRIGGER_MATCH] %s: BEFORE_ANY_ATTACKED blocked (attacker %s is same side)",
                              owner.name, context.actor.name)
                    return False
            # 援护类PS技能：如果攻击目标只有PS持有者本人，没有其他友方可保护，则不触发
            if self._is_cover_ps(parsed):
                has_other_ally = any(t.unit_id != owner.unit_id and t.side == owner.side
                                     for t in context.targets)
                if not has_other_ally:
                    _log.info("[TRIGGER_MATCH] %s: BEFORE_ANY_ATTACKED blocked (cover PS but no ally to protect)",
                              owner.name)
                    return False
            return True

        if timing == TriggerTiming.BEFORE_ENEMY_AS_ATTACK:
            # 只有敌方带有伤害的攻击才会触发
            if context.actor is None:
                return False
            if context.actor.side == owner.side:
                return False
            # 检查攻击是否带有伤害效果
            skill_id = context.skill
            if skill_id is None:
                return False
            skill_data = self.data_loader.get_skill_by_id(skill_id)
            if skill_data is None:
                return False
            parsed = self.data_loader.get_parsed_skill_data(skill_id) if hasattr(self.data_loader, 'get_parsed_skill_data') else None
            if parsed is None:
                # Fallback: check resolved data
                resolver = getattr(self, '_resolver', None)
                if resolver is None:
                    from ..skill_data_resolver import SkillDataResolver
                    resolver = SkillDataResolver(self.data_loader)
                    self._resolver = resolver
                resolved = resolver.resolve(skill_id, 1)
                if resolved is None:
                    return False
                has_damage = any(e.effect_type in ATTACK_DAMAGE_EFFECT_TYPES
                                 for block in resolved.effect_blocks for e in block.effects)
            else:
                has_damage = any(e.get("effect_type") in ATTACK_DAMAGE_EFFECT_TYPES
                                 for block in parsed.get("effect_blocks", [])
                                 for e in block.get("effects", []))
            if not has_damage:
                _log.info("[TRIGGER_MATCH] %s: BEFORE_ENEMY_AS_ATTACK blocked (skill %d has no damage)", owner.name, skill_id)
                return False
            return True

        if timing == TriggerTiming.BEFORE_ALLY_AS_ATTACK:
            if context.actor is None:
                return False
            if owner.side != context.actor.side or owner.unit_id == context.actor.unit_id:
                return False
            # 仅限AS技能(skill_type=1)触发，PS/EX技能不触发
            if context.skill is not None and self.data_loader:
                skill_data = self.data_loader.get_skill_by_id(context.skill)
                if skill_data and skill_data.skill_type != SkillType.AS.value:
                    _log.info("[TRIGGER_MATCH] %s: BEFORE_ALLY_AS_ATTACK blocked (skill %d is not AS type=%d)",
                              owner.name, context.skill, skill_data.skill_type if skill_data else -1)
                    return False
                # 仅限伤害类AS技能触发（effect_blocks中包含damage效果）
                # 附魔伤害（アタックアンプリファイ、追撃符等）只应给伤害技能附魔
                parsed_skill = self.data_loader.get_parsed_skill_data(context.skill)
                if parsed_skill:
                    effect_blocks = parsed_skill.get('effect_blocks', [])
                    has_damage_effect = any(
                        e.get('effect_type') in ATTACK_DAMAGE_EFFECT_TYPES
                        for block in effect_blocks
                        for e in block.get('effects', [])
                    )
                    if not has_damage_effect:
                        _log.info("[TRIGGER_MATCH] %s: BEFORE_ALLY_AS_ATTACK blocked (skill %d has no damage effect)",
                                  owner.name, context.skill)
                        return False
            # Check if skill targets ally_front - if so, restrict to front-position unit only
            # (e.g. 追撃符: owner in back row, actor must be same-column front row)
            effect_blocks = parsed.get('effect_blocks', [])
            has_ally_front_target = any(
                e.get('target_type') == 'ally_front'
                for block in effect_blocks
                for e in block.get('effects', [])
            )
            if has_ally_front_target:
                front_pos = _get_front_position(owner.position)
                if front_pos is None or context.actor.position != front_pos:
                    _log.info("[TRIGGER_MATCH] %s: BEFORE_ALLY_AS_ATTACK blocked (skill targets ally_front, actor %s not at front position %s)",
                              owner.name, context.actor.name, front_pos)
                    return False
            return True

        if timing == TriggerTiming.AFTER_AS_ATTACKED:
            if not context.targets:
                return False
            # 仅主目标（AS技能的第一索敌目标）触发
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                return False
            if owner.unit_id != primary.unit_id:
                _log.info("[TRIGGER_MATCH] %s: AFTER_AS_ATTACKED blocked (owner is not primary target %s)",
                          owner.name, primary.name)
                return False
            return True

        if timing == TriggerTiming.AFTER_ALLY_ATTACKED:
            if context.actor is None:
                return False
            # Attacker must be an enemy (different side from the PS owner)
            if context.actor.side == owner.side:
                return False
            # Determine the primary target of the attack
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                return False
            # The primary target must be an ally (same side as the PS owner)
            if primary.side != owner.side:
                return False
            return True

        if timing == TriggerTiming.AFTER_SELF_ATTACKED:
            if context.actor is None:
                return False
            # Attacker must be an enemy
            if context.actor.side == owner.side:
                return False
            # 被攻撃後発動：被任何技能攻击都算（不限AS、不限主目标）
            # 与 AFTER_AS_ATTACKED（被AS技能攻撃後発動，仅AS主目标）不同，
            # AFTER_SELF_ATTACKED 只要PS持有者是被攻击目标之一即触发
            if context.targets:
                return any(t.unit_id == owner.unit_id for t in context.targets)
            # Fallback: 若未提供targets，回退到primary_target检查
            primary = context.primary_target
            if primary is None:
                return False
            return primary.unit_id == owner.unit_id

        if timing == TriggerTiming.AFTER_AS_ATTACKED_ALLY:
            # 友方被AS技能攻击后触发：攻击者是敌方 + 主要目标是友方
            # 不要求owner是主目标，只要同阵营有友方被AS攻击即可
            # （具体条件如"后排"由global_condition控制）
            if context.actor is None:
                return False
            # Attacker must be an enemy (different side from the PS owner)
            if context.actor.side == owner.side:
                return False
            # Determine the primary target of the attack
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                return False
            # The primary target must be an ally (same side as the PS owner)
            if primary.side != owner.side:
                return False
            return True

        if timing == TriggerTiming.AFTER_ALLY_AS_ATTACK:
            # 其他友方AS攻击后触发：同阵营、非自身
            # 追撃型PS（如 チェイスブレイダー）仅追击AS主目标：
            # 主目标阵亡或不为敌方时不触发
            if context.actor is None:
                return False
            if owner.side != context.actor.side or owner.unit_id == context.actor.unit_id:
                return False
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                _log.info("[TRIGGER_MATCH] %s: AFTER_ALLY_AS_ATTACK blocked (no primary target)",
                          owner.name)
                return False
            if not primary.is_alive:
                _log.info("[TRIGGER_MATCH] %s: AFTER_ALLY_AS_ATTACK blocked (primary target %s not alive)",
                          owner.name, primary.name)
                return False
            if primary.side == owner.side:
                _log.info("[TRIGGER_MATCH] %s: AFTER_ALLY_AS_ATTACK blocked (primary target %s same side as owner)",
                          owner.name, primary.name)
                return False
            return True

        if timing == TriggerTiming.AFTER_PS_RECEIVED:
            # 自身が他味方からPSを受けた後(130040 エクストラ・パワーアップ！)
            # 条件: PS発動者(actor)とowner同陣営、actor ≠ owner(他味方)、
            #        ownerはcontext.targetsに含まれる(自身がPS対象)
            if context.actor is None:
                return False
            if owner.side != context.actor.side:
                _log.info("[TRIGGER_MATCH] %s: AFTER_PS_RECEIVED blocked (ps_caster %s is opposite side)",
                          owner.name, context.actor.name)
                return False
            if owner.unit_id == context.actor.unit_id:
                _log.info("[TRIGGER_MATCH] %s: AFTER_PS_RECEIVED blocked (ps_caster is self)",
                          owner.name)
                return False
            # ownerがPSの対象に含まれているか確認
            target_ids = {t.unit_id for t in context.targets}
            if owner.unit_id not in target_ids:
                _log.info("[TRIGGER_MATCH] %s: AFTER_PS_RECEIVED blocked (owner not in ps targets)",
                          owner.name)
                return False
            return True

        if timing == TriggerTiming.PAWN_DIED:
            if not context.targets:
                return False
            # on_ally_killed → trigger when ally dies (owner is not the dead one)
            if trigger_type == "on_ally_killed":
                return (owner.side == context.targets[0].side and
                        owner.unit_id not in {t.unit_id for t in context.targets})
            # on_pawn_died → trigger when any unit (enemy or ally) dies except owner
            # 如 130101 お清め「敵または他の味方が倒された際に発動」
            if trigger_type == "on_pawn_died":
                return owner.unit_id not in {t.unit_id for t in context.targets}
            # on_linked_enemy_killed → 敵方かつダメージリンク保持者が死亡した時
            # 重构后：检查死亡者的damage_links字段（独立存储，不属于buff/debuff）
            if trigger_type == "on_linked_enemy_killed":
                dead_units = context.targets
                # ownerと逆陣営の死亡者のみ対象
                relevant_dead = [d for d in dead_units if d.side != owner.side]
                if not relevant_dead:
                    return False
                # 死亡者がdamage_linksを持っているか確認
                for dead in relevant_dead:
                    if dead.damage_links:
                        _log.info("[TRIGGER_MATCH] %s: on_linked_enemy_killed matched (dead=%s has damage_link)",
                                  owner.name, dead.name)
                        return True
                return False
            return any(t.unit_id == owner.unit_id for t in context.targets)

        if timing == TriggerTiming.PAWN_KILLED:
            if context.actor is None:
                return False
            return owner.unit_id == context.actor.unit_id

        if timing == TriggerTiming.PAWN_ANY_KILL:
            # 敌方被击倒时触发：不限击杀者，只要有敌方被击倒即可
            return True

        if timing == TriggerTiming.PAWN_CAUSED_CRITICAL:
            if context.actor is None:
                return False
            # on_ally_critical: 「味方の攻撃が会心になった」事象。同陣営（自身を含む）の
            # 暴击者なら発動する（152301 PS1 130192「ご指名」）。
            # 自身の暴击も「味方の攻撃」に含む（AS1 自身の暴击で直接 PS1 が発動する）。
            if trigger_type == "on_ally_critical":
                return owner.side == context.actor.side
            if trigger_type == "on_enemy_critical":
                # 敵の攻撃が会心攻撃になった事象（230567 会心くじき）
                return owner.side != context.actor.side
            return owner.unit_id == context.actor.unit_id

        if timing == TriggerTiming.PAWN_RECEIVED_AURA:
            if not context.targets:
                return False
            # If the trigger has debuff_type condition, it fires when the specified debuff
            # is applied to an ENEMY unit (opposite faction from the PS owner).
            # Otherwise it fires when the owner receives a debuff.
            if trigger_type == "on_debuff_applied":
                gc = parsed.get('global_condition')
                _flat = self._flatten_global_conditions(gc)
                _ally_sub = next((c for c in _flat if c.get('type') == 'target_is_ally'), None)
                _self_sub = any(c.get('type') == 'target_is_self' for c in _flat)
                _ailment_sub = next((c for c in _flat if c.get('type') == 'is_status_ailment'), None)
                _debuff_subs = [c for c in _flat if c.get('type') in ('debuff_type', 'debuff_type_in')]

                def _wants_ally(c):
                    return str(c.get('ally_filter', '')).lower() == 'ally'

                # 1) 友方（同阵营）侧：target_is_ally / debuff_type(ally_filter=ally)
                #    支持 condition_list/and 组合（如 130189 僚機救援：
                #    其他味方被付与気絶或凍結 + 存活味方≥3）
                if _ally_sub is not None or any(_wants_ally(c) for c in _debuff_subs):
                    if _ally_sub is not None:
                        _exclude_self = bool(_ally_sub.get('exclude_self', 0))
                    else:
                        _exclude_self = any(bool(c.get('exclude_self', 0)) for c in _debuff_subs)
                    return any(t.side == owner.side
                               and (not _exclude_self or t.unit_id != owner.unit_id)
                               for t in context.targets)
                # 2) 自身侧
                if _self_sub:
                    return owner.unit_id in [t.unit_id for t in context.targets]
                if _ailment_sub is not None and not (
                        str(_ailment_sub.get('ally_filter', 'ally')).lower() == 'enemy'):
                    return owner.unit_id in [t.unit_id for t in context.targets]
                # 3) 敌方侧（debuff_type / is_status_ailment(enemy) / 默认）
                #    仅对「新规気絶」触发，避免已眩晕目标被刷新时重复触发
                _wanted_vals = set()
                for c in _debuff_subs:
                    _v = c.get('values') if isinstance(c, dict) else None
                    if _v is None:
                        _v = c.get('value')
                    if isinstance(_v, (list, tuple, set)):
                        _wanted_vals.update(str(x).lower() for x in _v)
                    elif _v is not None:
                        _wanted_vals.add(str(_v).lower())
                if _wanted_vals == {'knockout'}:
                    if context.new_knockout_target_ids:
                        return any(t.side != owner.side and t.unit_id in context.new_knockout_target_ids
                                   for t in context.targets)
                    return False
                # triggers when ANY debuff is applied to an ENEMY unit
                return any(t.side != owner.side for t in context.targets)
            return owner.unit_id in [t.unit_id for t in context.targets]

        if timing == TriggerTiming.SKILL_USE_COUNT:
            # Only the PS owner's own skill uses can trigger this
            if context.actor is None:
                return False
            return owner.unit_id == context.actor.unit_id

        if timing == TriggerTiming.ALLY_CHARGE_USE:
            if trigger_type == "on_ally_charge_use":
                # 仅友方（非自身）使用充能技能时触发
                if context.actor is None:
                    return False
                return owner.side == context.actor.side and owner.unit_id != context.actor.unit_id
            return False

        # PS skills with is_status_ailment or debuff_type condition must NOT trigger
        # on battle_start / turn_start / turn_end timing
        if timing in (TriggerTiming.BATTLE_START, TriggerTiming.TURN_START,
                       TriggerTiming.TURN_END):
            gc = parsed.get('global_condition')
            if gc and isinstance(gc, dict) and gc.get('type') in ('is_status_ailment', 'debuff_type'):
                return False

        if timing in (TriggerTiming.BATTLE_START, TriggerTiming.WAVE_START,
                       TriggerTiming.WAVE_END, TriggerTiming.TURN_START,
                       TriggerTiming.TURN_END, TriggerTiming.HP_BELOW,
                       TriggerTiming.UNIT_COUNT_BELOW,
                       TriggerTiming.CUMULATIVE_DAMAGE):
            # HP_BELOW 阵营过滤：根据 global_condition.ally_filter 决定 triggered_by 的阵营
            if timing == TriggerTiming.HP_BELOW:
                gc = parsed.get('global_condition')
                if gc and isinstance(gc, dict):
                    ally_filter = gc.get('ally_filter', 'ally')
                    triggered_by = context.triggered_by
                    if triggered_by is not None:
                        if ally_filter == 'ally' and triggered_by.side != owner.side:
                            _log.info("[TRIGGER_MATCH] %s: HP_BELOW blocked (triggered_by %s not ally, ally_filter=%s)",
                                      owner.name, triggered_by.name, ally_filter)
                            return False
                        if ally_filter == 'enemy' and triggered_by.side == owner.side:
                            _log.info("[TRIGGER_MATCH] %s: HP_BELOW blocked (triggered_by %s not enemy, ally_filter=%s)",
                                      owner.name, triggered_by.name, ally_filter)
                            return False
            return True

        return True

    def _is_cover_ps(self, parsed: Dict) -> bool:
        """判断PS技能是否为援护类（包含cover或guard效果，但不含self-guard）

        self-guard（global_condition=target_is_self，或所有 guard/cover effect 均为
        target_type=self）不是援护类，不应触发"无其他友方可保护则不触发"的限制。
        """
        # 检查是否为self-guard：global_condition=target_is_self
        gc = parsed.get('global_condition')
        is_self_targeted = False
        if isinstance(gc, dict):
            if gc.get('type') == 'target_is_self':
                is_self_targeted = True
            # 'and'组合中包含target_is_self也视为self-guard
            elif gc.get('type') == 'and':
                for sub in gc.get('conditions', []):
                    if isinstance(sub, dict) and sub.get('type') == 'target_is_self':
                        is_self_targeted = True
                        break
        # 收集所有 guard/cover effect
        guard_cover_effects = []
        for block in parsed.get('effect_blocks', []):
            for eff in block.get('effects', []):
                if eff.get('effect_type') in ('cover', 'guard'):
                    guard_cover_effects.append(eff)
        if not guard_cover_effects:
            return False
        # 若所有 guard/cover effect 均为 target_type=self，视为 self-guard，不是 cover
        if all(eff.get('target_type') == 'self' for eff in guard_cover_effects):
            return False
        # self-guard不是cover类（global_condition层面）
        if is_self_targeted:
            return False
        return True

    def _flatten_global_conditions(self, cond, out: Optional[List[Dict]] = None) -> List[Dict]:
        """将 and / or / condition_list 组合条件展开为扁平列表（用于触发时机侧的阵营判定）。"""
        if out is None:
            out = []
        if not isinstance(cond, dict):
            return out
        ctype = cond.get('type')
        if ctype in ('and', 'or', 'condition_list'):
            subs = cond.get('conditions') or []
            if not subs:
                out.append(cond)
                return out
            for sub in subs:
                self._flatten_global_conditions(sub, out)
        else:
            out.append(cond)
        return out

    def _find_furthest_enemy(self, owner: UnitState, battlefield: BattlefieldState) -> Optional[UnitState]:
        """最远敌（与技能索敌 enemy_single_furthest 使用同一排序键）。

        用于 130191 開戦時戦況判定「最も遠い敵を対象とし、対象が…属性だった場合」判定。
        """
        if battlefield is None:
            return None
        enemy_team = battlefield.enemy_team if owner.side == Side.ALLY else battlefield.friend_team
        candidates = [u for u in enemy_team if u.is_alive]
        if not candidates:
            return None
        ss = getattr(self, 'skill_service', None)
        if ss is not None and hasattr(ss, '_get_farthest_key'):
            try:
                return min(candidates, key=lambda u: ss._get_farthest_key(owner.position, u))
            except Exception:
                pass
        anchor = _POS_RC_TRIG.get(owner.position, (0, 1))

        def _key(unit: UnitState):
            rc = _POS_RC_TRIG.get(unit.position, (0, 0))
            dist_sq = (rc[0] - 0) ** 2 + (rc[1] - anchor[1]) ** 2
            return (-dist_sq, rc[0], rc[1])

        return min(candidates, key=_key)

    def _check_condition(self, parsed: Dict, owner: UnitState,
                          timing: TriggerTiming, context: TriggerContext) -> bool:
        condition = parsed.get('global_condition')
        if condition is None:
            return True

        cond_type = condition.get('type') if isinstance(condition, dict) else None
        if cond_type is None:
            return True

        # 'and'组合：所有子条件都必须满足
        if cond_type == 'and':
            sub_conditions = condition.get('conditions', [])
            if not sub_conditions:
                return True
            for sub_cond in sub_conditions:
                sub_parsed = {'global_condition': sub_cond}
                if not self._check_condition(sub_parsed, owner, timing, context):
                    _log.info("[TRIGGER_COND] %s: and组合中条件 %s 不满足 => False",
                              owner.name, sub_cond.get('type') if isinstance(sub_cond, dict) else sub_cond)
                    return False
            _log.info("[TRIGGER_COND] %s: and组合所有条件满足 => True", owner.name)
            return True

        # condition_list: 按mode聚合子条件（与skill_service._evaluate_global_condition一致）
        if cond_type == 'condition_list':
            mode = condition.get('mode', 'all')
            sub_conditions = condition.get('conditions', [])
            if not sub_conditions:
                return True
            results = []
            for sub_cond in sub_conditions:
                sub_parsed = {'global_condition': sub_cond}
                results.append(self._check_condition(sub_parsed, owner, timing, context))
            if mode == 'all':
                ok = all(results)
            else:
                ok = any(results)
            _log.info("[TRIGGER_COND] %s: condition_list mode=%s results=%s => %s",
                      owner.name, mode, results, ok)
            return ok

        op = condition.get('operator', '==')
        val = condition.get('value', 0)

        if cond_type == "self_hp_percent":
            # self_hp_percent 始终检查PS持有者自身的HP，不替换为triggered_by
            val = _hp_condition_threshold(condition, 0.0)
            op = _hp_condition_operator(condition, cond_type)
            hp_unit = owner
            hp_pct = hp_unit.current_hp / hp_unit.max_hp * 100 if hp_unit.max_hp > 0 else 0
            result = _eval_condition(hp_pct, op, val)
            # 仅当触发类型为on_hp_below且运算符为<=/<时，需要验证HP跨越阈值
            # 其他触发类型（before_skill_use/on_turn_start/on_battle_start等）只需检查当前状态
            if result and context.timing == TriggerTiming.HP_BELOW and op in ('<=', '<'):
                prev_pct = getattr(hp_unit, 'prev_hp_percent', 100.0)
                crossed = _hp_threshold_crossed(prev_pct, hp_pct, val, op)
                result = result and crossed
                _log.info("[TRIGGER_COND] %s: self_hp_percent %.1f%% %s %.0f%% => %s (checking %s, prev=%.1f%%, crossed=%s)",
                          owner.name, hp_pct, op, val, result, hp_unit.name, prev_pct, crossed)
            else:
                _log.info("[TRIGGER_COND] %s: self_hp_percent %.1f%% %s %.0f%% => %s (checking %s)",
                          owner.name, hp_pct, op, val, result, hp_unit.name)
            return result

        if cond_type == "cumulative_damage_percent":
            # 累计伤害百分比条件：检查owner的累计HP伤害占最大HP的百分比
            # 注意：实际阈值判断已在trigger_cumulative_damage中完成，
            # 此条件仅用于global_condition的额外过滤（如需更精细控制）
            dmg_pct = (owner.cumulative_hp_damage / owner.max_hp * 100) if owner.max_hp > 0 else 0
            result = _eval_condition(dmg_pct, op, val)
            _log.info("[TRIGGER_COND] %s: cumulative_damage_percent %.1f%% %s %.0f%% => %s",
                      owner.name, dmg_pct, op, val, result)
            return result

        if cond_type == "enemy_alive_count":
            opposing = (context.battlefield.friend_team
                        if owner.side == Side.ENEMY
                        else context.battlefield.enemy_team)
            enemies = [u for u in opposing if u.is_alive]
            count = len(enemies)
            result = _eval_condition(count, op, val)
            _log.info("[TRIGGER_COND] %s: enemy_alive_count %d %s %d => %s",
                      owner.name, count, op, val, result)
            return result

        if cond_type == "self_damage_link_active":
            # ダメージリンク効果が場に残っているか確認（PS2触发条件）
            # 重构后：检查unit.damage_links字段（独立存储，不属于buff/debuff）
            # 死亡单位的damage_links清除在触发器检查之后执行，因此死亡者的damage_links仍存在
            all_units = context.battlefield.get_all_units()
            has_link = False
            for u in all_units:
                if u.damage_links:
                    has_link = True
                    break
            _log.info("[TRIGGER_COND] %s: self_damage_link_active => %s (damage_links on battlefield)",
                      owner.name, has_link)
            return has_link

        if cond_type == "ally_alive_count":
            # 按 PS 持有者自身阵营统计（原实现固定 friend_team，敌方 PS 会误判）
            _ally_team = (context.battlefield.friend_team if owner.side == Side.ALLY
                          else context.battlefield.enemy_team)
            allies = [u for u in _ally_team if u.is_alive]
            count = len(allies)
            result = _eval_condition(count, op, val)
            _log.info("[TRIGGER_COND] %s: ally_alive_count %d %s %d => %s",
                      owner.name, count, op, val, result)
            return result

        if cond_type == "round_number":
            cur = context.battlefield.turn_number
            result = _eval_condition(cur, op, val)
            _log.info("[TRIGGER_COND] %s: round_number(turn=%d) %s %d => %s",
                      owner.name, cur, op, val, result)
            return result

        if cond_type == "round_number_modulo":
            cur = context.battlefield.turn_number
            result = cur > 0 and cur % val == 0
            _log.info("[TRIGGER_COND] %s: round_number_modulo(turn=%d) %% %d == 0 => %s",
                      owner.name, cur, val, result)
            return result

        if cond_type == "skill_use_count_modulo":
            # Filter by count_skill_types (default: [1] = AS only)
            count_skill_types = condition.get('count_skill_types', [1]) if isinstance(condition, dict) else [1]
            exclude_skill_ids = condition.get('exclude_skill_ids', []) if isinstance(condition, dict) else []
            count = 0
            if owner.skill_use_count:
                for skill_id, cnt in owner.skill_use_count.items():
                    if skill_id in exclude_skill_ids:
                        continue
                    skill_data = self.data_loader.get_skill_by_id(skill_id) if self.data_loader else None
                    if skill_data and skill_data.skill_type in count_skill_types:
                        count += cnt

            # 使用 >= 判断：达到阈值即触发，PS成功执行后清除计数器
            # PS未执行（PP不足/幻惑阻止）时计数器保持，下次技能使用后仍 >= 阈值会再次触发
            result = count >= val
            _log.info("[TRIGGER_COND] %s: skill_use_count_modulo %d (types=%s exclude=%s) >= %d => %s",
                      owner.name, count, count_skill_types, exclude_skill_ids, val, result)
            return result

        if cond_type == "crit_count_mod":
            count = owner.crit_counter
            result = count >= val
            _log.info("[TRIGGER_COND] %s: crit_count_mod %d >= %d => %s",
                      owner.name, count, val, result)
            # 不在此处清空crit_counter，改为在PS技能实际执行成功后清空
            # 这样PP不足时计数器保持不变，下次暴击仍可触发
            return result

        if cond_type == "enemy_hp_percent":
            # 优先检查触发源单位（on_hp_below上下文中的triggered_by）
            # 如指定mark_name，则只检查持有该mark的单位（ポストリュード：乱調）
            # 注意：敌方PS持有者的"敌"应为对立阵营（friend_team），而非固定enemy_team
            opposing_team = (context.battlefield.friend_team
                             if owner.side == Side.ENEMY
                             else context.battlefield.enemy_team)
            mark_name = condition.get('mark_name') if isinstance(condition, dict) else None
            if mark_name:
                enemies = [u for u in opposing_team
                          if u.is_alive and any(getattr(d, 'name', '') == mark_name for d in (u.debuffs or []))]
                if enemies:
                    crossed = [e for e in enemies
                               if e.max_hp > 0 and e.current_hp / e.max_hp * 100 <= val]
                    result = len(crossed) > 0
                else:
                    result = False
                _log.info("[TRIGGER_COND] %s: enemy_hp_percent mark=%s matched=%d %s %.0f%% => %s",
                          owner.name, mark_name, len(enemies), op, val, result)
            elif context.triggered_by and context.triggered_by.is_alive:
                e = context.triggered_by
                pct = e.current_hp / e.max_hp * 100 if e.max_hp > 0 else 0
                result = _eval_condition(pct, op, val)
                _log.info("[TRIGGER_COND] %s: enemy_hp_percent triggered_by=%s hp=%.1f%% %s %.0f%% => %s",
                          owner.name, e.name, pct, op, val, result)
            else:
                enemies = [u for u in opposing_team if u.is_alive]
                max_hp_pct = 0
                for e in enemies:
                    pct = e.current_hp / e.max_hp * 100 if e.max_hp > 0 else 0
                    max_hp_pct = max(max_hp_pct, pct)
                result = _eval_condition(max_hp_pct, op, val)
                _log.info("[TRIGGER_COND] %s: enemy_hp_percent max=%.1f%% %s %.0f%% => %s",
                          owner.name, max_hp_pct, op, val, result)
            return result

        if cond_type == "actor_is_enemy":
            # 130204等「他の味方が敵からデバフを付与された」：施加者必须是
            # PS持有者的敌对阵营。同一阵营友方给自己人上的debuff不算。
            return context.actor is not None and context.actor.side != owner.side

        if cond_type == "target_is_ally":
            if not context.targets:
                return True
            # target_is_ally 默认期望值为True（目标应为友方）。
            # 仅当显式配置value=0/false时才表示"目标非友方"。
            # 原实现继承通用默认val=0导致after_ally_attacked类PS（如リベンジシュート130062）
            # 在友方被攻击时条件总是返回False，PS无法触发。
            val = condition.get('value', 1)
            exclude_self = bool(condition.get('exclude_self', 0))
            # 遍历所有目标，找到第一个满足"同阵营"且（非exclude_self或非自身）的目标作为判断依据
            # 这样即使targets[0]是自身，也能正确识别后续的其他友方目标
            target = None
            for t in context.targets:
                if t.side != owner.side:
                    continue
                if exclude_self and t.unit_id == owner.unit_id:
                    continue
                target = t
                break
            # 若未找到合适目标，回退到targets[0]（保持原行为，让is_ally=False自然返回False）
            if target is None:
                target = context.targets[0]
            is_ally = target.side == owner.side
            if exclude_self and target.unit_id == owner.unit_id:
                is_ally = False
            result = (is_ally == bool(val))
            # debuff_types: 「其他味方が気絶/凍結を付与された際」等，
            # 追加限定本次实际付与的 debuff 类型（130189 僚機救援）
            _dbg_types = condition.get('debuff_types') if isinstance(condition, dict) else None
            if result and _dbg_types:
                _wanted = {str(v).lower() for v in _dbg_types}
                _applied = {str(dt).lower() for dt in (context.applied_debuff_types or set())}
                if _applied:
                    result = bool(_applied & _wanted)
                else:
                    result = any(
                        (d.effect_type or '').lower() in _wanted
                        for t in context.targets for d in t.debuffs)
                _log.info("[TRIGGER_COND] %s: target_is_ally debuff_types=%s applied=%s => %s",
                          owner.name, sorted(_wanted), sorted(_applied), result)
            _log.info("[TRIGGER_COND] %s: target_is_ally=%s expect=%s exclude_self=%s target=%s => %s",
                      owner.name, is_ally, bool(val), exclude_self, target.name, result)
            return result

        if cond_type == "target_is_alive":
            # 检查被攻击的主要目标是否存活（用于 after_ally_attacked 类PS，
            # 如 若ノ再生 230383：受击友方阵亡时不应触发治疗）
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                _log.info("[TRIGGER_COND] %s: target_is_alive -> no target => False", owner.name)
                return False
            result = primary.is_alive
            _log.info("[TRIGGER_COND] %s: target_is_alive %s alive=%s => %s",
                      owner.name, primary.name, primary.is_alive, result)
            return result

        if cond_type == "target_hp_not_cross_below":
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                _log.info("[TRIGGER_COND] %s: target_hp_not_cross_below -> no target => False", owner.name)
                return False
            ally_filter = condition.get('ally_filter', 'ally')
            if ally_filter == 'ally' and primary.side != owner.side:
                _log.info("[TRIGGER_COND] %s: target_hp_not_cross_below blocked (primary %s not ally, ally_filter=%s)",
                          owner.name, primary.name, ally_filter)
                return False
            if ally_filter == 'enemy' and primary.side == owner.side:
                _log.info("[TRIGGER_COND] %s: target_hp_not_cross_below blocked (primary %s not enemy, ally_filter=%s)",
                          owner.name, primary.name, ally_filter)
                return False
            current_hp_pct = primary.current_hp / primary.max_hp * 100 if primary.max_hp > 0 else 0
            prev_hp_pct = getattr(primary, 'prev_hp_percent', 100.0)
            threshold = val
            crossed = prev_hp_pct > threshold and current_hp_pct <= threshold
            result = not crossed
            _log.info("[TRIGGER_COND] %s: target_hp_not_cross_below %s prev=%.1f%% current=%.1f%% threshold=%.0f%% crossed=%s => %s",
                      owner.name, primary.name, prev_hp_pct, current_hp_pct, threshold, crossed, result)
            return result

        if cond_type == "self_skill_use_count":
            count_skill_types = condition.get('count_skill_types', [1]) if isinstance(condition, dict) else [1]
            count = 0
            if owner.skill_use_count:
                for skill_id, cnt in owner.skill_use_count.items():
                    skill_data = self.data_loader.get_skill_by_id(skill_id) if self.data_loader else None
                    if skill_data and skill_data.skill_type in count_skill_types:
                        count += cnt
            if count == 0:
                count = owner.action_count_total
            result = _eval_condition(count, op, val)
            _log.info("[TRIGGER_COND] %s: self_skill_use_count %d (types=%s) %s %d => %s",
                      owner.name, count, count_skill_types, op, val, result)
            return result

        if cond_type == "target_is_self":
            if not context.targets:
                return True
            result = any(t.unit_id == owner.unit_id for t in context.targets)
            _log.info("[TRIGGER_COND] %s: target_is_self => %s", owner.name, result)
            return result

        if cond_type == "target_is_other_ally":
            # 他の味方が攻撃される直前に発動系（如 若ノ減衰 230384）
            # 攻击目标中必须存在 PS 持有者以外的同阵营单位
            if not context.targets:
                return False
            # element / elements: 进一步限定该「其他味方」的属性
            # （130188 仲間想いは変わらず「他のアグレッシブ属性の味方が…攻撃された後に発動」）
            _ota_raw = None
            if isinstance(condition, dict):
                _ota_raw = condition.get('elements')
                if _ota_raw is None:
                    _ota_raw = condition.get('element')
            _ota_vals = None
            if _ota_raw is not None:
                _seq = _ota_raw if isinstance(_ota_raw, (list, tuple, set)) else [_ota_raw]
                _ota_vals = {int(v) for v in _seq if v is not None}
            # row: "front" / "back" 时进一步限定被攻击的其他友方所在排
            # （230566 押し寄せ止め「前列の他の味方が後列の敵にASで攻撃される前に発動」）
            _ota_row = str(condition.get('row', '') or '').lower()

            def _ota_matched(t) -> bool:
                if t.unit_id == owner.unit_id or t.side != owner.side:
                    return False
                if _ota_row == 'front' and self._is_back_row(t):
                    return False
                if _ota_row == 'back' and not self._is_back_row(t):
                    return False
                if _ota_vals is None:
                    return True
                _els = {getattr(t, 'element', 0)}
                _sub = getattr(t, 'sub_element', 0)
                if _sub:
                    _els.add(_sub)
                return bool(_els & _ota_vals)

            result = any(_ota_matched(t) for t in context.targets)
            _log.info("[TRIGGER_COND] %s: target_is_other_ally (elems=%s, row=%s) => %s",
                      owner.name, sorted(_ota_vals) if _ota_vals else None,
                      _ota_row or 'any', result)
            return result

        if cond_type == "enemy_has_evade_buff":
            # S7 フロニュート 230490 スティッキーロック
            # 「対象の敵単体が回避バフを所持していない場合、このスキルは発動しない」
            # before_ally_as_attack 触发时 AS 目标尚未选定（context.targets为空），
            # 因此近似判定为：敌方阵营中存在持有回避buff（EVADE, hit_limited>0）的存活单位
            enemy_side = Side.ENEMY if owner.side == Side.ALLY else Side.ALLY
            enemies = [u for u in context.battlefield.get_all_units()
                       if u.side == enemy_side and u.is_alive]
            result = any(
                any(b.effect_type == SkillEffectType.EVADE.value and getattr(b, 'hit_limited', 0) > 0
                    for b in (u.buffs or []))
                for u in enemies
            )
            _log.info("[TRIGGER_COND] %s: enemy_has_evade_buff (enemies=%d) => %s",
                      owner.name, len(enemies), result)
            return result

        if cond_type in ("self_has_status", "self_lacks_status"):
            # 检查PS持有者是否持有/不持有指定名的**命名状态**（非状态异常，如 130198/130200
            # 的「偵察」= add_status 生成的 BuffState.effect_type="偵察"）。
            # 与 self_has_mark / self_lacks_mark 并列：mark 走 MARK 类型，命名状态走 effect_type。
            wanted = str(condition.get('status_name')
                         or condition.get('value', '') or '')
            has_status = any(
                (b.effect_type or '') == wanted or (getattr(b, 'name', '') or '') == wanted
                for b in (owner.buffs or [])
            ) or any(
                (d.effect_type or '') == wanted or (getattr(d, 'name', '') or '') == wanted
                for d in (owner.debuffs or [])
            )
            result = has_status if cond_type == "self_has_status" else (not has_status)
            _log.info("[TRIGGER_COND] %s: %s '%s' (has=%s) => %s",
                      owner.name, cond_type, wanted, has_status, result)
            return result

        if cond_type == "self_has_mark":
            # 检查PS持有者自身是否持有指定mark（用于如ストイックリコイル的前置条件）
            mark_name = condition.get('mark_name', '')
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                for b in owner.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                for d in owner.debuffs
            )
            _log.info("[TRIGGER_COND] %s: self_has_mark '%s' => %s", owner.name, mark_name, has_mark)
            return has_mark

        if cond_type == "self_lacks_mark":
            # 检查PS持有者自身是否不持有指定mark（用于華舞的条件分支）
            mark_name = condition.get('mark_name', '')
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                for b in owner.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                for d in owner.debuffs
            )
            result = not has_mark
            _log.info("[TRIGGER_COND] %s: self_lacks_mark '%s' => %s", owner.name, mark_name, result)
            return result

        if cond_type == "self_mark_count":
            # 检查PS持有者自身持有的指定mark数量（如130175「呼応」>=10时触发额外效果）
            mark_name = condition.get('mark_name', '')
            op = condition.get('operator', '>=') or '>='
            val = condition.get('value', condition.get('pct', 0)) or 0
            count = sum(
                1 for b in owner.buffs
                if b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
            ) + sum(
                1 for d in owner.debuffs
                if d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
            )
            result = _eval_condition(count, op, val)
            _log.info("[TRIGGER_COND] %s: self_mark_count '%s' = %d %s %d => %s",
                      owner.name, mark_name, count, op, val, result)
            return result

        if cond_type == "self_removable_buff_count":
            # 检查PS持有者自身可解除buff数量（如130176「ジョーカーカード」
            # 可解除buff<2时不发动）。排除记忆卡buff和unremovable。
            op = condition.get('operator', '>=') or '>='
            val = condition.get('value', condition.get('pct', 0)) or 0
            removable = [b for b in owner.buffs
                         if not b.is_memory_buff and not b.unremovable]
            count = len(removable)
            result = _eval_condition(count, op, val)
            _log.info("[TRIGGER_COND] %s: self_removable_buff_count = %d %s %d => %s",
                      owner.name, count, op, val, result)
            return result

        if cond_type == "target_has_mark":
            # 检查触发目标是否持有指定mark（用于PS2的乱調检查）
            mark_name = condition.get('mark_name', '')
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                _log.info("[TRIGGER_COND] %s: target_has_mark '%s' -> no target => False", owner.name, mark_name)
                return False
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                for b in primary.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                for d in primary.debuffs
            )
            _log.info("[TRIGGER_COND] %s: target_has_mark '%s' (target=%s) => %s",
                      owner.name, mark_name, primary.name, has_mark)
            return has_mark

        if cond_type == "actor_element":
            actor = context.actor
            if actor is None:
                _log.info("[TRIGGER_COND] %s: actor_element -> no actor => False", owner.name)
                return False
            # Support int (single element) or list (multiple elements, e.g. [1,4] for fire/earth)
            if isinstance(val, list):
                result = getattr(actor, 'element', 0) in val
            else:
                result = getattr(actor, 'element', 0) == val
            _log.info("[TRIGGER_COND] %s: actor_element=%s need=%s => %s",
                      owner.name, getattr(actor, 'element', 0), val, result)
            return result

        if cond_type == "actor_character_type":
            actor = context.actor
            if actor is None:
                _log.info("[TRIGGER_COND] %s: actor_character_type -> no actor => False", owner.name)
                return False
            # Support int (single type) or list (multiple types, e.g. [1,3] for physical or agile)
            if isinstance(val, list):
                result = getattr(actor, 'character_type', 0) in val
            else:
                result = getattr(actor, 'character_type', 0) == val
            _log.info("[TRIGGER_COND] %s: actor_character_type=%s need=%s => %s",
                      owner.name, getattr(actor, 'character_type', 0), val, result)
            return result

        if cond_type == "actor_has_mark":
            # 检查AS使用者（context.actor）是否持有指定mark
            # （130170 コーリングナース: 「観察」状態の敵がアクティブスキルを使用した後に発動）
            mark_name = condition.get('mark_name', '')
            actor = context.actor
            if actor is None:
                _log.info("[TRIGGER_COND] %s: actor_has_mark '%s' -> no actor => False", owner.name, mark_name)
                return False
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                for b in actor.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                for d in actor.debuffs
            )
            _log.info("[TRIGGER_COND] %s: actor_has_mark '%s' (actor=%s) => %s",
                      owner.name, mark_name, actor.name, has_mark)
            return has_mark

        if cond_type == "triggered_by_is_other_ally":
            # 检查triggered_by（伤害/事件的承受者）是否为owner以外的同阵营单位
            # （101302 リベンジスタンス130174: 「他の味方が累計で最大HP×20%のダメージを受けるたび」
            #  —— 排除自身累计伤害达标时触发）
            tb = context.triggered_by
            if tb is None:
                _log.info("[TRIGGER_COND] %s: triggered_by_is_other_ally -> no triggered_by => False", owner.name)
                return False
            result = (tb.side == owner.side and tb.unit_id != owner.unit_id)
            _log.info("[TRIGGER_COND] %s: triggered_by_is_other_ally (triggered_by=%s) => %s",
                      owner.name, tb.name, result)
            return result

        if cond_type == "target_is_front_ally":
            # 对于 HP_BELOW 触发器，context.targets 可能为空，改用 context.triggered_by
            if context.timing == TriggerTiming.HP_BELOW and context.triggered_by:
                front_pos = _get_front_position(owner.position)
                if not front_pos:
                    return False
                result = (context.triggered_by.side == owner.side
                          and context.triggered_by.position == front_pos)
                _log.info("[TRIGGER_COND] %s: target_is_front_ally (HP_BELOW) triggered_by=%s pos=%s front_pos=%s => %s",
                          owner.name, context.triggered_by.name, context.triggered_by.position,
                          front_pos, result)
                return result
            # 对于 before_ally_as_attack 等触发器，context.targets 可能为空，
            # 但 context.actor 是发起 AS 的攻击者，应作为检查目标
            # (如 230385 土ノ付加: 土雷正前方友方 AS 前对其施加 debuff)
            check_units = list(context.targets) if context.targets else []
            if not check_units and context.actor:
                check_units = [context.actor]
            if not check_units:
                return False
            front_pos = _get_front_position(owner.position)
            if not front_pos:
                return False
            result = any(t.position == front_pos for t in check_units if t.side == owner.side)
            _log.info("[TRIGGER_COND] %s: target_is_front_ally check_units=%s front_pos=%s => %s",
                      owner.name, [u.name for u in check_units], front_pos, result)
            return result

        if cond_type == "front_ally_hp_below":
            # 检查正前方友方单位HP是否低于阈值（用于再起律動等技能）
            # context.triggered_by: HP_BELOW时受伤的单位
            # context.targets: 其他触发器类型的目标
            hp_unit = None
            if context.timing == TriggerTiming.HP_BELOW and context.triggered_by:
                hp_unit = context.triggered_by
            elif context.targets:
                hp_unit = context.targets[0]

            if hp_unit is None:
                _log.info("[TRIGGER_COND] %s: front_ally_hp_below -> no unit to check", owner.name)
                return False

            # 必须是同阵营单位
            if hp_unit.side != owner.side:
                _log.info("[TRIGGER_COND] %s: front_ally_hp_below -> %s is not same side",
                          owner.name, hp_unit.name)
                return False

            # 必须是正前方单位
            front_pos = _get_front_position(owner.position)
            if not front_pos or hp_unit.position != front_pos:
                _log.info("[TRIGGER_COND] %s: front_ally_hp_below -> %s pos=%s not front_pos=%s",
                          owner.name, hp_unit.name, hp_unit.position, front_pos)
                return False

            # HP阈值检查 + 阈值跨越验证（仅on_hp_below + <=/<时需要跨越）
            val = _hp_condition_threshold(condition, 0.0)
            op = _hp_condition_operator(condition, cond_type)
            hp_pct = hp_unit.current_hp / hp_unit.max_hp * 100 if hp_unit.max_hp > 0 else 0
            result = _eval_condition(hp_pct, op, val)
            if result and context.timing == TriggerTiming.HP_BELOW and op in ('<=', '<'):
                prev_pct = getattr(hp_unit, 'prev_hp_percent', 100.0)
                crossed = _hp_threshold_crossed(prev_pct, hp_pct, val, op)
                result = result and crossed
                _log.info("[TRIGGER_COND] %s: front_ally_hp_below %s hp=%.1f%% %s %.0f%% => %s (prev=%.1f%%, crossed=%s)",
                          owner.name, hp_unit.name, hp_pct, op, val, result, prev_pct, crossed)
            else:
                _log.info("[TRIGGER_COND] %s: front_ally_hp_below %s hp=%.1f%% %s %.0f%% => %s",
                          owner.name, hp_unit.name, hp_pct, op, val, result)
            return result

        if cond_type == "ally_hp_below":
            # 任一友方HP≤阈值時発動（用于 エナジーバリア 等技能）
            # 历史口径："友方"默认指玩家方（Side.ALLY），即使PS持有者被放在敌方也不会
            # 因敌方HP下降触发（130016 回归守卫 test_reg_100201_doji_ace）。
            # 敌方PS需要“自己阵营的味方”时显式加 owner_side: true（230568 二度止め）。
            hp_unit = None
            if context.timing == TriggerTiming.HP_BELOW and context.triggered_by:
                hp_unit = context.triggered_by
            elif context.targets:
                hp_unit = context.targets[0]

            if hp_unit is None:
                _log.info("[TRIGGER_COND] %s: ally_hp_below -> no unit to check", owner.name)
                return False

            _owner_side_mode = bool(condition.get('owner_side')) or condition.get('ally_filter') == 'owner'
            _required_side = owner.side if _owner_side_mode else Side.ALLY
            if hp_unit.side != _required_side:
                _log.info("[TRIGGER_COND] %s: ally_hp_below -> %s is not required-side ally (side=%s, required=%s, owner_side=%s) => False",
                          owner.name, hp_unit.name, hp_unit.side, _required_side, _owner_side_mode)
                return False

            # HP阈值检查 + 阈值跨越验证（仅on_hp_below + <=/<时需要跨越）
            val = _hp_condition_threshold(condition, 0.0)
            op = _hp_condition_operator(condition, cond_type)
            hp_pct = hp_unit.current_hp / hp_unit.max_hp * 100 if hp_unit.max_hp > 0 else 0
            result = _eval_condition(hp_pct, op, val)
            if result and context.timing == TriggerTiming.HP_BELOW and op in ('<=', '<'):
                prev_pct = getattr(hp_unit, 'prev_hp_percent', 100.0)
                crossed = _hp_threshold_crossed(prev_pct, hp_pct, val, op)
                result = result and crossed
                _log.info("[TRIGGER_COND] %s: ally_hp_below %s hp=%.1f%% %s %.0f%% => %s (prev=%.1f%%, crossed=%s)",
                          owner.name, hp_unit.name, hp_pct, op, val, result, prev_pct, crossed)
            else:
                _log.info("[TRIGGER_COND] %s: ally_hp_below %s hp=%.1f%% %s %.0f%% => %s",
                          owner.name, hp_unit.name, hp_pct, op, val, result)
            return result

        if cond_type == "ally_hp_below_exists":
            # 「HPが{pct}%未満の味方がいる」型。230011 の global_condition は
            # {"type":"ally_hp_below_exists","pct":50} で value を持たない。
            # value 欠落時のみ pct を読み、演算子は既定 <（inclusive:true の時だけ <=）。
            val = _hp_condition_threshold(condition, 0.0)
            op = _hp_condition_operator(condition, cond_type)
            ally_team = (context.battlefield.friend_team
                         if owner.side == Side.ALLY else context.battlefield.enemy_team)
            any_below = any(
                u.is_alive and u.max_hp > 0
                and _eval_condition(u.current_hp / u.max_hp * 100.0, op, val)
                for u in ally_team
            )
            result = any_below
            if result and context.timing == TriggerTiming.HP_BELOW and op in ('<=', '<'):
                hp_unit = context.triggered_by
                if hp_unit is None or hp_unit.side != owner.side or hp_unit.max_hp <= 0:
                    result = False
                    _log.info("[TRIGGER_COND] %s: ally_hp_below_exists pct=%.1f%% %s: "
                              "no valid triggered_by on owner side => False",
                              owner.name, val, op)
                else:
                    hp_pct = hp_unit.current_hp / hp_unit.max_hp * 100.0
                    prev_pct = getattr(hp_unit, 'prev_hp_percent', 100.0)
                    crossed = _hp_threshold_crossed(prev_pct, hp_pct, val, op)
                    result = result and crossed
                    _log.info("[TRIGGER_COND] %s: ally_hp_below_exists %s hp=%.2f%% %s %.1f%% => %s "
                              "(prev=%.2f%%, crossed=%s)",
                              owner.name, hp_unit.name, hp_pct, op, val, result, prev_pct, crossed)
            else:
                _log.info("[TRIGGER_COND] %s: ally_hp_below_exists %s %.1f%% => %s (alive ally exists=%s)",
                          owner.name, op, val, result, any_below)
            return result

        if cond_type == "target_is_back_row":
            # 主要目标（被攻击者）必须是后排友方
            primary = context.primary_target
            if primary is None and context.targets:
                primary = context.targets[0]
            if primary is None:
                return False
            result = primary.side == owner.side and self._is_back_row(primary)
            _log.info("[TRIGGER_COND] %s: target_is_back_row primary=%s back_row=%s => %s",
                      owner.name, primary.name, self._is_back_row(primary), result)
            return result

        if cond_type == "attacker_is_back_row":
            # 攻击者必须是后排敌方
            actor = context.actor
            if actor is None:
                return False
            result = actor.side != owner.side and self._is_back_row(actor)
            _log.info("[TRIGGER_COND] %s: attacker_is_back_row actor=%s back_row=%s => %s",
                      owner.name, actor.name, self._is_back_row(actor), result)
            return result

        if cond_type == "self_is_front_row":
            # 自身（PS持有者）必须编成在前排（130183 我が雄姿を見よ！「自身が前列に編成されていない場合、このスキルは発動しない」）
            result = not self._is_back_row(owner)
            _log.info("[TRIGGER_COND] %s: self_is_front_row => %s", owner.name, result)
            return result

        if cond_type == "actor_is_same_row":
            # 触发攻击的友方（actor）必须与PS持有者同排（130183「自身と同じ横一列の他の味方」）
            actor = context.actor
            if actor is None:
                return False
            if actor.unit_id == owner.unit_id:
                return False  # 「他の味方」排除自身
            result = self._is_back_row(actor) == self._is_back_row(owner)
            _log.info("[TRIGGER_COND] %s: actor_is_same_row actor=%s same_row=%s => %s",
                      owner.name, actor.name, result, result)
            return result

        if cond_type == "is_debuff":
            # For PAWN_RECEIVED_AURA trigger: check if the applied aura is a debuff
            result = bool(val)
            _log.info("[TRIGGER_COND] %s: is_debuff=%s => %s", owner.name, val, result)
            return result

        if cond_type == "exclude_timing":
            # 排除特定触发时机（如战斗开始/回合开始/回合结束时不触发）
            # 检查当前触发上下文是否来自被排除的时机
            excluded_timings = val if isinstance(val, list) else [val]
            timing_map = {
                "before_battle": TriggerTiming.BATTLE_START,
                "on_turn_start": TriggerTiming.TURN_START,
                "on_turn_end": TriggerTiming.TURN_END,
                "after_own_action": TriggerTiming.AFTER_SKILL_USE,
                "before_own_action": TriggerTiming.BEFORE_SKILL_USE,
            }
            # 检查当前是否在被排除的时机中触发的
            # 通过检查battlefield的当前阶段标志判断
            current_phase = getattr(context.battlefield, 'current_trigger_phase', None)
            if current_phase:
                for et in excluded_timings:
                    mapped = timing_map.get(et)
                    if mapped and current_phase == mapped:
                        _log.info("[TRIGGER_COND] %s: exclude_timing %s matched current_phase=%s => False",
                                  owner.name, et, current_phase)
                        return False
            _log.info("[TRIGGER_COND] %s: exclude_timing %s not matched => True", owner.name, excluded_timings)
            return True

        if cond_type == "is_status_ailment":
            # Status ailment is a subset of debuff: only Knockout, Conflagration, Poison,
            # Freeze, Darkness, Confusion, Genwaku
            STATUS_AILMENT_TYPES = {"knockout", "conflagration", "poison", "freeze",
                                    "darkness", "confusion", "genwaku"}
            # 如果本次有施加debuff，只检查本次施加的类型是否为状态异常
            # 不回退到检查目标当前debuff（避免因为之前的状态异常而误触发）
            if context.applied_debuff_types:
                if any(dt.lower() in STATUS_AILMENT_TYPES for dt in context.applied_debuff_types):
                    _log.info("[TRIGGER_COND] %s: is_status_ailment found in applied_debuff_types %s => True",
                              owner.name, context.applied_debuff_types)
                    return True
                _log.info("[TRIGGER_COND] %s: is_status_ailment not found in applied_debuff_types %s => False",
                          owner.name, context.applied_debuff_types)
                return False
            # 没有本次施加的debuff信息时，才回退检查目标当前debuff
            for t in context.targets:
                if any(d.effect_type.lower() in STATUS_AILMENT_TYPES for d in t.debuffs):
                    _log.info("[TRIGGER_COND] %s: is_status_ailment found on %s => True",
                              owner.name, t.name)
                    return True
            _log.info("[TRIGGER_COND] %s: is_status_ailment not found on any target => False",
                      owner.name)
            return False

        if cond_type in ("debuff_type", "debuff_type_in"):
            # Check if the specified debuff type(s) were applied in this trigger event
            # Priority: use applied_debuff_types (records what was actually applied)
            # over checking target's current debuffs (which may have been cleared by revival)
            # 支持单值与列表：debuff_type_in / values 列表（130189 僚機救援：気絶または凍結）
            _raw_val = condition.get('values') if isinstance(condition, dict) else None
            if _raw_val is None:
                _raw_val = val
            if isinstance(_raw_val, (list, tuple, set)):
                wanted = {str(v).lower() for v in _raw_val}
            else:
                wanted = {str(_raw_val).lower()}
            if context.applied_debuff_types:
                if any(dt.lower() in wanted for dt in context.applied_debuff_types):
                    _log.info("[TRIGGER_COND] %s: debuff_type=%s found in applied_debuff_types %s => True",
                              owner.name, sorted(wanted), context.applied_debuff_types)
                    return True
                _log.info("[TRIGGER_COND] %s: debuff_type=%s not found in applied_debuff_types %s => False",
                          owner.name, sorted(wanted), context.applied_debuff_types)
                return False
            # Fallback: check target's current debuffs when no applied_debuff_types info
            for t in context.targets:
                if any(d.effect_type.lower() in wanted or (getattr(d, 'name', '') or '').lower() in wanted
                       for d in t.debuffs):
                    _log.info("[TRIGGER_COND] %s: debuff_type=%s found on %s => True",
                              owner.name, sorted(wanted), t.name)
                    return True
            _log.info("[TRIGGER_COND] %s: debuff_type=%s not found on any target => False",
                      owner.name, sorted(wanted))
            return False

        # 130191 開戦時戦況判定: 最も遠い敵の属性が指定リストに含まれるか
        if cond_type in ("furthest_enemy_element_in", "furthest_enemy_element_not_in"):
            vals = condition.get('values') or [condition.get('value')]
            vals = {int(v) for v in vals if v is not None}
            furthest = self._find_furthest_enemy(owner, context.battlefield)
            if furthest is None:
                _log.info("[TRIGGER_COND] %s: furthest_enemy_element_in -> no enemy => False",
                          owner.name)
                return False
            elems = {getattr(furthest, 'element', 0)}
            _fe_sub = getattr(furthest, 'sub_element', 0)
            if _fe_sub:
                elems.add(_fe_sub)
            hit = bool(elems & vals)
            result = hit if cond_type == "furthest_enemy_element_in" else (not hit)
            _log.info("[TRIGGER_COND] %s: %s furthest=%s elems=%s values=%s => %s",
                      owner.name, cond_type, furthest.name, sorted(elems), sorted(vals), result)
            return result


        # 130158 ヒートアップ・ラブ: 检查triggered_by当次行动中受到的伤害是否>=max_hp的value%
        if cond_type == "damage_taken_in_action_percent":
            triggered_by = context.triggered_by
            if triggered_by is None:
                _log.info("[TRIGGER_COND] %s: damage_taken_in_action_percent -> no triggered_by => False",
                          owner.name)
                return False
            dmg_taken = getattr(triggered_by, '_damage_taken_in_action', 0)
            dmg_pct = (dmg_taken / triggered_by.max_hp * 100) if triggered_by.max_hp > 0 else 0
            result = _eval_condition(dmg_pct, op, val)
            _log.info("[TRIGGER_COND] %s: damage_taken_in_action_percent %.1f%% %s %.0f%% => %s (triggered_by=%s, dmg=%d)",
                      owner.name, dmg_pct, op, val, result, triggered_by.name, dmg_taken)
            return result

        # 130158 ヒートアップ・ラブ: 检查自身EP是否>=value
        if cond_type == "self_ep_above_or_equal":
            _self_ep = getattr(owner, 'current_ep', 0)
            result = _self_ep >= val
            _log.info("[TRIGGER_COND] %s: self_ep_above_or_equal ep=%.1f >= %s => %s",
                      owner.name, _self_ep, val, result)
            return result

        # 500301 ストレラ: 检查自身AP是否>=value（130184「自身のAPが2未満の場合、このスキルは発動しない」）
        if cond_type == "self_ap_above_or_equal":
            _self_ap = getattr(owner, 'current_ap', 0)
            result = _self_ap >= val
            _log.info("[TRIGGER_COND] %s: self_ap_above_or_equal ap=%d >= %s => %s",
                      owner.name, _self_ap, val, result)
            return result

        # 130159 アクア・セービング: 检查自身以外持有指定mark的友方是否存在
        if cond_type == "check_other_allies_with_mark":
            mark_name = condition.get('mark_name', '')
            from ...entities_v2.enums import Side as _SideCM
            ally_team = (context.battlefield.friend_team
                         if owner.side == _SideCM.ALLY
                         else context.battlefield.enemy_team)
            has_other = False
            for ally in ally_team:
                if not ally.is_alive or ally.unit_id == owner.unit_id:
                    continue
                ally_has = any(
                    b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                    for b in ally.buffs
                ) or any(
                    d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                    for d in ally.debuffs
                )
                if ally_has:
                    has_other = True
                    break
            _log.info("[TRIGGER_COND] %s: check_other_allies_with_mark '%s' => %s",
                      owner.name, mark_name, has_other)
            return has_other

        # 230427 アクア・セービング+ (enemy 242305): 检查同阵营（含自身）持有指定mark的友方是否存在
        # 与check_other_allies_with_mark的区别：不排除owner自身（敌方版230428将汐風赋予自身）
        if cond_type == "check_allies_with_mark":
            mark_name = condition.get('mark_name', '')
            from ...entities_v2.enums import Side as _SideAM
            ally_team = (context.battlefield.friend_team
                         if owner.side == _SideAM.ALLY
                         else context.battlefield.enemy_team)
            has_ally = False
            for ally in ally_team:
                if not ally.is_alive:
                    continue
                ally_has = any(
                    b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                    for b in ally.buffs
                ) or any(
                    d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                    for d in ally.debuffs
                )
                if ally_has:
                    has_ally = True
                    break
            _log.info("[TRIGGER_COND] %s: check_allies_with_mark '%s' => %s",
                      owner.name, mark_name, has_ally)
            return has_ally

        # 130159 アクア・セービング: 检查triggered_by(持有mark的友方)的累计伤害>=max_hp的value%
        if cond_type == "ally_cumulative_damage_percent":
            triggered_by = context.triggered_by
            if triggered_by is None:
                _log.info("[TRIGGER_COND] %s: ally_cumulative_damage_percent -> no triggered_by => False",
                          owner.name)
                return False
            dmg_pct = (triggered_by.cumulative_hp_damage / triggered_by.max_hp * 100
                       ) if triggered_by.max_hp > 0 else 0
            result = _eval_condition(dmg_pct, op, val)
            _log.info("[TRIGGER_COND] %s: ally_cumulative_damage_percent %.1f%% %s %.0f%% => %s (triggered_by=%s, cumul=%d)",
                      owner.name, dmg_pct, op, val, result, triggered_by.name, triggered_by.cumulative_hp_damage)
            return result

        # 130159 アクア・セービング: PS互斥，检查指定PS是否已触发
        # 230427 アクア・セービング+ (on_cumulative_damage) vs 230426 ヒートアップ・ラブ+ (after_as_attacked)
        # 两者在同一action内互斥，230426优先级更高(id靠前)
        # 问题: CUMULATIVE_DAMAGE阶段在AFTER_AS_ATTACKED之前执行，
        #        检查230427时230426尚未触发，_triggered_ps_ids_in_phase中无230426
        # 修复: 若高优先级PS尚未触发，预测其是否将在后续阶段触发(检查冷却+评估global_condition)
        if cond_type == "self_ps_lower_priority_than":
            higher_ps_id = int(val)
            already_triggered = higher_ps_id in self._triggered_ps_ids_in_phase
            if already_triggered:
                _log.info("[TRIGGER_COND] %s: self_ps_lower_priority_than PS[%d] triggered=True => False (mutex)",
                          owner.name, higher_ps_id)
                return False
            # 高优先级PS尚未触发，预测其是否将在后续阶段触发
            _will_trigger = self._predict_ps_will_trigger(higher_ps_id, owner, context)
            if _will_trigger:
                _log.info("[TRIGGER_COND] %s: self_ps_lower_priority_than PS[%d] not yet triggered but WILL trigger => False (mutex)",
                          owner.name, higher_ps_id)
                return False
            _log.info("[TRIGGER_COND] %s: self_ps_lower_priority_than PS[%d] will NOT trigger => True (fallback)",
                      owner.name, higher_ps_id)
            return True

        _log.info("[TRIGGER_COND] %s: unknown condition type=%s → PASS (allow)", owner.name, cond_type)
        return True

    def _predict_ps_will_trigger(self, skill_id: int, owner: UnitState,
                                 context: TriggerContext) -> bool:
        """预测指定PS是否将在当前action的后续阶段触发

        用于self_ps_lower_priority_than互斥判断：
        当高优先级PS(如230426 after_as_attacked)尚未执行(在后续阶段)时，
        预测其触发条件是否满足，以决定是否阻止低优先级PS(如230427)触发。

        检查项：
        1. 冷却中 → 不会触发
        2. global_condition评估 → 条件是否满足
           使用当前context评估，但将triggered_by作为targets，
           模拟后续阶段(如AFTER_AS_ATTACKED)的上下文，使target_is_self等条件正确判断
        """
        if not self.data_loader:
            return False
        parsed = self.data_loader.get_parsed_skill_data(skill_id)
        if not parsed:
            return False
        # 冷却中 → 不会触发
        if owner.skill_cooldowns.get(skill_id, 0) > 0:
            _log.info("[TRIGGER_COND] %s: predict PS[%d] on cooldown => will NOT trigger",
                      owner.name, skill_id)
            return False
        gc = parsed.get('global_condition')
        if gc is None:
            return True
        # 构造预测上下文：将triggered_by放入targets，模拟后续阶段的上下文
        # 这样 target_is_self 等依赖context.targets的条件能正确判断
        predict_ctx = context
        if context.triggered_by and not context.targets:
            predict_ctx = TriggerContext(
                timing=context.timing,
                battlefield=context.battlefield,
                actor=context.actor,
                targets=[context.triggered_by],
                triggered_by=context.triggered_by,
                primary_target=context.primary_target,
            )
        result = self._check_condition(parsed, owner, context.timing, predict_ctx)
        _log.info("[TRIGGER_COND] %s: predict PS[%d] global_condition => %s",
                  owner.name, skill_id, result)
        return result

    def _process_candidates(self, candidates: List[TriggerInstance],
                             context: TriggerContext) -> List[TriggerAction]:
        candidates.sort(key=lambda x: x.priority)

        # 先制效果(is_preemptive)：回合开始时，先制技能无条件优先于非先制技能
        # 多个先制技能同时触发时，按速度降序排列；同速按位置顺序
        if context.timing == TriggerTiming.TURN_START:
            preemptive = []
            non_preemptive = []
            for cand in candidates:
                parsed = self.data_loader.get_parsed_skill_data(cand.skill_id) if self.data_loader else None
                is_pre = False
                if parsed:
                    for block in parsed.get('effect_blocks', []):
                        for eff in block.get('effects', []):
                            if eff.get('flags', {}).get('is_preemptive'):
                                is_pre = True
                                break
                        if is_pre:
                            break
                if is_pre:
                    preemptive.append(cand)
                else:
                    non_preemptive.append(cand)
            if preemptive:
                _log.info("[PREEMPTIVE] %d preemptive PS matched (executed before %d non-preemptive)",
                          len(preemptive), len(non_preemptive))
                candidates = preemptive + non_preemptive

        # 同時発動制限新机制：5类战斗流程时机各自维护全局标志位
        # 若该时机内已有simultaneous_limit PS成功执行（_simultaneous_limit_triggered_in_phase=True），
        # 则后续所有simultaneous_limit PS都不可触发
        # 同时检查exclusive_group（技能对级别互斥）
        if self._simultaneous_limit_triggered_in_phase or self._exclusive_group_triggered:
            filtered_candidates = []
            for cand in candidates:
                parsed = self.data_loader.get_parsed_skill_data(cand.skill_id) if self.data_loader else None
                is_simul = parsed and parsed.get('simultaneous_limit')
                excl_group = parsed.get('exclusive_group') if parsed else None
                if is_simul and self._simultaneous_limit_triggered_in_phase:
                    _skill_meta = self.data_loader.get_skill_by_id(cand.skill_id) if self.data_loader else None
                    _log.info("[SIMULTANEOUS_LIMIT_PHASE] %s PS[%s](id=%d) blocked: phase flag already set",
                              cand.owner.name, _skill_meta.name if _skill_meta else "?", cand.skill_id)
                    continue
                if excl_group and excl_group in self._exclusive_group_triggered:
                    _skill_meta = self.data_loader.get_skill_by_id(cand.skill_id) if self.data_loader else None
                    _log.info("[EXCLUSIVE_GROUP] %s PS[%s](id=%d) blocked: group '%s' already triggered",
                              cand.owner.name, _skill_meta.name if _skill_meta else "?", cand.skill_id, excl_group)
                    continue
                filtered_candidates.append(cand)
            candidates = filtered_candidates

        # 同時発動制限：当多个simultaneous_limit=true的PS匹配时，只保留速度最快的1个
        simultaneous_candidates = []
        normal_candidates = []
        for cand in candidates:
            parsed = self.data_loader.get_parsed_skill_data(cand.skill_id) if self.data_loader else None
            if parsed and parsed.get('simultaneous_limit'):
                simultaneous_candidates.append(cand)
            else:
                normal_candidates.append(cand)

        if simultaneous_candidates:
            # PP不足的simultaneous_limit PS不参与竞争（避免PP不足的PS因速度更快而胜出，
            # 导致实际可触发的PS被淘汰，如代助一避PP不足时デコイプロトコル应能触发）
            _pp_sufficient = []
            _pp_insufficient = []
            for cand in simultaneous_candidates:
                _skill_meta = self.data_loader.get_skill_by_id(cand.skill_id) if self.data_loader else None
                _cost = getattr(_skill_meta, 'resource_cost', 0) if _skill_meta else 0
                if _cost and _cost > 0 and cand.owner.current_pp < _cost:
                    _log.info("[SIMULTANEOUS_LIMIT_PP] %s PS[%s](id=%d) insufficient PP: %d < %d, excluded from simultaneous_limit competition",
                              cand.owner.name, _skill_meta.name if _skill_meta else "?",
                              cand.skill_id, cand.owner.current_pp, _cost)
                    _pp_insufficient.append(cand)
                else:
                    _pp_sufficient.append(cand)
            if _pp_sufficient:
                simultaneous_candidates = _pp_sufficient
            else:
                # 所有simultaneous_limit PS都PP不足，保留全部（执行时会因PP不足而失败，
                # 但不主动剔除以保留原有行为日志）
                _log.info("[SIMULTANEOUS_LIMIT_PP] all %d simultaneous_limit PS have insufficient PP",
                          len(simultaneous_candidates))
            # 按优先级排序后只取第1个（优先级已按速度降序+位置先后排列）
            best_simultaneous = simultaneous_candidates[0]
            _log.info("[SIMULTANEOUS_LIMIT] %d simultaneous_limit PS matched, selecting fastest: %s PS[%d]",
                      len(simultaneous_candidates), best_simultaneous.owner.name, best_simultaneous.skill_id)
            # 被淘汰的记录日志
            for dropped in simultaneous_candidates[1:]:
                _log.info("[SIMULTANEOUS_LIMIT] dropped: %s PS[%d] (slower)",
                          dropped.owner.name, dropped.skill_id)
            normal_candidates.append(best_simultaneous)
            # 重新排序
            normal_candidates.sort(key=lambda x: x.priority)
            candidates = normal_candidates

        actions = []
        for cand in candidates:
            # 受击后回复（230012等）：实际受伤的队伍成员全部阵亡时，没有可治疗对象，
            # 该PS不发动、不扣PP。不能用已死单位满足 target_is_ally 后、
            # 再退回默认索敌去治疗未受伤的原目标。
            if context.timing == TriggerTiming.AFTER_ALLY_ATTACKED and context.targets:
                _has_live_same_side = any(
                    t.is_alive and t.side == cand.owner.side for t in context.targets
                )
                if not _has_live_same_side and self.data_loader is not None:
                    _heal_primary_only = False
                    try:
                        _pd = self.data_loader.get_parsed_skill_data(cand.skill_id) or {}
                        _effs = [e for b in _pd.get('effect_blocks', []) for e in b.get('effects', [])]
                        _heal_primary_only = bool(_effs) and all(
                            e.get('effect_type') in ('heal', 'remove_debuff')
                            and e.get('target_identifier') == 'primary_target'
                            for e in _effs
                        )
                    except Exception:
                        _heal_primary_only = False
                    if _heal_primary_only:
                        _log.info("[TRIGGER_MATCH] %s: PS[%d] skipped, all actually attacked allies are dead",
                                  cand.owner.name, cand.skill_id)
                        continue
            params = {}
            if context.actor:
                params['trigger_attacker'] = context.actor
            if context.primary_target:
                params['primary_target'] = context.primary_target
            elif context.triggered_by:
                params['primary_target'] = context.triggered_by
            if context.targets:
                params['targets'] = context.targets
            if context.total_damage:
                params['total_damage'] = context.total_damage
            action = TriggerAction(
                skill_id=cand.skill_id,
                owner_id=cand.owner.unit_id,
                action_type="General",
                parameters=params,
                instance=cand,
            )
            actions.append(action)

        return actions

    def calculate_priority(self, unit: UnitState) -> int:
        # 使用包含buff/debuff的即时速度，而非入场基础速度
        if self.damage_service:
            speed = self.damage_service._calculate_final_stat(unit, "speed")
        else:
            speed = unit.speed
        pos_score = self._get_position_score(unit.position)
        return (-speed * 10000) + pos_score

    def _get_position_score(self, position: Position) -> int:
        mapping = {
            Position.ALLY_LEFT_FRONT: 1,
            Position.ALLY_CENTER_FRONT: 2,
            Position.ALLY_RIGHT_FRONT: 3,
            Position.ALLY_LEFT_BACK: 4,
            Position.ALLY_CENTER_BACK: 5,
            Position.ALLY_RIGHT_BACK: 6,
            Position.ENEMY_LEFT_FRONT: 7,
            Position.ENEMY_CENTER_FRONT: 8,
            Position.ENEMY_RIGHT_FRONT: 9,
            Position.ENEMY_LEFT_BACK: 10,
            Position.ENEMY_CENTER_BACK: 11,
            Position.ENEMY_RIGHT_BACK: 12,
        }
        return mapping.get(position, 99)

    @staticmethod
    def _is_back_row(unit: UnitState) -> bool:
        name = unit.position.name
        return "BACK" in name


_FRONT_POSITION_MAP: Dict[Position, Position] = {
    Position.ALLY_LEFT_BACK: Position.ALLY_LEFT_FRONT,
    Position.ALLY_CENTER_BACK: Position.ALLY_CENTER_FRONT,
    Position.ALLY_RIGHT_BACK: Position.ALLY_RIGHT_FRONT,
    Position.ENEMY_LEFT_BACK: Position.ENEMY_LEFT_FRONT,
    Position.ENEMY_CENTER_BACK: Position.ENEMY_CENTER_FRONT,
    Position.ENEMY_RIGHT_BACK: Position.ENEMY_RIGHT_FRONT,
}


def _get_front_position(pos: Position) -> Optional[Position]:
    return _FRONT_POSITION_MAP.get(pos)


# 位置 → (row, col)。与 target_service._POS_RC 保持一致（row0=前排）。
_POS_RC_TRIG = {
    Position.ALLY_LEFT_FRONT: (0, 0), Position.ALLY_CENTER_FRONT: (0, 1),
    Position.ALLY_RIGHT_FRONT: (0, 2), Position.ALLY_LEFT_BACK: (1, 0),
    Position.ALLY_CENTER_BACK: (1, 1), Position.ALLY_RIGHT_BACK: (1, 2),
    Position.ENEMY_LEFT_FRONT: (0, 0), Position.ENEMY_CENTER_FRONT: (0, 1),
    Position.ENEMY_RIGHT_FRONT: (0, 2), Position.ENEMY_LEFT_BACK: (1, 0),
    Position.ENEMY_CENTER_BACK: (1, 1), Position.ENEMY_RIGHT_BACK: (1, 2),
}


def _eval_condition(value: float, op: str, target: float) -> bool:
    if op == ">=":
        return value >= target
    if op == ">":
        return value > target
    if op == "<=":
        return value <= target
    if op == "<":
        return value < target
    if op == "==":
        return value == target
    if op == "!=":
        return value != target
    return False
