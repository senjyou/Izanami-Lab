#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
技能服务 v2
src/combat_v2/services/skill_service.py

负责:
- 技能消耗检查与扣除
- 技能效果执行 (集成 Target/Damage/Aura/Status 服务)
- 技能冷却管理
- 技能选择 AI
"""

import random
from typing import Dict, Any, Optional, List, Callable, Tuple
from ...entities_v2.unit_state import UnitState, BuffState, DamageLinkEntry
from ...entities_v2.battlefield_state import BattlefieldState
from ...entities_v2.enums import (
    SkillEffectType, AuraUpdateTiming, Position, SkillType, Side,
    ATTACK_DAMAGE_EFFECT_TYPES, is_attack_damage_effect,
)
from ..skill_data_resolver import ResolvedSkillData, SkillDataResolver
from ..battle_logger import battle_logger
from .damage_service import DamageResult

_log = battle_logger()

_POS_RC = {
    Position.ALLY_LEFT_FRONT: (0, 0), Position.ALLY_CENTER_FRONT: (0, 1), Position.ALLY_RIGHT_FRONT: (0, 2),
    Position.ALLY_LEFT_BACK: (1, 0), Position.ALLY_CENTER_BACK: (1, 1), Position.ALLY_RIGHT_BACK: (1, 2),
    Position.ENEMY_LEFT_FRONT: (0, 0), Position.ENEMY_CENTER_FRONT: (0, 1), Position.ENEMY_RIGHT_FRONT: (0, 2),
    Position.ENEMY_LEFT_BACK: (1, 0), Position.ENEMY_CENTER_BACK: (1, 1), Position.ENEMY_RIGHT_BACK: (1, 2),
}

_MASTERDATA_STATUS_MAP = {
    "burn": SkillEffectType.CONFLAGRATION.value,
    "stun": SkillEffectType.KNOCKOUT.value,
    "poison": SkillEffectType.POISON.value,
    "freeze": SkillEffectType.FREEZE.value,
    "凍結": SkillEffectType.FREEZE.value,
    "knockout": SkillEffectType.KNOCKOUT.value,
    "confusion": SkillEffectType.CONFUSION.value,
    "混乱": SkillEffectType.CONFUSION.value,
    "mark": SkillEffectType.MARK.value,
    "good_luck": "good_luck",
    "action_damage": SkillEffectType.ACTION_DAMAGE.value,
    "dmg": SkillEffectType.ACTION_DAMAGE.value,
    "genwaku": SkillEffectType.GENWAKU.value,
    "heal_link": SkillEffectType.HEAL_LINK.value,
    "darkness": SkillEffectType.DARKNESS.value,
}

_JSON_EFFECT_TO_ENUM: Dict[str, str] = {
    "atk_up": SkillEffectType.STATUS_ATTACK.value,
    "atk_down": SkillEffectType.STATUS_ATTACK.value,
    "def_up": SkillEffectType.STATUS_DEFENSE.value,
    "def_down": SkillEffectType.STATUS_DEFENSE.value,
    "spd_up": SkillEffectType.STATUS_SPEED.value,
    "spd_down": SkillEffectType.STATUS_SPEED.value,
    "crit_rate_up": SkillEffectType.STATUS_CRITICAL_CHANCE.value,
    "crit_rate_down": SkillEffectType.STATUS_CRITICAL_CHANCE.value,
    "crit_dmg_up": SkillEffectType.CRITICAL_BONUS_MODIFICATION.value,
    "crit_dmg_down": SkillEffectType.CRITICAL_BONUS_MODIFICATION.value,
    "dmg_dealt_up": SkillEffectType.DEALT_DAMAGE.value,
    "dmg_dealt_down": SkillEffectType.DEALT_DAMAGE.value,
    "dmg_taken_up": SkillEffectType.RECEIVED_DAMAGE.value,
    "dmg_taken_down": SkillEffectType.RECEIVED_DAMAGE.value,
    "heal_efficacy_up": SkillEffectType.RECEIVED_HEALING.value,
    "received_healing": SkillEffectType.RECEIVED_HEALING.value,
    "heal_efficacy_down": SkillEffectType.RECEIVED_HEALING.value,
    "skill_power_up": SkillEffectType.MODIFY_SKILL_POWER.value,
    "max_hp_up": SkillEffectType.STATUS_MAX_HP.value,
    "add_max_ap": SkillEffectType.STATUS_MAX_AP.value,
    "shield": SkillEffectType.SHIELD.value,
    "guard": SkillEffectType.GUARD.value,
    "perfect_evasion": SkillEffectType.EVADE.value,
    "ignore_defense": SkillEffectType.PENETRATE_DEFENSE.value,
    "ignore_shield": SkillEffectType.SURE_HIT.value,
    "sure_hit": SkillEffectType.SURE_HIT.value,
    "add_damage_to_attack": SkillEffectType.ENCHANT_DAMAGE.value,
    "add_damage": SkillEffectType.ADD_DAMAGE.value,
    "counter_stance": SkillEffectType.ENCHANT_DAMAGE.value,
    "poison": SkillEffectType.POISON.value,
    "cover": SkillEffectType.INTERCEPT.value,
    "heal_over_time": SkillEffectType.HEAL_OVER_TIME.value,
    "critical_forbidden": SkillEffectType.CRITICAL_FORBIDDEN.value,
    "sub_unit": SkillEffectType.SUB_UNIT.value,
    "dmg_invulnerable": SkillEffectType.DMG_INVULNERABLE.value,
    "block_specific_aura": SkillEffectType.BLOCK_SPECIFIC_AURA.value,
    "block_auras": SkillEffectType.BLOCK_AURAS.value,
    "ep_gain_down": SkillEffectType.EP_GAIN_DOWN.value,
    "ep_gain_up": SkillEffectType.EP_GAIN_UP.value,
    "modify_pp": SkillEffectType.MODIFY_PP.value,
    "advantage_damage_up": SkillEffectType.ADVANTAGE_DAMAGE_UP.value,
    "advantage_damage_down": SkillEffectType.ADVANTAGE_DAMAGE_DOWN.value,
}


def _eval_block_condition(value, op: str, target) -> bool:
    if op == '==':
        return value == target
    if op == '!=':
        return value != target
    if op == '>':
        return value > target
    if op == '>=':
        return value >= target
    if op == '<':
        return value < target
    if op == '<=':
        return value <= target
    return False


class SkillService:

    def __init__(self, data_loader, resource_service,
                 target_service=None, damage_service=None,
                 aura_service=None, status_service=None,
                 trigger_service=None):
        self.data_loader = data_loader
        self.resource_service = resource_service
        self.target_service = target_service
        self.damage_service = damage_service
        self.aura_service = aura_service
        self.status_service = status_service
        self.trigger_service = trigger_service
        self._resolver = SkillDataResolver(data_loader)
        self._per_hit_hp_losses: Dict[str, List[int]] = {}  # 各目标的per-hit HP损失列表，供累计伤害per-hit检查使用

        self._battlefield: Optional[BattlefieldState] = None
        self._recursion_guard: bool = False
        self._before_attack_triggers_fired: bool = False  # 同一技能内只触发一次before_attack触发器
        self._on_crit_blocks: list = []
        self._on_crit_applied: bool = False  # 兼容标志：整个on_crit处理是否已触发
        self._on_crit_block_executed: dict = {}  # 记录once_per_skill=true的block是否已执行
        self._on_crit_target = None  # 当前暴击目标，供crit_target target_type使用
        self._on_crit_immediate_blocks: list = []  # 即时on_crit blocks（aura效果），在hit循环中通过callback施加
        self._on_crit_immediate_applied: set = set()  # 已施加即时on_crit效果的目标unit_id集合
        self._on_crit_effects: list = []  # 收集on_crit块的效果结果
        self._deferred_on_crit_targets: list = []  # 延迟执行的on_crit目标列表
        self._block_damage_targets = None
        self._prev_block_damage_targets = {}
        # block级别heal/status目标缓存（供后续block的heal_target_hp_below/status_target_hp_above条件引用）
        self._block_heal_targets: Dict[str, list] = {}
        self._prev_block_heal_targets: Dict[str, list] = {}
        self._block_status_targets: Dict[str, list] = {}
        self._prev_block_status_targets: Dict[str, list] = {}
        self._block_damage_total: Dict[int, int] = {}  # block_id -> 该block内累计伤害总和 (供 split_heal_by_damage 读取)
        self._current_block_id: int = 0  # 当前正在执行的 block_id
        self._current_attack_targets: List[UnitState] = []  # 当前AS技能攻击的所有目标（用于PS cover效果选择）
        self._current_skill_id: int = 0
        self._current_layer_group: str = ""  # 层数盾: 当前施放中の盾层组id（同组buff一起消失）
        self._trigger_total_damage: int = 0  # 触发PS的技能总伤害（用于total_damage_le条件）
        self._current_skill_priority: Optional[int] = None
        self._last_damage_hp_before: Dict[str, int] = {}
        self._newly_created_sub_unit_ids: set = set()  # SubUnit buff_ids created in current skill, skip their first attack
        self._inline_ps_results: list = []
        self._debuffs_applied_this_skill: set = set()
        self._caster_buffs_active_during_damage: set = set()  # caster的buff在damage效果执行时已存在（用于attack_limited清理区分前后付与）
        self._is_memory_card_execution: bool = False
        self._pending_deaths: set = set()  # 延迟阵亡判定：技能结算完成后统一处理
        # 付与者倒下时立即解除 source_death_remove 效果的回调（由 BattleFlowController 注入）
        self._source_death_cleanup: Optional[Callable[[list], None]] = None
        self._tactical_exercise_mode: bool = False  # 战术演习模式：敌人会复活，target_survived使用is_alive判断
        self._skill_name_cache: Dict[int, str] = {}  # skill_id -> name cache
        self._branch_override_func: Optional[Callable[[Dict], int]] = None  # 分支选择覆盖函数
        self._random_draw_override_func: Optional[Callable[[Dict], int]] = None  # random_draw覆盖函数（逐步暴击分支决策）
        self._pending_crit_triggers: list = []  # 待处理的暴击触发器（_execute_trigger_actions_inline 直接调用时使用）
        self._ps_received_targets: list = []  # PS技能の非damage効果対象unitリスト(after_ps_receivedトリガー用)
        self._current_skill_is_ps: bool = False  # 現在実行中の技能がPSかどうか
        # 内联PS叙事排序：执行起始序号 + 是否处于before_*窗口（含其嵌套链，如after_ps_use链）
        # → battle_flow_controller 依此在「伤害前/伤害后」正确分组并按执行顺序输出叙事
        self._inline_ps_seq: int = 0
        self._in_before_inline_window: bool = False

    def _get_skill_name(self, skill_id: int) -> str:
        """获取技能名称（带缓存）"""
        if skill_id in self._skill_name_cache:
            return self._skill_name_cache[skill_id]
        try:
            sd = self.data_loader.get_skill_by_id(skill_id)
            name = getattr(sd, 'name', '') or ''
        except Exception:
            name = ''
        self._skill_name_cache[skill_id] = name
        return name

    def _resolve_tag_value_for_caster(self, caster: UnitState, effect, tag_name: str):
        """解析指定tag的数值（基于当前技能等级）"""
        if not tag_name or not hasattr(self, '_resolver') or not self._resolver:
            return None
        skill_id = getattr(self, '_current_skill_id', 0) or 0
        if not skill_id:
            return None
        _skill_level = caster.skill_levels.get(skill_id, 1)
        meta = self.data_loader.get_skill_by_id(skill_id)
        if not meta:
            return None
        try:
            tag_values = self._resolver._resolve_template_tags(meta, _skill_level)
            resolved = tag_values.get(tag_name)
            return float(resolved) if resolved is not None else None
        except Exception:
            return None

    def set_battlefield(self, battlefield: BattlefieldState):
        self._battlefield = battlefield

    def set_source_death_cleanup(self, func: Optional[Callable[[list], None]]):
        """注入「付与者倒下 → 解除其施加的 source_death_remove 效果」的回调。

        由 BattleFlowController 注入 `_remove_source_death_buffs_from_dead`。
        """
        self._source_death_cleanup = func

    def _register_pending_death(self, unit: UnitState):
        """登记延迟阵亡，并**立即**解除该单位作为付与者施加的 source_death_remove 效果。

        为什么需要「立即」：
          延迟阵亡（is_alive 保持 True 直到技能结束）是为了让 target_survived 等
          条件判定与击杀统计在技能内部保持一致，这个语义要保留。
          但「付与者が倒れると解除される」类效果（source_death_remove）在 HP 归零的
          瞬间就应该消失 —— 否则**同一技能的后续 block** 仍会吃到已倒下付与者的
          debuff。

        实测 bug 实例（step_crit_console_tactical_20261015_224154.txt）：
          「なにするかーーー！！」第二段的主伤害。
          ニーナ／ジーナ・ミーシナ 行动时给我方全体上了 atk_down -20%（带
          source_death_remove）。第一段把 ニーナ 打到 HP=0（延迟阵亡），
          第二段却仍带着这个 -20% 计算 →
              final_atk = 109158 × (1 + 0.94 − 0.20) + 1250 = 191184 → 142056
          而实战为
              final_atk = 109158 × (1 + 0.94) + 1250 = 213016 → 167276
          （实测 167281，差异仅为显示取整）。
          清理日志也确实晚到技能结束才出现（processing pending deaths 之后）。
        """
        self._pending_deaths.add(unit.unit_id)
        if self._source_death_cleanup is None:
            return
        try:
            self._source_death_cleanup([unit])
        except Exception as e:  # 清理失败不得中断技能结算
            _log.warning("[SOURCE_DEATH_REMOVE] %s: cleanup failed: %s", unit.name, e)
            return
        # 被移除的可能是眩晕/冻结等控制类效果，需同步 is_stunned 等标志位
        if self.aura_service is not None and self._battlefield is not None:
            for u in self._battlefield.get_all_units():
                self.aura_service._sync_stun_freeze_flags(u)

    def _will_revive(self, unit: UnitState) -> bool:
        """该单位 HP 归零后是否还会复活（自定义木桩的复活次数未耗尽）。

        给 target_survived / any_target_survived 一类「目标还活着吗」的条件用：
        木桩配了复活时，它与战术演习敌方一样属于「延迟倒下」，不能只看
        current_hp <= 0。
        """
        if unit is None:
            return False
        return (getattr(unit, "revive_total", 0) > getattr(unit, "revives_used", 0)
                and getattr(unit, "current_hp", 0) <= 0)

    def set_branch_override(self, func: Optional[Callable[[Dict], int]]):
        """设置分支选择覆盖函数。func接收context dict，返回选中的block_id"""
        self._branch_override_func = func

    def clear_branch_override(self):
        """清除分支选择覆盖函数，恢复随机选择"""
        self._branch_override_func = None

    def set_random_draw_override(self, func: Optional[Callable[[Dict], int]]):
        """设置random_draw覆盖函数。func接收context dict，返回选中的候选索引"""
        self._random_draw_override_func = func

    def clear_random_draw_override(self):
        """清除random_draw覆盖函数，恢复随机选择"""
        self._random_draw_override_func = None

    def _generate_branch_description(self, block) -> str:
        """从 block.effects 生成分支效果描述（简洁版）"""
        if not block or not hasattr(block, 'effects') or not block.effects:
            return "无效果"
        parts = []
        for eff in block.effects:
            et = getattr(eff, 'effect_type', '') or ''
            flags = getattr(eff, 'flags', None) or {}
            if et == 'damage':
                hits = getattr(eff, 'hit_count', None) or 1
                is_en = flags.get('is_en_attack', False)
                parts.append(f"{hits}hit{' EN' if is_en else ''}伤害")
            elif et == 'add_status':
                st = flags.get('status_type', '')
                dur = getattr(eff, 'duration', 0) or 0
                parts.append(f"{st}{dur}action" if dur else st)
            elif et == 'heal':
                heal_base = flags.get('heal_base', '')
                parts.append(f"回復({heal_base})" if heal_base else "回復")
            elif et == 'lifesteal':
                val = getattr(eff, 'value', 0) or 0
                parts.append(f"吸血{int(val)}%")
            elif et == 'remove_ep':
                val = getattr(eff, 'value', 1) or 1
                parts.append(f"减EP{val}")
            elif et == 'remove_pp':
                val = getattr(eff, 'value', 1) or 1
                parts.append(f"减PP{val}")
            elif et == 'dmg_dealt_down':
                parts.append("降攻")
            elif et == 'dmg_taken_down':
                parts.append("减伤")
            elif et == 'perfect_evasion':
                hits = getattr(eff, 'hit_count', 1) or 1
                parts.append(f"{hits}次回避")
            elif et == 'shield':
                parts.append("护盾")
            elif et == 'remove_all_buffs':
                parts.append("清buff")
            elif et == 'remove_all_debuffs':
                parts.append("清debuff")
            elif et == 'counter_stance':
                parts.append("反击架势")
            elif et == 'cover':
                parts.append("援护")
            else:
                parts.append(et)
        return " + ".join(parts) if parts else "无效果"

    def _execute_trigger_actions_inline(self, actions: list, battlefield: BattlefieldState,
                                          trigger_timing: str = None) -> None:
        if not actions:
            return
        _log.info("[INLINE_EXEC] _execute_trigger_actions_inline called with %d actions, timing=%s",
                  len(actions), trigger_timing)
        for action in actions:
            owner = action.instance.owner
            skill_data = self.data_loader.get_skill_by_id(action.skill_id)
            skill_name = skill_data.name if skill_data else "?"

            if getattr(owner, 'is_confused', False) or getattr(owner, 'is_genwaku', False):
                _log.info("[INLINE_EXEC] %s: SKIPPED PS[%s] (confused=%s genwaku=%s)",
                          owner.name, skill_name, owner.is_confused, owner.is_genwaku)
                continue

            trigger_attacker = action.parameters.get('trigger_attacker') if hasattr(action, 'parameters') else None
            primary_target = action.parameters.get('primary_target') if hasattr(action, 'parameters') else None
            damaged_targets = action.parameters.get('targets') if hasattr(action, 'parameters') else None
            total_damage = action.parameters.get('total_damage') if hasattr(action, 'parameters') else None
            # 先保存**外层**的触发上下文，再覆盖成本次 action 的值。
            # 顺序至关重要：若先覆盖再保存，saved 里存的就是内层自己的攻击者，
            # 收尾时又把外层还原成内层的值（修复无效）。见循环末尾的还原处。
            saved_trigger_attacker = getattr(self, '_trigger_attacker', None)
            saved_primary_target = getattr(self, '_primary_target', None)
            if trigger_attacker:
                self._trigger_attacker = trigger_attacker
            if primary_target:
                self._primary_target = primary_target
            if damaged_targets:
                self._damaged_targets = damaged_targets
            if total_damage is not None:
                self._trigger_total_damage = total_damage
            else:
                self._trigger_total_damage = 0

            # 仅用于**叙事**的目标：cover 类 PS（如 130088「ネガティブヘイト」
            # = 他の味方が攻撃される前に発動して肩代わり）的 primary_target 恒为 None，
            # 但触发上下文里的 targets[0] 就是「被掩护的队友」，游戏把
            # PawnUsesSkillEvent.TargetPawnId 记成它。
            # 注意：**不能写回 self._primary_target**（会改变 lowest_hp_row_only /
            # adjacent_enemies 等依赖它的技能的目标选择，进而改坏伤害）。这里只做局部变量。
            narrate_target = primary_target
            if narrate_target is None and damaged_targets:
                _first = damaged_targets[0] if isinstance(damaged_targets, (list, tuple)) else None
                if _first is not None:
                    narrate_target = getattr(_first, 'unit_id', _first)

            # 保存外层技能的_current_skill_id，防止内层execute_skill覆盖
            saved_current_skill_id = self._current_skill_id

            # 保存外层技能的_current_layer_group（层数盾），防止内层execute_skill清空
            saved_layer_group = getattr(self, '_current_layer_group', '')

            # 保存外层技能的_before_attack_triggers_fired，防止内层execute_skill重置
            saved_before_attack_fired = self._before_attack_triggers_fired

            # 保存外层技能的pending_deaths，防止内层execute_skill提前处理
            saved_pending_deaths = set(self._pending_deaths)
            self._pending_deaths.clear()

            # 保存外层技能的_block_damage_targets，防止内层execute_skill覆盖
            saved_block_targets = self._block_damage_targets

            # 保存外层技能的_last_primary_target，防止内层execute_skill覆盖
            saved_last_primary_target = getattr(self, '_last_primary_target', None)

            # 保存外层技能的_last_heal_targets，防止内层execute_skill覆盖
            saved_last_heal_targets = list(getattr(self, '_last_heal_targets', []))

            # 保存外层技能的_original_primary_target，防止内层execute_skill覆盖
            saved_original_primary_target = getattr(self, '_original_primary_target', None)

            # 保存外层技能的_block_evaded_targets，防止内层execute_skill清空
            saved_evaded_targets = set(getattr(self, '_block_evaded_targets', set()))

            # 保存外层技能的_skill_evaded_targets，防止内层execute_skill清空
            saved_skill_evaded_targets = set(getattr(self, '_skill_evaded_targets', set()))

            # 保存外层技能的_newly_created_sub_unit_ids，防止内层execute_skill清空
            saved_new_sub_units = set(self._newly_created_sub_unit_ids)

            # 保存外层技能的_inline_ps_results，防止内层execute_skill清空
            saved_ps_results = list(self._inline_ps_results)
            self._inline_ps_results.clear()

            # 保存外层技能的_pending_crit_triggers，防止内层execute_skill覆盖
            saved_crit_triggers = list(self._pending_crit_triggers)
            self._pending_crit_triggers = []

            # 保存外层技能的_pre_scanned_cover_candidates，防止内层execute_skill覆盖
            saved_pre_scanned_cover_candidates = list(getattr(self, '_pre_scanned_cover_candidates', []))
            saved_pre_scanned_non_damage_enemy_targets = list(getattr(self, '_pre_scanned_non_damage_enemy_targets', []))

            # 保存外层技能的on_crit相关状态，防止内层execute_skill清空
            # （如220369紫影の斬撃的on_crit modify_pp block会被before_any_attacked PS的内层execute_skill清空）
            saved_on_crit_blocks = list(self._on_crit_blocks)
            saved_on_crit_applied = self._on_crit_applied
            saved_on_crit_block_executed = dict(self._on_crit_block_executed)
            saved_on_crit_target = self._on_crit_target
            saved_on_crit_immediate_blocks = list(self._on_crit_immediate_blocks)
            saved_on_crit_immediate_applied = set(self._on_crit_immediate_applied)
            saved_on_crit_effects = list(self._on_crit_effects)
            saved_deferred_on_crit_targets = list(self._deferred_on_crit_targets)

            # 保存外层技能的_marks_at_start_by_unit快照，防止内层execute_skill覆盖
            saved_marks_at_start = getattr(self, '_marks_at_start', None)
            saved_marks_at_start_by_unit = getattr(self, '_marks_at_start_by_unit', None)

            # 叙事分组状态：before_*窗口内（含嵌套链）执行的PS应在伤害前输出叙事。
            # 本窗口timing为before_*时置True；嵌套调用（如after_ps_use链）继承外层值，
            # 且仅在append完成后恢复，确保嵌套链的结果也被标记为early。
            saved_in_before_window = self._in_before_inline_window
            if trigger_timing and trigger_timing.startswith("before_"):
                self._in_before_inline_window = True

            # 执行起始序号：用于叙事按实际执行顺序输出（嵌套链的append顺序可能倒置）
            self._inline_ps_seq += 1
            _action_seq = self._inline_ps_seq

            skill_result = self.execute_skill(
                caster=owner,
                skill_id=action.skill_id,
                battlefield=battlefield,
                skip_cost=False,
                defer_crit_triggers=True,
            )

            # 仅在技能执行成功时设置冷却时间，避免PP不足等失败情况下冷却被错误重置
            if skill_result.get("success"):
                self.update_cooldown_after_skill_use(owner, action.skill_id)

                # crit_count_mod触发器：PS技能执行成功后清空暴击计数器
                parsed = self.data_loader.get_parsed_skill_data(action.skill_id) if self.data_loader else None
                if parsed:
                    gc = parsed.get('global_condition', {})
                    if gc and gc.get('type') == 'crit_count_mod':
                        owner.crit_counter = 0
                        _log.info("[CRIT_RESET] %s: crit_counter reset to 0 after inline PS[%s] executed successfully",
                                  owner.name, skill_name)

                    # once_per_battle: PS成功执行后标记，确保整个战斗中只触发一次（如130165 いっしょにがんばる）
                    if parsed.get('once_per_battle'):
                        owner.once_per_battle_triggered.add(action.skill_id)
                        _log.info("[ONCE_PER_BATTLE] %s: PS[%s](id=%d) marked as triggered, will not trigger again this battle",
                                  owner.name, skill_name, action.skill_id)

                    # once_per_action: PS成功执行后标记，确保本次行动内不再触发（如230500 ランパートシャッター+）
                    if parsed.get('once_per_action'):
                        owner.once_per_action_triggered.add(action.skill_id)
                        _log.info("[ONCE_PER_ACTION] %s: PS[%s](id=%d) marked as triggered, will not trigger again this action",
                                  owner.name, skill_name, action.skill_id)

                # after_ps_use钩子（101302 セントリフレイン130173）:
                # 自身PS执行成功后收集并执行「パッシブスキルを使用した後に発動」类PS
                self._run_after_ps_use_hook(owner, action.skill_id, battlefield)

            # 恢复外层技能的_current_skill_id
            self._current_skill_id = saved_current_skill_id

            # 恢复外层技能的_current_layer_group（层数盾）
            self._current_layer_group = saved_layer_group

            # 恢复外层技能的_before_attack_triggers_fired
            self._before_attack_triggers_fired = saved_before_attack_fired

            # 恢复外层技能的pending_deaths，合并内层新增的
            self._pending_deaths.update(saved_pending_deaths)

            # 恢复外层技能的_block_damage_targets
            self._block_damage_targets = saved_block_targets

            # 恢复外层技能的_last_primary_target
            self._last_primary_target = saved_last_primary_target

            # 恢复外层技能的_last_heal_targets
            self._last_heal_targets = saved_last_heal_targets

            # 恢复外层技能的_original_primary_target
            self._original_primary_target = saved_original_primary_target

            # 恢复外层技能的_block_evaded_targets，合并内层新增的
            self._block_evaded_targets = saved_evaded_targets
            inner_evaded = getattr(self, '_block_evaded_targets', set())
            self._block_evaded_targets.update(inner_evaded)

            # 恢复外层技能的_skill_evaded_targets，合并内层新增的
            self._skill_evaded_targets = saved_skill_evaded_targets
            inner_skill_evaded = getattr(self, '_skill_evaded_targets', set())
            self._skill_evaded_targets.update(inner_skill_evaded)

            # 恢复外层技能的_newly_created_sub_unit_ids，合并内层新增的
            self._newly_created_sub_unit_ids.update(saved_new_sub_units)

            # 恢复外层技能的_inline_ps_results，合并内层PS结果
            inner_ps_results = list(self._inline_ps_results)
            self._inline_ps_results = saved_ps_results
            self._inline_ps_results.extend(inner_ps_results)

            # 内层PS的pending_crit_triggers也需要合并到外层
            # execute_skill不再内部执行crit triggers，改为返回在result中
            inner_crit_triggers = skill_result.get("pending_crit_triggers", [])
            self._pending_crit_triggers = saved_crit_triggers + inner_crit_triggers

            # 恢复外层技能的_pre_scanned_cover_candidates
            self._pre_scanned_cover_candidates = saved_pre_scanned_cover_candidates
            self._pre_scanned_non_damage_enemy_targets = saved_pre_scanned_non_damage_enemy_targets

            # 恢复外层技能的on_crit相关状态
            self._on_crit_blocks = saved_on_crit_blocks
            self._on_crit_applied = saved_on_crit_applied
            self._on_crit_block_executed = saved_on_crit_block_executed
            self._on_crit_target = saved_on_crit_target
            self._on_crit_immediate_blocks = saved_on_crit_immediate_blocks
            self._on_crit_immediate_applied = saved_on_crit_immediate_applied
            self._on_crit_effects = saved_on_crit_effects
            self._deferred_on_crit_targets = saved_deferred_on_crit_targets

            # 恢复外层技能的mark快照
            self._marks_at_start = saved_marks_at_start
            self._marks_at_start_by_unit = saved_marks_at_start_by_unit

            if skill_result.get("success") and skill_result.get("effects_applied"):
                self._inline_ps_results.append({
                    "owner": owner,
                    "skill_id": action.skill_id,
                    "skill_name": skill_name,
                    "result": skill_result,
                    "trigger_timing": trigger_timing,
                    # 叙事分组：before_*窗口及其嵌套链执行的PS在伤害前输出；seq保证按执行顺序
                    "narrate_early": self._in_before_inline_window,
                    "seq": _action_seq,
                    # 叙事用的主目标（如 cover 类 PS 的「被掩护者」）。
                    # 游戏把 PawnUsesSkillEvent.TargetPawnId 记成它，而不是施法者自己。
                    # 用 narrate_target（局部量），不写回 self._primary_target。
                    "primary_target": narrate_target,
                })
            # 注意：**执行失败（如资源不足）的 PS 不产出任何叙事**。
            # 依据（quest 400270 实测）：遊戲側 PawnPreparesSkillEvent 与 PawnUsesSkillEvent
            # 数量恒等（均为 270），且「ネガティブヘイト」sim 成功 7 次 / 失败 12 次，
            # 游戏侧恰好只记录 7 次 —— 失败时既无 prepare 也无 use。
            # 曾在此处为失败补发 skill_use，导致 sim 多出 12 条事件、整条时序错位。

            # append完成后恢复窗口标记（嵌套调用继承外层值，见循环开头说明）
            self._in_before_inline_window = saved_in_before_window

            # 恢复外层技能的触发上下文（**不能简单地清成 None**）。
            # 内层PS执行完后必须还原成调用前的值：外层若正处于
            # 「反击 + 对攻击者上debuff」这类流程中间，清成 None 会让外层的
            # target_identifier=trigger_attacker 失去目标而回退到 select_targets。
            # 无外层上下文时 saved 值本身即为 None，效果与原逻辑一致。
            self._trigger_attacker = saved_trigger_attacker
            self._primary_target = saved_primary_target

    def _run_after_ps_use_hook(self, owner: UnitState, executed_skill_id: int,
                                battlefield: BattlefieldState) -> None:
        """after_ps_use钩子（101302 セントリフレイン130173）。

        「パッシブスキルを使用した後に発動」类PS：自身PS执行成功后收集并执行。
        防递归：刚执行的PS自身不再触发自身（filtered），
        后续链式触发由 _execute_trigger_actions_inline 内的钩子自然接力，
        深度受 PP/EP 资源约束有界。
        """
        if not self.trigger_service:
            return
        actions = self.trigger_service.trigger_after_ps_use(owner, executed_skill_id, battlefield)
        filtered = [a for a in actions if a.skill_id != executed_skill_id]
        if not filtered:
            return
        _log.info("[AFTER_PS_USE] %s: %d after_ps_use action(s) after PS[%d]",
                  owner.name, len(filtered), executed_skill_id)
        self._execute_trigger_actions_inline(filtered, battlefield, trigger_timing='after_ps_use')

    def check_skill_cost(self, unit: UnitState, skill_id: int) -> bool:
        skill_data = self.data_loader.get_skill_by_id(skill_id)
        if not skill_data:
            return False

        cost = skill_data.resource_cost

        if skill_data.skill_type == 1:  # AS
            if unit.current_ap < cost:
                return False
        elif skill_data.skill_type == 2:  # PS
            if unit.current_pp < cost:
                return False
        elif skill_data.skill_type == 3:  # EX
            if unit.current_ep < unit.max_extra_point:
                return False
        return True

    def _evaluate_global_condition(self, gc, caster: UnitState,
                                   battlefield: BattlefieldState,
                                   skill_name: str = "",
                                   skill_id: int = 0) -> bool:
        """评估单个global_condition或condition_list。

        返回True表示条件满足（技能可发动）；False表示条件不满足（技能应跳过）。
        支持 type=condition_list 时按mode聚合子条件。
        """
        if not gc or not isinstance(gc, dict):
            return True
        gc_type = gc.get('type')

        # condition_list / and / or: 聚合多个子条件
        # 支持 type='condition_list'(mode='all'/'any') / type='and' / type='or'
        # 'and' 与 block_condition 的 'and' 语义一致（如120158 たまには子供っぽく）
        if gc_type in ('condition_list', 'and', 'or'):
            if gc_type == 'condition_list':
                mode = gc.get('mode', 'all')
            elif gc_type == 'and':
                mode = 'all'
            else:  # 'or'
                mode = 'any'
            sub_conditions = gc.get('conditions', [])
            if not sub_conditions:
                return True
            results = [self._evaluate_global_condition(sc, caster, battlefield, skill_name,
                                                       skill_id=skill_id)
                       for sc in sub_conditions]
            if mode == 'all':
                return all(results)
            else:  # any
                return any(results)

        if gc_type == 'round_number':
            cur_round = battlefield.turn_number
            gc_op = gc.get('operator', '==')
            gc_val = gc.get('value', 0)
            if not _eval_block_condition(cur_round, gc_op, gc_val):
                _log.info("[SKILL_GC] %s: [%s] round_number %d %s %d not met",
                          caster.name, skill_name, cur_round, gc_op, gc_val)
                return False
        elif gc_type in ('furthest_enemy_element_in', 'furthest_enemy_element_not_in'):
            # 130191 開戦時戦況判定: 最も遠い敵の属性が指定リストに含まれるか
            _vals = gc.get('values') or [gc.get('value')]
            _vals = {int(v) for v in _vals if v is not None}
            _enemy_team = (battlefield.enemy_team if caster.side == Side.ALLY
                           else battlefield.friend_team)
            _cands = [u for u in _enemy_team if u.is_alive]
            if not _cands:
                _log.info("[SKILL_GC] %s: [%s] %s -> no enemy, not met",
                          caster.name, skill_name, gc_type)
                return False
            _furthest = min(_cands, key=lambda u: self._get_farthest_key(caster.position, u))
            _elems = {getattr(_furthest, 'element', 0)}
            _fs = getattr(_furthest, 'sub_element', 0)
            if _fs:
                _elems.add(_fs)
            _hit = bool(_elems & _vals)
            _ok = _hit if gc_type == 'furthest_enemy_element_in' else (not _hit)
            _log.info("[SKILL_GC] %s: [%s] %s furthest=%s elems=%s values=%s => %s",
                      caster.name, skill_name, gc_type, _furthest.name,
                      sorted(_elems), sorted(_vals), _ok)
            if not _ok:
                return False
        elif gc_type in ('self_has_status', 'self_lacks_status'):
            # 自身の「命名状態」（非状態異常）の有無で発動を制御する。
            # 130198 サイドチャネル・リード「自身が『偵察』状態の場合、このスキルは発動しない」
            # → self_lacks_status / 130199「（発動条件なし）」等で使用。
            # 「偵察」は add_status で付与され BuffState.effect_type="偵察" を持つ。
            _gc_status = str(gc.get('status_name') or gc.get('value', '') or '')
            _has_gc_status = any(
                (b.effect_type or '') == _gc_status or (getattr(b, 'name', '') or '') == _gc_status
                for b in (caster.buffs or [])
            ) or any(
                (d.effect_type or '') == _gc_status or (getattr(d, 'name', '') or '') == _gc_status
                for d in (caster.debuffs or [])
            )
            _gc_status_ok = _has_gc_status if gc_type == 'self_has_status' else (not _has_gc_status)
            _log.info("[SKILL_GC] %s: [%s] %s '%s' (has=%s) => %s",
                      caster.name, skill_name, gc_type, _gc_status,
                      _has_gc_status, _gc_status_ok)
            if not _gc_status_ok:
                return False
        elif gc_type == 'self_lacks_mark':
            gc_mark_name = gc.get('mark_name', '')
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == gc_mark_name
                for b in caster.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == gc_mark_name
                for d in caster.debuffs
            )
            if has_mark:
                _log.info("[SKILL_GC] %s: [%s] self_lacks_mark '%s': mark found, blocked",
                          caster.name, skill_name, gc_mark_name)
                return False
        elif gc_type == 'self_mark_count':
            # 自身持有的指定mark数量比较（如120167「ネクサスエッジオーバーロード」
            # 自身「呼応」>=10时技能不发动）
            gc_mark_name = gc.get('mark_name', '')
            gc_op = gc.get('operator', '>=') or '>='
            gc_val = gc.get('value', gc.get('pct', 0)) or 0
            gc_count = sum(
                1 for b in caster.buffs
                if b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == gc_mark_name
            ) + sum(
                1 for d in caster.debuffs
                if d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == gc_mark_name
            )
            if not _eval_block_condition(gc_count, gc_op, gc_val):
                _log.info("[SKILL_GC] %s: [%s] self_mark_count '%s' = %d %s %d not met, blocked",
                          caster.name, skill_name, gc_mark_name, gc_count, gc_op, gc_val)
                return False
        elif gc_type == 'ally_hp_below_exists':
            # 存在HP%低于pct的友方（含自身）时条件满足（如120154「HPが70%未満の味方がいる」）
            pct = gc.get('pct', 0)
            from src.entities_v2.enums import Side as _SideGC
            team = battlefield.friend_team if caster.side == _SideGC.ALLY else battlefield.enemy_team
            _gc_inclusive = bool(gc.get('inclusive', False)) or str(gc.get('operator', '')) in ('<=', 'le')
            found = any(
                u.is_alive and u.max_hp > 0 and (
                    (u.current_hp / u.max_hp * 100.0) <= pct if _gc_inclusive
                    else (u.current_hp / u.max_hp * 100.0) < pct)
                for u in team
            )
            if not found:
                _log.info("[SKILL_GC] %s: [%s] ally_hp_below_exists pct=%.0f: no ally below threshold, blocked",
                          caster.name, skill_name, pct)
                return False
        elif gc_type == 'ally_alive_other_than_self_exists':
            # 存在自身以外的存活友方时条件满足（如120154「自身以外の味方が生存」）
            from src.entities_v2.enums import Side as _SideGC2
            team = battlefield.friend_team if caster.side == _SideGC2.ALLY else battlefield.enemy_team
            found = any(u.is_alive and u.unit_id != caster.unit_id for u in team)
            if not found:
                _log.info("[SKILL_GC] %s: [%s] ally_alive_other_than_self_exists: no other alive ally, blocked",
                          caster.name, skill_name)
                return False
        elif gc_type == 'self_hp_above':
            # 自身HP% >= pct时条件满足（如120154「自身のHPが40%未満の場合は発動しない」→需HP≥40%）
            # 支持 value 和 pct 两种字段名（与 block condition 一致）
            pct = gc.get('pct', gc.get('value', 0))
            self_hp_pct = (caster.current_hp / caster.max_hp * 100.0) if caster.max_hp > 0 else 0
            if self_hp_pct < pct:
                _log.info("[SKILL_GC] %s: [%s] self_hp_above pct=%.0f: self hp_pct=%.1f below threshold, blocked",
                          caster.name, skill_name, pct, self_hp_pct)
                return False
        elif gc_type == 'self_ap_above_or_equal':
            # 自身AP >= value（500301 ストレラ130184「自身のAPが2未満の場合、このスキルは発動しない」）
            _gc_ap = getattr(caster, 'current_ap', 0)
            _gc_ap_val = gc.get('value', 0)
            if _gc_ap < _gc_ap_val:
                _log.info("[SKILL_GC] %s: [%s] self_ap_above_or_equal ap=%d < %s, blocked",
                          caster.name, skill_name, _gc_ap, _gc_ap_val)
                return False
        elif gc_type == 'self_hp_below':
            # 自身HP% < pct时条件满足（如220378「自身のHPが80%以上の場合は発動しない」→需HP<80%）
            # 支持 value 和 pct 两种字段名（与 block condition 一致）
            pct = gc.get('pct', gc.get('value', 0))
            self_hp_pct = (caster.current_hp / caster.max_hp * 100.0) if caster.max_hp > 0 else 0
            if self_hp_pct >= pct:
                _log.info("[SKILL_GC] %s: [%s] self_hp_below pct=%.0f: self hp_pct=%.1f above threshold, blocked",
                          caster.name, skill_name, pct, self_hp_pct)
                return False
        elif gc_type == 'targets_exist':
            # targets_exist: 技能的damage effect target_type在战场上有候选目标时条件满足
            # （如120088 ジャマしちゃ、めっ……だよ？「対象範囲に敵が存在しない場合、このスキルは発動しない」）
            # 检查第一个damage effect的target_type是否有候选目标
            _sid = skill_id or getattr(self, '_current_skill_id', 0)
            parsed = self.data_loader.get_parsed_skill_data(_sid) if (hasattr(self, 'data_loader') and _sid) else None
            if not parsed:
                # 无法获取parsed数据，默认通过（不阻塞技能）
                _log.info("[SKILL_GC] %s: [%s] targets_exist: no parsed data, allow", caster.name, skill_name)
                return True
            first_damage_target_type = None
            for _block in parsed.get('effect_blocks', []):
                if isinstance(_block, dict):
                    _block_cond = _block.get('condition')
                    # 跳过fallback block（其条件就是无目标时执行）
                    if isinstance(_block_cond, dict) and _block_cond.get('type') == 'fallback_when_no_targets':
                        continue
                    for _eff in _block.get('effects', []):
                        if _eff.get('effect_type') in ATTACK_DAMAGE_EFFECT_TYPES:
                            _tt = _eff.get('target_type')
                            if _tt:
                                first_damage_target_type = _tt
                                break
                if first_damage_target_type:
                    break
            if not first_damage_target_type:
                # 无damage effect，默认通过
                _log.info("[SKILL_GC] %s: [%s] targets_exist: no damage effect, allow", caster.name, skill_name)
                return True
            # 检查target_type是否有候选目标
            _tso = type('obj', (object,), {
                'display_target_type': self._resolve_target_type(first_damage_target_type),
                'display_target_range': self._resolve_target_range(first_damage_target_type),
                'display_target_priority': getattr(self, '_current_skill_priority', 1),
                'target_type_name': first_damage_target_type,
            })()
            _candidates = self.target_service.select_targets(_tso, caster, battlefield)
            if not _candidates:
                _log.info("[SKILL_GC] %s: [%s] targets_exist: target_type=%s has no candidates, blocked",
                          caster.name, skill_name, first_damage_target_type)
                return False
            _log.info("[SKILL_GC] %s: [%s] targets_exist: target_type=%s has %d candidates, allow",
                      caster.name, skill_name, first_damage_target_type, len(_candidates))
        elif gc_type == 'ally_alive_count':
            # 按施法者自身阵营统计存活数（153301 AS1 120188「生存している味方が5人以上の場合、
            # このスキルは発動しない」→ {type, operator: "<=", value: 4}）。
            # 与 trigger_service._check_condition 的同名分支口径一致（按 owner 自身阵营，非固定 friend_team）。
            from src.entities_v2.enums import Side as _SideGC3
            _ally_team_gc = (battlefield.friend_team if caster.side == _SideGC3.ALLY
                             else battlefield.enemy_team)
            _alive_ally_gc = sum(1 for u in _ally_team_gc if u.is_alive)
            _gc_op3 = gc.get('operator', '>=')
            _gc_val3 = gc.get('value', 0)
            if not _eval_block_condition(_alive_ally_gc, _gc_op3, _gc_val3):
                _log.info("[SKILL_GC] %s: [%s] ally_alive_count %d %s %s not met, blocked",
                          caster.name, skill_name, _alive_ally_gc, _gc_op3, _gc_val3)
                return False
            _log.info("[SKILL_GC] %s: [%s] ally_alive_count %d %s %s, allow",
                      caster.name, skill_name, _alive_ally_gc, _gc_op3, _gc_val3)
        elif gc_type == 'enemy_alive_count':
            # 生存している敵がN体未満の場合、このスキルは発動しない
            # （102303 コンクルージョン・ブラスト120169: 敵存活>=3才可发动）
            from ...entities_v2.enums import Side as _SideGC
            _enemy_units = (battlefield.enemy_team if caster.side == _SideGC.ALLY
                            else battlefield.friend_team)
            _alive_count = sum(1 for u in _enemy_units if u.is_alive)
            _gc_op = gc.get('operator', '>=')
            _gc_val = gc.get('value', 0)
            if not _eval_block_condition(_alive_count, _gc_op, _gc_val):
                _log.info("[SKILL_GC] %s: [%s] enemy_alive_count %d %s %s not met, blocked",
                          caster.name, skill_name, _alive_count, _gc_op, _gc_val)
                return False
            _log.info("[SKILL_GC] %s: [%s] enemy_alive_count %d %s %s, allow",
                      caster.name, skill_name, _alive_count, _gc_op, _gc_val)
        return True

    def _check_skill_global_condition(self, resolved, caster: UnitState,
                                       battlefield: BattlefieldState) -> bool:
        """检查技能的global_condition是否满足。

        返回True表示条件满足（或无global_condition），技能可发动；
        返回False表示条件不满足，技能应被跳过。
        用于select_skill阶段提前过滤不满足global_condition的AS技能，
        避免选中后因global_condition失败而浪费行动（如120152逆転の方策持有深慮时）。
        与execute_skill中的global_condition检查逻辑保持一致。
        """
        gc = getattr(resolved, 'global_condition', None)
        return self._evaluate_global_condition(gc, caster, battlefield, resolved.name,
                                               skill_id=getattr(resolved, 'skill_id', 0))

    def select_skill(self, unit: UnitState) -> Optional[int]:
        """
        技能选择AI:
        1. EP满 (current_ep == max_ep) → 选择EX技能
        2. 否则 → 第一个可用的AS技能 (AP足够 + 未冷却 + 活跃敌方)
        混乱时：EX/PS被过滤，仅含伤害效果的AS可用；无则待机。
        """

        def _is_usable(skill_id: int) -> bool:
            cd = unit.skill_cooldowns.get(skill_id, 0)
            if cd > 0:
                return False
            return self.check_skill_cost(unit, skill_id)

        # 混乱/幻惑状态检查
        is_confused = getattr(unit, 'is_confused', False)
        is_genwaku = getattr(unit, 'is_genwaku', False)
        is_restricted = is_confused or is_genwaku

        enemies = [u for u in self._battlefield.enemy_team if u.is_alive]
        if not enemies:
            _log.info("[SKILL_SEL] %s: no alive enemies -> standby", unit.name)
            return None

        # EX技能：混乱/幻惑时跳过
        if not is_restricted:
            for sid in unit.skills:
                resolved = self._resolver.resolve(sid, unit.skill_levels.get(sid, 1))
                if not resolved:
                    continue

                if resolved.skill_type == 3:
                    if unit.current_ep >= unit.max_extra_point and _is_usable(sid):
                        _log.info("[SKILL_SEL] %s: EP full -> EX skill [%s] (id=%d)",
                                  unit.name, resolved.name, sid)
                        return sid

        # AS技能：混乱时仅选含伤害效果的AS
        for sid in unit.skills:
            resolved = self._resolver.resolve(sid, unit.skill_levels.get(sid, 1))
            if not resolved:
                continue
            if resolved.skill_type == 1 and _is_usable(sid):
                if is_restricted and not self._skill_has_damage_effect(sid, unit.skill_levels.get(sid, 1)):
                    _log.info("[SKILL_SEL] %s: RESTRICTED -> skip AS [%s] (id=%d, no damage effect)",
                              unit.name, resolved.name, sid)
                    continue
                if not self._check_skill_global_condition(resolved, unit, self._battlefield):
                    _log.info("[SKILL_SEL] %s: skip AS [%s] (id=%d, global_condition not met), trying next",
                              unit.name, resolved.name, sid)
                    continue
                _log.info("[SKILL_SEL] %s: AS skill [%s] (id=%d) pwr=%.1f cost=%d%s",
                          unit.name, resolved.name, sid, resolved.power, resolved.resource_cost,
                          " (RESTRICTED)" if is_restricted else "")
                return sid

        _log.info("[SKILL_SEL] %s: no usable skill -> standby%s",
                  unit.name, " (RESTRICTED)" if is_restricted else "")
        return None

    def _skill_has_damage_effect(self, skill_id: int, level: int = 1) -> bool:
        """检查技能是否包含即时攻击伤害效果（damage/hp_ratio_damage/damage_special）"""
        parsed = self.data_loader.get_parsed_skill_data(skill_id) if hasattr(self, 'data_loader') else None
        if not parsed:
            return False
        effect_blocks = parsed.get('effect_blocks', [])
        for block in effect_blocks:
            # 检查block条件
            block_cond = block.get('condition') if isinstance(block, dict) else None
            if block_cond and isinstance(block_cond, dict):
                level_min = block_cond.get('active_level_min')
                if level_min is not None and level < level_min:
                    continue
            effects = block.get('effects', []) if isinstance(block, dict) else []
            for eff in effects:
                if is_attack_damage_effect(eff.get('effect_type', '')):
                    return True
        return False

    def _compute_stat_display(self, unit: UnitState, mapped_effect_type: str) -> tuple:
        """计算单位当前属性值，返回 (label, value_str) 元组，如 ('ATK', '64655')。

        用于在 add_aura 前后追踪真实属性，构造 'ATK:前值→后值' 格式的叙事日志。
        关键约束：直接调用 _calculate_final_stat 获取即时属性，而非用效果量做加减法。
        返回 ("", "") 表示该效果类型无属性显示。
        """
        if not self.damage_service:
            return ("", "")
        if mapped_effect_type == SkillEffectType.STATUS_ATTACK.value:
            return ("ATK", str(self.damage_service._calculate_final_stat(unit, 'attack')))
        elif mapped_effect_type == SkillEffectType.STATUS_DEFENSE.value:
            return ("DEF", str(self.damage_service._calculate_final_stat(unit, 'defense')))
        elif mapped_effect_type == SkillEffectType.STATUS_SPEED.value:
            return ("SPD", str(self.damage_service._calculate_final_stat(unit, 'speed')))
        elif mapped_effect_type == SkillEffectType.STATUS_MAX_HP.value:
            return ("最大HP", str(self.damage_service._calculate_final_stat(unit, 'max_hp')))
        elif mapped_effect_type == SkillEffectType.DEALT_DAMAGE.value:
            total = 0.0
            for b in unit.buffs:
                if b.effect_type == SkillEffectType.DEALT_DAMAGE.value:
                    total += self.damage_service._normalize_buff_value(b)
            for b in unit.debuffs:
                if b.effect_type == SkillEffectType.DEALT_DAMAGE.value:
                    total -= self.damage_service._normalize_buff_value(b)
            pct = int(total * 100)
            sign = "+" if pct >= 0 else ""
            return ("与ダメージ", f"{sign}{pct}%")
        elif mapped_effect_type == SkillEffectType.RECEIVED_DAMAGE.value:
            total = 0.0
            for b in unit.buffs:
                if b.effect_type == SkillEffectType.RECEIVED_DAMAGE.value:
                    total -= self.damage_service._normalize_buff_value(b)
            for b in unit.debuffs:
                if b.effect_type == SkillEffectType.RECEIVED_DAMAGE.value:
                    total += self.damage_service._normalize_buff_value(b)
            pct = int(total * 100)
            sign = "+" if pct >= 0 else ""
            return ("被ダメージ", f"{sign}{pct}%")
        elif mapped_effect_type == SkillEffectType.STATUS_CRITICAL_CHANCE.value:
            total = self.damage_service._calculate_crit_rate(unit)
            return ("暴击率", f"{total * 100:.1f}%")
        elif mapped_effect_type in (SkillEffectType.ADVANTAGE_DAMAGE_UP.value,
                                    SkillEffectType.ADVANTAGE_DAMAGE_DOWN.value):
            # 有利属性ダメージ（克制倍率加点）：buff 加算 / debuff 减算
            total = 0.0
            for b in unit.buffs:
                if b.effect_type in (SkillEffectType.ADVANTAGE_DAMAGE_UP.value,
                                     SkillEffectType.ADVANTAGE_DAMAGE_DOWN.value):
                    total += self.damage_service._normalize_buff_value(b)
            for b in unit.debuffs:
                if b.effect_type in (SkillEffectType.ADVANTAGE_DAMAGE_UP.value,
                                     SkillEffectType.ADVANTAGE_DAMAGE_DOWN.value):
                    total -= self.damage_service._normalize_buff_value(b)
            pct = int(total * 100)
            sign = "+" if pct >= 0 else ""
            return ("有利属性ダメージ", f"{sign}{pct}%")
        elif mapped_effect_type == SkillEffectType.CRITICAL_BONUS_MODIFICATION.value:
            total = 1.5 + self.damage_service._get_crit_damage_bonus(unit)
            return ("暴击伤害", f"{total * 100:.2f}%")
        return ("", "")

    def execute_skill(self, caster: UnitState, skill_id: int,
                      battlefield: BattlefieldState, skip_cost: bool = False,
                      defer_crit_triggers: bool = False) -> Dict[str, Any]:
        """技能执行入口：维护嵌套深度后转发给 _execute_skill_impl。

        嵌套深度用于技能结束清理的归属判定：PS在执行中被触发（如 before_any_attacked
        的格挡）属于嵌套执行，其技能结束只能清掉它自己赋予的 skill 级效果，
        不能消费外层仍在执行中的技能刚施加的 buff（实例：130184 ストレラ 的加攻35%
        被内层 230500 结束时清掉 → 本次伤害用了加攻前的 ATK）。
        """
        self._skill_exec_depth = getattr(self, '_skill_exec_depth', 0) + 1
        # 嵌套执行时保存/恢复「dealt_mult 已参与本次攻击」标记：内层PS会重置该标记，
        # 若不在返回时还原，外层技能末尾的 attack_limited 清理会误判为「未应用」
        # 而漏消耗 dmg_dealt_down（与 _caster_buffs_active_during_damage 同口径）。
        _saved_dealt_applied = getattr(self, '_dealt_mult_applied_this_skill', False)
        # 一次性伤害无效化按「技能攻击」计次：一个技能可以有多个 damage block，
        # 每个 block 都调用 _apply_damage，但同一层保护只应在整个技能结束时扣 1 次。
        _saved_invuln_consumed = getattr(self, '_invuln_consumed_this_skill', None)
        self._invuln_consumed_this_skill = set()
        # 「対象がバフ状態にあった場合」（120039等）は攻撃開始時点の状態で判定する。
        # 伤害/回避消费会移除目标身上的Evade等buff，不能用结算后的buffs列表反推。
        _saved_buffs_at_start = getattr(self, '_buffs_at_skill_start', None)
        self._buffs_at_skill_start = {
            u.unit_id: {b.buff_id for b in getattr(u, 'buffs', [])}
            for u in (battlefield.get_all_units() if battlefield else [])
        }
        try:
            return self._execute_skill_impl(caster, skill_id, battlefield,
                                            skip_cost=skip_cost,
                                            defer_crit_triggers=defer_crit_triggers)
        finally:
            # hit_limited 已在首个命中时扣减；若该层已耗尽，等本技能全部 block
            # 结算完再移除，使同一技能后续 block 仍被本次攻击的保护覆盖。
            for _iu in (battlefield.get_all_units() if battlefield else []):
                for _ib in list(getattr(_iu, 'buffs', [])):
                    if (_ib.effect_type == SkillEffectType.DMG_INVULNERABLE.value
                            and _ib.buff_id in self._invuln_consumed_this_skill
                            and _ib.hit_limited <= 0):
                        _linked = [b for b in _iu.buffs
                                   if b.effect_type == SkillEffectType.HEAL_OVER_TIME.value
                                   and b.source_skill_id == _ib.source_skill_id
                                   and b.source_unit_id == _ib.source_unit_id]
                        for _lb in _linked:
                            _iu.buffs = [b for b in _iu.buffs if b.buff_id != _lb.buff_id]
                        _iu.buffs = [b for b in _iu.buffs if b.buff_id != _ib.buff_id]
                        _log.info("[DMG_INVULNERABLE] %s: buff EXPIRED after skill (hit_limited=0)", _iu.name)
            self._skill_exec_depth -= 1
            self._dealt_mult_applied_this_skill = _saved_dealt_applied
            if _saved_invuln_consumed is None:
                self.__dict__.pop('_invuln_consumed_this_skill', None)
            else:
                self._invuln_consumed_this_skill = _saved_invuln_consumed
            if _saved_buffs_at_start is None:
                self.__dict__.pop('_buffs_at_skill_start', None)
            else:
                self._buffs_at_skill_start = _saved_buffs_at_start

    def _execute_skill_impl(self, caster: UnitState, skill_id: int,
                      battlefield: BattlefieldState, skip_cost: bool = False,
                      defer_crit_triggers: bool = False) -> Dict[str, Any]:
        result = {
            "success": False,
            "skill_id": skill_id,
            "caster_id": caster.unit_id,
            "total_damage": 0,
            "effects_applied": [],
        }

        self.set_battlefield(battlefield)

        self._on_crit_blocks = []
        self._on_crit_applied = False
        self._on_crit_block_executed = {}  # 记录once_per_skill=true的block是否已执行
        self._on_crit_target = None  # 当前暴击目标，供crit_target target_type使用
        self._on_crit_immediate_blocks = []  # 即时on_crit blocks（aura效果），在hit循环中通过callback施加
        self._on_crit_immediate_applied = set()  # 已施加即时on_crit效果的目标unit_id集合
        self._on_crit_effects = []  # 收集on_crit块的效果结果
        self._deferred_on_crit_targets = []  # 延迟执行的on_crit目标列表
        self._current_skill_id = skill_id
        self._current_layer_group = ""  # 层数盾: 本次技能施放产生的盾层组id（空=未开启新层）
        self._pending_crit_triggers = []
        self._before_attack_triggers_fired = False  # 每个技能重置：只在第一个伤害效果前触发before_attack
        self._skill_evaded_targets = set()  # 技能级别：所有block中完全闪避的目标集合
        self._debuff_immune_blocked_targets = set()  # 技能级别：被debuff_immune免疫的目标集合
        self._skill_all_attacked_targets = []  # 技能级别：所有block中已攻击的目标累积（用于跨block的attacked_targets）
        self._most_recent_damage = 0  # 技能级别：累计该技能所有damage block的伤害，供lifesteal等使用
        self._original_primary_target = None  # 技能级别：第一个damage效果的原始主目标（cover替换前），供after_as_attacked等触发器使用
        self._last_primary_target = None  # 技能级别：前序block的主攻击目标（跨block引用），防止上一个技能的残留值影响当前技能
        self._last_heal_targets = []  # 技能级别：前序heal block的治疗目标（跨block引用，供healed_target identifier使用）
        self._hp_consumed = 0  # 技能级别：consume_hp消费的HP量，供heal_base=consume_hp和累計傷害チェック使用
        self._per_hit_hp_losses = {}  # 技能级别：各目标的per-hit HP损失列表，供累计伤害per-hit检查使用
        self._per_target_enchant_cache = None  # 技能级别：per-target附魔伤害缓存，由_prepare_enchant_buffs_for_damage_effect初始化
        self._current_main_damage_power = None  # 技能级别：当前主damage effect的power值，供splash_to_adjacent enchant引用「同威力」
        # after_ps_receivedトリガー用: PS技能の非damage効果対象を記録
        # PS技能の場合のみ意味を持つ、AS/EXでは使用されない
        self._ps_received_targets = []
        # 現在の技能がPSかを判定(skill_type=2)
        self._current_skill_is_ps = False
        try:
            _skill_meta = self.data_loader.get_skill_by_id(skill_id) if self.data_loader else None
            if _skill_meta and _skill_meta.skill_type == SkillType.PS.value:
                self._current_skill_is_ps = True
        except Exception:
            pass

        # 快照技能执行前的mark状态（用于has_mark_at_start条件和target_has_mark条件）
        self._marks_at_start = {}
        caster_buffs = getattr(caster, 'buffs', []) or []
        caster_debuffs = getattr(caster, 'debuffs', []) or []
        for b in caster_buffs + caster_debuffs:
            if getattr(b, 'effect_type', None) == SkillEffectType.MARK.value:
                mark_name = getattr(b, 'name', '')
                if mark_name:
                    self._marks_at_start[mark_name] = self._marks_at_start.get(mark_name, 0) + 1

        # 快照所有单位的mark状态（用于target_has_mark条件，检查攻击前目标是否持有mark）
        self._marks_at_start_by_unit = {}
        for u in battlefield.get_all_units():
            unit_marks = set()
            for b in (getattr(u, 'buffs', []) or []) + (getattr(u, 'debuffs', []) or []):
                if getattr(b, 'effect_type', None) == SkillEffectType.MARK.value:
                    mname = getattr(b, 'name', '')
                    if mname:
                        unit_marks.add(mname)
            if unit_marks:
                self._marks_at_start_by_unit[u.unit_id] = unit_marks

        resolved = self._resolver.resolve(skill_id, caster.skill_levels.get(skill_id, 1))
        if not resolved:
            _log.info("[SKILL_EXEC] %s: skill_id=%d NOT FOUND in resolver", caster.name, skill_id)
            result["error"] = "Skill data not found"
            return result

        self._current_skill_priority = resolved.display_target_priority

        # execute_condition: 技能执行前置条件检查（如AS1 120121 HP>=60%才能发动）
        # 条件不满足时直接返回fail，不消耗资源不执行任何效果
        try:
            _parsed = self.data_loader.get_parsed_skill_data(skill_id) if self.data_loader else None
            if _parsed:
                _exec_cond = _parsed.get('execute_condition')
                if _exec_cond:
                    if not self._check_execute_condition(caster, _exec_cond, battlefield):
                        _log.info("[SKILL_EXEC] %s: [%s] execute_condition FAILED -> SKIP",
                                  caster.name, resolved.name)
                        result["error"] = "execute_condition not met"
                        return result
        except Exception as _e:
            _log.warning("[SKILL_EXEC] execute_condition check error: %s", _e)

        meta = self.data_loader.get_skill_by_id(skill_id)
        if not meta:
            _log.info("[SKILL_EXEC] %s: skill_id=%d metadata NOT FOUND", caster.name, skill_id)
            result["error"] = "Skill metadata not found"
            return result

        cd = caster.skill_cooldowns.get(skill_id, 0)
        if cd > 0:
            _log.info("[SKILL_EXEC] %s: [%s] id=%d on cooldown (%d) -> SKIP",
                      caster.name, resolved.name, skill_id, cd)
            result["error"] = "Skill on cooldown"
            return result

        _log.info("[SKILL_EXEC] %s executes [%s] (id=%d) type=%d cost=%d skip_cost=%s AP=%d EP=%d/%d",
                  caster.name, resolved.name, skill_id, resolved.skill_type,
                  resolved.resource_cost, skip_cost, caster.current_ap, caster.current_ep, caster.max_extra_point)

        if not skip_cost and not self._deduct_cost(caster, meta):
            _log.info("[SKILL_EXEC] %s: resource deduction FAILED for skill [%s]", caster.name, resolved.name)
            result["error"] = "Insufficient resources"
            return result

        # 评估global_condition（如round_number/self_lacks_mark/condition_list等）
        gc = getattr(resolved, 'global_condition', None)
        if gc and isinstance(gc, dict):
            if not self._evaluate_global_condition(gc, caster, battlefield, resolved.name,
                                                   skill_id=skill_id):
                _log.info("[SKILL_EXEC] %s: [%s] global_condition not met, skipping",
                          caster.name, resolved.name)
                result["error"] = "global_condition not met"
                return result

        deferred_effects = []
        kills_occurred = False
        self._debuffs_applied_this_skill = set()
        self._caster_buffs_active_during_damage = set()
        # 本技能内 dealt_mult 是否真的参与过某次攻击的伤害结算。
        # 用于 dmg_dealt_down 的 attack_limited 消耗判定：主伤害与子单位/附魔/追加伤害
        # 同属「一次攻击」，只要攻击周期内任一乘区路径实际乘过 dealt_mult，就算 buff
        # 已完整应用于本次攻击；若整个技能只走 hp_ratio_damage 主伤害（该路径不乘
        # dealt_mult），则不得消耗 —— 否则会「减伤未生效却被消耗」而白掉一层。
        self._dealt_mult_applied_this_skill = False

        # 预扫描所有damage block的索敌目标，确定cover候选
        # 仅当技能有damage效果时才重新扫描，否则保留外层技能的预扫描结果（PS技能无damage效果）
        # 攻击伤害包含 damage/hp_ratio_damage/damage_special 三类：三者都是本技能对敌方的
        # 一次攻击，必须走同一条预扫描（否则 120155 苦手なのはそこだね！这类
        # hp_ratio_damage 攻击会被当成纯效果技能，导致 cover候选为空、
        # before_any_attacked/before_as_attacked 反应PS 不触发）
        _has_damage_effects = any(
            getattr(e, 'effect_type', None) in ATTACK_DAMAGE_EFFECT_TYPES
            for _pre_block in resolved.effect_blocks
            for e in _pre_block.effects
        )
        self._pre_scanned_non_damage_enemy_targets = []  # 非伤害敌方效果目标（如spd_down的enemy_all）
        self._pre_scanned_cover_candidates = []  # 按block顺序排列的被攻击友方候选（纯效果技能为空）
        self._prescan_primary_target = None  # 首个damage block主目标快照（供_is_block_definitely_skipped判定prev_target_element_advantage）
        if _has_damage_effects:
            _seen_ids = set()
            _prescan_primary_target = None  # 用于adjacent_enemies等依赖主目标的目标类型
            # 获取技能元数据中的目标范围（优先使用，而非从effect target_type推导）
            # 修复「見切り構え・素」bug：技能配置了effect.target_type=enemy_single但display_target_range=3（三体）
            # 预扫描必须使用display_target_range，否则trigger检查目标与实际damage目标不一致
            _skill_display_range = getattr(resolved, 'display_target_range', None)
            for _pre_block in resolved.effect_blocks:
                # 条件确定性失败的block不会执行，其索敌目标不计入预扫描
                # （避免以"不会发生的攻击"驱动before_as_attacked等触发，如220470盾分支）
                if self._is_block_definitely_skipped(caster, getattr(_pre_block, 'condition', None), skill_id):
                    _log.info("[COVER_PRESCAN] %s: block %s skipped (condition definitely unmet), targets excluded",
                              caster.name, getattr(_pre_block, 'block_id', '?'))
                    continue
                for _pre_effect in _pre_block.effects:
                    if getattr(_pre_effect, 'effect_type', None) in ATTACK_DAMAGE_EFFECT_TYPES:
                        _pre_flags = getattr(_pre_effect, 'flags', {}) or {}
                        if getattr(_pre_effect, 'target_type', None) and _pre_effect.target_type not in ('debuff_applied_target',):
                            _pre_target_type = _pre_effect.target_type
                            _pre_target_identifier = getattr(_pre_effect, 'target_identifier', None)
                            if _pre_target_identifier == "trigger_attacker":
                                # 反撃系PS: target_identifier=trigger_attacker 时，实际damage目标为_trigger_attacker
                                # prescan必须使用相同目标，否则trigger链检查的目标(NEAREST)与实际damage目标(trigger_attacker)不一致
                                # 导致before_any_attacked等触发器的target_is_self条件误判（如ブレイジングハート未触发bug）
                                _ta = getattr(self, '_trigger_attacker', None)
                                if _ta and _ta.is_alive:
                                    _pre_targets = [_ta]
                                    _log.info("[COVER_PRESCAN] %s: target_identifier=trigger_attacker -> %s",
                                              caster.name, _ta.name)
                                else:
                                    _pre_targets = []
                            # adjacent_enemies需要基于主目标选择
                            elif _pre_target_type == "adjacent_enemies":
                                if _prescan_primary_target:
                                    _pre_targets = self.target_service.get_adjacent_to_unit(
                                        _prescan_primary_target, battlefield, caster
                                    )
                                else:
                                    _pre_range = _skill_display_range if _skill_display_range is not None else self._resolve_target_range(_pre_target_type)
                                    _pre_tso = type('obj', (object,), {
                                        'display_target_type': self._resolve_target_type(_pre_target_type),
                                        'display_target_range': _pre_range,
                                        'display_target_priority': self._current_skill_priority,
                                    })()
                                    _pre_targets = self.target_service.select_targets(_pre_tso, caster, battlefield)
                            else:
                                # 特殊索敌类型（highest_atk/highest_spd/furthest/highest_hp_ratio_back等）
                                # 实际damage执行(L1149)使用ALL_PAWNS获取所有候选再后过滤，
                                # prescan必须保持一致，否则trigger检查目标与实际damage目标不同
                                # （如ブレイジングハート误触发bug：prescan用ONE_PAWN选NEAREST=PS持有者，
                                #   实际damage用ALL_PAWNS+后过滤选了后排其他单位）
                                _SPECIAL_POSTFILTER_TYPES = {
                                    "enemy_single_highest_atk", "enemy_single_highest_spd",
                                    "enemy_single_lowest_spd", "enemy_single_furthest",
                                    "enemy_single_highest_ep",
                                    "enemy_single_highest_hp_ratio",
                                    "enemy_single_highest_hp_ratio_en_priority",
                                    "enemy_single_highest_current_hp",
                                    "enemy_single_highest_max_hp",
                                    "enemy_single_highest_hp_ratio_back_priority",
                                    "enemy_single_lowest_hp_ratio",
                                    "enemy_single_lowest_max_hp",
                                    "enemy_single_lowest_def",
                                    "enemy_single_highest_mark_count",
                                    "enemy_single_lowest_mark_count",
                                    # 「最も会心率の高い敵単体」（152301 EX 110087）
                                    "enemy_single_highest_crit_rate",
                                    "enemy_column_furthest", "enemy_column_mark_priority", "enemy_column_highest_atk",
                                    "enemy_column_highest_hp_ratio",
                                    "enemy_column_highest_damage_dealt",
            "enemy_column_lowest_mark_count",
                                    "enemy_column_lowest_mark_count",
                                    "enemy_row_of_lowest_mark_count",
                                }
                                if _pre_target_type in _SPECIAL_POSTFILTER_TYPES:
                                    _pre_range = self._resolve_target_range("enemies")  # ALL_PAWNS
                                elif _pre_target_type in ("enemy_column", "ally_column"):
                                    # enemy_column/ally_column必须使用COLUMN范围，而非display_target_range
                                    # display_target_range可能与实际索敌类型不符（如210099衣擦れの調べ
                                    # display_target_range=LINE但effect target_type=enemy_column），
                                    # 导致prescan目标与实际damage目标不一致，触发器条件误判
                                    # （如代助一避误触发bug：prescan选了LINE目标含PS持有者正前方单位，
                                    #   实际damage选COLUMN目标不含该单位）
                                    _pre_range = self._resolve_target_range(_pre_target_type)  # COLUMN
                                else:
                                    # 优先使用技能元数据中的display_target_range，而非从effect target_type推导
                                    # 修复「見切り構め・素」bug：effect.target_type=enemy_single但实际是三体技能
                                    _pre_range = _skill_display_range if _skill_display_range is not None else self._resolve_target_range(_pre_target_type)
                                _pre_tso = type('obj', (object,), {
                                    'display_target_type': self._resolve_target_type(_pre_target_type),
                                    'display_target_range': _pre_range,
                                    'display_target_priority': self._current_skill_priority,
                                    'target_type_name': _pre_target_type,
                                    'mark_priority': _pre_flags.get('mark_priority'),
                                })()
                                _pre_targets = self.target_service.select_targets(_pre_tso, caster, battlefield)
                                # 对特殊索敌类型应用后过滤，与实际damage执行保持一致
                                # 否则trigger检查会使用与实际damage不同的目标（如ブレイジングハート误触发bug）
                                # prescan不消費ステルス（仅模拟重定向），实际消費在damage执行时
                                _pre_targets = self._postfilter_damage_targets(
                                    _pre_target_type, _pre_targets, caster, _pre_flags,
                                    consume_stealth=False
                                )
                                _pre_target_count = _pre_flags.get('target_count', 1)
                                if (_pre_target_count > 1
                                        and _pre_target_type not in _SPECIAL_POSTFILTER_TYPES
                                        and _pre_target_type not in ("enemy_column", "ally_column")):
                                    # target_count>1的普通索敌块：实际damage执行使用
                                    # 「主目标(range=1)+按距离最近补足」（见multi-target select），
                                    # 而非按display_range整批选。prescan必须使用同一规则，否则触发
                                    # 检查目标与实际damage目标不同（如代助一避误触发：
                                    #   prescan按display_range选了含PS持有者正前方单位的目标组，
                                    #   实际damage选主目标+最近的其他单位，不含该单位）
                                    _primary_tso = type('obj', (object,), {
                                        'display_target_type': self._resolve_target_type(_pre_target_type),
                                        'display_target_range': 1,
                                        'display_target_priority': self._current_skill_priority,
                                    })()
                                    _primary_targets = self.target_service.select_targets(
                                        _primary_tso, caster, battlefield)
                                    _primary = _primary_targets[0] if _primary_targets else None
                                    if _primary:
                                        _enemy_side = (battlefield.enemy_team
                                                       if caster.side == battlefield.friend_team[0].side
                                                       else battlefield.friend_team)
                                        _others = [u for u in _enemy_side
                                                   if u.is_alive and u.unit_id != _primary.unit_id]
                                        _others.sort(key=lambda u: self._get_distance_key(_primary, u))
                                        _pre_targets = [_primary] + _others[:_pre_target_count - 1]
                                    else:
                                        _pre_targets = _pre_targets[:_pre_target_count]
                                elif _pre_target_count > 1 and len(_pre_targets) > _pre_target_count:
                                    _pre_targets = _pre_targets[:_pre_target_count]
                            for _pt in _pre_targets:
                                if _pt.unit_id not in _seen_ids and _pt.is_alive:
                                    _seen_ids.add(_pt.unit_id)
                                    # 只添加与caster不同阵营的单位（即被攻击的友方）
                                    if _pt.side != caster.side:
                                        self._pre_scanned_cover_candidates.append(_pt)
                                    # 记录第一个主目标（供adjacent_enemies等依赖主目标的目标类型使用）
                                    # 必须包含所有enemy_single*类型（如enemy_single_furthest），
                                    # 否则adjacent_enemies预扫描无法获取主目标，导致before_any_attacked
                                    # 触发器的target_is_self条件误判（如ブレイジングハート未触发bug）
                                    _is_primary_target_type = (
                                        _pre_target_type in ("enemy_single", "enemies")
                                        or _pre_target_type.startswith("enemy_single_")
                                        or _pre_target_type in ("enemy_column_furthest", "enemy_column_mark_priority", "enemy_column_highest_atk", "enemy_column_highest_hp_ratio", "enemy_column_highest_damage_dealt", "enemy_column_lowest_mark_count")
                                    )
                                    if _prescan_primary_target is None and _is_primary_target_type:
                                        _prescan_primary_target = _pt
                                        # 同步到self，供_is_block_definitely_skipped在
                                        # 后续block的跳过判定中读取（prev_target_element_advantage）
                                        self._prescan_primary_target = _pt
            if self._pre_scanned_cover_candidates:
                _log.info("[COVER_PRESCAN] %s: pre-scanned cover candidates: %s",
                          caster.name, [t.name for t in self._pre_scanned_cover_candidates])

            # 预扫描非伤害敌方效果目标（如spd_down的enemy_all目标）
            # 伤害+效果技能中，非伤害效果的目标也视为"被攻击"，guard/evasion PS应触发。
            # 这些目标在L2443处合并到all_block_targets，使所有触发器条件
            # (target_is_self/target_is_front_ally等)能检查到全部敌方效果目标。
            # 纯效果技能（无damage）不执行此预扫描（外层if _has_damage_effects守卫）。
            # 例如 シャル・ウィ・ダンス？(210100): damage→enemy_single_lowest_hp_ratio(1体),
            #   spd_down→enemy_all(5体)。ノーブル・グレイス是spd_down目标但非damage目标，
            #   合并后all_block_targets含全部5体，アイギスランパード/代助一避均可触发。
            _damage_effect_pairs = set()
            _damage_target_types = set()
            for _b in resolved.effect_blocks:
                for _e in _b.effects:
                    if getattr(_e, 'effect_type', None) in ATTACK_DAMAGE_EFFECT_TYPES:
                        _tt_ = getattr(_e, 'target_type', None)
                        _damage_target_types.add(_tt_)
                        _damage_effect_pairs.add((getattr(_e, 'effect_type', None), _tt_))
            _seen_nd_ids = set(_pt.unit_id for _pt in self._pre_scanned_cover_candidates)
            for _nd_block in resolved.effect_blocks:
                # 条件确定性失败的block不会执行，其非伤害效果目标不计入预扫描
                # （与cover候选预扫描/纯效果AS路径一致；否则被跳过block的enemy_all目标
                #   会合并进all_block_targets，令target_is_self防御PS在未被攻击时误触发，
                #   如230493 ファストジャッジ Block2属性有利不成立时誤触発鉄壁の母娘）
                if self._is_block_definitely_skipped(caster, getattr(_nd_block, 'condition', None), skill_id):
                    _log.info("[NON_DMG_ENEMY_TARGETS] %s: block %s skipped (condition definitely unmet), targets excluded",
                              caster.name, getattr(_nd_block, 'block_id', '?'))
                    continue
                for _nd_effect in _nd_block.effects:
                    _nd_et = getattr(_nd_effect, 'effect_type', None)
                    _nd_tt = getattr(_nd_effect, 'target_type', None)
                    _nd_tid = getattr(_nd_effect, 'target_identifier', None)
                    if _nd_et not in ATTACK_DAMAGE_EFFECT_TYPES and _nd_tt and _nd_tt.startswith('enemy'):
                        if _nd_tid == "trigger_attacker":
                            # 反击系PS的非伤害效果（如 230514 的 dmg_dealt_down）：
                            # 实际施加对象是 _trigger_attacker，预扫描**必须**用同一目标，
                            # 不能按普通 enemy_single 索敌。否则会把「最近的敌方」当成
                            # 本次攻击的效果目标并入 all_block_targets，令其
                            # target_is_self 型「被攻撃直前」PS 幻影触发。
                            # 实测（2026-11-04，日志 step_crit_console_tactical_2026
                            # 1104_125757）：372405 PS1 反击只打了「唯一無二の幼なじみ」，
                            # 但「期待応える輝きの穹」的 PS 130120「運ではなく実力で」
                            # 却被触发（白拿 guard、白扣 1PP、白进冷却）。
                            _nd_ta = getattr(self, '_trigger_attacker', None)
                            if _nd_ta and _nd_ta.is_alive:
                                _nd_targets = [_nd_ta]
                                _log.info("[NON_DMG_ENEMY_TARGETS] %s: "
                                          "target_identifier=trigger_attacker -> %s",
                                          caster.name, _nd_ta.name)
                            else:
                                # 无攻击者上下文（直接 execute_skill 测试等）：不计入，
                                # 避免又退化成最近目标造成幻影触发
                                _nd_targets = []
                        else:
                            # 特殊索敌类型（highest_atk / lowest_hp_ratio / column_* / row_* …）
                            # **必须先取全部候选再后过滤**，不能先按显示范围（ONE_PAWN/LINE/COLUMN）
                            # 缩窄：否则 select_targets 会先按「最近」选出 1 人/一排，后过滤已无从选择。
                            # 这与实际 damage 执行路径一致（那边同样先 ALL_PAWNS 再
                            # _postfilter_damage_targets）。
                            #
                            # 实测 220512（モーレツドリブル）：
                            #   - remove_shield 的 enemy_single_highest_atk 缩到最近的 mood(ATK5000)，
                            #     真实最高ATK是暴風小隊長(8000)；
                            #   - spd_down / dmg_dealt_down 的 enemy_column_highest_atk 落到最近一排。
                            # 这些假目标并入 all_block_targets 后，令 130013 代助一避 的
                            # target_is_front_ally 误判成立（未挨打的正前方友方白拿 Evade）。
                            #
                            # consume_stealth=False 保证预扫描只模拟重定向、不实际消费ステルス；
                            # 另外「跟随攻击目标」的附加效果（add_status 等）不在此重复索敌，
                            # 见下方 _ND_FOLLOWS_ATTACK。
                            _ND_COLUMN_ROW_TYPES = {
                                "enemy_column_furthest", "enemy_column_mark_priority",
                                "enemy_column_highest_atk", "enemy_column_highest_hp_ratio",
                                "enemy_column_highest_damage_dealt",
                                "enemy_column_lowest_mark_count",
                                "enemy_row_highest_atk", "enemy_row_highest_def", "enemy_row_others",
                                "enemy_row_of_lowest_mark_count",
                                "enemy_row_lowest_mark_count",
                            }
                            _ND_SPECIAL_TYPES = _ND_COLUMN_ROW_TYPES | {
                                "enemy_single_highest_atk", "enemy_single_highest_spd",
                                "enemy_single_lowest_spd", "enemy_single_furthest",
                                "enemy_single_highest_hp_ratio", "enemy_single_lowest_hp_ratio",
                                "enemy_single_highest_current_hp", "enemy_single_highest_max_hp",
                                "enemy_single_lowest_max_hp", "enemy_single_lowest_def",
                                "enemy_single_lowest_hp", "enemy_single_highest_hp",
                                "enemy_single_highest_mark_count",
                                "enemy_single_lowest_mark_count",
                                "enemy_single_highest_crit_rate",
                                "enemy_single_highest_hp_ratio_en_priority",
                            }
                            # 「跟随攻击目标」的附加效果不参与独立索敌：
                            # add_status / add_status_to_attack 等的 target_type 指的是
                            # **被施加状态的人**（就是本技能 damage 已选中的目标），
                            # 自己再算一次会把 stealth 消费两遍
                            # （120025: damage 与 add_status 都是 enemy_single_furthest，
                            #  重复消费使 duration 3 减不到 2）。
                            #
                            # 注意不能只按 target_type 字符串去重：220512 的
                            # remove_shield 与 damage 同为 enemy_single_highest_atk，
                            # 但 remove_shield 必须按「真实最高ATK + stealth 重定向」
                            # 自己算一次，否则退化成「最近」而选错人。
                            _ND_FOLLOWS_ATTACK = {
                                "add_status", "add_status_to_attack", "carried_debuff",
                                "enchant_damage", "add_damage", "add_damage_to_attack",
                            }
                            _is_col_row_nd = _nd_tt in _ND_COLUMN_ROW_TYPES
                            _is_special_nd = ((_nd_tt in _ND_SPECIAL_TYPES or _is_col_row_nd)
                                              and _nd_et not in _ND_FOLLOWS_ATTACK)
                            _nd_range = (self._resolve_target_range("enemies")
                                         if _is_special_nd
                                         else self._resolve_target_range(_nd_tt))
                            _nd_tso = type('obj', (object,), {
                                'display_target_type': self._resolve_target_type(_nd_tt),
                                'display_target_range': _nd_range,
                                'display_target_priority': self._current_skill_priority,
                                'target_type_name': _nd_tt,
                            })()
                            _nd_targets = self.target_service.select_targets(_nd_tso, caster, battlefield)
                            if _is_special_nd:
                                _nd_targets = self._postfilter_damage_targets(
                                    _nd_tt, _nd_targets, caster,
                                    getattr(_nd_effect, 'flags', {}) or {},
                                    consume_stealth=False,
                                )
                        for _pt in _nd_targets:
                            if _pt.unit_id not in _seen_nd_ids and _pt.is_alive and _pt.side != caster.side:
                                _seen_nd_ids.add(_pt.unit_id)
                                self._pre_scanned_non_damage_enemy_targets.append(_pt)
            if self._pre_scanned_non_damage_enemy_targets:
                _log.info("[NON_DMG_ENEMY_TARGETS] %s: pre-scanned non-damage enemy targets: %s",
                          caster.name, [t.name for t in self._pre_scanned_non_damage_enemy_targets])

        for block in resolved.effect_blocks:
            block_condition = getattr(block, 'condition', None)
            # 收集on_crit block：支持直接type=on_crit或and条件中包含on_crit子条件
            # (如120077 Block2: and=[on_crit, active_level_min, mark_count])
            _is_on_crit_block = False
            if block_condition and isinstance(block_condition, dict):
                if block_condition.get('type') == 'on_crit':
                    _is_on_crit_block = True
                elif block_condition.get('type') == 'and':
                    sub_conds = block_condition.get('conditions', [])
                    if any(sc.get('type') == 'on_crit' for sc in sub_conds if isinstance(sc, dict)):
                        _is_on_crit_block = True
            if _is_on_crit_block:
                # 检查是否为即时施加的aura block（apply_timing="immediate"）
                # 即时block在多hit伤害的hit循环中通过callback施加，使后续hit能享受易伤效果
                apply_timing = block_condition.get('apply_timing', 'deferred')
                if apply_timing == 'immediate':
                    self._on_crit_immediate_blocks.append(block)
                    _log.info("[SKILL_EXEC] %s: pre-collected on_crit IMMEDIATE block %d (effects=%d)",
                              caster.name, block.block_id, len(block.effects))
                else:
                    self._on_crit_blocks.append(block)
                    _log.info("[SKILL_EXEC] %s: pre-collected on_crit DEFERRED block %d (effects=%d)",
                              caster.name, block.block_id, len(block.effects))

        # 保存技能开始时所有敌方单位的HP快照，用于跨block的HP百分比比较（如AS1第二段攻击）
        self._pre_skill_hp = {}
        try:
            enemy_side = battlefield.enemy_team if caster.side == battlefield.friend_team[0].side else battlefield.friend_team
            for u in enemy_side:
                if u.is_alive:
                    self._pre_skill_hp[u.unit_id] = u.current_hp
        except (AttributeError, IndexError):
            pass

        # random_choice / probability 分支预选择
        # 收集所有带 random_choice 或 probability 条件的 block，按 group_id 分组
        # 每组按权重随机选 1 个执行（支持 AS1 Lv11+ 两段独立 4 选 1 的场景）
        # 注意：需过滤掉不满足 level_min/level_max 的 block
        _branch_groups = {}  # {group_id: [(block_id, weight), ...]}
        _skill_level = caster.skill_levels.get(skill_id, 1)
        for block in resolved.effect_blocks:
            bc = getattr(block, 'condition', None)
            if bc and isinstance(bc, dict):
                bt = bc.get('type')
                if bt in ('random_choice', 'probability'):
                    # 检查 level_min / level_max
                    lvl_min = bc.get('level_min')
                    lvl_max = bc.get('level_max')
                    if lvl_min is not None and _skill_level < lvl_min:
                        continue
                    if lvl_max is not None and _skill_level > lvl_max:
                        continue
                    group_id = bc.get('group_id', 0)  # 默认 group 0
                    weight = bc.get('weight', 1)
                    _branch_groups.setdefault(group_id, []).append((block.block_id, weight))
        _selected_branch_block_ids = set()
        for gid, members in _branch_groups.items():
            weights = [w for _, w in members]
            ids = [bid for bid, _ in members]
            if self._branch_override_func is not None:
                # 生成分支效果描述
                candidates_ctx = []
                for bid, w in members:
                    # 找到对应的 block 获取 effects
                    block_for_desc = next((b for b in resolved.effect_blocks if b.block_id == bid), None)
                    desc = self._generate_branch_description(block_for_desc) if block_for_desc else ""
                    candidates_ctx.append({
                        'block_id': bid,
                        'weight': w,
                        'description': desc,
                    })
                ctx = {
                    'caster_name': caster.name,
                    'caster_id': caster.unit_id,
                    'skill_name': resolved.name,
                    'skill_id': skill_id,
                    'group_id': gid,
                    'candidates': candidates_ctx,
                }
                try:
                    selected = self._branch_override_func(ctx)
                    if selected not in ids:
                        _log.warning("[BRANCH_OVERRIDE] %s: invalid block_id %s, fallback to random",
                                     caster.name, selected)
                        selected = random.choices(ids, weights=weights, k=1)[0]
                except Exception as e:
                    _log.warning("[BRANCH_OVERRIDE] %s: override error %s, fallback to random",
                                 caster.name, e)
                    selected = random.choices(ids, weights=weights, k=1)[0]
            else:
                selected = random.choices(ids, weights=weights, k=1)[0]
            _selected_branch_block_ids.add(selected)
            _log.info("[BRANCH_SELECT] %s: group=%d members=%s weights=%s selected=%s (override=%s)",
                      caster.name, gid, ids, weights, selected,
                      self._branch_override_func is not None)

        # 纯效果AS技能（无damage）也触发 before_as_attacked 等触发器
        # 如「夏のせいです」Block1(shield+dmg_dealt_down)应触发「代助一避」的闪避
        # 原逻辑仅在 _apply_damage 中调用 _apply_damage_fire_before_attack_triggers，
        # 纯效果技能不执行 damage，因此不会触发 before_as_attacked。
        # 注意：技能可能有damage效果但condition不满足(如120159 Block2 self_has_mark)，
        # 实际执行的是纯效果block，也需要在效果施加前触发before_as_attacked。
        # 例外：add_status（状態異常付与：炎上/凍結/暗闇/継続ダメージ等）不算攻击——
        # ルインブースト(220461)实测（継続ENダメージ付与のみのAS）不触发
        # before_any_attacked/before_as_attacked等被攻撃反応PS；デバフ系
        # （atk_down/dmg_dealt_down等）维持既有语义（仍算攻击）。
        if meta.skill_type == SkillType.AS.value and self.trigger_service:
            # 无实际伤害的AS需预扫描敌方效果目标（纯效果技能，或damage块全部被条件跳过，
            # 如120159纯效果分支）——由这些目标决定是否触发before_as_attacked；
            # 有可执行damage块时保持原逻辑（由预扫描的damage目标驱动）。
            _damage_blocks_all_skipped = _has_damage_effects and all(
                self._is_block_definitely_skipped(caster, getattr(_b, 'condition', None), skill_id)
                for _b in resolved.effect_blocks
                if any(getattr(_e, 'effect_type', None) in ATTACK_DAMAGE_EFFECT_TYPES
                       for _e in _b.effects)
            )
            if not _has_damage_effects or _damage_blocks_all_skipped:
                _seen_nd_ids = set()
                for _nd_block in resolved.effect_blocks:
                    # 条件确定性失败的block不会执行，其效果目标不计入
                    if self._is_block_definitely_skipped(caster, getattr(_nd_block, 'condition', None), skill_id):
                        continue
                    for _nd_effect in _nd_block.effects:
                        _nd_et = getattr(_nd_effect, 'effect_type', None)
                        _nd_tt = getattr(_nd_effect, 'target_type', None)
                        _nd_tid = getattr(_nd_effect, 'target_identifier', None)
                        if (_nd_et not in ATTACK_DAMAGE_EFFECT_TYPES
                                and _nd_et != 'add_status'
                                and _nd_tt and _nd_tt.startswith('enemy')):
                            if _nd_tid == "trigger_attacker":
                                # 同 damage 预扫描：target_identifier=trigger_attacker 的
                                # 非伤害效果，实际对象是攻击者，不能按普通索敌选最近敌方
                                # （否则令无关目标 target_is_self 型「被攻撃直前」PS 幻影触发）
                                _nd_ta = getattr(self, '_trigger_attacker', None)
                                if _nd_ta and _nd_ta.is_alive:
                                    _nd_targets = [_nd_ta]
                                    _log.info("[NON_DMG_ENEMY_TARGETS] %s: "
                                              "target_identifier=trigger_attacker -> %s",
                                              caster.name, _nd_ta.name)
                                else:
                                    _nd_targets = []
                            else:
                                _nd_range = self._resolve_target_range(_nd_tt)
                                _nd_tso = type('obj', (object,), {
                                    'display_target_type': self._resolve_target_type(_nd_tt),
                                    'display_target_range': _nd_range,
                                    'display_target_priority': self._current_skill_priority,
                                })()
                                _nd_targets = self.target_service.select_targets(_nd_tso, caster, battlefield)
                            for _pt in _nd_targets:
                                if _pt.unit_id not in _seen_nd_ids and _pt.is_alive and _pt.side != caster.side:
                                    _seen_nd_ids.add(_pt.unit_id)
                                    self._pre_scanned_non_damage_enemy_targets.append(_pt)
                if self._pre_scanned_non_damage_enemy_targets:
                    _log.info("[NON_DMG_ENEMY_TARGETS] %s: pure-effect AS skill pre-scanned enemy targets: %s",
                              caster.name, [t.name for t in self._pre_scanned_non_damage_enemy_targets])
            # 在effect_blocks执行前触发before_as_attacked（如果还没触发过）
            # _before_attack_triggers_fired 标志会防止后续 damage 效果重复触发
            # 场景：技能有damage block但condition不满足，实际执行纯效果block，
            # 原逻辑依赖damage效果调用_apply_damage_fire_before_attack_triggers，
            # 但damage block未执行，导致before_as_attacked未被触发。
            if not self._before_attack_triggers_fired and (
                self._pre_scanned_non_damage_enemy_targets or self._pre_scanned_cover_candidates
            ):
                self._apply_damage_fire_before_attack_triggers(caster, [], battlefield)

        # 快照技能执行前的EP，用于block条件评估（如self_ep_above_or_equal/self_ep_below）
        # 避免前序block的remove_ep改变实时EP后，后续互斥block条件又满足导致重复触发
        _block_cond_ep_snapshot = caster.current_ep

        for block_idx, block in enumerate(resolved.effect_blocks):
            block_condition = getattr(block, 'condition', None)
            self._target_element_filter = None
            self._target_char_type_filter = None
            if block_condition and isinstance(block_condition, dict):
                cond_type = block_condition.get('type')
                # random_choice / probability 分支：只执行被选中的 block
                if cond_type in ('random_choice', 'probability'):
                    if block.block_id not in _selected_branch_block_ids:
                        _log.info("[BRANCH_SKIP] %s: skipping block %d (not selected, selected=%s)",
                                  caster.name, block.block_id, _selected_branch_block_ids)
                        continue
                    _log.info("[BRANCH_EXEC] %s: executing selected branch block %d",
                              caster.name, block.block_id)
                # 支持AND组合条件
                if cond_type == 'and':
                    sub_conditions = block_condition.get('conditions', [])
                    skip_block = False
                    for sub_cond in sub_conditions:
                        st = sub_cond.get('type')
                        if st == 'active_level_min':
                            _active_level = caster.skill_levels.get(skill_id, 1)
                            if _active_level < sub_cond.get('value', 0):
                                skip_block = True
                                break
                        elif st == 'active_level_max':
                            _active_level = caster.skill_levels.get(skill_id, 1)
                            if _active_level > sub_cond.get('value', 0):
                                skip_block = True
                                break
                        elif st == 'self_has_mark':
                            _mark_name = sub_cond.get('mark_name', '')
                            _has_mark = any(
                                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == _mark_name
                                for b in caster.buffs
                            ) or any(
                                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == _mark_name
                                for d in caster.debuffs
                            )
                            if not _has_mark:
                                skip_block = True
                                break
                        elif st == 'self_lacks_mark':
                            _mark_name = sub_cond.get('mark_name', '')
                            _has_mark = any(
                                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == _mark_name
                                for b in caster.buffs
                            ) or any(
                                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == _mark_name
                                for d in caster.debuffs
                            )
                            if _has_mark:
                                skip_block = True
                                break
                        elif st == 'target_character_type':
                            _ct_val = sub_cond.get('value')
                            self._target_char_type_filter = [_ct_val] if isinstance(_ct_val, int) else _ct_val
                        elif st == 'target_element':
                            self._target_element_filter = sub_cond.get('value')
                        elif st == 'self_has_ap':
                            if getattr(caster, 'current_ap', 0) <= 0:
                                skip_block = True
                                break
                        elif st == 'self_no_ap':
                            if getattr(caster, 'current_ap', 0) > 0:
                                skip_block = True
                                break
                        elif st == 'target_killed':
                            # target_killed as sub-condition in 'and': skip if no kills occurred
                            if not kills_occurred:
                                skip_block = True
                                break
                        elif st == 'self_ep_above_or_equal':
                            # 230426 ヒートアップ・ラブ+: EP阈值分支条件
                            # 使用技能执行前的EP快照, 确保互斥block基于初始EP判断
                            _ep_val = sub_cond.get('value', 0)
                            if not (_block_cond_ep_snapshot >= _ep_val):
                                skip_block = True
                                break
                        elif st == 'self_ep_below':
                            # 230426 ヒートアップ・ラブ+: EP阈值分支条件
                            # 使用技能执行前的EP快照, 确保互斥block基于初始EP判断
                            _ep_val = sub_cond.get('value', 0)
                            if not (_block_cond_ep_snapshot < _ep_val):
                                skip_block = True
                                break
                        elif st == 'actor_element_in':
                            # 130184/130185: 触发攻击者（actor）元素过滤（and组合子条件）
                            _avs = sub_cond.get('values') or [sub_cond.get('value')]
                            _ael = getattr(getattr(self, '_trigger_attacker', None), 'element', 0)
                            if not (_ael in (set(_avs) if isinstance(_avs, list) else {_avs})):
                                skip_block = True
                                break
                        elif st == 'actor_element_not_in':
                            _avs = sub_cond.get('values') or [sub_cond.get('value')]
                            _ael = getattr(getattr(self, '_trigger_attacker', None), 'element', 0)
                            if _ael in (set(_avs) if isinstance(_avs, list) else {_avs}):
                                skip_block = True
                                break
                        elif st == 'self_has_status_ailment':
                            # 130184: 自身存在状态异常（and组合子条件）
                            _STATUS_AILMENT_TYPES2 = {"knockout", "conflagration", "poison", "freeze",
                                                      "darkness", "confusion", "genwaku"}
                            _has_ail = any(
                                d.effect_type.lower() in _STATUS_AILMENT_TYPES2 for d in caster.debuffs
                            )
                            if not _has_ail:
                                skip_block = True
                                break
                        elif st in ('self_has_status', 'self_lacks_status'):
                            # 120192 ボール・インジェクション: 「自身が『偵察』状態の場合／
                            # そうでない場合」で互斥分岐するため、and 组合子条件として
                            # 命名状態（add_status 生成的 BuffState.effect_type）を判定する。
                            # （top-level には同等の cond_type 分支があるが、and 内は別実装）
                            _st_name = str(sub_cond.get('status_name')
                                           or sub_cond.get('value', '') or '')
                            _st_has = any(
                                (b.effect_type or '') == _st_name
                                or (getattr(b, 'name', '') or '') == _st_name
                                for b in (caster.buffs or [])
                            ) or any(
                                (d.effect_type or '') == _st_name
                                or (getattr(d, 'name', '') or '') == _st_name
                                for d in (caster.debuffs or [])
                            )
                            _st_ok = _st_has if st == 'self_has_status' else (not _st_has)
                            if not _st_ok:
                                skip_block = True
                                break
                    if skip_block:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (and condition not met)",
                                  caster.name, block.block_id)
                        continue
                if cond_type == 'target_survived':
                    # target_survived：只检查前序block的主目标是否存活
                    # 使用_last_primary_target（前序block的主攻击目标）
                    primary_target = getattr(self, '_last_primary_target', None)
                    if primary_target is None:
                        # 回退：检查_prev_block_damage_targets中的第一个目标类型
                        prev_targets = getattr(self, '_prev_block_damage_targets', {})
                        if prev_targets:
                            first_key = next(iter(prev_targets))
                            primary_target = prev_targets[first_key][0] if prev_targets[first_key] else None
                    if primary_target is not None:
                        if self._tactical_exercise_mode:
                            is_dead = not primary_target.is_alive
                        else:
                            is_dead = (primary_target.current_hp <= 0
                                       and not self._will_revive(primary_target))
                        if is_dead:
                            _log.info("[SKILL_EXEC] %s: skipping block %d (target_survived: primary target %s is dead)",
                                      caster.name, block.block_id, primary_target.name)
                            continue
                elif cond_type == 'any_target_survived':
                    # any_target_survived：检查前序block的所有攻撃対象中是否有任意1体存活
                    # 如EX 110042 Lv11+「攻撃後に敵が生存していた場合」
                    all_attacked = getattr(self, '_skill_all_attacked_targets', []) or []
                    if all_attacked:
                        any_alive = False
                        for t in all_attacked:
                            if self._tactical_exercise_mode:
                                if t.is_alive:
                                    any_alive = True
                                    break
                            else:
                                if t.current_hp > 0 or self._will_revive(t):
                                    any_alive = True
                                    break
                        if not any_alive:
                            _log.info("[SKILL_EXEC] %s: skipping block %d (any_target_survived: no targets alive)",
                                      caster.name, block.block_id)
                            continue
                    else:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (any_target_survived: no previous targets)",
                                  caster.name, block.block_id)
                        continue
                elif cond_type == 'target_hp_below':
                    # target_hp_below：检查前序block主目标的攻撃前HP割合が閾値以下か
                    # 使用_pre_damage_hp确保攻撃前HP（如AS2 120096「対象のHPが35%以下だった場合」）
                    primary_target = getattr(self, '_last_primary_target', None)
                    if primary_target is None:
                        prev_targets = getattr(self, '_prev_block_damage_targets', {})
                        if prev_targets:
                            first_key = next(iter(prev_targets))
                            primary_target = prev_targets[first_key][0] if prev_targets[first_key] else None
                    if primary_target is not None:
                        pre_dmg_hp = getattr(self, '_pre_damage_hp', {}).get(primary_target.unit_id, primary_target.current_hp)
                        hp_pct = pre_dmg_hp / primary_target.max_hp * 100 if primary_target.max_hp > 0 else 100
                        threshold = block_condition.get('value', block_condition.get('pct', 0))
                        if hp_pct > threshold:
                            _log.info("[SKILL_EXEC] %s: skipping block %d (target_hp_below: hp=%.1f%% > %.0f%%)",
                                      caster.name, block.block_id, hp_pct, threshold)
                            continue
                elif cond_type == 'target_killed':
                    if not kills_occurred:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (target_killed condition failed, no kills)",
                                  caster.name, block.block_id)
                        continue
                elif cond_type == 'fallback_when_no_targets':
                    # fallback_when_no_targets: 前序所有damage block均无目标时执行此block
                    # （如110039 リディアたいちょうのめいれい「対象範囲に敵が存在しない場合、代わりに最も近い敵単体に威力100で攻撃」）
                    # 检查_skill_all_attacked_targets是否为空（跨block累积的已攻击目标）
                    skill_attacked = getattr(self, '_skill_all_attacked_targets', []) or []
                    if skill_attacked:
                        _log.info("[SKILL_EXEC] %s: skipping fallback block %d (previous blocks had %d targets)",
                                  caster.name, block.block_id, len(skill_attacked))
                        continue
                    else:
                        _log.info("[SKILL_EXEC] %s: executing fallback block %d (no targets in previous blocks)",
                                  caster.name, block.block_id)
                elif cond_type == 'self_hp_above':
                    hp_pct = caster.current_hp / caster.max_hp * 100 if caster.max_hp > 0 else 0
                    threshold = block_condition.get('value', block_condition.get('pct', 0))
                    if hp_pct < threshold:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_hp_above: %.1f%% < %.0f%%)",
                                  caster.name, block.block_id, hp_pct, threshold)
                        continue
                elif cond_type == 'self_hp_below':
                    hp_pct = caster.current_hp / caster.max_hp * 100 if caster.max_hp > 0 else 0
                    threshold = block_condition.get('value', block_condition.get('pct', 0))
                    if hp_pct >= threshold:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_hp_below: %.1f%% >= %.0f%%)",
                                  caster.name, block.block_id, hp_pct, threshold)
                        continue
                elif cond_type == 'prev_target_element_advantage':
                    # 前一block伤害目标与自身的属性有利判定（S7 230493 ファストジャッジ）
                    # 「対象に対して自身の属性が有利だった場合」：対象=block1的damage目标
                    _prev_dt = getattr(self, '_block_damage_targets', None) or {}
                    _adv_target = None
                    for _tt_list in _prev_dt.values():
                        if _tt_list:
                            _adv_target = _tt_list[0]
                            break
                    if _adv_target is None:
                        _prev_dt = getattr(self, '_prev_block_damage_targets', {}) or {}
                        for _tt_list in _prev_dt.values():
                            if _tt_list:
                                _adv_target = _tt_list[0]
                                break
                    if _adv_target is None:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (prev_target_element_advantage: no prev target)",
                                  caster.name, block.block_id)
                        continue
                    # 属性有利判定（双属性対応）：伤害计算 _get_attribute_factor 与同一口径
                    # 主属性 1.25 / 副属性 1.15 任一成立即为「有利属性」
                    _adv_ok = self._is_element_advantage_vs(caster, _adv_target)
                    if not _adv_ok:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (prev_target_element_advantage: elem %d(sub %d) vs %s elem %d(sub %d) no advantage)",
                                  caster.name, block.block_id,
                                  getattr(caster, 'element', 0), getattr(caster, 'sub_element', 0),
                                  _adv_target.name, getattr(_adv_target, 'element', 0),
                                  getattr(_adv_target, 'sub_element', 0))
                        continue
                    _log.info("[SKILL_EXEC] %s: block %d prev_target_element_advantage PASS (%s elem %d advantage)",
                              caster.name, block.block_id, _adv_target.name, getattr(_adv_target, 'element', 0))
                elif cond_type == 'heal_target_hp_below':
                    # 前一block回复目标的HP比例低于阈值（S7 230492 アクアオラクル block2）
                    # 「スキル発動時に対象のHPが30%未満だった場合」：対象=block1被回复的友方
                    _heal_map = getattr(self, '_block_heal_targets', None) or {}
                    _heal_target = None
                    for _ht_list in _heal_map.values():
                        if _ht_list:
                            _heal_target = _ht_list[0]
                            break
                    if _heal_target is None:
                        _heal_map = getattr(self, '_prev_block_heal_targets', {}) or {}
                        for _ht_list in _heal_map.values():
                            if _ht_list:
                                _heal_target = _ht_list[0]
                                break
                    _threshold = block_condition.get('value', 30)
                    if _heal_target is None:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (heal_target_hp_below: no heal target)",
                                  caster.name, block.block_id)
                        continue
                    _heal_hp_pct = _heal_target.current_hp / _heal_target.max_hp * 100 if _heal_target.max_hp > 0 else 0
                    if _heal_hp_pct >= _threshold:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (heal_target_hp_below: %s hp %.1f%% >= %.0f%%)",
                                  caster.name, block.block_id, _heal_target.name, _heal_hp_pct, _threshold)
                        continue
                    _log.info("[SKILL_EXEC] %s: block %d heal_target_hp_below PASS (%s hp %.1f%% < %.0f%%)",
                              caster.name, block.block_id, _heal_target.name, _heal_hp_pct, _threshold)
                elif cond_type == 'status_target_hp_above':
                    # 前一block状态目标的HP比例高于阈值（S7 230491 シャドウグー block2）
                    # 「対象の敵単体のHPが50%以上だった場合」：対象=block1被施加暗闇的敌人
                    _st_map = getattr(self, '_block_status_targets', None) or {}
                    _st_target = None
                    for _st_list in _st_map.values():
                        if _st_list:
                            _st_target = _st_list[0]
                            break
                    if _st_target is None:
                        _st_map = getattr(self, '_prev_block_status_targets', {}) or {}
                        for _st_list in _st_map.values():
                            if _st_list:
                                _st_target = _st_list[0]
                                break
                    _st_threshold = block_condition.get('value', 50)
                    if _st_target is None:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (status_target_hp_above: no status target)",
                                  caster.name, block.block_id)
                        continue
                    _st_hp_pct = _st_target.current_hp / _st_target.max_hp * 100 if _st_target.max_hp > 0 else 0
                    if _st_hp_pct < _st_threshold:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (status_target_hp_above: %s hp %.1f%% < %.0f%%)",
                                  caster.name, block.block_id, _st_target.name, _st_hp_pct, _st_threshold)
                        continue
                    _log.info("[SKILL_EXEC] %s: block %d status_target_hp_above PASS (%s hp %.1f%% >= %.0f%%)",
                              caster.name, block.block_id, _st_target.name, _st_hp_pct, _st_threshold)
                elif cond_type == 'self_hp_full':
                    if caster.current_hp < caster.max_hp:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_hp_full: HP not full)",
                                  caster.name, block.block_id)
                        continue
                elif cond_type == 'fury_count_lte':
                    if caster.fury_count > block_condition.get('value', 0):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (fury_count_lte: %d > %d)",
                                  caster.name, block.block_id, caster.fury_count, block_condition.get('value', 0))
                        continue
                elif cond_type == 'fury_count_eq':
                    if caster.fury_count != block_condition.get('value', 0):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (fury_count_eq: %d != %d)",
                                  caster.name, block.block_id, caster.fury_count, block_condition.get('value', 0))
                        continue
                elif cond_type == 'fury_count_gte':
                    if caster.fury_count < block_condition.get('value', 0):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (fury_count_gte: %d < %d)",
                                  caster.name, block.block_id, caster.fury_count, block_condition.get('value', 0))
                        continue
                elif cond_type == 'self_hp_above_not_full':
                    hp_pct = caster.current_hp / caster.max_hp * 100 if caster.max_hp > 0 else 0
                    threshold = block_condition.get('value', block_condition.get('pct', 0))
                    if hp_pct < threshold or hp_pct >= 100:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_hp_above_not_full: %.1f%%)",
                                  caster.name, block.block_id, hp_pct)
                        continue
                elif cond_type == 'target_element':
                    self._target_element_filter = block_condition.get('value')
                elif cond_type == 'target_character_type':
                    _ct_val = block_condition.get('value')
                    self._target_char_type_filter = [_ct_val] if isinstance(_ct_val, int) else _ct_val
                elif cond_type in ('actor_element_in', 'actor_element_not_in'):
                    # 按触发攻击者（actor）的元素属性过滤block（500301技能130184「攻撃した味方がキュート属性
                    # またはアグレッシブ属性だった場合」/ 130185「攻撃してくる敵がシャイ属性またはスマート属性」）
                    # 攻击者 = _trigger_attacker（none时由全局条件/触发上下文保证）
                    _avs = block_condition.get('values') or [block_condition.get('value')]
                    _actor_el = getattr(getattr(self, '_trigger_attacker', None), 'element', 0)
                    _actor_in = _actor_el in (set(_avs) if isinstance(_avs, list) else {_avs})
                    if cond_type == 'actor_element_in' and not _actor_in:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (actor_element_in: element=%s not in %s)",
                                  caster.name, block.block_id, _actor_el, _avs)
                        continue
                    if cond_type == 'actor_element_not_in' and _actor_in:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (actor_element_not_in: element=%s in %s)",
                                  caster.name, block.block_id, _actor_el, _avs)
                        continue
                elif cond_type == 'self_has_status':
                    status_name = str(block_condition.get('value', ''))
                    has_status = any(
                        b.effect_type == status_name
                        for b in (getattr(caster, 'buffs', []) or [])
                    )
                    if not has_status:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_has_status: %s not found)",
                                  caster.name, block.block_id, status_name)
                        continue
                elif cond_type == 'self_no_status':
                    status_name = str(block_condition.get('value', ''))
                    has_status = any(
                        b.effect_type == status_name
                        for b in (getattr(caster, 'buffs', []) or [])
                    )
                    if has_status:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_no_status: %s found)",
                                  caster.name, block.block_id, status_name)
                        continue
                elif cond_type == 'self_has_ap':
                    if getattr(caster, 'current_ap', 0) <= 0:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_has_ap: AP=%d)",
                                  caster.name, block.block_id, caster.current_ap)
                        continue
                elif cond_type == 'self_no_ap':
                    if getattr(caster, 'current_ap', 0) > 0:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_no_ap: AP=%d)",
                                  caster.name, block.block_id, caster.current_ap)
                        continue
                elif cond_type == 'round_number':
                    cur = battlefield.turn_number
                    op = block_condition.get('operator', '==')
                    val = block_condition.get('value', 0)
                    if not _eval_block_condition(cur, op, val):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (round_number: %d %s %d failed)",
                                  caster.name, block.block_id, cur, op, val)
                        continue
                elif cond_type == 'active_level_min':
                    # 直接active_level_min条件（非and组合）：技能等级 < value 时跳过
                    _active_level = caster.skill_levels.get(skill_id, 1)
                    _min_level = block_condition.get('value', 0)
                    if _active_level < _min_level:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (active_level_min: %d < %d)",
                                  caster.name, block.block_id, _active_level, _min_level)
                        continue
                elif cond_type == 'active_level_max':
                    # 直接active_level_max条件（非and组合）：技能等级 > value 时跳过
                    _active_level = caster.skill_levels.get(skill_id, 1)
                    _max_level = block_condition.get('value', 0)
                    if _active_level > _max_level:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (active_level_max: %d > %d)",
                                  caster.name, block.block_id, _active_level, _max_level)
                        continue
                elif cond_type == 'on_crit':
                    continue

                elif cond_type == 'drawn_target_is_enemy':
                    # 110072 ミッドサマー・ラブ: 仅对随机抽取的敌方目标执行该 block
                    # 从原始抽取列表筛选敌方目标 (不使用被前序Block过滤后的_current_drawn_targets)
                    drawn = getattr(self, '_original_drawn_targets', None) or getattr(self, '_current_drawn_targets', None)
                    if not drawn:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (drawn_target_is_enemy: no drawn targets)",
                                  caster.name, block.block_id)
                        continue
                    matched = [(u, t) for u, t in drawn if t == 'enemy']
                    if not matched:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (drawn_target_is_enemy: no enemy in drawn)",
                                  caster.name, block.block_id)
                        continue
                    # 对每个 matched 独立执行 block effects (每次抽取独立结算)
                    # 210116 ミッドサマー・ラブ: 每次抽取独立执行, 如3次抽到敌方则 def_down 独立施加3次
                    for matched_unit, matched_type in matched:
                        self._current_drawn_targets = [(matched_unit, matched_type)]
                        _log.info("[SKILL_EXEC] %s: block %d drawn_target_is_enemy iterating target=%s",
                                  caster.name, block.block_id, matched_unit.name)
                        for effect in block.effects:
                            if getattr(effect, 'condition', None) and isinstance(effect.condition, dict):
                                if effect.condition.get('type') == 'target_killed':
                                    continue
                            applied = self._apply_effect(caster, effect, battlefield)
                            if applied:
                                result["effects_applied"].append(applied)
                                if "damage" in applied:
                                    result["total_damage"] += applied["damage"]
                    continue

                elif cond_type == 'drawn_target_is_ally':
                    # 110072 ミッドサマー・ラブ: 仅对随机抽取的友方目标执行该 block
                    # 从原始抽取列表筛选友方目标 (不使用被前序Block过滤后的_current_drawn_targets)
                    drawn = getattr(self, '_original_drawn_targets', None) or getattr(self, '_current_drawn_targets', None)
                    if not drawn:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (drawn_target_is_ally: no drawn targets)",
                                  caster.name, block.block_id)
                        continue
                    matched = [(u, t) for u, t in drawn if t == 'ally']
                    if not matched:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (drawn_target_is_ally: no ally in drawn)",
                                  caster.name, block.block_id)
                        continue
                    # 对每个 matched 独立执行 block effects (每次抽取独立结算)
                    # 210116 ミッドサマー・ラブ: 每次抽取独立执行, 如3次抽到友方则 add_ep 恢复 (1+1)*3=6 EP
                    for matched_unit, matched_type in matched:
                        self._current_drawn_targets = [(matched_unit, matched_type)]
                        _log.info("[SKILL_EXEC] %s: block %d drawn_target_is_ally iterating target=%s",
                                  caster.name, block.block_id, matched_unit.name)
                        for effect in block.effects:
                            if getattr(effect, 'condition', None) and isinstance(effect.condition, dict):
                                if effect.condition.get('type') == 'target_killed':
                                    continue
                            applied = self._apply_effect(caster, effect, battlefield)
                            if applied:
                                result["effects_applied"].append(applied)
                                if "damage" in applied:
                                    result["total_damage"] += applied["damage"]
                    continue

                elif cond_type == 'has_mark_at_start':
                    # 检查技能执行前是否有指定mark
                    mark_name = block_condition.get('mark_name', '')
                    marks_at_start = getattr(self, '_marks_at_start', {})
                    if marks_at_start.get(mark_name, 0) <= 0:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (has_mark_at_start: no '%s' at start)",
                                  caster.name, block.block_id, mark_name)
                        continue

                elif cond_type == 'lacks_mark_at_start':
                    # 检查技能执行前是否没有指定mark（110077 新しき一歩を 攻勢互斥block）
                    # 与has_mark_at_start配对，保证同一技能内施加的mark不会让互斥block双双执行
                    mark_name = block_condition.get('mark_name', '')
                    marks_at_start = getattr(self, '_marks_at_start', {})
                    if marks_at_start.get(mark_name, 0) > 0:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (lacks_mark_at_start: '%s' present at start)",
                                  caster.name, block.block_id, mark_name)
                        continue

                elif cond_type == 'target_has_buff':
                    # 检查之前伤害块的目标是否有任意buff（不包括debuff）
                    bdt = self._block_damage_targets if hasattr(self, '_block_damage_targets') and self._block_damage_targets else {}
                    damaged_units = []
                    seen_ids = set()
                    for units in bdt.values():
                        for u in units:
                            if u.unit_id not in seen_ids and u.is_alive:
                                seen_ids.add(u.unit_id)
                                damaged_units.append(u)
                    # 120039「対象がバフ状態にあった場合」：看本次技能开始前的快照。
                    # Evade等会被同一次攻击消耗，若读当前buffs会把“曾经有buff”误判为否。
                    _start_buffs = getattr(self, '_buffs_at_skill_start', None)
                    if _start_buffs is not None:
                        has_buff = any(bool(_start_buffs.get(u.unit_id)) for u in damaged_units)
                    else:
                        has_buff = any(
                            any(b for b in u.buffs)
                            for u in damaged_units
                        ) if damaged_units else False
                    if not has_buff:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (target_has_buff: no target has buff)",
                                  caster.name, block.block_id)
                        continue

                elif cond_type == 'target_has_status_ailment':
                    # 检查之前伤害块的目标是否有异常状态（炎上/毒/凍結/眩暈/黑暗/混乱/幻惑）
                    # 異常状態≠debuff，異常状態只是debuff的子集
                    STATUS_AILMENT_TYPES = {"knockout", "conflagration", "poison", "freeze",
                                            "darkness", "confusion", "genwaku"}
                    bdt = self._block_damage_targets if hasattr(self, '_block_damage_targets') and self._block_damage_targets else {}
                    damaged_units = []
                    seen_ids = set()
                    for units in bdt.values():
                        for u in units:
                            if u.unit_id not in seen_ids and u.is_alive:
                                seen_ids.add(u.unit_id)
                                damaged_units.append(u)
                    has_ailment = any(
                        any(d.effect_type.lower() in STATUS_AILMENT_TYPES for d in u.debuffs)
                        for u in damaged_units
                    )
                    if not has_ailment:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (target_has_status_ailment: no target has status ailment)",
                                  caster.name, block.block_id)
                        continue

                elif cond_type == 'self_has_status_ailment':
                    # 检查施法者自身是否有异常状态（炎上/毒/凍結/眩暈/黑暗/混乱/幻惑）
                    # 参考 セントリストア(130061) Block2「自身に状態異常が付与されている場合、自身にかけられたデバフを全て解除する」
                    STATUS_AILMENT_TYPES = {"knockout", "conflagration", "poison", "freeze",
                                            "darkness", "confusion", "genwaku"}
                    has_ailment = any(
                        d.effect_type.lower() in STATUS_AILMENT_TYPES for d in caster.debuffs
                    )
                    if not has_ailment:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_has_status_ailment: no status ailment on self)",
                                  caster.name, block.block_id)
                        continue

                elif cond_type == 'self_has_mark':
                    mark_name = block_condition.get('mark_name', '')
                    has_mark = any(
                        b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                        for b in caster.buffs
                    ) or any(
                        d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                        for d in caster.debuffs
                    )
                    if not has_mark:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_has_mark '%s': not found)",
                                  caster.name, block.block_id, mark_name)
                        continue

                elif cond_type == 'self_lacks_mark':
                    mark_name = block_condition.get('mark_name', '')
                    has_mark = any(
                        b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                        for b in caster.buffs
                    ) or any(
                        d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                        for d in caster.debuffs
                    )
                    if has_mark:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_lacks_mark '%s': found, should lack)",
                                  caster.name, block.block_id, mark_name)
                        continue

                elif cond_type == 'self_mark_count':
                    # 自身持有的指定mark数量比较（如130175「呼応」>=10、120167「呼応」>=10不发动）
                    mark_name = block_condition.get('mark_name', '')
                    s_op = block_condition.get('operator', '>=') or '>='
                    s_val = block_condition.get('value', block_condition.get('pct', 0)) or 0
                    s_count = sum(
                        getattr(b, 'stack_count', 1) or 1
                        for b in caster.buffs
                        if b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                    ) + sum(
                        getattr(d, 'stack_count', 1) or 1
                        for d in caster.debuffs
                        if d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                    )
                    if not _eval_block_condition(s_count, s_op, s_val):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_mark_count '%s' = %d %s %d not met)",
                                  caster.name, block.block_id, mark_name, s_count, s_op, s_val)
                        continue

                elif cond_type == 'self_ep_above_or_equal':
                    # 130158 ヒートアップ・ラブ: 检查自身EP是否>=value
                    # 使用技能执行前的EP快照, 确保互斥block基于初始EP判断
                    _ep_val = block_condition.get('value', 0)
                    if not (_block_cond_ep_snapshot >= _ep_val):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_ep_above_or_equal: ep=%.1f < %s)",
                                  caster.name, block.block_id, _block_cond_ep_snapshot, _ep_val)
                        continue

                elif cond_type == 'self_ep_below':
                    # 130158 ヒートアップ・ラブ: 检查自身EP是否<value
                    # 使用技能执行前的EP快照, 确保互斥block基于初始EP判断
                    _ep_val = block_condition.get('value', 0)
                    if not (_block_cond_ep_snapshot < _ep_val):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (self_ep_below: ep=%.1f >= %s)",
                                  caster.name, block.block_id, _block_cond_ep_snapshot, _ep_val)
                        continue

                elif cond_type == 'triggered_by_character_type':
                    # 101302 リベンジスタンス(130174): 参照受伤友方（triggered_by）的character_type分支
                    # 1=物理 2=EN 3=敏捷。triggered_by 通过 _process_candidates 的 primary_target
                    # fallback 传入（CUMULATIVE_DAMAGE 上下文 targets 为空），执行时读 _primary_target
                    _tb_unit = getattr(self, '_primary_target', None)
                    _tb_type = getattr(_tb_unit, 'character_type', None) if _tb_unit else None
                    _tt_op = block_condition.get('operator', '==') or '=='
                    _tt_val = block_condition.get('value', 0)
                    if _tb_type is None or not _eval_block_condition(_tb_type, _tt_op, _tt_val):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (triggered_by_character_type: %s %s %s not met)",
                                  caster.name, block.block_id, _tb_type, _tt_op, _tt_val)
                        continue


                elif cond_type == 'mark_count':
                    mark_name = block_condition.get('mark_name', '')
                    op = block_condition.get('operator', '>=')
                    val = block_condition.get('value', 0)
                    target_scope = block_condition.get('target_scope', 'attacked')
                    # per-target独立判断：检查技能已攻击的所有目标单位，逐个检查mark数是否达标
                    # 必须使用_skill_all_attacked_targets（技能级累积），而非_block_damage_targets，
                    # 因为条件检查发生在block重置之前，_block_damage_targets可能残留上一个mark_count
                    # block缓存填充的达标目标子集（如静かな時を Block3时_block_damage_targets仍为
                    # Block2填充的[e1]，导致e2被遗漏）
                    check_targets = []
                    seen_ids = set()
                    if target_scope == 'enemy':
                        # 显式指定检查敌方队伍（如PS2 on_turn_start无伤害但需检查敌方mark）
                        from ...entities_v2.enums import Side as _SideMC
                        opposing_team = (battlefield.friend_team if caster.side == _SideMC.ENEMY
                                         else battlefield.enemy_team)
                        for u in opposing_team:
                            if u.is_alive and u.unit_id not in seen_ids:
                                seen_ids.add(u.unit_id)
                                check_targets.append(u)
                    else:
                        skill_attacked = getattr(self, '_skill_all_attacked_targets', []) or []
                        for u in skill_attacked:
                            if u.unit_id not in seen_ids:
                                seen_ids.add(u.unit_id)
                                check_targets.append(u)
                        if not check_targets:
                            # _skill_all_attacked_targets为空时（如mark_count在首个block），
                            # 回退到_block_damage_targets或caster
                            bdt = self._block_damage_targets if hasattr(self, '_block_damage_targets') and self._block_damage_targets else {}
                            for units in bdt.values():
                                for u in units:
                                    if u.unit_id not in seen_ids:
                                        seen_ids.add(u.unit_id)
                                        check_targets.append(u)
                        if not check_targets:
                            check_targets = [caster]
                    # 收集所有达标目标（per-target独立判断，如静かな時を：每个被攻击目标独立判断凶兆数）
                    matched_targets = []
                    for check_unit in check_targets:
                        mark_count = sum(1 for b in check_unit.debuffs
                                         if b.effect_type == SkillEffectType.MARK.value and b.name == mark_name)
                        mark_count += sum(1 for b in check_unit.buffs
                                          if b.effect_type == SkillEffectType.MARK.value and b.name == mark_name)
                        if _eval_block_condition(mark_count, op, val):
                            matched_targets.append(check_unit)
                            _log.info("[SKILL_EXEC] %s: mark_count '%s' on %s = %d %s %d -> PASS",
                                      caster.name, mark_name, check_unit.name, mark_count, op, val)
                        else:
                            _log.info("[SKILL_EXEC] %s: mark_count '%s' on %s = %d %s %d -> FAIL (target excluded)",
                                      caster.name, mark_name, check_unit.name, mark_count, op, val)
                    if not matched_targets:
                        target_names = [u.name for u in check_targets]
                        _log.info("[SKILL_EXEC] %s: skipping block %d (mark_count '%s' on %s: no target met %s %d)",
                                  caster.name, block.block_id, mark_name, target_names, op, val)
                        continue
                    # 记录所有达标目标，供后续效果使用（per-target过滤范围型target_type）
                    self._mark_condition_target = matched_targets[0]
                    self._mark_condition_targets = matched_targets
                    self._mark_count_per_target = True

                elif cond_type in ('target_has_mark', 'target_without_mark'):
                    mark_name = block_condition.get('mark_name', '')
                    # 检查已攻击的目标在技能执行前是否持有指定mark（当次攻击赋予的mark不算）
                    bdt = self._block_damage_targets if hasattr(self, '_block_damage_targets') and self._block_damage_targets else {}
                    marks_snapshot = getattr(self, '_marks_at_start_by_unit', None)
                    check_targets = []
                    seen_ids = set()
                    for units in bdt.values():
                        for u in units:
                            if u.unit_id not in seen_ids:
                                seen_ids.add(u.unit_id)
                                check_targets.append(u)
                    if not check_targets:
                        # PS 反击场景: _block_damage_targets 为空时，优先使用 _trigger_attacker
                        # (如 230386 鳴ノ硬直: after_as_attacked_ally 触发，检查攻击者是否持神鳴り mark)
                        trigger_attacker = getattr(self, '_trigger_attacker', None)
                        if trigger_attacker and trigger_attacker.is_alive:
                            check_targets = [trigger_attacker]
                            _log.info("[SKILL_EXEC] %s: %s using _trigger_attacker=%s as check target",
                                      caster.name, cond_type, trigger_attacker.name)
                        else:
                            # 缓存为空时（如PS技能执行中缓存被reset），回退到检查技能target_type对应的单位
                            # 如enemy_all → 检查所有敌方（敌方施法者的"敌"为friend_team）
                            first_effect = next((e for e in block.effects), None)
                            if first_effect and getattr(first_effect, 'target_type', '') == 'enemy_all':
                                from ...entities_v2.enums import Side as _SideTHM
                                opposing_team = (battlefield.friend_team
                                                 if caster.side == _SideTHM.ENEMY
                                                 else battlefield.enemy_team)
                                check_targets = [u for u in opposing_team if u.is_alive]
                            else:
                                check_targets = [caster]
                    condition_met = False
                    matched_targets = []
                    # target_has_mark: 至少一个目标持 mark; target_without_mark: 至少一个目标不持 mark
                    want_has = (cond_type == 'target_has_mark')
                    for check_unit in check_targets:
                        # 使用快照（技能执行前的mark状态），不回退到当前状态
                        # 避免当次技能赋予的mark被误判为"已有"（如システマ・ヴラシェーニヤΩ的メトカ标记）
                        if marks_snapshot is not None:
                            unit_marks_before = marks_snapshot.get(check_unit.unit_id, set())
                            has_mark = mark_name in unit_marks_before
                        else:
                            # 无快照上下文时回退到当前状态
                            has_mark = any(
                                d.effect_type == SkillEffectType.MARK.value and d.name == mark_name
                                for d in check_unit.debuffs
                            ) or any(
                                b.effect_type == SkillEffectType.MARK.value and b.name == mark_name
                                for b in check_unit.buffs
                            )
                        if has_mark == want_has:
                            condition_met = True
                            matched_targets.append(check_unit)
                            _log.info("[SKILL_EXEC] %s: %s '%s' on %s -> PASS (has_mark=%s, want_has=%s)",
                                      caster.name, cond_type, mark_name, check_unit.name, has_mark, want_has)
                    if matched_targets:
                        self._mark_condition_target = matched_targets[0]
                        self._mark_condition_targets = matched_targets
                    if not condition_met:
                        target_names = [u.name for u in check_targets]
                        _log.info("[SKILL_EXEC] %s: skipping block %d (%s '%s' on %s: no target matches)",
                                  caster.name, block.block_id, cond_type, mark_name, target_names)
                        continue

                elif cond_type == 'total_damage_le':
                    # 触发PS的技能总伤害 ≤ value 时执行（如「徹底的にやってやろうじゃん！」負けん気解除）
                    threshold = block_condition.get('value', 0)
                    total_dmg = getattr(self, '_trigger_total_damage', 0)
                    if total_dmg > threshold:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (total_damage_le: %d > %d)",
                                  caster.name, block.block_id, total_dmg, threshold)
                        continue
                    _log.info("[SKILL_EXEC] %s: block %d total_damage_le PASS (%d <= %d)",
                              caster.name, block.block_id, total_dmg, threshold)

                elif cond_type == 'caster_back_row':
                    # 施法者处于后排时执行（如「粛清です」block2: 后排时对前排友方追加伤害）
                    from ...entities_v2.enums import Position as _PosCbr
                    back_positions = {
                        _PosCbr.ALLY_LEFT_BACK, _PosCbr.ALLY_CENTER_BACK, _PosCbr.ALLY_RIGHT_BACK,
                        _PosCbr.ENEMY_LEFT_BACK, _PosCbr.ENEMY_CENTER_BACK, _PosCbr.ENEMY_RIGHT_BACK,
                    }
                    if caster.position not in back_positions:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (caster_back_row: position=%s not back)",
                                  caster.name, block.block_id, caster.position)
                        continue
                    _log.info("[SKILL_EXEC] %s: block %d caster_back_row PASS (position=%s)",
                              caster.name, block.block_id, caster.position)

                elif cond_type == 'caster_front_row':
                    # 施法者处于前排时执行（如 130163 スイッチ・ポジション Block1: 前排时获得闪避+即死回避）
                    from ...entities_v2.enums import Position as _PosCfr
                    front_positions = {
                        _PosCfr.ALLY_LEFT_FRONT, _PosCfr.ALLY_CENTER_FRONT, _PosCfr.ALLY_RIGHT_FRONT,
                        _PosCfr.ENEMY_LEFT_FRONT, _PosCfr.ENEMY_CENTER_FRONT, _PosCfr.ENEMY_RIGHT_FRONT,
                    }
                    if caster.position not in front_positions:
                        _log.info("[SKILL_EXEC] %s: skipping block %d (caster_front_row: position=%s not front)",
                                  caster.name, block.block_id, caster.position)
                        continue
                    _log.info("[SKILL_EXEC] %s: block %d caster_front_row PASS (position=%s)",
                              caster.name, block.block_id, caster.position)

                elif cond_type in ('enemy_alive_count', 'ally_alive_count'):
                    # block级别存活单位数量条件（如120007 トライパルスショット「生存中の敵が4体以上の場合、追加ダメージ」）
                    from ...entities_v2.enums import Side as _SideCnt
                    if cond_type == 'enemy_alive_count':
                        opposing = (battlefield.friend_team if caster.side == _SideCnt.ENEMY
                                    else battlefield.enemy_team)
                        units = [u for u in opposing if u.is_alive]
                    else:
                        same_team = (battlefield.friend_team if caster.side == _SideCnt.ALLY
                                     else battlefield.enemy_team)
                        units = [u for u in same_team if u.is_alive]
                    count = len(units)
                    op = block_condition.get('operator', '>=')
                    val = block_condition.get('value', 0)
                    if not _eval_block_condition(count, op, val):
                        _log.info("[SKILL_EXEC] %s: skipping block %d (%s: %d %s %d failed)",
                                  caster.name, block.block_id, cond_type, count, op, val)
                        continue
                    _log.info("[SKILL_EXEC] %s: block %d %s PASS (%d %s %d)",
                              caster.name, block.block_id, cond_type, count, op, val)

            level_min_val = block_condition.get('level_min') if isinstance(block_condition, dict) else None
            level_max_val = block_condition.get('level_max') if isinstance(block_condition, dict) else None
            if level_min_val is not None or level_max_val is not None:
                skill_level = caster.skill_levels.get(skill_id, 1)
                if level_min_val is not None and skill_level < level_min_val:
                    _log.info("[SKILL_EXEC] %s: skipping block %d (level %d < min %d)",
                              caster.name, block.block_id, skill_level, level_min_val)
                    continue
                if level_max_val is not None and skill_level > level_max_val:
                    _log.info("[SKILL_EXEC] %s: skipping block %d (level %d > max %d)",
                              caster.name, block.block_id, skill_level, level_max_val)
                    continue

            alive_before = set(u.unit_id for u in battlefield.get_all_units() if u.current_hp > 0)
            block_deferred = []
            block_hp_threshold_deferred = []

            self._block_damage_targets = {}
            self._block_heal_targets = {}
            self._block_status_targets = {}
            self._block_evaded_targets = set()  # block级别重置，但伤害结算后会累积到_skill_evaded_targets
            self._pre_damage_hp = {}  # 保存伤害前HP，用于target_hp_below条件（基于伤害前HP判定）
            # 重置该block的累计伤害（供 split_heal_by_damage 读取）
            self._current_block_id = block.block_id
            self._block_damage_total[block.block_id] = 0
            # Block级别aura目标缓存：同一block内相同target_type的aura effect应使用相同目标，
            # 避免前一个effect的buff（如atk_up）改变属性排序导致后续effect目标漂移
            self._block_aura_target_cache = {}
            # 若mark_count/target_has_mark条件命中目标，将目标填入所有效果使用的目标类型
            # 但不覆盖enemy_all/ally_all等范围型target_type（如ポストリュード：damage应打全体而非仅乱調持有者）
            # 例外: mark_count条件需per-target过滤范围型target_type（如静かな時を：enemy_all只作用于达标目标）
            mark_targets = getattr(self, '_mark_condition_targets', None)
            mark_target = getattr(self, '_mark_condition_target', None)
            mark_count_per_target = getattr(self, '_mark_count_per_target', False)
            if mark_targets:
                for effect in block.effects:
                    et = getattr(effect, 'target_type', None)
                    if et and et not in self._block_damage_targets:
                        if et in ('enemy_all', 'ally_all', 'enemies') and not mark_count_per_target:
                            continue  # 范围型不覆盖（mark_count条件除外）
                        self._block_damage_targets[et] = list(mark_targets)
                _log.info("[SKILL_EXEC] %s: block %d using mark_condition_targets=%s",
                          caster.name, block.block_id, [t.name for t in mark_targets])
                self._mark_condition_targets = None
                self._mark_condition_target = None
                self._mark_count_per_target = False
            elif mark_target is not None:
                for effect in block.effects:
                    et = getattr(effect, 'target_type', None)
                    if et and et not in self._block_damage_targets:
                        if et in ('enemy_all', 'ally_all', 'enemies') and not mark_count_per_target:
                            continue  # 范围型不覆盖（mark_count条件除外）
                        self._block_damage_targets[et] = [mark_target]
                self._mark_condition_target = None
                self._mark_count_per_target = False
                _log.info("[SKILL_EXEC] %s: block %d using mark_condition_target=%s",
                          caster.name, block.block_id, mark_target.name)
            block_has_damage = any(getattr(e, 'effect_type', None) in ATTACK_DAMAGE_EFFECT_TYPES
                                   for e in block.effects)
            for effect in block.effects:
                if getattr(effect, 'condition', None) and isinstance(effect.condition, dict):
                    if effect.condition.get('type') == 'target_killed':
                        continue
                if effect.effect_type == "damage":
                    # 仅普通 damage 走此预填充。hp_ratio_damage/damage_special 有自己的索敌逻辑：
                    # _apply_hp_ratio_damage 优先读取 _mark_condition_targets 预填的 mark 目标，
                    # 若在此处一并写入 _block_damage_targets 会冲掉 mark 目标
                    # （如 220372 Block2 target_has_mark → 浮足追加HP比例伤害失效）
                    # debuff_applied_target uses _primary_target, not select_targets; skip pre-population
                    if effect.target_type == "debuff_applied_target":
                        continue
                    # trigger_attacker uses _trigger_attacker; pre-populate with attacker instead of default targeting
                    target_identifier = getattr(effect, 'target_identifier', None)
                    if target_identifier == "trigger_attacker":
                        trigger_attacker = getattr(self, '_trigger_attacker', None)
                        if trigger_attacker and trigger_attacker.is_alive:
                            _ta_flags = getattr(effect, 'flags', {}) or {}
                            _ta_count = int(_ta_flags.get('target_count', 1) or 1)
                            _ta_targets = [trigger_attacker]
                            if _ta_count > 1:
                                _ta_others = [u for u in battlefield.get_all_units()
                                              if u.is_alive and u.side != caster.side
                                              and u.unit_id != trigger_attacker.unit_id]
                                _ta_others.sort(key=lambda u: self._get_distance_key(caster, u))
                                _ta_targets.extend(_ta_others[:max(0, _ta_count - 1)])
                            self._block_damage_targets[effect.target_type] = _ta_targets
                            _log.info("[SKILL_EXEC] %s: using trigger_attacker=%s as damage target (pre-populate)",
                                      caster.name, trigger_attacker.name)
                            continue
                        # trigger_attacker not available, fall through to default targeting
                    elif target_identifier == "trigger_attack_target":
                        # PS1 130129: 指向触发PS的AS/EX技能的第一优先索敌位（primary_target）
                        primary_target = getattr(self, '_primary_target', None)
                        if primary_target and primary_target.is_alive:
                            self._block_damage_targets[effect.target_type] = [primary_target]
                            _log.info("[SKILL_EXEC] %s: using trigger_attack_target=%s as damage target",
                                      caster.name, primary_target.name)
                            continue
                        # primary_target not available, fall through to default targeting
                    effect_flags_block = getattr(effect, 'flags', {}) or {}
                    target_count = effect_flags_block.get('target_count', 1)

                    # is_follow_up 追撃型PS（如 チェイスブレイダー/ポイズンチェイス）：
                    # 当 _primary_target 由触发上下文传入时（PS触发场景），追击AS主目标而非重新索敌。
                    # AS技能内部的 is_follow_up（如 hp_threshold_cross 追加攻撃）不触发此分支，
                    # 因为 AS 执行时 _primary_target 为 None，会继续走下方的缓存/索敵逻辑。
                    if effect_flags_block.get('is_follow_up', False):
                        _ps_primary = getattr(self, '_primary_target', None)
                        if (_ps_primary is not None and _ps_primary.is_alive
                                and _ps_primary.side != caster.side):
                            self._block_damage_targets[effect.target_type] = [_ps_primary]
                            self._last_primary_target = _ps_primary
                            _log.info("[SKILL_EXEC] %s: is_follow_up using _primary_target=%s as damage target",
                                      caster.name, _ps_primary.name)
                            continue

                    # 如果缓存中的目标数量与当前效果需要的不同，且不是追击类效果，删除缓存重新索敌
                    if effect.target_type in self._block_damage_targets:
                        cached = self._block_damage_targets[effect.target_type]
                        is_follow_up = effect_flags_block.get('is_follow_up', False)
                        if not is_follow_up and len(cached) != target_count:
                            del self._block_damage_targets[effect.target_type]

                    if effect.target_type not in self._block_damage_targets:
                        if effect.target_type == "attacked_targets":
                            # 使用当前block中已攻击的所有目标，并补充技能级跨block累积目标
                            all_attacked = []
                            seen = set()
                            for units in self._block_damage_targets.values():
                                for u in units:
                                    if u.unit_id not in seen and u.is_alive:
                                        seen.add(u.unit_id)
                                        all_attacked.append(u)
                            # 跨block累积：补充_skill_all_attacked_targets（如120007 Block2追加ダメージ）
                            skill_attacked = getattr(self, '_skill_all_attacked_targets', []) or []
                            for u in skill_attacked:
                                if u.unit_id not in seen and u.is_alive:
                                    seen.add(u.unit_id)
                                    all_attacked.append(u)
                            self._block_damage_targets[effect.target_type] = all_attacked
                            _log.info("[SKILL_EXEC] %s: attacked_targets: %d targets %s",
                                      caster.name, len(all_attacked), [u.name for u in all_attacked])
                        elif effect.target_type == "enemy_row_others":
                            # enemy_row_others: 前block的主目标所在横一列中的其他敌方（排除主目标自身）
                            # 参考 スタンサプレッション(120054) Block2「対象と同じ横一列にいる他の敵」
                            # 主目标来源优先级：_last_primary_target > _prev_block_damage_targets中第一个目标
                            primary_target = getattr(self, '_last_primary_target', None)
                            if primary_target is None or not primary_target.is_alive:
                                # 回退：从_prev_block_damage_targets找第一个目标
                                prev_targets = getattr(self, '_prev_block_damage_targets', {})
                                for _pk, _pv in prev_targets.items():
                                    if _pv:
                                        primary_target = _pv[0]
                                        break
                            if primary_target is None or not primary_target.is_alive:
                                self._block_damage_targets[effect.target_type] = []
                                _log.info("[SKILL_EXEC] %s: enemy_row_others: no primary_target available, empty",
                                          caster.name)
                            else:
                                # 获取所有敌方候选，筛选同row且排除主目标
                                from ...entities_v2.enums import Side as _Side
                                enemy_side_enum = _Side.ENEMY if caster.side == _Side.ALLY else _Side.ALLY
                                all_enemies = [u for u in battlefield.get_alive_units(enemy_side_enum)]
                                anchor_is_front = self.target_service._is_front_row(primary_target)
                                row_others = [u for u in all_enemies
                                              if self.target_service._is_front_row(u) == anchor_is_front
                                              and u.unit_id != primary_target.unit_id]
                                self._block_damage_targets[effect.target_type] = row_others
                                _log.info("[SKILL_EXEC] %s: enemy_row_others: primary=%s (%s row) -> %d others: %s",
                                          caster.name, primary_target.name,
                                          "FRONT" if anchor_is_front else "BACK",
                                          len(row_others), [t.name for t in row_others])
                        elif effect.target_type == "enemy_all_except_last":
                            tso = type('obj', (object,), {
                                'display_target_type': self._resolve_target_type("enemies"),
                                'display_target_range': self._resolve_target_range("enemies"),
                                'display_target_priority': self._current_skill_priority,
                            })()
                            all_targets = self.target_service.select_targets(tso, caster, battlefield)
                            exclude_ids = getattr(self, '_previous_damage_target_ids', set())
                            self._block_damage_targets[effect.target_type] = [
                                t for t in all_targets if t.unit_id not in exclude_ids
                            ]
                            _log.info("[SKILL_EXEC] %s: enemy_all_except_last: all=%d exclude=%s filtered=%d",
                                      caster.name, len(all_targets), exclude_ids,
                                      len(self._block_damage_targets[effect.target_type]))
                        elif effect.target_type == "enemy_back_center_single":
                            # 120163 いっぱいおしおき Block1: 後列中央の敵単体
                            from ...entities_v2.enums import Position as _PosBCS, Side as _SideBCS
                            enemy_side_enum = _SideBCS.ENEMY if caster.side == _SideBCS.ALLY else _SideBCS.ALLY
                            center_back_pos = (_PosBCS.ENEMY_CENTER_BACK if caster.side == _SideBCS.ALLY
                                               else _PosBCS.ALLY_CENTER_BACK)
                            center_back_enemies = [u for u in battlefield.get_alive_units(enemy_side_enum)
                                                   if u.position == center_back_pos]
                            self._block_damage_targets[effect.target_type] = center_back_enemies
                            _log.info("[SKILL_EXEC] %s: enemy_back_center_single -> %s",
                                      caster.name, [t.name for t in center_back_enemies])
                        elif effect.target_type == "enemy_all_exclude_primary":
                            # 120163 いっぱいおしおき Block2: その他の全ての敵（主目標除外）
                            primary_target = getattr(self, '_last_primary_target', None)
                            from ...entities_v2.enums import Side as _SideAEP
                            enemy_side_enum_aep = _SideAEP.ENEMY if caster.side == _SideAEP.ALLY else _SideAEP.ALLY
                            all_enemies_aep = [u for u in battlefield.get_alive_units(enemy_side_enum_aep)]
                            if primary_target and primary_target.is_alive:
                                filtered = [u for u in all_enemies_aep if u.unit_id != primary_target.unit_id]
                                self._block_damage_targets[effect.target_type] = filtered
                                _log.info("[SKILL_EXEC] %s: enemy_all_exclude_primary -> %d targets (excluded primary=%s): %s",
                                          caster.name, len(filtered), primary_target.name, [t.name for t in filtered])
                            else:
                                self._block_damage_targets[effect.target_type] = all_enemies_aep
                                _log.info("[SKILL_EXEC] %s: enemy_all_exclude_primary -> %d targets (no primary to exclude): %s",
                                          caster.name, len(all_enemies_aep), [t.name for t in all_enemies_aep])
                        elif effect.target_type == "adjacent_enemies":
                            # 基于主目标(enemy_single等)的位置选择邻接敌方单位
                            # 注意：必须在target_count>1分支之前检查，否则adjacent_enemies+target_count>1会被错误地用通用多目标逻辑处理
                            # 优先使用_block_damage_targets中的enemy_single类目标，其次使用_last_primary_target（跨block引用）
                            primary_target = None
                            # 优先：明确的 enemy_single 主目标键
                            for _pk in ("enemy_single", "enemy_single_furthest", "enemy_single_nearest"):
                                _pl = self._block_damage_targets.get(_pk)
                                if _pl:
                                    primary_target = _pl[0]
                                    break
                            # 通用回退：本block内首个「enemy_single*」单目标即为主目标
                            # （覆盖 enemy_single_highest_max_hp / enemy_single_highest_hp_ratio 等，
                            #   避免新增索敌类型时遗漏导致邻接目标退化为「最近敌人」而打错单位）
                            if primary_target is None:
                                for _pk, _pl in self._block_damage_targets.items():
                                    if _pk.startswith("enemy_single") and len(_pl) == 1:
                                        primary_target = _pl[0]
                                        break
                            if primary_target is None and hasattr(self, '_last_primary_target') and self._last_primary_target:
                                primary_target = self._last_primary_target
                                _log.info("[SKILL_EXEC] %s: adjacent_enemies using _last_primary_target=%s",
                                          caster.name, primary_target.name)
                            if primary_target:
                                adj_targets = self.target_service.get_adjacent_to_unit(
                                    primary_target, battlefield, caster
                                )
                            else:
                                target_skill_obj = type('obj', (object,), {
                                    'display_target_type': self._resolve_target_type(effect.target_type),
                                    'display_target_range': self._resolve_target_range(effect.target_type),
                                    'display_target_priority': self._current_skill_priority,
                                    'target_type_name': effect.target_type,
                                })()
                                adj_targets = self.target_service.select_targets(
                                    target_skill_obj, caster, battlefield
                                )
                            _adj_explicit_count = effect_flags_block.get('target_count', 0)
                            if _adj_explicit_count > 0:
                                self._block_damage_targets[effect.target_type] = adj_targets[:_adj_explicit_count]
                            else:
                                self._block_damage_targets[effect.target_type] = adj_targets
                            _log.info("[SKILL_EXEC] %s: adjacent_enemies target select: count=%d targets=%s",
                                      caster.name, len(self._block_damage_targets[effect.target_type]), [t.name for t in self._block_damage_targets[effect.target_type]])
                        elif effect.target_type == "adjacent_to_nearest_enemy":
                            # 基于"自身最近敌人"的位置选择邻接敌方单位（不同于adjacent_enemies基于攻击主目标）
                            # 注意：必须在target_count>1分支之前检查，原因同adjacent_enemies
                            # 先找到距离自身最近的敌方
                            from ...entities_v2.enums import Side
                            enemy_side = Side.ENEMY if caster.side == Side.ALLY else Side.ALLY
                            enemies = [u for u in battlefield.get_alive_units(enemy_side)]
                            if enemies:
                                nearest = self.target_service.get_nearest_enemy(caster, enemies)
                                if nearest:
                                    adj_targets = self.target_service.get_adjacent_to_unit(
                                        nearest, battlefield, caster
                                    )
                                else:
                                    adj_targets = []
                            else:
                                adj_targets = []
                            self._block_damage_targets[effect.target_type] = adj_targets[:target_count]
                            _log.info("[SKILL_EXEC] %s: adjacent_to_nearest_enemy target select: count=%d targets=%s",
                                      caster.name, target_count, [t.name for t in self._block_damage_targets[effect.target_type]])
                        elif effect.target_type == "enemy_single_random":
                            # ランダムな敵単体（102303 推測通り……だね♪110079 / コンクルージョン・ブラスト120169）
                            # 随机池 = 全体存活敌方（等概率）
                            # cache 优先：同一block内同target_type的后续effect复用首次随机结果
                            # （EX「5ヒット、さらに威力{威力2}で1ヒット」的第6hit与前5hit同一目标；
                            #   120169 的remove_ap/remove_pp复用damage的随机目标）
                            _cached_random = self._block_damage_targets.get(effect.target_type)
                            if not _cached_random:
                                import random as _random_mod
                                enemy_side = battlefield.enemy_team if caster.side == battlefield.friend_team[0].side else battlefield.friend_team
                                _rand_candidates = [u for u in enemy_side if u.is_alive]
                                _rand_best = _random_mod.choice(_rand_candidates) if _rand_candidates else None
                                self._block_damage_targets[effect.target_type] = [_rand_best] if _rand_best else []
                                _log.info("[SKILL_EXEC] %s: enemy_single_random select: %s (pool=%d)",
                                          caster.name, _rand_best.name if _rand_best else None, len(_rand_candidates))
                        elif target_count > 1 or effect_flags_block.get('lowest_hp_priority'):
                            enemy_side = battlefield.enemy_team if caster.side == battlefield.friend_team[0].side else battlefield.friend_team
                            enemies = [u for u in enemy_side if u.is_alive]
                            if effect_flags_block.get('lowest_hp_priority') and target_count > 1:
                                # lowest_hp_priority: 按残HP升序排序（如 AS2 120127「残HP少ない順」）
                                # 取前 target_count 个，而非按距离选 primary
                                # tiebreaker: 同HP时按位置距离（_get_sort_key，最近优先）
                                primary_skill_obj_for_dist = type('obj', (object,), {
                                    'display_target_type': self._resolve_target_type(effect.target_type),
                                    'display_target_range': 1,
                                    'display_target_priority': 0,
                                })()
                                primary_for_dist = self.target_service.select_targets(
                                    primary_skill_obj_for_dist, caster, battlefield
                                )
                                primary_for_dist = primary_for_dist[0] if primary_for_dist else caster
                                enemies.sort(key=lambda u: (u.current_hp, self._get_distance_key(primary_for_dist, u)))
                                self._block_damage_targets[effect.target_type] = enemies[:target_count]
                                _log.info("[SKILL_EXEC] %s: custom target select: lowest_hp_priority=True count=%d targets=%s",
                                          caster.name, target_count,
                                          [t.name for t in self._block_damage_targets[effect.target_type]])
                            elif effect_flags_block.get('lowest_hp_priority'):
                                # 按HP比例排序（最低优先），找到最低HP比例的敌方
                                enemies.sort(key=lambda u: u.current_hp / max(u.max_hp, 1))
                                lowest_hp_enemy = enemies[0] if enemies else None
                                if lowest_hp_enemy and effect.target_type == "enemy_row":
                                    # 根据最低HP比例敌方的位置确定横列（前排/后排）
                                    # 必须按最低HP单位的实际阵营选择位置集：
                                    # 敌方施法者（敌方PS/敌方EX）的目标是己方(ALLY)队伍，
                                    # 硬编码ENEMY位置会导致row_enemies为空（无法命中）
                                    from src.entities_v2.enums import Position as _Pos
                                    from src.entities_v2.enums import Side as _SideRow
                                    lowest_pos = lowest_hp_enemy.position
                                    _use_ally_set = (
                                        lowest_hp_enemy.side == _SideRow.ALLY
                                    )
                                    if _use_ally_set:
                                        _front_set = {_Pos.ALLY_LEFT_FRONT, _Pos.ALLY_CENTER_FRONT, _Pos.ALLY_RIGHT_FRONT}
                                        _back_set = {_Pos.ALLY_LEFT_BACK, _Pos.ALLY_CENTER_BACK, _Pos.ALLY_RIGHT_BACK}
                                    else:
                                        _front_set = {_Pos.ENEMY_LEFT_FRONT, _Pos.ENEMY_CENTER_FRONT, _Pos.ENEMY_RIGHT_FRONT}
                                        _back_set = {_Pos.ENEMY_LEFT_BACK, _Pos.ENEMY_CENTER_BACK, _Pos.ENEMY_RIGHT_BACK}
                                    # 判断是前排还是后排
                                    is_front = lowest_pos in _front_set
                                    row_positions = _front_set if is_front else _back_set
                                    row_enemies = [u for u in enemies if u.position in row_positions]
                                    self._block_damage_targets[effect.target_type] = row_enemies
                                    _log.info("[SKILL_EXEC] %s: custom target select: lowest_hp=%s (hp_pct=%.1f%%) row=%s targets=%s",
                                              caster.name, lowest_hp_enemy.name,
                                              lowest_hp_enemy.current_hp / max(lowest_hp_enemy.max_hp, 1) * 100,
                                              "front" if is_front else "back",
                                              [t.name for t in row_enemies])
                                elif lowest_hp_enemy and effect.target_type == "enemy_column":
                                    # 対象が含まれる敵前後列: 最低HP比例敌方所在纵列（前后2人）
                                    # （110076 チクっとするよ～？）
                                    # HP比例索敌精度: 截断万分之一 + 位置距离tiebreaker（project_rules HP比例精度规则）
                                    enemies.sort(key=lambda u: (
                                        int(u.current_hp / max(u.max_hp, 1) * 10000) / 10000,
                                        self.target_service._get_sort_key(caster, u)
                                    ))
                                    _lowest_col_enemy = enemies[0] if enemies else None
                                    if _lowest_col_enemy:
                                        _col_idx = self.target_service._get_column_index(_lowest_col_enemy)
                                        col_enemies = [u for u in enemies
                                                       if self.target_service._get_column_index(u) == _col_idx]
                                        self._block_damage_targets[effect.target_type] = col_enemies
                                        _log.info("[SKILL_EXEC] %s: custom target select: lowest_hp=%s (hp_pct=%.1f%%) column=%d targets=%s",
                                                  caster.name, _lowest_col_enemy.name,
                                                  _lowest_col_enemy.current_hp / max(_lowest_col_enemy.max_hp, 1) * 100,
                                                  _col_idx, [t.name for t in col_enemies])
                                    else:
                                        self._block_damage_targets[effect.target_type] = []
                                else:
                                    self._block_damage_targets[effect.target_type] = enemies[:target_count]
                                _log.info("[SKILL_EXEC] %s: custom target select: lowest_hp=%s count=%d targets=%s",
                                          caster.name, effect_flags_block.get('lowest_hp_priority'),
                                          target_count, [t.name for t in self._block_damage_targets[effect.target_type]])
                            else:
                                # target_count > 1 但没有 lowest_hp_priority
                                # front_priority: 前列優先（如 130161 PS1「前列優先で敵2体」）
                                # 排序: 前排(0) < 后排(1)，同排内按距施法者最近优先
                                if effect_flags_block.get('front_priority'):
                                    enemies.sort(key=lambda u: (
                                        1 if self.target_service._is_back_row(u) else 0,
                                        self.target_service._get_sort_key(caster, u)
                                    ))
                                    self._block_damage_targets[effect.target_type] = enemies[:target_count]
                                    _log.info("[SKILL_EXEC] %s: front_priority target select: count=%d targets=%s",
                                              caster.name, target_count,
                                              [t.name for t in self._block_damage_targets[effect.target_type]])
                                else:
                                    # 默认：先选主目标，再按距离选最近目标
                                    primary_skill_obj = type('obj', (object,), {
                                        'display_target_type': self._resolve_target_type(effect.target_type),
                                        'display_target_range': 1,
                                        'display_target_priority': self._current_skill_priority,
                                    })()
                                    primary_targets = self.target_service.select_targets(
                                        primary_skill_obj, caster, battlefield
                                    )
                                    primary = primary_targets[0] if primary_targets else None
                                    if primary:
                                        remaining = [u for u in enemies if u.unit_id != primary.unit_id]
                                        remaining.sort(key=lambda u: self._get_distance_key(primary, u))
                                        self._block_damage_targets[effect.target_type] = [primary] + remaining[:target_count - 1]
                                    else:
                                        self._block_damage_targets[effect.target_type] = enemies[:target_count]
                                    _log.info("[SKILL_EXEC] %s: multi-target select: target_count=%d targets=%s",
                                              caster.name, target_count,
                                              [t.name for t in self._block_damage_targets[effect.target_type]])
                        else:
                            # 默认索敌逻辑
                            # For highest_atk/highest_spd/furthest, get ALL candidates first then filter
                            if effect.target_type and (effect.target_type == "enemy_single_highest_atk" or effect.target_type == "enemy_single_highest_spd" or effect.target_type == "enemy_single_lowest_spd" or effect.target_type == "enemy_single_furthest" or effect.target_type == "enemy_single_highest_ep" or effect.target_type == "enemy_single_highest_hp_ratio" or effect.target_type == "enemy_single_highest_hp_ratio_en_priority" or effect.target_type == "enemy_single_highest_current_hp" or effect.target_type == "enemy_single_highest_max_hp" or effect.target_type == "enemy_single_highest_hp_ratio_back_priority" or effect.target_type == "enemy_single_lowest_hp_ratio" or effect.target_type == "enemy_single_lowest_max_hp" or effect.target_type == "enemy_single_highest_mark_count" or effect.target_type == "enemy_single_lowest_mark_count" or effect.target_type == "enemy_single_lowest_def" or effect.target_type == "enemy_single_lowest_hp" or effect.target_type == "enemy_single_highest_hp" or effect.target_type == "enemy_single_highest_crit_rate" or effect.target_type == "enemy_column_furthest" or effect.target_type == "enemy_column_mark_priority" or effect.target_type == "enemy_column_highest_atk" or effect.target_type == "enemy_column_highest_hp_ratio" or effect.target_type == "enemy_column_highest_damage_dealt" or effect.target_type == "enemy_column_lowest_mark_count"):
                                all_candidates_skill_obj = type('obj', (object,), {
                                    'display_target_type': self._resolve_target_type(effect.target_type),
                                    'display_target_range': self._resolve_target_range("enemies"),  # get all enemies
                                    'display_target_priority': self._current_skill_priority,
                                    'target_type_name': effect.target_type,
                                })()
                                all_candidates = self.target_service.select_targets(
                                    all_candidates_skill_obj, caster, battlefield
                                )
                                self._block_damage_targets[effect.target_type] = all_candidates
                                _log.info("[SKILL_EXEC] %s: highest_atk/highest_spd/furthest candidates=%d: %s",
                                          caster.name, len(all_candidates), [t.name for t in all_candidates])
                            else:
                                # 默认索敌逻辑
                                if target_count > 1:
                                    # target_count > 1时：先选主目标，再按距离选最近目标
                                    enemy_side = battlefield.enemy_team if caster.side == battlefield.friend_team[0].side else battlefield.friend_team
                                    enemies = [u for u in enemy_side if u.is_alive]
                                    primary_skill_obj = type('obj', (object,), {
                                        'display_target_type': self._resolve_target_type(effect.target_type),
                                        'display_target_range': 1,
                                        'display_target_priority': self._current_skill_priority,
                                    })()
                                    primary_targets = self.target_service.select_targets(
                                        primary_skill_obj, caster, battlefield
                                    )
                                    primary = primary_targets[0] if primary_targets else None
                                    if primary:
                                        remaining = [u for u in enemies if u.unit_id != primary.unit_id]
                                        remaining.sort(key=lambda u: self._get_distance_key(primary, u))
                                        self._block_damage_targets[effect.target_type] = [primary] + remaining[:target_count - 1]
                                    else:
                                        self._block_damage_targets[effect.target_type] = enemies[:target_count]
                                    _log.info("[SKILL_EXEC] %s: multi-target select: target_count=%d targets=%s",
                                              caster.name, target_count,
                                              [t.name for t in self._block_damage_targets[effect.target_type]])
                                else:
                                    target_skill_obj = type('obj', (object,), {
                                        'display_target_type': self._resolve_target_type(effect.target_type),
                                        'display_target_range': self._resolve_target_range(effect.target_type),
                                        'display_target_priority': self._current_skill_priority,
                                        'target_type_name': effect.target_type,
                                        'mark_priority': effect_flags_block.get('mark_priority'),
                                    })()
                                    # fewest_mark_priority: 从所有存活敌方中選択持有指定mark最少的单位
                                    _fewest_mark_pre = effect_flags_block.get('fewest_mark_priority')
                                    if _fewest_mark_pre and effect.target_type in ("enemy_single", "enemies", "enemy"):
                                        # 获取所有存活敌方候选
                                        enemy_side = battlefield.enemy_team if caster.side == battlefield.friend_team[0].side else battlefield.friend_team
                                        _all_candidates = [u for u in enemy_side if u.is_alive]
                                        _best = self.target_service.select_fewest_mark_target(
                                            caster, _all_candidates, _fewest_mark_pre
                                        )
                                        self._block_damage_targets[effect.target_type] = [_best] if _best else []
                                        _log.info("[SKILL_EXEC] %s: fewest_mark_priority='%s' pre-populate -> %s",
                                                  caster.name, _fewest_mark_pre,
                                                  [t.name for t in self._block_damage_targets[effect.target_type]])
                                    else:
                                        # mark_first_priority: 「X」状態の敵を優先し、敵単体に攻撃
                                        # （120165 トリアージ・スラスト）
                                        # 持有指定mark的敌人优先（其中距离最近优先），
                                        # 无持有者时回退最近敌人
                                        _mark_first_pre = effect_flags_block.get('mark_first_priority')
                                        if _mark_first_pre and effect.target_type in ("enemy_single", "enemies", "enemy"):
                                            enemy_side = battlefield.enemy_team if caster.side == battlefield.friend_team[0].side else battlefield.friend_team
                                            _all_candidates = [u for u in enemy_side if u.is_alive]
                                            _marked = [u for u in _all_candidates
                                                       if self.target_service._count_mark(u, _mark_first_pre) > 0]
                                            if _marked:
                                                _marked.sort(key=lambda u: self.target_service._get_sort_key(caster, u))
                                                _best = _marked[0]
                                            else:
                                                _sorted_all = sorted(_all_candidates,
                                                                     key=lambda u: self.target_service._get_sort_key(caster, u))
                                                _best = _sorted_all[0] if _sorted_all else None
                                            self._block_damage_targets[effect.target_type] = [_best] if _best else []
                                            _log.info("[SKILL_EXEC] %s: mark_first_priority='%s' pre-populate -> %s",
                                                      caster.name, _mark_first_pre,
                                                      [t.name for t in self._block_damage_targets[effect.target_type]])
                                        else:
                                            self._block_damage_targets[effect.target_type] = self.target_service.select_targets(
                                                target_skill_obj, caster, battlefield
                                            )

                    # Post-filter for highest_atk/highest_spd target types
                    # ステルス消費：特殊索敌类型的第一優先対象がステルス所持時、末尾に移動してステルス消費
                    # 注意: enemy_column_highest_atk / enemy_row_highest_atk は列/行選択フィルタで別途処理するため除外
                    dmg_targets = self._block_damage_targets.get(effect.target_type, [])
                    if effect.target_type and "highest_atk" in effect.target_type and "column_highest_atk" not in effect.target_type and "row_highest_atk" not in effect.target_type and dmg_targets:
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        best_atk = self.damage_service._calculate_final_stat(best, "attack") if self.damage_service else best.attack
                        _log.info("[SKILL_EXEC] %s: highest_atk filter -> %s (atk=%d)",
                                  caster.name, best.name, best_atk)
                    elif effect.target_type and "highest_spd" in effect.target_type and dmg_targets:
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: self.damage_service._calculate_final_stat(u, "speed") if self.damage_service else u.speed,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        best_spd = self.damage_service._calculate_final_stat(best, "speed") if self.damage_service else best.speed
                        _log.info("[SKILL_EXEC] %s: highest_spd filter -> %s (spd=%d)",
                                  caster.name, best.name, best_spd)
                    elif effect.target_type == "enemy_single_highest_crit_rate" and dmg_targets:
                        # 「最も会心率の高い敵単体」（152301 EX 110087
                        # 「滾らせてちょうだい！」）。会心率はbuff込みの即時値。
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (self.damage_service._calculate_crit_rate(u)
                                                if self.damage_service else u.crit_rate),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _best_crit = (self.damage_service._calculate_crit_rate(best)
                                      if self.damage_service else best.crit_rate)
                        _log.info("[SKILL_EXEC] %s: highest_crit_rate filter -> %s (crit=%.4f)",
                                  caster.name, best.name, _best_crit)
                    elif effect.target_type and "lowest_spd" in effect.target_type and dmg_targets:
                        best = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: self.damage_service._calculate_final_stat(u, "speed") if self.damage_service else u.speed,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        best_spd = self.damage_service._calculate_final_stat(best, "speed") if self.damage_service else best.speed
                        _log.info("[SKILL_EXEC] %s: lowest_spd filter -> %s (spd=%d)",
                                  caster.name, best.name, best_spd)
                    elif effect.target_type and "furthest" in effect.target_type and "column_furthest" not in effect.target_type and dmg_targets:
                        # 选择距施法者最远的敌方（基于列参考点的曼哈顿距离）
                        _furthest_key = (
                            (lambda u: self._get_farthest_seat_key(caster, u))
                            if effect_flags_block.get('furthest_seat_priority')
                            else (lambda u: self._get_farthest_key(caster.position, u))
                        )
                        best = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=_furthest_key,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: furthest filter -> %s",
                                  caster.name, best.name)
                    elif effect.target_type and "highest_ep" in effect.target_type and dmg_targets:
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: u.current_ep,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_ep filter -> %s (ep=%d)",
                                  caster.name, best.name, best.current_ep)
                    elif effect.target_type == "enemy_single_highest_hp_ratio_back_priority" and dmg_targets:
                        # 後列優先でHP割合最高：先从后排选HP百分比最高，后排没人则从前排选
                        back_targets = [u for u in dmg_targets if self.target_service._is_back_row(u)]
                        search_pool = back_targets if back_targets else dmg_targets
                        best = self.target_service.select_max_with_stealth(
                            search_pool,
                            key_func=lambda u: int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_hp_ratio_back_priority filter -> %s",
                                  caster.name, best.name)
                    elif effect.target_type == "enemy_single_highest_hp_ratio" and dmg_targets:
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                                -self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_hp_ratio filter -> %s",
                                  caster.name, best.name)
                    elif effect.target_type == "enemy_single_highest_hp_ratio_en_priority" and dmg_targets:
                        # ENタイプ(character_type=2)優先でHP割合最高（S7 サーヴェント 220463 ウェーブバッシュ）
                        # ENタイプの敵がいる場合はENタイプの中からHP割合最高、いなければ全体から選択
                        _en_pool = [u for u in dmg_targets if getattr(u, 'character_type', 0) == 2]
                        _hp_pool = _en_pool if _en_pool else dmg_targets
                        best = self.target_service.select_max_with_stealth(
                            _hp_pool,
                            key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                                -self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_hp_ratio_en_priority filter -> %s (en_pool=%d)",
                                  caster.name, best.name, len(_en_pool))
                    elif effect.target_type == "enemy_single_highest_current_hp" and dmg_targets:
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: u.current_hp,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_current_hp filter -> %s (hp=%d)",
                                  caster.name, best.name, best.current_hp)
                    elif effect.target_type == "enemy_single_highest_max_hp" and dmg_targets:
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: u.max_hp,
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_max_hp filter -> %s (max_hp=%d)",
                                  caster.name, best.name, best.max_hp)
                    elif effect.target_type == "enemy_single_lowest_max_hp" and dmg_targets:
                        best = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (u.max_hp, self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: lowest_max_hp filter -> %s (max_hp=%d)",
                                  caster.name, best.name, best.max_hp)
                    elif effect.target_type == "enemy_single_lowest_def" and dmg_targets:
                        # 防御力最低の敵単体（アブセンストリガー 130175）
                        best = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (self.damage_service._calculate_final_stat(u, "defense") if self.damage_service else u.defense,
                                                self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: lowest_def filter -> %s (def=%d)",
                                  caster.name, best.name if best else 'N/A',
                                  self.damage_service._calculate_final_stat(best, "defense") if best and self.damage_service else (best.defense if best else 0))
                    elif effect.target_type == "enemy_single_lowest_hp_ratio" and dmg_targets:
                        # 使用技能开始时的HP快照计算HP百分比，确保跨block比较的是同一时刻的HP
                        # 平局回退位置距离序（11.51 修订: 服务端实测该索敌家族无 SPD tie-break，
                        # 230495 系绝对值索敌错配，见数据修正记录）
                        pre_hp_snapshot = getattr(self, '_pre_skill_hp', {})
                        best = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (int((pre_hp_snapshot.get(u.unit_id, u.current_hp) / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                                self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: lowest_hp_ratio filter -> %s (using pre-skill HP)",
                                  caster.name, best.name)
                    # 11.51: 绝对值HP索敌 damage 路径（230495/130180/130092/120008/130017 数据修正后使用）
                    # pre-pop 缓存的是全体候选，这里过滤为单目标；同HP回退位置距离序
                    elif effect.target_type == "enemy_single_lowest_hp" and dmg_targets:
                        best = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (u.current_hp, self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: lowest_hp filter -> %s (hp=%d)",
                                  caster.name, best.name if best else 'N/A',
                                  best.current_hp if best else 0)
                    elif effect.target_type == "enemy_single_highest_hp" and dmg_targets:
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (u.current_hp, -self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_hp filter -> %s (hp=%d)",
                                  caster.name, best.name if best else 'N/A',
                                  best.current_hp if best else 0)
                    elif effect.target_type == "enemy_single_highest_mark_count" and dmg_targets:
                        # 按 mark 数量降序选取目标（mark_count 相同时按距离升序，最近优先）
                        # 用于 EX あわあわふー「最も「ほてり」を多く持っている敵を優先」
                        _hmc_mark_name = effect_flags_block.get('mark_name', '') if effect_flags_block else ''
                        def _count_mark(u):
                            # 层数按stack_count加总（兼容回忆卡count=N单实例与多次stackable实例）
                            cnt = sum(getattr(d, 'stack_count', 1) or 1 for d in u.debuffs
                                      if d.effect_type == SkillEffectType.MARK.value
                                      and getattr(d, 'name', '') == _hmc_mark_name)
                            cnt += sum(getattr(b, 'stack_count', 1) or 1 for b in u.buffs
                                       if b.effect_type == SkillEffectType.MARK.value
                                       and getattr(b, 'name', '') == _hmc_mark_name)
                            return cnt
                        best = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (_count_mark(u), -self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: highest_mark_count filter -> %s (mark_name='%s', count=%d)",
                                  caster.name, best.name if best else 'N/A', _hmc_mark_name,
                                  _count_mark(best) if best else 0)
                    elif effect.target_type == "enemy_single_lowest_mark_count" and dmg_targets:
                        # 按 mark 数量升序选取目标（mark_count 相同时按距离升序，最近优先）
                        # 用于 ネクサスエッジオーバーロード/トリプルカオスキャノン「「呼応」が最も少ない敵を優先」
                        _lmc_mark_name = effect_flags_block.get('mark_name', '') if effect_flags_block else ''
                        def _count_mark_min(u):
                            cnt = sum(getattr(d, 'stack_count', 1) or 1 for d in u.debuffs
                                      if d.effect_type == SkillEffectType.MARK.value
                                      and getattr(d, 'name', '') == _lmc_mark_name)
                            cnt += sum(getattr(b, 'stack_count', 1) or 1 for b in u.buffs
                                       if b.effect_type == SkillEffectType.MARK.value
                                       and getattr(b, 'name', '') == _lmc_mark_name)
                            return cnt
                        best = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (_count_mark_min(u), self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        dmg_targets = [best] if best else []
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: lowest_mark_count filter -> %s (mark_name='%s', count=%d)",
                                  caster.name, best.name if best else 'N/A', _lmc_mark_name,
                                  _count_mark_min(best) if best else 0)
                    elif effect.target_type == "enemy_column_furthest" and dmg_targets:
                        # 先找最远的敌方，然后选其所在的列（前后列/纵列）
                        # ステルス重定向应用于锚点选择
                        anchor = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: self._get_farthest_key(caster.position, u),
                            consume=True
                        )
                        if anchor is None:
                            anchor_col = -1
                            dmg_targets = []
                        else:
                            anchor_col = self.target_service._get_column_index(anchor)
                            dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: column_furthest filter -> col=%d targets=%s",
                                  caster.name, anchor_col, [t.name for t in dmg_targets])
                    elif effect.target_type == "enemy_column_mark_priority" and dmg_targets:
                        # 优先选择有标记的敌方所在列（前后列/纵列）
                        # 有标记时从标记单位中按默认索敌选最近，无标记时从所有敌方中选最近
                        # ステルス重定向应用于锚点选择
                        mark_name = effect_flags_block.get('mark_priority', 'サンタタグ')
                        marked_units = [u for u in dmg_targets if any(
                            getattr(b, 'name', '') == mark_name and getattr(b, 'effect_type', '').lower() == 'mark'
                            for b in ((u.buffs or []) + (u.debuffs or []))
                        )]
                        candidates = marked_units if marked_units else dmg_targets
                        anchor = self.target_service.select_min_with_stealth(
                            candidates,
                            key_func=lambda u: self._get_distance_key(caster, u),
                            consume=True
                        )
                        if anchor is None:
                            anchor_col = -1
                            dmg_targets = []
                        else:
                            anchor_col = self.target_service._get_column_index(anchor)
                            dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: column_mark_priority filter -> mark=%s found=%d col=%d targets=%s",
                                  caster.name, mark_name, len(marked_units), anchor_col, [t.name for t in dmg_targets])
                    elif effect.target_type == "enemy_column_lowest_mark_count" and dmg_targets:
                        # 优先选择指定mark数量最少的敌方所在列（前后列/纵列）
                        # 用于AS2 120122 容疑者を捕捉！「風紀」の数が最も少ない敵を優先
                        # mark数相同时按距离最近 tiebreak
                        mark_name = effect_flags_block.get('mark_priority', '風紀')
                        def _mark_count(u):
                            return sum(1 for b in ((u.buffs or []) + (u.debuffs or []))
                                      if getattr(b, 'name', '') == mark_name
                                      and getattr(b, 'effect_type', '').lower() == 'mark')
                        anchor = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (_mark_count(u), self._get_distance_key(caster, u)),
                            consume=True
                        )
                        if anchor is None:
                            anchor_col = -1
                            dmg_targets = []
                        else:
                            anchor_col = self.target_service._get_column_index(anchor)
                            dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: column_lowest_mark_count filter -> mark=%s col=%d targets=%s",
                                  caster.name, mark_name, anchor_col, [t.name for t in dmg_targets])
                    elif effect.target_type == "enemy_row_of_lowest_mark_count" and dmg_targets:
                        # 优先选择指定mark数量最少的敌方所在横一列
                        # 用于AS2 120177 軍靴の調べにすくめ！「「刻痕」が最も少ない敵を優先して敵横一列に攻撃」
                        # mark数相同时按距离最近 tiebreak
                        mark_name = effect_flags_block.get('mark_priority', '刻痕')
                        def _row_mark_count(u):
                            return sum(1 for b in ((u.buffs or []) + (u.debuffs or []))
                                      if getattr(b, 'name', '') == mark_name
                                      and getattr(b, 'effect_type', '').lower() == 'mark')
                        anchor = self.target_service.select_min_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (_row_mark_count(u), self._get_distance_key(caster, u)),
                            consume=True
                        )
                        if anchor is None:
                            dmg_targets = []
                        else:
                            _anchor_is_front = self.target_service._is_front_row(anchor)
                            dmg_targets = [u for u in dmg_targets
                                           if self.target_service._is_front_row(u) == _anchor_is_front]
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: row_lowest_mark_count filter -> mark=%s anchor=%s row=%s targets=%s",
                                  caster.name, mark_name,
                                  anchor.name if anchor else None,
                                  ("FRONT" if anchor and self.target_service._is_front_row(anchor) else "BACK"),
                                  [t.name for t in dmg_targets])
                    elif effect.target_type == "enemy_column_highest_atk" and dmg_targets:
                        # 先找攻击力最高的敌方，然后选其所在的列（前后列/纵列）
                        # ステルス重定向应用于锚点选择
                        anchor = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack,
                            consume=True
                        )
                        if anchor is None:
                            anchor_col = -1
                            dmg_targets = []
                        else:
                            anchor_col = self.target_service._get_column_index(anchor)
                            dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
                            # exclude_primary：「対象と同じ縦一列の**他の**敵単体」（220512 Block2）
                            _ef_flags = getattr(effect, 'flags', {}) or {}
                            if _ef_flags.get('exclude_primary'):
                                dmg_targets = [u for u in dmg_targets
                                               if u.unit_id != anchor.unit_id]
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: column_highest_atk filter -> col=%d targets=%s",
                                  caster.name, anchor_col, [t.name for t in dmg_targets])
                    elif effect.target_type == "enemy_column_highest_hp_ratio" and dmg_targets:
                        # 先找HP割合最高的敌方，然后选其所在的列（S7 サーヴェント 220462 ストリームブレイク）
                        _hp_en_priority = bool((getattr(effect, 'flags', {}) or {}).get('en_priority'))
                        anchor = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                                (1 if _hp_en_priority and getattr(u, 'character_type', 0) == 2 else 0),
                                                -self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        if anchor is None:
                            anchor_col = -1
                            dmg_targets = []
                        else:
                            anchor_col = self.target_service._get_column_index(anchor)
                            dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: column_highest_hp_ratio filter -> col=%d targets=%s",
                                  caster.name, anchor_col, [t.name for t in dmg_targets])
                    elif effect.target_type == "enemy_column_highest_damage_dealt" and dmg_targets:
                        # 先找累計与ダメージ(damage_dealt_total)最多的敌方，然后选其所在的列（120183）
                        anchor = self.target_service.select_max_with_stealth(
                            dmg_targets,
                            key_func=lambda u: (getattr(u, 'damage_dealt_total', 0) or 0,
                                                -self.target_service._get_sort_key(caster, u)),
                            consume=True
                        )
                        if anchor is None:
                            anchor_col = -1
                            dmg_targets = []
                        else:
                            anchor_col = self.target_service._get_column_index(anchor)
                            dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
                        self._block_damage_targets[effect.target_type] = dmg_targets
                        _log.info("[SKILL_EXEC] %s: column_highest_damage_dealt filter -> col=%d targets=%s",
                                  caster.name, anchor_col, [t.name for t in dmg_targets])

                    # 记录enemy_single的主目标，供后续block的adjacent_enemies/enemy_all_exclude_primary引用
                    if effect.target_type in ("enemy_single", "enemy_single_highest_atk",
                                              "enemy_back_center_single") and effect.target_type in self._block_damage_targets:
                        es_list = self._block_damage_targets[effect.target_type]
                        if es_list:
                            self._last_primary_target = es_list[0]
                            _log.info("[SKILL_EXEC] %s: recorded _last_primary_target=%s",
                                      caster.name, es_list[0].name)

                    # 记录enemy_row_highest_atk的主目标（最高ATK敵），供后续block的enemy_row_others引用
                    if effect.target_type == "enemy_row_highest_atk" and effect.target_type in self._block_damage_targets:
                        row_list = self._block_damage_targets[effect.target_type]
                        if row_list:
                            self._last_primary_target = max(row_list, key=lambda u: u.attack)
                            _log.info("[SKILL_EXEC] %s: recorded _last_primary_target (enemy_row_highest_atk)=%s (atk=%d)",
                                      caster.name, self._last_primary_target.name, self._last_primary_target.attack)

                    # 记录ally_single的主目标（如lowest_hp_priority的heal目标），供后续block引用
                    if effect.target_type == "ally_single" and effect_flags.get('lowest_hp_priority'):
                        if effect.target_type in self._block_damage_targets:
                            as_list = self._block_damage_targets[effect.target_type]
                            if as_list:
                                self._last_primary_target = as_list[0]
                                _log.info("[SKILL_EXEC] %s: recorded _last_primary_target (ally_single)=%s",
                                          caster.name, as_list[0].name)

            # 保存伤害前HP，用于target_hp_below条件（基于伤害前HP判定）
            for _tt_key, _dt_list in self._block_damage_targets.items():
                for _dt in _dt_list:
                    if _dt.unit_id not in self._pre_damage_hp:
                        self._pre_damage_hp[_dt.unit_id] = _dt.current_hp

            for effect in block.effects:
                has_kill_condition = False
                has_hp_threshold_cross = False
                if getattr(effect, 'condition', None) and isinstance(effect.condition, dict):
                    if effect.condition.get('type') == 'target_killed':
                        has_kill_condition = True
                    if effect.condition.get('type') == 'hp_threshold_cross':
                        has_hp_threshold_cross = True

                if has_kill_condition:
                    block_deferred.append(effect)
                    _log.info("[SKILL_EXEC] %s: deferring effect_type=%s (target_killed condition)",
                              caster.name, effect.effect_type)
                    continue

                # hp_threshold_cross条件的add_status效果延迟到附魔伤害结算后执行
                # 这样眩晕条件判断会基于攻击+附魔伤害后的最终HP
                if has_hp_threshold_cross and block_has_damage:
                    block_hp_threshold_deferred.append(effect)
                    _log.info("[SKILL_EXEC] %s: deferring effect_type=%s (hp_threshold_cross, after enchant)",
                              caster.name, effect.effect_type)
                    continue

                applied = self._apply_effect(caster, effect, battlefield)
                if applied:
                    result["effects_applied"].append(applied)
                    if "damage" in applied:
                        result["total_damage"] += applied["damage"]
                    # 附魔伤害+sub_unit伤害紧跟主伤害结算（绑定在一起）
                    # 主伤害全段miss时_enchant_skip标记会跳过附魔，确保miss不触发附魔
                    if applied.get("effect_type") in ("damage", "hp_ratio_damage", "damage_special"):
                        _dmg_targets = applied.get("targets", [])
                        if _dmg_targets:
                            _enchant_results = self._apply_block_enchant_damage(
                                caster, _dmg_targets, battlefield, result["total_damage"])
                            if _enchant_results:
                                for _er in _enchant_results:
                                    result["effects_applied"].append(_er)
                                    if _er.get("effect_type") == "damage":
                                        result["total_damage"] = _er["total_damage"]

            # Note: _block_damage_targets is NOT cleared here, so that subsequent blocks
            # in the same skill can reuse the cached targets (e.g., aura effects in block 3
            # should target the same unit as damage in block 2). It will be cleared after
            # all blocks are processed.

            # 附魔伤害已紧跟每个damage效果结算，此处执行延迟的hp_threshold_cross效果
            for effect in block_hp_threshold_deferred:
                _log.info("[SKILL_EXEC] %s: applying deferred hp_threshold_cross effect_type=%s (after enchant damage)",
                          caster.name, effect.effect_type)
                applied = self._apply_effect(caster, effect, battlefield)
                if applied:
                    result["effects_applied"].append(applied)
                    if "damage" in applied:
                        result["total_damage"] += applied["damage"]

            alive_after = set(u.unit_id for u in battlefield.get_all_units() if u.current_hp > 0)
            block_kills = alive_before - alive_after
            kills_occurred = kills_occurred or len(block_kills) > 0
            _log.info("[SKILL_EXEC] %s: block kills=%d, alive_before=%d alive_after=%d",
                      caster.name, len(block_kills), len(alive_before), len(alive_after))

            # 保存当前block的攻击目标，供后续block的target_survived条件使用
            if self._block_damage_targets:
                self._prev_block_damage_targets = dict(self._block_damage_targets)
                _log.info("[SKILL_EXEC] %s: saved _prev_block_damage_targets for next block: %s",
                          caster.name, {tt: [t.name for t in ts] for tt, ts in self._prev_block_damage_targets.items()})
                # 累积技能级别所有已攻击目标（用于跨block的attacked_targets target_type）
                for _dt_list in self._block_damage_targets.values():
                    for _dt in _dt_list:
                        if _dt.unit_id not in {u.unit_id for u in self._skill_all_attacked_targets} and _dt.is_alive:
                            self._skill_all_attacked_targets.append(_dt)
            # 保存当前block的heal/status目标，供后续block的heal_target_hp_below/status_target_hp_above条件使用
            if self._block_heal_targets:
                self._prev_block_heal_targets = dict(self._block_heal_targets)
            if self._block_status_targets:
                self._prev_block_status_targets = dict(self._block_status_targets)

            for effect in block_deferred:
                self._skill_kills = len(block_kills) > 0
                if not self._skill_kills:
                    _log.info("[SKILL_EXEC] %s: skipping deferred effect=%s (no kills in block)",
                              caster.name, effect.effect_type)
                    continue
                applied = self._apply_effect(caster, effect, battlefield)
                if applied:
                    result["effects_applied"].append(applied)
                    if "damage" in applied:
                        result["total_damage"] += applied["damage"]

        self._skill_kills = False

        # 执行延迟的on_crit块：在所有正常block执行完毕后、attack_limited cleanup之前执行
        # 这样追加伤害（如110002第6hit）能与主伤害共享同一技能内的debuff（如ふわとろのきもち的50%易伤）
        # 按target去重：同一目标多次暴击只处理一次，避免重复施加易伤/追加伤害
        if self._deferred_on_crit_targets:
            _seen_crit_targets = set()
            for entry in self._deferred_on_crit_targets:
                c, t, bf, eff = entry
                if t.unit_id in _seen_crit_targets:
                    continue
                _seen_crit_targets.add(t.unit_id)
                self._apply_on_crit_blocks(c, t, bf, eff)
            self._deferred_on_crit_targets.clear()

        # Attack-limited debuff cleanup: consumed once per skill execution (all blocks' hits affected)
        # Only consume if this skill has damage effects. Non-damage skills (e.g. PS buffs
        # triggered inline) should not consume attack_limited debuffs.
        # Note: total_damage may be 0 if all damage was absorbed by shield, but the
        # shield's attack_limited should still be consumed (the unit WAS attacked).
        # Collect units that were attacked in this skill
        # attacked_unit_ids: dict mapping unit_id -> attack_count
        #   - main damage targets: count=1 (per-skill)
        #   - damage_link linkers: count=hit_count (per-hit, 每hit算一次攻击)
        attacked_unit_ids = {}
        # Collect units that fully evaded all hits (attack_limited debuffs should NOT be consumed)
        fully_evaded_unit_ids = set()
        for applied in result.get("effects_applied", []):
            # hp_ratio_damage/damage_special 同样会触发盾吸收，需要消耗 attack_limited
            # （修复：技能210114「少しお行儀悪いですが……」用 hp_ratio_damage 打盾时未消耗盾次数，导致次数盾多抗一次伤害）
            if applied.get("effect_type") in ("damage", "hp_ratio_damage", "damage_special"):
                for t in applied.get("targets", []):
                    tid = t.get("target_id")
                    if tid:
                        # 主伤害目标：per-skill，attack_count=1
                        if tid not in attacked_unit_ids:
                            attacked_unit_ids[tid] = 1
                        # Check if this target fully evaded all hits
                        hit_evades = t.get("hit_evades", [])
                        if hit_evades and all(hit_evades):
                            fully_evaded_unit_ids.add(tid)
                            _log.info("[ATTACK_LIMITED] %s fully evaded, attack_limited debuffs will NOT be consumed", tid)
                # damage_link转送：per-hit结算，每hit算一次攻击消耗linker的attack_limited
                # 但不触发任何PS，仅影响attack_limited计数
                for lt in applied.get("damage_link_transfers", []):
                    linker_id = lt.get("linker_id")
                    hit_count = lt.get("hit_count", 1)
                    if linker_id:
                        attacked_unit_ids[linker_id] = attacked_unit_ids.get(linker_id, 0) + hit_count
                        _log.info("[ATTACK_LIMITED] %s added via damage_link transfer (hit_count=%d, attack_limited will be consumed %d times)",
                                  linker_id, hit_count, hit_count)
        if attacked_unit_ids:
            # Buffs with attack_limited on the caster should also be consumed
            # (e.g. 怒髪衝天's dmg_dealt_up only lasts for the current skill)
            caster_only_buff_cleanup = set()
            if caster and caster.is_alive:
                caster_only_buff_cleanup.add(caster.unit_id)
            for unit in battlefield.get_all_units():
                if not unit.is_alive:
                    continue
                # 获取该单位的攻击次数（主伤害=1, damage_link=N hits）
                # caster_only的单位attack_count=1（施法者自身的buff消耗）
                # 完全闪避的被攻击单位attack_count=1（guard等非shield buff仍需消耗一次）
                is_attacked = unit.unit_id in attacked_unit_ids
                is_caster_only = unit.unit_id in caster_only_buff_cleanup and not is_attacked
                is_fully_evaded = unit.unit_id in fully_evaded_unit_ids
                if is_attacked and not is_fully_evaded:
                    attack_count = attacked_unit_ids[unit.unit_id]
                elif is_caster_only:
                    attack_count = 1
                elif is_attacked and is_fully_evaded:
                    # 完全闪避但仍需消耗非shield类attack_limited buff（如guard）
                    attack_count = 1
                else:
                    continue

                # 按attack_count次循环消耗attack_limited（per-hit for damage_link linkers）
                for _ in range(attack_count):
                    # Debuffs on attacked units (dmg_taken_up etc.)
                    if is_attacked and unit.unit_id not in fully_evaded_unit_ids:
                        for debuff in list(unit.debuffs):
                            if debuff.attack_limited > 0 and debuff.buff_id not in self._debuffs_applied_this_skill:
                                # dmg_dealt_down should be consumed when the unit ATTACKS (not when attacked)
                                if debuff.effect_type in (SkillEffectType.DEALT_DAMAGE.value,):
                                    continue
                                # 属性限定的一次性受击修正只在对应伤害类型真正命中时扣次。
                                # 例：130126 的「下一次 EN 攻击被伤害增加」不能被纯物理招式消耗。
                                _limited_element = getattr(debuff, 'damage_element', 0) or 0
                                if _limited_element not in (0, 2 if getattr(caster, 'character_type', 1) == 2 else 1):
                                    _log.info("[ATTACK_LIMITED] %s: debuff %s SKIPPED (damage_element=%s, attack_element=%s)",
                                              unit.name, debuff.effect_type, _limited_element,
                                              2 if getattr(caster, 'character_type', 1) == 2 else 1)
                                    continue
                                debuff.attack_limited -= 1
                                _log.info("[ATTACK_LIMITED] %s: debuff %s attack_limited %d->%d",
                                          unit.name, debuff.effect_type, debuff.attack_limited + 1, debuff.attack_limited)
                                if debuff.attack_limited <= 0:
                                    unit.debuffs = [d for d in unit.debuffs if d.buff_id != debuff.buff_id]
                                    _log.info("[ATTACK_LIMITED] %s: debuff %s EXPIRED (attack_limited reached 0)", unit.name, debuff.effect_type)
                    # Attack-limited buff cleanup: on attacked units AND caster
                    # Shield buffs with attack_limited should ONLY be consumed when the unit is ATTACKED,
                    # not when the unit (as caster) attacks others.
                    if is_attacked or is_caster_only:
                        for buff in list(unit.buffs):
                            if buff.attack_limited > 0:
                                # 标记类buff（MARK）不参与通用的attack_limited消耗：
                                # 闘志等mark按「1行動ごとに1つずつ消滅」由aura_service的decay_per_action统一衰减，
                                # 不随施法者攻击/被攻击被整组清除（回忆卡400246的闘志曾因首攻被整体移除）
                                if buff.effect_type == SkillEffectType.MARK.value:
                                    _log.info("[ATTACK_LIMITED] %s: mark buff '%s' SKIPPED (marks decay by action, not attack_limited)",
                                              unit.name, getattr(buff, 'name', '?'))
                                    continue
                                # Shield buffs only consume attack_limited when actually attacked
                                # (not when the unit as caster attacks others, and not when fully evaded)
                                if buff.effect_type in ("shield", "Shield"):
                                    if not is_attacked or unit.unit_id in fully_evaded_unit_ids:
                                        continue
                                    buff.attack_limited -= 1
                                    _log.info("[ATTACK_LIMITED_SHIELD] %s: shield buff attack_limited %d->%d (per-skill)",
                                              unit.name, buff.attack_limited + 1, buff.attack_limited)
                                    if buff.attack_limited <= 0:
                                        shield_to_remove = getattr(buff, 'shield_amount', unit.shield)
                                        if shield_to_remove > 0 and unit.shield > 0:
                                            actual_remove = min(shield_to_remove, unit.shield)
                                            unit.shield -= actual_remove
                                            _log.info("[ATTACK_LIMITED_SHIELD] %s: shield buff expired, removing %d shield (remaining=%d)",
                                                      unit.name, actual_remove, unit.shield)
                                        shield_name = getattr(buff, 'name', '') or buff.effect_type
                                        unit.buffs = [b for b in unit.buffs if b.buff_id != buff.buff_id]
                                        _log.info("[ATTACK_LIMITED_SHIELD] %s: shield buff EXPIRED (attack_limited reached 0)", unit.name)
                                    continue
                                # Shield/ReceivedDamage buffs only consume attack_limited when actually attacked
                                # (not when the unit as caster attacks others)
                                if is_caster_only and buff.effect_type in (SkillEffectType.RECEIVED_DAMAGE.value,):
                                    continue
                                # Caster的attack_limited buff只消耗damage效果执行时已存在的buff
                                # 修复110010 ヴィヴァーチェ的dmg_dealt_up在damage后付与时被错误消耗的bug
                                # （"次の攻撃で与えるダメージ"应作用于次回技能，而非当次技能）
                                if is_caster_only and buff.buff_id not in self._caster_buffs_active_during_damage:
                                    _log.info("[ATTACK_LIMITED] %s: buff %s SKIPPED (applied after damage, reserved for next skill)",
                                              unit.name, buff.effect_type)
                                    continue
                                buff.attack_limited -= 1
                                _log.info("[ATTACK_LIMITED] %s: buff %s attack_limited %d->%d",
                                          unit.name, buff.effect_type, buff.attack_limited + 1, buff.attack_limited)
                                if buff.attack_limited <= 0:
                                    unit.buffs = [b for b in unit.buffs if b.buff_id != buff.buff_id]
                                    _log.info("[ATTACK_LIMITED] %s: buff %s EXPIRED (attack_limited reached 0)", unit.name, buff.effect_type)
                        # Attack-limited debuff cleanup on CASTER: dmg_dealt_down should be consumed
                        # when the caster attacks (performs an offensive action)
                        # 但「一次攻击」= 整个攻击周期（主伤害 + 子单位/附魔/追加伤害）：
                        # dealt_mult 必须真正参与过结算，buff 才算完整应用并消耗。
                        # 仅走 hp_ratio_damage 主伤害时该路径不乘 dealt_mult（见
                        # _apply_hp_ratio_damage），此时消耗会让「减伤未生效却白掉一层」
                        # （实机：120155 苦手なのはそこだね！ 攻击后仍应保留 220480 的
                        #  dmg_dealt_down，否则下一次攻击的子单位伤害少 20% 减伤）。
                        if is_caster_only and self._dealt_mult_applied_this_skill:
                            for debuff in list(unit.debuffs):
                                if debuff.attack_limited > 0 and debuff.buff_id not in self._debuffs_applied_this_skill:
                                    # dmg_dealt_down consumed when the unit attacks
                                    if debuff.effect_type in (SkillEffectType.DEALT_DAMAGE.value,):
                                        debuff.attack_limited -= 1
                                        _log.info("[ATTACK_LIMITED] %s: caster debuff %s attack_limited %d->%d (consumed on attack)",
                                                  unit.name, debuff.effect_type, debuff.attack_limited + 1, debuff.attack_limited)
                                        if debuff.attack_limited <= 0:
                                            unit.debuffs = [d for d in unit.debuffs if d.buff_id != debuff.buff_id]
                                            _log.info("[ATTACK_LIMITED] %s: caster debuff %s EXPIRED (attack_limited reached 0)", unit.name, debuff.effect_type)
                        elif is_caster_only:
                            _skipped_dealt = [d for d in unit.debuffs
                                              if d.attack_limited > 0
                                              and d.effect_type == SkillEffectType.DEALT_DAMAGE.value
                                              and d.buff_id not in self._debuffs_applied_this_skill]
                            if _skipped_dealt:
                                _log.info("[ATTACK_LIMITED] %s: caster debuff %s SKIPPED (dealt_mult not applied this attack, reserved)",
                                          unit.name, SkillEffectType.DEALT_DAMAGE.value)

        # 層数盾(layer shield): 1回の攻撃につき1层だけ消費する。
        # 「シールドは1回攻撃を受けると消滅する」を「多层时也仅掉1层、剩余层保留」で実装。
        # 完全闪避された場合は「攻撃を受けていない」ため消費しない（attack_limited と同口径）。
        if attacked_unit_ids:
            for unit in battlefield.get_all_units():
                if not unit.is_alive:
                    continue
                if unit.unit_id not in attacked_unit_ids:
                    continue
                if unit.unit_id in fully_evaded_unit_ids:
                    _log.info("[SHIELD_LAYER] %s fully evaded, shield layer will NOT be consumed", unit.name)
                    continue
                self._consume_one_shield_layer(unit)

        # 延迟阵亡判定：技能完整结算后，统一设置 is_alive=False
        if self._pending_deaths:
            _log.info("[SKILL_EXEC] %s: processing %d pending deaths", caster.name, len(self._pending_deaths))
            for unit in battlefield.get_all_units():
                if unit.unit_id in self._pending_deaths and unit.current_hp <= 0:
                    unit.is_alive = False
                    _log.info("[SKILL_EXEC] %s: %s is now dead (HP=%d/%d)", caster.name, unit.name, unit.current_hp, unit.max_hp)
            self._pending_deaths.clear()

        # 暴击触发：技能所有伤害结算完毕后，每技能仅触发一次PAWN_CAUSED_CRITICAL
        # defer_crit_triggers=True时，不立即执行，改为返回待执行列表
        # 由battle_flow_controller在_on_deaths_resolved（复活逻辑）之后执行
        # 确保战术演习中敌方复活后再触发暴击PS，避免对已死亡目标无效
        _log.info("[CRIT_TRIGGER] %s: pending_crit_triggers=%d, defer=%s",
                  caster.name, len(self._pending_crit_triggers), defer_crit_triggers)
        if self._pending_crit_triggers and self.trigger_service:
            if defer_crit_triggers:
                result["pending_crit_triggers"] = list(self._pending_crit_triggers)
                _log.info("[CRIT_TRIGGER] Deferring %d crit triggers to caller", len(self._pending_crit_triggers))
            else:
                if not self._recursion_guard:
                    self._recursion_guard = True
                    try:
                        for entry in self._pending_crit_triggers:
                            c, bf = entry[0], entry[1]
                            crit_count = entry[2] if len(entry) > 2 else 1
                            crit_tgt = entry[3] if len(entry) > 3 else None
                            # 一个技能内即使多hit暴击，PS也只触发1次
                            # 但crit_counter按暴击hit数累加（影响crit_count_mod条件判断）
                            crit_actions = self.trigger_service.trigger_pawn_caused_critical(c, bf, count=crit_count, crit_target=crit_tgt)
                            self._execute_trigger_actions_inline(crit_actions, bf, trigger_timing="pawn_caused_critical")
                    finally:
                        self._recursion_guard = False
        self._pending_crit_triggers = []

        _log.info("[SKILL_EXEC] %s: [%s] complete, total_dmg=%d, effects=%d",
                  caster.name, resolved.name, result["total_damage"], len(result["effects_applied"]))
        # 将on_crit块的效果结果添加到effects_applied中（用于叙事日志）
        if self._on_crit_effects:
            result["effects_applied"].extend(self._on_crit_effects)
            _log.info("[SKILL_EXEC] %s: added %d on_crit effects to results",
                      caster.name, len(self._on_crit_effects))
        result["success"] = True
        result["inline_ps_results"] = list(self._inline_ps_results)
        self._inline_ps_results.clear()
        # Clear cached damage targets after skill execution completes
        self._block_damage_targets = None
        self._prev_block_damage_targets = {}
        self._block_damage_total = {}
        self._current_block_id = 0
        # Clear newly created SubUnit IDs (they can attack from next turn)
        self._newly_created_sub_unit_ids.clear()
        # 清理EPHEMERAL_SKILL_END类型的buff（技能内临时效果，如破衝Lv11+暴击率提升）
        # 嵌套执行（PS被外层技能触发）时按归属过滤：只清本施法者赋予的 skill 级效果，
        # 避免内层 PS 结束时把外层技能刚施加的 buff 一并消耗掉（外层仍在使用中）。
        # 最外层（深度=1）行为不变（source_unit_id=None → 全清）。
        if self.aura_service:
            try:
                from src.entities_v2.enums import AuraUpdateTiming
                all_units = battlefield.get_all_units() if battlefield else []
                _nested = getattr(self, '_skill_exec_depth', 1) > 1
                _owner = caster.unit_id if _nested else None
                for unit in all_units:
                    self.aura_service._update_duration(
                        unit, [AuraUpdateTiming.EPHEMERAL_SKILL_END],
                        source_unit_id=_owner)
                    self.aura_service.check_expiration(unit, all_units)
            except (AttributeError, TypeError):
                pass
        return result

    # effect_type → _apply_xxx 方法名分发表（类级别常量）
    # 使用方法名字符串而非方法引用，因为类定义时方法尚未绑定
    # 注意：
    #   - reset_cooldown 签名特殊（无 battlefield 参数），不放入此表，在 _apply_effect 中单独处理
    #   - guard 同时存在于 _get_buff_types() 中，但需优先走 _apply_guard，
    #     因此本表（含 guard）的查找必须早于 buff/debuff 动态类型判断
    _EFFECT_DISPATCH = {
        "damage": "_apply_damage",
        "heal": "_apply_heal",
        "recover": "_apply_heal",
        "add_status": "_apply_add_status",
        "guard": "_apply_guard",
        "consume_hp": "_apply_consume_hp",
        "hp_ratio_damage": "_apply_hp_ratio_damage",
        "heal_link": "_apply_heal_link",
        "lifesteal": "_apply_lifesteal",
        "shield_from_damage": "_apply_shield_from_damage",
        "damage_special": "_apply_damage_special",
        "remove_debuff": "_apply_remove_debuff",
        "remove_all_buffs": "_apply_remove_all_buffs",
        "remove_all_debuffs": "_apply_remove_all_debuffs",
        "remove_buff": "_apply_remove_buff",
        "remove_buff_by_type": "_apply_remove_buff_by_type",
        "block_buff_by_type": "_apply_block_buff_by_type",
        "stealth": "_apply_stealth",
        "split_heal_by_damage": "_apply_split_heal_by_damage",
        "skill_power_down": "_apply_skill_power_down",
        "sub_unit": "_apply_sub_unit",
        "remove_mark": "_apply_remove_mark",
        "remove_shield": "_apply_remove_shield",
        "remove_sub_unit": "_apply_remove_sub_unit",
        "cover": "_apply_cover",
        "reflect_damage": "_apply_reflect_damage",
        "modify_pp": "_apply_modify_pp",
        "damage_link": "_apply_damage_link",
        "remove_damage_links": "_apply_remove_damage_links",
        # 110072 ミッドサマー・ラブ: 随机抽取目标
        "random_draw": "_apply_random_draw",
        # 130160 サマータイム・ロマンス: HP阈值减伤 buff
        "dmg_taken_down_threshold": "_apply_dmg_taken_down_threshold",
    }

    # server_script 类型直接跳过（无对应 handler）
    _SERVER_SCRIPT_TYPES = frozenset({"server_script_instant", "server_script_aura"})

    def _apply_effect(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """分发效果到对应服务"""
        etype = effect.effect_type
        _log.info("[EFFECT] %s: dispatching effect_type=%s value=%s hit_count=%s duration=%s",
                  caster.name, etype, getattr(effect, 'value', None),
                  getattr(effect, 'hit_count', None), getattr(effect, 'duration', None))

        # after_ps_received トリガー用: PS技能の非damage効果の対象を記録
        # damage型効果は含めない（「受けた」=buff/heal等の受動的効果と解釈）
        # 記録はPS技能実行終了後にbattle_flow_controllerが発火
        if self._current_skill_is_ps and etype not in (
            "damage", "hp_ratio_damage", "damage_special", "consume_hp",
            "lifesteal", "shield_from_damage",
        ):
            self._record_ps_received_targets_for_effect(caster, effect, battlefield)

        # level_min: 效果等级下限
        effect_flags = getattr(effect, 'flags', None) or {}
        level_min = effect_flags.get('level_min')
        if level_min is not None:
            skill_level = caster.skill_levels.get(self._current_skill_id, 1)
            if skill_level < level_min:
                _log.info("[SKILL_EXEC] %s: skipping effect %s (level %d < level_min %d)",
                          caster.name, etype, skill_level, level_min)
                return None
        # level_max: 效果等级上限（level > value 时跳过，与block级active_level_max语义一致）
        # （103303 助けてあげよっか？120174: L1-12/L13/L14/L15四段效果组合）
        level_max = effect_flags.get('level_max')
        if level_max is not None:
            skill_level = caster.skill_levels.get(self._current_skill_id, 1)
            if skill_level > level_max:
                _log.info("[SKILL_EXEC] %s: skipping effect %s (level %d > level_max %d)",
                          caster.name, etype, skill_level, level_max)
                return None

        # 混乱/幻惑过滤：仅允许伤害类效果和consume_hp执行，其他效果FAIL
        if getattr(caster, 'is_confused', False) or getattr(caster, 'is_genwaku', False):
            _CONFUSION_WHITELIST = {"damage", "hp_ratio_damage", "damage_special", "consume_hp"}
            if etype not in _CONFUSION_WHITELIST:
                _log.info("[RESTRICTED] %s: effect %s FAIL (confused/genwaku, only damage effects allowed)",
                          caster.name, etype)
                return None

        # server_script 类型直接跳过（无对应 handler）
        if etype in self._SERVER_SCRIPT_TYPES:
            _log.info("[EFFECT] %s: skipped server_script type=%s", caster.name, etype)
            return None

        # damage 效果特殊前置：记录执行前 caster 的 buff_ids
        # （用于 attack_limited 清理时区分前后付与；修复110010 ヴィヴァーチェ的
        #   dmg_dealt_up 在 damage 后付与时被错误消耗的 bug）
        # 三类攻击伤害都算「本次攻击」：hp_ratio_damage/damage_special 攻击同样应消耗
        # caster 的 attack_limited 增伤（如 120155/120124 的 "次の攻撃で与えるダメージ"）
        if etype in ATTACK_DAMAGE_EFFECT_TYPES:
            for _b in caster.buffs:
                self._caster_buffs_active_during_damage.add(_b.buff_id)

        # reset_cooldown 签名特殊（无 battlefield 参数），单独处理
        if etype == "reset_cooldown":
            return self._apply_reset_cooldown(caster, effect)

        # 静态字典分发
        # 注意：guard 同时存在于 _get_buff_types() 中，但需优先走 _apply_guard，
        #       因此 _EFFECT_DISPATCH（含 guard）的查找必须早于 buff/debuff 动态类型判断
        handler_name = self._EFFECT_DISPATCH.get(etype)
        if handler_name:
            return getattr(self, handler_name)(caster, effect, battlefield)

        # 动态类型集合：resource / buff / debuff
        # ダメージリンク系（damage_link / remove_damage_links）已在静态表中处理
        if etype in self._get_resource_types():
            return self._apply_resource(caster, effect, battlefield)
        if etype in self._get_buff_types():
            return self._apply_aura(caster, effect, battlefield, is_debuff=False)
        if etype in self._get_debuff_types():
            return self._apply_aura(caster, effect, battlefield, is_debuff=True)

        _log.info("[EFFECT] %s: unhandled effect_type=%s", caster.name, etype)
        return None

    def _record_ps_received_targets_for_effect(self, caster: UnitState, effect,
                                                battlefield: BattlefieldState) -> None:
        """PS技能の非damage効果の対象unitを_ps_received_targetsに記録(130040用)

        target_typeに応じて対象を予測し、casterと同陣営の対象(=味方)のみ記録。
        trigger_attacker/triggered_by等の特殊identifierも考慮。
        記録は発火時の重複排除のため、unit_idで管理。
        """
        try:
            tt = effect.target_type
            tid = getattr(effect, 'target_identifier', None)
            # self対象は確実
            if tt == "self":
                self._add_ps_received_target(caster)
                return
            # trigger_attacker identifier: 現在のAS攻撃者
            if tid == "trigger_attacker":
                ta = getattr(self, '_trigger_attacker', None)
                if ta and ta.is_alive:
                    self._add_ps_received_target(ta)
                return
            # triggered_by identifier: トリガー発火元(被攻撃者等)
            if tid == "triggered_by":
                tb = getattr(self, '_trigger_triggered_by', None)
                if tb and tb.is_alive:
                    self._add_ps_received_target(tb)
                return
            # nearest_ally identifier: 直近味方
            if tid == "nearest_ally":
                # _apply_aura内で実際に選定されるが、ここでは簡易予測(最も近い1体)
                from src.entities_v2.enums import Side as _SideNA2
                team = battlefield.friend_team if caster.side == _SideNA2.ALLY else battlefield.enemy_team
                candidates = [u for u in team if u.is_alive and u.unit_id != caster.unit_id]
                if candidates and self.target_service:
                    nearest = self.target_service.get_nearest_ally(caster, candidates)
                    if nearest:
                        self._add_ps_received_target(nearest)
                return
            # target_typeに基づく選定
            if not tt or tt == "unknown":
                return
            from src.entities_v2.enums import DisplayTargetRange
            tso = type('obj', (object,), {
                'display_target_type': self._resolve_target_type(tt),
                'display_target_range': self._resolve_target_range(tt),
                'display_target_priority': self._current_skill_priority,
                'target_type_name': tt,
            })()
            if self.target_service:
                targets = self.target_service.select_targets(tso, caster, battlefield)
                if targets:
                    for t in targets:
                        if t.is_alive:
                            self._add_ps_received_target(t)
        except Exception as _e:
            _log.info("[PS_RECEIVED_RECORD] %s: error recording targets for effect_type=%s: %s",
                      caster.name, getattr(effect, 'effect_type', '?'), _e)

    def _add_ps_received_target(self, unit: UnitState) -> None:
        """PS受け取り対象を追加(重複排除)"""
        if not unit or not unit.is_alive:
            return
        existing_ids = {u.unit_id for u in self._ps_received_targets}
        if unit.unit_id not in existing_ids:
            self._ps_received_targets.append(unit)

    def _apply_damage(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        if not self.damage_service or not self.target_service:
            _log.info("[DAMAGE_APPLY] %s: damage_service or target_service unavailable", caster.name)
            return None

        # P0-3 Phase 3: 目标选择 + 过滤独立为方法
        targets = self._apply_damage_select_and_filter_targets(caster, effect, battlefield)
        if targets is None:
            return None

        # is_using_cached: 目标是否来自 _block_damage_targets 缓存
        # 缓存目标可能是已死亡目标，需跳过 OVERKILL 分支（与原 _apply_damage_select_and_filter_targets 内部判断一致）
        _cached = getattr(self, '_block_damage_targets', None)
        if _cached is not None and isinstance(_cached, dict) and effect.target_type in _cached:
            is_using_cached = True
        elif _cached is not None and isinstance(_cached, list):
            is_using_cached = True
        else:
            is_using_cached = False

        # P0-3 Phase 3: BEFORE_ENEMY_AS_ATTACK/BEFORE_ANY_ATTACKED/BEFORE_AS_ATTACKED 三时机PS触发
        self._apply_damage_fire_before_attack_triggers(caster, targets, battlefield)

        # 捕获原始主目标（cover替换前），供after_as_attacked等触发器使用
        # 仅记录第一个damage效果的主目标，避免被后续block覆盖
        # 场景：敌方真AoE攻击时，デコイプロトコル cover了左前（原始主目标），
        # cover替换后 damaged_targets[0] 变为coverer，导致左前的after_as_attacked型PS（如捲土重来）不触发
        if getattr(self, '_original_primary_target', None) is None and targets:
            self._original_primary_target = targets[0]
            _log.info("[ORIGINAL_PRIMARY] %s: captured original primary target = %s (before cover)",
                      caster.name, targets[0].name)

        # 应用cover效果：检查是否有友方单位设置了cover_target，如果有则替换目标
        # 注意：此逻辑必须在每个damage效果中执行，因为不同damage效果有不同的目标列表
        # cover_target的设置发生在PS技能执行时（通过_apply_cover方法）
        if self._has_active_cover(battlefield):
            self._apply_cover_to_targets(caster, targets, battlefield)

        # effect_flags 在主方法中供后续 hp_scaling/cannot_crit/force_crit 等多处使用
        effect_flags = getattr(effect, 'flags', {}) or {}
        hp_scaling_flag = effect_flags.get('hp_scaling')
        hp_scaling_value, enemy_count_scaling_bonus = self._apply_damage_compute_scaling(
            caster, effect, effect_flags, battlefield, targets=targets
        )

        total_damage = 0
        # 盾/子单位吸收量累计：与ダメージ系转化效果（lifesteal/shield_from_damage/sub_unit_hp）的
        # 基数口径为「HP损失+盾吸收」（与 _apply_damage_process_damage_links 的 source_total_dmg 一致），
        # 打在盾上的伤害同样计入与えたダメージ
        total_shield_absorbed = 0
        targets_hit = []
        self._last_damage_hp_before = {}
        deferred_crit_actions = []
        # Track targets that were fully evaded (all hits missed)
        if not hasattr(self, '_block_evaded_targets'):
            self._block_evaded_targets = set()

        # P0-3 Phase 1: kenki_power_tag + ignore_condition 解析独立为方法
        # ignore_condition 改为 **per-target** 判定（多目标技能只对满足条件的目标穿防）：
        # 这里拿到的是未经条件裁剪的穿防/穿盾基数，具体裁剪在 per-target 循环里做。
        _ignore_def, _ignore_shld, _ignore_cond = self._apply_damage_resolve_kenki_and_ignore_cond(
            caster, effect, effect_flags, targets
        )

        # 注意：`hit_count_per_mark` **不在命中次数里展开**。
        # 曾按「1 + 目标身上刻痕数」改写 hit_count，导致伤害整体偏高。
        # 依据 dist/Izanami Lab/.../step_crit_console_tactical_20261019_180332.txt
        # （该版本伤害与实战完全吻合）：DMG_CALC 里 hits 只有 1 和 4，
        # hits=4 全部来自 レバッ！ 的 hit_count=4；「断罪の時だ！」用了 16 次全是 hits=1。
        # 该 flag 仍保留在 dmg_skill_obj 上供后续 reference 使用，但不参与命中展开。
        dmg_skill_obj = type('obj', (object,), {
            'power': effect.value or 100.0,
            'hit_count': effect.hit_count or 1,
            'element': caster.element,
            'ignore_defense': _ignore_def,
            'ignore_shield': _ignore_shld,
            'hp_scaling_bonus': hp_scaling_value + enemy_count_scaling_bonus,
            'cannot_crit': effect_flags.get('cannot_crit', False),
            'force_crit': effect_flags.get('force_crit', False) or self._check_force_crit_if_mark(caster, effect_flags),
            'bonus_crit_rate': 0.0,
            'skill_id': self._current_skill_id,
            'name': self._get_skill_name(self._current_skill_id),
            'hit_count_per_mark': effect_flags.get('hit_count_per_mark'),
            'base_value_source': getattr(effect, 'value_source', None)
                                 or effect_flags.get('value_source')
                                 or effect_flags.get('damage_base'),
        })()

        # 130105 PS1 整いサウナ: splash_to_adjacent enchant引用主攻击威力（「同威力」）
        self._current_main_damage_power = dmg_skill_obj.power

        # damage_base=consume_hp: 设置caster.last_consumed_hp供damage_service读取
        # _hp_consumed在_apply_consume_hp中赋值，本技能execute_skill开始时reset为0
        _dmg_base_src = (getattr(effect, 'value_source', None)
                         or effect_flags.get('value_source')
                         or effect_flags.get('damage_base'))
        if _dmg_base_src == 'consume_hp':
            caster.last_consumed_hp = getattr(self, '_hp_consumed', 0)
            _log.info("[DAMAGE_BASE_CONSUME_HP] %s: consume_hp base = %d",
                      caster.name, caster.last_consumed_hp)

        # P0-3 Phase 1: conditional_power_bonus + target_hp_below_crit 独立为方法
        bonus_crit_applied = self._apply_damage_apply_conditional_power_bonus(
            caster, effect, effect_flags, targets, dmg_skill_obj
        )

        # per-target hp_scaling.max_bonus_pct: 基于每个目标当前HP比例计算伤害加成
        # (S6 大雷 220367: max_bonus_pct=100, HP=100%时 +100%, HP=50%时 +50%)
        # 覆盖 dmg_skill_obj.hp_scaling_bonus (单次计算的全局值) 为 per-target 值
        # min_hp_pct: HP%下限锚点。默认0 → 旧行为（HP0%=+0%，HP100%=+max）。
        #   230550 残心晶撃「HP50%地点を最小値とし、対象のHPが多いほどダメージが+50%まで増加する」
        #   → min_hp_pct=50：HP<=50% は増傷0、HP100% で +max、50%~100% を線形補間
        _hp_scaling_per_target_max = 0.0
        _hp_scaling_min_pct = 0.0
        _hp_scaling_per_target_inverse = False
        if hp_scaling_flag and isinstance(hp_scaling_flag, dict):
            _hp_scaling_per_target_max = float(hp_scaling_flag.get('max_bonus_pct', 0) or 0)
            _hp_scaling_min_pct = float(hp_scaling_flag.get('min_hp_pct', 0) or 0)
            _hp_scaling_per_target_inverse = bool(
                hp_scaling_flag.get('inverse', False) or effect_flags.get('hp_scaling_inverse', False))

        # 准备per-target附魔处理：收集ENCHANT_DAMAGE/ADD_DAMAGE/SUB_UNIT/carried_debuff buffs
        # 并初始化 _per_target_enchant_cache（_apply_block_enchant_damage 读取此缓存）
        _sub_unit_buffs, _add_damage_buffs, _enchant_buffs, _carried_debuff_buffs = \
            self._prepare_enchant_buffs_for_damage_effect(caster)

        for target_idx, target in enumerate(targets):
            # 判断是否是cover伤害：该target index是cover替换的位置
            is_cover_damage = target_idx in getattr(self, '_cover_replaced_indices', set())

            # 重置目标最近受到的伤害计数（用于反撃系PS，如ストイックリコイル）
            # 注意：每个damage effect开始时重置，多effect技能仅追踪最后一个effect的伤害
            target.last_received_damage = 0

            # per-target hp_scaling: 覆盖全局 hp_scaling_bonus
            if _hp_scaling_per_target_max > 0:
                _tgt_hp_ratio = (target.current_hp / target.max_hp) if target.max_hp > 0 else 0
                # min_hp_pct 锚点：HP% 在 [min_pct, 100] 区间内线性映射到 [0, max]
                _tgt_hp_pct = _tgt_hp_ratio * 100.0
                if _hp_scaling_min_pct > 0:
                    _span = 100.0 - _hp_scaling_min_pct
                    _t = (_tgt_hp_pct - _hp_scaling_min_pct) / _span if _span > 0 else 1.0
                    _t = max(0.0, min(1.0, _t))
                else:
                    _t = max(0.0, min(1.0, _tgt_hp_ratio))
                # 220357 裂ノ双弾：対象のHPが少ないほど増傷（最大+100%）。
                # 正向 hp_scaling 是 HP越多越增伤；inverse 用 (1 - HP比例) 线性反转。
                # 每个目标用自己的、受击前HP比例，互不共用首目标值。
                if _hp_scaling_per_target_inverse:
                    _t = 1.0 - _t
                _per_target_bonus = _t * _hp_scaling_per_target_max
                dmg_skill_obj.hp_scaling_bonus = _per_target_bonus
                _log.info("[HP_SCALING_PER_TARGET] %s -> %s: hp=%.1f%% min=%.0f%% inverse=%s t=%.3f max_bonus=%.1f%% bonus=%.1f%%",
                          caster.name, target.name, _tgt_hp_pct, _hp_scaling_min_pct, _hp_scaling_per_target_inverse, _t,
                          _hp_scaling_per_target_max, _per_target_bonus)

            # per-target ignore_condition: 条件穿防/穿盾只对**满足条件的目标**生效
            # （历史 bug：只看 targets[0]，首目标命中属性条件时整组都穿防）
            if _ignore_cond is not None:
                _tgt_cond_met = self._ignore_condition_met(target, _ignore_cond)
                dmg_skill_obj.ignore_defense = _ignore_def if _tgt_cond_met else 0
                dmg_skill_obj.ignore_shield = _ignore_shld if _tgt_cond_met else 0
                _log.info("[DAMAGE_APPLY] %s: ignore_condition(%s) target=%s => %s (def=%s shld=%s)",
                          caster.name, _ignore_cond.get('type', ''), target.name, _tgt_cond_met,
                          dmg_skill_obj.ignore_defense, dmg_skill_obj.ignore_shield)
            else:
                dmg_skill_obj.ignore_defense = _ignore_def
                dmg_skill_obj.ignore_shield = _ignore_shld

            # hp_scaling_def_penetrate: HP比例穿甲（天崩）
            # 参考Pスラスト实现：添加临时def_down debuff，而非设置ignore_defense
            if effect_flags.get('hp_scaling_def_penetrate') and target:
                hp_ratio = target.current_hp / target.max_hp if target.max_hp > 0 else 0
                penetrate_pct = min(50.0, 50.0 * hp_ratio)
                # 添加临时def_down debuff（仅当次行动生效，施法者行动结束时由
                # process_source_maneuver_end递减为0并清理。duration=-1会被视为永续，故用1）
                temp_def_down = BuffState(
                    buff_id=f"hp_scaling_def_penetrate_{caster.unit_id}_{target.unit_id}",
                    name="HP比例穿甲",
                    effect_type=SkillEffectType.STATUS_DEFENSE.value,
                    value=penetrate_pct,
                    duration=1,
                    timing_type=AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value,
                    stack_count=1,
                    value_tag=0,  # percent (0=百分比, 1=固定值)
                    source_unit_id=caster.unit_id,
                    is_debuff=True,
                )
                target.debuffs.append(temp_def_down)
                _log.info("[HP_SCALING_DEF_PENETRATE] %s: target %s HP ratio=%.2f, def_down=%.1f%%",
                          caster.name, target.name, hp_ratio, penetrate_pct)

            # mark_count_def_penetrate: 目标持有指定mark（如「呼応」）时，
            # 每个mark临时降低目标防御X%（重複可・最大N個）后攻击（110078/120167/120168）
            # 参考 hp_scaling_def_penetrate：创建临时def_down debuff，
            # duration=1 + DURABLE_SOURCE_MANEUVER_END（施法者行动结束时清除）
            _mcdp = effect_flags.get('mark_count_def_penetrate')
            if _mcdp and target:
                if isinstance(_mcdp, dict):
                    _mcdp_mark_name = _mcdp.get('mark_name', '')
                    _mcdp_max_marks = int(_mcdp.get('max_marks', 10))
                    _mcdp_def_per_mark = _mcdp.get('def_per_mark')
                    _mcdp_def_per_mark_tag = _mcdp.get('def_per_mark_tag')
                else:
                    _mcdp_mark_name = effect_flags.get('mark_name', '')
                    _mcdp_max_marks = 10
                    _mcdp_def_per_mark = None
                    _mcdp_def_per_mark_tag = None
                if _mcdp_def_per_mark is None and _mcdp_def_per_mark_tag:
                    _mcdp_def_per_mark = self._resolve_tag_value_for_caster(caster, effect, _mcdp_def_per_mark_tag)
                if _mcdp_mark_name and _mcdp_def_per_mark is not None:
                    _mcdp_mark_count = sum(
                        1 for b in target.buffs
                        if b.effect_type == SkillEffectType.MARK.value
                        and getattr(b, 'name', '') == _mcdp_mark_name
                    )
                    _mcdp_mark_count += sum(
                        1 for d in target.debuffs
                        if d.effect_type == SkillEffectType.MARK.value
                        and getattr(d, 'name', '') == _mcdp_mark_name
                    )
                    _mcdp_effective = min(_mcdp_mark_count, _mcdp_max_marks) if _mcdp_max_marks > 0 else _mcdp_mark_count
                    _mcdp_def_down = float(_mcdp_def_per_mark) * _mcdp_effective
                    if _mcdp_def_down > 0:
                        temp_mcdp_def_down = BuffState(
                            buff_id=f"mark_count_def_penetrate_{caster.unit_id}_{target.unit_id}",
                            name="呼応降防",
                            effect_type=SkillEffectType.STATUS_DEFENSE.value,
                            value=_mcdp_def_down,
                            duration=1,
                            timing_type=AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value,
                            stack_count=1,
                            value_tag=0,  # percent
                            source_unit_id=caster.unit_id,
                            is_debuff=True,
                        )
                        target.debuffs.append(temp_mcdp_def_down)
                        _log.info("[MARK_COUNT_DEF_PENETRATE] %s: target %s mark '%s' count=%d (max=%d), def_down=%.1f%%",
                                  caster.name, target.name, _mcdp_mark_name,
                                  _mcdp_mark_count, _mcdp_max_marks, _mcdp_def_down)

            target_was_dead = not target.is_alive
            if target_was_dead and not is_using_cached:
                continue
            hp_before = target.current_hp
            self._last_damage_hp_before[target.unit_id] = hp_before

            # Guard: record attacker unit_id when guard buff is triggered by damage
            for buff in target.buffs:
                if buff.effect_type == SkillEffectType.GUARD.value and not buff.triggered_by_attacker:
                    buff.triggered_by_attacker = caster.unit_id
                    _log.info("[GUARD] %s: guard buff triggered by attacker %s, will expire when this skill ends",
                              target.name, caster.name)
            if target_was_dead:
                # P0-3 Phase 4: OVERKILL 分支独立为方法
                _overkill_actual = self._apply_damage_handle_overkill_target(
                    caster, target, dmg_skill_obj, is_cover_damage, battlefield,
                    targets_hit, _sub_unit_buffs, _add_damage_buffs,
                    _enchant_buffs, _carried_debuff_buffs)
                total_damage += _overkill_actual
                continue

            dmg_result = self.damage_service.calculate_damage(caster, target, dmg_skill_obj,
                                                                is_cover_damage=is_cover_damage,
                                                                on_crit_callback=self._make_on_crit_callback(caster, battlefield))
            # calculate_damage 内部乘入 dealt_mult → 本次攻击已消耗减伤乘区
            self._dealt_mult_applied_this_skill = True
            actual_damage = dmg_result.total_damage
            shield_absorbed = 0

            # P0-3 Phase 4: genwaku (幻惑) 分支独立为方法
            if self._apply_damage_handle_genwaku(
                caster, target, dmg_result, hp_before, actual_damage, battlefield,
                targets_hit, _sub_unit_buffs, _add_damage_buffs,
                _enchant_buffs, _carried_debuff_buffs):
                continue

            # P0-3 Phase 4: DMG_INVULNERABLE + freeze 独立为方法
            dmg_result, actual_damage = self._apply_damage_apply_invulnerable_and_freeze(
                target, dmg_result, actual_damage)

            # P0-3 Phase 4: 护盾+子单位吸收+最低1点伤害独立为方法
            # shield_penetration 在主方法中重新计算（方法13内部也有同样定义，但变量被封装）
            shield_penetration = 0
            if dmg_skill_obj.ignore_shield:
                shield_penetration = min(dmg_skill_obj.ignore_shield / 100.0, 1.0)
            actual_damage, shield_absorbed, sub_unit_absorbs = self._apply_damage_absorb_shields_and_subunits(
                caster, target, dmg_skill_obj, dmg_result, actual_damage, battlefield)
            total_shield_absorbed += shield_absorbed
            overflow = max(0, actual_damage - hp_before)

            # P0-3 Phase 4: HP扣减+计分+暴击延迟独立为方法
            actual_damage = self._apply_damage_apply_hp_loss_and_record_hit(
                caster, target, dmg_skill_obj, dmg_result, actual_damage,
                shield_absorbed, sub_unit_absorbs, hp_before, shield_penetration,
                overflow, battlefield, targets_hit, _sub_unit_buffs, _add_damage_buffs,
                _enchant_buffs, _carried_debuff_buffs, effect, deferred_crit_actions)
            total_damage += actual_damage

            # P0-3 Phase 4: cheat_death + pending_deaths + hit_limited消耗独立为方法
            self._apply_damage_handle_post_hit_target_effects(
                target, dmg_skill_obj, hp_before, actual_damage, shield_absorbed,
                effect_flags, targets_hit)

            # attack_limited shield buff: 技能结束后统一消耗（per-skill），不再per-block消耗
            # 原per-block逻辑会导致多block技能（如追加攻撃）重复消耗shield的attack_limited，
            # 使shield过早消失。改为per-skill: 1次技能=1次攻击消耗，符合绝大部分技能表现。

        # per-target附魔处理结束后，统一消耗hit_limited（1次攻击=1次消耗，而非1个目标=1次消耗）
        self._finalize_enchant_buffs_after_damage_effect(
            caster, _add_damage_buffs, _enchant_buffs, _carried_debuff_buffs)

        # P0-3 Phase 2: 施法者 hit_limited buff 消耗独立为方法
        # 消耗其他 hit_limited buff（跳过 ENCHANT/ADD_DAMAGE/EVADE/debuff_immune/DMG_INVULNERABLE/carried_debuff/attack_limited）
        self._apply_damage_consume_caster_hit_limited_buffs(
            caster, _add_damage_buffs, _enchant_buffs, _carried_debuff_buffs)

        # P0-3 Phase 2: damage_link 转送独立为方法
        total_damage, damage_link_transfers = self._apply_damage_process_damage_links(
            caster, effect_flags, targets_hit, battlefield, total_damage)

        # P0-3 Phase 2: reflect_damage 反射独立为方法
        reflect_transfers = self._apply_damage_process_reflect(caster, targets_hit, battlefield)

        # 与ダメージ系转化基数 = HP损失 + 盾/子单位吸收（打在盾上的伤害也计入）
        self._most_recent_damage += total_damage + total_shield_absorbed

        self._previous_damage_target_ids = set(t["target_id"] for t in targets_hit)

        # after_as_attacked触发器已移至battle_flow_controller.py中处理
        # 确保反击在AS技能所有伤害结束后才触发，而非每段伤害后触发

        # P0-3 Phase 2: 延迟暴击触发器收集独立为方法
        self._apply_damage_defer_crit_triggers(deferred_crit_actions)

        # 处理 damage effect 内嵌的 lifesteal flags（如 120159 夏のせいです AS2）
        # lifesteal 嵌在 damage flags 中而非独立 effect_type，需在 damage 完成后触发
        lifesteal_pct = effect_flags.get('lifesteal') if effect_flags else None
        lifesteal_result = None
        # 触发口径含盾吸收：打在盾上的伤害同样是与えたダメージ（与 _most_recent_damage 基数一致）
        if lifesteal_pct and (total_damage + total_shield_absorbed) > 0 and caster.is_alive:
            lifesteal_effect = type('obj', (object,), {
                'effect_type': 'lifesteal',
                'value': lifesteal_pct,
                'target_type': getattr(effect, 'target_type', None),
                'flags': {},
            })()
            lifesteal_result = self._apply_lifesteal(caster, lifesteal_effect, battlefield)

        return {
            "effect_type": "damage",
            "targets": targets_hit,
            "total_damage": total_damage,
            "damage": total_damage,
            "bonus_crit_applied": bonus_crit_applied,
            "damage_link_transfers": damage_link_transfers,
            "reflect_transfers": reflect_transfers,
            "lifesteal": lifesteal_result,
            "caster_hp": caster.current_hp,
            "caster_max_hp": caster.max_hp,
        }

    def _apply_damage_select_and_filter_targets(
        self, caster: UnitState, effect, battlefield: BattlefieldState
    ) -> Optional[List[UnitState]]:
        """选择并过滤 damage effect 的目标列表。

        涵盖原 _apply_damage L2724-L2870 逻辑：
        - 创建 target_skill_obj 用于 select_targets
        - 目标选择优先级：cached(_block_damage_targets) > debuff_applied_target(_primary_target)
          > trigger_attacker > fewest_mark_priority > 默认 select_targets
        - exclude_self 处理：debuff_applied_target 时从 _damaged_targets 中找非自身最近友方
        - 过滤：char_type_filter / element_filter
        - 扩展：expand_by_card（基于 card_buff 的 value 扩展目标数）
        - 条件过滤：hp_threshold_cross（HP穿越阈值）/ target_is_front_row / target_is_back_row

        Args:
            caster: 施法者
            effect: 技能效果对象
            battlefield: 战场状态

        Returns:
            目标列表；None 表示应 return None（条件过滤后无有效目标）
        """
        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': self._current_skill_priority,
            'target_type_name': effect.target_type,
        })()

        cached_targets = getattr(self, '_block_damage_targets', None)
        is_using_cached = False
        if cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
            targets = list(cached_targets[effect.target_type])
            is_using_cached = True
        elif cached_targets is not None and isinstance(cached_targets, list):
            targets = list(cached_targets)
            is_using_cached = True
        elif effect.target_type == "debuff_applied_target":
            # Use the primary_target from trigger context (e.g., PS2 attacking the knockout target)
            primary_target = getattr(self, '_primary_target', None)
            # 检查当前PS是否设置了exclude_self（如130125：remove_debuff应作用于被上debuff的友方而非自身）
            current_skill_id = getattr(self, '_current_skill_id', 0)
            parsed_skill = self.data_loader.get_parsed_skill_data(current_skill_id) if current_skill_id else None
            gc = parsed_skill.get('global_condition', {}) if parsed_skill else {}
            exclude_self = bool(gc.get('exclude_self', 0)) if gc else False
            if exclude_self:
                # exclude_self: 从触发上下文中找非自身的友方目标
                # 多个友方同时被上debuff时，选取距离自身最近的被上debuff的友方
                ctx_targets = getattr(self, '_damaged_targets', None) or []
                non_self_targets = [t for t in ctx_targets
                                     if t.unit_id != caster.unit_id and t.is_alive
                                     and t.side == caster.side]
                if non_self_targets:
                    nearest = self.target_service.get_nearest_ally(caster, non_self_targets)
                    if nearest:
                        primary_target = nearest
                        _log.info("[DAMAGE_APPLY] %s: debuff_applied_target exclude_self -> redirected to nearest %s",
                                  caster.name, primary_target.name)
            if primary_target and primary_target.is_alive:
                targets = [primary_target]
                _log.info("[DAMAGE_APPLY] %s: debuff_applied_target -> %s",
                          caster.name, primary_target.name)
            else:
                # primary_target 已死亡（如AS击杀目标）或不存在时，debuff 无有效施加对象，跳过
                # 不 fallback 到 select_targets，否则会错误施加给最近敌方（如技能「アーマー・ジャム」）
                targets = []
                _log.info("[DAMAGE_APPLY] %s: debuff_applied_target primary_target=%s alive=%s, skip (no fallback)",
                          caster.name,
                          primary_target.name if primary_target else None,
                          primary_target.is_alive if primary_target else None)
        else:
            # PS触发时通过_trigger_attacker定位攻击者（如掩撃反击攻击源）
            trigger_attacker = getattr(self, '_trigger_attacker', None)
            target_identifier = getattr(effect, 'target_identifier', None)
            if trigger_attacker and target_identifier == "trigger_attacker" and trigger_attacker.is_alive:
                targets = [trigger_attacker]
                _ta_flags = getattr(effect, 'flags', {}) or {}
                _ta_count = int(_ta_flags.get('target_count', 1) or 1)
                if _ta_count > 1:
                    _ta_others = [u for u in battlefield.get_all_units()
                                  if u.is_alive and u.side != caster.side
                                  and u.unit_id != trigger_attacker.unit_id]
                    _ta_others.sort(key=lambda u: self._get_distance_key(caster, u))
                    targets.extend(_ta_others[:max(0, _ta_count - 1)])
                _log.info("[DAMAGE_APPLY] %s: using trigger_attacker=%s as damage target",
                          caster.name, trigger_attacker.name)
            else:
                # fewest_mark_priority: 选择持有指定mark最少的敌方单位（如AS1「気品」循环）
                _eff_flags_early = getattr(effect, 'flags', None) or {}
                _fewest_mark = _eff_flags_early.get('fewest_mark_priority') if isinstance(_eff_flags_early, dict) else None
                if _fewest_mark and effect.target_type in ("enemy_single", "enemies", "enemy"):
                    # 先按正常逻辑选出候选目标（单目标），再从中按mark最少+距离最近选取
                    _candidates = self.target_service.select_targets(
                        target_skill_obj, caster, battlefield
                    )
                    if _candidates:
                        _best = self.target_service.select_fewest_mark_target(caster, _candidates, _fewest_mark)
                        targets = [_best] if _best else []
                        _log.info("[DAMAGE_APPLY] %s: fewest_mark_priority='%s' -> %s",
                                  caster.name, _fewest_mark,
                                  targets[0].name if targets else "none")
                    else:
                        targets = []
                else:
                    targets = self.target_service.select_targets(
                        target_skill_obj, caster, battlefield
                    )

        char_type_filter = getattr(self, '_target_char_type_filter', None)
        if char_type_filter is not None:
            if isinstance(char_type_filter, int):
                char_type_filter = [char_type_filter]
            targets = [t for t in targets if getattr(t, 'character_type', 0) in char_type_filter]
            _log.info("[DAMAGE_APPLY] %s: char_type filter=%s, filtered targets=%d",
                      caster.name, char_type_filter, len(targets))

        element_filter = getattr(self, '_target_element_filter', None)
        if element_filter is not None:
            targets = [t for t in targets if getattr(t, 'element', 0) == element_filter]
            _log.info("[DAMAGE_APPLY] %s: element filter=%d, filtered targets=%d",
                      caster.name, element_filter, len(targets))

        effect_flags = getattr(effect, 'flags', {}) or {}
        if effect_flags.get('expand_by_card'):
            card_buffs = [b for b in caster.buffs if b.effect_type in ("card_buff", "CardBuff")]
            if card_buffs:
                card_val = max(b.value for b in card_buffs)
                _log.info("[DAMAGE_APPLY] %s: card_buff detected, expanding targets from %d to %d",
                          caster.name, len(targets), card_val + 1)
                if len(targets) == 1 and card_val >= 1:
                    enemy_team = battlefield.enemy_team if caster.side == battlefield.friend_team[0].side else battlefield.friend_team
                    alive_enemies = [u for u in enemy_team if u.is_alive and u.unit_id != targets[0].unit_id]
                    alive_enemies.sort(key=lambda u: u.max_hp, reverse=True)
                    extra_count = min(card_val, len(alive_enemies))
                    targets.extend(alive_enemies[:extra_count])

        _log.info("[DAMAGE_APPLY] %s: power=%.1f hits=%d targets=%d ignore_def=%s ignore_shield=%s",
                  caster.name, effect.value or 100.0, effect.hit_count or 1, len(targets),
                  effect.ignore_defense, effect.ignore_shield)

        # hp_threshold_cross条件检查：damage效果中的HP穿越阈值判定
        effect_condition = getattr(effect, 'condition', None)
        if effect_condition and isinstance(effect_condition, dict) and effect_condition.get('type') == 'hp_threshold_cross':
            threshold = effect_condition.get('value', 70)
            # 检查每个目标是否满足穿越条件（伤害前HP > 阈值 且 伤害后HP <= 阈值）
            valid_targets = []
            for t in targets:
                hp_before = self._last_damage_hp_before.get(t.unit_id, t.current_hp)
                threshold_hp = int(t.max_hp * threshold / 100)
                if hp_before > threshold_hp and t.current_hp <= threshold_hp:
                    valid_targets.append(t)
                else:
                    _log.info("[DAMAGE_APPLY] %s -> %s: SKIPPED (hp_threshold_cross: hp_before=%d > %d=%d hp_after=%d <= %d)",
                              caster.name, t.name, hp_before, threshold_hp, threshold_hp, t.current_hp, threshold_hp)
            if not valid_targets:
                _log.info("[DAMAGE_APPLY] %s: hp_threshold_cross - no valid targets, skipping entire damage effect", caster.name)
                return None
            targets = valid_targets

        # target_is_front_row / target_is_back_row 条件过滤：按目标前后排过滤
        if effect_condition and isinstance(effect_condition, dict):
            _pos_cond_type = effect_condition.get('type')
            if _pos_cond_type in ('target_is_front_row', 'target_is_back_row'):
                _row_keyword = 'FRONT' if _pos_cond_type == 'target_is_front_row' else 'BACK'
                _filtered = []
                for t in targets:
                    _pos_name = t.position.name if hasattr(t, 'position') else ''
                    if _row_keyword in _pos_name:
                        _filtered.append(t)
                    else:
                        _log.info("[DAMAGE_APPLY] %s -> %s: SKIPPED (condition %s not met, pos=%s)",
                                  caster.name, t.name, _pos_cond_type, _pos_name)
                if not _filtered:
                    _log.info("[DAMAGE_APPLY] %s: %s - no valid targets, skipping damage effect",
                              caster.name, _pos_cond_type)
                    return None
                targets = _filtered

        return targets

    def _is_block_definitely_skipped(self, caster: UnitState, block_condition, skill_id: int) -> bool:
        """判定block是否必然被条件跳过（保守：仅对确定性条件类型判定）。

        确定性类型：has_mark_at_start / lacks_mark_at_start / self_has_mark /
        self_lacks_mark（技能执行前快照=实时）/ active_level_min / active_level_max /
        prev_target_element_advantage（预扫描阶段前一block伤害目标=首个damage block
        主目标，已可确定）/ and组合（任一子条件确定失败即跳过）。
        其余条件（target_*/随机分支/HP阈值等）返回False（视为可能执行，保持既有行为）。

        用途：预扫描（cover候选/非伤害敌方目标）与before_as_attacked提前触发判定，
        避免"条件不满足、不会执行的block"的索敌目标被计入触发上下文
        （如220470 パーフェクトオーダー盾分支不应以被跳过的伤害块目标触发代助一避）。
        """
        if not block_condition or not isinstance(block_condition, dict):
            return False
        cond_type = block_condition.get('type')
        if cond_type == 'has_mark_at_start':
            return getattr(self, '_marks_at_start', {}).get(block_condition.get('mark_name', ''), 0) <= 0
        if cond_type == 'lacks_mark_at_start':
            return getattr(self, '_marks_at_start', {}).get(block_condition.get('mark_name', ''), 0) > 0
        if cond_type in ('self_has_mark', 'self_lacks_mark'):
            mark_name = block_condition.get('mark_name', '')
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                for b in caster.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                for d in caster.debuffs
            )
            return has_mark if cond_type == 'self_lacks_mark' else not has_mark
        if cond_type == 'active_level_min':
            return caster.skill_levels.get(skill_id, 1) < block_condition.get('value', 0)
        if cond_type == 'active_level_max':
            return caster.skill_levels.get(skill_id, 1) > block_condition.get('value', 0)
        if cond_type == 'prev_target_element_advantage':
            # 前一block伤害目标在预扫描阶段已可确定：首个damage block主目标
            # （self._prescan_primary_target由cover候选预扫描同步，见execute_skill）。
            # 判定逻辑必须与执行期分支（~L1528）保持一致；无预扫描主目标时
            # 保守返回False（视为可能执行）。
            _adv_pt = getattr(self, '_prescan_primary_target', None)
            if _adv_pt is None:
                return False
            # 执行期分支（~L1607）と同じく双属性を含む克制判定を使う
            return not self._is_element_advantage_vs(caster, _adv_pt)
        if cond_type == 'and':
            return any(
                self._is_block_definitely_skipped(caster, sub, skill_id)
                for sub in (block_condition.get('conditions') or [])
                if isinstance(sub, dict)
            )
        return False

    def _apply_damage_fire_before_attack_triggers(
        self, caster: UnitState, targets: List[UnitState], battlefield: BattlefieldState) -> None:
        """触发 BEFORE_ENEMY_AS_ATTACK / BEFORE_ANY_ATTACKED / BEFORE_AS_ATTACKED 三时机PS。

        涵盖原 _apply_damage L2872-L2980 逻辑：
        - 仅当 trigger_service 可用 + 无递归保护 + _before_attack_triggers_fired=False 时执行
        - 收集 damage_targets（pre_scanned > _block_damage_targets > targets）
        - 扩展 all_block_targets（合并非伤害敌方效果目标，使触发器条件能检查全部敌方效果目标）
        - 三时机触发器调用 + simultaneous_limit 跨timing互斥（仅速度最快者触发）
        - PP不足的 simultaneous_limit PS 不参与跨timing速度竞争

        副作用：
        - 修改 self._current_attack_targets（damage-only 目标列表）
        - 修改 self._before_attack_triggers_fired（设为 True，同一技能内只触发一次）
        - 修改 self._recursion_guard（执行期间设为 True）

        Args:
            caster: 施法者
            targets: 当前 damage effect 的目标列表（用于 damage_targets 默认值）
            battlefield: 战场状态
        """
        if self.trigger_service and not self._recursion_guard and not self._before_attack_triggers_fired:
            self._recursion_guard = True
            self._before_attack_triggers_fired = True  # 同一技能内只触发一次
            # 每一次新的攻击实例都有独立的防守 simultaneous_limit 名额。
            # 230349 的追击补刀所占用的是上一次攻击窗口的额度；随后触发的
            # 130153 是新的攻击，不能让旧额度阻止 230037 替队友代受。
            # 嵌套的当前攻击内部仍共享本额度（双护卫只一位付费）；返回外层恢复。
            _outer_sl_quota = getattr(self.trigger_service, '_simultaneous_limit_triggered_in_phase', False)
            self.trigger_service._simultaneous_limit_triggered_in_phase = False
            try:
                # 收集所有攻击目标（跨damage效果/block）
                # 确保before_attack触发器能检查到技能的所有攻击目标，
                # 而非仅当前damage效果的目标（如enemy_single不含adjacent_enemies的目标）
                # 优先使用预扫描的cover候选（包含所有block的攻击目标，在技能执行前已扫描完成）
                pre_scanned = getattr(self, '_pre_scanned_cover_candidates', None)
                _ps_primary = getattr(self, '_primary_target', None)
                _ps_override_targets = (
                    getattr(self, '_current_skill_is_ps', False)
                    and _ps_primary is not None
                    and any(t.unit_id == _ps_primary.unit_id for t in targets)
                )
                if _ps_override_targets:
                    # 追击/受击后PS的真实伤害目标是触发上下文的 _primary_target；
                    # 预扫描按普通 enemy_single 选出的候选不一定是本次实际目标。
                    # 通知目标必须与实际结算目标一致，否则自保PS会扣错队友PP（R8）。
                    damage_targets = list(targets)
                elif pre_scanned:
                    damage_targets = [u for u in pre_scanned if u.is_alive]
                else:
                    damage_targets = targets  # 默认使用当前damage效果的目标
                    bdt = getattr(self, '_block_damage_targets', None)
                    if bdt and isinstance(bdt, dict):
                        seen_ids = set()
                        damage_targets = []
                        for units in bdt.values():
                            for u in units:
                                if u.unit_id not in seen_ids and u.is_alive:
                                    seen_ids.add(u.unit_id)
                                    damage_targets.append(u)
                        if not damage_targets:
                            damage_targets = targets
                # cover候选保持damage-only（cover只保护被伤害的友方）
                self._current_attack_targets = list(damage_targets)
                # 伤害+效果技能：将非伤害敌方效果目标（如spd_down的enemy_all目标）合并到
                # all_block_targets，使before_any_attacked/before_as_attacked等触发器的
                # target_is_self/target_is_front_ally等条件能检查到全部敌方效果目标。
                # 纯效果技能（无damage）不会执行到此分支，因此不会误触发guard/evasion PS。
                # cover PS使用_pre_scanned_cover_candidates（damage-only）选择cover目标，
                # 不受all_block_targets扩展影响。
                all_block_targets = list(damage_targets)
                _nd_targets = getattr(self, '_pre_scanned_non_damage_enemy_targets', [])
                if _nd_targets:
                    _seen_bt_ids = set(u.unit_id for u in all_block_targets)
                    for _nd_u in _nd_targets:
                        if _nd_u.unit_id not in _seen_bt_ids and _nd_u.is_alive:
                            _seen_bt_ids.add(_nd_u.unit_id)
                            all_block_targets.append(_nd_u)
                    if len(all_block_targets) > len(damage_targets):
                        _log.info("[TRIGGER_TARGETS] %s: expanded all_block_targets from %d to %d (incl non-damage enemy targets: %s)",
                                  caster.name, len(damage_targets), len(all_block_targets),
                                  [u.name for u in all_block_targets if u.unit_id not in set(x.unit_id for x in damage_targets)])
                # 同時発動制限（跨timing）：敌方AoE攻击时，before_enemy_as_attack /
                # before_any_attacked / before_as_attacked 三个时机在游戏逻辑上是同一时机，
                # simultaneous_limit PS 应跨timing比较所属单位速度，仅速度最快者触发。
                # 原有 _process_candidates 仅在单个timing内过滤，导致代助一避和デコイプロトコル
                # 分属不同timing时可同时发动。此处先收集三个timing的所有actions，找出最快的
                # simultaneous_limit PS（priority最低=速度最快），过滤掉较慢的，再按原顺序执行。
                before_enemy_actions = self.trigger_service.trigger_before_enemy_as_attack(caster, self._current_skill_id, all_block_targets, battlefield)
                before_any_actions = self.trigger_service.trigger_before_any_attacked(all_block_targets, battlefield, attacker=caster)
                before_as_actions = self.trigger_service.trigger_before_as_attacked(all_block_targets, battlefield, attacker=caster, skill_id=self._current_skill_id)

                # 收集所有 simultaneous_limit PS，找出最快的（priority最低=速度最快）
                # PP不足的simultaneous_limit PS不参与竞争（避免PP不足的PS因速度更快而胜出，
                # 导致实际可触发的PS被淘汰，如代助一避PP不足时デコイプロトコル应能触发）
                _best_sl_key = None
                _best_sl_priority = None
                for _timing_actions in (before_enemy_actions, before_any_actions, before_as_actions):
                    for _act in _timing_actions:
                        _parsed_sl = self.data_loader.get_parsed_skill_data(_act.skill_id) if self.data_loader else None
                        if _parsed_sl and _parsed_sl.get('simultaneous_limit'):
                            # PP不足的simultaneous_limit PS跳过（不参与速度竞争）
                            _sl_meta = self.data_loader.get_skill_by_id(_act.skill_id) if self.data_loader else None
                            _sl_cost = getattr(_sl_meta, 'resource_cost', 0) if _sl_meta else 0
                            _sl_owner = _act.instance.owner if hasattr(_act, 'instance') and _act.instance else None
                            if _sl_cost and _sl_cost > 0 and _sl_owner is not None and _sl_owner.current_pp < _sl_cost:
                                _log.info("[SIMULTANEOUS_LIMIT_CROSS_PP] %s PS[%s](id=%d) insufficient PP: %d < %d, excluded from cross-timing competition",
                                          _sl_owner.name, _sl_meta.name if _sl_meta else "?",
                                          _act.skill_id, _sl_owner.current_pp, _sl_cost)
                                continue
                            _prio = _act.instance.priority if hasattr(_act, 'instance') and _act.instance else 0
                            if _best_sl_priority is None or _prio < _best_sl_priority:
                                _best_sl_priority = _prio
                                _best_sl_key = (_act.skill_id, _act.owner_id)

                # 过滤掉较慢的 simultaneous_limit PS（仅保留最快的那一个）
                if _best_sl_key is not None:
                    _best_name = "?"
                    for _timing_actions in (before_enemy_actions, before_any_actions, before_as_actions):
                        for _act in _timing_actions:
                            if (_act.skill_id, _act.owner_id) == _best_sl_key:
                                _best_name = _act.instance.owner.name if hasattr(_act, 'instance') and _act.instance else "?"
                                break
                    _log.info("[SIMULTANEOUS_LIMIT_CROSS] fastest: %s PS[%d] (priority=%s), dropping slower simultaneous_limit PS",
                              _best_name, _best_sl_key[0], _best_sl_priority)
                    def _drop_slower(actions, timing_name):
                        _filtered = []
                        for _act in actions:
                            _parsed_sl = self.data_loader.get_parsed_skill_data(_act.skill_id) if self.data_loader else None
                            if _parsed_sl and _parsed_sl.get('simultaneous_limit'):
                                if (_act.skill_id, _act.owner_id) != _best_sl_key:
                                    _owner_name = _act.instance.owner.name if hasattr(_act, 'instance') and _act.instance else "?"
                                    _prio = _act.instance.priority if hasattr(_act, 'instance') and _act.instance else 0
                                    _log.info("[SIMULTANEOUS_LIMIT_CROSS] dropped: %s PS[%d] at %s (priority=%s, slower than best=%s)",
                                              _owner_name, _act.skill_id, timing_name, _prio, _best_sl_priority)
                                    continue
                            _filtered.append(_act)
                        return _filtered
                    before_enemy_actions = _drop_slower(before_enemy_actions, "before_enemy_as_attack")
                    before_any_actions = _drop_slower(before_any_actions, "before_any_attacked")
                    before_as_actions = _drop_slower(before_as_actions, "before_as_attacked")

                # 合并 before_any_attacked 与 before_as_attacked 两个守方反应窗口：
                # 游戏里两者属于同一时机，发动先后取决于**速度**（快者先），
                # 而不是固定的窗口先后。实测 battle_001_20261021_024413：
                #   代助一避(混沌 speed1204, before_as_attacked) 先于
                #   鉄壁の母娘(繋がり speed1183, before_any_attacked)，
                #   而固定窗口顺序（any → as）会把两者次序弄反。
                # 注：before_enemy_as_attack 仍是更早的独立窗口，不参与合并。
                _merged_defense = list(before_any_actions) + list(before_as_actions)
                if _merged_defense:
                    _merged_defense.sort(key=lambda _a: (
                        _a.instance.priority if hasattr(_a, 'instance') and _a.instance else 0))
                    _log.info("[DEFENSE_WINDOW_ORDER] merged before_any_attacked+before_as_attacked, "
                              "ordered by speed: %s",
                              [(getattr(getattr(_a, 'instance', None), 'owner', None).name
                                if hasattr(_a, 'instance') and _a.instance else "?",
                                _a.instance.priority if hasattr(_a, 'instance') and _a.instance else 0)
                               for _a in _merged_defense])
                before_any_actions = _merged_defense
                before_as_actions = []

                self._execute_trigger_actions_inline(before_enemy_actions, battlefield, trigger_timing="before_enemy_as_attack")
                self._execute_trigger_actions_inline(before_any_actions, battlefield, trigger_timing="before_any_attacked")
                self._execute_trigger_actions_inline(before_as_actions, battlefield, trigger_timing="before_as_attacked")
            finally:
                self.trigger_service._simultaneous_limit_triggered_in_phase = _outer_sl_quota
                self._recursion_guard = False

    def _apply_damage_handle_overkill_target(
        self, caster: UnitState, target: UnitState, dmg_skill_obj,
        is_cover_damage: bool, battlefield: BattlefieldState, targets_hit: list,
        sub_unit_buffs: list, add_damage_buffs: list,
        enchant_buffs: list, carried_debuff_buffs: list) -> int:
        """处理 OVERKILL 分支（目标已死亡时直接计算伤害并记录）。

        涵盖原 _apply_damage L2875-L2922 逻辑：
        - 前置条件: target.is_alive == False (由调用方判断 target_was_dead)
        - 计算伤害（目标HP=0，全为溢出伤害）
        - 累计到 _block_damage_total / caster.damage_dealt_total / target.damage_taken_total
        - 记录到 targets_hit (overkill=True)
        - 调用 scoring_tracker.record_damage (overflow=actual_damage for enemy)
        - 调用 _process_enchant_damage_for_target (OVERKILL路径: is_overkill=True 跳过 sub_unit/add_damage/enchant)

        Args:
            caster: 施法者
            target: 已死亡的目标单位
            dmg_skill_obj: 伤害计算参数对象
            is_cover_damage: 是否为cover替换位置的伤害
            battlefield: 战场状态
            targets_hit: 已命中目标列表（方法会 append 新元素）
            sub_unit_buffs/add_damage_buffs/enchant_buffs/carried_debuff_buffs: per-target附魔处理所需buff列表

        Returns:
            actual_damage: OVERKILL 伤害值（供调用方累加 total_damage）
        """
        dmg_result = self.damage_service.calculate_damage(
            caster, target, dmg_skill_obj, is_cover_damage=is_cover_damage,
            on_crit_callback=self._make_on_crit_callback(caster, battlefield))
        self._dealt_mult_applied_this_skill = True
        actual_damage = dmg_result.total_damage
        target.current_hp = 0
        # 累计到 block_damage_total (供 split_heal_by_damage 读取)
        self._block_damage_total[self._current_block_id] = \
            self._block_damage_total.get(self._current_block_id, 0) + actual_damage
        targets_hit.append({
            "target": target.name,
            "target_id": target.unit_id,
            "hp_before": 0,
            "hp_after": 0,
            "damage": dmg_result.total_damage,
            "actual_damage": actual_damage,
            "shield_absorbed": 0,
            "crit": dmg_result.is_critical,
            "hits": dmg_result.hit_details,
            "hit_crits": dmg_result.hit_crits,
            "overkill": True,
            "calc_detail": dmg_result.calc_detail,
        })
        caster.damage_dealt_total += actual_damage
        target.damage_taken_total += actual_damage

        # 计分追踪：记录OVERKILL伤害（目标已倒下，全部为溢出伤害）
        _scoring_tracker = getattr(battlefield, 'scoring_tracker', None)
        if _scoring_tracker is not None:
            _caster_side = "ally" if caster.side.value == "ally" else "enemy"
            _target_side = "ally" if target.side.value == "ally" else "enemy"
            _scoring_tracker.record_damage(
                source_id=caster.unit_id, source_name=caster.name, source_side=_caster_side,
                target_id=target.unit_id, target_name=target.name, target_side=_target_side,
                actual_damage=actual_damage, shield_absorbed=0,
                overflow=actual_damage if _target_side == "enemy" else 0,
            )

        _log.info("[DAMAGE_APPLY] %s -> %s (OVERKILL): hp 0→0 (-%d) crit=%s",
                  caster.name, target.name, actual_damage, dmg_result.is_critical)
        # per-target附魔处理（OVERKILL路径：is_overkill=True时跳过sub_unit/add_damage/enchant；
        # carried_debuff使用自身is_alive检查，OVERKILL目标已死亡故也会跳过）
        self._process_enchant_damage_for_target(
            caster, targets_hit[-1], battlefield,
            sub_unit_buffs, add_damage_buffs,
            enchant_buffs, carried_debuff_buffs)
        return actual_damage

    def _apply_damage_handle_genwaku(
        self, caster: UnitState, target: UnitState, dmg_result,
        hp_before: int, actual_damage: int, battlefield: BattlefieldState,
        targets_hit: list, sub_unit_buffs: list, add_damage_buffs: list,
        enchant_buffs: list, carried_debuff_buffs: list) -> bool:
        """处理幻惑(genwaku)分支：攻击者持有幻惑时，伤害转为回复。

        涵盖原 _apply_damage L2890-L2931 逻辑：
        - 检查 caster.debuffs 是否有 GENWAKU buff
        - 回复值 = 最终伤害值 × genwaku%，受目标回复量修正影响
        - per-hit独立计算回复值，避免比例分配时余数累积到最后一hit
        - 实际回复受 target_max_hp - target.current_hp 上限
        - 记录到 targets_hit (genwaku_heal/genwaku_hit_heals 字段)
        - 调用 _process_enchant_damage_for_target (genwaku路径: 主伤害转回复，附魔仍按原逻辑处理)

        Args:
            caster: 施法者（持有 GENWAKU debuff）
            target: 目标单位
            dmg_result: 主攻击伤害计算结果
            hp_before: 目标伤害前HP
            actual_damage: 主攻击伤害值（用于日志展示）
            battlefield: 战场状态
            targets_hit: 已命中目标列表（方法会 append 新元素）
            sub_unit_buffs/add_damage_buffs/enchant_buffs/carried_debuff_buffs: per-target附魔处理所需buff列表

        Returns:
            True: 已处理 genwaku（持有 GENWAKU buff），主循环应 continue
            False: 无 GENWAKU buff，主循环继续正常路径
        """
        genwaku_buffs = [b for b in caster.debuffs if b.effect_type == SkillEffectType.GENWAKU.value]
        if not genwaku_buffs:
            return False
        genwaku_pct = genwaku_buffs[0].value
        heal_received_mult = self.damage_service._get_heal_received_multiplier(target)
        # per-hit独立计算回复值，避免比例分配时余数累积到最后一hit
        hit_heals = []
        for hit_dmg in dmg_result.hit_details:
            hit_heal = int(hit_dmg * genwaku_pct / 100)
            if heal_received_mult != 1.0:
                hit_heal = int(hit_heal * heal_received_mult)
            hit_heals.append(hit_heal)
        heal_amount = sum(hit_heals)
        target_max_hp = self.damage_service._calculate_final_stat(target, "max_hp")
        actual_heal = min(heal_amount, target_max_hp - target.current_hp)
        target.current_hp = min(target_max_hp, target.current_hp + heal_amount)
        _log.info("[GENWAKU] %s -> %s: damage %d converted to heal %d (genwaku=%.1f%%, mult=%.4f), hp %d->%d",
                  caster.name, target.name, actual_damage, actual_heal, genwaku_pct,
                  heal_received_mult, hp_before, target.current_hp)
        targets_hit.append({
            "target": target.name,
            "target_id": target.unit_id,
            "hp_before": hp_before,
            "hp_after": target.current_hp,
            "damage": 0,
            "actual_damage": 0,
            "shield_absorbed": 0,
            "crit": dmg_result.is_critical,
            "hits": dmg_result.hit_details,
            "hit_crits": dmg_result.hit_crits,
            "hit_evades": dmg_result.hit_evades,
            "genwaku_heal": actual_heal,
            "genwaku_hit_heals": hit_heals,
            "calc_detail": dmg_result.calc_detail,
        })
        # per-target附魔处理（genwaku路径：主伤害转为回复，附魔/sub_unit/add_damage仍按原逻辑处理）
        self._process_enchant_damage_for_target(
            caster, targets_hit[-1], battlefield,
            sub_unit_buffs, add_damage_buffs,
            enchant_buffs, carried_debuff_buffs)
        return True

    def _apply_damage_apply_invulnerable_and_freeze(
        self, target: UnitState, dmg_result, actual_damage: int
    ) -> Tuple[Any, int]:
        """按保护来源分流：120117的每技能消耗一次 vs 原逐hit阈值保护。"""
        _bs = [b for b in target.buffs if b.effect_type == SkillEffectType.DMG_INVULNERABLE.value]
        if (_bs and getattr(_bs[0], 'hit_limited_flags', {}).get('consume_once_per_skill')):
            return self._apply_damage_apply_invulnerable_and_freeze_per_skill_mode(
                target, dmg_result, actual_damage)
        return self._apply_damage_apply_invulnerable_and_freeze_legacy(
            target, dmg_result, actual_damage)

    def _apply_damage_apply_invulnerable_and_freeze_legacy(
        self, target: UnitState, dmg_result, actual_damage: int
    ) -> Tuple[Any, int]:
        """处理 DMG_INVULNERABLE 伤害无效化 + freeze 受击增伤解除。

        涵盖原 _apply_damage L2896-L2979 逻辑：

        DMG_INVULNERABLE (伤害无效化):
        - threshold_pct > 0: 現在HPのX%を超える攻撃のみダメージを無効にする
        - threshold_pct = 0: 全ての攻撃ダメージを無効にする（攻撃無効化）
        - 每hit独立判断: hit_dmg > threshold_value 时无效化为1点伤害
        - hit_limited 递减: 每次 nullify 消耗1次，到0时移除buff（含 linked HOT 同步移除）
        - 修改 dmg_result (重建 hit_details/hit_crits/hit_evades) 和 actual_damage

        FREEZE (冻结受击增伤):
        - 目标有 FREEZE debuff 且非完全闪避时: 伤害增加 freeze.value%，解除冻结
        - 完全闪避时: 不解除冻结（_log.info [FREEZE_KEEP]）

        Args:
            target: 目标单位（持有 DMG_INVULNERABLE buff 或 FREEZE debuff）
            dmg_result: 主攻击伤害计算结果
            actual_damage: 当前伤害值

        Returns:
            (dmg_result, actual_damage): 可能被修改的伤害结果和伤害值
        """
        # dmg_invulnerable: 伤害无效化（实际造成1点伤害）
        invuln_buffs = [b for b in target.buffs if b.effect_type == SkillEffectType.DMG_INVULNERABLE.value]
        if invuln_buffs:
            invuln_buff = invuln_buffs[0]
            threshold = invuln_buff.threshold_pct
            if threshold > 0 or invuln_buff.hit_limited > 0:
                threshold_value = int(target.current_hp * threshold) if threshold > 0 else 0
                nullified_damage = 0
                new_hit_details = []
                new_hit_crits = []
                new_hit_evades = []
                for idx, hit_dmg in enumerate(dmg_result.hit_details):
                    should_nullify = False
                    if threshold > 0:
                        # 現在HPのX%を超える攻撃のみダメージを無効にする
                        should_nullify = hit_dmg > 0 and hit_dmg > threshold_value
                    else:
                        # 无阈值模式：所有伤害>0的hit都无效化
                        should_nullify = hit_dmg > 0
                    if should_nullify and invuln_buff.hit_limited > 0:
                        nullified_damage += (hit_dmg - 1)  # 差值：原伤害-1
                        new_hit_details.append(1)  # 伤害无效=1点伤害
                        # 无效化只改伤害值，不改暴击结果：原hit的暴击判定必须保留。
                        #
                        # 依据1（附魔暴击共享，本bug的直接原因）：
                        #   _process_enchant_damage_for_target 用
                        #   force_crit = any(target_info["hit_crits"]) 决定附魔/追加/子单位
                        #   伤害是否暴击（见 project_memory.md「暴击必须共享主攻击」）。
                        #   此处改写为 False 后，主攻击暴击但被无效化时附魔伤害丢失暴击。
                        #   实例（step_crit_console_tactical_20261015_130931.txt）：
                        #   L520 主伤害 464747 crit=True → L521 被无效化为1 →
                        #   L526 附魔 59477 crit=False（应暴击）。
                        #
                        # 依据2（与同类「最低1点伤害」路径保持一致）：
                        #   _apply_damage_absorb_shields_and_subunits 的最低1点伤害规则、
                        #   freeze 增伤分支都只改 actual_damage，均不动 hit_crits。
                        #   无效化把伤害压到1点与它们同类，不应单独改写暴击标记。
                        #
                        # 依据3（实战伤害下限不清除暴击标记）：
                        #   服务端回放 dump/battle_001_narrative.txt 中同为「1 点」的hit，
                        #   L443 带【Critical·Guarded】而 L1322/L1590/L2261 仅【Guarded】，
                        #   说明暴击标记与最终伤害值相互独立、由判定时的暴击结果决定。
                        new_hit_crits.append(dmg_result.hit_crits[idx] if idx < len(dmg_result.hit_crits) else False)
                        new_hit_evades.append(False)
                        invuln_buff.hit_limited -= 1
                        _log.info("[DMG_INVULNERABLE] %s: hit[%d] %d <= threshold %d (hp*%.2f%%) -> 1 damage (nullified), hit_limited=%d",
                                  target.name, idx + 1, hit_dmg, threshold_value, threshold * 100, invuln_buff.hit_limited)
                        if invuln_buff.hit_limited <= 0:
                            # Remove linked buffs (e.g., HOT linked to dmg_invulnerable via linked_effect flag)
                            linked_hot = [b for b in target.buffs
                                          if b.effect_type == SkillEffectType.HEAL_OVER_TIME.value
                                          and b.source_skill_id == invuln_buff.source_skill_id
                                          and b.source_unit_id == invuln_buff.source_unit_id]
                            for lb in linked_hot:
                                target.buffs = [b for b in target.buffs if b.buff_id != lb.buff_id]
                                _log.info("[DMG_INVULNERABLE] %s: linked HOT buff also removed", target.name)
                            target.buffs = [b for b in target.buffs if b.buff_id != invuln_buff.buff_id]
                            _log.info("[DMG_INVULNERABLE] %s: buff EXPIRED (hit_limited=0)", target.name)
                            # Append remaining hits unchanged
                            for remaining_idx in range(idx + 1, len(dmg_result.hit_details)):
                                new_hit_details.append(dmg_result.hit_details[remaining_idx])
                                new_hit_crits.append(dmg_result.hit_crits[remaining_idx] if remaining_idx < len(dmg_result.hit_crits) else False)
                                new_hit_evades.append(dmg_result.hit_evades[remaining_idx] if remaining_idx < len(dmg_result.hit_evades) else False)
                            break
                    else:
                        new_hit_details.append(hit_dmg)
                        new_hit_crits.append(dmg_result.hit_crits[idx] if idx < len(dmg_result.hit_crits) else False)
                        new_hit_evades.append(dmg_result.hit_evades[idx] if idx < len(dmg_result.hit_evades) else False)
                if nullified_damage > 0:
                    actual_damage -= nullified_damage
                    dmg_result = DamageResult(
                        total_damage=actual_damage,
                        is_critical=dmg_result.is_critical,
                        attribute_factor=dmg_result.attribute_factor,
                        hit_details=new_hit_details,
                        hit_crits=new_hit_crits,
                        hit_evades=new_hit_evades,
                        calc_detail=dmg_result.calc_detail,
                    )
                    _log.info("[DMG_INVULNERABLE] %s: nullified %d damage (reduced to 1 per hit), remaining=%d",
                              target.name, nullified_damage, actual_damage)

        # 冻结受击增伤：如果目标有冻结debuff，伤害增加冻结value%，然后解除冻结
        # 但如果目标完全闪避了所有攻击（miss），则不解除冻结
        fully_evaded = dmg_result.hit_evades and all(dmg_result.hit_evades)
        freeze_debuffs = [d for d in target.debuffs if d.effect_type == SkillEffectType.FREEZE.value]
        if freeze_debuffs and not fully_evaded:
            freeze_debuff = freeze_debuffs[0]
            freeze_dmg_up = freeze_debuff.value / 100.0 if freeze_debuff.value else 0.0
            if freeze_dmg_up > 0:
                bonus = int(actual_damage * freeze_dmg_up)
                actual_damage += bonus
                _log.info("[FREEZE_BREAK] %s: freeze damage up +%.0f%%, damage %d->%d",
                          target.name, freeze_debuff.value, actual_damage - bonus, actual_damage)
            # 解除冻结
            target.debuffs = [d for d in target.debuffs if d.effect_type != SkillEffectType.FREEZE.value]
            target.is_frozen = False
            _log.info("[FREEZE_BREAK] %s: freeze removed by damage", target.name)
        elif freeze_debuffs and fully_evaded:
            _log.info("[FREEZE_KEEP] %s: attack fully evaded (miss), freeze NOT removed", target.name)

        return dmg_result, actual_damage


    def _apply_damage_apply_invulnerable_and_freeze_per_skill_mode(
        self, target: UnitState, dmg_result, actual_damage: int
    ) -> Tuple[Any, int]:
        """处理 DMG_INVULNERABLE 伤害无效化 + freeze 受击增伤解除。

        涵盖原 _apply_damage L2896-L2979 逻辑：

        DMG_INVULNERABLE (伤害无效化):
        - threshold_pct > 0: 現在HPのX%を超える攻撃のみダメージを無効にする
        - threshold_pct = 0: 全ての攻撃ダメージを無効にする（攻撃無効化）
        - 每hit独立判断: hit_dmg > threshold_value 时无效化为1点伤害
        - hit_limited 递减: 每次 nullify 消耗1次，到0时移除buff（含 linked HOT 同步移除）
        - 修改 dmg_result (重建 hit_details/hit_crits/hit_evades) 和 actual_damage

        FREEZE (冻结受击增伤):
        - 目标有 FREEZE debuff 且非完全闪避时: 伤害增加 freeze.value%，解除冻结
        - 完全闪避时: 不解除冻结（_log.info [FREEZE_KEEP]）

        Args:
            target: 目标单位（持有 DMG_INVULNERABLE buff 或 FREEZE debuff）
            dmg_result: 主攻击伤害计算结果
            actual_damage: 当前伤害值

        Returns:
            (dmg_result, actual_damage): 可能被修改的伤害结果和伤害值
        """
        # dmg_invulnerable: 伤害无效化（实际造成1点伤害）
        invuln_buffs = [b for b in target.buffs if b.effect_type == SkillEffectType.DMG_INVULNERABLE.value]
        if invuln_buffs:
            invuln_buff = invuln_buffs[0]
            _consumed_this_skill = getattr(self, '_invuln_consumed_this_skill', None)
            _already_consumed = (_consumed_this_skill is not None
                                 and invuln_buff.buff_id in _consumed_this_skill)
            threshold = invuln_buff.threshold_pct
            if threshold > 0 or invuln_buff.hit_limited > 0 or _already_consumed:
                threshold_value = int(target.current_hp * threshold) if threshold > 0 else 0
                nullified_damage = 0
                new_hit_details = []
                new_hit_crits = []
                new_hit_evades = []
                nullified_this_skill = False
                for idx, hit_dmg in enumerate(dmg_result.hit_details):
                    should_nullify = False
                    if threshold > 0:
                        # 現在HPのX%を超える攻撃のみダメージを無効にする
                        should_nullify = hit_dmg > 0 and hit_dmg > threshold_value
                    else:
                        # 无阈值模式：所有伤害>0的hit都无效化
                        should_nullify = hit_dmg > 0
                    if should_nullify and (invuln_buff.hit_limited > 0 or _already_consumed):
                        nullified_this_skill = True
                        nullified_damage += (hit_dmg - 1)  # 差值：原伤害-1
                        new_hit_details.append(1)  # 伤害无效=1点伤害
                        # 无效化只改伤害值，不改暴击结果：原hit的暴击判定必须保留。
                        #
                        # 依据1（附魔暴击共享，本bug的直接原因）：
                        #   _process_enchant_damage_for_target 用
                        #   force_crit = any(target_info["hit_crits"]) 决定附魔/追加/子单位
                        #   伤害是否暴击（见 project_memory.md「暴击必须共享主攻击」）。
                        #   此处改写为 False 后，主攻击暴击但被无效化时附魔伤害丢失暴击。
                        #   实例（step_crit_console_tactical_20261015_130931.txt）：
                        #   L520 主伤害 464747 crit=True → L521 被无效化为1 →
                        #   L526 附魔 59477 crit=False（应暴击）。
                        #
                        # 依据2（与同类「最低1点伤害」路径保持一致）：
                        #   _apply_damage_absorb_shields_and_subunits 的最低1点伤害规则、
                        #   freeze 增伤分支都只改 actual_damage，均不动 hit_crits。
                        #   无效化把伤害压到1点与它们同类，不应单独改写暴击标记。
                        #
                        # 依据3（实战伤害下限不清除暴击标记）：
                        #   服务端回放 dump/battle_001_narrative.txt 中同为「1 点」的hit，
                        #   L443 带【Critical·Guarded】而 L1322/L1590/L2261 仅【Guarded】，
                        #   说明暴击标记与最终伤害值相互独立、由判定时的暴击结果决定。
                        new_hit_crits.append(dmg_result.hit_crits[idx] if idx < len(dmg_result.hit_crits) else False)
                        new_hit_evades.append(False)
                        _log.info("[DMG_INVULNERABLE] %s: hit[%d] %d (hp*%.2f%%) -> 1 damage (nullified)",
                                  target.name, idx + 1, hit_dmg, threshold * 100)
                    else:
                        new_hit_details.append(hit_dmg)
                        new_hit_crits.append(dmg_result.hit_crits[idx] if idx < len(dmg_result.hit_crits) else False)
                        new_hit_evades.append(dmg_result.hit_evades[idx] if idx < len(dmg_result.hit_evades) else False)
                if nullified_damage > 0:
                    actual_damage -= nullified_damage
                    dmg_result = DamageResult(
                        total_damage=actual_damage,
                        is_critical=dmg_result.is_critical,
                        attribute_factor=dmg_result.attribute_factor,
                        hit_details=new_hit_details,
                        hit_crits=new_hit_crits,
                        hit_evades=new_hit_evades,
                        calc_detail=dmg_result.calc_detail,
                    )
                    _log.info("[DMG_INVULNERABLE] %s: nullified %d damage (reduced to 1 per hit), remaining=%d",
                              target.name, nullified_damage, actual_damage)
                # 120117「攻撃を2回受けるまで」：一次技能攻击（含多段）只消耗一次。
                # 不能按 hit_details 每段扣一次，否则两段招会把两层保护一次打光。
                if nullified_this_skill:
                    if not _already_consumed:
                        invuln_buff.hit_limited -= 1
                        if _consumed_this_skill is not None:
                            _consumed_this_skill.add(invuln_buff.buff_id)
                        _log.info("[DMG_INVULNERABLE] %s: consumed once for this skill attack, hit_limited=%d",
                                  target.name, invuln_buff.hit_limited)
                        if invuln_buff.hit_limited <= 0:
                            _log.info("[DMG_INVULNERABLE] %s: reached 0, expiration deferred until skill end", target.name)

        # 冻结受击增伤：如果目标有冻结debuff，伤害增加冻结value%，然后解除冻结
        # 但如果目标完全闪避了所有攻击（miss），则不解除冻结
        fully_evaded = dmg_result.hit_evades and all(dmg_result.hit_evades)
        freeze_debuffs = [d for d in target.debuffs if d.effect_type == SkillEffectType.FREEZE.value]
        if freeze_debuffs and not fully_evaded:
            freeze_debuff = freeze_debuffs[0]
            freeze_dmg_up = freeze_debuff.value / 100.0 if freeze_debuff.value else 0.0
            if freeze_dmg_up > 0:
                bonus = int(actual_damage * freeze_dmg_up)
                actual_damage += bonus
                _log.info("[FREEZE_BREAK] %s: freeze damage up +%.0f%%, damage %d->%d",
                          target.name, freeze_debuff.value, actual_damage - bonus, actual_damage)
            # 解除冻结
            target.debuffs = [d for d in target.debuffs if d.effect_type != SkillEffectType.FREEZE.value]
            target.is_frozen = False
            _log.info("[FREEZE_BREAK] %s: freeze removed by damage", target.name)
        elif freeze_debuffs and fully_evaded:
            _log.info("[FREEZE_KEEP] %s: attack fully evaded (miss), freeze NOT removed", target.name)

        return dmg_result, actual_damage

    def _apply_damage_absorb_shields_and_subunits(
        self, caster: UnitState, target: UnitState, dmg_skill_obj,
        dmg_result, actual_damage: int, battlefield: BattlefieldState
    ) -> Tuple[int, int, list]:
        """处理护盾吸收 + 子单位吸收 + 最低1点伤害。

        涵盖原 _apply_damage L2901-L3026 逻辑：

        护盾吸收顺序（shield_penetration < 1.0 时）:
        1. EN护盾 (en_shield): 仅 EN 类型攻击 (caster_char_type == 2)
        2. 物理护盾 (physical_shield): 仅非 EN 类型攻击
        3. 通用护盾 (shield): 任意攻击
        4. 子单位 (SUB_UNIT buff): 任意攻击，按 buffs 列表顺序

        最低1点伤害规则 (actual_damage <= 0 and dmg_result.total_damage > 0):
        - 非闪避命中最低1点伤害，可作用于护盾或HP
        - 按相同顺序（盾→子单位→HP）尝试吸收1点
        - 都未吸收时 actual_damage = 1

        Args:
            caster: 施法者（用于 character_type 判断 EN/物理）
            target: 目标单位（持有 shields/sub_units）
            dmg_skill_obj: 伤害计算参数对象（含 ignore_shield）
            dmg_result: 主攻击伤害计算结果（用于 total_damage 判断最低1点）
            actual_damage: 当前伤害值
            battlefield: 战场状态（用于子单位 cascade 联动）

        Returns:
            (actual_damage, shield_absorbed, sub_unit_absorbs):
            - actual_damage: 吸收后的最终伤害值（≥0，最低1点时=1）
            - shield_absorbed: 护盾吸收的总量
            - sub_unit_absorbs: 子单位吸收信息列表（供叙事日志使用）
        """
        shield_absorbed = 0
        en_shield_used = 0
        shield_penetration = 0
        if dmg_skill_obj.ignore_shield:
            shield_penetration = min(dmg_skill_obj.ignore_shield / 100.0, 1.0)

        direct_damage = int(actual_damage * shield_penetration)
        shield_portion = actual_damage - direct_damage
        sub_unit_absorbs = []  # Track sub_unit absorption for narrative

        if shield_penetration < 1.0:
            caster_char_type = getattr(caster, 'character_type', 1)
            is_en_damage = (caster_char_type == 2)

            if is_en_damage and target.en_shield > 0:
                if shield_portion <= target.en_shield:
                    en_shield_used = shield_portion
                    shield_absorbed += shield_portion
                    target.en_shield -= shield_portion
                    shield_portion = 0
                else:
                    en_shield_used = target.en_shield
                    shield_absorbed += target.en_shield
                    shield_portion -= target.en_shield
                    target.en_shield = 0
                # 130126「ライブ開始だよ！」：EN盾耗尽时，同一次付与的加攻也消失。
                # 只处理带 linked_mark、且确实把 EN 盾池打到 0 的盾；剩 1 点盾、
                # 其他来源的盾/加攻仍各自保留（按 source_skill_id + source_unit_id 配对）。
                if target.en_shield == 0:
                    _linked_shields = [
                        b for b in target.buffs
                        if b.effect_type in ("shield", "Shield")
                        and getattr(b, 'damage_element', 0) == 2
                        and getattr(b, 'linked_buff_id', '')
                    ]
                    for _ls in _linked_shields:
                        _ls_source = (getattr(_ls, 'source_skill_id', None),
                                      getattr(_ls, 'source_unit_id', None))
                        _paired = [
                            b for b in target.buffs
                            if b is not _ls
                            and b.effect_type in ("StatusAttack", "atk_up")
                            and (getattr(b, 'source_skill_id', None),
                                 getattr(b, 'source_unit_id', None)) == _ls_source
                        ]
                        target.buffs = [b for b in target.buffs if b is not _ls and b not in _paired]
                        for _pb in _paired:
                            _log.info("[SHIELD_DEPLETED_LINK] %s: removed %s paired with depleted shield %s",
                                      target.name, _pb.effect_type, _ls.buff_id)

            if not is_en_damage and shield_portion > 0 and target.physical_shield > 0:
                if shield_portion <= target.physical_shield:
                    shield_absorbed += shield_portion
                    target.physical_shield -= shield_portion
                    shield_portion = 0
                else:
                    shield_absorbed += target.physical_shield
                    shield_portion -= target.physical_shield
                    target.physical_shield = 0

            if shield_portion > 0 and target.shield > 0:
                _layer_gen_before = target.shield
                if shield_portion <= target.shield:
                    shield_absorbed += shield_portion
                    target.shield -= shield_portion
                    shield_portion = 0
                else:
                    shield_absorbed += target.shield
                    shield_portion -= target.shield
                    target.shield = 0
                # 层数盾: 各层残留盾量同步扣减（多层共存时按层计账）
                self._deduct_shield_layer_amount(target, _layer_gen_before - target.shield)

            # Sub-unit HP consumption: after normal shields, before HP damage
            # Only for non-piercing damage (poison/burn are handled separately)
            if shield_portion > 0:
                _sub_absorbed, shield_portion, _sub_absorbs = self._absorb_sub_unit_shields(
                    target, shield_portion, battlefield)
                shield_absorbed += _sub_absorbed
                sub_unit_absorbs.extend(_sub_absorbs)

        # 「シールドで受けるダメージ±X%」乘区（120193「シールドで受けるダメージを増加させるデバフ」、
        # 120194 Lv11+「シールドで受けるダメージを減少させるバフ」）：
        # 只有被护盾吸收的那部分参与缩放，HP 直击部分不受影响。
        if shield_absorbed > 0 and hasattr(self, 'damage_service') and self.damage_service:
            _is_en = (getattr(caster, 'character_type', 1) == 2)
            _shield_mult = self.damage_service._get_shield_damage_multiplier(
                target, damage_element=(2 if _is_en else 1))
            if _shield_mult != 0:
                _extra = int(shield_absorbed * _shield_mult)
                if _extra != 0:
                    _log.info("[SHIELD_DMG] %s: shield_absorbed=%d mult=%.4f -> hp_extra=%d",
                              target.name, shield_absorbed, _shield_mult, _extra)
                    shield_portion = max(0, shield_portion) + max(0, _extra)
                    shield_absorbed = max(0, shield_absorbed - max(0, _extra))

        # 230011「ぽよぽよプロテクト」等、EN盾を1ヒットだけ防ぐ型：
        # 実際にEN盾がダメージを吸収したら、残量の有無に関わらず盾を消滅させる。
        # （実機：154,338盾が92,063吸收後に消滅、HP136は不変）
        if getattr(caster, 'character_type', 1) == 2 and en_shield_used > 0:
            _one_hit_en = [b for b in target.buffs
                           if b.effect_type in ("shield", "Shield")
                           and getattr(b, 'hit_limited', 0) > 0
                           and getattr(b, 'damage_element', 0) == 2]
            # 单一 EN 盾层才按一击池处理；混合属性盾/多层盾不在这里猜测。
            _all_en_shields = [b for b in target.buffs
                               if b.effect_type in ("shield", "Shield")
                               and getattr(b, 'damage_element', 0) == 2]
            if len(_one_hit_en) == 1 and len(_all_en_shields) == 1:
                _sb = _one_hit_en[0]
                target.en_shield = 0
                target.buffs = [b for b in target.buffs if b.buff_id != _sb.buff_id]
                _log.info("[HIT_LIMITED_SHIELD] %s: one-hit EN shield consumed after absorbing %d, leftover discarded",
                          target.name, en_shield_used)

        actual_damage = shield_portion + direct_damage
        # 非闪避命中最低1点伤害，可作用于护盾或HP
        if actual_damage <= 0 and dmg_result.total_damage > 0:
            # 先尝试让盾吸收这1点最低伤害
            min_absorbed = False
            if shield_penetration < 1.0:
                caster_char_type = getattr(caster, 'character_type', 1)
                is_en_damage = (caster_char_type == 2)
                if is_en_damage and target.en_shield > 0:
                    target.en_shield -= 1
                    shield_absorbed += 1
                    min_absorbed = True
                elif not is_en_damage and target.physical_shield > 0:
                    target.physical_shield -= 1
                    shield_absorbed += 1
                    min_absorbed = True
                elif target.shield > 0:
                    target.shield -= 1
                    shield_absorbed += 1
                    min_absorbed = True
                    self._deduct_shield_layer_amount(target, 1)
                # 子单位 HP 仍可吸收这1点最低伤害（与原伤害吸收顺序一致：盾→子单位→HP）
                if not min_absorbed:
                    sub_unit_buffs_min = [b for b in target.buffs
                                          if b.effect_type == SkillEffectType.SUB_UNIT.value and b.sub_unit_hp > 0]
                    if sub_unit_buffs_min:
                        sub_buff_min = sub_unit_buffs_min[0]
                        sub_buff_min.sub_unit_hp -= 1
                        shield_absorbed += 1
                        min_absorbed = True
                        sub_unit_absorbs.append({
                            "sub_unit_name": sub_buff_min.name,
                            "absorbed": 1,
                            "sub_unit_hp_after": sub_buff_min.sub_unit_hp,
                            "sub_unit_max_hp": sub_buff_min.sub_unit_max_hp,
                        })
                        _log.info("[SUB_UNIT_DMG] %s: sub_unit '%s' absorbs 1 minimum damage, HP %d->%d",
                                  target.name, sub_buff_min.name,
                                  sub_buff_min.sub_unit_hp + 1, sub_buff_min.sub_unit_hp)
                        if sub_buff_min.sub_unit_hp <= 0:
                            target.buffs = [b for b in target.buffs if b.buff_id != sub_buff_min.buff_id]
                            _log.info("[SUB_UNIT_DMG] %s: sub_unit '%s' EXPIRED (HP=0) from minimum damage",
                                      target.name, sub_buff_min.name)
                            # [GAME_BUG_SIMULATION] 子機Ⅱ跨目标联动失效（最低1点伤害耗尽触发）
                            # 原实现路径：sub_unit_link_group为空时_cascade_linked_sub_unit_expiry直接返回
                            self.aura_service._cascade_linked_sub_unit_expiry(
                                sub_buff_min, target, battlefield.get_all_units())
            if not min_absorbed:
                actual_damage = 1

        # 130200 プレイコール: 盾被打空时同步结算「盾消失」的联动解除
        if shield_absorbed > 0:
            self._expire_depleted_shields(target)

        return actual_damage, shield_absorbed, sub_unit_absorbs

    def _absorb_sub_unit_shields(self, target: UnitState, damage: int,
                                  battlefield: BattlefieldState) -> tuple:
        """子单位（子機）による盾吸收：通用盾の後に子機HPが吸収する。

        主伤害路径 `_apply_damage_absorb_shields_and_subunits` 与自傷
        `_apply_consume_hp` 共用（吸收顺序：盾 → 子单位 → HP）。

        Returns:
            (absorbed, remaining, sub_unit_absorbs)
            - absorbed: 子单位合计吸收量（会计入 shield_absorbed）
            - remaining: 仍应打到HP的量
            - sub_unit_absorbs: 供叙事日志使用的吸收明细
        """
        absorbed = 0
        remaining = damage
        sub_unit_absorbs = []
        if remaining <= 0:
            return absorbed, remaining, sub_unit_absorbs
        sub_unit_buffs = [b for b in target.buffs
                          if b.effect_type == SkillEffectType.SUB_UNIT.value
                          and b.sub_unit_hp > 0]
        for sub_buff in sub_unit_buffs:
            if remaining <= 0:
                break
            if remaining <= sub_buff.sub_unit_hp:
                absorbed_by_sub = remaining
                sub_buff.sub_unit_hp -= remaining
                absorbed += remaining
                _log.info("[SUB_UNIT_DMG] %s: sub_unit '%s' absorbs %d damage, HP %d->%d",
                          target.name, sub_buff.name, remaining,
                          sub_buff.sub_unit_hp + remaining, sub_buff.sub_unit_hp)
                remaining = 0
            else:
                absorbed_by_sub = sub_buff.sub_unit_hp
                absorbed += sub_buff.sub_unit_hp
                remaining -= sub_buff.sub_unit_hp
                _log.info("[SUB_UNIT_DMG] %s: sub_unit '%s' HP depleted (absorbed %d), removing",
                          target.name, sub_buff.name, sub_buff.sub_unit_hp)
                sub_buff.sub_unit_hp = 0
            if absorbed_by_sub > 0:
                sub_unit_absorbs.append({
                    "sub_unit_name": sub_buff.name,
                    "absorbed": absorbed_by_sub,
                    "sub_unit_hp_after": sub_buff.sub_unit_hp,
                    "sub_unit_max_hp": sub_buff.sub_unit_max_hp,
                })
            if sub_buff.sub_unit_hp <= 0:
                target.buffs = [b for b in target.buffs if b.buff_id != sub_buff.buff_id]
                _log.info("[SUB_UNIT_DMG] %s: sub_unit '%s' EXPIRED (HP=0)", target.name, sub_buff.name)
                # [GAME_BUG_SIMULATION] 子機Ⅱ跨目标联动失效（HP耗尽触发）
                self.aura_service._cascade_linked_sub_unit_expiry(
                    sub_buff, target, battlefield.get_all_units())
        return absorbed, remaining, sub_unit_absorbs

    def _apply_damage_apply_hp_loss_and_record_hit(
        self, caster: UnitState, target: UnitState, dmg_skill_obj, dmg_result,
        actual_damage: int, shield_absorbed: int, sub_unit_absorbs: list,
        hp_before: int, shield_penetration: float, overflow: int,
        battlefield: BattlefieldState, targets_hit: list,
        _sub_unit_buffs: list, _add_damage_buffs: list,
        _enchant_buffs: list, _carried_debuff_buffs: list,
        effect, deferred_crit_actions: list
    ) -> int:
        """HP扣减 + 累计伤害 + per-hit追踪 + targets_hit收集 + 附魔 + 计分 + 暴击延迟。

        涵盖原 _apply_damage L2903-L3013 逻辑：

        1. HP扣减: target.current_hp = max(0, target.current_hp - actual_damage)
        2. 累计伤害计数: target.cumulative_hp_damage += hp_loss (仅HP部分，不含盾吸收)
        3. last_received_damage: 累计当次攻击所有hit的伤害（含盾吸收，不含溢出），
           用于反撃系PS（如ストイックリコイル）
        4. block_damage_total: 累计到 _block_damage_total[current_block_id] (供 split_heal_by_damage 读取)
        5. per-hit HP损失追踪: 计算各hit的HP损失，追加到 _per_hit_hp_losses[target.unit_id]
           - 補正: 盾吸收/最低1点伤害等导致合计与hp_loss不一致时，最后hit调整
        6. targets_hit.append: 收集目标命中信息（hp_before/after, damage, crit, hits, etc.）
        7. per-target附魔处理: _process_enchant_damage_for_target（force_crit基于主攻击hit_crits）
        8. 全段闪避追踪: dmg_result.hit_evades 全True时，加入 _block_evaded_targets 和 _skill_evaded_targets
        9. damage_totals: caster.damage_dealt_total += actual_damage; target.damage_taken_total += actual_damage
        10. scoring_tracker: 记录伤害（actual_damage含溢出全部计入得分，己方目标overflow=0）
        11. rdps_tracker: RDPS归因（主伤害）
        12. 暴击延迟触发器: dmg_result.is_critical 时追加到 deferred_crit_actions
            - crit_hit_count = sum(1 for c in hit_crits if c) 或 1
        13. on_crit_blocks延迟: dmg_result.is_critical 且 _on_crit_blocks 非空时，
            追加到 _deferred_on_crit_targets（避免on_crit块效果被后续block错误清除）
        14. 日志输出: [DAMAGE_APPLY] hp before→after (-damage) [shield=N] 💀DEAD crit=X

        Args:
            caster: 施法者
            target: 目标单位
            dmg_skill_obj: 伤害计算参数对象（含 hit_count）
            dmg_result: 伤害计算结果（含 total_damage/hit_details/hit_crits/hit_evades/is_critical/calc_detail）
            actual_damage: 当前伤害值（吸收后）
            shield_absorbed: 护盾吸收的总量
            sub_unit_absorbs: 子单位吸收信息列表（供叙事日志使用）
            hp_before: 目标受击前HP
            shield_penetration: 盾穿透比例 [0, 1]
            overflow: 溢出伤害 = max(0, actual_damage - hp_before)
            battlefield: 战场状态（用于 scoring_tracker / rdps_tracker / 附魔处理）
            targets_hit: 目标命中列表（按引用修改，追加新元素）
            _sub_unit_buffs: 子单位buff列表（附魔处理用）
            _add_damage_buffs: 追加伤害buff列表（附魔处理用）
            _enchant_buffs: 附魔伤害buff列表（附魔处理用）
            _carried_debuff_buffs: 携带debuff列表（附魔处理用）
            effect: 技能效果对象（on_crit_blocks延迟时记录到 _deferred_on_crit_targets）
            deferred_crit_actions: 延迟暴击触发器列表（按引用修改）

        Returns:
            actual_damage: 该目标本次受到的伤害值（供主方法累加到 total_damage）
        """
        # HP扣减
        target.current_hp = max(0, target.current_hp - actual_damage)
        # 累计伤害计数：仅记录HP部分（不含盾吸收）
        hp_loss = hp_before - target.current_hp
        if hp_loss > 0:
            target.cumulative_hp_damage += hp_loss
            # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害（供 damage_taken_in_action_percent 检查）
            target._damage_taken_in_action = getattr(target, '_damage_taken_in_action', 0) + hp_loss
        # 最近受到的伤害：用于反撃系PS（如ストイックリコイル）
        # 累计当次攻击所有hit的伤害（包括被盾吸收的部分，不含溢出）
        received_total = hp_loss + shield_absorbed
        if received_total > 0:
            target.last_received_damage += received_total
        # 累计到 block_damage_total (供 split_heal_by_damage 读取)
        self._block_damage_total[self._current_block_id] = \
            self._block_damage_total.get(self._current_block_id, 0) + actual_damage

        # per-hit盾吸收分配（用于per-hit HP损失追踪）
        hit_shield_absorbed = []
        remaining_shield = shield_absorbed
        for hit_dmg in dmg_result.hit_details:
            hit_direct = int(hit_dmg * shield_penetration)
            hit_shield_portion = hit_dmg - hit_direct
            absorbed = min(hit_shield_portion, remaining_shield)
            hit_shield_absorbed.append(absorbed)
            remaining_shield -= absorbed

        # per-hit HP损失追跡（累計傷害per-hitチェック用）
        # 各hitのHP損失を計算し、_per_hit_hp_lossesに蓄積
        if hp_loss > 0 and dmg_result.hit_details:
            _remaining_hp = hp_before
            _hit_losses = []
            for _i, _hd in enumerate(dmg_result.hit_details):
                _s_abs = hit_shield_absorbed[_i] if _i < len(hit_shield_absorbed) else 0
                _hit_hp_dmg = max(0, _hd - _s_abs)
                _hit_hp_loss = min(_hit_hp_dmg, _remaining_hp)
                _remaining_hp = max(0, _remaining_hp - _hit_hp_loss)
                _hit_losses.append(_hit_hp_loss)
            # 補正：盾吸收/最低1点伤害等で合計とhp_lossが不一致の場合、最終hitで調整
            _total_tracked = sum(_hit_losses)
            if _total_tracked != hp_loss and _hit_losses:
                _diff = hp_loss - _total_tracked
                _hit_losses[-1] = max(0, _hit_losses[-1] + _diff)
            self._per_hit_hp_losses.setdefault(target.unit_id, []).extend(_hit_losses)

        # targets_hit 收集
        targets_hit.append({
            "target": target.name,
            "target_id": target.unit_id,
            "hp_before": hp_before,
            "hp_after": target.current_hp,
            "damage": dmg_result.total_damage,
            "actual_damage": actual_damage,
            "shield_absorbed": shield_absorbed,
            "hit_shield_absorbed": hit_shield_absorbed,
            "hit_hp_losses": _hit_losses if (hp_loss > 0 and dmg_result.hit_details) else [],
            "crit": dmg_result.is_critical,
            "hits": dmg_result.hit_details,
            "hit_crits": dmg_result.hit_crits,
            "hit_evades": dmg_result.hit_evades,
            "sub_unit_absorbs": sub_unit_absorbs,
            "calc_detail": dmg_result.calc_detail,
        })
        # per-target附魔处理（正常路径：force_crit基于主攻击hit_crits，与主伤害同步结算）
        self._process_enchant_damage_for_target(
            caster, targets_hit[-1], battlefield,
            _sub_unit_buffs, _add_damage_buffs,
            _enchant_buffs, _carried_debuff_buffs)
        # Track fully evaded targets (all hits evaded) so aura effects skip them
        if dmg_result.hit_evades and all(dmg_result.hit_evades):
            self._block_evaded_targets.add(target.unit_id)
            self._skill_evaded_targets.add(target.unit_id)  # 技能级别累积
            _log.info("[EVADE_FULL] %s: %s fully evaded, aura effects will skip", caster.name, target.name)

        # damage_totals 更新
        caster.damage_dealt_total += actual_damage
        target.damage_taken_total += actual_damage

        # 计分追踪：记录伤害（actual_damage含溢出，全部计入得分）
        tracker = getattr(battlefield, 'scoring_tracker', None)
        if tracker is not None:
            caster_side = "ally" if caster.side.value == "ally" else "enemy"
            target_side = "ally" if target.side.value == "ally" else "enemy"
            tracker.record_damage(
                source_id=caster.unit_id, source_name=caster.name, source_side=caster_side,
                target_id=target.unit_id, target_name=target.name, target_side=target_side,
                actual_damage=actual_damage, shield_absorbed=shield_absorbed,
                overflow=overflow if target_side == "enemy" else 0,
            )

        # RDPS 归因：主伤害
        rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
        if rdps_tracker is not None and actual_damage > 0:
            rdps_tracker.record_damage_with_attribution(
                caster=caster, target=target, actual_damage=actual_damage,
                dmg_result=dmg_result, damage_type="main",
                battlefield=battlefield, damage_service=self.damage_service,
            )

        # 暴击延迟触发器收集
        if (dmg_result.is_critical and self.trigger_service
                and not self._recursion_guard and not self._crit_trigger_suppressed()):
            # 按暴击hit数累加，而非每个目标只算1次
            crit_hit_count = sum(1 for c in dmg_result.hit_crits if c) if dmg_result.hit_crits else 1
            # 暴击目标を同時に記録（PS 130096等のon_critical PSがcrit_targetを使用するため）
            deferred_crit_actions.append((caster, battlefield, crit_hit_count, target))

        # on_crit_blocks 延迟执行收集
        if dmg_result.is_critical and self._on_crit_blocks:
            # 延迟执行on_crit块：记录暴击目标，在所有正常block执行完毕后再执行
            # 避免on_crit块的效果被后续block（如remove_mark）错误清除
            self._deferred_on_crit_targets.append((caster, target, battlefield, effect))

        # 日志输出
        shield_info = f" [shield={shield_absorbed}]" if shield_absorbed > 0 else ""
        dead_mark = " 💀DEAD" if target.current_hp <= 0 else ""
        _log.info("[DAMAGE_APPLY] %s -> %s: hp %d→%d (-%d)%s%s crit=%s",
                  caster.name, target.name,
                  hp_before, target.current_hp,
                  actual_damage, shield_info, dead_mark,
                  dmg_result.is_critical)

        return actual_damage

    def _apply_damage_handle_post_hit_target_effects(
        self, target: UnitState, dmg_skill_obj, hp_before: int,
        actual_damage: int, shield_absorbed: int,
        effect_flags: dict, targets_hit: list
    ) -> None:
        """处理受击后目标侧效果：cheat_death + pending_deaths + hit_limited debuff消耗 + shield hit_limited消耗。

        涵盖原 _apply_damage L3015-L3065 逻辑：

        1. cheat_death: target.current_hp <= 0 时检查 cheat_death buff
           - 有 cheat_death: 回复到 max_hp * heal_pct / 100 (至少1)
             - 多段cheat_death (stack_count>1): 递减 stack_count 而非移除
             - 单段: 移除 cheat_death buff
           - 无 cheat_death: 加入 _pending_deaths (延迟阵亡判定)
        2. hit_limited debuff消耗: per-hit 递减（dmg_skill_obj.hit_count 次）
           - 跳过 attack_limited>0 的debuff（由技能结束时的attack_limited清理统一处理）
           - 跳过 DEALT_DAMAGE 类型（在 damage_service 中 per-hit 消耗并重算dealt_mult）
           - hit_limited 减到0时移除该debuff
        3. shield hit_limited消耗: shield_absorbed > 0 且未设置 skip_attack_limited_shield 时
           - 找到 shield 类型且 hit_limited>0 的 buff
           - 移除剩余护盾值（target.shield=0），设置 hit_limited=0，移除buff
           - 记录 shield_expired 信息到 targets_hit[-1]

        Args:
            target: 受击目标
            dmg_skill_obj: 伤害计算参数对象（含 hit_count）
            hp_before: 受击前HP（用于日志，当前未使用，保留接口）
            actual_damage: 本次伤害值（用于日志，当前未使用，保留接口）
            shield_absorbed: 护盾吸收总量
            effect_flags: 效果标志字典（检查 skip_attack_limited_shield）
            targets_hit: 目标命中列表（记录 shield_expired 信息）

        Returns:
            None（所有修改都作用于 target / targets_hit / self._pending_deaths）
        """
        # cheat_death 处理
        if target.current_hp <= 0:
            cheat_death_buffs = [b for b in target.buffs if b.effect_type in ("cheat_death", "CheatDeath")]
            if cheat_death_buffs:
                heal_pct = max(b.value for b in cheat_death_buffs)
                target.current_hp = max(1, int(target.max_hp * heal_pct / 100))
                # 多段cheat_death: stack_count>1时递减而非移除
                multi_hit_buffs = [b for b in cheat_death_buffs if b.stack_count > 1]
                if multi_hit_buffs:
                    for b in multi_hit_buffs:
                        b.stack_count -= 1
                    remaining = multi_hit_buffs[0].stack_count
                    _log.info("[CHEAT_DEATH] %s: survived lethal at HP1, stack_count %d->%d",
                              target.name, remaining + 1, remaining)
                else:
                    target.buffs = [b for b in target.buffs if b.effect_type not in ("cheat_death", "CheatDeath")]
                    _log.info("[CHEAT_DEATH] %s: survived lethal, healed to %d/%d (%.1f%%)",
                              target.name, target.current_hp, target.max_hp, heal_pct)
            else:
                # 延迟阵亡判定：仅标记，技能完整结算后再统一设置 is_alive=False
                # （同时立即解除该单位作为付与者施加的 source_death_remove 效果）
                self._register_pending_death(target)
                _log.info("[PENDING_DEATH] %s: HP=0, death deferred until skill end", target.name)

        # hit_limited debuff 消耗（per-hit）
        for i in range(dmg_skill_obj.hit_count):
            # hit_limited消耗：跳过有attack_limited的debuff，它们由技能结束时的attack_limited清理统一处理
            # 跳过DEALT_DAMAGE类型，它们在damage_service中per-hit消耗并重算dealt_mult（1ヒット分減傷）
            hit_limited_buffs = [b for b in target.debuffs
                                 if b.hit_limited > 0 and b.attack_limited <= 0
                                 and b.effect_type != SkillEffectType.DEALT_DAMAGE.value]
            for b in hit_limited_buffs:
                b.hit_limited -= 1
                _log.info("[HIT_LIMITED] %s: debuff %s hit_limited %d->%d",
                          target.name, b.effect_type, b.hit_limited + 1, b.hit_limited)
                if b.hit_limited <= 0:
                    target.debuffs = [d for d in target.debuffs if d.buff_id != b.buff_id]
                    _log.info("[HIT_LIMITED] %s: debuff %s EXPIRED (hit_limited reached 0)", target.name, b.effect_type)

        # shield hit_limited 消耗
        if shield_absorbed > 0 and not effect_flags.get('skip_attack_limited_shield', False):
            shield_hit_limited_buffs = [b for b in target.buffs if b.effect_type in ("shield", "Shield") and b.hit_limited > 0]
            for sb in shield_hit_limited_buffs:
                if target.shield > 0:
                    removed = target.shield
                    target.shield = 0
                    sb.hit_limited = 0
                    shield_name = getattr(sb, 'name', '') or sb.effect_type
                    target.buffs = [b for b in target.buffs if b.buff_id != sb.buff_id]
                    _log.info("[HIT_LIMITED_SHIELD] %s: one-hit shield consumed, removed %d remaining shield (abs=%d total_before=%d)",
                              target.name, removed, shield_absorbed, removed + shield_absorbed)
                    # 记录护盾消失信息到damage结果
                    if targets_hit and targets_hit[-1].get("target_id") == target.unit_id:
                        targets_hit[-1]["shield_expired"] = shield_name

    def _apply_damage_compute_scaling(
        self, caster: UnitState, effect, effect_flags: dict, battlefield: BattlefieldState,
        targets: list = None
    ) -> Tuple[float, float]:
        """计算 hp_scaling 和 enemy_count_scaling 增伤加成。

        涵盖原 _apply_damage L2997-L3067 逻辑：
        - hp_scaling: 基于施法者/敌方HP比例的增伤（支持 max_tag 动态解析、hp_scaling_enemy、hp_scaling_inverse）
        - dmg_scale_by_enemy_count: 生存敌方数比例增伤（110004 空想造形アーティスト）

        Args:
            caster: 施法者
            effect: 技能效果对象
            effect_flags: effect.flags 字典
            battlefield: 战场状态

        Returns:
            (hp_scaling_value, enemy_count_scaling_bonus) 二元组
        """
        hp_scaling_flag = effect_flags.get('hp_scaling')
        hp_scaling_value = 0.0
        if hp_scaling_flag and isinstance(hp_scaling_flag, dict):
            hp_scaling_max = hp_scaling_flag.get('max', 0)
            hp_scaling_max_tag = hp_scaling_flag.get('max_tag')
            # 通过max_tag从skills.json解析最大值（如桜華の舞的up tag、レストブレイカー的range tag）
            if hp_scaling_max_tag and hp_scaling_max == 0:
                if hasattr(self, '_resolver') and self._resolver:
                    _skill_level = caster.skill_levels.get(self._current_skill_id, 1)
                    meta = self.data_loader.get_skill_by_id(self._current_skill_id)
                    if meta:
                        tag_values = self._resolver._resolve_template_tags(meta, _skill_level)
                        resolved = tag_values.get(hp_scaling_max_tag)
                        if resolved is not None:
                            hp_scaling_max = float(resolved)
            if hp_scaling_max > 0:
                # hp_scaling_enemy: 基于敌方HP比例而非施法者HP（参考一意専心）
                if effect_flags.get('hp_scaling_enemy'):
                    # 使用距离施法者最近的存活敌方单位的HP比例
                    from src.entities_v2.enums import Side as _SideHPScal
                    enemies = [u for u in battlefield.enemy_team if u.is_alive] if caster.side == _SideHPScal.ALLY else [u for u in battlefield.friend_team if u.is_alive]
                    if enemies:
                        from src.entities_v2.enums import Position as _PosHP
                        _POS_RC_HP = {
                            _PosHP.ALLY_LEFT_FRONT: (0, 0), _PosHP.ALLY_CENTER_FRONT: (0, 1), _PosHP.ALLY_RIGHT_FRONT: (0, 2),
                            _PosHP.ALLY_LEFT_BACK: (1, 0), _PosHP.ALLY_CENTER_BACK: (1, 1), _PosHP.ALLY_RIGHT_BACK: (1, 2),
                            _PosHP.ENEMY_LEFT_FRONT: (0, 0), _PosHP.ENEMY_CENTER_FRONT: (0, 1), _PosHP.ENEMY_RIGHT_FRONT: (0, 2),
                            _PosHP.ENEMY_LEFT_BACK: (1, 0), _PosHP.ENEMY_CENTER_BACK: (1, 1), _PosHP.ENEMY_RIGHT_BACK: (1, 2),
                        }
                        rc, cc = _POS_RC_HP.get(caster.position, (0, 1))
                        nearest = min(enemies, key=lambda u: (
                            (_POS_RC_HP.get(u.position, (0, 1))[0] - rc) ** 2 + (_POS_RC_HP.get(u.position, (0, 1))[1] - cc) ** 2,
                            _POS_RC_HP.get(u.position, (0, 1))[0], _POS_RC_HP.get(u.position, (0, 1))[1]
                        ))
                        hp_ratio = nearest.current_hp / nearest.max_hp if nearest.max_hp > 0 else 0
                    else:
                        hp_ratio = 0
                else:
                    hp_ratio = caster.current_hp / caster.max_hp if caster.max_hp > 0 else 0
                # hp_scaling_inverse: 反转HP比例（HP越低增幅越大，如レストブレイカー）
                if effect_flags.get('hp_scaling_inverse'):
                    hp_ratio = 1.0 - hp_ratio
                hp_scaling_value = hp_ratio * hp_scaling_max
                _log.info("[DAMAGE_APPLY] %s: HP-scaling hp_ratio=%.3f max=%.1f bonus=%.1f%% (enemy=%s inverse=%s)",
                          caster.name, hp_ratio, hp_scaling_max, hp_scaling_value,
                          effect_flags.get('hp_scaling_enemy', False), effect_flags.get('hp_scaling_inverse', False))
        elif hp_scaling_flag:
            hp_ratio = caster.current_hp / caster.max_hp if caster.max_hp > 0 else 0
            hp_scaling_value = hp_ratio * 200.0
            _log.info("[DAMAGE_APPLY] %s: HP-scaling (default) hp_ratio=%.3f bonus=%.1f%%",
                      caster.name, hp_ratio, hp_scaling_value)

        # dmg_scale_by_enemy_count: 生存中の敵数比例でダメージ増加(110004 空想造形アーティスト)
        # 公式: bonus_pct = max_pct × alive_enemies / initial_enemy_count
        # 例: max_pct=100, 6敵中6生存→+100%, 6敵中3生存→+50%, 1敵中1生存→+100%
        # hp_scaling_bonusと同じ乗区(造成伤害bonus)に加算
        enemy_count_scaling_bonus = 0.0
        _dmg_scale_ec = effect_flags.get('dmg_scale_by_enemy_count')
        if _dmg_scale_ec and isinstance(_dmg_scale_ec, dict):
            _ec_max_pct = float(_dmg_scale_ec.get('max_pct', 0))
            if _ec_max_pct > 0:
                from src.entities_v2.enums import Side as _SideECS
                _opposing_team = (battlefield.enemy_team if caster.side == _SideECS.ALLY
                                  else battlefield.friend_team)
                _alive_enemies = sum(1 for u in _opposing_team if u.is_alive)
                _initial_count = len(_opposing_team)
                if _initial_count > 0:
                    _ec_ratio = _alive_enemies / _initial_count
                    enemy_count_scaling_bonus = _ec_max_pct * _ec_ratio
                    _log.info("[DAMAGE_APPLY] %s: dmg_scale_by_enemy_count alive=%d initial=%d ratio=%.3f bonus=%.1f%%",
                              caster.name, _alive_enemies, _initial_count, _ec_ratio, enemy_count_scaling_bonus)

        # scale_by_hit_target_count: 「1〜3体の間で攻撃対象となる敵の数が少ないほど威力+Nまで」
        # （120193 システマ・プロビティエＡ）。命中目标数 3→0、2→N/2、1→N（线性）。
        # 与 dmg_scale_by_enemy_count（按存活数/初始数）不同，这里按**本次实际命中数**。
        _sbht = effect_flags.get('scale_by_hit_target_count')
        if isinstance(_sbht, dict) and targets is not None:
            _sb_max = float(_sbht.get('max', _sbht.get('power_bonus_max', 50)) or 0)
            _sb_max_tag = _sbht.get('max_tag')
            if _sb_max_tag and hasattr(self, '_resolver') and self._resolver:
                _lvl = caster.skill_levels.get(self._current_skill_id, 1)
                _meta = self.data_loader.get_skill_by_id(self._current_skill_id)
                if _meta:
                    _tv = self._resolver._resolve_template_tags(_meta, _lvl)
                    if _tv.get(_sb_max_tag) is not None:
                        _sb_max = float(_tv[_sb_max_tag])
            _n = len([t for t in targets if getattr(t, 'is_alive', True)])
            if 0 < _n < 3 and _sb_max > 0:
                _bonus = _sb_max * (3 - _n) / 2.0
                enemy_count_scaling_bonus += _bonus
                _log.info("[DAMAGE_APPLY] %s: scale_by_hit_target_count n=%d bonus=+%.1f%%",
                          caster.name, _n, _bonus)
        return hp_scaling_value, enemy_count_scaling_bonus

    def _ignore_condition_met(self, target: UnitState, ignore_cond: dict) -> bool:
        """`flags.ignore_condition` 的单目标判定（穿防/穿盾是否对该目标生效）。

        按**每个目标**独立判定（不再只看 targets[0]）：多目标技能（enemy_row /
        enemy_column / enemy_all）里只有满足条件的目标享受穿防，其余目标按原防御结算。
        拆出为独立方法是为了让 damage 路径能在 per-target 循环里逐个求值
        （历史 bug：只看首个目标 → 首目标命中属性条件时整组都穿防）。
        """
        if not ignore_cond:
            return True
        cond_type = ignore_cond.get('type', '')
        if cond_type == 'target_has_burn':
            return any(d.effect_type == SkillEffectType.CONFLAGRATION.value for d in target.debuffs)
        if cond_type == 'target_has_status_ailment':
            _status_ailment_types = {
                SkillEffectType.CONFLAGRATION.value,
                SkillEffectType.POISON.value,
                SkillEffectType.FREEZE.value,
                SkillEffectType.KNOCKOUT.value,
                SkillEffectType.CONFUSION.value,
                SkillEffectType.GENWAKU.value,
            }
            return any(d.effect_type in _status_ailment_types for d in target.debuffs)
        if cond_type == 'target_has_poison':
            return any(d.effect_type == SkillEffectType.POISON.value for d in target.debuffs)
        if cond_type == 'target_has_mark':
            _mark_name = ignore_cond.get('mark_name', '')
            return (
                any(d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == _mark_name
                    for d in target.debuffs)
                or any(b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == _mark_name
                       for b in target.buffs)
            )
        if cond_type in ('target_element', 'target_element_in'):
            _el_vals = ignore_cond.get('values')
            if _el_vals is None:
                _el_vals = [ignore_cond.get('value')]
            if isinstance(_el_vals, (int, float, str)):
                _el_vals = [_el_vals]
            _need = {int(v) for v in _el_vals if v is not None}
            _elems = {getattr(target, 'element', 0)}
            _sub = getattr(target, 'sub_element', 0)
            if _sub:
                _elems.add(_sub)
            return bool(_elems & _need)
        # 未知条件类型：保持原行为（不拦穿透）
        return True

    def _apply_damage_resolve_kenki_and_ignore_cond(
        self, caster: UnitState, effect, effect_flags: dict, targets: List[UnitState]
    ) -> Tuple[int, int, Optional[dict]]:
        """解析 kenki_power_tag 切换和条件性穿防穿盾。

        涵盖原 _apply_damage L3078-L3131 逻辑：
        - kenki_power_tag: 行动开始时有「剣気」mark 时切换 value_tag 并重新解析 effect.value
        - ignore_condition: 条件不满足时禁用穿防穿盾（target_has_burn/status_ailment/poison/
          mark/target_element）

        副作用：当 kenki_power_tag 触发时，修改 effect.value_tag 和 effect.value

        Args:
            caster: 施法者
            effect: 技能效果对象（可能被修改 value_tag/value）
            effect_flags: effect.flags 字典
            targets: 目标单位列表（仅用于日志；条件判定改为 per-target）

        Returns:
            `(base_ignore_def, base_ignore_shld, ignore_cond)`：
            前两项是**未经条件裁剪**的穿防/穿盾值（tag 解析结果），
            `ignore_cond` 非空时由调用方在 per-target 循环里用
            `_ignore_condition_met(target, ignore_cond)` 逐个裁剪。
        """
        # kenki_power_tag: 行动开始时有剣気时切换威力tag
        kenki_power_tag = effect_flags.get('kenki_power_tag')
        if kenki_power_tag:
            # 检查行动开始时（技能执行前）是否有剣気mark，而非当前状态
            marks_at_start = getattr(self, '_marks_at_start', {})
            has_kenki = marks_at_start.get('剣気', 0) > 0
            if not has_kenki:
                # 回退：检查当前buffs（兼容旧逻辑）
                has_kenki = any(b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == '剣気'
                               for b in caster.buffs)
            if has_kenki:
                _log.info("[KENKI_POWER] %s: has 剣気, switching value_tag from %s to %s",
                          caster.name, getattr(effect, 'value_tag', None), kenki_power_tag)
                effect.value_tag = kenki_power_tag
                # Re-resolve value from new tag
                if hasattr(self, '_resolver') and self._resolver:
                    _skill_level = caster.skill_levels.get(self._current_skill_id, 1)
                    meta = self.data_loader.get_skill_by_id(self._current_skill_id)
                    if meta:
                        tag_values = self._resolver._resolve_template_tags(meta, _skill_level)
                        resolved = tag_values.get(kenki_power_tag)
                        if resolved is not None:
                            effect.value = resolved
                            _log.info("[KENKI_POWER] %s: re-resolved value from tag %s = %s",
                                      caster.name, kenki_power_tag, resolved)

        # 条件性穿防穿盾：ignore_condition 的判定延迟到 per-target（见 _ignore_condition_met）
        _ignore_def = effect.ignore_defense
        _ignore_shld = effect.ignore_shield
        # ignore_defense_tag / ignore_shield_tag: 按技能tag解析穿防/穿盾百分比
        # （如120182 お姉ちゃん、見てて「対象がシャイ属性の場合、防御力を{debuff}%無視する」）
        for _ig_tag_key in ('ignore_defense_tag', 'ignore_shield_tag'):
            _ig_tag_name = effect_flags.get(_ig_tag_key)
            if not _ig_tag_name:
                continue
            _ig_tag_val = self._resolve_tag_value_for_caster(caster, effect, _ig_tag_name)
            if _ig_tag_val is not None:
                if _ig_tag_key == 'ignore_defense_tag':
                    _ignore_def = _ig_tag_val
                else:
                    _ignore_shld = _ig_tag_val
                _log.info("[DAMAGE_APPLY] %s: %s='%s' resolved to %.2f%%",
                          caster.name, _ig_tag_key, _ig_tag_name, float(_ig_tag_val))
        _ignore_cond = effect_flags.get('ignore_condition')
        if not (_ignore_cond and (_ignore_def or _ignore_shld)):
            _ignore_cond = None
        return _ignore_def, _ignore_shld, _ignore_cond

    def _apply_damage_apply_conditional_power_bonus(
        self, caster: UnitState, effect, effect_flags: dict, targets: List[UnitState], dmg_skill_obj
    ) -> float:
        """应用 conditional_power_bonus 条件增伤和 target_hp_below_crit 暴击加成。

        涵盖原 _apply_damage L3163-L3349 逻辑：
        - 6种条件类型：target_hp_below / target_has_status_ailment / target_has_burn /
          target_has_debuff / target_has_mark / target_mark_count
        - 2种 mark_count 模式：tiers 阶梯匹配 / multiplier_per_count 线性缩放
        - 3种 bonus_type：power(修改skill power) / dealt_damage(临时dmg_dealt_up buff) /
          received_damage(临时dmg_taken_up debuff)
        - target_hp_below_crit: 目标HP低于阈值时给 dmg_skill_obj.bonus_crit_rate 加值

        副作用：
        - 修改 dmg_skill_obj.power（bonus_type=power 时）
        - 修改 dmg_skill_obj.bonus_crit_rate（target_hp_below_crit 触发时）
        - 添加临时 buff 到 caster.buffs（dealt_damage 时）
        - 添加临时 debuff 到 targets[0].debuffs（received_damage 时）

        Args:
            caster: 施法者
            effect: 技能效果对象
            effect_flags: effect.flags 字典
            targets: 目标单位列表
            dmg_skill_obj: 伤害计算技能对象（可能被修改 power/bonus_crit_rate）

        Returns:
            bonus_crit_applied: 实际应用的暴击加成值
        """
        # conditional_power_bonus: 条件满足时增伤
        # bonus_type="power"(默认): 修改skill power（独立倍率乘区）
        # bonus_type="dealt_damage": 添加dmg_dealt_up buff（造成伤害乘区）
        cond_power_bonus = effect_flags.get('conditional_power_bonus')
        if cond_power_bonus and isinstance(cond_power_bonus, dict) and targets:
            cond = cond_power_bonus.get('condition', {})
            cond_type = cond.get('type', '')
            cond_met = False
            cond_desc = ""
            cond_tier_value = None  # target_mark_count tiers匹配的增伤值
            _multiplier_per_count_active = False  # multiplier_per_count模式：bonus_pct = value_tag值 × min(mark_count, max_multiplier_count)
            _multiplier_effective_count = 0

            if cond_type == 'target_hp_below' and targets:
                first_target = targets[0]
                pre_dmg_hp = getattr(self, '_pre_damage_hp', {}).get(first_target.unit_id, first_target.current_hp)
                hp_pct = pre_dmg_hp / first_target.max_hp * 100 if first_target.max_hp > 0 else 100
                threshold = cond.get('value', 0)
                cond_met = hp_pct <= threshold
                cond_desc = f"target_hp_below({hp_pct:.1f}%<={threshold}%)"

            elif cond_type == 'target_has_status_ailment' and targets:
                # 检查目标是否有状态异常（炎上/毒/凍結/眩暈/混乱/幻惑）
                first_target = targets[0]
                status_ailment_types = {
                    SkillEffectType.CONFLAGRATION.value,
                    SkillEffectType.POISON.value,
                    SkillEffectType.FREEZE.value,
                    SkillEffectType.KNOCKOUT.value,
                    SkillEffectType.CONFUSION.value,
                    SkillEffectType.GENWAKU.value,
                }
                has_ailment = any(d.effect_type in status_ailment_types for d in first_target.debuffs)
                cond_met = has_ailment
                cond_desc = f"target_has_status_ailment({has_ailment})"

            elif cond_type == 'target_has_burn' and targets:
                # 检查目标是否处于炎上状态
                first_target = targets[0]
                has_burn = any(d.effect_type == SkillEffectType.CONFLAGRATION.value for d in first_target.debuffs)
                cond_met = has_burn
                cond_desc = f"target_has_burn({has_burn})"

            elif cond_type == 'target_has_debuff' and targets:
                # 检查目标debuffs列表是否非空（任意debuff均可）
                first_target = targets[0]
                has_debuff = len(first_target.debuffs) > 0
                cond_met = has_debuff
                cond_desc = f"target_has_debuff({has_debuff}, count={len(first_target.debuffs)})"

            elif cond_type == 'target_has_mark' and targets:
                # 检查目标是否持有指定mark（用于惑光增伤等场景）
                mark_name = cond.get('mark_name', '')
                first_target = targets[0]
                has_mark = any(
                    d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                    for d in first_target.debuffs
                ) or any(
                    b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                    for b in first_target.buffs
                )
                cond_met = has_mark
                cond_desc = f"target_has_mark('{mark_name}'={has_mark})"

            elif cond_type == 'target_mark_count' and targets:
                # 检查目标的mark数量，按tiers阶梯匹配增伤值（如120076 トップライトショット）
                # tiers按优先级排序（min_count从大到小），匹配第一个满足的tier
                # multiplier_per_count模式（如113302 120080「ほてり1つにつきdmg%増加(最大5つ)」）：
                # bonus_pct = value_tag值 × min(mark_count, max_multiplier_count)
                # 多体攻撃時: 全目標中の最大mark数を採用（いずれかの目標がmarkを持てば增伤発動）
                mark_name = cond.get('mark_name', '')
                # 全目標から最大mark数を取得（单体攻撃時はtargets[0]のみ）
                max_target_mark_count = 0
                for _tgt in targets:
                    _cnt = sum(1 for d in _tgt.debuffs
                               if d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name)
                    _cnt += sum(1 for b in _tgt.buffs
                                if b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name)
                    if _cnt > max_target_mark_count:
                        max_target_mark_count = _cnt
                mark_count = max_target_mark_count

                if cond.get('multiplier_per_count'):
                    # 线性缩放模式：每个mark提供value_tag%增伤，封顶max_multiplier_count倍
                    max_mult = cond.get('max_multiplier_count', 0)
                    _multiplier_per_count_active = True
                    _multiplier_effective_count = min(mark_count, max_mult) if max_mult > 0 else mark_count
                    cond_met = mark_count > 0
                    cond_desc = (f"target_mark_count(multiplier_per_count '{mark_name}'={mark_count}, "
                                 f"effective={_multiplier_effective_count}, max={max_mult})")
                else:
                    tiers = cond_power_bonus.get('tiers', [])
                    matched_tier = None
                    for tier in tiers:
                        if mark_count >= tier.get('min_count', 0):
                            matched_tier = tier
                            break
                    if matched_tier:
                        cond_met = True
                        cond_tier_value = matched_tier.get('value', 0.0)
                        cond_desc = f"target_mark_count('{mark_name}'={mark_count} >= {matched_tier['min_count']})"
                    else:
                        cond_met = False
                        cond_desc = f"target_mark_count('{mark_name}'={mark_count}, no tier matched)"

            if cond_met:
                value_tag = cond_power_bonus.get('value_tag', 'dmg')
                # 优先使用配置中的固定 value（如120119 警棒+15%增伤，全等级固定值无需从skills.json读取）
                # 通过resolver解析tag值
                bonus_pct = 50.0  # 默认值
                if cond_tier_value is not None:
                    # target_mark_count tiers: bonus_pct已在条件检查时从matched_tier获取
                    bonus_pct = cond_tier_value
                elif 'value' in cond_power_bonus:
                    # 直接配置固定值（如120119 警棒+15%增伤，全等级固定值无需从skills.json读取）
                    bonus_pct = float(cond_power_bonus['value'])
                elif value_tag and hasattr(self, '_resolver') and self._resolver:
                    _skill_level = caster.skill_levels.get(self._current_skill_id, 1)
                    meta = self.data_loader.get_skill_by_id(self._current_skill_id)
                    if meta:
                        tag_values = self._resolver._resolve_template_tags(meta, _skill_level)
                        resolved = tag_values.get(value_tag)
                        if resolved is not None:
                            bonus_pct = float(resolved)
                # multiplier_per_count模式：bonus_pct = 每个mark增伤值 × effective_count
                if _multiplier_per_count_active and _multiplier_effective_count > 0:
                    bonus_pct = bonus_pct * _multiplier_effective_count
                    _log.info("[CONDITIONAL_POWER_BONUS] %s: multiplier_per_count -> bonus_pct=%.1f (%.1f/count × %d counts)",
                              caster.name, bonus_pct, bonus_pct / _multiplier_effective_count, _multiplier_effective_count)
                bonus_type = cond_power_bonus.get('bonus_type', 'power')
                # bonus_pct=0 时跳过buff付与（如 multiplier_per_count 模式下 value_tag=0% 的Lv1-10场景）
                if bonus_type == 'dealt_damage' and bonus_pct > 0:
                    # 造成伤害乘区：添加临时dmg_dealt_up buff（attack_limited=1，仅本次攻击生效）
                    temp_aura = BuffState(
                        buff_id=f"{caster.unit_id}_DealtDamage_{caster.unit_id}_cond",
                        name="DealtDamage",
                        effect_type=SkillEffectType.DEALT_DAMAGE.value,
                        value=bonus_pct,
                        duration=1,
                        timing_type=AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value,
                        source_unit_id=caster.unit_id,
                        source_skill_id=self._current_skill_id,
                        caster_attack=0,
                        is_debuff=False,
                        attack_limited=1,
                    )
                    caster.buffs.append(temp_aura)
                    _log.info("[CONDITIONAL_POWER_BONUS] %s: %s -> dmg_dealt_up +%.1f%% (dealt_damage乘区)",
                              caster.name, cond_desc, bonus_pct)
                elif bonus_type == 'dealt_damage' and bonus_pct <= 0:
                    _log.info("[CONDITIONAL_POWER_BONUS] %s: %s -> skip dmg_dealt_up (bonus_pct=%.1f%% <= 0)",
                              caster.name, cond_desc, bonus_pct)
                elif bonus_type == 'received_damage' and bonus_pct > 0:
                    # 易伤乘区：添加临时dmg_taken_up debuff到目标（attack_limited=1，仅本次攻击生效）
                    # 与目标已有的易伤debuff叠加（is_stackable=True），影响received_mult计算
                    first_target = targets[0]
                    import uuid
                    temp_vuln = BuffState(
                        buff_id=f"{caster.unit_id}_ReceivedDamage_{first_target.unit_id}_cond_{uuid.uuid4().hex[:8]}",
                        name="ConditionalVulnerability",
                        effect_type=SkillEffectType.RECEIVED_DAMAGE.value,
                        value=bonus_pct,
                        duration=1,
                        timing_type=AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value,
                        source_unit_id=caster.unit_id,
                        source_skill_id=self._current_skill_id,
                        caster_attack=0,
                        is_debuff=True,
                        attack_limited=1,
                        is_stackable=True,
                    )
                    first_target.debuffs.append(temp_vuln)
                    _log.info("[CONDITIONAL_POWER_BONUS] %s: %s -> dmg_taken_up +%.1f%% on %s (received_damage易伤乘区)",
                              caster.name, cond_desc, bonus_pct, first_target.name)
                elif cond_power_bonus.get('value_type') == 'percent':
                    # percent: bonus_pct是百分比值，直接作为power加成（独立倍率乘区）
                    original_power = dmg_skill_obj.power
                    dmg_skill_obj.power = original_power * (1.0 + bonus_pct / 100.0)
                    _log.info("[CONDITIONAL_POWER_BONUS] %s: %s -> power %.1f * %.2f = %.1f",
                              caster.name, cond_desc, original_power, 1.0 + bonus_pct / 100.0, dmg_skill_obj.power)

        hp_below_crit_flag = effect_flags.get('target_hp_below_crit')
        bonus_crit_applied = 0.0
        if hp_below_crit_flag and isinstance(hp_below_crit_flag, dict) and targets:
            first_target = targets[0]
            hp_pct = first_target.current_hp / first_target.max_hp * 100 if first_target.max_hp > 0 else 0
            threshold = hp_below_crit_flag.get('pct', 60)
            if hp_pct <= threshold:
                bonus = hp_below_crit_flag.get('resolved_value', 0)
                dmg_skill_obj.bonus_crit_rate = bonus
                bonus_crit_applied = bonus
                _log.info("[DAMAGE_APPLY] %s: target_hp_below_crit: target=%s hp=%.1f%% <= %.0f%% -> bonus_crit=%.1f%%",
                          caster.name, first_target.name, hp_pct, threshold, bonus)

        return bonus_crit_applied

    def _apply_damage_consume_caster_hit_limited_buffs(
        self, caster: UnitState, _add_damage_buffs: list,
        _enchant_buffs: list, _carried_debuff_buffs: list) -> None:
        """消耗施法者的 hit_limited buff（1次攻击=1次消耗）。

        涵盖原 _apply_damage L3899-L3918 逻辑：
        - 遍历 caster.buffs，对 hit_limited > 0 的 buff 递减 1
        - 跳过 ENCHANT_DAMAGE / ADD_DAMAGE（由 _finalize_enchant_buffs_after_damage_effect 消耗）
        - 跳过 EVADE（由 damage_service 闪避时消耗）
        - 跳过 debuff_immune（由 _consume_debuff_immune 阻挡 debuff 时消耗）
        - 跳过 DMG_INVULNERABLE（由伤害无效化逻辑消耗）
        - 跳过 carried_debuff（由 _process_enchant_damage_for_target 消耗）
        - 跳过 attack_limited > 0（由技能结束时统一消耗）
        - hit_limited 递减到 ≤0 时从 caster.buffs 移除

        Args:
            caster: 施法者
            _add_damage_buffs: 预收集的 ADD_DAMAGE buff 列表（保留参数，本方法不用）
            _enchant_buffs: 预收集的 ENCHANT_DAMAGE buff 列表（保留参数，本方法不用）
            _carried_debuff_buffs: 预收集的 carried_debuff buff 列表（保留参数，本方法不用）
        """
        for b in list(caster.buffs):
            if b.hit_limited > 0:
                if b.effect_type == SkillEffectType.ENCHANT_DAMAGE.value:
                    continue
                if b.effect_type == SkillEffectType.ADD_DAMAGE.value:
                    continue
                if b.effect_type == SkillEffectType.EVADE.value:
                    continue
                if b.effect_type in ("debuff_immune", "DebuffImmune"):
                    continue
                if b.effect_type == SkillEffectType.DMG_INVULNERABLE.value:
                    continue
                if getattr(b, 'hit_limited_flags', {}).get('carried_debuff'):
                    continue
                if b.attack_limited > 0:
                    continue
                # dmg_taken_down_threshold 是防御性buff (被攻击时减伤),
                # 由 damage_service 在防御者被击中时消耗, 不应在 caster 攻击时消耗.
                # 否则会导致 caster 自身的减伤buff在攻击时被错误消耗 (如 230428 サマータイム・ロマンス+)
                if b.effect_type == "dmg_taken_down_threshold":
                    continue
                b.hit_limited -= 1
                _log.info("[HIT_LIMITED] %s: caster buff %s hit_limited %d->%d",
                          caster.name, b.effect_type, b.hit_limited + 1, b.hit_limited)
                if b.hit_limited <= 0:
                    caster.buffs = [x for x in caster.buffs if x.buff_id != b.buff_id]
                    _log.info("[HIT_LIMITED] %s: caster buff %s EXPIRED (hit_limited reached 0)",
                              caster.name, b.effect_type)

    def _apply_damage_process_damage_links(
        self, caster: UnitState, effect_flags: dict, targets_hit: list,
        battlefield: BattlefieldState, total_damage: int) -> Tuple[int, list]:
        """处理 damage_link 转送（outgoing / bidirectional 方向），per-hit 结算。

        - 每hit独立计算transfer_dmg并独立经linker盾吸收
        - 每hit算作一次攻击（hit_count用于execute_skill中attack_limited消耗）
        - outgoing方向：源目标HP回退（基于总transfer_dmg）
        - is_sharing=True时：伤害共享，源目标不回退HP
        - 转送伤害不再递归link，不受减伤/增伤buff影响
        - 更新linker的cumulative_hp_damage / damage_taken_total
        - 更新caster.damage_dealt_total / total_damage（仅outgoing方向回退调整）
        - 计分追踪（scoring_tracker）
        - 收集damage_link_transfers供叙事日志输出（含hit_count字段）

        Args:
            caster: 施法者
            effect_flags: effect.flags 字典
            targets_hit: 每个目标的伤害信息列表（会被修改：hp_after/actual_damage/hits 等）
            battlefield: 战场状态
            total_damage: 当前累计伤害值

        Returns:
            (new_total_damage, damage_link_transfers) 二元组
        """
        _is_en_attack = bool(effect_flags.get('is_en_attack', False)) if effect_flags else False
        damage_link_transfers = []  # 收集链接伤害转移信息供叙事日志输出
        for target in targets_hit:
            target_unit = next((u for u in battlefield.get_all_units() if u.unit_id == target["target_id"]), None)
            if target_unit and target_unit.is_alive:
                # 读取独立存储的damage_links，仅处理outgoing和bidirectional方向
                active_links = [dl for dl in target_unit.damage_links
                                if dl.direction in ("outgoing", "bidirectional")]
                for dl in active_links:
                    linker = next((u for u in battlefield.get_all_units() if u.unit_id == dl.partner_unit_id), None)
                    if linker and linker.is_alive and linker.unit_id != target_unit.unit_id:
                        # 源目标承受的总伤害 = HP损失 + 盾/子单位吸收
                        source_total_dmg = target["actual_damage"] + target["shield_absorbed"]
                        if source_total_dmg <= 0:
                            continue

                        # === per-hit 结算：将总transfer_dmg按hit比例分配，每hit独立经linker盾吸收 ===
                        # 每hit的transfer都是一次独立攻击，应消耗linker盾的attack_limited
                        # 总transfer_dmg与原逻辑一致（int(source_total_dmg * pct/100)），
                        # 仅按hit比例分配到各hit用于per-hit盾吸收和attack_limited消耗
                        hits = target.get("hits") or []
                        hit_evades = target.get("hit_evades") or []

                        # 计算总transfer_dmg（与原逻辑一致）
                        transfer_dmg_total = int(source_total_dmg * dl.value / 100)
                        if transfer_dmg_total <= 0:
                            continue

                        # 按hit比例分配transfer_dmg到各hit
                        if hits:
                            raw_hit_totals = []
                            for _i in range(len(hits)):
                                _evaded = hit_evades[_i] if _i < len(hit_evades) else False
                                _raw = hits[_i] if not _evaded else 0
                                raw_hit_totals.append(max(0, _raw))
                            raw_sum = sum(raw_hit_totals)
                        else:
                            # 无hit信息时退化为单次结算（hit_count=1）
                            raw_hit_totals = [transfer_dmg_total]
                            raw_sum = transfer_dmg_total

                        if raw_sum <= 0:
                            # 所有hit都闪避或0伤害，但仍应转送（退化为单次）
                            per_hit_transfers = [transfer_dmg_total]
                        else:
                            per_hit_transfers = []
                            remaining = transfer_dmg_total
                            for _i in range(len(raw_hit_totals)):
                                if _i == len(raw_hit_totals) - 1:
                                    # 最后一个hit承接余数（避免整数截断误差）
                                    per_hit_transfers.append(remaining)
                                else:
                                    _ratio = raw_hit_totals[_i] / raw_sum
                                    _transfer = int(transfer_dmg_total * _ratio)
                                    per_hit_transfers.append(_transfer)
                                    remaining -= _transfer

                        # per-hit 转送伤害结算
                        total_transfer_dmg = 0
                        total_shield_absorbed = 0
                        linker_hp_before = linker.current_hp
                        transfer_hit_count = 0  # 实际造成伤害的hit数（用于attack_limited消耗）

                        for transfer_per_hit in per_hit_transfers:
                            if transfer_per_hit <= 0:
                                continue

                            transfer_hit_count += 1
                            total_transfer_dmg += transfer_per_hit

                            # linker盾吸收（per-hit独立结算，盾值耗尽后后续hit直接扣HP）
                            _shield_abs = 0
                            if _is_en_attack and linker.en_shield > 0:
                                _shield_abs = min(linker.en_shield, transfer_per_hit)
                                linker.en_shield -= _shield_abs
                            elif not _is_en_attack and linker.physical_shield > 0:
                                _shield_abs = min(linker.physical_shield, transfer_per_hit)
                                linker.physical_shield -= _shield_abs
                            elif linker.shield > 0:
                                _shield_abs = min(linker.shield, transfer_per_hit)
                                linker.shield -= _shield_abs
                            total_shield_absorbed += _shield_abs

                            _hp_dmg = transfer_per_hit - _shield_abs
                            if _hp_dmg > 0:
                                linker.current_hp = max(0, linker.current_hp - _hp_dmg)

                        if total_transfer_dmg <= 0:
                            continue

                        transfer_dmg = total_transfer_dmg
                        shield_absorbed = total_shield_absorbed

                        # outgoing方向（to_caster/to_primary_target）：源目标回退HP（伤害转移）
                        # is_sharing=True时：伤害共享，源目标不回退HP（如110071/210114）
                        # bidirectional方向（「共有」）：伤害复制，源目标不回退
                        source_hp_restored = 0
                        source_hp_before_for_log = target["hp_before"]
                        if dl.direction == "outgoing" and not dl.is_sharing:
                            source_hp_loss = target["hp_before"] - target["hp_after"]
                            # 剩余伤害 = 原始伤害 - 转移伤害
                            # 转移额与原目标余伤各自向下取整；不能用「总伤害−已取整转移额」
                            # 反推，否则无限小数部分会全部压到原目标，使其多掉 1 点。
                            # （55% 分伤：59169 应得 26626 + 32542，而非 26627 + 32542。）
                            remaining_dmg = source_total_dmg - transfer_dmg
                            if (transfer_dmg == transfer_dmg_total
                                    and len(per_hit_transfers) == 1
                                    and not target.get("shield_absorbed")
                                    and 0 < dl.value < 100):
                                remaining_dmg = int(source_total_dmg * (100 - dl.value) / 100)
                            # 源目标应该承受的HP损失 = min(剩余伤害, 源目标HP_before)
                            source_expected_hp_loss = min(remaining_dmg, target["hp_before"])
                            # 回退量 = 实际HP损失 - 应该HP损失
                            source_hp_restored = source_hp_loss - source_expected_hp_loss
                            if source_hp_restored > 0:
                                target_unit.current_hp = min(target_unit.max_hp, target_unit.current_hp + source_hp_restored)
                                # 更新target info（hp_after和actual_damage）
                                target["hp_after"] = target_unit.current_hp
                                target["actual_damage"] -= source_hp_restored
                                # 按比例减少hit_details，使[伤害]日志显示转移后的伤害
                                if source_total_dmg > 0:
                                    remaining_ratio = remaining_dmg / source_total_dmg
                                    if "hits" in target and target["hits"]:
                                        target["hits"] = [max(0, int(h * remaining_ratio)) for h in target["hits"]]
                                    if "hit_shield_absorbed" in target and target["hit_shield_absorbed"]:
                                        target["hit_shield_absorbed"] = [max(0, int(s * remaining_ratio)) for s in target["hit_shield_absorbed"]]
                                # 减少源目标的累计伤害和伤害总计（伤害转移后源目标实际承受的伤害减少）
                                target_unit.cumulative_hp_damage -= source_hp_restored
                                target_unit.damage_taken_total -= source_hp_restored
                                caster.damage_dealt_total -= source_hp_restored
                                total_damage -= source_hp_restored
                                # 计分追踪：减少源目标的伤害记录（伤害转移）
                                _scoring_tracker_adj = getattr(battlefield, 'scoring_tracker', None)
                                if _scoring_tracker_adj is not None:
                                    _target_side_adj = "ally" if target_unit.side.value == "ally" else "enemy"
                                    _scoring_tracker_adj.record_damage(
                                        source_id=caster.unit_id, source_name=caster.name,
                                        source_side="ally" if caster.side.value == "ally" else "enemy",
                                        target_id=target_unit.unit_id, target_name=target_unit.name,
                                        target_side=_target_side_adj,
                                        actual_damage=-source_hp_restored, shield_absorbed=0,
                                    )
                                _log.info("[DAMAGE_LINK_TRANSFER] %s: HP restored %d (transfer mode, %.0f%%), hp %d->%d, remaining_dmg=%d",
                                          target_unit.name, source_hp_restored, dl.value,
                                          target_unit.current_hp - source_hp_restored, target_unit.current_hp, remaining_dmg)

                        linker.damage_taken_total += transfer_dmg
                        total_damage += transfer_dmg
                        _log.info("[DAMAGE_LINK] %s -> %s: transferred %d dmg (%s, %.0f%% of %d, %d hits), shield_absorbed=%d, linker hp %d->%d",
                                  target_unit.name, linker.name, transfer_dmg,
                                  "EN" if _is_en_attack else "物理", dl.value,
                                  source_total_dmg, transfer_hit_count,
                                  shield_absorbed, linker_hp_before, linker.current_hp)
                        # 累计伤害更新（用于触发on_cumulative_damage类PS）
                        link_hp_loss = linker_hp_before - linker.current_hp
                        if link_hp_loss > 0:
                            linker.cumulative_hp_damage += link_hp_loss
                            # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                            linker._damage_taken_in_action = getattr(linker, '_damage_taken_in_action', 0) + link_hp_loss
                        # 计分追踪
                        _scoring_tracker = getattr(battlefield, 'scoring_tracker', None)
                        if _scoring_tracker is not None:
                            _linker_side = "ally" if linker.side.value == "ally" else "enemy"
                            _target_side = "ally" if target_unit.side.value == "ally" else "enemy"
                            _scoring_tracker.record_damage(
                                source_id=target_unit.unit_id, source_name=target_unit.name, source_side=_target_side,
                                target_id=linker.unit_id, target_name=linker.name, target_side=_linker_side,
                                actual_damage=transfer_dmg, shield_absorbed=shield_absorbed,
                            )
                        # 收集叙事日志信息（含hit_count，供execute_skill中attack_limited per-hit消耗）
                        damage_link_transfers.append({
                            "source_target_id": target["target_id"],
                            "source_target_name": target_unit.name,
                            "linker_id": linker.unit_id,
                            "linker_name": linker.name,
                            "transfer_dmg": transfer_dmg,
                            "shield_absorbed": shield_absorbed,
                            "hit_count": transfer_hit_count,
                            "hp_before": linker_hp_before,
                            "hp_after": linker.current_hp,
                            "max_hp": linker.max_hp,
                            "damage_type": "EN" if _is_en_attack else "物理",
                            "link_value": dl.value,
                            "source_total_damage": source_total_dmg,
                            "source_hp_restored": source_hp_restored,
                            "source_hp_before": source_hp_before_for_log,
                            "source_hp_after": target_unit.current_hp,
                            "source_max_hp": target_unit.max_hp,
                            "direction": dl.direction,
                            "is_sharing": dl.is_sharing,
                        })

        return total_damage, damage_link_transfers

    def _apply_damage_process_reflect(
        self, caster: UnitState, targets_hit: list,
        battlefield: BattlefieldState) -> list:
        """处理 reflect_damage 反射（cover 替换位置的伤害）。

        涵盖原 _apply_damage L4053-L4106 逻辑：
        - 仅 _cover_replaced_indices 中的 target 才反射（cover 替换位置）
        - 反射伤害 = cover者承受的总伤害（HP损失+盾吸收+子单位吸收）× reflect_rate%
        - 反射伤害不被盾吸收（直接扣 caster HP），不享受减伤
        - 反射伤害不再被反射（无递归）
        - 更新 caster.damage_taken_total / coverer.damage_dealt_total
        - 计分追踪（scoring_tracker）

        Args:
            caster: 施法者（被反射的目标）
            targets_hit: 每个目标的伤害信息列表
            battlefield: 战场状态

        Returns:
            reflect_transfers: 反射伤害信息列表，供叙事日志输出
        """
        reflect_transfers = []
        cover_indices = getattr(self, '_cover_replaced_indices', set())
        if cover_indices and caster.is_alive:
            for target_idx in cover_indices:
                if target_idx >= len(targets_hit):
                    continue
                tgt_info = targets_hit[target_idx]
                coverer_id = tgt_info.get("target_id")
                coverer = next((u for u in battlefield.get_all_units() if u.unit_id == coverer_id), None)
                if not coverer or not coverer.is_alive or coverer.reflect_rate <= 0:
                    continue
                # cover者承受的总伤害 = HP损失 + 盾/子单位吸收（与dmg_result.total_damage一致，不含溢出）
                source_total_dmg = tgt_info.get("actual_damage", 0) + tgt_info.get("shield_absorbed", 0)
                if source_total_dmg <= 0:
                    continue
                reflect_dmg = int(source_total_dmg * coverer.reflect_rate / 100)
                if reflect_dmg <= 0:
                    continue
                # 代受后的反伤仍是一次伤害结算：普通护盾先吸收，只有剩余部分进入 HP。
                # 实机 230224：普通盾 52,101→21,830、HP 不变。这里只承诺普通盾池；
                # 存在属性盾或带特殊生命周期的盾时维持旧路径，避免误改未验证机制。
                _blocked = 0
                _plain_shield = not (caster.physical_shield or caster.en_shield)
                for _sb in caster.buffs:
                    if (getattr(_sb, 'sub_unit_hp', 0) > 0
                            or (_sb.effect_type in ('shield', 'Shield')
                                and any(getattr(_sb, _f, None) for _f in (
                                    'attack_limited', 'hit_limited', 'layer_group',
                                    'remove_when_depleted', 'linked_buff_id',
                                    'shield_damage_only', 'shield_decay_pct')))):
                        _plain_shield = False
                        break
                if _plain_shield and caster.shield > 0:
                    _blocked = min(caster.shield, reflect_dmg)
                    caster.shield -= _blocked
                    reflect_dmg -= _blocked
                caster_hp_before = caster.current_hp
                # 吸收后的余量进入 HP；反伤本身不再吃减伤，也不再被二次反射。
                if reflect_dmg > 0:
                    caster.current_hp = max(0, caster.current_hp - reflect_dmg)
                caster.damage_taken_total += reflect_dmg
                coverer.damage_dealt_total += reflect_dmg
                _log.info("[REFLECT_DAMAGE] %s -> %s: reflected %d to HP + %d to shield (%.0f%% of %d [hp:%d+shield:%d]), caster hp %d->%d",
                          coverer.name, caster.name, reflect_dmg, _blocked, coverer.reflect_rate,
                          source_total_dmg, tgt_info.get("actual_damage", 0), tgt_info.get("shield_absorbed", 0),
                          caster_hp_before, caster.current_hp)
                # 计分追踪
                _scoring_tracker = getattr(battlefield, 'scoring_tracker', None)
                if _scoring_tracker is not None:
                    _coverer_side = "ally" if coverer.side.value == "ally" else "enemy"
                    _caster_side = "ally" if caster.side.value == "ally" else "enemy"
                    _scoring_tracker.record_damage(
                        source_id=coverer.unit_id, source_name=coverer.name, source_side=_coverer_side,
                        target_id=caster.unit_id, target_name=caster.name, target_side=_caster_side,
                        actual_damage=reflect_dmg, shield_absorbed=_blocked,
                        overflow=reflect_dmg if _caster_side == "enemy" else 0,
                    )
                reflect_transfers.append({
                    "coverer_id": coverer.unit_id,
                    "coverer_name": coverer.name,
                    "attacker_id": caster.unit_id,
                    "attacker_name": caster.name,
                    "reflect_dmg": reflect_dmg,
                    "shield_absorbed": _blocked,
                    "hp_before": caster_hp_before,
                    "hp_after": caster.current_hp,
                    "max_hp": caster.max_hp,
                    "reflect_rate": coverer.reflect_rate,
                    "source_total_damage": source_total_dmg,
                })

        return reflect_transfers

    def _crit_trigger_suppressed(self) -> bool:
        """执行中の技能が suppress_own_crit_triggers を持つ場合、その伤害暴击を
        暴击触发器として登録しない。

        152301 PS1 130192「やるじゃない、乗ったわ！」のため：
        「ご指名」状態の敵への味方の攻撃が会心になるたびに自身が追撃するが、
        追撃そのものが会心になると再び自分自身の追撃を呼んでしまい、
        フルクリティカル時に無限追撃になる。そのため PS1 自身の暴击は
        トリガーとして登録しない（AS1 等その他スキルの暴击は従来どおり登録される）。
        """
        sid = self._current_skill_id
        if not sid or not self.data_loader:
            return False
        try:
            parsed = self.data_loader.get_parsed_skill_data(sid)
        except Exception:
            return False
        return bool(parsed.get('suppress_own_crit_triggers')) if parsed else False

    # ==================== 层数盾(layer shield) ====================
    # 152301 AS2 120187「次ッ！次ッ！まとめて次ッ！」Lv11+:
    #   「自身に対し最大HP×25%のシールドを付与し…シールドは1回攻撃を受けると消滅する」
    # AS冷却0のため盾は何层でも重なる。1回の攻撃で消費されるのは
    #   **1层のみ** で、残りの层は保持される（用户指定）。
    # 各层は layer_group で「盾buff + 会心率/会心ダメージbuff」を束ね、
    # 消耗时は同组をまとめて落とす（「バフはシールドと同時に消滅する」）。

    def _deduct_shield_layer_amount(self, target: UnitState, amount: int) -> None:
        """通用盾(shield)が吸收されたとき、盾buffの残留盾量（shield_amount）を減算する。

        层数盾では BuffState.shield_amount を「その层の残量」として維持し、
        层消耗時にその残量だけ target.shield から差し引く。
        非层盾でも remove_when_depleted 盾（130200）は残量追跡が必要なため、
        同じ減算を適用する（それ以外の盾 buff は挙動不変＝本メソッドで何もしない）。
        """
        if amount <= 0:
            return
        remaining = amount
        for b in list(getattr(target, 'buffs', []) or []):
            if remaining <= 0:
                break
            if not (getattr(b, 'layer_group', '') or getattr(b, 'remove_when_depleted', False)):
                continue
            if b.effect_type not in ("shield", "Shield"):
                continue
            cur = max(0, int(getattr(b, 'shield_amount', 0)))
            take = min(cur, remaining)
            if take:
                b.shield_amount = cur - take
                remaining -= take

    # ==================== 盾耗尽即失効（130200 プレイコール） ====================
    # 「ステルスと『偵察』は解除不可だが、シールドの消滅と同時に解除される」。
    # 既有联动机制（aura_service.check_expiration）只在 buff **到期**（duration==0）时
    # 触发 linked_buff_id / linked_mark 级联，而「盾被打空」并不改 duration，
    # 因此盾被吸收至 0 后联动对象会残留。这里在每次盾值下降后补一次「耗尽」判定：
    # 仅处理 flags.remove_when_depleted=true 的盾（不影响既有 shield 行为）。

    def _expire_depleted_shields(self, unit: UnitState) -> None:
        """将残留盾值归零的 remove_when_depleted 盾 buff 标记为过期并触发联动清理。

        调用点：主伤害/次级伤害/自伤等所有 target.shield 扣减路径。
        判定用 BuffState.shield_amount（该盾贡献的残留值），不用 unit.shield 总量，
        避免「其他来源的盾还剩」时误清本源盾。
        """
        if not self.aura_service or unit is None:
            return
        depleted = [b for b in list(getattr(unit, 'buffs', []) or [])
                    if getattr(b, 'remove_when_depleted', False)
                    and b.effect_type in ("shield", "Shield")
                    and b.duration != 0
                    and max(0, int(getattr(b, 'shield_amount', 0))) <= 0]
        if not depleted:
            return
        for b in depleted:
            b.duration = 0
            _log.info("[SHIELD_DEPLETED] %s: shield '%s' depleted -> expired (linked buffs will cascade)",
                      unit.name, getattr(b, 'name', '') or b.effect_type)
        # 复用既有到期清理：会执行 linked_buff_id 正向/反向级联与 linked_mark 级联
        try:
            self.aura_service.check_expiration(unit)
        except (AttributeError, TypeError):
            pass

    def _consume_one_shield_layer(self, target: UnitState) -> bool:
        """層数盾を1层だけ消費する。消费されたらTrue。

        最早に付与された1层（buff列表顺序 = 付与顺序）を選び、その层の残留盾値だけ
        target.shield から差し引き、同じ layer_group の buff/debuff をまとめて除去する。
        残りの层はそのまま保持される。
        """
        layer_buffs = [b for b in list(getattr(target, 'buffs', []) or [])
                       if getattr(b, 'layer_group', '')
                       and b.effect_type in ("shield", "Shield")]
        if not layer_buffs:
            return False
        victim = layer_buffs[0]
        group = victim.layer_group
        remaining_shield = max(0, int(getattr(victim, 'shield_amount', 0)))
        removed_shield = 0
        if remaining_shield > 0 and target.shield > 0:
            removed_shield = min(remaining_shield, target.shield)
            target.shield -= removed_shield
        target.buffs = [b for b in target.buffs if getattr(b, 'layer_group', '') != group]
        target.debuffs = [d for d in target.debuffs if getattr(d, 'layer_group', '') != group]
        _layer_count = len([b for b in target.buffs
                            if getattr(b, 'layer_group', '')
                            and b.effect_type in ("shield", "Shield")])
        _log.info("[SHIELD_LAYER] %s: layer consumed group=%s removed_shield=%d remaining_layers=%d (shield_total=%d)",
                  target.name, group, removed_shield, _layer_count, target.shield)
        return True

    def _apply_damage_defer_crit_triggers(self, deferred_crit_actions: list) -> None:
        """收集延迟暴击触发器到 _pending_crit_triggers（在 execute_skill 末尾统一触发）。

        涵盖原 _apply_damage L4115-L4135 逻辑：
        - 仅当 deferred_crit_actions 非空 + 有 trigger_service + 无递归保护时触发
        - 同一 caster 的 crit_count 累加（每技能仅触发一次 PS，但 crit_counter 按 hit 数累加）
        - crit_target 取最新暴击目标（多目标暴击时取最后的目标）

        Args:
            deferred_crit_actions: 延迟暴击触发器列表，每项为 (caster, battlefield, crit_count, crit_target)
        """
        if deferred_crit_actions and self.trigger_service and not self._recursion_guard:
            self._recursion_guard = True
            try:
                for entry in deferred_crit_actions:
                    c, bf = entry[0], entry[1]
                    crit_count = entry[2] if len(entry) > 2 else 1
                    # 暴击目标（最新の暴击目标を保持、PS 130096等のcrit_target使用PSのため）
                    crit_target = entry[3] if len(entry) > 3 else None
                    # 收集到技能级别的列表，延迟到execute_skill末尾统一触发
                    # 同一caster的crit_count累加（每技能仅触发一次PS，但crit_counter按hit数累加）
                    # crit_targetは最新の暴击目標で上書き（多目標暴击時は最後の目標を使用）
                    existing = next((ca for ca in self._pending_crit_triggers if ca[0].unit_id == c.unit_id), None)
                    if existing:
                        # 累加crit_count, 更新crit_target为最新
                        updated = (existing[0], existing[1], existing[2] + crit_count, crit_target)
                        self._pending_crit_triggers = [ca for ca in self._pending_crit_triggers if ca[0].unit_id != c.unit_id]
                        self._pending_crit_triggers.append(updated)
                    else:
                        self._pending_crit_triggers.append((c, bf, crit_count, crit_target))
            finally:
                self._recursion_guard = False

    def _prepare_enchant_buffs_for_damage_effect(self, caster: UnitState) -> tuple:
        """Collect enchant-related buff lists and initialize per-target cache.

        Returns (sub_unit_buffs, add_damage_buffs, enchant_buffs, carried_debuff_buffs).
        Initializes self._per_target_enchant_cache to a dict if any buffs exist, else None.
        """
        enchant_buffs = [b for b in caster.buffs if b.effect_type == SkillEffectType.ENCHANT_DAMAGE.value]
        add_damage_buffs = [b for b in caster.buffs if b.effect_type == SkillEffectType.ADD_DAMAGE.value]
        sub_unit_buffs = [b for b in caster.buffs if b.effect_type == SkillEffectType.SUB_UNIT.value and b.value > 0]
        carried_debuff_buffs = [b for b in caster.buffs
                                if getattr(b, 'hit_limited_flags', {}).get('carried_debuff')]
        if not enchant_buffs and not add_damage_buffs and not carried_debuff_buffs and not sub_unit_buffs:
            self._per_target_enchant_cache = None
            return sub_unit_buffs, add_damage_buffs, enchant_buffs, carried_debuff_buffs

        _log.info("[ENCHANT_DMG] %s: prepared %d enchant_damage + %d add_damage + %d carried_debuff + %d sub_unit buffs",
                  caster.name, len(enchant_buffs), len(add_damage_buffs), len(carried_debuff_buffs), len(sub_unit_buffs))
        for i, sb in enumerate(sub_unit_buffs):
            _log.info("[ENCHANT_DMG] %s: sub_unit[%d] name='%s' value=%.1f hp=%d/%d source=%s",
                      caster.name, i, sb.name, sb.value, sb.sub_unit_hp, sb.sub_unit_max_hp, sb.source_unit_id)
        self._per_target_enchant_cache = {
            "enchant_targets": [],
            "splash_targets": [],
            "carried_debuff_targets": [],
            "damage_delta": 0,
        }
        return sub_unit_buffs, add_damage_buffs, enchant_buffs, carried_debuff_buffs

    def _absorb_secondary_shields(self, target: UnitState, damage: int,
                                   is_en_damage: bool) -> tuple:
        """次级伤害（子单位/追加/附魔）的盾吸收：EN盾→物理盾→通用盾（与主伤害一致）。

        Returns:
            (shield_absorbed, remaining): remaining为应打到HP的量
        """
        shield_absorbed = 0
        remaining = damage
        if is_en_damage and target.en_shield > 0 and remaining > 0:
            if remaining <= target.en_shield:
                shield_absorbed += remaining
                target.en_shield -= remaining
                remaining = 0
            else:
                shield_absorbed += target.en_shield
                remaining -= target.en_shield
                target.en_shield = 0
        if not is_en_damage and remaining > 0 and target.physical_shield > 0:
            if remaining <= target.physical_shield:
                shield_absorbed += remaining
                target.physical_shield -= remaining
                remaining = 0
            else:
                shield_absorbed += target.physical_shield
                remaining -= target.physical_shield
                target.physical_shield = 0
        if remaining > 0 and target.shield > 0:
            _layer_gen_before = target.shield
            if remaining <= target.shield:
                shield_absorbed += remaining
                target.shield -= remaining
                remaining = 0
            else:
                shield_absorbed += target.shield
                remaining -= target.shield
                target.shield = 0
            # 層数盾: 各层残留盾量を同期減算
            self._deduct_shield_layer_amount(target, _layer_gen_before - target.shield)
        # 130200 プレイコール: 盾被打空时同步结算「盾消失」的联动解除
        if shield_absorbed > 0:
            self._expire_depleted_shields(target)
        return shield_absorbed, remaining

    def _process_enchant_damage_for_target(self, caster: UnitState, target_info: dict,
                                            battlefield: BattlefieldState,
                                            sub_unit_buffs: list, add_damage_buffs: list,
                                            enchant_buffs: list, carried_debuff_buffs: list) -> int:
        """Process enchant-related damage for a single target.

        Crit is shared from main attack: force_crit = any(target_info.get("hit_crits", [])).
        Appends results to self._per_target_enchant_cache.
        Returns total damage delta for this target.
        """
        # 若无任何附魔类buff，_prepare_enchant_buffs_for_damage_effect 将 cache 设为 None，跳过处理
        if self._per_target_enchant_cache is None:
            return 0
        target = next((u for u in battlefield.get_all_units() if u.unit_id == target_info.get("target_id")), None)
        if not target:
            return 0

        # 暴击共享: 主攻击n hit中任意1hit暴击，附魔/子单位/追加伤害固定为暴击
        force_crit = any(target_info.get("hit_crits", []))

        target_evades = target_info.get("hit_evades", [])
        fully_evaded = bool(target_evades) and all(target_evades)
        is_overkill = (not target.is_alive) and (target_info.get("hp_before", 0) <= 0)
        # sub_unit/add_damage/enchant skip on full-evade or OVERKILL; carried_debuff uses own check
        skip_damage_buffs = fully_evaded or is_overkill

        total_damage_delta = 0

        # === 追加伤害/附魔伤害/子单位伤害：按 buff 施加顺序(caster.buffs 顺序)交错结算 ===
        # 越早施加的 buff 越先结算，后施加的后结算（不再是固定 子单位→追加→附魔）
        _ord_sub_ids = {id(b) for b in sub_unit_buffs}
        _ord_add_ids = {id(b) for b in add_damage_buffs}
        _ord_ench_ids = {id(b) for b in enchant_buffs}
        _ord_seq = []
        for _ord_b in caster.buffs:
            if id(_ord_b) in _ord_sub_ids:
                _ord_seq.append(("sub", _ord_b))
            elif id(_ord_b) in _ord_add_ids:
                _ord_seq.append(("add", _ord_b))
            elif id(_ord_b) in _ord_ench_ids:
                _ord_seq.append(("ench", _ord_b))
        for _ord_kind, _ord_buff in _ord_seq:
            if _ord_kind == "sub":
                sub_buff = _ord_buff
                if sub_buff.sub_unit_hp <= 0:
                    _log.info("[SUB_UNIT_DMG] %s: skipping sub_unit '%s' (HP=0)", caster.name, sub_buff.name)
                    continue
                # Skip SubUnits created in the current skill (they should not attack on the turn they're summoned)
                if sub_buff.buff_id in self._newly_created_sub_unit_ids:
                    _log.info("[SUB_UNIT_DMG] %s: skipping sub_unit '%s' (just created this turn)", caster.name, sub_buff.name)
                    continue
                # Sub-unit damage formula:
                # max(0, snapshot_atk × 威力% + min(0, a_atk - b_def)) * 1.5(crit) * a_dealt * b_received
                # （实测修正，见 11.53：威力%只作用于 snapshot_atk，攻防差缺项在威力之外）
                # where a = source unit (main unit), b = target (enemy)
                source_unit_id = sub_buff.source_unit_id
                snapshot_atk = sub_buff.caster_attack  # ATK snapshotted when SubUnit was created
                source_unit = None
                a_atk = snapshot_atk  # fallback
                for u in battlefield.get_all_units():
                    if u.unit_id == source_unit_id:
                        a_atk = self.damage_service._calculate_final_stat(u, "attack")
                        source_unit = u
                        break
                # 暴击率使用持有者(caster)的当前暴击率（仅用于日志，实际暴击由force_crit决定）
                a_crit_rate = self.damage_service._calculate_crit_rate(caster)
                power_pct = sub_buff.value / 100.0
                _log.info("[SUB_UNIT_DMG] %s: sub_unit '%s' source_id=%s snapshot_atk=%d a_atk=%d power=%.1f%% crit_rate=%.4f(from caster)",
                          caster.name, sub_buff.name, source_unit_id, snapshot_atk, a_atk, power_pct * 100, a_crit_rate)

                # per-target: skip_damage_buffs covers fully_evaded and is_overkill
                if skip_damage_buffs:
                    _log.info("[SUB_UNIT_DMG] %s: skipping sub_unit '%s' for %s (fully_evaded=%s is_overkill=%s)",
                              caster.name, sub_buff.name, target.name, fully_evaded, is_overkill)
                    continue
                if not target.is_alive:
                    _log.info("[SUB_UNIT_DMG] %s: skipping target %s (alive=%s)",
                              caster.name, target_info.get("target_id"), target.is_alive)
                    continue

                b_def = self.damage_service._calculate_final_stat(target, "defense")

                # 子单位伤害公式: max(0, snapshot_atk × 威力% + min(0, a_atk - b_def))
                # ★实测修正（同 11.53 附魔伤害）: 威力% 只作用于子单位自身攻击力(snapshot_atk)；
                #   攻防差缺项 min(0, a_atk - b_def) 在威力之外按 1:1 计入，不被威力缩放。
                #   旧式 base = max(0, snapshot_atk + min(0, a_atk - b_def)) 后整体乘威力，会多算
                #   (1 - 威力%) × |缺项| × 乘区。
                def_deficit = min(0, a_atk - b_def)
                base = max(0.0, snapshot_atk * power_pct + def_deficit)

                dmg = base

                # 暴击共享: force_crit = any(hit_crits)，暴伤固定1.5倍
                self.damage_service._crit_context = {
                    'source': 'sub_unit',
                    'attacker_name': caster.name,
                    'attacker_id': caster.unit_id,
                    'target_name': target.name,
                    'target_id': target.unit_id,
                    'skill_name': self._get_skill_name(self._current_skill_id),
                    'skill_id': self._current_skill_id,
                    'hit_number': 1,
                    'total_hits': 1,
                    'cannot_crit': False,
                    'sub_unit_name': sub_buff.name if hasattr(sub_buff, 'name') else '',
                }
                is_sub_crit = force_crit
                if is_sub_crit:
                    dmg *= 1.5

                # 子单位伤害类型取决于赋予源(source_unit)的character_type: EN(2)=能量, 其他=物理
                # （与ADD_DAMAGE/ENCHANT一致：伤害类型看赋予源；限定类型的乘区buff按此过滤）
                sub_source_char_type = getattr(source_unit, 'character_type', 1) if source_unit else 1
                sub_damage_element = 2 if sub_source_char_type == 2 else 1
                # a增减伤区 (持有者的给予伤害倍率，子单位伤害应继承持有者造伤乘区，按伤害类型过滤)
                # 与附魔伤害一致使用caster，而非source_unit(创建者)
                target_hp_before_attack = target_info.get("hp_before", target.current_hp)
                a_dealt_mult = self.damage_service._get_damage_dealt_multiplier(
                    caster, target, damage_element=sub_damage_element,
                    defender_hp_for_condition=target_hp_before_attack)
                # b增减伤区 (被攻击对象的受击增减伤倍率，攻击时即时套用，按伤害类型过滤)
                b_received_mult = self.damage_service._get_damage_received_multiplier(
                    target, damage_element=sub_damage_element, attacker=caster)
                # 属性克制因子：子单位是否克制看「持有者(caster)」的属性，而非赋予来源(source_unit)。
                # 与 ADD_DAMAGE / ENCHANT 追加伤害路径一致。
                # 依据（dist/Izanami Lab/.../step_crit_console_tactical_20261019_180332.txt，
                # 该版本伤害与实战完全吻合）：同一个 source_id(F_100303) 施加的 願い星，
                # 在不同持有者上克制系数各异（心色=1.25 / 繋がり合う母娘の絆=1.41 / 唯一無二=1.33），
                # 说明克制按**持有者**判定。曾误改为 source_unit，使子单位伤害整体偏移。
                advantage = self.damage_service._get_attribute_factor(caster.element, target.element, caster)

                dmg *= a_dealt_mult * b_received_mult * advantage
                # 子单位伤害乘入了持有者 dealt_mult → 本次攻击已消耗减伤乘区
                self._dealt_mult_applied_this_skill = True

                # guard减伤：含旧版buff guard与新版特殊机制guard（standalone架势/cover附带），
                # 与damage/HP比例伤害路径一致（_get_guard_multiplier统一判定）
                guard_mult = self.damage_service._get_guard_multiplier(target)
                if guard_mult != 1.0:
                    dmg *= guard_mult

                extra_dmg = max(1, int(dmg))
                # 混乱减免：子单位追加伤害也受混乱减免影响（召唤者混乱时）
                if getattr(caster, 'is_confused', False):
                    confusion_buff = self.damage_service._get_confusion_buff(caster)
                    if confusion_buff and confusion_buff.confusion_dmg_reduction > 0:
                        orig_extra = extra_dmg
                        extra_dmg = max(1, int(extra_dmg * (1 - confusion_buff.confusion_dmg_reduction / 100.0)))
                        _log.info("[SUB_UNIT_DMG] CONFUSION reduction: %d -> %d (-%.1f%%)",
                                  orig_extra, extra_dmg, confusion_buff.confusion_dmg_reduction)
                hp_before = target.current_hp

                # 盾吸收：EN盾→物理盾→通用盾（与主伤害一致；伤害类型取赋予源character_type）
                shield_absorbed, remaining = self._absorb_secondary_shields(
                    target, extra_dmg, sub_damage_element == 2)

                # Apply remaining damage to HP
                target.current_hp = max(0, target.current_hp - remaining)
                hp_loss = hp_before - target.current_hp
                if hp_loss > 0:
                    target.cumulative_hp_damage += hp_loss
                    # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                    target._damage_taken_in_action = getattr(target, '_damage_taken_in_action', 0) + hp_loss
                    self._per_hit_hp_losses.setdefault(target.unit_id, []).append(hp_loss)
                total_damage_delta += extra_dmg
                # 统计/计分：仅计实际扣HP的部分（盾吸收不计入，与主伤害路径一致）
                _hp_portion = extra_dmg - shield_absorbed
                caster.damage_dealt_total += _hp_portion
                target.damage_taken_total += _hp_portion

                # 计分追踪：记录子单位伤害（actual_damage=扣HP部分，盾吸收单独记录）
                tracker = getattr(battlefield, 'scoring_tracker', None)
                if tracker is not None:
                    source_side = "ally" if caster.side.value == "ally" else "enemy"
                    target_side = "ally" if target.side.value == "ally" else "enemy"
                    tracker.record_damage(
                        source_id=caster.unit_id, source_name=caster.name, source_side=source_side,
                        target_id=target.unit_id, target_name=target.name, target_side=target_side,
                        actual_damage=_hp_portion, shield_absorbed=shield_absorbed,
                    )

                # RDPS 归因：子单位伤害（基线分解归因）
                # 注意：base_diff 为「已含威力%的基础值」（与附魔路径一致，见 11.53）
                sub_calc_detail = {
                    "snapshot_atk": snapshot_atk,
                    "a_atk": a_atk,
                    "b_def": b_def,
                    "def_deficit": def_deficit,
                    "base_diff": base,
                    "power_pct": power_pct * 100,
                    "crit_factor": 1.5 if is_sub_crit else 1.0,
                    "a_dealt_mult": a_dealt_mult,
                    "b_received_mult": b_received_mult,
                    "advantage": advantage,
                    "guard_mult": guard_mult,
                    "damage_element": sub_damage_element,
                    "main_hit_count": len(target_info.get("hit_crits") or []) or 1,
                }
                rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
                if rdps_tracker is not None and extra_dmg > 0:
                    rdps_tracker.record_damage_with_attribution(
                        caster=caster, target=target, actual_damage=extra_dmg,
                        damage_type="sub_unit",
                        enchant_source_id=sub_buff.source_unit_id,
                        battlefield=battlefield, damage_service=self.damage_service,
                        enchant_buff=sub_buff, calc_detail=sub_calc_detail,
                    )

                self._per_target_enchant_cache["enchant_targets"].append({
                    "target_id": target.unit_id,
                    "target": target.unit_id,
                    "hp_before": hp_before,
                    "hp_after": target.current_hp,
                    "actual_damage": extra_dmg,
                    "damage": extra_dmg,
                    "shield_absorbed": shield_absorbed,
                    "crit": is_sub_crit,
                    "hits": [extra_dmg],
                    "hit_crits": [is_sub_crit],
                    "sub_unit_name": sub_buff.name,
                    # 持有者 = caster（子单位挂在 caster 身上）。游戏侧把子单位伤害的
                    # SourcePawn 记成持有者，叙事缺这一项时对比器无法还原 (src,dst)。
                    "sub_unit_owner": caster.name,
                    "calc_detail": sub_calc_detail,
                })

                _log.info("[SUB_UNIT_DMG] %s sub_unit '%s' -> %s: extra=%d shield=%d (snapshot_atk=%d a_atk=%d b_def=%d def_deficit=%d base=%.1f power=%.1f%% elem=%d crit=%s advantage=%.2f a_dealt=%.4f b_received=%.4f) hp: %d->%d",
                          caster.name, sub_buff.name, target.name, extra_dmg, shield_absorbed, snapshot_atk, a_atk, b_def,
                          def_deficit, base,
                          power_pct * 100, sub_damage_element, is_sub_crit, advantage, a_dealt_mult, b_received_mult,
                          hp_before, target.current_hp)

                # add_status_to_attack: 子機追加伤害时同时施加debuff（如spd_down）
                sub_hlf = getattr(sub_buff, 'hit_limited_flags', {}) or {}
                add_status_info = sub_hlf.get('add_status_to_attack') if sub_hlf else None
                if add_status_info and target.is_alive:
                    status_name = add_status_info.get('status', 'spd_down')
                    status_value = add_status_info.get('value', 0)
                    # value=0时不施加debuff（Lv1-10时spd=0，不触发降速）
                    if status_value and status_value > 0:
                        status_duration = add_status_info.get('duration', 1)
                        # 映射status名称到effect_type
                        status_effect_map = {
                            'spd_down': SkillEffectType.STATUS_SPEED.value,
                            'atk_down': SkillEffectType.STATUS_ATTACK.value,
                            'def_down': SkillEffectType.STATUS_DEFENSE.value,
                        }
                        status_et = status_effect_map.get(status_name, SkillEffectType.STATUS_SPEED.value)
                        status_aura = BuffState(
                            buff_id=f"{caster.unit_id}_SubUnitStatus_{target.unit_id}_{sub_buff.buff_id[-8:]}",
                            name=f"SubUnit_{status_name}",
                            effect_type=status_et,
                            value=status_value,
                            duration=status_duration,
                            timing_type=AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value,
                            source_unit_id=sub_buff.source_unit_id,
                            source_skill_id=sub_buff.source_skill_id,
                            caster_attack=0,
                            is_debuff=True,
                            is_stackable=add_status_info.get('stackable', False),
                        )
                        self.aura_service.add_aura(target, status_aura)
                        _log.info("[SUB_UNIT_DMG] %s: sub_unit '%s' add_status_to_attack %s(%.1f) -> %s (dur=%d)",
                                  caster.name, sub_buff.name, status_name, status_value, target.name, status_duration)
            # 追加伤害 (ADD_DAMAGE): ATK使用buff来源施法时的快照攻击力(ab.caster_attack)
            # 暴击率/给予伤害倍率/属性克制仍使用被附魔者(holder)的实时属性
            # 公式: max(0, source_atk × 威力% + min(0, source_atk - c_def))（实测修正，见 11.53）
            elif _ord_kind == "add":
                ab = _ord_buff
                source_atk = ab.caster_attack if ab.caster_attack > 0 else self.damage_service._calculate_final_stat(caster, "attack")
                holder_crit_rate = self.damage_service._calculate_crit_rate(caster)
                power_pct = ab.value / 100.0

                # per-target: skip_damage_buffs covers fully_evaded and is_overkill
                if skip_damage_buffs:
                    _log.info("[ADD_DMG] %s: skipping add_damage for %s (fully_evaded=%s is_overkill=%s)",
                              caster.name, target.name, fully_evaded, is_overkill)
                    continue

                c_def = self.damage_service._calculate_final_stat(target, "defense")

                # 追加伤害公式: max(0, source_atk × 威力% + min(0, source_atk - c_def))
                # ★实测修正（同 11.53 附魔伤害）: 威力% 只作用于快照攻击力(source_atk)；
                #   攻防差缺项 min(0, source_atk - c_def) 在威力之外按 1:1 计入，不被威力缩放。
                #   旧式 base = max(0, source_atk + min(0, source_atk - c_def)) 后整体乘威力，会多算
                #   (1 - 威力%) × |缺项| × 乘区。
                def_deficit = min(0, source_atk - c_def)
                base = max(0.0, source_atk * power_pct + def_deficit)

                dmg = base

                # 暴击共享: force_crit = any(hit_crits)，暴伤固定1.5倍
                self.damage_service._crit_context = {
                    'source': 'add_damage',
                    'attacker_name': caster.name,
                    'attacker_id': caster.unit_id,
                    'target_name': target.name,
                    'target_id': target.unit_id,
                    'skill_name': self._get_skill_name(self._current_skill_id),
                    'skill_id': self._current_skill_id,
                    'hit_number': 1,
                    'total_hits': 1,
                    'cannot_crit': False,
                }
                is_add_crit = force_crit
                if is_add_crit:
                    dmg *= 1.5

                # 伤害类型取决于追加伤害「赋予来源」的character_type: EN(2)=能量, 其他=物理
                # 与附魔伤害一致（跟随赋予来源，而非持有者）；
                # 如心色見つめるムードメーカー(敏捷/物理)赋予的追加伤害为物理伤害
                add_source_unit = None
                for u in battlefield.get_all_units():
                    if u.unit_id == getattr(ab, 'source_unit_id', None):
                        add_source_unit = u
                        break
                add_damage_element = 2 if (add_source_unit and getattr(add_source_unit, 'character_type', 0) == 2) else 1
                # 持有者の给予伤害倍率（按伤害类型过滤）
                target_hp_before_attack = target_info.get("hp_before", target.current_hp)
                a_dealt_mult = self.damage_service._get_damage_dealt_multiplier(
                    caster, target, damage_element=add_damage_element,
                    defender_hp_for_condition=target_hp_before_attack)
                # 被攻击对象的受击增减伤倍率（按追加伤害类型过滤）
                b_received_mult = self.damage_service._get_damage_received_multiplier(
                    target, damage_element=add_damage_element, attacker=caster)
                # 持有者の属性克制因子
                a_advantage = self.damage_service._get_attribute_factor(caster.element, target.element, caster)

                dmg *= a_dealt_mult * b_received_mult * a_advantage
                # 追加伤害乘入了持有者 dealt_mult → 本次攻击已消耗减伤乘区
                self._dealt_mult_applied_this_skill = True

                # guard减伤：含旧版buff guard与新版特殊机制guard（standalone架势/cover附带），
                # 与damage/HP比例伤害路径一致（_get_guard_multiplier统一判定）
                guard_mult = self.damage_service._get_guard_multiplier(target)
                if guard_mult != 1.0:
                    dmg *= guard_mult
                    _log.info("[ADD_DMG] guard reduction: mult=%.4f dmg=%.1f", guard_mult, dmg)

                extra_dmg = max(1, int(dmg))
                if getattr(caster, 'is_confused', False):
                    confusion_buff = self.damage_service._get_confusion_buff(caster)
                    if confusion_buff and confusion_buff.confusion_dmg_reduction > 0:
                        orig_extra = extra_dmg
                        extra_dmg = max(1, int(extra_dmg * (1 - confusion_buff.confusion_dmg_reduction / 100.0)))
                        _log.info("[ADD_DMG] CONFUSION reduction: %d -> %d (-%.1f%%)",
                                  orig_extra, extra_dmg, confusion_buff.confusion_dmg_reduction)
                hp_before = target.current_hp
                # dmg_taken_down_threshold: HP阈值减伤（与damage/hp_ratio_damage路径一致，实战验证）
                # 若单次伤害 > threshold (current_hp × threshold_pct%) 则整个伤害按 value% 减免
                # 仅在减伤实际生效时消耗hit_limited（实战验证：低于阈值未减伤不消耗次数）
                _dtd_reduced_ids = set()
                for _dtd_buff in target.buffs:
                    if _dtd_buff.effect_type != "dmg_taken_down_threshold":
                        continue
                    # hit_limited>0: 次数消耗型(130160)；hit_limited<=0: 时限型(130171)不消耗次数
                    _thr_pct = getattr(_dtd_buff, 'threshold_pct', 0) or 0
                    _thr_base = getattr(_dtd_buff, 'threshold_base', 'current_hp') or 'current_hp'
                    if _thr_base == 'max_hp':
                        _threshold = target.max_hp * _thr_pct / 100.0
                    else:
                        _threshold = hp_before * _thr_pct / 100.0
                    _reduction_val = self.damage_service._normalize_buff_value(_dtd_buff)
                    if extra_dmg > _threshold and _threshold > 0:
                        _orig_dtd = extra_dmg
                        extra_dmg = max(1, int(extra_dmg * (1.0 - _reduction_val)))
                        if getattr(_dtd_buff, 'hit_limited', 0) > 0:
                            _dtd_reduced_ids.add(_dtd_buff.buff_id)
                        _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: dmg %d -> %d (threshold=%.0f, reduction=%.1f%%)",
                                  target.name, _orig_dtd, extra_dmg, _threshold, _reduction_val * 100)
                    else:
                        _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: dmg %d <= threshold %.0f, no reduction",
                                  target.name, extra_dmg, _threshold)
                # 盾吸收：EN盾→物理盾→通用盾（与主伤害/子单位一致；类型取追加伤害类型）
                shield_absorbed, remaining = self._absorb_secondary_shields(
                    target, extra_dmg, add_damage_element == 2)
                target.current_hp = max(0, target.current_hp - remaining)
                hp_loss = hp_before - target.current_hp
                if hp_loss > 0:
                    target.cumulative_hp_damage += hp_loss
                    # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                    target._damage_taken_in_action = getattr(target, '_damage_taken_in_action', 0) + hp_loss
                    self._per_hit_hp_losses.setdefault(target.unit_id, []).append(hp_loss)
                total_damage_delta += extra_dmg
                # 统计/计分：仅计实际扣HP的部分（盾吸收不计入，与主伤害路径一致）
                _hp_portion = extra_dmg - shield_absorbed
                caster.damage_dealt_total += _hp_portion
                target.damage_taken_total += _hp_portion

                # dmg_taken_down_threshold buff hit_limited 消耗（与damage/hp_ratio_damage路径一致：
                # 仅在减伤实际生效的受击消耗1次，实战验证：低于阈值未减伤不消耗次数；
                # 同一技能的hp_ratio_damage+add_damage若均触发减伤则各消耗1次）
                _dtd_expired = []
                for _dtd_b in target.buffs:
                    if _dtd_b.effect_type != "dmg_taken_down_threshold":
                        continue
                    if getattr(_dtd_b, 'hit_limited', 0) <= 0:
                        continue
                    if _dtd_b.buff_id not in _dtd_reduced_ids:
                        continue
                    _dtd_b.hit_limited -= 1
                    _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: hit_limited %d->%d (add_damage)",
                              target.name, _dtd_b.hit_limited + 1, _dtd_b.hit_limited)
                    if _dtd_b.hit_limited <= 0:
                        _dtd_expired.append(_dtd_b.buff_id)
                if _dtd_expired:
                    target.buffs = [b for b in target.buffs if b.buff_id not in _dtd_expired]
                    _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: %d buff(s) expired (hit_limited reached 0)",
                              target.name, len(_dtd_expired))

                tracker = getattr(battlefield, 'scoring_tracker', None)
                if tracker is not None:
                    source_side = "ally" if caster.side.value == "ally" else "enemy"
                    target_side = "ally" if target.side.value == "ally" else "enemy"
                    tracker.record_damage(
                        source_id=caster.unit_id, source_name=caster.name, source_side=source_side,
                        target_id=target.unit_id, target_name=target.name, target_side=target_side,
                        actual_damage=_hp_portion, shield_absorbed=shield_absorbed,
                    )

                # RDPS 归因：追加伤害（基线分解归因）
                # 注意：base_diff 为「已含威力%的基础值」（与附魔/子单位路径一致，见 11.53）
                add_calc_detail = {
                    "source_atk": source_atk,
                    "c_def": c_def,
                    "def_deficit": def_deficit,
                    "base_diff": base,
                    "power_pct": power_pct * 100,
                    "crit_factor": 1.5 if is_add_crit else 1.0,
                    "a_dealt_mult": a_dealt_mult,
                    "b_received_mult": b_received_mult,
                    "attr_factor": a_advantage,
                    "damage_element": add_damage_element,
                    "guard_mult": guard_mult,
                    "main_hit_count": len(target_info.get("hit_crits") or []) or 1,
                }
                rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
                if rdps_tracker is not None and extra_dmg > 0:
                    rdps_tracker.record_damage_with_attribution(
                        caster=caster, target=target, actual_damage=extra_dmg,
                        damage_type="add_dmg",
                        enchant_source_id=ab.source_unit_id,
                        battlefield=battlefield, damage_service=self.damage_service,
                        enchant_buff=ab, calc_detail=add_calc_detail,
                    )

                self._per_target_enchant_cache["enchant_targets"].append({
                    "target_id": target.unit_id,
                    "target": target.unit_id,
                    "hp_before": hp_before,
                    "hp_after": target.current_hp,
                    "actual_damage": extra_dmg,
                    "damage": extra_dmg,
                    "shield_absorbed": shield_absorbed,
                    "crit": is_add_crit,
                    "hits": [extra_dmg],
                    "hit_crits": [is_add_crit],
                    "modifiers": ["追加"],
                    "calc_detail": add_calc_detail,
                })

                _log.info("[ADD_DMG] %s add_damage -> %s: extra=%d shield=%d (source_atk=%d c_def=%d def_deficit=%d base=%.1f power=%.1f%% crit=%s advantage=%.2f a_dealt=%.4f b_received=%.4f elem=%d) hp: %d->%d",
                          caster.name, target.name, extra_dmg, shield_absorbed, source_atk, c_def,
                          def_deficit, base,
                          power_pct * 100, is_add_crit, a_advantage, a_dealt_mult, b_received_mult, add_damage_element,
                          hp_before, target.current_hp)
            elif _ord_kind == "ench":
                eb = _ord_buff
                # 130105 PS1 整いサウナ: splash_to_adjacent enchantは主目標にenchant damageを与えず、
                # 隣接敵へのsplash damgeのみ処理する（後述のsplash処理セクションで対応）
                _eb_hlf_early = getattr(eb, 'hit_limited_flags', {}) or {}
                if _eb_hlf_early.get('splash_to_adjacent'):
                    continue
                source_atk = eb.caster_attack
                power_pct = eb.value / 100.0
                source_unit_id = eb.source_unit_id
                source_unit = None
                for u in battlefield.get_all_units():
                    if u.unit_id == source_unit_id:
                        source_atk = self.damage_service._calculate_final_stat(u, "attack")
                        source_unit = u
                        break

                # per-target: skip_damage_buffs covers fully_evaded and is_overkill
                if skip_damage_buffs:
                    _log.info("[ENCHANT_DMG] %s: skipping enchant for %s (fully_evaded=%s is_overkill=%s)",
                              caster.name, target.name, fully_evaded, is_overkill)
                    continue

                # 130105 PS1: value=0 (power_pct=0) の enchant buff は状態異常付与専用(ダメージなし)
                # ダメージ計算をスキップし、add_status処理のみ実行
                if power_pct > 0:
                    b_atk = self.damage_service._calculate_final_stat(caster, "attack")
                    b_crit_rate = self.damage_service._calculate_crit_rate(caster)
                    c_def = self.damage_service._calculate_final_stat(target, "defense")

                    # 附魔伤害公式: max(0, a攻 × 威力% + min(0, b攻 - c防)) * 1.5(套b暴击率, 暴伤固定1.5倍) * b增减伤区 * c增减伤区 * b有利伤害区
                    # ★实测修正（step_crit_tactical_20261016_010606 第三回合，实测28875 / 旧模拟30155）:
                    #   威力% 只作用于附魔源攻击力(a攻)；攻防差缺项 min(0, b攻 - c防) 在威力之外按 1:1 计入，
                    #   不被威力缩放。旧式 base = max(0, a攻 + min(0, b攻 - c防)) 后整体乘威力，多算了
                    #   (1 - 威力%) × |缺项| × 乘区 —— 本例 a攻=b攻=61151, c防=63945, 威力53%, c_received0.975:
                    #   多算 0.47 × 2794 × 0.975 = 1280 → 旧30155，修正后 28875（与实测一致）。
                    #   对照：无缺项(b攻>c防)时两者同值，故实测91339等既有对照不受影响。
                    def_deficit = min(0, b_atk - c_def)
                    base = max(0.0, source_atk * power_pct + def_deficit)

                    dmg = base

                    # 暴击共享: force_crit = any(hit_crits)，暴伤固定1.5倍
                    self.damage_service._crit_context = {
                        'source': 'enchant',
                        'attacker_name': caster.name,
                        'attacker_id': caster.unit_id,
                        'target_name': target.name,
                        'target_id': target.unit_id,
                        'skill_name': self._get_skill_name(self._current_skill_id),
                        'skill_id': self._current_skill_id,
                        'hit_number': 1,
                        'total_hits': 1,
                        'cannot_crit': False,
                        'sub_unit_name': '',
                    }
                    is_enchant_crit = force_crit
                    if is_enchant_crit:
                        dmg *= 1.5

                    # 附魔伤害类型取决于附魔源的character_type: EN(2)=能量, 其他=物理
                    enchant_damage_element = 2 if (source_unit and getattr(source_unit, 'character_type', 0) == 2) else 1
                    # b增减伤区 (被附魔者的给予伤害倍率，按附魔伤害类型过滤)
                    # 注意：附魔源(a)的造伤不参与附魔伤害计算，仅被附魔者(b)的造伤参与
                    # 条件判断使用攻击前的HP（避免直伤已扣减HP导致条件判断错误）
                    target_hp_before_attack = target_info.get("hp_before", target.current_hp)
                    b_dealt_mult = self.damage_service._get_damage_dealt_multiplier(
                        caster, target, damage_element=enchant_damage_element,
                        defender_hp_for_condition=target_hp_before_attack)
                    # c增减伤区 (被攻击对象的受击增减伤倍率，按附魔伤害类型过滤)
                    c_received_mult = self.damage_service._get_damage_received_multiplier(
                        target, damage_element=enchant_damage_element, attacker=caster)
                    # b有利伤害区 (附魔对象的属性克制因子)
                    b_advantage = self.damage_service._get_attribute_factor(caster.element, target.element, caster)

                    dmg *= b_dealt_mult * c_received_mult * b_advantage
                    # 附魔伤害乘入了持有者 dealt_mult → 本次攻击已消耗减伤乘区
                    self._dealt_mult_applied_this_skill = True

                    # guard减伤：含旧版buff guard与新版特殊机制guard（standalone架势/cover附带），
                    # 与damage/HP比例伤害路径一致（_get_guard_multiplier统一判定）
                    guard_mult = self.damage_service._get_guard_multiplier(target)
                    if guard_mult != 1.0:
                        dmg *= guard_mult
                        _log.info("[ENCHANT_DMG] guard reduction: mult=%.4f dmg=%.1f", guard_mult, dmg)

                    extra_dmg = max(1, int(dmg))
                    # 混乱减免：附魔伤害也受混乱减免影响
                    if getattr(caster, 'is_confused', False):
                        confusion_buff = self.damage_service._get_confusion_buff(caster)
                        if confusion_buff and confusion_buff.confusion_dmg_reduction > 0:
                            orig_extra = extra_dmg
                            extra_dmg = max(1, int(extra_dmg * (1 - confusion_buff.confusion_dmg_reduction / 100.0)))
                            _log.info("[ENCHANT_DMG] CONFUSION reduction: %d -> %d (-%.1f%%)",
                                      orig_extra, extra_dmg, confusion_buff.confusion_dmg_reduction)
                    hp_before = target.current_hp
                    # 盾吸收：EN盾→物理盾→通用盾（与主伤害/子单位一致；类型取附魔伤害类型）
                    shield_absorbed, remaining = self._absorb_secondary_shields(
                        target, extra_dmg, enchant_damage_element == 2)
                    target.current_hp = max(0, target.current_hp - remaining)
                    hp_loss = hp_before - target.current_hp
                    if hp_loss > 0:
                        target.cumulative_hp_damage += hp_loss
                        # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                        target._damage_taken_in_action = getattr(target, '_damage_taken_in_action', 0) + hp_loss
                        self._per_hit_hp_losses.setdefault(target.unit_id, []).append(hp_loss)
                    total_damage_delta += extra_dmg
                    # 统计/计分：仅计实际扣HP的部分（盾吸收不计入，与主伤害路径一致）
                    _hp_portion = extra_dmg - shield_absorbed
                    caster.damage_dealt_total += _hp_portion
                    target.damage_taken_total += _hp_portion

                    # 计分追踪：记录附魔伤害（actual_damage=扣HP部分，盾吸收单独记录）
                    tracker = getattr(battlefield, 'scoring_tracker', None)
                    if tracker is not None:
                        source_side = "ally" if caster.side.value == "ally" else "enemy"
                        target_side = "ally" if target.side.value == "ally" else "enemy"
                        tracker.record_damage(
                            source_id=caster.unit_id, source_name=caster.name, source_side=source_side,
                            target_id=target.unit_id, target_name=target.name, target_side=target_side,
                            actual_damage=_hp_portion, shield_absorbed=shield_absorbed,
                        )

                    # RDPS 归因：附魔伤害（基线分解归因）
                    # 注意：base_diff 为「已含威力%的攻防基础值」(= a攻×威力% + min(0, b攻-c防))，
                    # 与追加/子单位路径的「威力前基础值」语义不同 —— rdps_tracker 按 extra_type
                    # == "enchant" 分支处理（不再二次乘威力）。def_deficit 单独记录攻防差缺项。
                    ench_calc_detail = {
                        "source_atk": source_atk,
                        "b_atk": b_atk,
                        "c_def": c_def,
                        "def_deficit": def_deficit,
                        "base_diff": base,
                        "power_pct": power_pct * 100,
                        "crit_factor": 1.5 if is_enchant_crit else 1.0,
                        "b_dealt_mult": b_dealt_mult,
                        "c_received_mult": c_received_mult,
                        "attr_factor": b_advantage,
                        "guard_mult": guard_mult,
                        "damage_element": enchant_damage_element,
                        "main_hit_count": len(target_info.get("hit_crits") or []) or 1,
                    }
                    rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
                    if rdps_tracker is not None and extra_dmg > 0:
                        rdps_tracker.record_damage_with_attribution(
                            caster=caster, target=target, actual_damage=extra_dmg,
                            damage_type="enchant",
                            enchant_source_id=eb.source_unit_id,
                            battlefield=battlefield, damage_service=self.damage_service,
                            enchant_buff=eb, calc_detail=ench_calc_detail,
                        )

                    self._per_target_enchant_cache["enchant_targets"].append({
                        "target_id": target.unit_id,
                        "target": target.unit_id,
                        "hp_before": hp_before,
                        "hp_after": target.current_hp,
                        "actual_damage": extra_dmg,
                        "damage": extra_dmg,
                        "shield_absorbed": shield_absorbed,
                        "crit": is_enchant_crit,
                        "hits": [extra_dmg],
                        "hit_crits": [is_enchant_crit],
                        "modifiers": ["附魔"],
                        "calc_detail": ench_calc_detail,
                    })

                    _log.info("[ENCHANT_DMG] %s enchant -> %s: extra=%d shield=%d (source_atk=%d b_atk=%d c_def=%d def_deficit=%d base=%.1f power=%.1f%% crit=%s advantage=%.2f b_dealt=%.4f c_received=%.4f) hp: %d->%d",
                              caster.name, target.name, extra_dmg, shield_absorbed, source_atk, b_atk, c_def,
                              def_deficit, base,
                              power_pct * 100, is_enchant_crit, b_advantage, b_dealt_mult, c_received_mult,
                              hp_before, target.current_hp)

                # add_status: 附魔伤害触发后附加状态异常（如炎上）
                # value=0 (power_pct=0) の場合でも実行（状態異常付与専用buff）
                _eb_hlf = getattr(eb, 'hit_limited_flags', {}) or {}
                _add_status = _eb_hlf.get('add_status')
                if _add_status and target.is_alive:
                    _status_dur = _eb_hlf.get('add_status_duration', 2)
                    if _add_status == 'burn':
                        _burn_val = source_atk * 0.30
                        _burn = BuffState(
                            buff_id=f"{eb.buff_id}_burn_{target.unit_id}",
                            name="炎上",
                            effect_type=SkillEffectType.CONFLAGRATION.value,
                            value=_burn_val,
                            duration=_status_dur,
                            timing_type=AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value,
                            source_unit_id=source_unit_id,
                            is_debuff=True,
                        )
                        target.debuffs.append(_burn)
                        _log.info("[ENCHANT_DMG] %s: add_status burn -> %s (val=%.1f dur=%d)",
                                  caster.name, target.name, _burn_val, _status_dur)
        # 130105 PS1 整いサウナ: splash_to_adjacent enchant処理
        # 「対象に隣接する敵にも同威力で攻撃する」: メイン攻撃の威力を引用して隣接敵にsplash damge
        # 隣接敵の全てが対象（target_service.get_adjacent_to_unitで取得）
        # _splash_target_objects: 隣接ターゲットのUnitStateオブジェクトを収集
        # (carried_debuffをsplash対象にも付与するため、cacheのIDだけでなく実体も保持)
        _splash_target_objects = []
        for eb in enchant_buffs:
            _eb_hlf_splash = getattr(eb, 'hit_limited_flags', {}) or {}
            if not _eb_hlf_splash.get('splash_to_adjacent'):
                continue
            # skip_damage_buffs covers fully_evaded and is_overkill
            if skip_damage_buffs:
                _log.info("[SPLASH_DMG] %s: skipping splash for %s (fully_evaded=%s is_overkill=%s)",
                          caster.name, target.name, fully_evaded, is_overkill)
                continue
            # 主攻撃の威力を参照（「同威力」）
            _main_power = self._current_main_damage_power
            if _main_power is None or _main_power <= 0:
                _log.info("[SPLASH_DMG] %s: no _current_main_damage_power, skip splash", caster.name)
                continue
            # 隣接する敵を取得（主目標と同サイドの隣接存活单位、主目標自身は除く）
            if not self.target_service:
                continue
            _adjacent_enemies = self.target_service.get_adjacent_to_unit(target, battlefield, caster)
            if not _adjacent_enemies:
                _log.info("[SPLASH_DMG] %s: no adjacent enemies for %s, skip splash",
                          caster.name, target.name)
                continue
            _source_unit_id_splash = eb.source_unit_id
            # splash damge計算用のdmg_skill_obj（メイン攻撃と同じ威力）
            _splash_skill_obj = type('obj', (object,), {
                'power': _main_power,
                'hit_count': 1,
                'element': caster.element,
                'ignore_defense': 0,
                'ignore_shield': 0,
                'hp_scaling_bonus': 0,
                'cannot_crit': False,
                'force_crit': force_crit,
                'bonus_crit_rate': 0.0,
                'skill_id': self._current_skill_id,
                'name': self._get_skill_name(self._current_skill_id),
                'base_value_source': None,
            })()
            for _adj_target in _adjacent_enemies:
                if not _adj_target.is_alive:
                    continue
                _adj_hp_before = _adj_target.current_hp
                _adj_dmg_result = self.damage_service.calculate_damage(
                    caster, _adj_target, _splash_skill_obj,
                    on_crit_callback=None)
                self._dealt_mult_applied_this_skill = True
                _adj_actual_dmg = _adj_dmg_result.total_damage
                # 盾吸收：与主伤害/子单位一致（EN盾→物理盾→通用盾）
                _adj_shield_absorbed, _adj_remaining = self._absorb_secondary_shields(
                    _adj_target, _adj_actual_dmg, caster.character_type == 2)
                _adj_actual_dmg = max(1, _adj_remaining) if _adj_actual_dmg > 0 else 0
                _adj_target.current_hp = max(0, _adj_target.current_hp - _adj_actual_dmg)
                _adj_hp_loss = _adj_hp_before - _adj_target.current_hp
                if _adj_hp_loss > 0:
                    _adj_target.cumulative_hp_damage += _adj_hp_loss
                    # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                    _adj_target._damage_taken_in_action = getattr(_adj_target, '_damage_taken_in_action', 0) + _adj_hp_loss
                    self._per_hit_hp_losses.setdefault(_adj_target.unit_id, []).append(_adj_hp_loss)
                total_damage_delta += _adj_actual_dmg + _adj_shield_absorbed
                caster.damage_dealt_total += _adj_actual_dmg
                _adj_target.damage_taken_total += _adj_actual_dmg
                # 計分追跡
                _tracker = getattr(battlefield, 'scoring_tracker', None)
                if _tracker is not None:
                    _src_side = "ally" if caster.side.value == "ally" else "enemy"
                    _tgt_side = "ally" if _adj_target.side.value == "ally" else "enemy"
                    _tracker.record_damage(
                        source_id=caster.unit_id, source_name=caster.name, source_side=_src_side,
                        target_id=_adj_target.unit_id, target_name=_adj_target.name, target_side=_tgt_side,
                        actual_damage=_adj_actual_dmg, shield_absorbed=_adj_shield_absorbed,
                    )
                # RDPS帰属
                _rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
                if _rdps_tracker is not None and _adj_actual_dmg > 0:
                    _rdps_tracker.record_damage_with_attribution(
                        caster=caster, target=_adj_target, actual_damage=_adj_actual_dmg,
                        damage_type="enchant",
                        enchant_source_id=_source_unit_id_splash,
                        battlefield=battlefield, damage_service=self.damage_service,
                        enchant_buff=eb,
                    )
                self._per_target_enchant_cache["splash_targets"].append({
                    "target_id": _adj_target.unit_id,
                    "target": _adj_target.unit_id,
                    "hp_before": _adj_hp_before,
                    "hp_after": _adj_target.current_hp,
                    "actual_damage": _adj_actual_dmg,
                    "damage": _adj_actual_dmg,
                    "crit": _adj_dmg_result.is_critical,
                    "hits": _adj_dmg_result.hit_details,
                    "hit_crits": _adj_dmg_result.hit_crits,
                    "modifiers": ["隣接"],
                    "calc_detail": _adj_dmg_result.calc_detail,
                })
                _log.info("[SPLASH_DMG] %s splash -> %s: dmg=%d (power=%.1f crit=%s) hp: %d->%d",
                          caster.name, _adj_target.name, _adj_actual_dmg, _main_power,
                          _adj_dmg_result.is_critical, _adj_hp_before, _adj_target.current_hp)
                # スキル対象リストに追加（dmg_dealt_down等のcarried_debuff対象とするため）
                self._skill_all_attacked_targets.append(_adj_target)
                # carried_debuff付与対象として収集
                _splash_target_objects.append(_adj_target)
            # splash enchant buffのhit_limitedを消費
            if eb.hit_limited > 0:
                eb.hit_limited -= 1

        # 携带式debuff载荷：支持多种debuff类型(atk_down/def_down/spd_down/crit_rate_down等)
        # 显示标签映射: effect_type -> (stat_label, short_name)
        # 130105 PS1: 対群攻撃(splash_to_adjacent)の場合、carried_debuffは主目標+隣接目標の
        # 全てに付与される（スキル対象となった全ての敵 = main + splash）
        _CARRIED_DEBUFF_LABELS = {
            'atk_down': 'ATK',
            'def_down': 'DEF',
            'spd_down': 'SPD',
            'crit_rate_down': 'CRT',
            'poison': 'POI',
            'heal_efficacy_down': 'HEAL',
            'dmg_dealt_down': 'DEALT',
        }
        # carried_debuff付与対象のリストを構築: 主目標 + splash目標
        # (splash_to_adjacent enchantで収集した_splash_target_objectsを含める)
        _carried_debuff_target_list = [target]
        if _splash_target_objects:
            _carried_debuff_target_list.extend(_splash_target_objects)
        for sb in carried_debuff_buffs:
            if sb.hit_limited <= 0:
                continue
            hlf = getattr(sb, 'hit_limited_flags', {}) or {}
            debuff_type = hlf.get('carried_debuff_type', 'spd_down')
            debuff_value = hlf.get('carried_debuff_value', 200.0)
            debuff_duration = hlf.get('carried_debuff_duration', 1)
            debuff_value_tag = hlf.get('carried_debuff_value_tag', 1)
            debuff_stackable = hlf.get('carried_debuff_stackable', False)
            # duration_owner: "caster"の場合、施法者行動終了時にduration減少(DURABLE_SOURCE_MANEUVER_END)
            # 130105 PS1 Lv11+「自身が次の行動を終えるまでの間」用
            debuff_duration_owner = hlf.get('carried_debuff_duration_owner', 'target')
            mapped_type = _JSON_EFFECT_TO_ENUM.get(debuff_type, SkillEffectType.STATUS_SPEED.value)
            stat_label = _CARRIED_DEBUFF_LABELS.get(debuff_type, debuff_type)
            # poison特殊处理：value是当前HP百分比(如0.10=10%)，caster_attack用于DoT伤害上限
            is_poison = (debuff_type == 'poison' or mapped_type == SkillEffectType.POISON.value)
            if is_poison:
                poison_pct = hlf.get('poison_damage_pct', 10)
                debuff_value = poison_pct / 100.0
                debuff_value_tag = 0
                value_display = f"{poison_pct}%HP"
            else:
                value_display = f"-{debuff_value:.0f}%" if debuff_value_tag == 0 else f"-{int(debuff_value)}"
            # timing_type: duration_owner="caster" -> DURABLE_SOURCE_MANEUVER_END, それ以外はDURABLE_TARGET_MANEUVER_END
            if debuff_duration_owner == 'caster':
                _carried_timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value
            else:
                _carried_timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
            # carried_debuffを全対象(主目標+splash目標)に付与
            for _cd_target in _carried_debuff_target_list:
                # carried_debuff uses own alive check (not skip_damage_buffs), so it can apply to OVERKILL/fully-evaded targets
                if not _cd_target.is_alive:
                    continue
                # 在add_aura前后各算一次属性，构造"ATK:前值→后值"格式detail（追踪真实属性，非效果量加减法）
                stat_before = self._compute_stat_display(_cd_target, mapped_type)
                carried_aura = BuffState(
                    buff_id=f"{caster.unit_id}_{mapped_type}_{_cd_target.unit_id}_enchant",
                    name=mapped_type,
                    effect_type=mapped_type,
                    value=debuff_value,
                    duration=debuff_duration,
                    timing_type=_carried_timing,
                    source_unit_id=sb.source_unit_id,
                    source_skill_id=sb.source_skill_id,
                    caster_attack=sb.caster_attack if is_poison else 0,
                    is_debuff=True,
                    hit_limited=0,
                    value_tag=debuff_value_tag,
                    is_stackable=debuff_stackable,
                )
                added = self.aura_service.add_aura(_cd_target, carried_aura)
                if not added:
                    _log.info("[ENCHANT_DMG] %s: carried_debuff %s BLOCKED on %s (immunity/buff_block), skipping",
                              caster.name, debuff_type, _cd_target.name)
                    continue
                _log.info("[ENCHANT_DMG] %s: carried_debuff %s(%.4f, tag=%d) applied to %s (dur=%d, stackable=%s, owner=%s)",
                          caster.name, debuff_type, debuff_value, debuff_value_tag, _cd_target.name, debuff_duration, debuff_stackable, debuff_duration_owner)
                stat_after = self._compute_stat_display(_cd_target, mapped_type)
                if stat_before[0] and stat_after[0] and stat_after[1] != stat_before[1]:
                    enchant_detail = f"{stat_before[0]}:{stat_before[1]}→{stat_after[1]}"
                else:
                    enchant_detail = f"{stat_after[0]}:{stat_after[1]}" if stat_after[0] else ""
                self._per_target_enchant_cache["carried_debuff_targets"].append({
                    "target_id": _cd_target.unit_id,
                    "target": _cd_target.unit_id,
                    "effect": mapped_type,
                    "source_id": sb.source_unit_id,
                    "source": sb.source_unit_id,
                    "duration": debuff_duration,
                    "dur_type": "action",
                    "detail": enchant_detail,
                })

        self._per_target_enchant_cache["damage_delta"] += total_damage_delta
        return total_damage_delta

    def _finalize_enchant_buffs_after_damage_effect(self, caster: UnitState,
                                                     add_damage_buffs: list,
                                                     enchant_buffs: list,
                                                     carried_debuff_buffs: list) -> None:
        """Decrement hit_limited for enchant-related buffs after a damage effect's per-target loop ends.

        Called once per damage effect (after all targets processed) to ensure hit_limited
        is consumed once per attack, not once per target.
        sub_unit_buffs have no hit_limited consumption (persistent until sub_unit_hp reaches 0).
        """
        for ab in add_damage_buffs:
            # hit_limited=0 means unlimited (persistent add_damage buff)
            if ab.hit_limited > 0:
                ab.hit_limited -= 1
                _log.info("[ADD_DMG] %s: add_damage buff hit_limited %d->%d",
                          caster.name, ab.hit_limited + 1, ab.hit_limited)
                if ab.hit_limited <= 0:
                    caster.buffs = [b for b in caster.buffs if b.buff_id != ab.buff_id]
                    _log.info("[ADD_DMG] %s: add_damage buff EXPIRED", caster.name)

        for eb in enchant_buffs:
            # hit_limited=0 means unlimited (persistent enchant buff, e.g. 110069 永続 add_damage_to_attack)
            if eb.hit_limited > 0:
                eb.hit_limited -= 1
                _log.info("[ENCHANT_DMG] %s: enchant_damage buff hit_limited %d->%d",
                          caster.name, eb.hit_limited + 1, eb.hit_limited)
                if eb.hit_limited <= 0:
                    caster.buffs = [b for b in caster.buffs if b.buff_id != eb.buff_id]
                    _log.info("[ENCHANT_DMG] %s: enchant_damage buff EXPIRED", caster.name)

        for sb in carried_debuff_buffs:
            if sb.hit_limited > 0:
                sb.hit_limited -= 1
                _log.info("[ENCHANT_DMG] %s: carried_debuff buff hit_limited %d->%d",
                          caster.name, sb.hit_limited + 1, sb.hit_limited)
                if sb.hit_limited <= 0:
                    caster.buffs = [b for b in caster.buffs if b.buff_id != sb.buff_id]
                    _log.info("[ENCHANT_DMG] %s: carried_debuff buff EXPIRED", caster.name)

    def _apply_block_enchant_damage(self, caster: UnitState, targets_hit: list,
                                     battlefield: BattlefieldState, total_damage: int) -> list:
        """Apply enchant damage after a block and return a list of effect dicts for narrative.

        Reads from self._per_target_enchant_cache (populated by _process_enchant_damage_for_target
        during the per-target loop in _apply_damage/_apply_hp_ratio_damage/_apply_damage_special).
        """
        _log.info("[ENCHANT_BLOCK] %s: _apply_block_enchant_damage called, targets_hit=%s, total_dmg=%d",
                  caster.name, [(t.get('target_id'), t.get('target')) for t in targets_hit], total_damage)
        if self._per_target_enchant_cache is None:
            return None

        enchant_targets = self._per_target_enchant_cache["enchant_targets"]
        splash_targets = self._per_target_enchant_cache.get("splash_targets", [])
        carried_debuff_targets = self._per_target_enchant_cache["carried_debuff_targets"]
        damage_delta = self._per_target_enchant_cache["damage_delta"]

        # 附魔伤害+sub_unit伤害累加到技能累计伤害，供延迟执行的lifesteal使用
        if damage_delta > 0:
            self._most_recent_damage += damage_delta
            _log.info("[ENCHANT_BLOCK] %s: enchant+sub_unit damage %d accumulated to _most_recent_damage (total=%d)",
                      caster.name, damage_delta, self._most_recent_damage)

        results = []
        # splash_targetsとenchant_targetsを統合して返す（どちらもダメージ効果）
        all_damage_targets = enchant_targets + splash_targets
        if all_damage_targets:
            _log.info("[ENCHANT_BLOCK] %s: enchant_targets=%s splash_targets=%s, new_total=%d", caster.name,
                      [(t.get('target_id'), t.get('target'), t.get('actual_damage')) for t in enchant_targets],
                      [(t.get('target_id'), t.get('target'), t.get('actual_damage')) for t in splash_targets],
                      total_damage + damage_delta)
            # damage_link 转送（附魔/子单位伤害也应触发链接，与常规伤害一致）
            _enchant_total = total_damage + damage_delta
            _enchant_flags = {'is_en_attack': getattr(caster, 'character_type', 1) == 2}
            _enchant_total, _enchant_link_transfers = self._apply_damage_process_damage_links(
                caster, _enchant_flags, all_damage_targets, battlefield, _enchant_total)
            results.append({
                "effect_type": "damage",
                "targets": all_damage_targets,
                "total_damage": _enchant_total,
                "damage": damage_delta,
                "damage_link_transfers": _enchant_link_transfers,
                "caster_hp": caster.current_hp,
                "caster_max_hp": caster.max_hp,
            })
        else:
            _log.info("[ENCHANT_BLOCK] %s: NO enchant_targets returned, skipping", caster.name)
        if carried_debuff_targets:
            _log.info("[ENCHANT_BLOCK] %s: carried_debuff_targets=%d", caster.name, len(carried_debuff_targets))
            results.append({
                "effect_type": "aura",
                "is_debuff": True,
                "auras": carried_debuff_targets,
            })

        # Clear the cache
        self._per_target_enchant_cache = None
        return results if results else None

    def _make_on_crit_callback(self, caster: UnitState, battlefield: BattlefieldState):
        """创建暴击回调函数，用于在多hit伤害中暴击后立即施加即时on_crit aura效果（如易伤）。

        回调在每个hit暴击后被调用，但对同一目标只施加一次（通过_on_crit_immediate_applied集合控制）。
        施加的debuff会立即生效，使后续hit的damage_received_mult重算时能享受易伤加成。
        """
        if not self._on_crit_immediate_blocks:
            return None

        def callback(attacker, defender, hit_number):
            # 每个目标只施加一次即时on_crit效果
            if defender.unit_id in self._on_crit_immediate_applied:
                return
            self._on_crit_immediate_applied.add(defender.unit_id)
            # 设置当前暴击目标，供crit_target target_type使用
            self._on_crit_target = defender
            _log.info("[ON_CRIT_IMMEDIATE] %s -> %s: applying %d immediate on_crit blocks (hit %d)",
                      attacker.name, defender.name, len(self._on_crit_immediate_blocks), hit_number)
            for block in self._on_crit_immediate_blocks:
                # 检查level_min/level_max
                block_condition = getattr(block, 'condition', None)
                if isinstance(block_condition, dict):
                    level_min = block_condition.get('level_min')
                    level_max = block_condition.get('level_max')
                else:
                    level_min = level_max = None
                skill_level = caster.skill_levels.get(self._current_skill_id, 1)
                if level_min is not None and skill_level < level_min:
                    continue
                if level_max is not None and skill_level > level_max:
                    continue
                for effect in block.effects:
                    effect_type = effect.effect_type
                    if effect_type in ("dmg_taken_up", "crit_rate_down", "atk_down", "def_down",
                                        "spd_down", "dmg_dealt_down", "stun"):
                        self._apply_aura(caster, effect, battlefield, is_debuff=True)
                        _log.info("[ON_CRIT_IMMEDIATE] %s -> %s: applied %s",
                                  attacker.name, defender.name, effect_type)
                    elif effect_type in ("atk_up", "crit_rate_up", "crit_dmg_up", "def_up",
                                          "spd_up", "dmg_dealt_up", "dmg_taken_down", "shield"):
                        self._apply_aura(caster, effect, battlefield, is_debuff=False)
                        _log.info("[ON_CRIT_IMMEDIATE] %s -> %s: applied %s (buff)",
                                  attacker.name, defender.name, effect_type)

        return callback

    def _apply_on_crit_blocks(self, caster: UnitState, target: UnitState,
                               battlefield: BattlefieldState, damage_effect) -> None:
        # 兼容旧逻辑：_on_crit_applied标志控制整个on_crit处理只触发一次
        # 新逻辑：通过block级别once_per_skill flag控制（默认true）
        # 当所有block都是once_per_skill=true时，_on_crit_applied确保只处理第一个暴击目标
        # 当存在once_per_skill=false的block时，对每个暴击目标都处理（但once_per_skill=true的block只执行一次）
        if self._on_crit_applied:
            # 检查是否有once_per_skill=false的block需要执行
            has_per_target_block = False
            for block in self._on_crit_blocks:
                block_condition = getattr(block, 'condition', None)
                if isinstance(block_condition, dict):
                    if not block_condition.get('once_per_skill', True):
                        has_per_target_block = True
                        break
            if not has_per_target_block:
                return
        if not target.is_alive:
            return
        # 设置当前暴击目标，供crit_target target_type使用
        self._on_crit_target = target
        if not self._on_crit_applied:
            self._on_crit_applied = True
        _log.info("[ON_CRIT] %s -> %s: processing %d on_crit blocks",
                  caster.name, target.name, len(self._on_crit_blocks))
        for block in self._on_crit_blocks:
            # 检查once_per_skill flag（默认true）
            # 支持直接type=on_crit或and条件中包含on_crit子条件
            block_condition = getattr(block, 'condition', None)
            once_per_skill = True
            sub_conditions = []
            if isinstance(block_condition, dict):
                if block_condition.get('type') == 'on_crit':
                    once_per_skill = block_condition.get('once_per_skill', True)
                elif block_condition.get('type') == 'and':
                    sub_conditions = block_condition.get('conditions', [])
                    on_crit_sub = next((sc for sc in sub_conditions
                                         if isinstance(sc, dict) and sc.get('type') == 'on_crit'), None)
                    if on_crit_sub:
                        once_per_skill = on_crit_sub.get('once_per_skill', True)

            # once_per_skill=true且已执行过，跳过
            if once_per_skill and self._on_crit_block_executed.get(block.block_id, False):
                _log.info("[ON_CRIT] %s: skipping block %d (once_per_skill=true, already executed)",
                          caster.name, block.block_id)
                continue
            if once_per_skill:
                self._on_crit_block_executed[block.block_id] = True

            level_min = getattr(block, 'level_min', None)
            level_max = getattr(block, 'level_max', None)
            skill_level = caster.skill_levels.get(self._current_skill_id, 1)
            if level_min is not None and skill_level < level_min:
                _log.info("[ON_CRIT] %s: skipping block %d (level %d < min %d)",
                          caster.name, block.block_id, skill_level, level_min)
                continue
            if level_max is not None and skill_level > level_max:
                _log.info("[ON_CRIT] %s: skipping block %d (level %d > max %d)",
                          caster.name, block.block_id, skill_level, level_max)
                continue

            # 评估and条件中的其他子条件（active_level_min/mark_count等，on_crit已由暴击触发满足）
            skip_block = False
            for sub_cond in sub_conditions:
                if not isinstance(sub_cond, dict):
                    continue
                st = sub_cond.get('type')
                if st == 'on_crit':
                    continue  # on_crit本身已由暴击触发满足
                if st == 'active_level_min':
                    _min_level = sub_cond.get('value', 0)
                    if skill_level < _min_level:
                        _log.info("[ON_CRIT] %s: skipping block %d (active_level_min: %d < %d)",
                                  caster.name, block.block_id, skill_level, _min_level)
                        skip_block = True
                        break
                elif st == 'mark_count':
                    # 检查暴击目标的mark数量（如120077 Block2: 暴击目标已有3+「ターゲット」mark）
                    mark_name = sub_cond.get('mark_name', '')
                    op = sub_cond.get('operator', '>=')
                    val = sub_cond.get('value', 0)
                    target_scope = sub_cond.get('target_scope', 'attacked')
                    # on_crit场景下attacked scope使用当前暴击目标
                    check_targets = []
                    if target_scope == 'enemy':
                        from ...entities_v2.enums import Side as _SideOC
                        opposing_team = (battlefield.friend_team if caster.side == _SideOC.ENEMY
                                         else battlefield.enemy_team)
                        for u in opposing_team:
                            if u.is_alive:
                                check_targets.append(u)
                    else:
                        # 默认检查当前暴击目标
                        check_targets = [target] if target and target.is_alive else []
                    matched = False
                    for check_unit in check_targets:
                        mc = sum(1 for d in check_unit.debuffs
                                  if d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name)
                        mc += sum(1 for b in check_unit.buffs
                                   if b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name)
                        # _eval_block_condition为模块级函数（line 91）
                        if _eval_block_condition(mc, op, val):
                            matched = True
                            _log.info("[ON_CRIT] %s: mark_count '%s' on %s = %d %s %d -> PASS",
                                      caster.name, mark_name, check_unit.name, mc, op, val)
                            break
                        else:
                            _log.info("[ON_CRIT] %s: mark_count '%s' on %s = %d %s %d -> FAIL",
                                      caster.name, mark_name, check_unit.name, mc, op, val)
                    if not matched:
                        _log.info("[ON_CRIT] %s: skipping block %d (mark_count '%s' %s %d not met on crit target)",
                                  caster.name, block.block_id, mark_name, op, val)
                        skip_block = True
                        break
            if skip_block:
                continue
            for effect in block.effects:
                effect_type = effect.effect_type
                if effect_type == "damage":
                    eff_flags = getattr(effect, 'flags', {}) or {}
                    dmg_skill_obj = type('obj', (object,), {
                        'power': getattr(effect, 'value', None) or 100.0,
                        'hit_count': getattr(effect, 'hit_count', None) or 1,
                        'element': caster.element,
                        'ignore_defense': getattr(effect, 'ignore_defense', 0) or 0,
                        'ignore_shield': getattr(effect, 'ignore_shield', 0) or 0,
                        'hp_scaling_bonus': 0.0,
                        'cannot_crit': eff_flags.get('cannot_crit', False),
                        'bonus_crit_rate': 0.0,
                        'skill_id': self._current_skill_id,
                        'name': self._get_skill_name(self._current_skill_id),
                        'base_value_source': eff_flags.get('value_source', None),
                    })()
                    tso = type('obj', (object,), {
                        'display_target_type': self._resolve_target_type(effect.target_type),
                        'display_target_range': self._resolve_target_range(effect.target_type),
                        'display_target_priority': None,
                        'target_type_name': effect.target_type,
                    })()
                    # crit_target: 使用当前暴击目标
                    if effect.target_type == "crit_target":
                        crit_target = getattr(self, '_on_crit_target', None)
                        if crit_target and crit_target.is_alive:
                            dmg_targets = [crit_target]
                        else:
                            dmg_targets = []
                    else:
                        dmg_targets = self.target_service.select_targets(tso, caster, battlefield) if self.target_service else [target]
                    dmg_targets = [t for t in dmg_targets if t.is_alive]
                    on_crit_targets_hit = []
                    for dt in dmg_targets:
                        hp_before = dt.current_hp
                        dmg_result = self.damage_service.calculate_damage(caster, dt, dmg_skill_obj)
                        actual = dmg_result.total_damage
                        shield_absorbed = 0
                        caster_char_type = getattr(caster, 'character_type', 1)
                        is_en_dmg = (caster_char_type == 2)
                        if is_en_dmg and dt.en_shield > 0:
                            if actual <= dt.en_shield:
                                dt.en_shield -= actual
                                shield_absorbed += actual
                                actual = 0
                            else:
                                shield_absorbed += dt.en_shield
                                actual -= dt.en_shield
                                dt.en_shield = 0
                        if not is_en_dmg and actual > 0 and dt.physical_shield > 0:
                            if actual <= dt.physical_shield:
                                dt.physical_shield -= actual
                                shield_absorbed += actual
                                actual = 0
                            else:
                                shield_absorbed += dt.physical_shield
                                actual -= dt.physical_shield
                                dt.physical_shield = 0
                        if actual > 0 and dt.shield > 0:
                            if actual <= dt.shield:
                                dt.shield -= actual
                                shield_absorbed += actual
                                actual = 0
                            else:
                                shield_absorbed += dt.shield
                                actual -= dt.shield
                                dt.shield = 0
                        # 非闪避命中最低1点伤害
                        if actual <= 0 and dmg_result.total_damage > 0:
                            actual = 1
                        dt.current_hp = max(0, dt.current_hp - actual)
                        hp_loss = hp_before - dt.current_hp
                        if hp_loss > 0:
                            dt.cumulative_hp_damage += hp_loss
                            # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                            dt._damage_taken_in_action = getattr(dt, '_damage_taken_in_action', 0) + hp_loss
                            self._per_hit_hp_losses.setdefault(dt.unit_id, []).append(hp_loss)
                        _log.info("[ON_CRIT] %s -> %s: extra damage %d (hp now %d)",
                                  caster.name, dt.name, actual, dt.current_hp)
                        # === 伤害统计累加（与主流程 _apply_damage 保持一致） ===
                        # on_crit 追加伤害必须计入统计/lifesteal基础值/scoring
                        # 基数口径含盾吸收部分（与えたダメージ = HP损失 + 盾吸收）
                        overflow = max(0, actual - hp_before)
                        caster.damage_dealt_total += actual
                        dt.damage_taken_total += actual
                        self._most_recent_damage += actual + shield_absorbed
                        tracker = getattr(battlefield, 'scoring_tracker', None)
                        if tracker is not None:
                            caster_side = "ally" if caster.side.value == "ally" else "enemy"
                            target_side = "ally" if dt.side.value == "ally" else "enemy"
                            tracker.record_damage(
                                source_id=caster.unit_id, source_name=caster.name, source_side=caster_side,
                                target_id=dt.unit_id, target_name=dt.name, target_side=target_side,
                                actual_damage=actual, shield_absorbed=shield_absorbed,
                                overflow=overflow if target_side == "enemy" else 0,
                            )

                        # RDPS 归因：on_crit 追加伤害（无独立 calc_detail，记为 direct_damage）
                        rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
                        if rdps_tracker is not None and actual > 0:
                            rdps_tracker.record_damage_with_attribution(
                                caster=caster, target=dt, actual_damage=actual,
                                dmg_result=None, damage_type="main",
                                battlefield=battlefield, damage_service=self.damage_service,
                            )
                        # 生成叙事日志条目
                        on_crit_targets_hit.append({
                            "target": dt.name,
                            "target_id": dt.unit_id,
                            "hp_before": hp_before,
                            "hp_after": dt.current_hp,
                            "damage": dmg_result.total_damage,
                            "actual_damage": actual,
                            "shield_absorbed": shield_absorbed,
                            "hit_shield_absorbed": [shield_absorbed],
                            "crit": dmg_result.is_critical,
                            "hits": dmg_result.hit_details,
                            "hit_crits": dmg_result.hit_crits,
                            "hit_evades": dmg_result.hit_evades,
                            "sub_unit_absorbs": [],
                            "calc_detail": dmg_result.calc_detail,
                        })
                        if dt.current_hp <= 0:
                            self._register_pending_death(dt)
                            _log.info("[ON_CRIT] %s -> %s: killed by on_crit damage (death deferred)", caster.name, dt.name)
                    # 将追撃伤害结果添加到_on_crit_effects，用于叙事日志显示
                    if on_crit_targets_hit:
                        self._on_crit_effects.append({
                            "effect_type": "damage",
                            "targets": on_crit_targets_hit,
                            "total_damage": sum(t["actual_damage"] for t in on_crit_targets_hit),
                            "damage": sum(t["actual_damage"] for t in on_crit_targets_hit),
                            "bonus_crit_applied": 0,
                            "caster_hp": caster.current_hp,
                            "caster_max_hp": caster.max_hp,
                        })
                elif effect_type in ("dmg_taken_up", "crit_rate_down", "atk_down", "def_down",
                                      "spd_down", "dmg_dealt_down", "stun"):
                    aura_result = self._apply_aura(caster, effect, battlefield, is_debuff=True)
                    if aura_result:
                        self._on_crit_effects.append(aura_result)
                elif effect_type in ("atk_up", "crit_rate_up", "crit_dmg_up", "def_up",
                                      "spd_up", "dmg_dealt_up"):
                    aura_result = self._apply_aura(caster, effect, battlefield, is_debuff=False)
                    if aura_result:
                        self._on_crit_effects.append(aura_result)
                elif effect_type == "mark":
                    # is_buff_mark=false (debuff mark) → is_debuff=True
                    # is_buff_mark=true (buff mark) → is_debuff=False
                    _mark_flags = getattr(effect, 'flags', {}) or {}
                    _mark_is_debuff = not _mark_flags.get('is_buff_mark', False)
                    aura_result = self._apply_aura(caster, effect, battlefield, is_debuff=_mark_is_debuff)
                    if aura_result:
                        self._on_crit_effects.append(aura_result)
                elif effect_type == "add_status":
                    status_result = self._apply_add_status(caster, effect, battlefield)
                    if status_result:
                        self._on_crit_effects.append(status_result)
                elif effect_type == "modify_pp":
                    pp_result = self._apply_modify_pp(caster, effect, battlefield)
                    if pp_result:
                        self._on_crit_effects.append(pp_result)
                elif effect_type == "remove_buff_by_type":
                    rbbt_result = self._apply_remove_buff_by_type(caster, effect, battlefield)
                    if rbbt_result:
                        self._on_crit_effects.append(rbbt_result)
                elif effect_type == "remove_buff":
                    # on_crit block中解除暴击目标的buff（如130096 はらぐろさくしー）
                    rb_result = self._apply_remove_buff(caster, effect, battlefield)
                    if rb_result:
                        self._on_crit_effects.append(rb_result)
                else:
                    _log.info("[ON_CRIT] %s: unhandled effect_type=%s in on_crit block, skip",
                              caster.name, effect_type)

    def _apply_heal(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        if not self.target_service:
            _log.info("[HEAL] %s: target_service unavailable", caster.name)
            return None

        heal_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()

        targets = self.target_service.select_targets(
            heal_skill_obj, caster, battlefield
        )

        # target_identifier resolution for heal effects
        target_identifier = getattr(effect, 'target_identifier', None)
        # 130159/230427 アクア・セービング(+): target_type="triggered_by" (配置在target_type而非target_identifier)
        # 与 _apply_aura 中 target_identifier=="triggered_by" 对称，使用 _primary_target
        if effect.target_type == "triggered_by":
            primary = getattr(self, '_primary_target', None)
            if primary and primary.is_alive:
                targets = [primary]
                _log.info("[HEAL] %s: triggered_by -> %s", caster.name, primary.name)
            else:
                _log.info("[HEAL] %s: triggered_by target not available, skip heal", caster.name)
                return None
        elif target_identifier == "trigger_attacker":
            # after_ally_attacked 等 PS: trigger_attacker 可能是敌方攻击者，
            # 若雷 230383 需治疗受击友方 → 回退到 _primary_target / _damaged_targets
            ta = getattr(self, '_trigger_attacker', None)
            if ta and ta.is_alive and ta.side == caster.side:
                targets = [ta]
                _log.info("[HEAL] %s: trigger_attacker(ally) -> %s", caster.name, ta.name)
            else:
                # trigger_attacker 是敌方或已阵亡的友方 → 回退到受击友方 / primary_target
                # 若受击友方已阵亡，不应回退到无关友方（select_targets 结果），返回 None
                target_found = False
                damaged = getattr(self, '_damaged_targets', None)
                if damaged:
                    allies = [t for t in damaged if t.is_alive and t.side == caster.side]
                    if allies:
                        targets = [allies[0]]
                        target_found = True
                        _log.info("[HEAL] %s: trigger_attacker(enemy) fallback to damaged_ally -> %s",
                                  caster.name, allies[0].name)
                if not target_found:
                    pt = getattr(self, '_primary_target', None)
                    if pt and pt.is_alive and pt.side == caster.side:
                        targets = [pt]
                        target_found = True
                        _log.info("[HEAL] %s: trigger_attacker(enemy) fallback to primary_target -> %s",
                                  caster.name, pt.name)
                if not target_found:
                    _log.info("[HEAL] %s: trigger_attacker fallback failed (attacked ally dead), skip heal",
                              caster.name)
                    return None
        elif target_identifier == "primary_target":
            # Find the nearest attacked ally (self has distance 0 → highest priority)
            damaged = getattr(self, '_damaged_targets', None)
            if damaged:
                allies = [t for t in damaged if t.is_alive and t.side == caster.side]
                if allies:
                    allies.sort(key=lambda u: (
                        0 if u.unit_id == caster.unit_id else 1,
                        self.target_service._get_sort_key(caster, u) if self.target_service else 0
                    ))
                    targets = [allies[0]]
                    _log.info("[HEAL] %s: nearest_attacked_ally -> %s (among %d)",
                              caster.name, targets[0].name, len(allies))
                else:
                    # 230012: 实际受伤者全部阵亡时没有可治目标，不能保留默认选人
                    # （默认 select_targets 会选到未受伤的原目标/其他友方，造成凭空治疗）。
                    _log.info("[HEAL] %s: all actually damaged allies are dead, skip heal", caster.name)
                    return None
            elif getattr(self, '_primary_target', None):
                primary = self._primary_target
                if primary and primary.is_alive:
                    targets = [primary]
                    _log.info("[HEAL] %s: primary_target -> %s", caster.name, primary.name)

        heal_pct = effect.value or 0
        # value_tag 解析：支持基于技能等级的动态百分比（如130158 cure1/cure2）
        if not heal_pct and getattr(effect, 'value_tag', None):
            resolved_pct = self._resolve_tag_value_for_caster(caster, effect, effect.value_tag)
            if resolved_pct is not None:
                heal_pct = resolved_pct
                _log.info("[HEAL] %s: resolved value_tag '%s' -> %.1f (Lv%d)",
                          caster.name, effect.value_tag, heal_pct,
                          caster.skill_levels.get(self._current_skill_id, 1))
        _log.info("[HEAL_DEBUG] %s: effect.value=%s heal_pct=%s effect.effect_type=%s",
                  caster.name, effect.value, heal_pct, getattr(effect, 'effect_type', None))
        heal_flags = getattr(effect, 'flags', {}) or {}
        heal_base = heal_flags.get('heal_base', 'atk')
        # value_source (top-level): 130158 ヒートアップ・ラブ 使用 damage_taken_in_action 作为治疗基数
        _heal_value_source = getattr(effect, 'value_source', None)
        if _heal_value_source == "damage_taken_in_action":
            heal_base = "damage_taken_in_action"

        # lowest_hp_priority: 选择HP比例最低的友方作为治疗目标
        # 两层优先：1.自身以外优先 2.HP比例最低（第一层优先级 > 第二层）
        # include_self: 含自身的纯HP比例排序（如130166 スマイル・ファンサービス
        # 「HP割合が低い順に味方2体」——描述无「自身以外を優先」字样，含施法者自身排序）
        if heal_flags.get('lowest_hp_priority') and targets:
            from src.entities_v2.enums import Side as _SideH
            ally_team = battlefield.friend_team if caster.side == _SideH.ALLY else battlefield.enemy_team
            all_allies = [u for u in ally_team if u.is_alive]
            if all_allies:
                # target_count_lv15: Lv15时治疗目标数增加（如仲間想いのリカバリーLv15→2体）
                _tc_lv15 = heal_flags.get('target_count_lv15')
                _heal_count = 1
                if _tc_lv15 and _tc_lv15 > 1:
                    _skill_id_h = self._current_skill_id
                    _skill_level_h = caster.skill_levels.get(_skill_id_h, 1)
                    if _skill_level_h >= 15:
                        _heal_count = _tc_lv15
                # target_count: 指定治疗目标数（如130166 味方2体）
                _tc_flag = heal_flags.get('target_count')
                if _tc_flag and _tc_flag > 0:
                    _heal_count = _tc_flag
                if heal_flags.get('include_self'):
                    # 含自身的纯HP比例排序：全部存活友方按HP比例升序取前N体
                    # tiebreaker: HP比例相同时按距离施法者最近排序
                    all_allies.sort(key=lambda u: (u.current_hp / max(u.max_hp, 1),
                                                   self.target_service._get_sort_key(caster, u)))
                    targets = all_allies[:_heal_count]
                    _log.info("[HEAL] %s: lowest_hp_priority(include_self) -> %s (count=%d, hp_pct=%.1f%%)",
                              caster.name, [t.name for t in targets], _heal_count,
                              targets[0].current_hp / max(targets[0].max_hp, 1) * 100 if targets else 0)
                else:
                    # 先取自身以外的友方按HP比例升序排序
                    # tiebreaker: HP比例相同时（如全员满血）按距离施法者最近排序
                    others = [u for u in all_allies if u.unit_id != caster.unit_id]
                    others.sort(key=lambda u: (u.current_hp / max(u.max_hp, 1),
                                               self.target_service._get_sort_key(caster, u)))
                    if others:
                        selected = others[:_heal_count]
                        # 非自身友方不足时用自身补位
                        if len(selected) < _heal_count and caster.is_alive:
                            selected.append(caster)
                        targets = selected
                    else:
                        targets = [caster] if caster.is_alive else []
                    _log.info("[HEAL] %s: lowest_hp_priority -> %s (count=%d, hp_pct=%.1f%%)",
                              caster.name, [t.name for t in targets], _heal_count,
                              targets[0].current_hp / max(targets[0].max_hp, 1) * 100 if targets else 0)

        # 记录heal主目标，供后续block的lowest_hp_row_only引用
        if targets:
            self._last_primary_target = targets[0]
            # healed_target identifier: 记录所有治疗目标，供后续block（如def_up）对治疗目标施加buff
            # 仅记录存活目标（heal循环中会跳过非存活目标）
            self._last_heal_targets = [t for t in targets if t.is_alive]
            _log.info("[SKILL_EXEC] %s: recorded _last_primary_target (heal)=%s, _last_heal_targets=%s",
                      caster.name, targets[0].name, [t.name for t in self._last_heal_targets])
        effective_atk = self.damage_service._calculate_final_stat(caster, "attack")
        effective_max_hp = self.damage_service._calculate_final_stat(caster, "max_hp")
        _log.info("[HEAL] %s: heal_pct=%.2f%% base=%s atk=%d max_hp=%d targets=%d",
                  caster.name, heal_pct, heal_base, effective_atk, effective_max_hp, len(targets))

        # split_among_targets: 总回復量（ATK×威力%）を味方人数で均等配分
        # 例: AS3 120102 マーシーズ・エンブレイス「威力分のHP回復量を均等に配分して回復」
        # 注意: 均等配分はATK基数のみ対応（max_hp/lost_hp基数は対象別計算のため適用外）
        split_among_targets = heal_flags.get('split_among_targets', False)
        alive_targets_count = sum(1 for t in targets if t.is_alive)
        if split_among_targets and alive_targets_count > 0 and heal_base == 'atk':
            total_heal_pool = int(effective_atk * heal_pct / 100)
            per_target_base = total_heal_pool // alive_targets_count
            _log.info("[HEAL] %s: split_among_targets total_pool=%d / %d alive = per_target_base=%d",
                      caster.name, total_heal_pool, alive_targets_count, per_target_base)
        else:
            per_target_base = None  # None = 従来通りのper-target計算

        total_heal = 0
        heal_details = []
        heal_link_transfers = []
        skill_name = self._get_skill_name(self._current_skill_id)
        for target in targets:
            if not target.is_alive:
                continue
            hp_before = target.current_hp
            target_effective_max_hp = self.damage_service._calculate_final_stat(target, "max_hp")
            if per_target_base is not None:
                # split_among_targets: 均等配分された基数を使用
                heal_amount = per_target_base
            elif heal_base == 'max_hp':
                heal_amount = int(target_effective_max_hp * heal_pct / 100)
            elif heal_base == 'lost_hp':
                # 基于目标已损失HP计算治疗量
                lost_hp = target_effective_max_hp - target.current_hp
                heal_amount = int(lost_hp * heal_pct / 100)
                _log.info("[HEAL] %s -> %s: heal_base=lost_hp lost_hp=%d heal_pct=%.2f%%",
                          caster.name, target.name, lost_hp, heal_pct)
            elif heal_base == 'consume_hp':
                # 基于本技能consume_hp消费的HP量（如120154 私に任せて！）
                consumed = getattr(self, '_hp_consumed', 0)
                heal_amount = int(consumed * heal_pct / 100)
                _log.info("[HEAL] %s -> %s: heal_base=consume_hp consumed=%d heal_pct=%.2f%%",
                          caster.name, target.name, consumed, heal_pct)
            elif heal_base == 'damage_taken_in_action':
                # 130158 ヒートアップ・ラブ: 基于目标当次行动中受到的伤害计算治疗量
                # _damage_taken_in_action 由 battle_flow_controller 在伤害结算时累加
                dmg_taken = getattr(target, '_damage_taken_in_action', 0)
                heal_amount = int(dmg_taken * heal_pct / 100)
                _log.info("[HEAL] %s -> %s: heal_base=damage_taken_in_action dmg_taken=%d heal_pct=%.1f%%",
                          caster.name, target.name, dmg_taken, heal_pct)
            else:
                heal_amount = int(effective_atk * heal_pct / 100)

            # low_hp_heal_bonus: 対象のHPが少ないほど回復量が増加する（+50%まで等）
            # 線形スケーリング: HP100%→+0%, HP0%→+max_bonus
            # bonus_mult = 1 + max_bonus * (1 - hp_ratio)
            low_hp_bonus = heal_flags.get('low_hp_heal_bonus')
            if low_hp_bonus and target_effective_max_hp > 0:
                hp_ratio = target.current_hp / target_effective_max_hp
                bonus_mult = 1.0 + low_hp_bonus * (1.0 - hp_ratio)
                original_amount = heal_amount
                heal_amount = int(heal_amount * bonus_mult)
                _log.info("[HEAL] %s -> %s: low_hp_heal_bonus hp_ratio=%.3f bonus_mult=%.4f heal %d->%d",
                          caster.name, target.name, hp_ratio, bonus_mult, original_amount, heal_amount)

            # scale_by_self_hp_range: 按施法者自身当前HP比例在区间内线性缩放治疗量
            # （500301技能120178「回復量は自身のHPが少ないほど増加し（+30%まで）、HP40%時点を最小値とし、
            #   HP10%時点で最高値となる」：reverse=true 时 HP%低→幅度大）
            _hp_range = heal_flags.get('scale_by_self_hp_range')
            if isinstance(_hp_range, dict) and caster.max_hp > 0:
                _min_pct = float(_hp_range.get('min_pct', 0))
                _max_pct = float(_hp_range.get('max_pct', 100))
                _max_bonus = float(_hp_range.get('max_bonus', 0))
                _reverse = bool(_hp_range.get('reverse', False))
                _hp_self = (caster.current_hp / caster.max_hp * 100.0)
                _t = (_hp_self - _min_pct) / (_max_pct - _min_pct) if _max_pct > _min_pct else 1.0
                _t = max(0.0, min(1.0, _t))
                if _reverse:
                    _t = 1.0 - _t
                _factor = 1.0 + _max_bonus * _t
                _orig = heal_amount
                heal_amount = int(heal_amount * _factor)
                _log.info("[HEAL] %s -> %s: scale_by_self_hp_range self_hp=%.1f%% t=%.3f factor=%.4f heal %d->%d",
                          caster.name, target.name, _hp_self, _t, _factor, _orig, heal_amount)

            # debuff_heal_bonus: 目标有debuff时治疗量+100%（如イケてる♡イケてる）
            if heal_flags.get('debuff_heal_bonus') and target.debuffs:
                heal_amount = heal_amount * 2
                _log.info("[HEAL] %s -> %s: debuff_heal_bonus triggered (target has %d debuffs), heal x2=%d",
                          caster.name, target.name, len(target.debuffs), heal_amount)

            # 治疗暴击判定：暴击率引用治疗发起者，暴击时治疗量1.5倍
            # HP百分比治疗（max_hp/lost_hp）不可暴击，仅ATK基数治疗可暴击
            is_heal_crit = False
            if heal_base == 'atk':
                is_heal_crit = self.damage_service.check_heal_crit(caster, {
                    'healer_name': caster.name,
                    'target_name': target.name,
                    'target_id': target.unit_id,
                    'skill_name': skill_name,
                    'skill_id': self._current_skill_id,
                })
                if is_heal_crit:
                    heal_amount = int(heal_amount * 1.5)
                    _log.info("[HEAL_CRIT] %s -> %s: heal CRIT! heal_amount=%d (x1.5)",
                              caster.name, target.name, heal_amount)

            # 受到治疗量乘区：目标身上的ReceivedHealing buff/debuff
            heal_received_mult = self.damage_service._get_heal_received_multiplier(target)
            if heal_received_mult != 1.0:
                heal_amount = int(heal_amount * heal_received_mult)
                _log.info("[HEAL_EFFICACY] %s -> %s: heal_efficacy_mult=%.4f heal_amount=%d",
                          caster.name, target.name, heal_received_mult, heal_amount)

            # 实际回血量：不超过缺失HP
            missing_hp = target_effective_max_hp - target.current_hp
            actual_heal = min(heal_amount, missing_hp)
            target.current_hp = min(target_effective_max_hp, target.current_hp + heal_amount)
            total_heal += actual_heal
            # 治疗公式: 含low_hp_heal_bonus倍率（如有）
            _formula_parts = [f"ATK:{effective_atk}", f"base:{heal_base}", f"pct:{heal_pct}%",
                              f"crit:{'1.5' if is_heal_crit else '1.0'}",
                              f"efficacy:{heal_received_mult:.4f}", f"raw:{heal_amount}"]
            if low_hp_bonus and target_effective_max_hp > 0:
                _formula_parts.append(f"low_hp_bonus:x{bonus_mult:.4f}")
            heal_details.append({
                "target": target.name,
                "target_id": target.unit_id,
                "hp_before": hp_before,
                "hp_after": target.current_hp,
                "amount": actual_heal,
                "is_crit": is_heal_crit,
                "heal_formula": "[" + " ".join(_formula_parts) + "]",
            })
            crit_tag = "【Critical】" if is_heal_crit else ""
            _log.info("[HEAL] %s -> %s: hp %d→%d (+%d, raw=%d) %s",
                      caster.name, target.name, hp_before, target.current_hp, actual_heal, heal_amount, crit_tag)

            # heal_link 転送: 対象持有回復リンク時、理論回復量転送给リンク先
            # 実回復量が0（満血等）でも理論値で転送する
            heal_link_buffs = [b for b in getattr(target, 'buffs', []) + getattr(target, 'debuffs', [])
                               if b.effect_type == SkillEffectType.HEAL_LINK.value]
            for hlb in heal_link_buffs:
                if hlb.source_unit_id and hlb.source_unit_id != target.unit_id:
                    link_target = next((u for u in battlefield.get_all_units()
                                       if u.unit_id == hlb.source_unit_id and u.is_alive), None)
                    if link_target:
                        transfer_amount = int(heal_amount * hlb.value / 100)
                        if transfer_amount > 0:
                            link_hp_before = link_target.current_hp
                            link_max_hp = self.damage_service._calculate_final_stat(link_target, "max_hp")
                            link_missing = link_max_hp - link_target.current_hp
                            link_actual = min(transfer_amount, link_missing)
                            link_target.current_hp = min(link_max_hp, link_target.current_hp + transfer_amount)
                            total_heal += link_actual
                            _log.info("[HEAL_LINK] %s -> %s: transferred %d (%.0f%% of theoretical %d) via heal_link, hp %d→%d",
                                      target.name, link_target.name, link_actual, hlb.value, heal_amount,
                                      link_hp_before, link_target.current_hp)
                            heal_link_transfers.append({
                                "source_id": target.unit_id,
                                "source_name": target.name,
                                "linker_id": link_target.unit_id,
                                "linker_name": link_target.name,
                                "transfer_heal": link_actual,
                                "hp_before": link_hp_before,
                                "hp_after": link_target.current_hp,
                                "max_hp": link_max_hp,
                                "link_value": hlb.value,
                                "source_theoretical_heal": heal_amount,
                            })

            # 计分追踪：记录实际治疗量（不含溢出）
            tracker = getattr(battlefield, 'scoring_tracker', None)
            if tracker is not None:
                caster_side = "ally" if caster.side.value == "ally" else "enemy"
                target_side = "ally" if target.side.value == "ally" else "enemy"
                tracker.record_heal(
                    source_id=caster.unit_id, source_name=caster.name, source_side=caster_side,
                    target_id=target.unit_id, target_name=target.name, target_side=target_side,
                    heal_amount=actual_heal,
                )

        # 记录heal目标到block缓存，供后续block的heal_target_hp_below条件引用（S7 230492 アクアオラクル）
        if getattr(self, '_block_heal_targets', None) is not None:
            self._block_heal_targets.setdefault(getattr(effect, 'target_type', 'unknown'), []).extend(
                t for t in targets if t.is_alive)

        return {"effect_type": "heal", "total_heal": total_heal, "heals": heal_details,
                "heal_link_transfers": heal_link_transfers,
                "caster_hp": caster.current_hp, "caster_max_hp": caster.max_hp}

    def _apply_aura(self, caster: UnitState, effect, battlefield: BattlefieldState, is_debuff: bool) -> Optional[Dict]:
        if not self.aura_service or not self.target_service:
            _log.info("[AURA_APPLY] %s: aura_service or target_service unavailable", caster.name)
            return None

        if effect.effect_type == "add_fury":
            caster.fury_count += 1
            _log.info("[FURY] %s: fury_count=%d", caster.name, caster.fury_count)
            return {"effect_type": "add_fury", "fury_count": caster.fury_count}

        # P0-2 阶段1：目标选择/过滤逻辑独立为 _select_aura_targets 方法
        # 返回值可能为 None（crit_target/triggered_by 无目标时应立即返回None）
        _aura_targets_result = self._select_aura_targets(
            caster, effect, battlefield, is_debuff
        )
        if _aura_targets_result is None:
            return None
        targets, effect_flags_aura, carried_debuff = _aura_targets_result

        # P0-2 阶段2：value/duration/timing 计算逻辑独立为 _compute_aura_value_duration 方法
        # effect_flags_aura 可能被方法内修改（如设置 attack_limited/skip_restore）
        value, duration, hit_limited_from_dur, timing, original_dur_type = self._compute_aura_value_duration(
            caster, effect, battlefield, effect_flags_aura
        )
        # 「対象となる敵の数が少ないほど…デバフ値が+N%まで増加」（120193）：
        # 按本次 damage 的实际命中目标数放大 aura 值。
        value = self._apply_hit_target_count_value_scaling(effect_flags_aura, value, targets)

        # dur_type 用于后续 aura_detail_dict 显示，与 _compute_aura_value_duration 内部保持一致
        # 归一化：source_action 语义上是「按施法者行动计数」，叙事/详情标签统一显示为 "action"（行动），
        # 否则 battle_narrative 会落到 else 分支渲染成「回合」，与「自身がN回行動を終えるまでの間」不符。
        # （与 _apply_block_buff_by_type 的 narr_dur_type 归一化保持一致）
        dur_type = original_dur_type or "action"
        if dur_type == "source_action":
            dur_type = "action"

        mapped_effect_type = _JSON_EFFECT_TO_ENUM.get(effect.effect_type, effect.effect_type)
        mapped_effect_type = _MASTERDATA_STATUS_MAP.get(effect.effect_type, mapped_effect_type)

        aura_type = "Debuff" if is_debuff else "Buff"
        _log.info("[AURA_APPLY] %s: type=%s effect=%s (mapped=%s) value=%d dur=%d targets=%d",
                  caster.name, aura_type, effect.effect_type, mapped_effect_type, value, duration, len(targets))

        aura_details = []
        blocked_details = []  # 被免疫/闪避的debuff记录
        actual_is_debuff = is_debuff  # default; may be overridden per-target below
        effect_condition = getattr(effect, 'condition', None)

        # 对于target_hp_below/target_hp_above等基于伤害目标的条件，
        # 当buff目标为self时，应检查伤害目标而非buff目标
        # 且应使用伤害前的HP（参考用户确认：target_hp_below基于伤害前的HP）
        _skip_per_target_condition = False
        if effect_condition and isinstance(effect_condition, dict):
            cond_type = effect_condition.get('type', '')
            if cond_type in ('target_hp_below', 'target_hp_above') and effect.target_type == "self":
                dmg_targets_cache = getattr(self, '_block_damage_targets', None)
                pre_damage_hp = getattr(self, '_pre_damage_hp', {})
                if dmg_targets_cache and isinstance(dmg_targets_cache, dict):
                    # 遍历所有缓存的伤害目标，取第一个存活的作为条件检查对象
                    cond_target = None
                    for _tt, _dt_list in dmg_targets_cache.items():
                        for _dt in _dt_list:
                            if _dt.is_alive:
                                cond_target = _dt
                                break
                        if cond_target:
                            break
                    if cond_target:
                        # 使用伤害前HP进行条件判定
                        saved_hp = cond_target.current_hp
                        pre_hp = pre_damage_hp.get(cond_target.unit_id, saved_hp)
                        cond_target.current_hp = pre_hp
                        condition_met = self._check_target_condition(cond_target, effect_condition)
                        cond_target.current_hp = saved_hp  # 恢复
                        if not condition_met:
                            _log.info("[AURA_APPLY] %s: SKIPPED entire effect (condition %s on damage target %s not met, pre_damage_hp_pct=%.1f%%)",
                                      caster.name, cond_type, cond_target.name,
                                      pre_hp / max(cond_target.max_hp, 1) * 100)
                            return None
                        # 条件已对伤害目标验证通过，跳过per-target的条件检查
                        _skip_per_target_condition = True

        # exclude_self: 排除施法者自身（如リカバリーブースト Lv11+的横排def_up排除自身）
        if effect_flags_aura.get('exclude_self'):
            targets = [t for t in targets if t.unit_id != caster.unit_id]
            _log.info("[AURA_APPLY] %s: exclude_self -> targets=%s", caster.name, [t.name for t in targets])

        # 【重构】damage_link已独立存储（_apply_damage_link），不再作为buff处理
        # 保留_bidir_link_map/is_bidir_damage_link作为False占位，避免下方引用错误
        _bidir_link_map = {}
        is_bidir_damage_link = False

        for target in targets:
            if not target.is_alive:
                continue

            # P0-2 阶段3：per-target 跳过检查独立为 _check_aura_target_skip 方法
            # 副作用：消费 debuff_immune/evade buff，记录 _debuff_immune_blocked_targets/_skill_evaded_targets
            skip, actual_is_debuff, blocked_detail = self._check_aura_target_skip(
                caster, target, effect, effect_flags_aura, is_debuff, carried_debuff,
                mapped_effect_type, effect_condition, _skip_per_target_condition
            )
            if blocked_detail:
                blocked_details.append(blocked_detail)
            if skip:
                continue

            # P0-2 阶段5-1：shield 特殊处理独立为 _apply_aura_shield_effect 方法
            # 修改 target.shield/physical_shield/en_shield 字段，返回实际盾值
            _shield_value_for_buff = self._apply_aura_shield_effect(
                caster, target, effect, effect_flags_aura, value
            )

            # P0-2 阶段4：BuffState构造和属性设置独立为 _build_aura_buff_state 方法
            # 注意：shield特殊处理已在上方完成，_shield_value_for_buff 传入用于BuffState.shield_amount
            aura, final_value, resolved_value_tag = self._build_aura_buff_state(
                caster, target, effect, effect_flags_aura, battlefield,
                mapped_effect_type, actual_is_debuff, carried_debuff,
                value, duration, hit_limited_from_dur, timing, original_dur_type,
                _shield_value_for_buff
            )
            _ = _bidir_link_map  # 占位变量保留（_build_aura_buff_state内部已处理bidir_link）

            # === 层数盾(layer shield) ===
            # flags.one_layer_per_attack=true 的盾: 每次施放生成一个新的盾层组（layer_group）。
            # 「1回攻撃を受けると消滅する」を「1层だけ消費し、残り层は保持」で実装する。
            # 同一次施放で付与される联动buff（会心率/会心ダメージ等）は
            # flags.link_to_layer=true により同じ layer_group を共有し、盾层と同時に消滅する。
            _one_layer = bool(effect_flags_aura.get('one_layer_per_attack'))
            if _one_layer and effect.effect_type == "shield":
                import uuid as _uuid_layer
                self._current_layer_group = (
                    f"shieldlayer_{caster.unit_id}_{target.unit_id}_{_uuid_layer.uuid4().hex[:8]}"
                )
                _log.info("[SHIELD_LAYER] %s -> %s: new shield layer group=%s",
                          caster.name, target.name, self._current_layer_group)
            if self._current_layer_group and (_one_layer or effect_flags_aura.get('link_to_layer')):
                aura.layer_group = self._current_layer_group

            # P0-2 阶段5-2：Knockout refresh 处理独立为 _handle_knockout_refresh 方法
            # 检查目标是否已有Knockout debuff，保留duration更长的
            is_new_knockout, _should_skip_knockout = self._handle_knockout_refresh(
                caster, target, mapped_effect_type, value, duration, dur_type, aura_details
            )
            if _should_skip_knockout:
                continue

            # P0-2 阶段5-3：max_hp_up 处理独立为 _apply_max_hp_up 方法
            # 直接修改unit.max_hp（基于原始base max_hp计算增量），不增加current_hp，不添加buff
            if effect.effect_type == "max_hp_up":
                self._apply_max_hp_up(
                    caster, target, mapped_effect_type, value, duration, dur_type,
                    resolved_value_tag, aura_details
                )
                continue

            # P0-2 阶段5-4：add_max_ap 处理独立为 _apply_add_max_ap 方法
            # 直接修改unit.initial_active_point（提升AP上限），不增加current_ap，不添加buff
            if effect.effect_type == "add_max_ap":
                self._apply_add_max_ap(
                    caster, target, mapped_effect_type, value, duration, dur_type, aura_details
                )
                continue

            # 在add_aura之前计算生效前属性（追踪真实属性，非效果量加减法）
            stat_before = self._compute_stat_display(target, mapped_effect_type)
            was_charging = target.is_charging and target.charge_skill_id
            charge_skill_id = target.charge_skill_id if was_charging else 0
            charge_skill_name = ""
            if was_charging:
                charge_meta = self.data_loader.get_skill_by_id(target.charge_skill_id)
                charge_skill_name = charge_meta.name if charge_meta else f"Skill_{target.charge_skill_id}"
            # 130160 サマータイム・ロマンス: mark value>1 一次性多层赋予
            # 当 effect.effect_type == "mark" 且 value > 1 且 stackable=true 时，
            # 复制 N 个独立 aura 并分别 add_aura（N = effect.value）
            # 每个 aura 需要独立的 buff_id（stackable=true 已确保 uuid 唯一化）
            _mark_multi_layer = (
                effect.effect_type == "mark"
                and isinstance(effect.value, (int, float))
                and effect.value > 1
                and bool(effect_flags_aura.get('stackable'))
            )
            if _mark_multi_layer:
                import copy as _copy_mod
                import uuid as _uuid_mod
                _mark_layers = int(effect.value)
                _added_count = 0
                for _layer_idx in range(_mark_layers):
                    if _layer_idx == 0:
                        _layer_aura = aura  # 第一层使用已构造的 aura
                    else:
                        _layer_aura = _copy_mod.copy(aura)
                        _layer_aura.buff_id = (
                            f"{caster.unit_id}_{mapped_effect_type}_{target.unit_id}_{_uuid_mod.uuid4().hex[:8]}"
                        )
                    _layer_added = self.aura_service.add_aura(target, _layer_aura)
                    if _layer_added:
                        _added_count += 1
                        if actual_is_debuff:
                            self._debuffs_applied_this_skill.add(_layer_aura.buff_id)
                _log.info("[AURA_APPLY] %s -> %s: mark multi-layer applied %d/%d layers (mark_name='%s')",
                          caster.name, target.name, _added_count, _mark_layers,
                          effect_flags_aura.get('mark_name', ''))
                aura_added = _added_count > 0
            else:
                aura_added = self.aura_service.add_aura(target, aura)
            if not aura_added:
                # 层数盾: add_aura 被拦截(免疫/block_buffs)时回滚已加的聚合盾值，避免孤儿盾
                if _one_layer and _shield_value_for_buff > 0:
                    _rollback = min(_shield_value_for_buff, target.shield)
                    target.shield -= _rollback
                    _log.info("[SHIELD_LAYER] %s: shield layer aura blocked, rolled back %d shield (remaining=%d)",
                              target.name, _rollback, target.shield)
                _log.info("[AURA_APPLY] %s -> %s: SKIPPED (blocked by immunity/BlockSpecificAura)",
                          caster.name, target.name)
                continue
            if actual_is_debuff and not _mark_multi_layer:
                self._debuffs_applied_this_skill.add(aura.buff_id)
            # Build detail string for aura log
            # 关键：使用 add_aura 前后的真实属性构造"ATK:前值→后值"格式，而非用效果量做加减法
            aura_detail = ""
            if carried_debuff:
                # carried_debuff payload on ally carrier: 载荷对携带者属性无影响（_aggregate_buff_value跳过）
                # 所以只显示载荷描述，不显示"前→后"
                _CARRIED_LABELS_LOCAL = {
                    'atk_down': 'ATK', 'def_down': 'DEF', 'spd_down': 'SPD',
                    'crit_rate_down': 'CRT', 'poison': 'POI',
                }
                _cd_label = _CARRIED_LABELS_LOCAL.get(effect.effect_type, effect.effect_type)
                if effect.effect_type == 'poison':
                    _poison_pct = effect_flags_aura.get('poison_damage_pct', 10) if effect_flags_aura else 10
                    aura_detail = f"携带式{_cd_label}载荷({_cd_label}{_poison_pct}%HP)"
                else:
                    _v_disp = f"-{int(final_value)}" if resolved_value_tag == 1 else f"-{final_value:.0f}%"
                    aura_detail = f"携带式{_cd_label}载荷({_cd_label}{_v_disp})"
            elif effect.effect_type == "shield":
                aura_detail = f"护盾+{_shield_value_for_buff}"
            elif stat_before[0]:
                # stat类效果：构造"ATK:前值→后值"格式，使用 add_aura 前后的真实属性
                stat_after = self._compute_stat_display(target, mapped_effect_type)
                if stat_after[0] and stat_after[1] != stat_before[1]:
                    aura_detail = f"{stat_before[0]}:{stat_before[1]}→{stat_after[1]}"
                else:
                    aura_detail = f"{stat_after[0]}:{stat_after[1]}" if stat_after[0] else ""

            # mark效果：使用mark_name作为显示名称
            display_effect = mapped_effect_type
            if mapped_effect_type == SkillEffectType.MARK.value:
                mark_name = effect_flags_aura.get('mark_name', '') if effect_flags_aura else ''
                if mark_name:
                    display_effect = f"标记「{mark_name}」"

            aura_detail_dict = {
                "target": target.name,
                "target_id": target.unit_id,
                "effect": display_effect,
                "value": final_value,
                "duration": duration,
                "dur_type": dur_type,
                "source": caster.name,
                "source_id": caster.unit_id,
                "detail": aura_detail,
            }
            # Mark whether this is a new knockout (for PS2 trigger filtering)
            if mapped_effect_type == SkillEffectType.KNOCKOUT.value:
                aura_detail_dict["is_new_knockout"] = is_new_knockout
            # 眩晕打断蓄力：蓄力技能进入冷却
            if was_charging and mapped_effect_type == SkillEffectType.KNOCKOUT.value:
                aura_detail_dict["charge_cancelled"] = True
                aura_detail_dict["charge_skill_name"] = charge_skill_name
                self.update_cooldown_after_skill_use(target, charge_skill_id)
            aura_details.append(aura_detail_dict)

        result = {
            "effect_type": "aura",
            "is_debuff": actual_is_debuff,
            "target_count": len(aura_details),
            "auras": aura_details,
        }
        if blocked_details:
            result["blocked"] = blocked_details
        return result

    def _apply_hit_target_count_value_scaling(self, effect_flags: dict, value: float,
                                              targets) -> float:
        """「対象となる敵の数が少ないほど…デバフ値が+N%まで増加」（120193）。

        与 damage 的 scale_by_hit_target_count 同系数：命中 3 体→0、2 体→N/2、1 体→N（线性）。
        effect.flags.scale_by_hit_target_count 可用 max / value_bonus_pct_max 两种键名。
        """
        spec = (effect_flags or {}).get('scale_by_hit_target_count')
        if not isinstance(spec, dict) or targets is None:
            return value
        bonus_max = float(spec.get('value_bonus_pct_max',
                                   spec.get('max', spec.get('power_bonus_max', 0))) or 0)
        max_count = int(spec.get('max_count', 3) or 3)
        n = len([t for t in targets if getattr(t, 'is_alive', True)])
        if bonus_max <= 0 or n >= max_count or n <= 0:
            return value
        factor = 1.0 + (bonus_max * (max_count - n) / max(max_count - 1, 1)) / 100.0
        _log.info("[AURA_VALUE_SCALE] hit_target_count n=%d/%d -> value %.2f x%.3f = %.2f",
                  n, max_count, value, factor, value * factor)
        return value * factor

    def _apply_aura_shield_effect(
        self,
        caster: UnitState,
        target: UnitState,
        effect,
        effect_flags_aura: dict,
        value: int,
    ) -> int:
        """处理shield效果的盾值计算和分配。

        涵盖原 _apply_aura L5747-L5781 的 shield 特殊处理逻辑：
        - 根据 shield_base (atk/max_hp/consume_hp) 计算盾值
        - 根据 damage_element 分配到 shield/physical_shield/en_shield 字段
        - 修改 target 的盾字段值

        Args:
            caster: 施法者
            target: 当前目标单位
            effect: 技能效果对象
            effect_flags_aura: effect.flags 字典
            value: 基础value（含hp_scaling）

        Returns:
            shield_value: 实际盾值（用于BuffState.shield_amount），
                          非shield效果返回0
        """
        if effect.effect_type != "shield":
            return 0

        shield_base = effect_flags_aura.get('shield_base', 'atk')
        if shield_base == 'max_hp':
            effective_max_hp = self.damage_service._calculate_final_stat(caster, "max_hp")
            shield_value = int(effective_max_hp * value / 100)
            shield_base_value = effective_max_hp
        elif shield_base == 'consume_hp':
            # 基于本技能consume_hp消费的HP量（如AS1 120121 風紀を守る一撃 Lv11+）
            consumed = getattr(self, '_hp_consumed', 0)
            shield_value = int(consumed * value / 100)
            shield_base_value = consumed
        else:
            effective_atk = self.damage_service._calculate_final_stat(caster, "attack")
            shield_value = int(effective_atk * value / 100)
            shield_base_value = effective_atk

        # scale_by_self_hp_range: 按施法者自身当前HP比例在区间内线性缩放盾值
        # （500301技能120178「シールド値は自身のHPが多いほど増加し(+20%まで)、HP10%時点を最小値とし、
        #   HP40%時点で最高値となる」：HP% ∈ [min_pct, max_pct] 线性插值，正比时HP%高→幅度大）
        _hp_range = effect_flags_aura.get('scale_by_self_hp_range')
        if isinstance(_hp_range, dict):
            _min_pct = float(_hp_range.get('min_pct', 0))
            _max_pct = float(_hp_range.get('max_pct', 100))
            _max_bonus = float(_hp_range.get('max_bonus', 0))
            _reverse = bool(_hp_range.get('reverse', False))
            _hp_self = (caster.current_hp / caster.max_hp * 100.0) if caster.max_hp > 0 else 0
            _t = (_hp_self - _min_pct) / (_max_pct - _min_pct) if _max_pct > _min_pct else 1.0
            _t = max(0.0, min(1.0, _t))
            if _reverse:
                _t = 1.0 - _t
            _factor = 1.0 + _max_bonus * _t
            _before = shield_value
            shield_value = int(shield_value * _factor)
            _log.info("[AURA_APPLY] %s -> %s: scale_by_self_hp_range hp=%.1f%% t=%.3f factor=%.4f shield %d->%d",
                      caster.name, target.name, _hp_self, _t, _factor, _before, shield_value)
        # 根据damage_element决定添加到哪个盾
        shield_elem = effect_flags_aura.get('damage_element', '')
        if shield_elem == 'physical':
            target.physical_shield += shield_value
            _log.info("[AURA_APPLY] %s -> %s: +physical_shield %d (total=%d, base=%s %.0f%% × %.1f%%)",
                      caster.name, target.name, shield_value, target.physical_shield,
                      shield_base, shield_base_value, value)
        elif shield_elem == 'en':
            target.en_shield += shield_value
            _log.info("[AURA_APPLY] %s -> %s: +en_shield %d (total=%d, base=%s %.0f%% × %.1f%%)",
                      caster.name, target.name, shield_value, target.en_shield,
                      shield_base, shield_base_value, value)
        else:
            target.shield += shield_value
            _log.info("[AURA_APPLY] %s -> %s: +shield %d (total=%d, base=%s %.0f%% × %.1f%%)",
                      caster.name, target.name, shield_value, target.shield,
                      shield_base, shield_base_value, value)
        return shield_value

    def _handle_knockout_refresh(
        self,
        caster: UnitState,
        target: UnitState,
        mapped_effect_type: str,
        value: int,
        duration: int,
        dur_type: str,
        aura_details: list,
    ) -> Tuple[bool, bool]:
        """处理Knockout refresh规则。

        涵盖原 _apply_aura L5763-L5792 的 Knockout refresh 逻辑：
        - 检查目标是否已有Knockout debuff
        - 如果有，保留duration更长的，跳过添加重复Knockout
        - 标记是否为新的knockout（用于PS2 trigger filtering）

        Args:
            caster: 施法者
            target: 当前目标单位
            mapped_effect_type: 映射后的effect_type字符串
            value: 基础value
            duration: 持续时间
            dur_type: duration_type字符串
            aura_details: aura详情列表（可能追加knockout_refresh记录）

        Returns:
            (is_new_knockout, should_skip) 二元组：
            - is_new_knockout: 是否为新的knockout（True=新施加，False=已有knockout被保留）
            - should_skip: 是否应跳过当前目标（True=已有knockout且作为refresh记录处理，跳过add_aura）
        """
        is_new_knockout = True
        if mapped_effect_type == SkillEffectType.KNOCKOUT.value:
            existing_stun = next((d for d in target.debuffs
                                  if d.effect_type == SkillEffectType.KNOCKOUT.value), None)
            if existing_stun:
                is_new_knockout = False
                # Keep the longer duration; refresh if new one is longer
                if duration > existing_stun.duration:
                    existing_stun.duration = duration
                    _log.info("[AURA_APPLY] %s -> %s: knockout refreshed to longer duration=%d",
                              caster.name, target.name, duration)
                else:
                    _log.info("[AURA_APPLY] %s -> %s: knockout NOT refreshed (existing dur=%d >= new dur=%d)",
                              caster.name, target.name, existing_stun.duration, duration)
                # Skip adding a duplicate knockout debuff
                aura_details.append({
                    "target": target.name,
                    "target_id": target.unit_id,
                    "effect": mapped_effect_type,
                    "value": value,
                    "duration": duration,
                    "dur_type": dur_type,
                    "source": caster.name,
                    "source_id": caster.unit_id,
                    "detail": "knockout_refresh",
                    "is_new_knockout": False,
                })
                return is_new_knockout, True  # should_skip=True
        return is_new_knockout, False

    def _apply_max_hp_up(
        self,
        caster: UnitState,
        target: UnitState,
        mapped_effect_type: str,
        value: int,
        duration: int,
        dur_type: str,
        resolved_value_tag: int,
        aura_details: list,
    ) -> None:
        """处理max_hp_up效果。

        涵盖原 _apply_aura L5770-L5795 的 max_hp_up 逻辑：
        - 基于原始base max_hp计算增量（_base_max_hp_for_calc）
        - percent: hp_increase = int(base_max_hp * value / 100)
        - fixed: hp_increase = int(value)
        - 直接修改target.max_hp，并同步提升current_hp（按增量），不添加buff
        - 同步提升current_hp确保HP比例不被max_hp提升稀释（如PS2 max_hp_up后PS1 hp_ratio_dynamic_direct应按满血计算）

        Args:
            caster: 施法者
            target: 当前目标单位
            mapped_effect_type: 映射后的effect_type字符串
            value: 基础value
            duration: 持续时间
            dur_type: duration_type字符串
            resolved_value_tag: 0=百分比, 1=固定值
            aura_details: aura详情列表（追加max_hp_up记录）
        """
        base_max_hp = target._base_max_hp_for_calc
        if resolved_value_tag == 0:  # percent
            hp_increase = int(base_max_hp * value / 100)
        else:  # fixed
            hp_increase = int(value)
        old_max_hp = target.max_hp
        old_current_hp = target.current_hp
        target.max_hp += hp_increase
        # 同步提升current_hp（按增量），确保HP比例不被max_hp提升稀释
        target.current_hp = min(target.current_hp + hp_increase, target.max_hp)
        _log.info("[MAX_HP_UP] %s -> %s: max_hp %d -> %d (+%d), current_hp %d -> %d (+%d), base_max_hp_for_calc=%d",
                  caster.name, target.name, old_max_hp, target.max_hp, hp_increase,
                  old_current_hp, target.current_hp, hp_increase, base_max_hp)
        aura_detail_dict = {
            "target": target.name,
            "target_id": target.unit_id,
            "effect": mapped_effect_type,
            "value": value,
            "duration": duration,
            "dur_type": dur_type,
            "source": caster.name,
            "source_id": caster.unit_id,
            "detail": f"最大HP+{hp_increase}({old_max_hp}->{target.max_hp})",
        }
        aura_details.append(aura_detail_dict)

    def _apply_add_max_ap(
        self,
        caster: UnitState,
        target: UnitState,
        mapped_effect_type: str,
        value: int,
        duration: int,
        dur_type: str,
        aura_details: list,
    ) -> None:
        """处理add_max_ap效果。

        涵盖原 _apply_aura L5797-L5818 的 add_max_ap 逻辑：
        - 直接修改target.initial_active_point（提升AP上限）
        - 不增加current_ap，不添加buff
        - 配合后续add_ap effect提升当前AP资源（如130075 イモータル・ヴァンパイア）

        Args:
            caster: 施法者
            target: 当前目标单位
            mapped_effect_type: 映射后的effect_type字符串
            value: 基础value
            duration: 持续时间
            dur_type: duration_type字符串
            aura_details: aura详情列表（追加add_max_ap记录）
        """
        ap_increase = int(value)
        old_max_ap = target.initial_active_point
        target.initial_active_point += ap_increase
        _log.info("[ADD_MAX_AP] %s -> %s: max_ap %d -> %d (+%d), current_ap %d (unchanged)",
                  caster.name, target.name, old_max_ap, target.initial_active_point,
                  ap_increase, target.current_ap)
        aura_detail_dict = {
            "target": target.name,
            "target_id": target.unit_id,
            "effect": mapped_effect_type,
            "value": value,
            "duration": duration,
            "dur_type": dur_type,
            "source": caster.name,
            "source_id": caster.unit_id,
            "detail": f"最大AP+{ap_increase}({old_max_ap}->{target.initial_active_point})",
        }
        aura_details.append(aura_detail_dict)

    def _select_ally_lowest_hp_ratio_element_first(
        self,
        caster: UnitState,
        battlefield: BattlefieldState,
        flags: dict,
    ) -> List[UnitState]:
        """「指定属性を優先し、最もHP割合が低い他の味方単体」索敌（153301 AS2 120189）。

        文本：「シャイ属性を優先して最もHP割合が低い**他の**味方単体」。

        与既有路径的区别（三者均不等价，故新增本方法）：
        - `ally_single` + `lowest_hp_priority`（aura 路径）：_apply_aura 内该分支**强制含自身**
          并对全体存活友方取最低，无法表达「他の味方」。
        - `ally_single_lowest_hp`：按残りHP **绝对值**，本技能要求 **HP割合**。
        - `ally_single_include_self`：只做「自身以外优先」，无属性优先、无 HP 排序。

        排序：属性命中优先 → HP 比例升序（截断万分之一，与项目 HP 比例精度规则一致）
        → 距离施法者由近及远（tiebreak）。

        flags:
            `ally_lowest_hp_ratio_element_first` = {
                "element": 3,          # 优先属性（1火 2水 3风 4土 5光 6暗）；可改 "elements": [..]
                "exclude_self": true,  # 默认 true（「他の味方」）
                "target_count": 1,     # 可选，默认 1
            }
        """
        _cfg = flags.get('ally_lowest_hp_ratio_element_first') or {}
        if not isinstance(_cfg, dict):
            _cfg = {}
        _elements = _cfg.get('elements')
        if _elements is None:
            _elements = [_cfg.get('element')] if _cfg.get('element') is not None else []
        try:
            _elements = {int(e) for e in _elements if e is not None}
        except (TypeError, ValueError):
            _elements = set()
        _exclude_self = bool(_cfg.get('exclude_self', True))
        _take = int(_cfg.get('target_count', 1) or 1)

        from src.entities_v2.enums import Side as _SideELH
        team = (battlefield.friend_team if caster.side == _SideELH.ALLY
                else battlefield.enemy_team)
        others = [u for u in team if u.is_alive
                  and (not _exclude_self or u.unit_id != caster.unit_id)]
        if not others:
            _log.info("[AURA_APPLY] %s: ally_lowest_hp_ratio_element_first -> no other alive ally",
                      caster.name)
            return []

        def _hp_ratio_key(u):
            return int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0

        # 主属性/副属性任一命中即视为「属性优先」池
        def _is_element_hit(u):
            if not _elements:
                return False
            return (getattr(u, 'element', 0) in _elements
                    or getattr(u, 'sub_element', 0) in _elements)

        element_hits = [u for u in others if _is_element_hit(u)] if _elements else []
        pool = element_hits if element_hits else others
        if not element_hits and _elements:
            _log.info("[AURA_APPLY] %s: ally_lowest_hp_ratio_element_first -> no ally with element %s, "
                      "fallback to all others", caster.name, sorted(_elements))

        pool.sort(key=lambda u: (_hp_ratio_key(u),
                                 self.target_service._get_sort_key(caster, u)))
        result = pool[:_take]
        _log.info("[AURA_APPLY] %s: ally_lowest_hp_ratio_element_first(elements=%s, exclude_self=%s, "
                  "pool=%d) -> %s (hp_pct=%s)",
                  caster.name, sorted(_elements), _exclude_self, len(pool),
                  [t.name for t in result],
                  [f"{_hp_ratio_key(t) * 100:.1f}%" for t in result])
        return result

    def _select_aura_targets(
        self,
        caster: UnitState,
        effect,
        battlefield: BattlefieldState,
        is_debuff: bool,
    ) -> Optional[Tuple[List[UnitState], dict, bool]]:
        """选择aura效果的目标列表并应用各种过滤/重定向规则。

        涵盖原 _apply_aura 的目标选择/过滤/特殊重定向逻辑：
        - target_count扩展与_AURA_SPECIAL_POSTFILTER_TYPES扩展
        - cached_targets / trigger_attacker / triggered_by / attacked_targets / debuff_applied_target 等多种目标解析路径
        - trigger_attacker 覆盖（敌方/友方）
        - element / char_type 过滤
        - 特殊 target_type 处理（ally_front_row/enemy_front_row/attacker_row/enemy_row_others/ally_front）
        - 特殊 postfilter（highest_atk/lowest_atk/highest_spd/hp_ratio系列/mark_count/furthest）
        - lowest_hp_priority / en_type_priority / lowest_hp_row_only / front_priority / nearest_ally / behind_self / healed_target
        - target_count限制
        - cover替换

        Args:
            caster: 施法者
            effect: 技能效果对象
            battlefield: 战场状态
            is_debuff: 是否为debuff

        Returns:
            (targets, effect_flags_aura, carried_debuff) 三元组：
            - targets: 最终目标单位列表
            - effect_flags_aura: effect.flags 字典（供 _apply_aura 后续逻辑使用）
            - carried_debuff: 是否为carried_debuff载荷（供 _apply_aura per-target 循环使用）

            或 None（当 crit_target/triggered_by 无可用目标时，应立即终止 _apply_aura）

        从 _apply_aura L5659-L6305 提取，保持原逻辑等价。
        """
        # target_count > 1时扩展目标范围（如ally_single + target_count=2 → 选择2体友方）
        _aura_flags = getattr(effect, 'flags', {}) or {}
        _aura_target_count = _aura_flags.get('target_count', 0)
        _resolved_range = self._resolve_target_range(effect.target_type)
        if _aura_target_count and _aura_target_count > 1 and _resolved_range == 1:  # ONE_PAWN
            from ...entities_v2.enums import DisplayTargetRange
            _resolved_range = (DisplayTargetRange.TWO_PAWNS.value if _aura_target_count == 2
                               else DisplayTargetRange.ALL_PAWNS.value)

        # 特殊索敌类型（highest_atk/highest_spd/highest_hp_ratio等）需用ALL_PAWNS获取全部候选再后过滤，
        # 否则ONE_PAWN会先选出最近敌方，后过滤只有1个目标可选（与damage路径保持一致）
        _AURA_SPECIAL_POSTFILTER_TYPES = {
            "enemy_single_highest_atk", "enemy_single_highest_spd",
            "enemy_single_lowest_spd", "enemy_single_furthest",
            "enemy_single_highest_ep",
            "enemy_single_highest_hp_ratio",
            "enemy_single_highest_hp_ratio_en_priority",
            "enemy_single_highest_current_hp",
            "enemy_single_highest_max_hp",
            "enemy_single_highest_hp_ratio_back_priority",
            "enemy_single_lowest_hp_ratio",
            "enemy_single_lowest_max_hp",
            "enemy_single_lowest_def",
            "enemy_single_lowest_hp",
            "enemy_single_highest_hp",
            "enemy_single_highest_mark_count",
            "enemy_single_lowest_mark_count",
            "enemy_column_furthest", "enemy_column_mark_priority", "enemy_column_highest_atk",
            "enemy_column_highest_damage_dealt",
            "enemy_column_lowest_mark_count",
            "enemy_row_of_lowest_mark_count",
        }
        if effect.target_type in _AURA_SPECIAL_POSTFILTER_TYPES:
            from ...entities_v2.enums import DisplayTargetRange
            _resolved_range = DisplayTargetRange.ALL_PAWNS.value

        aura_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': _resolved_range,
            'display_target_priority': self._current_skill_priority,
            'target_type_name': effect.target_type,
        })()

        # Use cached damage targets if available (ensures aura effects target the same unit as damage)
        cached_targets = getattr(self, '_block_damage_targets', None)
        _eff_tid = getattr(effect, 'target_identifier', None)
        if _aura_flags.get('ally_lowest_hp_ratio_element_first'):
            # 153301 AS2 120189「シャイ属性を優先して最もHP割合が低い他の味方単体」
            # 必须最先处理：该语义无法用 ally_single/lowest_hp_priority 表达（后者强制含自身）。
            targets = self._select_ally_lowest_hp_ratio_element_first(
                caster, battlefield, _aura_flags)
            if not targets:
                return None
        elif effect.target_type == "crit_target":
            # crit_target: on_crit block中使用，指向当前暴击目标
            crit_target = getattr(self, '_on_crit_target', None)
            if crit_target and crit_target.is_alive:
                targets = [crit_target]
                _log.info("[AURA_APPLY] %s: crit_target -> %s",
                          caster.name, crit_target.name)
            else:
                _log.info("[AURA_APPLY] %s: crit_target unavailable, no targets", caster.name)
                return None
        elif effect.target_type == "drawn_target":
            # drawn_target: 来自 random_draw 结果的目标 (110072 ミッドサマー・ラブ)
            # _current_drawn_targets 由前置 block 的 random_draw effect 设置
            # 在 _evaluate_block_condition 中已根据 drawn_target_is_enemy / drawn_target_is_ally 过滤
            drawn = getattr(self, '_current_drawn_targets', None)
            if not drawn:
                _log.info("[AURA_APPLY] %s: drawn_target unavailable, no _current_drawn_targets", caster.name)
                return None
            targets = [u for u, _t in drawn if u.is_alive]
            _log.info("[AURA_APPLY] %s: drawn_target -> %s", caster.name, [t.name for t in targets])
        elif _eff_tid == "trigger_attacker":
            # trigger_attacker: 反撃系PS/on_ally_killed系PS对触发源施加aura
            # (如130086 キャッチライト: on_ally_killed触发对killer施加mark和dmg_taken_up)
            ta = getattr(self, '_trigger_attacker', None)
            if ta and ta.is_alive:
                targets = [ta]
                _log.info("[AURA_APPLY] %s: trigger_attacker -> %s", caster.name, ta.name)
            else:
                # 无trigger_attacker上下文(直接execute_skill测试等): fall through到select_targets
                _log.info("[AURA_APPLY] %s: trigger_attacker not available, fall through to select_targets",
                          caster.name)
                targets = self.target_service.select_targets(
                    aura_skill_obj, caster, battlefield
                )
        elif _eff_tid == "triggered_by":
            primary = getattr(self, '_primary_target', None)
            if primary and primary.is_alive:
                targets = [primary]
                _log.info("[AURA_APPLY] %s: triggered_by -> %s", caster.name, primary.name)
            else:
                _log.info("[AURA_APPLY] %s: triggered_by target not available", caster.name)
                return None
        elif effect.target_type == "attacked_targets":
            # attacked_targets: 收集技能中所有已攻击目标（跨block累积）
            all_attacked = []
            seen = set()
            # 优先使用当前block的_block_damage_targets
            if cached_targets and isinstance(cached_targets, dict):
                for units in cached_targets.values():
                    for u in units:
                        if u.unit_id not in seen and u.is_alive:
                            seen.add(u.unit_id)
                            all_attacked.append(u)
            # 补充技能级别的_skill_all_attacked_targets（跨block累积）
            skill_attacked = getattr(self, '_skill_all_attacked_targets', []) or []
            for u in skill_attacked:
                if u.unit_id not in seen and u.is_alive:
                    seen.add(u.unit_id)
                    all_attacked.append(u)
            # 回退: 触发器上下文的_damaged_targets（如PS2 after_as_attack触发时，
            # _skill_all_attacked_targets已被execute_skill重置，需从trigger context获取）
            damaged_from_trigger = getattr(self, '_damaged_targets', None) or []
            for u in damaged_from_trigger:
                if u.unit_id not in seen and u.is_alive:
                    seen.add(u.unit_id)
                    all_attacked.append(u)
            # 回退: _last_primary_target（如after_as_attack的primary_target）
            if not all_attacked:
                primary = getattr(self, '_last_primary_target', None) or getattr(self, '_primary_target', None)
                if primary and primary.is_alive and primary.unit_id not in seen:
                    all_attacked.append(primary)
                    seen.add(primary.unit_id)
            targets = all_attacked
            _log.info("[AURA_APPLY] %s: attacked_targets -> %s",
                      caster.name, [t.name for t in targets])
        elif cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
            targets = [t for t in cached_targets[effect.target_type] if t.is_alive]
            _log.info("[AURA_APPLY] %s: using cached damage targets for %s -> %s",
                      caster.name, effect.target_type, [t.name for t in targets])
        else:
            targets = self.target_service.select_targets(
                aura_skill_obj, caster, battlefield
            )

        # Handle debuff_applied_target: use primary_target from trigger context
        if effect.target_type == "debuff_applied_target":
            primary_target = getattr(self, '_primary_target', None)
            # 检查当前PS是否设置了exclude_self（如130125 気合い入れていこー！：
            # 其他友方被上debuff时触发，remove_debuff应作用于被上debuff的友方而非自身）
            current_skill_id = getattr(self, '_current_skill_id', 0)
            parsed_skill = self.data_loader.get_parsed_skill_data(current_skill_id) if current_skill_id else None
            gc = parsed_skill.get('global_condition', {}) if parsed_skill else {}
            exclude_self = bool(gc.get('exclude_self', 0)) if gc else False
            if exclude_self:
                # exclude_self: 从触发上下文中找非自身的友方目标
                # 多个友方同时被上debuff时，选取距离自身最近的被上debuff的友方
                ctx_targets = getattr(self, '_damaged_targets', None) or []
                non_self_targets = [t for t in ctx_targets
                                     if t.unit_id != caster.unit_id and t.is_alive
                                     and t.side == caster.side]
                if non_self_targets:
                    nearest = self.target_service.get_nearest_ally(caster, non_self_targets)
                    if nearest:
                        primary_target = nearest
                        _log.info("[AURA_APPLY] %s: debuff_applied_target exclude_self -> redirected to nearest %s",
                                  caster.name, primary_target.name)
            if primary_target and primary_target.is_alive:
                targets = [primary_target]
                _log.info("[AURA_APPLY] %s: debuff_applied_target -> %s",
                          caster.name, primary_target.name)
            else:
                # primary_target 已死亡（如AS击杀目标）或不存在时，debuff 无有效施加对象，跳过
                # 不 fallback 到 select_targets，否则会错误施加给最近敌方（如技能「アーマー・ジャム」）
                targets = []
                _log.info("[AURA_APPLY] %s: debuff_applied_target primary_target=%s alive=%s, skip (no fallback)",
                          caster.name,
                          primary_target.name if primary_target else None,
                          primary_target.is_alive if primary_target else None)

        trigger_attacker = getattr(self, '_trigger_attacker', None)
        if trigger_attacker and is_debuff and effect.target_type in ("enemy_single", "enemy", "enemies", "last_target"):
            # 仅当trigger_attacker为敌方时覆盖（反击系PS：被敌人攻击后对敌人施加debuff）
            # 自触发PS（如on_skill_use_count）的trigger_attacker是PS持有者自身，不应覆盖敌方目标
            # last_target: after_as_attacked系PS（如130007スタン・オブ・ダウン）对攻击者施加stun
            if trigger_attacker.side != caster.side and trigger_attacker.is_alive:
                targets = [trigger_attacker]
                _log.info("[AURA_APPLY] %s: using trigger_attacker=%s as target (counter-attack, target_type=%s)",
                          caster.name, trigger_attacker.name, effect.target_type)

        if trigger_attacker and effect.target_type in ("ally_single", "last_target"):
            # ally_single: 触发源指定的单个友方（如追撃符的触发者）
            # last_target: before_ally_as_attack系PS（如130057ポイズンライド）对攻击友方追加伤害/毒
            #   技能描述「当該攻撃に威力{威力}のダメージと、3行動分の毒効果を追加する」
            #   last_target在此上下文应指向触发源（即将攻击的友方），而非敌方目标
            # Side check: only use trigger_attacker for ally_single/last_target if it's an ally.
            # For before_any_attacked (130020 ディクライン・カヴァー), trigger_attacker is the
            # enemy attacker. In this case, fall back to _damaged_targets (the attacked allies).
            if trigger_attacker.is_alive and trigger_attacker.side == caster.side:
                targets = [trigger_attacker]
                _log.info("[AURA_APPLY] %s: using trigger_attacker=%s as ally/last_target (target_type=%s)",
                          caster.name, trigger_attacker.name, effect.target_type)
            else:
                # trigger_attacker is enemy (before_any_attacked) or dead
                # For ally_single, fall back to _damaged_targets (allies being attacked)
                damaged = getattr(self, '_damaged_targets', None)
                if damaged:
                    allies = [t for t in damaged
                              if t.is_alive and t.side == caster.side]
                    if allies:
                        targets = [allies[0]]
                        _log.info("[AURA_APPLY] %s: trigger_attacker is enemy/dead, fallback to damaged_ally -> %s",
                                  caster.name, allies[0].name)

        # Element filter must come AFTER trigger_attacker override
        element_filter = getattr(self, '_target_element_filter', None)
        if element_filter is not None:
            targets = [t for t in targets if getattr(t, 'element', 0) == element_filter]
            _log.info("[AURA_APPLY] %s: element filter=%d, filtered targets=%d",
                      caster.name, element_filter, len(targets))

        # Character type filter (for target_character_type block condition)
        # Supports int (single type) or list (multiple types, e.g. [1,3] for physical or agile)
        char_type_filter = getattr(self, '_target_char_type_filter', None)
        if char_type_filter is not None:
            if isinstance(char_type_filter, int):
                char_type_filter = [char_type_filter]
            targets = [t for t in targets if getattr(t, 'character_type', 0) in char_type_filter]
            _log.info("[AURA_APPLY] %s: char_type filter=%s, filtered targets=%d",
                      caster.name, char_type_filter, len(targets))

        if effect.target_type == "ally_front_row":
            # ally_front_row: 所有前排友方（如さて……準備はできたわ的加攻目标）
            from src.entities_v2.enums import Side as _SideFR
            team = battlefield.friend_team if caster.side == _SideFR.ALLY else battlefield.enemy_team
            front_row_allies = [u for u in team if u.is_alive and u.position.value.endswith('_front')]
            if front_row_allies:
                targets = front_row_allies
                _log.info("[AURA_APPLY] %s: ally_front_row -> %s",
                          caster.name, [t.name for t in targets])
            else:
                _log.info("[AURA_APPLY] %s: ally_front_row -> no front-row allies", caster.name)

        if effect.target_type == "enemy_front_row":
            # enemy_front_row: 所有前排敌方（如 ルミナス・ガード 130110 Lv11+ 敵前衛デバフ）
            from src.entities_v2.enums import Side as _SideEFR
            enemy_team = battlefield.enemy_team if caster.side == _SideEFR.ALLY else battlefield.friend_team
            front_row_enemies = [u for u in enemy_team if u.is_alive and u.position.value.endswith('_front')]
            if front_row_enemies:
                targets = front_row_enemies
                _log.info("[AURA_APPLY] %s: enemy_front_row -> %s",
                          caster.name, [t.name for t in targets])
            else:
                _log.info("[AURA_APPLY] %s: enemy_front_row -> no front-row enemies", caster.name)

        if effect.target_type == "attacker_row":
            # attacker_row: 攻撃してきた敵を含む横一列（如 プロダクトカバー 130004）
            # 根据 _trigger_attacker 所在排（前排/后排）返回该排所有敌方单位
            from src.entities_v2.enums import Side as _SideAR
            ta = getattr(self, '_trigger_attacker', None)
            if ta and ta.is_alive and ta.side != caster.side:
                enemy_team = battlefield.enemy_team if caster.side == _SideAR.ALLY else battlefield.friend_team
                attacker_is_front = self.target_service._is_front_row(ta)
                row_units = [u for u in enemy_team if u.is_alive
                             and self.target_service._is_front_row(u) == attacker_is_front]
                if row_units:
                    targets = row_units
                    _log.info("[AURA_APPLY] %s: attacker_row -> %s (attacker=%s, %s row)",
                              caster.name, [t.name for t in targets], ta.name,
                              "FRONT" if attacker_is_front else "BACK")
                else:
                    targets = []
                    _log.info("[AURA_APPLY] %s: attacker_row -> no enemies in attacker's row (attacker=%s)",
                              caster.name, ta.name)
            else:
                targets = []
                _log.info("[AURA_APPLY] %s: attacker_row -> no _trigger_attacker available, skip",
                          caster.name)

        if effect.target_type == "enemy_row_others":
            # enemy_row_others: 前block主目标所在横一列中的其他敌方（排除主目标自身）
            # 参考 スタンサプレッション(120054) Block2 atk_down「対象と同じ横一列にいる他の敵」
            # 主目标来源优先级：_last_primary_target > _prev_block_damage_targets
            primary_target = getattr(self, '_last_primary_target', None)
            if primary_target is None or not primary_target.is_alive:
                prev_targets = getattr(self, '_prev_block_damage_targets', {})
                for _pk, _pv in prev_targets.items():
                    if _pv:
                        primary_target = _pv[0]
                        break
            if primary_target is None or not primary_target.is_alive:
                targets = []
                _log.info("[AURA_APPLY] %s: enemy_row_others -> no primary_target available, skip",
                          caster.name)
            else:
                from src.entities_v2.enums import Side as _SideERO
                enemy_team = battlefield.enemy_team if caster.side == _SideERO.ALLY else battlefield.friend_team
                anchor_is_front = self.target_service._is_front_row(primary_target)
                row_others = [u for u in enemy_team if u.is_alive
                              and self.target_service._is_front_row(u) == anchor_is_front
                              and u.unit_id != primary_target.unit_id]
                targets = row_others
                _log.info("[AURA_APPLY] %s: enemy_row_others -> %s (primary=%s, %s row)",
                          caster.name, [t.name for t in targets], primary_target.name,
                          "FRONT" if anchor_is_front else "BACK")

        if effect.target_type == "ally_front":
            # ally_front: owner正前方的友方（如代助一避的闪避buff目标）
            from src.combat_v2.services.trigger_service import _get_front_position
            front_pos = _get_front_position(caster.position)
            if front_pos:
                from src.entities_v2.enums import Side as _Side
                team = battlefield.friend_team if caster.side == _Side.ALLY else battlefield.enemy_team
                front_allies = [u for u in team if u.is_alive and u.position == front_pos]
                if front_allies:
                    targets = front_allies
                    _log.info("[AURA_APPLY] %s: ally_front -> %s (front_pos=%s)",
                              caster.name, [t.name for t in targets], front_pos.value)
                else:
                    _log.info("[AURA_APPLY] %s: ally_front -> no ally at front_pos=%s",
                              caster.name, front_pos.value)
            else:
                _log.info("[AURA_APPLY] %s: ally_front -> caster at front, no front ally", caster.name)

        # 列/行锚定特殊索敌（enemy_column_*/enemy_row_of_*）：ALL_PAWNS扩展后必须
        # 应用列/行过滤（复用damage/add_status路径的_postfilter_damage_targets）。
        # 此前缺失导致aura效果命中全部敌人而非锚点列
        # （容疑者を捕捉120122的mark给全部5敌上「風紀」，应为锚点列2体）。
        # 必须在highest_atk等子串匹配块之前（"enemy_column_highest_atk"含"highest_atk"）。
        _AURA_COLUMN_ROW_POSTFILTER_TYPES = {
            "enemy_column_furthest", "enemy_column_mark_priority",
            "enemy_column_highest_atk", "enemy_column_highest_hp_ratio",
            "enemy_column_highest_damage_dealt",
            "enemy_column_lowest_mark_count", "enemy_row_of_lowest_mark_count",
        }
        if effect.target_type in _AURA_COLUMN_ROW_POSTFILTER_TYPES and targets:
            targets = self._postfilter_damage_targets(
                effect.target_type, targets, caster,
                getattr(effect, 'flags', {}) or {},
            )
            _log.info("[AURA_APPLY] %s: column/row postfilter %s -> %s",
                      caster.name, effect.target_type, [t.name for t in targets])

        if effect.target_type and "highest_atk" in effect.target_type:
            cache = getattr(self, '_block_aura_target_cache', None)
            if cache is not None and effect.target_type in cache:
                targets = list(cache[effect.target_type])
                if targets:
                    best_atk = self.damage_service._calculate_final_stat(targets[0], "attack") if self.damage_service else targets[0].attack
                    _log.info("[AURA_APPLY] %s: highest_atk filter -> %s (atk=%d) [cached]",
                              caster.name, targets[0].name, best_atk)
            elif targets:
                best = self.target_service.select_max_with_stealth(
                    targets,
                    key_func=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack,
                    consume=True
                )
                targets = [best] if best else []
                if cache is not None and best:
                    cache[effect.target_type] = list(targets)
                best_atk = self.damage_service._calculate_final_stat(best, "attack") if self.damage_service else best.attack
                _log.info("[AURA_APPLY] %s: highest_atk filter -> %s (atk=%d)",
                          caster.name, best.name, best_atk)

        if effect.target_type and "lowest_atk" in effect.target_type:
            cache = getattr(self, '_block_aura_target_cache', None)
            if cache is not None and effect.target_type in cache:
                targets = list(cache[effect.target_type])
                if targets:
                    best_atk = self.damage_service._calculate_final_stat(targets[0], "attack") if self.damage_service else targets[0].attack
                    _log.info("[AURA_APPLY] %s: lowest_atk filter -> %s (atk=%d) [cached]",
                              caster.name, targets[0].name, best_atk)
            elif targets:
                best = self.target_service.select_min_with_stealth(
                    targets,
                    key_func=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack,
                    consume=True
                )
                targets = [best] if best else []
                if cache is not None and best:
                    cache[effect.target_type] = list(targets)
                best_atk = self.damage_service._calculate_final_stat(best, "attack") if self.damage_service else best.attack
                _log.info("[AURA_APPLY] %s: lowest_atk filter -> %s (atk=%d)",
                          caster.name, best.name, best_atk)

        if effect.target_type and "highest_spd" in effect.target_type:
            cache = getattr(self, '_block_aura_target_cache', None)
            if cache is not None and effect.target_type in cache:
                targets = list(cache[effect.target_type])
                if targets:
                    best_spd = self.damage_service._calculate_final_stat(targets[0], "speed") if self.damage_service else targets[0].speed
                    _log.info("[AURA_APPLY] %s: highest_spd filter -> %s (spd=%d) [cached]",
                              caster.name, targets[0].name, best_spd)
            elif targets:
                best = self.target_service.select_max_with_stealth(
                    targets,
                    key_func=lambda u: self.damage_service._calculate_final_stat(u, "speed") if self.damage_service else u.speed,
                    consume=True
                )
                targets = [best] if best else []
                if cache is not None and best:
                    cache[effect.target_type] = list(targets)
                best_spd = self.damage_service._calculate_final_stat(best, "speed") if self.damage_service else best.speed
                _log.info("[AURA_APPLY] %s: highest_spd filter -> %s (spd=%d)",
                          caster.name, best.name, best_spd)

        if effect.target_type == "enemy_single_highest_hp_ratio_back_priority":
            if targets:
                back_targets = [u for u in targets if self.target_service._is_back_row(u)]
                search_pool = back_targets if back_targets else targets
                best = self.target_service.select_max_with_stealth(
                    search_pool,
                    key_func=lambda u: int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: highest_hp_ratio_back_priority filter -> %s",
                          caster.name, best.name)

        if effect.target_type == "enemy_single_highest_hp_ratio":
            if targets:
                best = self.target_service.select_max_with_stealth(
                    targets,
                    key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                        -self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: highest_hp_ratio filter -> %s",
                          caster.name, best.name)

        if effect.target_type == "enemy_single_highest_current_hp":
            if targets:
                best = self.target_service.select_max_with_stealth(
                    targets,
                    key_func=lambda u: u.current_hp,
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: highest_current_hp filter -> %s (hp=%d)",
                          caster.name, best.name, best.current_hp)

        if effect.target_type == "enemy_single_highest_max_hp":
            if targets:
                best = self.target_service.select_max_with_stealth(
                    targets,
                    key_func=lambda u: u.max_hp,
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: highest_max_hp filter -> %s (max_hp=%d)",
                          caster.name, best.name, best.max_hp)

        if effect.target_type == "enemy_single_lowest_max_hp":
            if targets:
                best = self.target_service.select_min_with_stealth(
                    targets,
                    key_func=lambda u: (u.max_hp, self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: lowest_max_hp filter -> %s (max_hp=%d)",
                          caster.name, best.name, best.max_hp)

        if effect.target_type == "enemy_single_lowest_def":
            # 防御力最低の敵単体（アブセンストリガー 130175）
            if targets:
                best = self.target_service.select_min_with_stealth(
                    targets,
                    key_func=lambda u: (self.damage_service._calculate_final_stat(u, "defense") if self.damage_service else u.defense,
                                        self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: lowest_def filter -> %s",
                          caster.name, best.name if best else 'N/A')

        # 11.51: 绝对值HP索敌 aura 路径（230495/130180/130092/120008/130017 数据修正后使用）
        if effect.target_type == "enemy_single_lowest_hp":
            if targets:
                best = self.target_service.select_min_with_stealth(
                    targets,
                    key_func=lambda u: (u.current_hp, self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: lowest_hp filter -> %s (hp=%d)",
                          caster.name, best.name if best else 'N/A',
                          best.current_hp if best else 0)

        if effect.target_type == "enemy_single_highest_hp":
            if targets:
                best = self.target_service.select_max_with_stealth(
                    targets,
                    key_func=lambda u: (u.current_hp, -self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: highest_hp filter -> %s (hp=%d)",
                          caster.name, best.name if best else 'N/A',
                          best.current_hp if best else 0)

        if effect.target_type == "enemy_single_lowest_hp_ratio":
            if targets:
                # 平局回退位置距离序（11.51 修订）
                best = self.target_service.select_min_with_stealth(
                    targets,
                    key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                        self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                _log.info("[AURA_APPLY] %s: lowest_hp_ratio filter -> %s",
                          caster.name, best.name)

        if effect.target_type == "enemy_single_highest_mark_count":
            # 按 mark 数量降序选取目标（aura 路径，与 damage 路径保持一致）
            if targets:
                _amc_flags = getattr(effect, 'flags', None) or {}
                if isinstance(_amc_flags, dict):
                    _amc_mark_name = _amc_flags.get('mark_name', '')
                else:
                    _amc_mark_name = getattr(_amc_flags, 'mark_name', '')
                def _count_mark_aura(u):
                    cnt = sum(getattr(d, 'stack_count', 1) or 1 for d in u.debuffs
                              if d.effect_type == SkillEffectType.MARK.value
                              and getattr(d, 'name', '') == _amc_mark_name)
                    cnt += sum(getattr(b, 'stack_count', 1) or 1 for b in u.buffs
                               if b.effect_type == SkillEffectType.MARK.value
                               and getattr(b, 'name', '') == _amc_mark_name)
                    return cnt
                best = self.target_service.select_max_with_stealth(
                    targets,
                    key_func=lambda u: (_count_mark_aura(u), -self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                if best:
                    _log.info("[AURA_APPLY] %s: highest_mark_count filter -> %s (mark_name='%s', count=%d)",
                              caster.name, best.name, _amc_mark_name, _count_mark_aura(best))

        if effect.target_type == "enemy_single_lowest_mark_count":
            # 按 mark 数量升序选取目标（aura 路径，与 damage 路径保持一致）
            if targets:
                _almc_flags = getattr(effect, 'flags', None) or {}
                if isinstance(_almc_flags, dict):
                    _almc_mark_name = _almc_flags.get('mark_name', '')
                else:
                    _almc_mark_name = getattr(_almc_flags, 'mark_name', '')
                def _count_mark_aura_min(u):
                    cnt = sum(getattr(d, 'stack_count', 1) or 1 for d in u.debuffs
                              if d.effect_type == SkillEffectType.MARK.value
                              and getattr(d, 'name', '') == _almc_mark_name)
                    cnt += sum(getattr(b, 'stack_count', 1) or 1 for b in u.buffs
                               if b.effect_type == SkillEffectType.MARK.value
                               and getattr(b, 'name', '') == _almc_mark_name)
                    return cnt
                best = self.target_service.select_min_with_stealth(
                    targets,
                    key_func=lambda u: (_count_mark_aura_min(u), self.target_service._get_sort_key(caster, u)),
                    consume=True
                )
                targets = [best] if best else []
                if best:
                    _log.info("[AURA_APPLY] %s: lowest_mark_count filter -> %s (mark_name='%s', count=%d)",
                              caster.name, best.name, _almc_mark_name, _count_mark_aura_min(best))

        if effect.target_type and "furthest" in effect.target_type:
            # furthest filter for aura effects (e.g. dmg_taken_up on enemy_single_furthest)
            # Selects the enemy furthest from the caster (min _get_farthest_key)
            if targets:
                best = self.target_service.select_min_with_stealth(
                    targets,
                    key_func=lambda u: self._get_farthest_key(caster.position, u),
                    consume=True
                )
                targets = [best] if best else []
                if best:
                    _log.info("[AURA_APPLY] %s: furthest filter -> %s",
                              caster.name, best.name)

        if effect.target_type == "ally_back" and caster.position.name.endswith("BACK"):
            if caster.is_alive and caster not in targets:
                targets.append(caster)
                _log.info("[AURA_APPLY] %s: ally_back including self (caster in back row)", caster.name)

        # lowest_hp_priority for aura effects: select ally with lowest HP ratio
        effect_flags_aura = getattr(effect, 'flags', {}) or {}
        if effect_flags_aura.get('lowest_hp_priority'):
            # Get all alive allies as candidates (including caster, even if target_type excluded caster)
            from src.entities_v2.enums import Side as _Side2
            ally_team = battlefield.friend_team if caster.side == _Side2.ALLY else battlefield.enemy_team
            all_allies = [u for u in ally_team if u.is_alive]
            if all_allies:
                all_allies.sort(key=lambda u: (int(u.current_hp / max(u.max_hp, 1) * 10000) / 10000,
                                               self.target_service._get_sort_key(caster, u)))
                targets = [all_allies[0]]
                _log.info("[AURA_APPLY] %s: lowest_hp_priority -> %s (hp_pct=%.1f%%)",
                          caster.name, targets[0].name,
                          targets[0].current_hp / max(targets[0].max_hp, 1) * 100)

        # en_type_priority for ally aura: prioritize EN type allies, fallback to self
        # 配合 ally_single_include_self 使用：
        #   1. 先取不包括自身的EN类型友方列表，有则取离自身最近的
        #   2. 若无EN类型友方，取离自身最近的友方(自身以外)
        #   3. 若无任何自身以外友方，回退自身
        # 注意：必须在select_targets缩窄到ONE_PAWN之前对完整友方列表排序，
        #       否则最近的物理友方会先被选中而遗漏更远的EN友方
        if effect_flags_aura.get('en_type_priority') and targets:
            from src.entities_v2.enums import Side as _SideEN
            ally_team = battlefield.friend_team if caster.side == _SideEN.ALLY else battlefield.enemy_team
            others = [u for u in ally_team if u.is_alive and u.unit_id != caster.unit_id]
            if others:
                # 按距离施法者最近排序（与select_targets的NEAREST优先级一致）
                others.sort(key=lambda u: self.target_service._get_sort_key(caster, u))
                en_ordered = [u for u in others if getattr(u, 'character_type', 0) == 2]
                non_en_ordered = [u for u in others if getattr(u, 'character_type', 0) != 2]
                priority_list = en_ordered + non_en_ordered
                if priority_list:
                    targets = [priority_list[0]]
                    _log.info("[AURA_APPLY] %s: en_type_priority -> %s (character_type=%d)",
                              caster.name, targets[0].name, getattr(targets[0], 'character_type', 0))
                else:
                    targets = [caster]
                    _log.info("[AURA_APPLY] %s: en_type_priority fallback -> self (no other ally in targets)",
                              caster.name)
            else:
                targets = [caster]
                _log.info("[AURA_APPLY] %s: en_type_priority fallback -> self (no other ally)", caster.name)

        # lowest_hp_row_only for ally_row/ally_column: select allies in same row/column as primary target
        if effect_flags_aura.get('lowest_hp_row_only') and effect.target_type in ('ally_row', 'ally_column'):
            from src.entities_v2.enums import Side as _Side3
            ally_team = battlefield.friend_team if caster.side == _Side3.ALLY else battlefield.enemy_team
            all_allies = [u for u in ally_team if u.is_alive]
            if all_allies:
                # 优先使用前序block记录的主目标（如Block1的heal目标），
                # 避免因Block1治疗改变了HP比例导致重新计算得到不同目标
                if hasattr(self, '_last_primary_target') and self._last_primary_target:
                    ref_ally = self._last_primary_target
                    _log.info("[AURA_APPLY] %s: lowest_hp_row_only using _last_primary_target=%s",
                              caster.name, ref_ally.name)
                else:
                    # 回退：重新计算最低HP友方
                    all_allies.sort(key=lambda u: u.current_hp / max(u.max_hp, 1))
                    ref_ally = all_allies[0]
                # Determine row or column positions based on caster's side
                from src.entities_v2.enums import Position as _Pos
                ref_pos = ref_ally.position
                is_front = 'FRONT' in ref_pos.name
                # 只有前序block确实直疗了anchor才从HoT集合中排除该人；
                # 120016等纯HoT技能没有直疗，整个行/列都保留。
                _healed_direct_ids = {t.unit_id for t in getattr(self, '_last_heal_targets', [])}
                if effect.target_type == 'ally_row':
                    # Same row (front/back)
                    if caster.side == _Side3.ALLY:
                        row_positions = {
                            _Pos.ALLY_LEFT_FRONT, _Pos.ALLY_CENTER_FRONT, _Pos.ALLY_RIGHT_FRONT
                        } if is_front else {
                            _Pos.ALLY_LEFT_BACK, _Pos.ALLY_CENTER_BACK, _Pos.ALLY_RIGHT_BACK
                        }
                    else:
                        row_positions = {
                            _Pos.ENEMY_LEFT_FRONT, _Pos.ENEMY_CENTER_FRONT, _Pos.ENEMY_RIGHT_FRONT
                        } if is_front else {
                            _Pos.ENEMY_LEFT_BACK, _Pos.ENEMY_CENTER_BACK, _Pos.ENEMY_RIGHT_BACK
                        }
                    row_allies = [u for u in all_allies
                                  if u.position in row_positions
                                  and (u.unit_id not in _healed_direct_ids or
                                       u.unit_id != getattr(ref_ally, 'unit_id', None))]
                    targets = row_allies
                    if row_allies:
                        _log.info("[AURA_APPLY] %s: lowest_hp_row_only -> row=%s targets=%s (ref=%s hp_pct=%.1f%%)",
                                  caster.name, "front" if is_front else "back",
                                  [t.name for t in targets], ref_ally.name,
                                  ref_ally.current_hp / max(ref_ally.max_hp, 1) * 100)
                else:  # ally_column
                    # Same column: left/center/right
                    col_index = _POS_RC.get(ref_pos, (0, 0))[1]
                    col_positions = set()
                    for pos in _POS_RC:
                        if _POS_RC[pos][1] == col_index:
                            col_positions.add(pos)
                    col_allies = [u for u in all_allies
                                  if u.position in col_positions
                                  and (u.unit_id not in _healed_direct_ids or
                                       u.unit_id != getattr(ref_ally, 'unit_id', None))]
                    # 孤列无其他人时不回退全体，X只给空集合。
                    targets = col_allies
                    if col_allies:
                        _log.info("[AURA_APPLY] %s: lowest_hp_row_only (column) -> col=%d targets=%s (ref=%s hp_pct=%.1f%%)",
                                  caster.name, col_index,
                                  [t.name for t in targets], ref_ally.name,
                                  ref_ally.current_hp / max(ref_ally.max_hp, 1) * 100)

        carried_debuff = effect_flags_aura.get('carried_debuff', False)
        if carried_debuff and is_debuff:
            _log.info("[AURA_APPLY] %s: carried_debuff flag detected (type=%s) - this debuff will be applied to attacked enemy later",
                      caster.name, effect.effect_type)
        # front_priority: 前列味方優先（如PS2 shield「前列の味方を優先し」）
        # 排序: 前排(0) < 后排(1)，同排内按距施法者最近优先
        if effect_flags_aura and effect_flags_aura.get('front_priority'):
            targets.sort(key=lambda u: (
                0 if self.target_service._is_front_row(u) else 1,
                self.target_service._get_sort_key(caster, u)
            ))
            _log.info("[AURA_APPLY] %s: front_priority sorted -> %s",
                      caster.name, [t.name for t in targets])
        # nearest_ally: 自身から最も近い味方（如120056 Lv11+ shield「自身から最も近い味方に対し」）
        # 从已选目标中筛选距离施法者最近的一个；若候选为空（如 ally_single 未命中），回退到全体友方
        target_identifier = getattr(effect, 'target_identifier', None)
        if target_identifier == "nearest_ally":
            from src.entities_v2.enums import Side as _SideNA
            team = battlefield.friend_team if caster.side == _SideNA.ALLY else battlefield.enemy_team
            candidates = [u for u in team if u.is_alive and u.unit_id != caster.unit_id]
            if candidates and self.target_service:
                nearest = self.target_service.get_nearest_ally(caster, candidates)
                if nearest:
                    targets = [nearest]
                    _log.info("[AURA_APPLY] %s: nearest_ally -> %s",
                              caster.name, nearest.name)
                else:
                    targets = []
                    _log.info("[AURA_APPLY] %s: nearest_ally -> no ally available", caster.name)
            else:
                targets = []
                _log.info("[AURA_APPLY] %s: nearest_ally -> no ally available", caster.name)
        elif target_identifier == "behind_self":
            # behind_self: 同列后位友方（如130095 セルフ・プロデュース Lv11+「自身の背後にいる味方単体」）
            # 施法者在ALLAY_*_FRONT时，目标为ALLY_*_BACK同列；施法者在后排时无身后友方（targets=[]）
            from src.entities_v2.enums import Position as _PosBS, Side as _SideBS
            _BEHIND_POS_MAP = {
                _PosBS.ALLY_LEFT_FRONT: _PosBS.ALLY_LEFT_BACK,
                _PosBS.ALLY_CENTER_FRONT: _PosBS.ALLY_CENTER_BACK,
                _PosBS.ALLY_RIGHT_FRONT: _PosBS.ALLY_RIGHT_BACK,
                _PosBS.ENEMY_LEFT_FRONT: _PosBS.ENEMY_LEFT_BACK,
                _PosBS.ENEMY_CENTER_FRONT: _PosBS.ENEMY_CENTER_BACK,
                _PosBS.ENEMY_RIGHT_FRONT: _PosBS.ENEMY_RIGHT_BACK,
            }
            behind_pos = _BEHIND_POS_MAP.get(caster.position)
            if behind_pos is not None:
                team = battlefield.friend_team if caster.side == _SideBS.ALLY else battlefield.enemy_team
                behind_targets = [u for u in team if u.is_alive and u.position == behind_pos]
                if behind_targets:
                    targets = behind_targets[:1]
                    _log.info("[AURA_APPLY] %s: behind_self (pos=%s) -> %s",
                              caster.name, behind_pos.value, targets[0].name)
                else:
                    targets = []
                    _log.info("[AURA_APPLY] %s: behind_self (pos=%s) -> no ally behind", caster.name, behind_pos.value)
            else:
                targets = []
                _log.info("[AURA_APPLY] %s: behind_self -> caster not in front row, no behind ally", caster.name)
        elif target_identifier == "healed_target":
            # healed_target: 当次heal效果的目标（如120084 プレゼント・タイム Lv11+ def_up指向heal目标）
            last_heal_targets = getattr(self, '_last_heal_targets', [])
            if last_heal_targets:
                targets = [last_heal_targets[0]]
                _log.info("[AURA_APPLY] %s: healed_target -> %s", caster.name, targets[0].name)
            else:
                targets = []
                _log.info("[AURA_APPLY] %s: healed_target -> no heal target recorded, skip", caster.name)
        # include_triggered_by: 触发上下文目标（被弹友方等）必须包含在目标集合内，
        # 再按 target_count 补足其余友方（230563 星明の誓い「対象の味方を含む味方3体」）。
        # 其余目标沿用 aura 目标排序（距施法者最近优先）。
        if effect_flags_aura.get('include_triggered_by'):
            _it_primary = getattr(self, '_primary_target', None)
            if (_it_primary is not None and _it_primary.is_alive
                    and _it_primary.side == caster.side):
                _it_team = (battlefield.friend_team if caster.side == Side.ALLY
                            else battlefield.enemy_team)
                _it_rest = [u for u in _it_team
                            if u.is_alive and u.unit_id != _it_primary.unit_id]
                _it_rest.sort(key=lambda u: self.target_service._get_sort_key(caster, u))
                _it_existing = [u for u in targets
                                if u.is_alive and u.unit_id != _it_primary.unit_id]
                _it_merged = [_it_primary]
                _it_seen = {_it_primary.unit_id}
                for _it_u in _it_existing + _it_rest:
                    if _it_u.unit_id not in _it_seen:
                        _it_seen.add(_it_u.unit_id)
                        _it_merged.append(_it_u)
                targets = _it_merged
                _log.info("[AURA_APPLY] %s: include_triggered_by -> %s",
                          caster.name, [t.name for t in targets])
            else:
                _log.info("[AURA_APPLY] %s: include_triggered_by primary unavailable", caster.name)
        aura_target_count = effect_flags_aura.get('target_count')
        if aura_target_count is not None and aura_target_count > 0 and len(targets) > aura_target_count:
            targets = targets[:aura_target_count]
            _log.info("[AURA_APPLY] %s: limited targets by target_count=%d -> %s",
                      caster.name, aura_target_count, [t.name for t in targets])

        # cover替换：如果cover生效，debuff目标也应替换为cover者
        if is_debuff:
            targets = self._apply_cover_debuff_replacement(caster, targets, battlefield)

        return targets, effect_flags_aura, carried_debuff

    def _compute_aura_value_duration(
        self,
        caster: UnitState,
        effect,
        battlefield: BattlefieldState,
        effect_flags_aura: dict,
    ) -> Tuple[int, int, int, str, str]:
        """计算aura效果的value、duration、timing等参数。

        涵盖原 _apply_aura L5668-L5757 的 value/duration/timing 计算逻辑：
        - hp_scaling: 基于caster或最近敌方HP比例缩放value
        - duration_type: 决定duration和timing（action/hit/attack/attacker_action/skill/turn/其他）
        - hit_limited_from_dur: 从duration提取的hit_limited值（仅duration_type=hit时）
        - 特殊处理：add_damage_to_attack with hit_limited>0 时设置 skip_restore=True, duration=1
        - 特殊处理：duration_type=attack 且非 hit_limited_lifecycle 时设置 attack_limited=1

        注意：effect_flags_aura 是可变 dict，方法内部可能修改其内容
       （如设置 attack_limited/skip_restore），修改会反映到调用方。

        Args:
            caster: 施法者
            effect: 技能效果对象
            battlefield: 战场状态
            effect_flags_aura: effect.flags 字典（可能被修改）

        Returns:
            (value, duration, hit_limited_from_dur, timing, original_dur_type) 五元组：
            - value: 计算后的值（含hp_scaling）
            - duration: 持续时间（-1表示永续，由hit_limited/attack_limited控制）
            - hit_limited_from_dur: 从duration提取的hit_limited值
            - timing: AuraUpdateTiming值
            - original_dur_type: 原始duration_type字符串（用于清理）
        """
        # === value 计算（含 hp_scaling + value_tag 解析） ===
        # value_tag 解析：支持基于技能等级的动态值（如 PS3 130163 evade 的 kaihi%、dmg_dealt_up 的 dmg%）
        # 当 effect.value 为 None 且配置了 value_tag 时，从技能等级数据解析对应 tag 的数值
        if effect.value is None and getattr(effect, 'value_tag', None):
            resolved = self._resolve_tag_value_for_caster(caster, effect, effect.value_tag)
            value = float(resolved) if resolved is not None else 0
            if resolved is not None:
                _log.info("[AURA_APPLY] %s: resolved value_tag '%s' -> %.1f (Lv%d)",
                          caster.name, effect.value_tag, value,
                          caster.skill_levels.get(self._current_skill_id, 1))
        else:
            value = effect.value or 0
        hp_scaling_buff = effect_flags_aura.get('hp_scaling')
        if hp_scaling_buff and value > 0:
            if effect_flags_aura.get('hp_scaling_enemy'):
                enemies = [u for u in battlefield.enemy_team if u.is_alive]
                if enemies:
                    rc, cc = _POS_RC[caster.position]
                    nearest = min(enemies, key=lambda u: (
                        (_POS_RC[u.position][0] - rc) ** 2 + (_POS_RC[u.position][1] - cc) ** 2,
                        _POS_RC[u.position][0], _POS_RC[u.position][1]
                    ))
                    hp_ratio = nearest.current_hp / nearest.max_hp if nearest.max_hp > 0 else 0
                else:
                    hp_ratio = 0
            else:
                hp_ratio = caster.current_hp / caster.max_hp if caster.max_hp > 0 else 0
            original_value = value
            value = value * hp_ratio
            _log.info("[AURA_APPLY] %s: HP-scaling buff hp_ratio=%.3f value %.1f -> %.1f",
                      caster.name, hp_ratio, original_value, value)

        # scale_by_ally_element_count: 按「自身以外の指定属性友方の人数」缩放 value（上限あり）。
        # 153301 PS2 130195「シャイ属性の味方の防御力を上昇させる。自身以外で編成されている
        # シャイ属性の味方1人につき{def}%上昇させ、3人を上限とする」。
        # 注意：缩放的是**每个目标各自获得的值**，与目标集合本身（含自身）无关。
        _el_scale = effect_flags_aura.get('scale_by_ally_element_count')
        if isinstance(_el_scale, dict) and value:
            _es_elements = _el_scale.get('elements')
            if _es_elements is None:
                _es_elements = ([_el_scale.get('element')]
                                if _el_scale.get('element') is not None else [])
            try:
                _es_elements = {int(e) for e in _es_elements if e is not None}
            except (TypeError, ValueError):
                _es_elements = set()
            _es_exclude_self = bool(_el_scale.get('exclude_self', True))
            _es_max = int(_el_scale.get('max_count', 0) or 0)
            from src.entities_v2.enums import Side as _SideES
            _es_team = (battlefield.friend_team if caster.side == _SideES.ALLY
                        else battlefield.enemy_team)
            _es_others = [
                u for u in _es_team
                if u.is_alive
                and (not _es_exclude_self or u.unit_id != caster.unit_id)
                and (not _es_elements
                     or getattr(u, 'element', 0) in _es_elements
                     or getattr(u, 'sub_element', 0) in _es_elements)
            ]
            _es_count = len(_es_others)
            if _es_max > 0:
                _es_count = min(_es_count, _es_max)
            _es_before = value
            value = value * _es_count
            _log.info("[AURA_APPLY] %s: scale_by_ally_element_count elements=%s matched=%d%s "
                      "value %.1f -> %.1f",
                      caster.name, sorted(_es_elements), _es_count,
                      (f" (capped at {_es_max})" if _es_max > 0 else ""),
                      _es_before, value)

        # === duration / hit_limited_from_dur 计算 ===
        dur_type = getattr(effect, 'duration_type', None) or "action"
        original_dur_type = getattr(effect, 'duration_type', None) or ""  # 保存原始duration_type用于清理
        effect_dur = getattr(effect, 'duration', None)
        if dur_type == "hit":
            # Hit-limited effects: duration=-1 (permanent), lifespan controlled by hit_limited
            hit_limited_from_dur = effect_dur if effect_dur and effect_dur > 0 else 0
            duration = -1
        elif dur_type == "attack":
            # Attack-limited effects: duration=-1 (permanent), lifespan controlled by attack_limited
            hit_limited_from_dur = 0
            duration = -1
            # debuff_immune/dmg_invulnerable不应设置attack_limited——它们的生命周期由hit_limited控制
            # （阻挡N次后消失），而非在持有者攻击后消失
            is_hit_limited_lifecycle = effect.effect_type in ("debuff_immune", "DebuffImmune",
                                                              "dmg_invulnerable", "DmgInvulnerable")
            if not is_hit_limited_lifecycle and not (effect_flags_aura and effect_flags_aura.get('attack_limited')):
                if effect_flags_aura is None:
                    effect_flags_aura = {}
                effect_flags_aura['attack_limited'] = 1
        elif dur_type == "attacker_action":
            # Guard: duration=-1 (permanent), lifespan controlled by triggered_by_attacker
            # Cleaned up immediately after the triggering skill ends (not at attacker's action end)
            hit_limited_from_dur = 0
            duration = -1
        elif effect_dur is not None:
            hit_limited_from_dur = 0
            duration = effect_dur
        else:
            hit_limited_from_dur = 0
            # add_damage_to_attack (EnchantDamage) with hit_limited > 0:
            # null durationは当次行動終了までに期限切れするべき（skip_restoreでjust_applied保護をバイパス）
            # hit_limitedで消費されなかった場合も行動終了時に削除される（如 追撃符 130051）
            _enchant_with_hit_limit = (effect.effect_type == "add_damage_to_attack"
                                       and effect_flags_aura
                                       and int(effect_flags_aura.get('hit_limited', 0)) > 0)
            if _enchant_with_hit_limit:
                duration = 1
                effect_flags_aura['skip_restore'] = True
                _log.info("[AURA_APPLY] %s: add_damage_to_attack hit_limited>0 null duration -> dur=1 skip_restore=True",
                          caster.name)
            else:
                duration = -1

        # === timing 计算（基于 duration_type） ===
        if dur_type == "action":
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
            # duration_owner: 当flags中指定duration_owner="caster"时，
            # duration在施法者行动结束时减少，而非目标行动结束时减少
            if effect_flags_aura.get('duration_owner') == 'caster':
                timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value
                _log.info("[AURA_APPLY] %s: duration_owner=caster -> timing=DURABLE_SOURCE_MANEUVER_END", caster.name)
        elif dur_type == "hit":
            # Hit-limited: use DURABLE_WHEN_USED timing (never expires on turn/action boundaries)
            timing = AuraUpdateTiming.DURABLE_WHEN_USED.value
        elif dur_type == "attack":
            # Attack-limited: use DURABLE_WHEN_USED timing (never expires on turn/action boundaries)
            timing = AuraUpdateTiming.DURABLE_WHEN_USED.value
        elif dur_type == "skill":
            # 技能内临时效果：技能结束时立即消失
            timing = AuraUpdateTiming.EPHEMERAL_SKILL_END.value
        elif dur_type == "attacker_action":
            # Guard: use DURABLE_WHEN_USED timing (never expires on turn/action boundaries)
            # Cleaned up immediately after the triggering skill ends
            timing = AuraUpdateTiming.DURABLE_WHEN_USED.value
        elif dur_type == "turn":
            # 回合制: 不在行动结束时递减（DURABLE_WHEN_USED不被process_maneuver_end处理）
            # 由aura_service.process_turn_end在回合结束时统一递减
            timing = AuraUpdateTiming.DURABLE_WHEN_USED.value
            _log.info("[AURA_APPLY] %s: duration_type=turn -> timing=DURABLE_WHEN_USED (decrement at turn end)", caster.name)
        else:
            timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value

        return value, duration, hit_limited_from_dur, timing, original_dur_type

    def _decide_darkness_roll(self, caster: UnitState, d_pct: float) -> bool:
        """黑暗単一debuffの掷骰（逐步暴击分支决策対応）。True=MISS。

        _random_draw_override_func 設定時（逐步暴擊モード）はユーザー選択を優先：
        candidates=[{index:0, 黑暗発動→MISS, weight=pct}, {index:1, 命中, weight=100-pct}]、
        decision_type='darkness'。未設定時は random.random()*100 < d_pct。
        """
        override = getattr(self, '_random_draw_override_func', None)
        if override is not None:
            ctx = {
                'caster_name': caster.name,
                'caster_id': caster.unit_id,
                'skill_name': self._get_skill_name(getattr(self, '_current_skill_id', 0)),
                'skill_id': getattr(self, '_current_skill_id', 0),
                'darkness_pct': d_pct,
                'candidates': [
                    {'index': 0, 'description': f'黑暗発動→MISS ({d_pct:g}%)', 'weight': d_pct},
                    {'index': 1, 'description': f'命中 ({100 - d_pct:g}%)', 'weight': 100 - d_pct},
                ],
                'decision_type': 'darkness',
            }
            try:
                selected_idx = override(ctx)
                if selected_idx in (0, 1):
                    _log.info("[DARKNESS_MISS] %s: step-crit override -> %s (pct=%.1f%%)",
                              caster.name, "MISS" if selected_idx == 0 else "命中", d_pct)
                    return selected_idx == 0
                _log.warning("[DARKNESS_MISS] %s: invalid override index %s, fallback to random",
                             caster.name, selected_idx)
            except Exception as e:
                _log.warning("[DARKNESS_MISS] %s: override error %s, fallback to random",
                             caster.name, e)
        return random.random() * 100 < d_pct

    def _roll_darkness_miss(self, caster: UnitState) -> bool:
        """黑暗判定：施法者持有darkness debuff时按value%掷骰，命中则本次效果MISS。

        适用范围（与游戏设计确认一致）：
        - 伤害：damage_service.calculate_damage 内 per-target 掷骰，全hit MISS
        - buff/debuff付与：_check_aura_target_skip（_apply_aura路径）与
          _apply_add_status 等付与路径 per-target 掷骰，付与失败
        多层黑暗独立掷骰，任一命中即MISS。不消耗目标回避buff（独立判定链）。
        逐步暴击モードでは _random_draw_override_func 経由でユーザー選択可能
        （decision_type='darkness'、候選=[MISS(weight=pct), 命中(weight=100-pct)]）。
        """
        darkness_debuffs = [d for d in caster.debuffs
                            if d.effect_type == SkillEffectType.DARKNESS.value]
        for d_buff in darkness_debuffs:
            d_pct = getattr(d_buff, 'value', 0) or 0
            if self._decide_darkness_roll(caster, d_pct):
                _log.info("[DARKNESS_MISS] %s: darkness debuff (pct=%.1f%%) triggered MISS on buff/debuff application",
                          caster.name, d_pct)
                return True
        return False

    def _check_aura_target_skip(
        self,
        caster: UnitState,
        target: UnitState,
        effect,
        effect_flags_aura: dict,
        is_debuff: bool,
        carried_debuff: bool,
        mapped_effect_type: str,
        effect_condition,
        skip_per_target_condition: bool,
    ) -> Tuple[bool, bool, Optional[dict]]:
        """检查aura效果对当前目标是否应跳过。

        涵盖原 _apply_aura L5732-L5894 的 per-target 跳过检查逻辑：
        - _check_target_condition 条件检查（除非 skip_per_target_condition）
        - carried_debuff 转换（同阵营时 actual_is_debuff=False）
        - mark with is_buff_mark 转换（actual_is_debuff=False）
        - skip_if_exists 检查（mark 已有则跳过）
        - max_stacks 检查（mark 达上限则跳过）
        - debuff_immune 检查（消费 immune，记录 blocked）
        - linked_mark 检查（mark 被免疫/闪避则跳过绑定 debuff）
        - _skill_evaded_targets 检查（含清廉なる一撃特殊处理）
        - evade buff 检查（含 sure_hit 优先，消费 evade）

        副作用（方法内执行）：
        - 消费 debuff_immune（_consume_debuff_immune）
        - 消费 evade buff（hit_limited -= 1，可能移除）
        - 添加到 _debuff_immune_blocked_targets
        - 添加到 _skill_evaded_targets

        Args:
            caster: 施法者
            target: 当前目标单位
            effect: 技能效果对象
            effect_flags_aura: effect.flags 字典
            is_debuff: 是否为debuff（原始值）
            carried_debuff: 是否为carried_debuff载荷
            mapped_effect_type: 映射后的effect_type字符串
            effect_condition: effect.condition 字典（可能为None）
            skip_per_target_condition: 是否跳过per-target条件检查

        Returns:
            (skip, actual_is_debuff, blocked_detail) 三元组：
            - skip: True表示跳过此目标
            - actual_is_debuff: 修正后的is_debuff（可能因carried_debuff/is_buff_mark转为False）
            - blocked_detail: 被免疫/闪避时的详情字典（调用方追加到blocked_details），None表示无
        """
        # === 黑暗判定（buff/debuff付与与伤害同规则受命中率操作） ===
        # 施法者持有darkness debuff时，对敌方付与debuff、对己方/自身付与buff均按value%掷骰，
        # MISS则本次付与失败。先于回避判定：黑暗MISS不消耗目标回避buff（两条独立判定链）。
        # 粒度与伤害路径一致：per-effect per-target独立掷骰（damage为per calculate_damage调用）。
        if self._roll_darkness_miss(caster):
            blocked_detail = {
                "target": target.name,
                "target_id": target.unit_id,
                "effect": f"标记「{effect_flags_aura.get('mark_name', '')}」" if mapped_effect_type == SkillEffectType.MARK.value and effect_flags_aura and effect_flags_aura.get('mark_name') else mapped_effect_type,
                "source": caster.name,
                "source_id": caster.unit_id,
                "reason": "darkness",
            }
            return True, is_debuff, blocked_detail

        # === per-target 条件检查 ===
        if not skip_per_target_condition and not self._check_target_condition(target, effect_condition):
            _log.info("[AURA_APPLY] %s -> %s: SKIPPED (condition %s not met)",
                      caster.name, target.name, effect_condition.get('type') if effect_condition else 'none')
            return True, is_debuff, None

        # === actual_is_debuff 修正 ===
        actual_is_debuff = is_debuff
        if carried_debuff and caster.side == target.side:
            actual_is_debuff = False
            _log.info("[AURA_APPLY] %s -> %s: carried_debuff applied as buff (payload will trigger on attack)",
                      caster.name, target.name)

        # Mark with is_buff_mark flag should be stored as buff, not debuff
        if effect.effect_type == "mark" and effect_flags_aura.get('is_buff_mark'):
            actual_is_debuff = False
            _log.info("[AURA_APPLY] %s -> %s: mark '%s' stored as buff (is_buff_mark=True)",
                      caster.name, target.name, effect_flags_aura.get('mark_name', ''))

        # === skip_if_exists: 若目标已有同名mark则跳过付与 ===
        if (effect.effect_type == "mark" and effect_flags_aura.get('skip_if_exists')):
            mark_name_to_check = effect_flags_aura.get('mark_name', '')
            already_has = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name_to_check
                for b in target.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name_to_check
                for d in target.debuffs
            )
            if already_has:
                _log.info("[AURA_APPLY] %s -> %s: mark '%s' SKIPPED (skip_if_exists, already has)",
                          caster.name, target.name, mark_name_to_check)
                return True, actual_is_debuff, None

        # === max_stacks: 若目标已持有同名mark达到上限则跳过 ===
        if effect.effect_type == "mark":
            _max_stacks = effect_flags_aura.get('max_stacks')
            _max_stacks_tag = effect_flags_aura.get('max_stacks_tag')
            if _max_stacks is not None or _max_stacks_tag:
                _actual_max = _max_stacks
                if _max_stacks_tag:
                    _resolved = self._resolve_tag_value_for_caster(caster, effect, _max_stacks_tag)
                    if _resolved is not None:
                        _actual_max = int(_resolved)
                if _actual_max is not None:
                    _mark_name_check = effect_flags_aura.get('mark_name', '')
                    _current_count = sum(1 for b in target.buffs
                                        if b.effect_type == SkillEffectType.MARK.value
                                        and getattr(b, 'name', '') == _mark_name_check)
                    _current_count += sum(1 for d in target.debuffs
                                         if d.effect_type == SkillEffectType.MARK.value
                                         and getattr(d, 'name', '') == _mark_name_check)
                    if _current_count >= _actual_max:
                        _log.info("[AURA_APPLY] %s -> %s: mark '%s' SKIPPED (max_stacks %d >= %d)",
                                  caster.name, target.name, _mark_name_check, _current_count, _actual_max)
                        return True, actual_is_debuff, None

        # === debuff_immune 检查 ===
        if actual_is_debuff and self._has_debuff_immune(target):
            _log.info("[AURA_APPLY] %s -> %s: DEBUFF BLOCKED (debuff_immune active)",
                      caster.name, target.name)
            # 消费debuff_immune的hit_limited
            self._consume_debuff_immune(target)
            # 记录被免疫的目标，供linked_mark检查使用
            if not hasattr(self, '_debuff_immune_blocked_targets'):
                self._debuff_immune_blocked_targets = set()
            self._debuff_immune_blocked_targets.add(target.unit_id)
            blocked_detail = {
                "target": target.name,
                "target_id": target.unit_id,
                "effect": f"标记「{effect_flags_aura.get('mark_name', '')}」" if mapped_effect_type == SkillEffectType.MARK.value and effect_flags_aura and effect_flags_aura.get('mark_name') else mapped_effect_type,
                "source": caster.name,
                "source_id": caster.unit_id,
                "reason": "debuff_immune",
            }
            return True, actual_is_debuff, blocked_detail

        # === linked_mark 检查 ===
        linked_mark_name = effect_flags_aura.get('linked_mark') if effect_flags_aura else None
        if linked_mark_name and actual_is_debuff:
            # 检查目标是否拥有对应的mark（debuff形式）
            has_mark = any(
                getattr(d, 'name', '') == linked_mark_name
                for d in target.debuffs
            )
            # 也检查目标是否因debuff_immune而未获得mark
            blocked_targets = getattr(self, '_debuff_immune_blocked_targets', set())
            if not has_mark and target.unit_id in blocked_targets:
                _log.info("[AURA_APPLY] %s -> %s: SKIPPED (linked_mark '%s' was blocked by debuff_immune)",
                          caster.name, target.name, linked_mark_name)
                blocked_detail = {
                    "target": target.name,
                    "target_id": target.unit_id,
                    "effect": mapped_effect_type,
                    "source": caster.name,
                    "source_id": caster.unit_id,
                    "reason": "linked_mark_blocked",
                    "linked_mark": linked_mark_name,
                }
                return True, actual_is_debuff, blocked_detail

        # === _skill_evaded_targets 检查（含清廉なる一撃特殊处理） ===
        # Skip debuff on targets that fully evaded the preceding damage
        # 例外（游戏bug仿真）：清廉なる一撃(120148/220372)对主目标的mark不绑定前置伤害，
        # 独立消耗1层闪避。仅限该技能的主目标（_original_primary_target），
        # 邻接副目标和其他技能的mark/debuff仍被正常跳过。
        _SEIKEI_SKILL_IDS = {120148, 220372}
        _is_seikei_primary_mark = (
            mapped_effect_type == SkillEffectType.MARK.value
            and self._current_skill_id in _SEIKEI_SKILL_IDS
            and getattr(self, '_original_primary_target', None) is not None
            and target.unit_id == self._original_primary_target.unit_id
        )
        if actual_is_debuff and target.unit_id in getattr(self, '_skill_evaded_targets', set()):
            if _is_seikei_primary_mark:
                _log.info("[AURA_APPLY] %s -> %s: 清廉なる一撃 primary target mark not skipped, will trigger separate evasion check (game bug simulation)",
                          caster.name, target.name)
                # 不跳过，fall through到下方正常闪避检查，独立消耗1层闪避
            else:
                _log.info("[AURA_APPLY] %s -> %s: DEBUFF SKIPPED (target fully evaded damage)",
                          caster.name, target.name)
                # 记录被闪避的目标，供linked_mark检查使用
                self._debuff_immune_blocked_targets.add(target.unit_id)
                blocked_detail = {
                    "target": target.name,
                    "target_id": target.unit_id,
                    "effect": f"标记「{effect_flags_aura.get('mark_name', '')}」" if mapped_effect_type == SkillEffectType.MARK.value and effect_flags_aura and effect_flags_aura.get('mark_name') else mapped_effect_type,
                    "source": caster.name,
                    "source_id": caster.unit_id,
                    "reason": "evade",
                }
                return True, actual_is_debuff, blocked_detail

        # === evade buff 检查（含 sure_hit 优先） ===
        if actual_is_debuff and caster.side != target.side:
            evade_buffs = [b for b in target.buffs if b.effect_type == SkillEffectType.EVADE.value and b.hit_limited > 0]
            if evade_buffs:
                # 必中效果优先：施法者持有sure_hit时，目标的闪避不触发且不消耗
                sure_hit_buffs = [b for b in caster.buffs if b.effect_type == SkillEffectType.SURE_HIT.value]
                if sure_hit_buffs:
                    _log.info("[EVADE] %s has sure_hit, %s's evade NOT triggered for debuff %s",
                              caster.name, target.name, effect.effect_type)
                else:
                    ev_buff = evade_buffs[0]
                    ev_buff.hit_limited -= 1
                    _log.info("[EVADE] %s evades debuff from %s (effect=%s)! hit_limited=%d",
                              target.name, caster.name, effect.effect_type, ev_buff.hit_limited)
                    if ev_buff.hit_limited <= 0:
                        target.buffs = [b for b in target.buffs if b.buff_id != ev_buff.buff_id]
                        _log.info("[EVADE] %s: Evade buff EXPIRED", target.name)
                    # 技能级别闪避：同一技能内后续所有debuff效果也全部跳过（仅消耗1层闪避）
                    self._skill_evaded_targets.add(target.unit_id)
                    _log.info("[EVADE] %s: added to _skill_evaded_targets (rest of skill will skip)", target.name)
                    # 记录被闪避的目标，供linked_mark检查使用
                    self._debuff_immune_blocked_targets.add(target.unit_id)
                    blocked_detail = {
                        "target": target.name,
                        "target_id": target.unit_id,
                        "effect": f"标记「{effect_flags_aura.get('mark_name', '')}」" if mapped_effect_type == SkillEffectType.MARK.value and effect_flags_aura and effect_flags_aura.get('mark_name') else mapped_effect_type,
                        "source": caster.name,
                        "source_id": caster.unit_id,
                        "reason": "evade",
                    }
                    return True, actual_is_debuff, blocked_detail

        # 所有检查通过，不跳过
        return False, actual_is_debuff, None

    def _build_aura_buff_state(
        self,
        caster: UnitState,
        target: UnitState,
        effect,
        effect_flags_aura: dict,
        battlefield: BattlefieldState,
        mapped_effect_type: str,
        actual_is_debuff: bool,
        carried_debuff: bool,
        value: int,
        duration: int,
        hit_limited_from_dur: int,
        timing: str,
        original_dur_type: str,
        shield_value_for_buff: int = 0,
    ) -> Tuple["BuffState", int, int]:
        """构造 BuffState 对象并设置所有属性。

        涵盖原 _apply_aura L5781-L6075 的逻辑（不含 shield 特殊处理 L5747-L5779）：
        - aura_name 设置（mark_name/buff_name）
        - resolved_value_tag 解析（0=percent, 1=fixed）
        - attack_limited_val 计算（含 guard 新旧版本区分）
        - _aura_source_unit_id 计算（双向 damage_link 占位，当前恒为 caster）
        - final_value 计算（scale_by_target_hp_ratio / scale_by_alive_allies /
          value_scales_with_self_mark_count / double_for_character_type）
        - _hlf 构造（carried_debuff payload / add_status / splash_to_adjacent）
        - BuffState 创建
        - BuffState 属性设置（damage_element / shield_amount / stackable /
          stack_count / is_memory_buff / threshold_pct / caster_alive /
          unremovable / skip_restore / hp_threshold / mark_condition /
          hp_ratio_dynamic / hp_ratio_dynamic_direct / hp_ratio_dynamic_inverse /
          target_hp_ratio_higher_than_self / attacker_hp_ratio_gt_self /
          linked_mark / linked_buff_id / original_duration_type /
          BlockSpecificAura / HOT heal_base 等）

        注意：shield 特殊处理（计算 shield_value 并修改 target.shield 等）由调用方
        在调用本方法之前执行，通过 shield_value_for_buff 参数传入实际盾值。

        Args:
            caster: 施法者
            target: 当前目标单位
            effect: 技能效果对象
            effect_flags_aura: effect.flags 字典
            battlefield: 战场状态
            mapped_effect_type: 映射后的effect_type字符串
            actual_is_debuff: 修正后的is_debuff（可能因carried_debuff/is_buff_mark转为False）
            carried_debuff: 是否为carried_debuff载荷
            value: 基础value（含hp_scaling，未含per-target缩放）
            duration: 持续时间
            hit_limited_from_dur: 从duration提取的hit_limited值
            timing: AuraUpdateTiming值
            original_dur_type: 原始duration_type字符串
            shield_value_for_buff: shield实际盾值（仅shield效果有值，默认0）

        Returns:
            (aura, final_value, resolved_value_tag) 三元组：
            - aura: 构造好的 BuffState 对象（未添加到target）
            - final_value: 最终value（含per-target缩放）
            - resolved_value_tag: value_tag (0=percent, 1=fixed)
        """
        # === aura_name 设置 ===
        aura_name = mapped_effect_type
        # For marks, store the mark_name from flags as the name for counting
        if effect.effect_type == "mark" and effect_flags_aura.get('mark_name'):
            aura_name = effect_flags_aura.get('mark_name')
        # 通用buff_name: 允许任意aura效果设置独特的name，用于linked_buff_id精确联动
        # （如130126 PS2的shield消失时联动移除atk_up，需要atk_up有匹配的name）
        elif effect_flags_aura and effect_flags_aura.get('buff_name'):
            aura_name = effect_flags_aura.get('buff_name')

        # === resolved_value_tag 解析 ===
        # 从flags中解析value_tag: 0=百分比, 1=固定值
        resolved_value_tag = 0
        if effect_flags_aura:
            vt = effect_flags_aura.get('value_type', 'percent')
            resolved_value_tag = 0 if vt == 'percent' else 1

        # === attack_limited_val 计算 ===
        # Guard effects: 根据duration_type区分新旧guard
        # - 新版guard（130034 cover附带，duration_type="attacker_action"）: 使用特殊机制，不使用attack_limited
        # - 旧版guard（130009等）: 使用attack_limited=1在受攻击后消失
        attack_limited_val = int(effect_flags_aura.get('attack_limited', 0)) if effect_flags_aura else 0
        is_guard = mapped_effect_type == SkillEffectType.GUARD.value
        duration_type = getattr(effect, 'duration_type', None)
        if is_guard and duration_type == "attacker_action":
            # 新版guard使用attacker_action timing，不使用attack_limited
            # 由unit.guard_active机制处理
            attack_limited_val = 0

        # === _aura_source_unit_id 计算（双向 damage_link 占位） ===
        # 双向ダメージリンク: source_unit_id指向配对目标而非施法者
        # 当前 damage_link 已独立存储，is_bidir_damage_link 恒为 False
        _bidir_link_map = {}
        is_bidir_damage_link = False
        _aura_source_unit_id = caster.unit_id
        if is_bidir_damage_link and target.unit_id in _bidir_link_map:
            _aura_source_unit_id = _bidir_link_map[target.unit_id]

        # === final_value 计算（含多种缩放） ===
        _add_status_flag = effect_flags_aura.get('add_status') if effect_flags_aura else None
        # scale_by_target_hp_ratio: 按目标当前HP比例线性缩放value
        # （如130017「最高{def}%低下させる」「対象のHPが多いほど高い効果を発揮する」）
        final_value = value
        if effect_flags_aura and effect_flags_aura.get('scale_by_target_hp_ratio'):
            hp_ratio = (target.current_hp / target.max_hp) if target.max_hp > 0 else 0
            final_value = value * hp_ratio
            _log.info("[AURA_APPLY] %s -> %s: scale_by_target_hp_ratio hp_ratio=%.3f value %.1f -> %.1f",
                      caster.name, target.name, hp_ratio, value, final_value)
        # scale_by_alive_allies: 按生存友方数（含自身）比例缩放value
        # （如130098 みんなをおたすけ「生存している味方の数が多いほど高い効果を発揮する」）
        # 公式: actual = max_value × (alive_allies_incl_self / initial_ally_count_incl_self)
        # 6人满员=100% max_value，3人=50%，1人=16.7%
        # 初始友方数 = team列表长度（含已倒下单位，单位倒下后不从team移除）
        if effect_flags_aura and effect_flags_aura.get('scale_by_alive_allies'):
            from src.entities_v2.enums import Side as _SideSAA
            team = battlefield.friend_team if caster.side == _SideSAA.ALLY else battlefield.enemy_team
            alive_allies = sum(1 for u in team if u.is_alive)
            initial_allies = len(team)
            if initial_allies > 0:
                scale_factor = alive_allies / initial_allies
            else:
                scale_factor = 0.0
            final_value = value * scale_factor
            _log.info("[AURA_APPLY] %s -> %s: scale_by_alive_allies alive=%d initial=%d factor=%.4f value %.1f -> %.1f",
                      caster.name, target.name, alive_allies, initial_allies, scale_factor, value, final_value)
        # value_scales_with_self_mark_count: 自身の指定mark数でvalueを乗算
        # （如120093 除災招福 Lv11+「お餅1つにつきatk%/def%上昇(最大6つ)」）
        # 公式: final_value = value × min(mark_count, max_count)
        if effect_flags_aura and effect_flags_aura.get('value_scales_with_self_mark_count'):
            _mochi_mark_name = effect_flags_aura.get('mark_name', '')
            _mochi_max_count = int(effect_flags_aura.get('max_count', 0))
            _mochi_count = sum(1 for b in caster.buffs
                               if b.effect_type == SkillEffectType.MARK.value
                               and getattr(b, 'name', '') == _mochi_mark_name)
            _mochi_count += sum(1 for d in caster.debuffs
                                if d.effect_type == SkillEffectType.MARK.value
                                and getattr(d, 'name', '') == _mochi_mark_name)
            if _mochi_max_count > 0:
                _effective_count = min(_mochi_count, _mochi_max_count)
            else:
                _effective_count = _mochi_count
            final_value = value * _effective_count
            _log.info("[AURA_APPLY] %s -> %s: value_scales_with_self_mark_count '%s' count=%d effective=%d max=%d value %.1f -> %.1f",
                      caster.name, target.name, _mochi_mark_name, _mochi_count,
                      _effective_count, _mochi_max_count, value, final_value)
        # double_for_character_type: 指定character_typeの対象はvalueが2倍

        # （130024 ヒール・アクティブ「物理タイプの味方の場合、バフ効果が2倍になる」）
        # 適用: aura value確定後(final_value)に2倍を掛ける
        if effect_flags_aura and effect_flags_aura.get('double_for_character_type'):
            _dct = effect_flags_aura.get('double_for_character_type')
            if target.character_type == _dct:
                _pre_dct = final_value
                final_value = final_value * 2
                _log.info("[AURA_APPLY] %s -> %s: double_for_character_type=%d value %.1f -> %.1f",
                          caster.name, target.name, _dct, _pre_dct, final_value)

        # value_scales_with_target_mark_count: 按**目标**持有的指定 mark 数量缩放 value。
        # 130199 PS「「注目」1つにつき{atk}%低下させ（重複可）、5個を上限とする」
        # = 对持有 N 枚「注目」的敌人施加 atk_down（N × per_mark），并把实际枚数记录到
        #   aura.mark_stack_basis，供叙事与调试读取（重複可 = 每次触发独立付与）。
        # 与 value_scales_with_self_mark_count（按施法者自己的 mark 数）区分：
        # 本键统计的是**当前施加目标**身上的 mark 层数。
        if effect_flags_aura and effect_flags_aura.get('value_scales_with_target_mark_count'):
            _tsc_mark_name = effect_flags_aura.get('mark_name', '')
            _tsc_max_count = int(effect_flags_aura.get('max_count', 0) or 0)
            def _count_target_mark(_u):
                _c = sum(int(getattr(m, 'stack_count', 1) or 1) for m in _u.buffs
                         if m.effect_type == SkillEffectType.MARK.value
                         and getattr(m, 'name', '') == _tsc_mark_name)
                _c += sum(int(getattr(m, 'stack_count', 1) or 1) for m in _u.debuffs
                          if m.effect_type == SkillEffectType.MARK.value
                          and getattr(m, 'name', '') == _tsc_mark_name)
                return _c
            _tsc_count = _count_target_mark(target)
            _tsc_effective = min(_tsc_count, _tsc_max_count) if _tsc_max_count > 0 else _tsc_count
            _tsc_before = final_value
            final_value = final_value * _tsc_effective
            _log.info("[AURA_APPLY] %s -> %s: value_scales_with_target_mark_count '%s' count=%d effective=%d max=%d value %.1f -> %.1f",
                      caster.name, target.name, _tsc_mark_name, _tsc_count,
                      _tsc_effective, _tsc_max_count, _tsc_before, final_value)
            # 记录缩放的枚数基准（叙事/调试用）
            if effect_flags_aura is not None:
                effect_flags_aura['_target_mark_basis'] = _tsc_effective

        # === _hlf 构造（carried_debuff payload） ===
        _hlf = {}
        if carried_debuff:
            _hlf = {
                'carried_debuff': carried_debuff,
                'carried_debuff_type': effect.effect_type,
                'carried_debuff_value': final_value,
                'carried_debuff_duration': duration,
                'carried_debuff_value_tag': resolved_value_tag,
                'carried_debuff_stackable': bool(effect_flags_aura.get('stackable', False)) if effect_flags_aura else False,
                # 130105 PS1: duration_owner="caster" で「自身が次の行動を終えるまで」を実現
                'carried_debuff_duration_owner': effect_flags_aura.get('duration_owner', 'target') if effect_flags_aura else 'target',
            }
            if effect.effect_type == 'poison':
                _hlf['poison_damage_pct'] = effect_flags_aura.get('poison_damage_pct', 10) if effect_flags_aura else 10
        if _add_status_flag:
            _hlf['add_status'] = _add_status_flag
            _hlf['add_status_duration'] = duration
        # 130105 PS1: splash_to_adjacent flag传递到hit_limited_flags
        # 供_process_enchant_damage_for_target中的splash処理セクション识别
        _splash_flag = effect_flags_aura.get('splash_to_adjacent') if effect_flags_aura else None
        if _splash_flag:
            _hlf['splash_to_adjacent'] = True
        if effect_flags_aura and effect_flags_aura.get('consume_once_per_skill'):
            # dmg_invulnerable 的「每技能只消耗1次」是显式opt-in（120117）；
            # 其他阈值型保护仍为逐hit消耗 (hit_limited)。
            _hlf['consume_once_per_skill'] = True

        # === BuffState 创建 ===
        _eff_value_tag = getattr(effect, 'value_tag', None)
        # rdps基线快照：付与瞬间排除我方来源ATK buff的攻击力（附魔/追加/子单位伤害归因用）
        _rdps_tr_snap = getattr(battlefield, 'rdps_tracker', None)
        _snap_atk = self.damage_service._calculate_final_stat(caster, "attack")
        _snap_atk_baseline = (_rdps_tr_snap.compute_ally_excluded_stat(caster, "attack")
                              if _rdps_tr_snap is not None else _snap_atk)
        aura = BuffState(
            buff_id=f"{_aura_source_unit_id}_{self._current_skill_id}_{mapped_effect_type}_{target.unit_id}" + (f"_{_eff_value_tag}" if _eff_value_tag else ""),
            name=aura_name,
            effect_type=mapped_effect_type,
            value=final_value,
            duration=duration,
            timing_type=timing,
            source_unit_id=_aura_source_unit_id,
            source_skill_id=self._current_skill_id,
            caster_attack=_snap_atk,
            caster_attack_baseline=_snap_atk_baseline,
            is_debuff=actual_is_debuff,
            value_tag=resolved_value_tag,
            hit_limited=int(effect_flags_aura.get('hit_limited', hit_limited_from_dur)) if effect_flags_aura else hit_limited_from_dur,
            attack_limited=attack_limited_val,
            hit_limited_flags=_hlf,
        )

        # === BuffState 属性设置 ===
        # 双向ダメージリンク: 标记link_mode
        if is_bidir_damage_link:
            aura.link_mode = "bidirectional"
        # 通用damage_element传递: dmg_taken_up/dmg_taken_down等debuff也需要物理/EN过滤
        # (如130064「2回攻撃を受けるまで物理攻撃による被ダメージ」)
        if effect.effect_type != "shield" and effect_flags_aura:
            dmg_elem_str = effect_flags_aura.get('damage_element', '')
            if dmg_elem_str == 'physical':
                aura.damage_element = 1
            elif dmg_elem_str == 'en':
                aura.damage_element = 2
        # 盾buff: 存储实际贡献的盾值，用于叠加盾正确扣除
        if effect.effect_type == "shield":
            aura.shield_amount = shield_value_for_buff
            # 设置damage_element: physical=1, en=2, all=0
            shield_elem = effect_flags_aura.get('damage_element', '')
            if shield_elem == 'physical':
                aura.damage_element = 1
            elif shield_elem == 'en':
                aura.damage_element = 2
            # shield_decay_pct: 每行动衰减百分比（如110012「1行動に付き最大値の25%減少する」）
            decay_pct = int(effect_flags_aura.get('shield_decay_pct', 0)) if effect_flags_aura else 0
            if decay_pct > 0 and shield_value_for_buff > 0:
                aura.shield_decay_pct = decay_pct
                aura.initial_shield_value = shield_value_for_buff
                _log.info("[AURA_APPLY] %s -> %s: shield_decay_pct=%d initial_shield_value=%d",
                          caster.name, target.name, decay_pct, shield_value_for_buff)
            # remove_when_depleted: 盾被打空时该盾 buff 立即失効（130200 プレイコール
            # 「ステルスと『偵察』は…シールドの消滅と同時に解除される」の触发点）
            if effect_flags_aura and effect_flags_aura.get('remove_when_depleted'):
                aura.remove_when_depleted = True
                _log.info("[AURA_APPLY] %s -> %s: shield remove_when_depleted=True (linked buffs cascade on depletion)",
                          caster.name, target.name)
        # mark_stat_bonus: 实时属性加成（如120171「ブレイブバレット」的atk_up/crit_dmg_up）
        # 由 buff_stat_bonus字段在damage_service._calc_mark_stat_bonus 中读取聚合
        if effect_flags_aura and effect_flags_aura.get('mark_stat_bonus'):
            aura.mark_stat_bonus = effect_flags_aura['mark_stat_bonus']
            _log.info("[AURA_APPLY] %s -> %s: mark_stat_bonus=%s",
                      caster.name, target.name, effect_flags_aura['mark_stat_bonus'])
        if getattr(effect, 'flags', None) and effect.flags.get('stackable'):
            import uuid
            aura.buff_id = f"{caster.unit_id}_{mapped_effect_type}_{target.unit_id}_{uuid.uuid4().hex[:8]}"
            aura.is_stackable = True
            _log.info("[AURA_APPLY] %s: stackable buff -> unique id=%s", caster.name, aura.buff_id)
        # stack_count: 多段锁血等buff的耐久次数（如110070 cheat_death Lv11+=1~5）
        _stack_count = int(effect_flags_aura.get('stack_count', 0)) if effect_flags_aura else 0
        if _stack_count > 1:
            aura.stack_count = _stack_count
            _log.info("[AURA_APPLY] %s: stack_count=%d on %s (multi-hit cheat_death)",
                      caster.name, _stack_count, mapped_effect_type)
        if self._is_memory_card_execution:
            aura.is_memory_buff = True
            _log.info("[AURA_APPLY] %s: memory card buff -> is_memory_buff=True", caster.name)

        # HOT不暴击，无需快照暴击率

        # dmg_invulnerable: 存储threshold_pct（伤害阈值百分比）
        if mapped_effect_type == SkillEffectType.DMG_INVULNERABLE.value:
            # threshold_pct from flags or value field
            # JSON中的值是百分比形式（如1.75表示1.75%），需除以100转为小数
            threshold = effect_flags_aura.get('threshold_pct', 0)
            if threshold > 0:
                threshold = threshold / 100.0
            elif value and value > 0:
                threshold = value / 100.0
            aura.threshold_pct = threshold
            _log.info("[DMG_INVULNERABLE] %s -> %s: threshold_pct=%.2f hit_limited=%d",
                      caster.name, target.name, threshold, aura.hit_limited)

        # dmg_taken_down_threshold: HP阈值减伤 buff (130160 サマータイム・ロマンス)
        # threshold_pct: 阈值百分比 (如20表示20% current_hp)
        # threshold_base: 阈值基数来源 ("current_hp" / "max_hp")
        # hit_count: 减伤可生效的 hit 次数 (1/2/3)，存入 hit_limited 字段
        if effect.effect_type == "dmg_taken_down_threshold":
            _thr_pct = effect_flags_aura.get('threshold_pct', 0) if effect_flags_aura else 0
            _thr_base = effect_flags_aura.get('threshold_base', 'current_hp') if effect_flags_aura else 'current_hp'
            aura.threshold_pct = float(_thr_pct)
            aura.threshold_base = _thr_base
            # hit_count 直接作为 hit_limited（每次被击中消耗1次）
            _dtd_hit_count = getattr(effect, 'hit_count', 0) or 0
            if _dtd_hit_count > 0:
                aura.hit_limited = int(_dtd_hit_count)
            _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s -> %s: threshold_pct=%.2f threshold_base=%s hit_limited=%d value=%.2f",
                      caster.name, target.name, aura.threshold_pct, aura.threshold_base, aura.hit_limited, final_value)

        # caster_alive标记：施法者死亡时此buff自动消失
        if effect_flags_aura.get('caster_alive'):
            aura.caster_alive = True
            _log.info("[AURA_APPLY] %s: caster_alive flag set on %s", caster.name, mapped_effect_type)

        # unremovable标记：此buff不可被驱散或过期移除
        if effect_flags_aura.get('unremovable'):
            aura.unremovable = True
            _log.info("[AURA_APPLY] %s: unremovable flag set on %s", caster.name, mapped_effect_type)

        # source_death_remove标记：付与者死亡时此buff/debuff自动消失
        # （如130161 PS1 def_down「防御デバフは付与者が倒れると解除される」）
        if effect_flags_aura.get('source_death_remove'):
            aura.source_death_remove = True
            _log.info("[AURA_APPLY] %s: source_death_remove flag set on %s (caster=%s)",
                      caster.name, mapped_effect_type, caster.name)

        # skip_restore标记：当次行动新施加的buff在行动结束时正常递减duration（如「再起律動」）
        if effect_flags_aura.get('skip_restore'):
            aura.skip_restore = True
            _log.info("[AURA_APPLY] %s: skip_restore flag set on %s", caster.name, mapped_effect_type)

        # hp_threshold_tag: 条件性减伤，仅当HP≥阈值时减伤生效
        hp_threshold_tag = effect_flags_aura.get('hp_threshold_tag')
        if hp_threshold_tag:
            # 通过resolver解析tag值
            _skill_level = caster.skill_levels.get(self._current_skill_id, 1)
            meta = self.data_loader.get_skill_by_id(self._current_skill_id)
            if meta:
                tag_values = self._resolver._resolve_template_tags(meta, _skill_level)
                threshold_value = tag_values.get(hp_threshold_tag)
            else:
                threshold_value = None
            if threshold_value is not None:
                aura.hp_threshold = threshold_value
                _log.info("[AURA_APPLY] %s: hp_threshold=%.1f%% on %s (only effective when HP >= threshold)",
                          caster.name, threshold_value, mapped_effect_type)

        # mark_condition: 条件性减伤，仅当攻击者持有指定mark时此buff/debuff才生效
        mark_condition_name = effect_flags_aura.get('mark_condition', '')
        if mark_condition_name:
            aura.mark_condition = mark_condition_name
            _log.info("[AURA_APPLY] %s: mark_condition='%s' on %s (only effective when attacker has the mark)",
                      caster.name, mark_condition_name, mapped_effect_type)

        # hp_ratio_dynamic: 动态减伤（如130155），减伤值随持有者实时HP比例变化
        if effect_flags_aura.get('hp_ratio_dynamic'):
            aura.hp_ratio_dynamic = True
            _log.info("[AURA_APPLY] %s: hp_ratio_dynamic on %s (dynamic reduction based on holder HP ratio)",
                      caster.name, mapped_effect_type)

        # hp_ratio_dynamic_direct: 增益值基于施法时HP比例（如130156 油断は禁物ですよ）
        # HP100%→最大值, HP0%→0%, 公式: effective = val * (current_hp / max_hp)
        # 在buff施加时一次性计算并冻结value，后续不再随HP变化重新计算
        if effect_flags_aura.get('hp_ratio_dynamic_direct'):
            hp_ratio = target.current_hp / target.max_hp if target.max_hp > 0 else 0
            original_value = aura.value
            aura.value = aura.value * hp_ratio
            _log.info("[AURA_APPLY] %s: hp_ratio_dynamic_direct on %s (frozen at application: value %.4f -> %.4f, hp_ratio=%.4f)",
                      caster.name, mapped_effect_type, original_value, aura.value, hp_ratio)

        # 「シールドで受けるダメージ±X%」只作用于护盾吸收部分（120193/120194）。
        if effect_flags_aura.get('shield_damage_only'):
            aura.shield_damage_only = True
            _log.info("[AURA_APPLY] %s: shield_damage_only on %s", caster.name, mapped_effect_type)

        # hp_ratio_dynamic_inverse: 动态增益（如130059），增益值随持有者实时HP比例反比变化
        # HP=100%→0%, HP=0%→max, 线性插值
        if effect_flags_aura.get('hp_ratio_dynamic_inverse'):
            aura.hp_ratio_dynamic_inverse = True
            _log.info("[AURA_APPLY] %s: hp_ratio_dynamic_inverse on %s (dynamic boost inverse based on holder HP ratio)",
                      caster.name, mapped_effect_type)

        # caster_hp_ratio_inverse: 増益值基于施法者付与时HP比例反比缩放，付与时一次性冻结
        # （S7 サーヴェント 210133 カタラクトブレイク / シェラッグ 220459 コキュートバリア）
        # effective = value × min(1, (1 - caster_hp_ratio) / (1 - floor))，floor默认0.3（HP30%及以下→最大值）
        # 描述「付与時の自身のHPが少ないほど高い効果を発揮し、HP30%地点で最高値となる」
        if effect_flags_aura.get('caster_hp_ratio_inverse'):
            _chr_floor = float(effect_flags_aura.get('caster_hp_ratio_floor', 0.3) or 0.3)
            _chr_ratio = (caster.current_hp / caster.max_hp) if caster.max_hp > 0 else 0.0
            if _chr_ratio > _chr_floor and (1.0 - _chr_floor) > 0:
                _chr_scale = min(1.0, (1.0 - _chr_ratio) / (1.0 - _chr_floor))
            else:
                _chr_scale = 1.0
            _orig_value = aura.value
            aura.value = aura.value * _chr_scale
            _log.info("[AURA_APPLY] %s: caster_hp_ratio_inverse on %s (frozen at application: value %.4f -> %.4f, caster_hp_ratio=%.4f, floor=%.2f)",
                      caster.name, mapped_effect_type, _orig_value, aura.value, _chr_ratio, _chr_floor)

        # target_hp_ratio_higher_than_self: 条件性增伤（如130155 Lv11+），
        # 仅对HP比例高于自身的敌人生效
        if effect_flags_aura.get('target_hp_ratio_higher_than_self'):
            aura.target_hp_ratio_higher_than_self = True
            _log.info("[AURA_APPLY] %s: target_hp_ratio_higher_than_self on %s (only vs enemies with higher HP ratio)",
                      caster.name, mapped_effect_type)

        # attacker_hp_ratio_gt_self: 条件性减伤（如130103），
        # 仅当攻击者HP比例高于自身时减伤才生效
        if effect_flags_aura.get('attacker_hp_ratio_gt_self'):
            aura.attacker_hp_ratio_gt_self = True
            _log.info("[AURA_APPLY] %s: attacker_hp_ratio_gt_self on %s (only when attacker HP ratio > self)",
                      caster.name, mapped_effect_type)

        # linked_mark: 当对应的mark消失时，此debuff也消失
        linked_mark = effect_flags_aura.get('linked_mark') if effect_flags_aura else None
        if linked_mark:
            aura.linked_buff_id = linked_mark
            _log.info("[AURA_APPLY] %s: linked_mark set to '%s' on %s", caster.name, linked_mark, mapped_effect_type)

        # linked_buff_id: 当指定effect_type的buff消失时，此buff也连动消失
        # （如PS2 130130: stealth消失時、HOT/dmg_taken_down连动消失）
        linked_buff = effect_flags_aura.get('linked_buff_id') if effect_flags_aura else None
        if linked_buff:
            aura.linked_buff_id = linked_buff
            _log.info("[AURA_APPLY] %s: linked_buff_id set to '%s' on %s", caster.name, linked_buff, mapped_effect_type)

        # 保存原始duration_type（如"attacker_action"），用于攻击者行动结束时精确清理
        if original_dur_type:
            aura.original_duration_type = original_dur_type
            # attacker_action: PS触发上下文中记录触发攻击者unit_id用于cleanup
            # （如141301 風紀委員会の管轄だよ～ atk_down on trigger_attacker, この行動内；
            #   130168 スペシャル・アピール dmg_taken_down on self, 創作中の防御側buff, この行動内）
            # 参考 _apply_block_buff_by_type 的记录模式：不限于 target_identifier=='trigger_attacker'，
            # 防御方PS持有者施加给自己的attacker_action buff同样需要按攻击者行动结束清理
            if original_dur_type == 'attacker_action':
                _ta = getattr(self, '_trigger_attacker', None)
                if _ta:
                    aura.triggered_by_attacker = _ta.unit_id
                    _log.info("[AURA_APPLY] %s -> %s: attacker_action triggered_by_attacker=%s for cleanup",
                              caster.name, target.name, _ta.unit_id)

        # BlockSpecificAura: 存储被免疫的状态类型列表
        if mapped_effect_type == SkillEffectType.BLOCK_SPECIFIC_AURA.value:
            block_status = effect_flags_aura.get('block_status', []) if effect_flags_aura else []
            aura.block_status_list = list(block_status)
            # block_status_count: 阻止N个状态异常后消耗（如130095「1つ無効」语义）
            block_status_count = effect_flags_aura.get('block_status_count', 0) if effect_flags_aura else 0
            if block_status_count > 0:
                aura.block_status_count = int(block_status_count)
            _log.info("[AURA_APPLY] %s -> %s: BlockSpecificAura block_status=%s block_status_count=%s",
                      caster.name, target.name, aura.block_status_list, getattr(aura, 'block_status_count', 0))

        # HOT: 存储治疗基数来源（heal_base）
        if mapped_effect_type == SkillEffectType.HEAL_OVER_TIME.value:
            hot_heal_base = effect_flags_aura.get('heal_base', 'atk') if effect_flags_aura else 'atk'
            aura.heal_base = hot_heal_base
            # 快照模式: 记录「効果付与時」的基数，后续每tick按此固定值计算（实时HP变化不影响）
            # 如120176「効果付与時の不足HPの{cure}%を継続回復」→ 付与瞬间的不足HP
            if effect_flags_aura and effect_flags_aura.get('heal_base_snapshot'):
                if hot_heal_base == 'lost_hp':
                    aura.hot_base_snapshot = max(0, target.max_hp - target.current_hp)
                elif hot_heal_base == 'max_hp':
                    aura.hot_base_snapshot = target.max_hp
                else:
                    aura.hot_base_snapshot = int(getattr(target, 'attack', 0))
                    _log.info("[AURA_APPLY] %s -> %s: HOT heal_base_snapshot unsupported for base=%s (fallback atk)",
                              caster.name, target.name, hot_heal_base)
                _log.info("[AURA_APPLY] %s -> %s: HOT heal_base=%s SNAPSHOT=%d (付与時固定)",
                          caster.name, target.name, aura.heal_base, aura.hot_base_snapshot)
            else:
                _log.info("[AURA_APPLY] %s -> %s: HOT heal_base=%s",
                          caster.name, target.name, aura.heal_base)

        return aura, final_value, resolved_value_tag

    def _apply_damage_link(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """ダメージリンクを付与する（独立存储，不属于buff/debuff）。

        重构后的damage_link机制：
        - link关系存储在双方单位的damage_links字段（DamageLinkEntry列表）
        - 不受remove_buff/remove_debuff影响，只能通过remove_damage_links effect或单位死亡清除
        - 任一方单位死亡时，双方同步清除对应link关系

        link_mode（通过effect.flags.link_mode指定）：
        - "bidirectional": 双向link，配对targets中相邻两个单位（如130108 enemy_nearest_and_farthest）
        - "to_caster"（默认）: 单向link，每个target受伤害时转送给caster（如120123 self_and_friends, 130157 friends）
        - "to_primary_target": 单向link，caster受伤害时转送给primary_target（如110071 self_and_primary_target）

        DamageLinkEntry.direction：
        - "outgoing": 持有者受伤害时，转送给partner_unit_id
        - "incoming": 仅作为配对记录，不主动触发转送
        - "bidirectional": 双向（持有者受伤害时转送给partner）
        """
        import uuid
        if not self.target_service:
            _log.info("[DAMAGE_LINK] %s: target_service unavailable", caster.name)
            return None

        effect_flags = getattr(effect, 'flags', {}) or {}
        link_mode = effect_flags.get('link_mode', 'to_caster')
        unremovable = effect_flags.get('unremovable', False)
        is_sharing = effect_flags.get('is_sharing', False)
        # 联动消失（153301 AS2 120189）：「解除不可だが、シールドと同時に消滅する」
        # 持有者身上同名/同 effect_type 的 buff 消失时，此 link 一并清除（见 aura_service.check_expiration）。
        _dl_linked_buff_id = effect_flags.get('linked_buff_id', '') or ''
        duration = getattr(effect, 'duration', -1)
        if duration is None:
            duration = -1
        duration_type = getattr(effect, 'duration_type', None) or ""

        # 解析value（支持value_tag）
        value = effect.value
        if value is None and getattr(effect, 'value_tag', None):
            resolved = self._resolve_tag_value_for_caster(caster, effect, effect.value_tag)
            if resolved is not None:
                value = float(resolved)
        if value is None:
            _log.info("[DAMAGE_LINK] %s: no value resolved, skip", caster.name)
            return None

        # 解析targets
        target_type = effect.target_type
        if target_type == "self_and_primary_target":
            # 110071: caster + primary_target (from previous damage block)
            primary = getattr(self, '_original_primary_target', None)
            if primary is None or not primary.is_alive:
                _log.info("[DAMAGE_LINK] %s: no _original_primary_target, skip", caster.name)
                return None
            targets = [caster, primary]
            link_mode = "to_primary_target"  # override
        else:
            # 标准target resolution（复用_apply_aura的目标选择逻辑）
            targets = self._resolve_damage_link_targets(caster, effect, battlefield)

        # Filter alive targets
        targets = [t for t in targets if t.is_alive]
        if not targets:
            _log.info("[DAMAGE_LINK] %s: no alive targets, skip", caster.name)
            return None

        applied = []

        if link_mode == "bidirectional":
            # 130108: 配对targets，双向link
            # targets = [enemy1, enemy2], 每个得到bidirectional entry指向partner
            if len(targets) < 2:
                _log.info("[DAMAGE_LINK] %s: bidirectional needs >=2 targets, skip", caster.name)
                return None
            # 共享link_id
            link_id = str(uuid.uuid4())
            for i, target in enumerate(targets):
                partner = targets[(i + 1) % len(targets)]
                if partner.unit_id == target.unit_id:
                    continue
                entry = DamageLinkEntry(
                    link_id=link_id,
                    partner_unit_id=partner.unit_id,
                    value=float(value),
                    source_skill_id=self._current_skill_id,
                    source_unit_id=caster.unit_id,
                    direction="bidirectional",
                    is_unremovable=unremovable,
                    duration=duration,
                    duration_type=duration_type,
                    just_applied=True,
                    linked_buff_id=_dl_linked_buff_id,
                )
                target.damage_links.append(entry)
                applied.append({
                    "target_id": target.unit_id,
                    "target_name": target.name,
                    "partner_id": partner.unit_id,
                    "partner_name": partner.name,
                    "direction": "bidirectional",
                    "value": float(value),
                })
                _log.info("[DAMAGE_LINK] %s -> %s: bidirectional link applied (value=%.0f%%, duration=%d, type=%s, unremovable=%s)",
                          target.name, partner.name, value, duration, duration_type or "permanent", unremovable)

        elif link_mode == "to_anchor":
            # 230569 つながる守り: targets[0] = 集約先（最もHPの多い味方）、
            # 以降の targets が受けたダメージの value% を anchor に転送する。
            if len(targets) < 2:
                _log.info("[DAMAGE_LINK] %s: to_anchor needs >=2 targets, skip", caster.name)
                return None
            anchor = targets[0]
            for src in targets[1:]:
                if src.unit_id == anchor.unit_id:
                    continue
                link_id = str(uuid.uuid4())
                entry_out = DamageLinkEntry(
                    link_id=link_id,
                    partner_unit_id=anchor.unit_id,
                    value=float(value),
                    source_skill_id=self._current_skill_id,
                    source_unit_id=caster.unit_id,
                    direction="outgoing",
                    is_unremovable=unremovable,
                    is_sharing=is_sharing,
                    duration=duration,
                    duration_type=duration_type,
                    just_applied=True,
                    linked_buff_id=_dl_linked_buff_id,
                )
                src.damage_links.append(entry_out)
                entry_in = DamageLinkEntry(
                    link_id=link_id,
                    partner_unit_id=src.unit_id,
                    value=float(value),
                    source_skill_id=self._current_skill_id,
                    source_unit_id=caster.unit_id,
                    direction="incoming",
                    is_unremovable=unremovable,
                    is_sharing=is_sharing,
                    duration=duration,
                    duration_type=duration_type,
                    just_applied=True,
                    linked_buff_id=_dl_linked_buff_id,
                )
                anchor.damage_links.append(entry_in)
                applied.append({
                    "target_id": src.unit_id,
                    "target_name": src.name,
                    "partner_id": anchor.unit_id,
                    "partner_name": anchor.name,
                    "direction": "outgoing",
                    "value": float(value),
                })
                _log.info("[DAMAGE_LINK] %s -> %s: to_anchor link applied (value=%.0f%%, duration=%d, type=%s, unremovable=%s)",
                          src.name, anchor.name, value, duration, duration_type or "permanent", unremovable)

        elif link_mode == "to_primary_target":
            # 110071: caster (outgoing) -> primary_target (incoming)
            # targets = [caster, primary_target]
            if len(targets) < 2:
                _log.info("[DAMAGE_LINK] %s: to_primary_target needs 2 units, skip", caster.name)
                return None
            caster_unit, primary_unit = targets[0], targets[1]
            link_id = str(uuid.uuid4())
            # Caster gets outgoing entry (caster takes damage -> primary receives)
            entry_out = DamageLinkEntry(
                link_id=link_id,
                partner_unit_id=primary_unit.unit_id,
                value=float(value),
                source_skill_id=self._current_skill_id,
                source_unit_id=caster.unit_id,
                direction="outgoing",
                is_unremovable=unremovable,
                is_sharing=is_sharing,
                duration=duration,
                duration_type=duration_type,
                just_applied=True,
                linked_buff_id=_dl_linked_buff_id,
            )
            caster_unit.damage_links.append(entry_out)
            # Primary target gets incoming entry (pairing record for death cleanup)
            entry_in = DamageLinkEntry(
                link_id=link_id,
                partner_unit_id=caster_unit.unit_id,
                value=float(value),
                source_skill_id=self._current_skill_id,
                source_unit_id=caster.unit_id,
                direction="incoming",
                is_unremovable=unremovable,
                duration=duration,
                duration_type=duration_type,
                just_applied=True,
                linked_buff_id=_dl_linked_buff_id,
            )
            primary_unit.damage_links.append(entry_in)
            applied.append({
                "target_id": caster_unit.unit_id,
                "target_name": caster_unit.name,
                "partner_id": primary_unit.unit_id,
                "partner_name": primary_unit.name,
                "direction": "outgoing",
                "value": float(value),
            })
            _log.info("[DAMAGE_LINK] %s -> %s: to_primary_target link applied (value=%.0f%%, duration=%d, type=%s)",
                      caster_unit.name, primary_unit.name, value, duration, duration_type or "permanent")

        else:  # link_mode == "to_caster" (default)
            # 120123/130157: each target (outgoing) -> caster (incoming)
            # target_type="self_and_friends": targets含caster，但caster自身跳过outgoing
            # target_type="friends": targets不含caster
            for target in targets:
                if target.unit_id == caster.unit_id:
                    # Caster自身不创建outgoing（self→self无意义）
                    continue
                link_id = str(uuid.uuid4())
                # Target gets outgoing entry (target takes damage -> caster receives)
                entry_out = DamageLinkEntry(
                    link_id=link_id,
                    partner_unit_id=caster.unit_id,
                    value=float(value),
                    source_skill_id=self._current_skill_id,
                    source_unit_id=caster.unit_id,
                    direction="outgoing",
                    is_unremovable=unremovable,
                    is_sharing=is_sharing,
                    duration=duration,
                    duration_type=duration_type,
                    just_applied=True,
                    linked_buff_id=_dl_linked_buff_id,
                )
                target.damage_links.append(entry_out)
                # Caster gets incoming entry (pairing record for death cleanup)
                entry_in = DamageLinkEntry(
                    link_id=link_id,
                    partner_unit_id=target.unit_id,
                    value=float(value),
                    source_skill_id=self._current_skill_id,
                    source_unit_id=caster.unit_id,
                    direction="incoming",
                    is_unremovable=unremovable,
                    duration=duration,
                    duration_type=duration_type,
                    just_applied=True,
                    linked_buff_id=_dl_linked_buff_id,
                )
                caster.damage_links.append(entry_in)
                applied.append({
                    "target_id": target.unit_id,
                    "target_name": target.name,
                    "partner_id": caster.unit_id,
                    "partner_name": caster.name,
                    "direction": "outgoing",
                    "value": float(value),
                })
                _log.info("[DAMAGE_LINK] %s -> %s: to_caster link applied (value=%.0f%%, duration=%d, type=%s, unremovable=%s)",
                          target.name, caster.name, value, duration, duration_type or "permanent", unremovable)

        return {
            "effect_type": "damage_link",
            "link_mode": link_mode,
            "duration": duration,
            "duration_type": duration_type,
            "unremovable": unremovable,
            "applied": applied,
        }

    def _resolve_damage_link_targets(self, caster: UnitState, effect, battlefield: BattlefieldState) -> List[UnitState]:
        """解析damage_link效果的目标列表（复用_apply_aura的目标选择逻辑）"""
        target_type = effect.target_type
        _dl_flags = getattr(effect, 'flags', {}) or {}

        if target_type == "link_anchor_highest_hp":
            # 230569 つながる守り: 「最もHPの多い味方」を集約先に、自身と
            # 「最もHPの少ない味方」が受けたダメージを転送するリンクを張る。
            _la_team = (battlefield.friend_team if caster.side == Side.ALLY
                        else battlefield.enemy_team)
            _la_alive = [u for u in _la_team if u.is_alive]
            if not _la_alive:
                return []
            _la_anchor = sorted(
                _la_alive,
                key=lambda u: (-u.current_hp, self.target_service._get_sort_key(caster, u)),
            )[0]
            _la_lowest = sorted(
                _la_alive,
                key=lambda u: (u.current_hp, self.target_service._get_sort_key(caster, u)),
            )[0]
            _la_result = []
            _la_seen = set()
            for _la_u in (_la_anchor, caster, _la_lowest):
                if (_la_u is not None and _la_u.is_alive
                        and _la_u.unit_id not in _la_seen):
                    _la_seen.add(_la_u.unit_id)
                    _la_result.append(_la_u)
            _log.info("[DAMAGE_LINK] %s: link_anchor_highest_hp anchor=%s self=%s lowest=%s",
                      caster.name, _la_anchor.name, caster.name, _la_lowest.name)
            return _la_result

        # 153301 AS2 120189: 「シャイ属性を優先して最もHP割合が低い他の味方単体」と自身の間にリンク
        # to_caster 模式下 targets 中不含施法者（施法者本身跳过 outgoing），
        # 因此这里只返回「被保护味方」1 体即可。
        if _dl_flags.get('ally_lowest_hp_ratio_element_first'):
            return self._select_ally_lowest_hp_ratio_element_first(
                caster, battlefield, _dl_flags)

        # 使用缓存的damage targets（与_apply_aura一致）
        cached_targets = getattr(self, '_block_damage_targets', None)
        if cached_targets is not None and isinstance(cached_targets, dict) and target_type in cached_targets:
            return list(cached_targets[target_type])

        # 特殊索敌类型需用ALL_PAWNS获取全部候选再后过滤
        from ...entities_v2.enums import DisplayTargetRange
        _resolved_range = self._resolve_target_range(target_type)
        _AURA_SPECIAL_POSTFILTER_TYPES = {
            "enemy_single_highest_atk", "enemy_single_highest_spd",
            "enemy_single_lowest_spd", "enemy_single_furthest",
            "enemy_single_highest_ep",
            "enemy_single_highest_hp_ratio",
            "enemy_single_highest_hp_ratio_en_priority",
            "enemy_single_highest_current_hp",
            "enemy_single_highest_max_hp",
            "enemy_single_highest_hp_ratio_back_priority",
            "enemy_single_lowest_hp_ratio",
            "enemy_single_lowest_max_hp",
            "enemy_single_lowest_def",
            "enemy_single_highest_mark_count",
            "enemy_single_lowest_mark_count",
            "enemy_row_of_lowest_mark_count",
        }
        if target_type in _AURA_SPECIAL_POSTFILTER_TYPES:
            _resolved_range = DisplayTargetRange.ALL_PAWNS.value

        # enemy_nearest_and_farthest需要ALL_PAWNS
        if target_type == "enemy_nearest_and_farthest":
            _resolved_range = DisplayTargetRange.ALL_PAWNS.value

        skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(target_type),
            'display_target_range': _resolved_range,
            'display_target_priority': self._current_skill_priority,
            'target_type_name': target_type,
        })()
        return self.target_service.select_targets(skill_obj, caster, battlefield)

    def _apply_remove_damage_links(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """解除目标身上的ダメージリンク（独立于remove_buff/remove_debuff）。

        用于120158 AS1「たまには子供っぽく」: 解除自身全てのダメージリンクバフ。

        effect.target_type: 解除目标（通常为self）
        effect.value: 解除数量（0或null=全部）
        """
        if not self.target_service:
            _log.info("[REMOVE_DAMAGE_LINKS] %s: target_service unavailable", caster.name)
            return None

        # 解析目标
        target_type = effect.target_type or "self"
        if target_type == "self":
            targets = [caster]
        else:
            skill_obj = type('obj', (object,), {
                'display_target_type': self._resolve_target_type(target_type),
                'display_target_range': self._resolve_target_range(target_type),
                'display_target_priority': self._current_skill_priority,
                'target_type_name': target_type,
            })()
            targets = self.target_service.select_targets(skill_obj, caster, battlefield)

        removed_count = 0
        removed_details = []
        for target in targets:
            if not target.is_alive:
                continue
            # 解除数量：0或null=全部，>0=指定数量
            remove_num = effect.value if effect.value else 0
            if remove_num and remove_num > 0:
                # 仅移除指定数量（按付与顺序倒序移除）
                to_remove = target.damage_links[-remove_num:]
                target.damage_links = target.damage_links[:-remove_num] if remove_num < len(target.damage_links) else []
            else:
                # 移除全部（unremovable也可移除，因为这是技能效果）
                to_remove = list(target.damage_links)
                target.damage_links = []
            for entry in to_remove:
                removed_count += 1
                removed_details.append({
                    "target_id": target.unit_id,
                    "target_name": target.name,
                    "link_id": entry.link_id,
                    "partner_id": entry.partner_unit_id,
                    "direction": entry.direction,
                })
            _log.info("[REMOVE_DAMAGE_LINKS] %s: removed %d damage_link entries",
                      target.name, len(to_remove))

        return {
            "effect_type": "remove_damage_links",
            "removed_count": removed_count,
            "removed": removed_details,
        }

    def _pick_random_target_with_override(self, caster: UnitState,
                                          candidates: List[UnitState],
                                          decision_type: str = "enemy_random") -> List[UnitState]:
        """ランダム単体目標選択（逐步暴击分支决策対応）。

        _random_draw_override_func 設定時（逐步暴擊モード）はユーザー選択を優先し、
        未設定時は random.choice で一様抽選する。戻り値は1要素のリスト。
        """
        if not candidates:
            return []
        if self._random_draw_override_func is not None:
            candidates_ctx = []
            for idx, u in enumerate(candidates):
                candidates_ctx.append({
                    'index': idx,
                    'target_name': u.name,
                    'target_id': u.unit_id,
                    'description': f"敵 {u.name}",
                })
            ctx = {
                'caster_name': caster.name,
                'caster_id': caster.unit_id,
                'skill_name': self._get_skill_name(getattr(self, '_current_skill_id', 0)),
                'skill_id': getattr(self, '_current_skill_id', 0),
                'candidates': candidates_ctx,
                'decision_type': decision_type,
            }
            try:
                selected_idx = self._random_draw_override_func(ctx)
                if isinstance(selected_idx, int) and 0 <= selected_idx < len(candidates):
                    _log.info("[ENEMY_RANDOM] %s: override[%s] -> %s",
                              caster.name, decision_type, candidates[selected_idx].name)
                    return [candidates[selected_idx]]
                _log.warning("[ENEMY_RANDOM] %s: invalid index %s, fallback to random",
                             caster.name, selected_idx)
            except Exception as e:
                _log.warning("[ENEMY_RANDOM] %s: override error %s, fallback to random",
                             caster.name, e)
        _pick = random.choice(candidates)
        _log.info("[ENEMY_RANDOM] %s: random -> %s (candidates=%d)",
                  caster.name, _pick.name, len(candidates))
        return [_pick]

    def _apply_add_status(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        if not self.aura_service or not self.target_service:
            _log.info("[ADD_STATUS] %s: aura_service or target_service unavailable", caster.name)
            return None

        add_status_flags = getattr(effect, 'flags', {}) or {}
        # 优先使用 flags.status_type（明确的状态类型），其次使用 value_tag
        # value_tag 可能是通用tag名（如"value"），不适合作为状态类型
        status_type = add_status_flags.get('status_type', None)
        if not status_type:
            status_type = getattr(effect, 'value_tag', None)
        if not status_type:
            _log.info("[ADD_STATUS] %s: no flags.status_type or value_tag in effect", caster.name)
            return None

        normalized = _MASTERDATA_STATUS_MAP.get(status_type, status_type)
        is_debuff = normalized in self._get_debuff_types()

        # 特殊索敌类型（furthest/highest_atk等）必须用ALL_PAWNS获取全部候选再后过滤，
        # 否则ONE_PAWN会先选出最近敌方，后过滤只有1个目标可选（如130064燃烧应打最远却打最近）
        _SPECIAL_POSTFILTER_TYPES = {
            "enemy_single_highest_atk", "enemy_single_highest_spd",
            "enemy_single_lowest_spd", "enemy_single_furthest",
            "enemy_single_highest_ep",
            "enemy_single_highest_hp_ratio",
            "enemy_single_highest_hp_ratio_en_priority",
            "enemy_single_highest_current_hp",
            "enemy_single_highest_max_hp",
            "enemy_single_highest_hp_ratio_back_priority",
            "enemy_single_lowest_hp_ratio",
            "enemy_single_lowest_max_hp",
            "enemy_single_lowest_def",
            "enemy_single_highest_mark_count",
            "enemy_single_lowest_mark_count",
            "enemy_column_furthest", "enemy_column_mark_priority", "enemy_column_highest_atk",
            "enemy_column_highest_hp_ratio",
            "enemy_column_highest_damage_dealt",
            "enemy_column_lowest_mark_count",
            "enemy_row_of_lowest_mark_count",
        }
        _st_range = self._resolve_target_range("enemies") if effect.target_type in _SPECIAL_POSTFILTER_TYPES \
                    else self._resolve_target_range(effect.target_type)

        st_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': _st_range,
            'display_target_priority': None,
            'target_type_name': effect.target_type,
            # mark_priority: 行/列锚定按mark数（103303 よわよわすぎ～♪ 失勢横列暗闇）
            'mark_priority': (effect.flags or {}).get('mark_priority') if getattr(effect, 'flags', None) else None,
        })()

        # Use cached damage targets if available (ensures add_status effects target the same unit as damage)
        # 跨block引用：当当前block的_block_damage_targets为空时，回退到_prev_block_damage_targets
        # （如AS1 Block2的add_status应引用Block1 damage选中的多目标）
        cached_targets = getattr(self, '_block_damage_targets', None)
        prev_cached_targets = getattr(self, '_prev_block_damage_targets', {})
        if effect.target_type == "crit_target":
            # crit_target: on_crit block中使用，指向当前暴击目标（如120077 Block2 knockout）
            crit_target = getattr(self, '_on_crit_target', None)
            if crit_target and crit_target.is_alive:
                targets = [crit_target]
                _log.info("[ADD_STATUS] %s: crit_target -> %s",
                          caster.name, crit_target.name)
            else:
                _log.info("[ADD_STATUS] %s: crit_target unavailable, no targets", caster.name)
                return None
        elif cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
            targets = [t for t in cached_targets[effect.target_type] if t.is_alive]
            _log.info("[ADD_STATUS] %s: using cached damage targets for %s -> %s",
                      caster.name, effect.target_type, [t.name for t in targets])
        elif prev_cached_targets and effect.target_type in prev_cached_targets:
            targets = [t for t in prev_cached_targets[effect.target_type] if t.is_alive]
            _log.info("[ADD_STATUS] %s: using prev_block cached damage targets for %s -> %s",
                      caster.name, effect.target_type, [t.name for t in targets])
        elif effect.target_type == "enemy_random":
            # ランダムな敵単体（シャドウグー230491等）: 全生存敵から一様ランダムに1体選択
            # 従来は_resolve_target_range未登録でONE_PAWN（最近敵）フォールバックになっていた。
            # 逐步暴撃モードでは_random_draw_override_func経由でユーザー選択可能（decision_type=enemy_random）。
            _er_tso = type('obj', (object,), {
                'display_target_type': self._resolve_target_type("enemies"),
                'display_target_range': self._resolve_target_range("enemies"),  # ALL_PAWNS
                'display_target_priority': None,
                'target_type_name': 'enemy_random',
            })()
            _er_candidates = self.target_service.select_targets(_er_tso, caster, battlefield)
            targets = self._pick_random_target_with_override(caster, _er_candidates)
        else:
            targets = self.target_service.select_targets(st_skill_obj, caster, battlefield)
            # 对特殊索敌类型应用后过滤，与damage执行保持一致
            if effect.target_type in _SPECIAL_POSTFILTER_TYPES and targets:
                targets = self._postfilter_damage_targets(
                    effect.target_type, targets, caster,
                    getattr(effect, 'flags', {}) or {}
                )
                _log.info("[ADD_STATUS] %s: special postfilter %s -> %s",
                          caster.name, effect.target_type, [t.name for t in targets])

        # cover替换：如果cover生效，debuff目标也应替换为cover者
        if is_debuff:
            targets = self._apply_cover_debuff_replacement(caster, targets, battlefield)

        # hp_threshold_cross: 如果目标已被击杀，target_service 会过滤掉死亡单位
        # 需要从 _last_damage_hp_before 中找到被伤害的目标来施加状态
        effect_condition = getattr(effect, 'condition', None)
        is_hp_threshold_cross = (effect_condition and isinstance(effect_condition, dict)
                                 and effect_condition.get('type') == 'hp_threshold_cross')
        if is_hp_threshold_cross and not targets and self._last_damage_hp_before:
            _log.info("[ADD_STATUS] %s: hp_threshold_cross targets empty, fallback to _last_damage_hp_before",
                      caster.name)
            for uid in self._last_damage_hp_before:
                unit = next((u for u in battlefield.get_all_units() if u.unit_id == uid), None)
                if unit:
                    targets.append(unit)
                    _log.info("[ADD_STATUS] %s: fallback target %s (is_alive=%s hp=%d/%d)",
                              caster.name, unit.name, unit.is_alive, unit.current_hp, unit.max_hp)

        element_filter = getattr(self, '_target_element_filter', None)
        if element_filter is not None:
            targets = [t for t in targets if getattr(t, 'element', 0) == element_filter]
            _log.info("[ADD_STATUS] %s: element filter=%d, filtered targets=%d",
                      caster.name, element_filter, len(targets))

        if effect.target_type and "highest_atk" in effect.target_type:
            if targets:
                targets = [max(targets, key=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack)]
                best = targets[0]
                best_atk = self.damage_service._calculate_final_stat(best, "attack") if self.damage_service else best.attack
                _log.info("[ADD_STATUS] %s: highest_atk filter -> %s (atk=%d)",
                          caster.name, best.name, best_atk)

        if effect.target_type and "highest_spd" in effect.target_type:
            if targets:
                targets = [max(targets, key=lambda u: self.damage_service._calculate_final_stat(u, "speed") if self.damage_service else u.speed)]
                best = targets[0]
                best_spd = self.damage_service._calculate_final_stat(best, "speed") if self.damage_service else best.speed
                _log.info("[ADD_STATUS] %s: highest_spd filter -> %s (spd=%d)",
                          caster.name, best.name, best_spd)

        if effect.target_type and "furthest" in effect.target_type:
            if targets:
                targets = [min(targets, key=lambda u: self._get_farthest_key(caster.position, u))]
                best = targets[0]
                _log.info("[ADD_STATUS] %s: furthest filter -> %s",
                          caster.name, best.name)

        # lowest_hp_priority for add_status: select ally with lowest HP ratio
        # 例: EX 110045 メイドの本能 - 毒付与も perfect_evasion/atk_up と同じく最低HP味方を対象にする
        if add_status_flags.get('lowest_hp_priority'):
            from src.entities_v2.enums import Side as _SideAS
            ally_team = battlefield.friend_team if caster.side == _SideAS.ALLY else battlefield.enemy_team
            all_allies = [u for u in ally_team if u.is_alive]
            if all_allies:
                all_allies.sort(key=lambda u: (int(u.current_hp / max(u.max_hp, 1) * 10000) / 10000,
                                               self.target_service._get_sort_key(caster, u)))
                targets = [all_allies[0]]
                _log.info("[ADD_STATUS] %s: lowest_hp_priority -> %s (hp_pct=%.1f%%)",
                          caster.name, targets[0].name,
                          targets[0].current_hp / max(targets[0].max_hp, 1) * 100)

        if effect.target_type == "ally_back" and caster.position.name.endswith("BACK"):
            if caster.is_alive and caster not in targets:
                targets.append(caster)
                _log.info("[ADD_STATUS] %s: ally_back including self (caster in back row)", caster.name)

        value = effect.value or 0
        if status_type == "burn":
            burn_damage_pct = add_status_flags.get('burn_damage_pct', 30)
            snapshot_atk = self.damage_service._calculate_final_stat(caster, "attack")
            value = snapshot_atk * burn_damage_pct / 100.0
            _log.info("[ADD_STATUS] %s: burn pct=%d atk(snapshot)=%d -> value=%.1f",
                      caster.name, burn_damage_pct, snapshot_atk, value)
        elif status_type == "poison":
            # poison百分比: 优先使用 effect.value (从 value_tag 解析, 如 30.0=30%)
            # 否则回退到 flags.poison_damage_pct (默认10)
            if value and value > 0:
                poison_damage_pct = value
            else:
                poison_damage_pct = add_status_flags.get('poison_damage_pct', 10)
            value = poison_damage_pct / 100.0
            _log.info("[ADD_STATUS] %s: poison pct=%s -> value=%.3f",
                      caster.name, poison_damage_pct, value)
        elif status_type == "confusion":
            # 混乱参数从flags读取，存入BuffState专用字段
            value = 0  # 混乱本身无value，参数在专用字段
            _log.info("[ADD_STATUS] %s: confusion params from flags: dmg_reduction=%s proxy_atk_pct=%s",
                      caster.name,
                      add_status_flags.get('confusion_dmg_reduction'),
                      add_status_flags.get('confusion_proxy_atk_pct'))
        effect_dur = getattr(effect, 'duration', None)
        if effect_dur is not None:
            duration = effect_dur
        else:
            duration = -1

        _log.info("[ADD_STATUS] %s: status=%s (normalized=%s) value=%s dur=%d targets=%d is_debuff=%s",
                  caster.name, status_type, normalized, value, duration, len(targets), is_debuff)

        dur_type = getattr(effect, 'duration_type', None) or "action"
        if dur_type == "action":
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
        else:
            timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value

        status_details = []
        blocked_details = []  # 被免疫/闪避的状態異常记录（供叙事层 _log_narrative_effects 使用）
        effect_condition = getattr(effect, 'condition', None)
        is_hp_threshold_cross = (effect_condition and isinstance(effect_condition, dict)
                                 and effect_condition.get('type') == 'hp_threshold_cross')
        for target in targets:
            if not target.is_alive and not is_hp_threshold_cross:
                # hp_threshold_cross: 即使目标被击杀，仍需施加眩晕等状态（kill phase切换后会被清除）
                continue
            # 黑暗判定：施法者持有darkness时，debuff/buff付与按value%掷骰可能MISS（与伤害同规则）
            if self._roll_darkness_miss(caster):
                continue
            # Skip debuff on targets that fully evaded the preceding damage
            if is_debuff and target.unit_id in getattr(self, '_skill_evaded_targets', set()):
                _log.info("[ADD_STATUS] %s -> %s: SKIPPED (target fully evaded damage)",
                          caster.name, target.name)
                continue
            if not self._check_target_condition(target, effect_condition):
                _log.info("[ADD_STATUS] %s -> %s: SKIPPED (condition %s not met)",
                          caster.name, target.name, effect_condition.get('type') if effect_condition else 'none')
                continue
            # === debuff_immune 前置检查 ===
            # 異常状態（眩暈/凍結/毒/燃焼/黑暗/混乱/幻惑 共7种）は debuff 的子集，
            # 持有 debuff_immune 时应一并免疫。
            # 兜底拦截已集中到 AuraService.add_aura（所有付与路径的唯一汇聚点），
            # 此处的前置检查保留用于：提前短路 + 产出 blocked 详情（供叙事输出「免疫减益」）。
            if is_debuff and self._has_debuff_immune(target):
                _log.info("[ADD_STATUS] %s -> %s: DEBUFF BLOCKED (debuff_immune active)",
                          caster.name, target.name)
                self._consume_debuff_immune(target)
                if not hasattr(self, '_debuff_immune_blocked_targets'):
                    self._debuff_immune_blocked_targets = set()
                self._debuff_immune_blocked_targets.add(target.unit_id)
                blocked_details.append({
                    "target": target.name,
                    "target_id": target.unit_id,
                    "effect": normalized,
                    "source": caster.name,
                    "source_id": caster.unit_id,
                    "reason": "debuff_immune",
                })
                continue
            if is_hp_threshold_cross:
                threshold = effect_condition.get('value', 70)
                hp_before = self._last_damage_hp_before.get(target.unit_id, target.current_hp)
                threshold_hp = int(target.max_hp * threshold / 100)
                if not (hp_before > threshold_hp and target.current_hp <= threshold_hp):
                    _log.info("[ADD_STATUS] %s -> %s: SKIPPED (hp_threshold_cross: hp_before=%d > %d=%d hp_after=%d <= %d)",
                              caster.name, target.name, hp_before, threshold_hp, threshold_hp, target.current_hp, threshold_hp)
                    continue
            # knockout_upgrade: if target already has 1-action knockout, remove it and apply 2-action instead
            final_duration = duration
            if add_status_flags.get('knockout_upgrade') and normalized == SkillEffectType.KNOCKOUT.value:
                existing_knockout = None
                for d in getattr(target, 'debuffs', []) or []:
                    d_effect = getattr(d, 'effect_type', None)
                    d_dur = getattr(d, 'duration', 0)
                    _log.info("[ADD_STATUS] %s -> %s: knockout_upgrade scan: effect=%s duration=%d",
                              caster.name, target.name, d_effect, d_dur)
                    if d_effect == SkillEffectType.KNOCKOUT.value and d_dur == 1:
                        existing_knockout = d
                        break
                if existing_knockout:
                    target.debuffs = [d for d in target.debuffs if d is not existing_knockout]
                    final_duration = 2
                    _log.info("[ADD_STATUS] %s -> %s: knockout_upgrade: removed existing duration=1, applying duration=2",
                              caster.name, target.name)
                else:
                    _log.info("[ADD_STATUS] %s -> %s: knockout_upgrade: no existing duration=1 knockout found among %d debuffs",
                              caster.name, target.name, len(getattr(target, 'debuffs', []) or []))

            aura = BuffState(
                buff_id=f"{caster.unit_id}_add_status_{normalized}_{target.unit_id}",
                name=normalized,
                effect_type=normalized,
                value=value,
                duration=final_duration,
                timing_type=timing,
                source_unit_id=caster.unit_id,
                source_skill_id=self._current_skill_id,
                caster_attack=self.damage_service._calculate_final_stat(caster, "attack"),
                is_debuff=is_debuff,
            )
            # propagate flags (same as _apply_aura): unremovable / linked_mark / stackable
            # 这些flag必须复制到BuffState上，否则_remove_marks_from_dead_caster等逻辑无法识别
            if add_status_flags.get('unremovable'):
                aura.unremovable = True
                _log.info("[ADD_STATUS] %s: unremovable flag set on %s", caster.name, normalized)
            linked_mark_name = add_status_flags.get('linked_mark')
            if linked_mark_name:
                aura.linked_buff_id = linked_mark_name
                _log.info("[ADD_STATUS] %s: linked_mark set to '%s' on %s", caster.name, linked_mark_name, normalized)
            # linked_buff_id: 与 linked_mark 同义但语义更明确（可指向任意 buff/debuff 的
            # effect_type 或 name，如 130200「偵察」随「Shield」消失）。
            # add_status 路径此前只认 linked_mark，导致「命名状态随盾消失」无法表达。
            _st_linked_buff = add_status_flags.get('linked_buff_id')
            if _st_linked_buff:
                aura.linked_buff_id = _st_linked_buff
                _log.info("[ADD_STATUS] %s: linked_buff_id set to '%s' on %s",
                          caster.name, _st_linked_buff, normalized)
            if add_status_flags.get('stackable'):
                import uuid
                aura.buff_id = f"{caster.unit_id}_{normalized}_{target.unit_id}_{uuid.uuid4().hex[:8]}"
                aura.is_stackable = True
                _log.info("[ADD_STATUS] %s: stackable buff -> unique id=%s", caster.name, aura.buff_id)
            # 混乱专用参数：从flags读取并写入BuffState
            if normalized == SkillEffectType.CONFUSION.value:
                _conf_red = add_status_flags.get('confusion_dmg_reduction')
                _conf_red_tag = add_status_flags.get('confusion_dmg_reduction_tag')
                if _conf_red is None and _conf_red_tag:
                    # confusion_dmg_reduction_tag: 按技能tag解析混乱伤害减少%（如120183 {konran}%）
                    _conf_resolved = self._resolve_tag_value_for_caster(caster, effect, _conf_red_tag)
                    if _conf_resolved is not None:
                        _conf_red = _conf_resolved
                        _log.info("[ADD_STATUS] %s: confusion_dmg_reduction_tag='%s' resolved to %.1f",
                                  caster.name, _conf_red_tag, float(_conf_resolved))
                aura.confusion_dmg_reduction = float(_conf_red or 0.0)
                aura.confusion_proxy_atk_pct = float(add_status_flags.get('confusion_proxy_atk_pct', 10.0))
            was_charging = target.is_charging and target.charge_skill_id
            charge_skill_id = target.charge_skill_id if was_charging else 0
            charge_skill_name = ""
            if was_charging:
                charge_meta = self.data_loader.get_skill_by_id(target.charge_skill_id)
                charge_skill_name = charge_meta.name if charge_meta else f"Skill_{target.charge_skill_id}"
            aura_added = self.aura_service.add_aura(target, aura)
            if not aura_added:
                _log.info("[ADD_STATUS] %s -> %s: SKIPPED (blocked by immunity/BlockSpecificAura)",
                          caster.name, target.name)
                continue
            status_detail = {
                "target": target.name,
                "target_id": target.unit_id,
                "effect": normalized,
                "value": value,
                "duration": final_duration,
                "dur_type": dur_type,
                "source": caster.name,
                "source_id": caster.unit_id,
            }
            # 眩晕打断蓄力：蓄力技能进入冷却
            if was_charging and normalized == SkillEffectType.KNOCKOUT.value:
                status_detail["charge_cancelled"] = True
                status_detail["charge_skill_name"] = charge_skill_name
                self.update_cooldown_after_skill_use(target, charge_skill_id)
            status_details.append(status_detail)

        # 记录status目标到block缓存，供后续block的status_target_hp_above条件引用（S7 230491 シャドウグー）
        if getattr(self, '_block_status_targets', None) is not None and status_details:
            self._block_status_targets.setdefault(getattr(effect, 'target_type', 'unknown'), []).extend(
                t for t in targets if t.is_alive)

        return {
            "effect_type": "add_status",
            "status": status_type,
            "is_debuff": is_debuff,
            "target_count": len(status_details),
            "statuses": status_details,
            "blocked": blocked_details,
        }

    def _apply_remove_debuff(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        if not self.target_service:
            _log.info("[REMOVE_DEBUFF] %s: target_service unavailable", caster.name)
            return None

        # count参数：限制每个目标解除的debuff数量（LIFO：从最近施加的开始解除）
        # count <= 0 或未指定表示解除全部
        # count_tag: 通过tag解析count值（如PS1 130125的cure tag，按技能等级插值）
        effect_flags_rd = getattr(effect, 'flags', {}) or {}
        max_count = effect_flags_rd.get('count', 0)
        count_tag = effect_flags_rd.get('count_tag')
        if count_tag:
            resolved_count = self._resolve_tag_value_for_caster(caster, effect, count_tag)
            if resolved_count is not None:
                max_count = int(resolved_count)
                _log.info("[REMOVE_DEBUFF] %s: count_tag='%s' resolved to %d",
                          caster.name, count_tag, max_count)
        elif max_count <= 0:
            # 未配置 flags.count/count_tag 时，回退到 effect.value：
            # value > 0 表示按数量解除（LIFO，如 おたすけもとむ 130164/230440 value=1 解除1个）；
            # value <= 0 或 None 表示解除全部（如 セントリストア 130061 value=-1=全部，多数技能 value=None=全部）
            _rd_eff_value = getattr(effect, 'value', 0) or 0
            if _rd_eff_value > 0:
                max_count = int(_rd_eff_value)
                _log.info("[REMOVE_DEBUFF] %s: effect.value=%d -> max_count=%d (LIFO)",
                          caster.name, _rd_eff_value, max_count)

        # lowest_hp_priority: 优先使用前序heal block记录的_last_primary_target，
        # 避免heal后HP变化导致remove_debuff选到不同友方
        if effect_flags_rd.get('lowest_hp_priority'):
            ref_target = getattr(self, '_last_primary_target', None)
            if ref_target and ref_target.is_alive:
                targets = [ref_target]
                _log.info("[REMOVE_DEBUFF] %s: lowest_hp_priority using _last_primary_target=%s",
                          caster.name, ref_target.name)
            else:
                target_skill_obj = type('obj', (object,), {
                    'display_target_type': self._resolve_target_type(effect.target_type),
                    'display_target_range': self._resolve_target_range(effect.target_type),
                    'display_target_priority': None,
                    'target_type_name': effect.target_type,
                })()
                targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
        elif effect.target_type == "debuff_applied_target":
            # debuff_applied_target: 使用触发上下文中的primary_target
            # （如130125 気合い入れていこー！：其他友方被上debuff时触发，remove_debuff作用于被上debuff的友方）
            primary_target = getattr(self, '_primary_target', None)
            # 检查当前PS是否设置了exclude_self
            current_skill_id = getattr(self, '_current_skill_id', 0)
            parsed_skill = self.data_loader.get_parsed_skill_data(current_skill_id) if current_skill_id else None
            gc = parsed_skill.get('global_condition', {}) if parsed_skill else {}
            exclude_self = bool(gc.get('exclude_self', 0)) if gc else False
            if exclude_self:
                # exclude_self: 从触发上下文中找非自身的友方目标
                # 多个友方同时被上debuff时，选取距离自身最近的被上debuff的友方
                ctx_targets = getattr(self, '_damaged_targets', None) or []
                non_self_targets = [t for t in ctx_targets
                                     if t.unit_id != caster.unit_id and t.is_alive
                                     and t.side == caster.side]
                if non_self_targets:
                    nearest = self.target_service.get_nearest_ally(caster, non_self_targets)
                    if nearest:
                        primary_target = nearest
                        _log.info("[REMOVE_DEBUFF] %s: debuff_applied_target exclude_self -> redirected to nearest %s",
                                  caster.name, primary_target.name)
            if primary_target and primary_target.is_alive:
                targets = [primary_target]
                _log.info("[REMOVE_DEBUFF] %s: debuff_applied_target -> %s",
                          caster.name, primary_target.name)
            else:
                _log.info("[REMOVE_DEBUFF] %s: debuff_applied_target no primary_target, skip", caster.name)
                targets = []
        else:
            target_skill_obj = type('obj', (object,), {
                'display_target_type': self._resolve_target_type(effect.target_type),
                'display_target_range': self._resolve_target_range(effect.target_type),
                'display_target_priority': None,
                'target_type_name': effect.target_type,
            })()
            targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        total_removed = 0
        removed_details = []
        for target in targets:
            if not target.is_alive:
                continue
            # mark联动debuff（linked_buff_id非空，如130169的攻撃デバフ/回復無効/回復リンク）
            # 不被直接驱散，仅随所属mark一同消失（解除不可だが「観察」と同時に解除される）
            # 回忆卡debuff(is_memory_buff)与不可解除debuff(unremovable)同样不可驱散
            removable = [d for d in target.debuffs
                         if not getattr(d, 'linked_buff_id', '')
                         and not d.is_memory_buff and not d.unremovable]
            removed_auras = []
            if max_count and max_count > 0 and len(removable) > max_count:
                # LIFO：从列表末尾（最近施加）开始移除max_count个
                to_remove = removable[-max_count:]
                for d in to_remove:
                    target.debuffs.remove(d)
                removed_auras = list(to_remove)
                removed_names = [d.name for d in to_remove]
                count = len(removed_names)
            else:
                removed_names = [d.name for d in removable]
                count = len(removable)
                for d in removable:
                    target.debuffs.remove(d)
                removed_auras = list(removable)
            total_removed += count
            # 被驱散的mark触发联动移除（linked_buff_id == mark名 的buff/debuff一同消失）
            self._cascade_linked_on_marks_removed(target, removed_auras)
            if count > 0:
                removed_details.append({
                    "target_id": target.unit_id,
                    "target": target.name,
                    "removed_count": count,
                    "removed_names": removed_names,
                })
            _log.info("[REMOVE_DEBUFF] %s: removed %d debuffs from %s (max_count=%s)",
                      caster.name, count, target.name, max_count if max_count > 0 else 'all')

        return {
            "effect_type": "remove_debuff",
            "target_count": len(targets),
            "total_removed": total_removed,
            "removed_details": removed_details,
        }

    def _cascade_linked_on_marks_removed(self, unit: UnitState, removed_auras: list) -> None:
        """被驱散/移除的mark触发联动移除：同单位上linked_buff_id == mark名的buff/debuff一同消失。

        与aura_service.check_expiration的mark过期级联对应，覆盖驱散路径
        （remove_debuff/remove_all_debuffs），使130169的「観察」被驱散时
        攻撃デバフ/回復無効/回復リンク同时消失（「観察」と同時に解除される）。
        """
        if not removed_auras:
            return
        removed_marks = [r for r in removed_auras
                         if getattr(r, 'effect_type', '') == SkillEffectType.MARK.value]
        for mark in removed_marks:
            mark_name = getattr(mark, 'name', '')
            if not mark_name:
                continue
            linked_buffs = [b for b in unit.buffs
                            if getattr(b, 'linked_buff_id', '') == mark_name]
            linked_debuffs = [d for d in unit.debuffs
                              if getattr(d, 'linked_buff_id', '') == mark_name]
            for lb in linked_buffs:
                unit.buffs.remove(lb)
                _log.info("[LINKED_MARK_DISPEL] %s: buff %s removed (mark %s dispelled)",
                          unit.name, lb.name, mark_name)
            for ld in linked_debuffs:
                unit.debuffs.remove(ld)
                _log.info("[LINKED_MARK_DISPEL] %s: debuff %s removed (mark %s dispelled)",
                          unit.name, ld.name, mark_name)

    def _apply_remove_all_buffs(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """解除目标所有buff，排除回忆卡buff和不可解除buff"""
        if not self.target_service:
            _log.info("[REMOVE_ALL_BUFFS] %s: target_service unavailable", caster.name)
            return None

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()
        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        total_removed = 0
        removed_details = []
        for target in targets:
            if not target.is_alive:
                continue
            # 排除回忆卡buff和不可解除buff
            to_remove = [b for b in target.buffs
                         if not b.is_memory_buff and not b.unremovable]
            removed_names = [b.name for b in to_remove]
            for b in to_remove:
                target.buffs.remove(b)
            count = len(to_remove)
            total_removed += count
            if count > 0:
                removed_details.append({
                    "target_id": target.unit_id,
                    "target": target.name,
                    "removed_count": count,
                    "removed_names": removed_names,
                })
            _log.info("[REMOVE_ALL_BUFFS] %s: removed %d buffs from %s (kept %d memory/unremovable)",
                      caster.name, count, target.name,
                      len([b for b in target.buffs if b.is_memory_buff or b.unremovable]))

        return {
            "effect_type": "remove_all_buffs",
            "target_count": len(targets),
            "total_removed": total_removed,
            "removed_details": removed_details,
        }

    def _apply_remove_all_debuffs(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """解除目标所有debuff，排除回忆卡debuff和不可解除debuff

        用于PS2 130130 風紀委員長としての矜持: ターン開始時自身の全debuff解除
        """
        if not self.target_service:
            _log.info("[REMOVE_ALL_DEBUFFS] %s: target_service unavailable", caster.name)
            return None

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()
        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        total_removed = 0
        removed_details = []
        for target in targets:
            if not target.is_alive:
                continue
            # 排除回忆卡debuff和不可解除debuff
            to_remove = [d for d in target.debuffs
                         if not d.is_memory_buff and not d.unremovable]
            removed_names = [d.name for d in to_remove]
            for d in to_remove:
                target.debuffs.remove(d)
            count = len(to_remove)
            total_removed += count
            # 被解除的mark触发联动移除（linked_buff_id == mark名 的buff/debuff一同消失）
            self._cascade_linked_on_marks_removed(target, to_remove)
            if count > 0:
                removed_details.append({
                    "target_id": target.unit_id,
                    "target": target.name,
                    "removed_count": count,
                    "removed_names": removed_names,
                })
            _log.info("[REMOVE_ALL_DEBUFFS] %s: removed %d debuffs from %s (kept %d memory/unremovable)",
                      caster.name, count, target.name,
                      len([d for d in target.debuffs if d.is_memory_buff or d.unremovable]))

        return {
            "effect_type": "remove_all_debuffs",
            "target_count": len(targets),
            "total_removed": total_removed,
            "removed_details": removed_details,
        }

    def _apply_remove_buff(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """解除目标buff，排除回忆卡buff和不可解除buff

        支持flags:
        - remove_all: True时解除全部可解除buff（如130096 Lv15「全て解除」）
        - count: 解除buff数量（与effect.value二选一，effect.value优先）
        """
        if not self.target_service:
            _log.info("[REMOVE_BUFF] %s: target_service unavailable", caster.name)
            return None

        # crit_target: on_crit block中使用_on_crit_target，PS触发时使用_primary_target
        # （如130096 はらぐろさくしー: on_critical PS triggered by crit, crit_target = _primary_target）
        if effect.target_type == "crit_target":
            crit_target = getattr(self, '_on_crit_target', None)
            # on_crit block未设置时，回退到_primary_target（PS触发由trigger系统设置）
            if crit_target is None or not crit_target.is_alive:
                crit_target = getattr(self, '_primary_target', None)
            if crit_target and crit_target.is_alive:
                targets = [crit_target]
                _log.info("[REMOVE_BUFF] %s: crit_target -> %s",
                          caster.name, crit_target.name)
            else:
                _log.info("[REMOVE_BUFF] %s: crit_target unavailable, no targets", caster.name)
                return None
        elif getattr(effect, 'target_identifier', None) == "trigger_attacker":
            # 反応型PSで「攻撃してくる敵単体のバフを解除」（230566 押し寄せ止め）
            # 通常索敵へフォールバックすると無関係な最寄り敵を解除してしまうため、
            # trigger_attacker が敵として生存している場合のみ対象にする。
            _ta = getattr(self, '_trigger_attacker', None)
            if _ta is not None and _ta.is_alive and _ta.side != caster.side:
                targets = [_ta]
                _log.info("[REMOVE_BUFF] %s: trigger_attacker -> %s", caster.name, _ta.name)
            else:
                targets = []
                _log.info("[REMOVE_BUFF] %s: trigger_attacker unavailable, no targets", caster.name)
        elif getattr(effect, 'target_identifier', None) == "triggered_by":
            # 触发器上下文目标（被攻击/累计伤害的友方等）
            _tb = getattr(self, '_primary_target', None)
            if _tb is not None and _tb.is_alive:
                targets = [_tb]
                _log.info("[REMOVE_BUFF] %s: triggered_by -> %s", caster.name, _tb.name)
            else:
                targets = []
                _log.info("[REMOVE_BUFF] %s: triggered_by unavailable, no targets", caster.name)
        else:
            # 特殊索敌类型（lowest_mark_count/highest_atk/furthest等）必须用
            # ALL_PAWNS 取全部候选再后过滤，否则 ONE_PAWN 会先选最近敌方，
            # 后过滤只剩 1 个候选（与 damage/add_status/aura 路径同一处理）。
            # 130198 サイドチャネル・リード：「注目」が最も少ない敵に buff 解除 +
            # dmg_dealt_down を付与 → remove_buff 与 dmg_dealt_down 必须命中同一目标。
            _rb_flags = getattr(effect, 'flags', {}) or {}
            _RB_SPECIAL_TYPES = {
                "enemy_single_highest_atk", "enemy_single_highest_spd",
                "enemy_single_lowest_spd", "enemy_single_furthest",
                "enemy_single_highest_hp_ratio", "enemy_single_lowest_hp_ratio",
                "enemy_single_highest_current_hp", "enemy_single_highest_max_hp",
                "enemy_single_lowest_max_hp", "enemy_single_lowest_hp",
                "enemy_single_highest_hp", "enemy_single_lowest_def",
                "enemy_single_highest_mark_count", "enemy_single_lowest_mark_count",
                "enemy_column_furthest", "enemy_column_mark_priority",
                "enemy_column_highest_atk", "enemy_column_highest_hp_ratio",
                "enemy_column_highest_damage_dealt", "enemy_column_lowest_mark_count",
                "enemy_row_of_lowest_mark_count",
            }
            _rb_range = (self._resolve_target_range("enemies")
                         if effect.target_type in _RB_SPECIAL_TYPES
                         else self._resolve_target_range(effect.target_type))
            target_skill_obj = type('obj', (object,), {
                'display_target_type': self._resolve_target_type(effect.target_type),
                'display_target_range': _rb_range,
                'display_target_priority': None,
                'target_type_name': effect.target_type,
                'mark_priority': _rb_flags.get('mark_priority'),
            })()
            targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
            if effect.target_type in _RB_SPECIAL_TYPES and targets:
                targets = self._postfilter_damage_targets(
                    effect.target_type, targets, caster, _rb_flags, consume_stealth=True)
                _log.info("[REMOVE_BUFF] %s: special postfilter %s -> %s",
                          caster.name, effect.target_type, [t.name for t in targets])

        total_removed = 0
        removed_details = []
        remove_buff_flags = getattr(effect, 'flags', {}) or {}
        remove_all = remove_buff_flags.get('remove_all', False)
        # count: 解除buff数量，从effect.value或flags.count获取，默认1
        # 注意: remove_all=True时count被忽略
        count = 1
        if effect.value:
            try:
                count = int(effect.value)
            except (TypeError, ValueError):
                count = 1
        elif 'count' in remove_buff_flags:
            try:
                count = int(remove_buff_flags.get('count', 1))
            except (TypeError, ValueError):
                count = 1
        for target in targets:
            if not target.is_alive:
                continue
            # 排除回忆卡buff和不可解除buff
            removable = [b for b in target.buffs
                         if not b.is_memory_buff and not b.unremovable]
            if removable:
                if remove_all:
                    # 全て解除: 移除所有可解除buff
                    to_remove = list(removable)
                    _log.info("[REMOVE_BUFF] %s: remove_all=True, removing all %d removable buff(s) from %s",
                              caster.name, len(to_remove), target.name)
                else:
                    # LIFO: 从列表末尾（最近施加）开始移除count个
                    actual_count = min(count, len(removable))
                    to_remove = removable[-actual_count:] if actual_count > 0 else []
                removed_names = []
                for b in to_remove:
                    target.buffs.remove(b)
                    removed_names.append(b.name)
                    total_removed += 1
                removed_details.append({
                    "target_id": target.unit_id,
                    "target": target.name,
                    "removed_count": len(removed_names),
                    "removed_names": removed_names,
                })
                _log.info("[REMOVE_BUFF] %s: removed %d buff(s) %s from %s (LIFO)",
                          caster.name, len(removed_names), removed_names, target.name)
            else:
                _log.info("[REMOVE_BUFF] %s: no removable buff on %s",
                          caster.name, target.name)

        return {
            "effect_type": "remove_buff",
            "target_count": len(targets),
            "total_removed": total_removed,
            "removed_details": removed_details,
            "remove_all": remove_all,
        }

    def _apply_remove_buff_by_type(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """按 effect_type 列表移除目标 buff（如大雷会心時バフ全解除：filter=[atk_up, crit_rate_up]）
        排除回忆卡 buff 和 unremovable buff。
        """
        if not self.target_service:
            _log.info("[REMOVE_BUFF_BY_TYPE] %s: target_service unavailable", caster.name)
            return None

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()
        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        rbbt_flags = getattr(effect, 'flags', {}) or {}
        filter_types = rbbt_flags.get('filter', [])
        if isinstance(filter_types, str):
            filter_types = [filter_types]
        # 将 JSON effect_type 名 (如 "atk_up") 映射为枚举值 (如 "StatusAttack")，
        # 以便与 buff.effect_type (枚举值) 匹配
        filter_set = set()
        for t in filter_types:
            mapped = _JSON_EFFECT_TO_ENUM.get(t, t)
            filter_set.add(mapped.lower())
            filter_set.add(t.lower())
        if not filter_set:
            _log.info("[REMOVE_BUFF_BY_TYPE] %s: empty filter, no-op", caster.name)
            return {"effect_type": "remove_buff_by_type", "target_count": 0, "total_removed": 0, "removed_details": []}

        total_removed = 0
        removed_details = []
        for target in targets:
            if not target.is_alive:
                continue
            matching = [b for b in target.buffs
                        if not b.is_memory_buff and not b.unremovable
                        and (b.effect_type or "").lower() in filter_set]
            removed_names = []
            for b in matching:
                target.buffs.remove(b)
                removed_names.append(b.name)
                total_removed += 1
            removed_details.append({
                "target_id": target.unit_id,
                "target": target.name,
                "removed_count": len(removed_names),
                "removed_names": removed_names,
            })
            _log.info("[REMOVE_BUFF_BY_TYPE] %s: removed %d buff(s) %s from %s (filter=%s)",
                      caster.name, len(removed_names), removed_names, target.name, sorted(filter_set))

        return {
            "effect_type": "remove_buff_by_type",
            "target_count": len(targets),
            "total_removed": total_removed,
            "removed_details": removed_details,
        }

    def _apply_block_buff_by_type(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """付与 debuff 阻止特定 buff 类型的新付与（土雷 buff_block）。
        通过 add_aura 登记 block_buff_by_type debuff，由 aura_service.add_aura 在付与 buff 前检查。
        duration_type="source_action" -> 施法者行动结束时-1，施法者死亡时清除。
        """
        if not self.target_service or not self.aura_service:
            _log.info("[BLOCK_BUFF_BY_TYPE] %s: services unavailable", caster.name)
            return None

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()

        # target_identifier 解析: 优先使用 trigger context 中的目标
        # - "primary_target": 使用 _primary_target（AS 主目标，如 230169 バフシャット「自身が攻撃した対象」）
        # - "trigger_attacker": 使用 _trigger_attacker（反击型 PS）
        # - "triggered_by": 使用 _primary_target（PS 触发上下文目标，如 230170 デバフシャット「スキル対象の味方単体」）
        _bbt_tid = getattr(effect, 'target_identifier', None)
        targets = []
        if _bbt_tid == "primary_target":
            pt = getattr(self, '_primary_target', None)
            if pt and pt.is_alive:
                targets = [pt]
                _log.info("[BLOCK_BUFF_BY_TYPE] %s: primary_target -> %s", caster.name, pt.name)
            else:
                _log.info("[BLOCK_BUFF_BY_TYPE] %s: primary_target unavailable, no targets", caster.name)
                return None
        elif _bbt_tid == "trigger_attacker":
            ta = getattr(self, '_trigger_attacker', None)
            if ta and ta.is_alive:
                targets = [ta]
                _log.info("[BLOCK_BUFF_BY_TYPE] %s: trigger_attacker -> %s", caster.name, ta.name)
            else:
                _log.info("[BLOCK_BUFF_BY_TYPE] %s: trigger_attacker unavailable, no targets", caster.name)
                return None
        elif _bbt_tid == "triggered_by":
            pt = getattr(self, '_primary_target', None)
            if pt and pt.is_alive:
                targets = [pt]
                _log.info("[BLOCK_BUFF_BY_TYPE] %s: triggered_by -> %s", caster.name, pt.name)
            else:
                _log.info("[BLOCK_BUFF_BY_TYPE] %s: triggered_by target not available", caster.name)
                return None
        else:
            targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        bbf_flags = getattr(effect, 'flags', {}) or {}
        blocked_types = bbf_flags.get('blocked_buff_types', [])
        if isinstance(blocked_types, str):
            blocked_types = [blocked_types]
        # block_debuffs flag: True = 阻止全debuff新付与（如141301 風紀委員会の管轄だよ～ L11+ デバフ無効）
        block_debuffs_flag = bool(bbf_flags.get('block_debuffs', False))
        # block_buffs flag: True = 阻止全buff新付与（如230169 バフシャット「対象に向けられるバフを無効にする」）
        block_buffs_flag = bool(bbf_flags.get('block_buffs', False))
        # 将 snake_case 名 (如 atk_up) 映射为 SkillEffectType 枚举值 (如 StatusAttack)
        # 存入 block_status_list，由 aura_service.add_aura 检查
        blocked_enum_set = set()
        for bt in blocked_types:
            enum_val = _JSON_EFFECT_TO_ENUM.get(bt, bt)
            blocked_enum_set.add(enum_val)

        duration = getattr(effect, 'duration', 1)
        duration_type = getattr(effect, 'duration_type', 'source_action')
        # source_action -> DURABLE_SOURCE_MANEUVER_END (施法者行动结束时-1)
        # action -> DURABLE_TARGET_MANEUVER_END (目标行动结束时-1)
        # attacker_action -> DURABLE_WHEN_USED (攻击者行动结束时由_cleanup_guard_buffs清除)
        # duration_owner="caster"（与 _apply_aura 一致）: action + owner=caster
        #   等价于 source_action → DURABLE_SOURCE_MANEUVER_END。
        #   canonical 写法统一为 action + duration_owner=caster，两种都保留兼容。
        if duration_type == 'source_action':
            timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value
        elif duration_type == 'action':
            if (getattr(effect, 'flags', None) or {}).get('duration_owner') == 'caster':
                timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value
                _log.info("[BLOCK_BUFF_BY_TYPE] %s: duration_owner=caster -> "
                          "timing=DURABLE_SOURCE_MANEUVER_END", caster.name)
            else:
                timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
        elif duration_type == 'attacker_action':
            timing = AuraUpdateTiming.DURABLE_WHEN_USED.value
        else:
            timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value

        # attacker_action时，记录触发攻击者unit_id用于cleanup
        trigger_attacker_id = ""
        if duration_type == 'attacker_action':
            _ta = getattr(self, '_trigger_attacker', None)
            if _ta:
                trigger_attacker_id = _ta.unit_id

        detail_list = []
        aura_details = []
        if block_debuffs_flag:
            blocked_display = "debuff"
        elif block_buffs_flag:
            blocked_display = "buff"
        else:
            blocked_display = "/".join(blocked_types) if blocked_types else "buff"
        # source_action 按施法者行动计数，叙事显示用 "action"（行动）
        narr_dur_type = "action" if duration_type == "source_action" else duration_type
        for target in targets:
            if not target.is_alive:
                continue
            # 黑暗判定：施法者持有darkness时付与按value%掷骰可能MISS（debuff付与）
            if self._roll_darkness_miss(caster):
                continue
            aura = BuffState(
                buff_id=f"{caster.unit_id}_{self._current_skill_id}_BlockBuffByType_{target.unit_id}",
                name="buff_block",
                effect_type=SkillEffectType.BLOCK_BUFF_BY_TYPE.value,
                value=0,
                duration=duration,
                timing_type=timing,
                source_unit_id=caster.unit_id,
                source_skill_id=self._current_skill_id,
                is_debuff=True,
                original_duration_type=duration_type,
                block_status_list=list(blocked_enum_set),
                block_debuffs=block_debuffs_flag,
                block_buffs=block_buffs_flag,
                triggered_by_attacker=trigger_attacker_id,
                caster_alive=True,  # 施法者死亡时此debuff自动消失
                just_applied=True,
            )
            # source_death_remove标记：付与者死亡时此debuff自动消失
            # 「各デバフは自身が倒れると解除される」（如210127/110082 双鏡の連理）
            # 注意：caster_alive 仅被HOT(HEAL_OVER_TIME)路径读取，对 block_buff_by_type
            # 不起作用；这里的实际清除由 _remove_source_death_buffs_from_dead 承担，
            # 因此必须按配置读取 source_death_remove，不能只靠 caster_alive。
            if bbf_flags.get('source_death_remove'):
                aura.source_death_remove = True
                _log.info("[AURA_APPLY] %s: source_death_remove flag set on BlockBuffByType (caster=%s)",
                          caster.name, caster.name)
            self.aura_service.add_aura(target, aura)
            detail_list.append({"target_id": target.unit_id, "target": target.name})
            aura_details.append({
                "target": target.name,
                "target_id": target.unit_id,
                "effect": "buff_block",
                "value": 0,
                "duration": duration,
                "dur_type": narr_dur_type,
                "source": caster.name,
                "source_id": caster.unit_id,
                "detail": f"阻止 {blocked_display}",
            })
            _log.info("[BLOCK_BUFF_BY_TYPE] %s: applied to %s blocked_types=%s (enum=%s) block_debuffs=%s block_buffs=%s dur=%s dur_type=%s",
                      caster.name, target.name, blocked_types, sorted(blocked_enum_set),
                      block_debuffs_flag, block_buffs_flag, duration, duration_type)

        return {
            "effect_type": "block_buff_by_type",
            "is_debuff": True,
            "target_count": len(targets),
            "blocked_buff_types": blocked_types,
            "details": detail_list,
            "auras": aura_details,
        }

    def _apply_stealth(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """付与自身ステルス buff（土雷 220362）。
        ステルス在 target_service.select_targets 的第一優先対象選択時消耗：将自身移到候选末尾。
        duration_type="action" -> 目标(自身)行动结束时-1。
        """
        if not self.aura_service:
            _log.info("[STEALTH] %s: aura_service unavailable", caster.name)
            return None

        # 黑暗判定：自身付与buff同样受命中率操作（对自身施加buff）
        if self._roll_darkness_miss(caster):
            return None

        duration = getattr(effect, 'duration', 2)
        duration_type = getattr(effect, 'duration_type', 'action')
        value = getattr(effect, 'value', 1)
        # action -> DURABLE_TARGET_MANEUVER_END (持有者行动结束时-1)
        if duration_type == 'action':
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
        else:
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value

        aura = BuffState(
            buff_id=f"{caster.unit_id}_{self._current_skill_id}_Stealth",
            name="ステルス",
            effect_type=SkillEffectType.STEALTH.value,
            value=float(value),
            duration=duration,
            timing_type=timing,
            source_unit_id=caster.unit_id,
            source_skill_id=self._current_skill_id,
            is_debuff=False,
            original_duration_type=duration_type,
            just_applied=True,
        )
        # 130200 プレイコール「ステルスは解除不可だが、シールドの消滅と同時に解除される」：
        # unremovable（主动驱散无效，但自然过期/联动仍然生效）与
        # linked_buff_id（盾消失时级联清除）均由此透传，保持与 aura 路径同一语义。
        _st_flags = getattr(effect, 'flags', {}) or {}
        if _st_flags.get('unremovable'):
            aura.unremovable = True
        _st_linked = _st_flags.get('linked_buff_id')
        if _st_linked:
            aura.linked_buff_id = _st_linked
        _st_name = _st_flags.get('buff_name')
        if _st_name:
            aura.name = _st_name
        self.aura_service.add_aura(caster, aura)
        _log.info("[STEALTH] %s: applied stealth dur=%s dur_type=%s value=%s unremovable=%s linked=%s",
                  caster.name, duration, duration_type, value,
                  aura.unremovable, aura.linked_buff_id)

        return {
            "effect_type": "stealth",
            "is_debuff": False,
            "target_count": 1,
            "details": [{"target_id": caster.unit_id, "target": caster.name}],
            "auras": [{
                "target": caster.name,
                "target_id": caster.unit_id,
                "effect": "ステルス",
                "value": float(value),
                "duration": duration,
                "dur_type": duration_type,
                "source": caster.name,
                "source_id": caster.unit_id,
                "detail": "隠密",
            }],
        }

    def _apply_split_heal_by_damage(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """将同 block 内前序 damage 总和按 percent 转化为 heal，均分到所有目标（若雷 220360/220361）。
        参考 _apply_shield_from_damage 的 _most_recent_damage 读取机制。
        """
        if not self.target_service:
            _log.info("[SPLIT_HEAL_BY_DAMAGE] %s: target_service unavailable", caster.name)
            return None

        shbd_flags = getattr(effect, 'flags', {}) or {}
        source_block_id = shbd_flags.get('source_block_id')
        split = bool(shbd_flags.get('split_among_targets', True))
        percent = float(getattr(effect, 'value', 100) or 100)

        # 从 _block_damage_total 取该 block 的伤害总和
        block_dmg_total_map = getattr(self, '_block_damage_total', None) or {}
        if source_block_id is None:
            # 默认使用当前 block_id
            source_block_id = getattr(self, '_current_block_id', 1)
        total_damage = block_dmg_total_map.get(source_block_id, 0)
        if total_damage <= 0:
            _log.info("[SPLIT_HEAL_BY_DAMAGE] %s: no damage in block_id=%s, skip heal",
                      caster.name, source_block_id)
            return {"effect_type": "split_heal_by_damage", "target_count": 0, "total_heal": 0,
                    "details": [], "heals": []}

        total_heal_value = int(total_damage * percent / 100)

        if shbd_flags.get('lowest_hp_priority'):
            # 230533 癒し打ち: 「HP割合の低い順に味方2体」。
            # 既存の ally_single_lowest_hp_x2 は残りHP絶対値順のため、
            # flags指定時はHP割合（万分位截断）昇順→距離の順で選び直す。
            _sh_team = (battlefield.friend_team if caster.side == Side.ALLY
                        else battlefield.enemy_team)
            _sh_alive = [u for u in _sh_team if u.is_alive]
            _sh_alive.sort(key=lambda u: (
                int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                self.target_service._get_sort_key(caster, u),
            ))
            _sh_count = int(shbd_flags.get('target_count') or 0)
            alive_targets = _sh_alive[:_sh_count] if _sh_count > 0 else _sh_alive
            _log.info("[SPLIT_HEAL_BY_DAMAGE] %s: lowest_hp_ratio targets -> %s",
                      caster.name, [(t.name, t.current_hp / max(t.max_hp, 1)) for t in alive_targets])
        else:
            target_skill_obj = type('obj', (object,), {
                'display_target_type': self._resolve_target_type(effect.target_type),
                'display_target_range': self._resolve_target_range(effect.target_type),
                'display_target_priority': None,
                'target_type_name': effect.target_type,
            })()
            targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
            alive_targets = [t for t in targets if t.is_alive]
        # 130204「祝福」：伤害转治疗只均分给持有指定命名状态的友方。
        # 未持有该状态者不得仅因是 ally_all 就分到治疗；池为空时均分总额作废。
        _target_status_name = str(shbd_flags.get('target_status_name') or '')
        if _target_status_name:
            def _has_named_status(u):
                for b in list(getattr(u, 'buffs', []) or []) + list(getattr(u, 'debuffs', []) or []):
                    if str(getattr(b, 'effect_type', '') or '') == _target_status_name:
                        return True
                    if str(getattr(b, 'name', '') or '') == _target_status_name:
                        return True
                return False
            alive_targets = [u for u in alive_targets if _has_named_status(u)]
            _log.info("[SPLIT_HEAL_BY_DAMAGE] %s: target_status_name=%s -> %s",
                      caster.name, _target_status_name, [u.name for u in alive_targets])
        if not alive_targets:
            _log.info("[SPLIT_HEAL_BY_DAMAGE] %s: no alive targets", caster.name)
            return {"effect_type": "split_heal_by_damage", "target_count": 0, "total_heal": 0,
                    "details": [], "heals": [], "heal_link_transfers": [],
                    "source_block_id": source_block_id, "source_damage_total": total_damage,
                    "percent": percent}

        per_target = total_heal_value // len(alive_targets) if split else total_heal_value
        details = []
        heals = []
        total_actual = 0
        heal_link_transfers = []
        for target in alive_targets:
            hp_before = target.current_hp
            missing_hp = target.max_hp - target.current_hp
            actual_heal = min(per_target, missing_hp)
            target.current_hp = min(target.max_hp, target.current_hp + per_target)
            details.append({"target_id": target.unit_id, "target": target.name, "heal": per_target})
            heals.append({
                "target_id": target.unit_id,
                "target": target.name,
                "hp_before": hp_before,
                "hp_after": target.current_hp,
                "amount": actual_heal,
                "is_crit": False,
                "heal_formula": f"[src_dmg:{total_damage} pct:{percent:.0f}% split:{split} per_target:{per_target}]",
            })
            total_actual += actual_heal
            _log.info("[SPLIT_HEAL_BY_DAMAGE] %s: healed %s +%d HP (actual=%d, total_dmg=%s pct=%s split=%s)",
                      caster.name, target.name, per_target, actual_heal, total_damage, percent, split)
            # heal_link 転送: split_heal_by_damageも回復リンクの対象
            # 実回復量が0（満血等）でも理論値で転送する
            heal_link_buffs = [b for b in getattr(target, 'buffs', []) + getattr(target, 'debuffs', [])
                               if b.effect_type == SkillEffectType.HEAL_LINK.value]
            for hlb in heal_link_buffs:
                if hlb.source_unit_id and hlb.source_unit_id != target.unit_id:
                    link_target = next((u for u in battlefield.get_all_units()
                                       if u.unit_id == hlb.source_unit_id and u.is_alive), None)
                    if link_target:
                        transfer_amount = int(per_target * hlb.value / 100)
                        if transfer_amount > 0:
                            link_hp_before = link_target.current_hp
                            link_max_hp = self.damage_service._calculate_final_stat(link_target, "max_hp")
                            link_missing = link_max_hp - link_target.current_hp
                            link_actual = min(transfer_amount, link_missing)
                            link_target.current_hp = min(link_max_hp, link_target.current_hp + transfer_amount)
                            _log.info("[HEAL_LINK] %s -> %s: transferred %d (%.0f%% of theoretical %d) via split_heal, hp %d→%d",
                                      target.name, link_target.name, link_actual, hlb.value, per_target,
                                      link_target.current_hp - link_actual, link_target.current_hp)
                            heal_link_transfers.append({
                                "source_id": target.unit_id,
                                "source_name": target.name,
                                "linker_id": link_target.unit_id,
                                "linker_name": link_target.name,
                                "transfer_heal": link_actual,
                                "hp_before": link_hp_before,
                                "hp_after": link_target.current_hp,
                                "max_hp": link_max_hp,
                                "link_value": hlb.value,
                                "source_theoretical_heal": per_target,
                            })

        return {
            "effect_type": "split_heal_by_damage",
            "target_count": len(alive_targets),
            "total_heal": total_actual,
            "source_block_id": source_block_id,
            "source_damage_total": total_damage,
            "percent": percent,
            "details": details,
            "heals": heals,
            "heal_link_transfers": heal_link_transfers,
        }

    def _apply_skill_power_down(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """付与 skill_power_down debuff：当 caster 行动内 SkillPower 乘区按 value 百分比扣减（若雷 230384）。
        duration_type=attacker_action（持续到攻击发起者本次行动结束，由 _cleanup_guard_buffs 清理）。
        """
        if not self.target_service or not self.aura_service:
            _log.info("[SKILL_POWER_DOWN] %s: services unavailable", caster.name)
            return None

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()
        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        # PS触发时通过_trigger_attacker定位攻击者（如若ノ減衰 230384 对攻击者施加威力降低）
        target_identifier = getattr(effect, 'target_identifier', None)
        trigger_attacker = getattr(self, '_trigger_attacker', None)
        if trigger_attacker and target_identifier == "trigger_attacker":
            if trigger_attacker.side != caster.side and trigger_attacker.is_alive:
                targets = [trigger_attacker]
                _log.info("[SKILL_POWER_DOWN] %s: using trigger_attacker=%s as target",
                          caster.name, trigger_attacker.name)

        value = float(getattr(effect, 'value', 50) or 50)
        duration = getattr(effect, 'duration', 1)
        duration_type = getattr(effect, 'duration_type', 'attacker_action')
        # attacker_action -> DURABLE_WHEN_USED + original_duration_type=attacker_action
        # 由 battle_flow_controller._cleanup_guard_buffs 在攻击者行动结束时清理
        if duration_type == 'attacker_action':
            timing = AuraUpdateTiming.DURABLE_WHEN_USED.value
            duration = -1  # permanent, cleaned up via original_duration_type
        else:
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value

        aura_list = []
        for target in targets:
            if not target.is_alive:
                continue
            # 黑暗判定：施法者持有darkness时付与按value%掷骰可能MISS（debuff付与）
            if self._roll_darkness_miss(caster):
                continue
            aura = BuffState(
                buff_id=f"{caster.unit_id}_{self._current_skill_id}_SkillPowerDown_{target.unit_id}",
                name="skill_power_down",
                effect_type=SkillEffectType.SKILL_POWER_DOWN.value,
                value=value,
                duration=duration,
                timing_type=timing,
                source_unit_id=caster.unit_id,
                source_skill_id=self._current_skill_id,
                is_debuff=True,
                original_duration_type=duration_type,
                just_applied=True,
            )
            self.aura_service.add_aura(target, aura)
            aura_list.append({
                "target_id": target.unit_id,
                "target": target.unit_id,
                "effect": SkillEffectType.SKILL_POWER_DOWN.value,
                "source_id": caster.unit_id,
                "source": caster.unit_id,
                "duration": 1,
                "dur_type": "action",
                "detail": f"威力:-{value:.0f}%",
            })
            _log.info("[SKILL_POWER_DOWN] %s: applied to %s value=%s%% dur=%s dur_type=%s",
                      caster.name, target.name, value, duration, duration_type)

        return {
            "effect_type": "aura",
            "is_debuff": True,
            "auras": aura_list,
        }

    def _apply_reset_cooldown(self, caster: UnitState, effect) -> Optional[Dict]:
        # 检查效果级条件
        effect_condition = getattr(effect, 'condition', None)
        if effect_condition and isinstance(effect_condition, dict):
            cond_type = effect_condition.get('type')
            if cond_type == 'damage_target_has_status_ailment':
                # 检查本次技能的伤害目标是否有异常状态（炎上/毒/凍結/眩暈/黑暗/混乱/幻惑）
                # 異常状態≠debuff，異常状態只是debuff的子集
                STATUS_AILMENT_TYPES = {"knockout", "conflagration", "poison", "freeze",
                                        "darkness", "confusion", "genwaku"}
                bdt = getattr(self, '_block_damage_targets', None)
                if bdt and isinstance(bdt, dict):
                    damaged_units = []
                    seen_ids = set()
                    for units in bdt.values():
                        for u in units:
                            if u.unit_id not in seen_ids and u.is_alive:
                                seen_ids.add(u.unit_id)
                                damaged_units.append(u)
                    has_ailment = any(
                        any(d.effect_type.lower() in STATUS_AILMENT_TYPES for d in u.debuffs)
                        for u in damaged_units
                    )
                else:
                    has_ailment = False
                if not has_ailment:
                    _log.info("[RESET_CD] %s: skipped (damage_target_has_status_ailment: no damage target has status ailment)",
                              caster.name)
                    return {"effect_type": "reset_cooldown", "skill_id": int(effect.value or 0),
                            "caster_name": caster.name, "skipped": True}

        target_skill_id = int(effect.value) if effect.value else 0
        target_skill_name = ""
        was_on_cd = False
        if target_skill_id > 0:
            skill_data = self.data_loader.get_skill_by_id(target_skill_id)
            if skill_data:
                target_skill_name = skill_data.name
        if target_skill_id > 0 and target_skill_id in caster.skill_cooldowns:
            was_on_cd = True
            _log.info("[RESET_CD] %s: reset cooldown for skill_id=%d (was %d)",
                      caster.name, target_skill_id, caster.skill_cooldowns[target_skill_id])
            del caster.skill_cooldowns[target_skill_id]
        else:
            _log.info("[RESET_CD] %s: skill_id=%d not on cooldown or invalid", caster.name, target_skill_id)
        return {
            "effect_type": "reset_cooldown",
            "skill_id": target_skill_id,
            "skill_name": target_skill_name,
            "caster_name": caster.name,
            "was_on_cd": was_on_cd,
        }

    def reset_skill_cooldown(self, unit: UnitState, skill_id: int) -> None:
        """重置指定技能的冷却（用于回忆卡/触发器效果）"""
        if skill_id in unit.skill_cooldowns:
            _log.info("[RESET_CD] %s: reset cooldown for skill_id=%d (was %d)",
                      unit.name, skill_id, unit.skill_cooldowns[skill_id])
            del unit.skill_cooldowns[skill_id]
        else:
            _log.info("[RESET_CD] %s: skill_id=%d not on cooldown", unit.name, skill_id)

    def _apply_resource(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        if not self.resource_service:
            _log.info("[RESOURCE_EFFECT] %s: resource_service unavailable", caster.name)
            return None

        etype = effect.effect_type
        value = int(effect.value or 0)

        if hasattr(effect, 'condition') and isinstance(effect.condition, dict):
            if effect.condition.get('type') == 'target_killed':
                if not getattr(self, '_skill_kills', False):
                    _log.info("[RESOURCE_EFFECT] %s: add_ap skipped (no kills, require_kill condition)",
                              caster.name)
                    return {"effect_type": etype, "value": value, "skipped": True}

        _log.info("[RESOURCE_EFFECT] %s: type=%s value=%d", caster.name, etype, value)

        if etype == "add_ap":
            # add_ap should respect target_type (e.g. ally_highest_atk for パワーアプライ)
            ap_targets_info = []
            ap_target_type = getattr(effect, 'target_type', None)
            # target_identifier resolution (e.g. 130139 スピードブースト: add_ap to charger)
            ap_target_identifier = getattr(effect, 'target_identifier', None)
            ap_targets = []
            if ap_target_identifier == "trigger_attacker":
                ta = getattr(self, '_trigger_attacker', None)
                if ta and ta.is_alive and ta.side == caster.side:
                    ap_targets = [ta]
                    _log.info("[RESOURCE_EFFECT] %s: add_ap trigger_attacker -> %s",
                              caster.name, ta.name)
                else:
                    _log.info("[RESOURCE_EFFECT] %s: add_ap trigger_attacker unavailable, no targets",
                              caster.name)
            elif ap_target_type and ap_target_type not in ("self", None):
                target_skill_obj = type('obj', (object,), {
                    'display_target_type': self._resolve_target_type(ap_target_type),
                    'display_target_range': self._resolve_target_range(ap_target_type),
                    'display_target_priority': None,
                    'target_type_name': ap_target_type,
                })()
                ap_targets = self.target_service.select_targets(target_skill_obj, caster, battlefield) if self.target_service else []
                ap_targets = [t for t in ap_targets if t.is_alive]
                # highest_atk filter (same as _apply_aura and _add_status_effect)
                if ap_target_type and "highest_atk" in ap_target_type and ap_targets:
                    ap_targets = [max(ap_targets, key=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack)]
                    _log.info("[RESOURCE_EFFECT] %s: add_ap highest_atk filter -> %s",
                              caster.name, ap_targets[0].name)
                elif ap_target_type and "lowest_atk" in ap_target_type and ap_targets:
                    ap_targets = [min(ap_targets, key=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack)]
                    _log.info("[RESOURCE_EFFECT] %s: add_ap lowest_atk filter -> %s",
                              caster.name, ap_targets[0].name)
            if ap_targets:
                for t in ap_targets:
                    old_ap = t.current_ap
                    self.resource_service.restore_ap(t, value)
                    ap_targets_info.append({
                        "target": t.name,
                        "target_id": t.unit_id,
                        "amount": t.current_ap - old_ap,
                        "ap_after": t.current_ap,
                        "ap_max": self.resource_service.get_max_ap(t),
                    })
                    _log.info("[RESOURCE_EFFECT] %s: add_ap -> %s: value=%d", caster.name, t.name, value)
            elif ap_target_identifier != "trigger_attacker":
                # fallback to caster only when not using trigger_attacker identifier
                # (trigger_attacker with no valid target should be no-op, not fallback to caster)
                _log.info("[RESOURCE_EFFECT] %s: add_ap no valid targets for %s, fallback to caster",
                          caster.name, ap_target_type)
                old_ap = caster.current_ap
                self.resource_service.restore_ap(caster, value)
                ap_targets_info.append({
                    "target": caster.name,
                    "target_id": caster.unit_id,
                    "amount": caster.current_ap - old_ap,
                    "ap_after": caster.current_ap,
                    "ap_max": self.resource_service.get_max_ap(caster),
                })
            return {
                "effect_type": "add_ap",
                "value": value,
                "targets": ap_targets_info,
            }
        elif etype == "add_ep":
            # value_source=max_ep: 将EP填充至满
            ep_value_source = getattr(effect, 'value_source', None)
            if ep_value_source == "max_ep":
                value = caster.max_extra_point - caster.current_ep
                _log.info("[RESOURCE_EFFECT] %s: add_ep value_source=max_ep, filling %d EP",
                          caster.name, value)
            ep_targets = []
            ep_target_identifier = getattr(effect, 'target_identifier', None)
            # 100303 めるPS1: add_ep to trigger_attacker（「攻撃した味方」にEXゲージ加算）
            if ep_target_identifier == "trigger_attacker":
                _ta = getattr(self, '_trigger_attacker', None)
                _ta_alive = [_ta] if (_ta and _ta.is_alive and _ta.side == caster.side) else []
                if not _ta_alive:
                    _log.info("[RESOURCE_EFFECT] %s: add_ep trigger_attacker unavailable, no targets",
                              caster.name)
                for target in _ta_alive:
                    old_ep = target.current_ep
                    # add_ep 属于「得られるEXゲージ」，同样受 EpGainDown 衰减
                    self.resource_service.generate_ep(target, value, apply_ep_gain_down=True)
                    actual_gain = target.current_ep - old_ep
                    ep_targets.append({
                        "target": target.name,
                        "target_id": target.unit_id,
                        "amount": actual_gain,
                        "ep_after": target.current_ep,
                        "ep_max": target.max_extra_point,
                    })
                    _log.info("[RESOURCE_EFFECT] %s -> %s: add_ep +%d (EP=%d/%d)",
                              caster.name, target.name, actual_gain, target.current_ep, target.max_extra_point)
            elif effect.target_type in ("ally_all", "self_and_friends", "ally_single", "ally_back", "ally_front", "ally_front_row", "friends", "friend",
                                        "ally_highest_atk", "ally_single_lowest_hp", "ally_single_highest_damage_dealt"):
                target_skill_obj = type('obj', (object,), {
                    'display_target_type': self._resolve_target_type(effect.target_type),
                    'display_target_range': self._resolve_target_range(effect.target_type),
                    'display_target_priority': None,
                    'target_type_name': effect.target_type,
                })()
                targets = self.target_service.select_targets(target_skill_obj, caster, battlefield) if self.target_service else []
                element_filter = getattr(self, '_target_element_filter', None)
                if element_filter is not None:
                    targets = [t for t in targets if getattr(t, 'element', 0) == element_filter]
                    _log.info("[RESOURCE_EFFECT] %s: add_ep target_element filter=%d, filtered targets=%d",
                              caster.name, element_filter, len(targets))
                # exclude_self 口径必须与 _resolve_target_type 的文档一致：
                #   ally_highest_atk → SELF_AND_FRIENDS（含自己）
                # 实战判据（battle_001_20261021_024413, 130187 募る想い 开局触发）：
                #   友方 spawn ATK 隣歩む想い=111479（最高，且为施法者）/ 唯一無二=109490（第二），
                #   游戏把 add_ep +1 给了施法者本人；此处若排除自身会错给第二名的唯一無二，
                #   导致该角色 EP 少 1 点、EX 延后一个行动。
                exclude_self = effect.target_type not in (
                    "self_and_friends", "ally_back", "ally_front", "ally_front_row",
                    "ally_highest_atk",
                )
                alive_targets = [t for t in targets if t.is_alive and not (exclude_self and t.unit_id == caster.unit_id)]

                # nearest_ally: 先获取所有友方（排除自身），再从中选距离最近的
                target_identifier = getattr(effect, 'target_identifier', None)
                if target_identifier == "nearest_ally":
                    from src.entities_v2.enums import Side as _SideEP
                    team = battlefield.friend_team if caster.side == _SideEP.ALLY else battlefield.enemy_team
                    alive_targets = [u for u in team if u.is_alive and u.unit_id != caster.unit_id]
                    if alive_targets and self.target_service:
                        nearest = self.target_service.get_nearest_ally(caster, alive_targets)
                        if nearest:
                            alive_targets = [nearest]
                            _log.info("[RESOURCE_EFFECT] %s: add_ep nearest_ally -> %s",
                                      caster.name, nearest.name)

                # ally_highest_atk: 从全体友方候选中过滤攻击力最高者（与_apply_aura同款过滤）
                if effect.target_type == "ally_highest_atk" and alive_targets:
                    alive_targets = [max(alive_targets,
                                         key=lambda u: self.damage_service._calculate_final_stat(u, "attack")
                                         if self.damage_service else u.attack)]
                    _log.info("[RESOURCE_EFFECT] %s: add_ep highest_atk filter -> %s",
                              caster.name, alive_targets[0].name)

                # effect级条件检查（如100187 募る想い的 target_has_mark/target_without_mark）
                _ep_effect_condition = getattr(effect, 'condition', None)
                if _ep_effect_condition and isinstance(_ep_effect_condition, dict):
                    _filtered = [t for t in alive_targets
                                 if self._check_target_condition(t, _ep_effect_condition)]
                    if len(_filtered) != len(alive_targets):
                        _log.info("[RESOURCE_EFFECT] %s: add_ep condition %s filtered %d -> %d targets",
                                  caster.name, _ep_effect_condition.get('type'),
                                  len(alive_targets), len(_filtered))
                    alive_targets = _filtered

                # distribute模式：将EP总值平均分配给目标
                flags = getattr(effect, 'flags', {}) or {}
                if flags.get('distribute') and alive_targets:
                    per_target = value // len(alive_targets)
                    _log.info("[RESOURCE_EFFECT] %s: add_ep distribute %d EP among %d allies -> %d each",
                              caster.name, value, len(alive_targets), per_target)
                else:
                    per_target = value

                for target in alive_targets:
                    old_ep = target.current_ep
                    # add_ep 属于「得られるEXゲージ」，同样受 EpGainDown 衰减
                    self.resource_service.generate_ep(target, per_target, apply_ep_gain_down=True)
                    actual_gain = target.current_ep - old_ep
                    ep_targets.append({
                        "target": target.name,
                        "target_id": target.unit_id,
                        "amount": actual_gain,
                        "ep_after": target.current_ep,
                        "ep_max": target.max_extra_point,
                    })
                    _log.info("[RESOURCE_EFFECT] %s -> %s: add_ep +%d (EP=%d/%d)",
                              caster.name, target.name, actual_gain, target.current_ep, target.max_extra_point)
            else:
                # condition 检查 (如 120160 サマー・スプラッシュ: target_ep_above_or_equal 检查敌方目标EP>=1)
                # target_type=self 但 condition 检查的是被攻击的敌方目标, 从 _block_damage_targets 获取
                effect_condition = getattr(effect, 'condition', None)
                if effect_condition and isinstance(effect_condition, dict):
                    cond_type = effect_condition.get('type')
                    if cond_type == 'target_ep_above_or_equal':
                        # 从 _block_damage_targets 获取敌方目标检查EP
                        cached_targets = getattr(self, '_block_damage_targets', None)
                        cond_target = None
                        if cached_targets and isinstance(cached_targets, dict):
                            for _tk, _tv in cached_targets.items():
                                if _tv and isinstance(_tv, list):
                                    cond_target = _tv[0]
                                    break
                        if cond_target is None:
                            _log.info("[RESOURCE_EFFECT] %s: add_ep self skipped (condition %s: no damage target found)",
                                      caster.name, cond_type)
                            return {"effect_type": "add_ep", "targets": [], "skipped": True}
                        if not self._check_target_condition(cond_target, effect_condition):
                            _log.info("[RESOURCE_EFFECT] %s: add_ep self skipped (condition %s not met for %s, ep=%d)",
                                      caster.name, cond_type, cond_target.name, cond_target.current_ep)
                            return {"effect_type": "add_ep", "targets": [], "skipped": True}
                old_ep = caster.current_ep
                # add_ep 属于「得られるEXゲージ」，同样受 EpGainDown 衰减
                self.resource_service.generate_ep(caster, value, apply_ep_gain_down=True)
                actual_gain = caster.current_ep - old_ep
                ep_targets.append({
                    "target": caster.name,
                    "target_id": caster.unit_id,
                    "amount": actual_gain,
                    "ep_after": caster.current_ep,
                    "ep_max": caster.max_extra_point,
                })

            return {
                "effect_type": "add_ep",
                "value": value,
                "targets": ep_targets,
            }
        elif etype == "remove_ap":
            targets = []
            if effect.target_type in ("enemy_single", "enemies", "enemy",
                                      "enemy_single_highest_atk", "enemy_single_highest_spd",
                                      "enemy_single_lowest_spd",
                                      "enemy_lowest_hp", "enemy_single_furthest",
                                      "enemy_single_highest_hp_ratio",
                                      "enemy_single_highest_hp_ratio_back_priority",
                                      "enemy_single_lowest_hp_ratio",
                                      "enemy_single_highest_max_hp",
                                      "enemy_single_highest_current_hp",
                                      "enemy_single_random"):
                if self.target_service:
                    # 优先从_block_damage_targets缓存获取目标（确保与damage效果目标一致）
                    cached_targets = getattr(self, '_block_damage_targets', None)
                    if cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
                        targets = list(cached_targets[effect.target_type])
                    else:
                        target_skill_obj = type('obj', (object,), {
                            'display_target_type': self._resolve_target_type(effect.target_type),
                            'display_target_range': self._resolve_target_range(effect.target_type),
                            'display_target_priority': None,
                            'target_type_name': effect.target_type,
                        })()
                        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
            elif effect.target_type == "enemy_all":
                if self.target_service:
                    target_skill_obj = type('obj', (object,), {
                        'display_target_type': self._resolve_target_type("enemy_all"),
                        'display_target_range': self._resolve_target_range("enemy_all"),
                        'display_target_priority': None,
                        'target_type_name': "enemy_all",
                    })()
                    targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
            elif effect.target_type in ("self",):
                targets = [caster]
            # cover替换：如果cover生效，remove_ap目标也应替换为cover者
            targets = self._apply_cover_debuff_replacement(caster, targets, battlefield)
            # enemy_all: 对所有存活敌人削减AP；其他类型: 仅对第一个目标
            if effect.target_type == "enemy_all":
                result_targets = []
                for t in targets:
                    if t.is_alive:
                        actual_ap = min(value, t.current_ap)
                        if actual_ap <= 0:
                            _log.info("[RESOURCE_EFFECT] %s: remove_ap skipped (target %s has 0 AP)",
                                      caster.name, t.name)
                            continue
                        self.resource_service.consume_ap(t, actual_ap)
                        _log.info("[RESOURCE_EFFECT] %s: remove_ap from %s: requested=%d actual=%d ap_after=%d",
                                  caster.name, t.name, value, actual_ap, t.current_ap)
                        entry = {
                            "target_id": t.unit_id, "target": t.unit_id,
                            "amount": actual_ap, "ap_after": t.current_ap,
                            "ap_max": self.resource_service.get_max_ap(t)
                        }
                        cover_replaced_for = getattr(self, '_cover_debuff_replacements', {}).get(t.unit_id)
                        if cover_replaced_for:
                            entry["cover_replaced_for"] = cover_replaced_for
                        result_targets.append(entry)
                if result_targets:
                    return {"effect_type": "remove_ap", "targets": result_targets}
                else:
                    _log.info("[RESOURCE_EFFECT] %s: remove_ap skipped, no valid targets for enemy_all", caster.name)
            else:
                target = targets[0] if targets else None
                if target is not None and target.is_alive:
                    actual_ap = min(value, target.current_ap)
                    if actual_ap <= 0:
                        _log.info("[RESOURCE_EFFECT] %s: remove_ap skipped (target %s has 0 AP)",
                                  caster.name, target.name)
                    else:
                        self.resource_service.consume_ap(target, actual_ap)
                        _log.info("[RESOURCE_EFFECT] %s: remove_ap from %s: requested=%d actual=%d",
                                  caster.name, target.name, value, actual_ap)
                        entry = {"effect_type": "remove_ap", "targets": [{
                            "target_id": target.unit_id, "target": target.unit_id,
                            "amount": actual_ap, "ap_after": target.current_ap,
                            "ap_max": self.resource_service.get_max_ap(target)
                        }]}
                        cover_replaced_for = getattr(self, '_cover_debuff_replacements', {}).get(target.unit_id)
                        if cover_replaced_for:
                            entry["targets"][0]["cover_replaced_for"] = cover_replaced_for
                        return entry
                else:
                    _log.info("[RESOURCE_EFFECT] %s: remove_ap skipped, no valid target", caster.name)
        elif etype == "remove_pp":
            all_pp_targets = []
            if effect.target_type in ("enemy_single", "enemies", "enemy", "enemy_all", "enemy_row", "enemy_column", "enemy_single_highest_atk", "enemy_column_highest_atk", "enemy_single_furthest", "enemy_single_random"):
                if self.target_service:
                    cached_targets = getattr(self, '_block_damage_targets', None)
                    if cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
                        targets = list(cached_targets[effect.target_type])
                    else:
                        target_skill_obj = type('obj', (object,), {
                            'display_target_type': self._resolve_target_type(effect.target_type),
                            'display_target_range': self._resolve_target_range(effect.target_type),
                            'display_target_priority': None,
                            'target_type_name': effect.target_type,
                        })()
                        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
                    element_filter_pp = getattr(self, '_target_element_filter', None)
                    if element_filter_pp is not None:
                        targets = [t for t in targets if getattr(t, 'element', 0) == element_filter_pp]
                        _log.info("[RESOURCE_EFFECT] %s: remove_pp element filter=%d, filtered targets=%d",
                                  caster.name, element_filter_pp, len(targets))
                    char_type_filter = getattr(self, '_target_char_type_filter', None)
                    if char_type_filter is not None:
                        if isinstance(char_type_filter, int):
                            char_type_filter = [char_type_filter]
                        targets = [t for t in targets if getattr(t, 'character_type', 0) in char_type_filter]
                        _log.info("[RESOURCE_EFFECT] %s: remove_pp char_type filter=%s, filtered targets=%d",
                                  caster.name, char_type_filter, len(targets))
                    # cover替换：对每个目标单独处理
                    covered_targets = self._apply_cover_debuff_replacement(caster, targets, battlefield) if targets else []
                    for target in covered_targets:
                        if target is not None and target.is_alive:
                            # hp_threshold_cross等条件检查
                            effect_condition = getattr(effect, 'condition', None)
                            if effect_condition and isinstance(effect_condition, dict):
                                if not self._check_target_condition(target, effect_condition):
                                    continue
                            pp_flags = getattr(effect, 'flags', None) or {}
                            pp_threshold = pp_flags.get('pp_threshold', 0)
                            if pp_threshold > 0 and target.current_pp < pp_threshold:
                                _log.info("[RESOURCE_EFFECT] %s: remove_pp skipped (target %s PP %d < threshold %d)",
                                          caster.name, target.name, target.current_pp, pp_threshold)
                                continue
                            if pp_flags.get('remove_all_pp') or value == -1:
                                amount = target.current_pp
                            else:
                                amount = value if value else 1
                            # cap amount at current_pp: consume_pp在current_pp<amount时会失败
                            actual_amount = min(amount, target.current_pp)
                            if actual_amount <= 0:
                                _log.info("[RESOURCE_EFFECT] %s: remove_pp skipped (target %s has 0 PP)",
                                          caster.name, target.name)
                                continue
                            self.resource_service.consume_pp(target, actual_amount)
                            _log.info("[RESOURCE_EFFECT] %s: remove_pp from %s: requested=%d actual=%d",
                                      caster.name, target.name, amount, actual_amount)
                            entry = {
                                "target_id": target.unit_id, "target": target.unit_id,
                                "amount": actual_amount, "pp_after": target.current_pp, "pp_max": target.initial_passive_point
                            }
                            cover_replaced_for = getattr(self, '_cover_debuff_replacements', {}).get(target.unit_id)
                            if cover_replaced_for:
                                entry["cover_replaced_for"] = cover_replaced_for
                            all_pp_targets.append(entry)
            if all_pp_targets:
                return {"effect_type": "remove_pp", "targets": all_pp_targets}
            else:
                _log.info("[RESOURCE_EFFECT] %s: remove_pp skipped, no valid target", caster.name)
        elif etype == "remove_ep":
            # 检查是否多目标（如EX技能对3体敌人削EP）
            ep_flags = getattr(effect, 'flags', None) or {}
            ep_target_count = ep_flags.get('target_count', 1) if isinstance(ep_flags, dict) else 1
            all_ep_targets = []

            if ep_target_count > 1:
                # 多目标：优先从_block_damage_targets缓存获取所有被攻击目标
                # 并按 flags.target_count 截断（缓存里可能混入其它 target_type 的候选，
                # 不截断会把 EP 削减泄漏到 target_count 之外的单位）
                cached_targets = getattr(self, '_block_damage_targets', None)
                if cached_targets is not None and isinstance(cached_targets, dict):
                    for _tk, _tv in cached_targets.items():
                        if len(all_ep_targets) >= ep_target_count:
                            break
                        if not _tk or not isinstance(_tv, list):
                            continue
                        for _t in _tv:
                            if len(all_ep_targets) >= ep_target_count:
                                break
                            if _t is None or not _t.is_alive:
                                continue
                            if any(x.get("target_id") == _t.unit_id for x in all_ep_targets):
                                continue
                            # cover替换
                            replaced = self._apply_cover_debuff_replacement(caster, [_t], battlefield)
                            actual_t = replaced[0] if replaced else _t
                            if actual_t is None or not actual_t.is_alive:
                                continue
                            # condition 检查 (如 target_ep_above_or_equal: 目标EP>=1才削减)
                            effect_condition = getattr(effect, 'condition', None)
                            if effect_condition and isinstance(effect_condition, dict):
                                if not self._check_target_condition(actual_t, effect_condition):
                                    _log.info("[RESOURCE_EFFECT] %s: remove_ep skipped (condition %s not met for %s, ep=%d)",
                                              caster.name, effect_condition.get('type'), actual_t.name, actual_t.current_ep)
                                    continue
                            amount = value if value else 1
                            self.resource_service.consume_ep(actual_t, amount)
                            _log.info("[RESOURCE_EFFECT] %s: remove_ep from %s: value=%d ep_after=%d/%d",
                                      caster.name, actual_t.name, amount, actual_t.current_ep, actual_t.max_extra_point)
                            entry = {
                                "target_id": actual_t.unit_id, "target": actual_t.unit_id,
                                "amount": amount, "ep_after": actual_t.current_ep, "ep_max": actual_t.max_extra_point
                            }
                            cover_replaced_for = getattr(self, '_cover_debuff_replacements', {}).get(actual_t.unit_id)
                            if cover_replaced_for:
                                entry["cover_replaced_for"] = cover_replaced_for
                            all_ep_targets.append(entry)
                if all_ep_targets:
                    return {"effect_type": "remove_ep", "targets": all_ep_targets}
                else:
                    _log.info("[RESOURCE_EFFECT] %s: remove_ep multi-target skipped, no valid targets", caster.name)

            # 单目标分支
            target = None
            if effect.target_type in ("enemy_single", "enemies", "enemy", "enemy_all",
                                      "enemy_single_highest_atk", "enemy_single_highest_spd",
                                      "enemy_single_lowest_spd",
                                      "enemy_single_highest_ep",
                                      "enemy_lowest_hp", "enemy_single_furthest"):
                if self.target_service:
                    cached_targets = getattr(self, '_block_damage_targets', None)
                    if cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
                        targets = list(cached_targets[effect.target_type])
                    else:
                        target_skill_obj = type('obj', (object,), {
                            'display_target_type': self._resolve_target_type(effect.target_type),
                            'display_target_range': self._resolve_target_range(effect.target_type),
                            'display_target_priority': None,
                            'target_type_name': effect.target_type,
                        })()
                        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
                    if targets:
                        target = targets[0]
            elif effect.target_type in ("self",):
                target = caster
            # PS触发时通过_trigger_attacker定位攻击者
            if target is None:
                trigger_attacker = getattr(self, '_trigger_attacker', None)
                if trigger_attacker and trigger_attacker.is_alive:
                    target = trigger_attacker
                    _log.info("[RESOURCE_EFFECT] %s: remove_ep using trigger_attacker=%s", caster.name, target.name)
            # cover替换：如果cover生效，remove_ep目标也应替换为cover者
            if target is not None:
                replaced = self._apply_cover_debuff_replacement(caster, [target], battlefield)
                target = replaced[0] if replaced else None
            if target is not None and target.is_alive:
                # condition 检查 (如 target_ep_above_or_equal: 目标EP>=1才削减)
                effect_condition = getattr(effect, 'condition', None)
                if effect_condition and isinstance(effect_condition, dict):
                    if not self._check_target_condition(target, effect_condition):
                        _log.info("[RESOURCE_EFFECT] %s: remove_ep skipped (condition %s not met for %s, ep=%d)",
                                  caster.name, effect_condition.get('type'), target.name, target.current_ep)
                        return {"effect_type": "remove_ep", "targets": [], "skipped": True}
                amount = value if value else 1
                self.resource_service.consume_ep(target, amount)
                _log.info("[RESOURCE_EFFECT] %s: remove_ep from %s: value=%d ep_after=%d/%d",
                          caster.name, target.name, amount, target.current_ep, target.max_extra_point)
                entry = {
                    "target_id": target.unit_id, "target": target.unit_id,
                    "amount": amount, "ep_after": target.current_ep, "ep_max": target.max_extra_point
                }
                cover_replaced_for = getattr(self, '_cover_debuff_replacements', {}).get(target.unit_id)
                if cover_replaced_for:
                    entry["cover_replaced_for"] = cover_replaced_for
                return {"effect_type": "remove_ep", "targets": [entry]}
            else:
                _log.info("[RESOURCE_EFFECT] %s: remove_ep skipped, no valid target", caster.name)

        return {"effect_type": etype, "value": value}

    def _apply_random_draw(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """随机抽取目标 effect (110072 ミッドサマー・ラブ)

        从候选池 {ally_single_exclude_self, enemy_single_nearest} 中随机抽取1个目标,
        重复 N 次 (N = effect.hit_count)。每次抽取独立判定，可重复抽到同一目标。
        抽取结果通过 self._current_drawn_targets 传递给后续 block (block 2/3 的 condition 检查)
        """
        import random
        if not self.target_service:
            return None
        flags = getattr(effect, 'flags', {}) or {}
        candidate_types = flags.get('candidate_types', [])
        draw_count = getattr(effect, 'hit_count', 1) or 1

        # 收集候选目标池
        candidates = []  # list of (unit, type_str)
        for ct in candidate_types:
            if ct == 'ally_single_exclude_self':
                from src.entities_v2.enums import Side as _Side
                team = battlefield.friend_team if caster.side == _Side.ALLY else battlefield.enemy_team
                # 优先自身以外的友方；若没有其他友方，则允许自身
                others = [u for u in team if u.is_alive and u.unit_id != caster.unit_id]
                if others:
                    for u in others:
                        candidates.append((u, 'ally'))
                else:
                    self_unit = next((u for u in team if u.is_alive and u.unit_id == caster.unit_id), None)
                    if self_unit:
                        candidates.append((self_unit, 'ally'))
            elif ct == 'enemy_single_nearest':
                from src.entities_v2.enums import Side as _Side
                opposing = battlefield.enemy_team if caster.side == _Side.ALLY else battlefield.friend_team
                # 选取距离 caster 最近的单个敌方
                alive_enemies = [u for u in opposing if u.is_alive]
                if alive_enemies:
                    nearest = self.target_service.get_nearest_enemy(caster, alive_enemies)
                    if nearest:
                        candidates.append((nearest, 'enemy'))

        if not candidates:
            _log.info("[RANDOM_DRAW] %s: no candidates, skip", caster.name)
            return None

        # 执行 N 次独立抽取
        drawn_list = []  # list of (unit, type)
        for i in range(draw_count):
            # 如果有random_draw覆盖函数（逐步暴击分支决策），调用它让用户选择
            if self._random_draw_override_func is not None:
                candidates_ctx = []
                for idx, (u, t) in enumerate(candidates):
                    type_label = "友方" if t == 'ally' else "敌方"
                    candidates_ctx.append({
                        'index': idx,
                        'target_name': u.name,
                        'target_id': u.unit_id,
                        'type': t,
                        'description': f"{type_label} {u.name}",
                    })
                ctx = {
                    'caster_name': caster.name,
                    'caster_id': caster.unit_id,
                    'skill_name': self._get_skill_name(getattr(self, '_current_skill_id', 0)),
                    'skill_id': getattr(self, '_current_skill_id', 0),
                    'draw_index': i,
                    'draw_count': draw_count,
                    'candidates': candidates_ctx,
                    'decision_type': 'random_draw',
                }
                try:
                    selected_idx = self._random_draw_override_func(ctx)
                    if not isinstance(selected_idx, int) or selected_idx < 0 or selected_idx >= len(candidates):
                        _log.warning("[RANDOM_DRAW_OVERRIDE] %s: invalid index %s, fallback to random",
                                     caster.name, selected_idx)
                        pick = random.choice(candidates)
                    else:
                        pick = candidates[selected_idx]
                except Exception as e:
                    _log.warning("[RANDOM_DRAW_OVERRIDE] %s: override error %s, fallback to random",
                                 caster.name, e)
                    pick = random.choice(candidates)
            else:
                # 每次从所有候选中随机选一个
                pick = random.choice(candidates)
            drawn_list.append(pick)
            _log.info("[RANDOM_DRAW] %s: draw %d/%d -> %s (%s)",
                      caster.name, i+1, draw_count, pick[0].name, pick[1])

        # 存储抽取结果供后续 block 使用
        self._current_drawn_targets = drawn_list  # list of (unit, type_str)
        # 保存原始抽取列表，供 drawn_target_is_enemy / drawn_target_is_ally 条件筛选
        # (Block条件检查从原始列表筛选，而非被前序Block过滤后的_current_drawn_targets)
        self._original_drawn_targets = drawn_list

        return {
            "effect_type": "random_draw",
            "caster_id": caster.unit_id,
            "draws": [{"target": u.name, "target_id": u.unit_id, "type": t} for u, t in drawn_list]
        }

    def _apply_dmg_taken_down_threshold(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """HP阈值减伤 buff (130160 サマータイム・ロマンス)

        仅超过 threshold (current_hp × threshold_pct%) 的伤害部分按 value% 减免。
        公式: actual = min(dmg, threshold) + max(0, dmg - threshold) × (1 - value/100)
        threshold = current_hp × threshold_pct / 100

        通过 buff 系统: effect_type='dmg_taken_down_threshold',
        value=减伤百分比, threshold_pct=阈值百分比, threshold_base=current_hp,
        hit_count = 减伤可生效的 hit 次数 (1/2/3)
        """
        # 通过 _apply_aura 走 buff 流程，但 effect_type 设为 'dmg_taken_down_threshold'
        # 需在 _get_buff_types() 中添加 'dmg_taken_down_threshold'
        return self._apply_aura(caster, effect, battlefield, is_debuff=False)

    def _get_buff_types(self):
        return {
            "status_attack", "status_defense", "status_speed",
            "status_max_hp", "status_critical_chance",
            "shield", "cheat_death", "evade", "sure_hit",
            "heal_over_time", "critical_bonus_modification",
            "dealt_damage", "received_healing",
            "enchant_damage", "enchant_attack",
            "penetrate_defense", "modify_skill_power",
            "atk_up", "def_up", "crit_rate_up", "dmg_dealt_up",
            "spd_up", "crit_dmg_up", "dmg_taken_down",
            "debuff_immune",
            "heal_efficacy_up", "add_max_ap",
            "perfect_evasion", "add_damage_to_attack", "add_damage",
            "skill_power_up",
            "ignore_defense", "ignore_shield",
            "add_fury",
            "card_buff",
            "good_luck",
            "max_hp_up",
            "dmg_invulnerable",
            "block_specific_aura",
            "block_auras",
            "ep_gain_up",
            # 130191 開戦時戦況判定: 有利属性ダメージ上昇 buff
            "advantage_damage_up",
            # guard作为buff类型保留，但通过不同的机制触发
            # - 旧版guard（如130009）：通过buff系统生效
            # - 新版cover附带的guard：通过unit.guard_active生效
            "guard",
            # 130160 サマータイム・ロマンス: HP阈值减伤 buff
            "dmg_taken_down_threshold",
        }

    def _get_debuff_types(self):
        return {
            "poison", "conflagration", "freeze", "knockout", "confusion", "mark", "action_damage", "genwaku", "darkness",
            SkillEffectType.POISON.value, SkillEffectType.CONFLAGRATION.value,
            SkillEffectType.FREEZE.value, SkillEffectType.KNOCKOUT.value,
            SkillEffectType.CONFUSION.value,
            SkillEffectType.MARK.value, SkillEffectType.ACTION_DAMAGE.value,
            SkillEffectType.GENWAKU.value, SkillEffectType.DARKNESS.value,
            "received_damage", "attribute_attack", "attribute_defense",
            "block_evade",
            "stun", "spd_down", "dmg_dealt_down",
            "atk_down", "def_down", "crit_rate_down", "crit_dmg_down", "dmg_taken_up",
            "critical_forbidden",
            "ep_gain_down",
            "heal_efficacy_down",
            # 130191 開戦時戦況判定: 有利属性ダメージ減少 debuff
            "advantage_damage_down",
        }

    def _has_debuff_immune(self, target: UnitState) -> bool:
        """目标是否持有 debuff_immune。

        实际判定已集中到 AuraService.has_debuff_immune（add_aura 内统一拦截所有
        debuff 付与路径）；此处保留为薄封装，避免两处实现分叉。
        """
        if self.aura_service is not None:
            return self.aura_service.has_debuff_immune(target)
        return any(
            str(getattr(b, 'effect_type', '')).lower() == "debuff_immune"
            for b in (getattr(target, 'buffs', []) or [])
        )

    def _consume_debuff_immune(self, target: UnitState) -> None:
        """消费 debuff_immune 的 hit_limited（委托 AuraService，保持单一实现）。"""
        if self.aura_service is not None:
            self.aura_service.consume_debuff_immune(target)
            return
        for buff in (getattr(target, 'buffs', []) or []):
            if str(getattr(buff, 'effect_type', '')).lower() != "debuff_immune":
                continue
            if getattr(buff, 'hit_limited', 0) and buff.hit_limited > 0:
                buff.hit_limited -= 1
                _log.info("[DEBUFF_IMMUNE] %s: debuff_immune hit_limited %d->%d",
                          target.name, buff.hit_limited + 1, buff.hit_limited)
                if buff.hit_limited <= 0:
                    target.buffs = [b for b in target.buffs if b.buff_id != buff.buff_id]
                    _log.info("[DEBUFF_IMMUNE] %s: debuff_immune buff EXPIRED", target.name)
            break

    def _check_target_condition(self, target: UnitState, effect_condition: dict) -> bool:
        if not effect_condition or not isinstance(effect_condition, dict):
            return True
        cond_type = effect_condition.get('type')
        if not cond_type:
            return True
        if cond_type == 'target_has_status_ailment':
            # 異常状態≠debuff，只检查异常状态（炎上/毒/凍結/眩暈/黑暗/混乱/幻惑）
            STATUS_AILMENT_TYPES = {"knockout", "conflagration", "poison", "freeze",
                                    "darkness", "confusion", "genwaku"}
            return any(d.effect_type.lower() in STATUS_AILMENT_TYPES for d in target.debuffs)
        if cond_type == 'target_has_poison':
            return any(
                b.effect_type in ("poison", "Poison", SkillEffectType.POISON.value)
                for b in target.debuffs
            )
        if cond_type == 'target_has_burn':
            return any(
                b.effect_type in ("conflagration", "Conflagration", SkillEffectType.CONFLAGRATION.value)
                for b in target.debuffs
            )
        if cond_type == 'target_hp_above':
            threshold = effect_condition.get('pct', effect_condition.get('value', 0))
            hp_pct = target.current_hp / target.max_hp * 100 if target.max_hp > 0 else 0
            return hp_pct >= threshold
        if cond_type == 'target_hp_below':
            threshold = effect_condition.get('pct', effect_condition.get('value', 0))
            hp_pct = target.current_hp / target.max_hp * 100 if target.max_hp > 0 else 0
            return hp_pct <= threshold
        if cond_type == 'hp_threshold_cross':
            # HP穿越阈值判定：伤害前HP > 阈值 且 伤害后HP <= 阈值
            threshold = effect_condition.get('value', 70)
            hp_before = self._last_damage_hp_before.get(target.unit_id, target.current_hp)
            threshold_hp = int(target.max_hp * threshold / 100)
            result = hp_before > threshold_hp and target.current_hp <= threshold_hp
            if not result:
                _log.info("[CHECK_CONDITION] %s: hp_threshold_cross FAILED (hp_before=%d threshold_hp=%d hp_after=%d)",
                          target.name, hp_before, threshold_hp, target.current_hp)
            return result
        if cond_type == 'target_has_mark':
            mark_name = effect_condition.get('mark_name', '')
            # 优先使用技能执行前的mark快照，避免当次技能赋予的mark被误判为"已有"
            marks_snapshot = getattr(self, '_marks_at_start_by_unit', None)
            if marks_snapshot is not None:
                unit_marks_before = marks_snapshot.get(target.unit_id, set())
                has_mark = mark_name in unit_marks_before
            else:
                # 无快照上下文时回退到当前状态
                has_mark = any(
                    d.effect_type == SkillEffectType.MARK.value and d.name == mark_name
                    for d in target.debuffs
                ) or any(
                    b.effect_type == SkillEffectType.MARK.value and b.name == mark_name
                    for b in target.buffs
                )
            return has_mark
        if cond_type == 'target_without_mark':
            # target_has_mark 的反条件（同样使用技能执行前的mark快照）
            # 如130187 募る想い「対象が「真心」状態でない場合「真心」を1つ付与し」
            return not self._check_target_condition(target, {'type': 'target_has_mark',
                                                             'mark_name': effect_condition.get('mark_name', '')})
        if cond_type == 'target_is_front_row':
            # 检查目标是否为前排
            pos_name = target.position.name if hasattr(target, 'position') else ''
            return 'FRONT' in pos_name
        if cond_type == 'target_is_back_row':
            # 检查目标是否为后排
            pos_name = target.position.name if hasattr(target, 'position') else ''
            return 'BACK' in pos_name
        if cond_type == 'target_character_type':
            _ct_val = effect_condition.get('value')
            if isinstance(_ct_val, list):
                return getattr(target, 'character_type', 0) in _ct_val
            else:
                return getattr(target, 'character_type', 0) == _ct_val
        if cond_type == 'target_role_in':
            # 対象のロール(RoleType)が指定集合に含まれるか（120183「対象のロールがアタッカーだった場合」）
            # RoleType: 1=物理アタッカー 2=ENアタッカー 3=タンク 4=サポート 5=コントロール
            _role_val = effect_condition.get('values')
            if _role_val is None:
                _role_val = effect_condition.get('value')
            if isinstance(_role_val, (list, tuple, set)):
                return int(getattr(target, 'role_type', 0) or 0) in {int(v) for v in _role_val}
            return int(getattr(target, 'role_type', 0) or 0) == int(_role_val or 0)
        if cond_type == 'target_ep_above_or_equal':
            # 120160 サマー・スプラッシュ: 检查目标EP是否>=value
            _ep_thresh = effect_condition.get('value', 0)
            _target_ep = getattr(target, 'current_ep', 0)
            _result = _target_ep >= _ep_thresh
            _log.info("[CHECK_CONDITION] %s: target_ep_above_or_equal ep=%.1f >= %s => %s",
                      target.name, _target_ep, _ep_thresh, _result)
            return _result
        return True

    def _get_resource_types(self):
        return {
            "add_ap", "add_ep", "remove_ap", "remove_pp", "remove_ep",
        }

    def _resolve_target_type(self, effect_target_type: str) -> int:
        """
        将效果中的target_type字符串转为 DisplayTargetType int

        目标类型语义定义（与 skill_effects_hybrid.json 中的 target_type 对应）：
        ─────────────────────────────────────────────────────────────────
        "self"                          → SELF         仅自身
        "friends" / "friend"            → FRIENDS      自身以外的友方（不含自己）
        "ally_single"                   → FRIENDS      自身以外的单个友方
        "ally_single_include_self"      → SELF_AND_FRIENDS  优先自身以外的单个友方，无其他友方时回退自身
        "ally_all"                      → SELF_AND_FRIENDS  所有友方（含自己）
        "self_and_friends"              → SELF_AND_FRIENDS  自身及所有友方
        "ally_back"                     → SELF_AND_FRIENDS  后排友方（含自己在后排时）
        "ally_front"                    → SELF_AND_FRIENDS  前排友方（含自己在前排时）
        "ally_column" / "ally_row"      → SELF_AND_FRIENDS  同列/同行友方（含自己）
        "ally_highest_atk"              → SELF_AND_FRIENDS  攻击力最高的友方（含自己）
        "enemies" / "enemy_*"           → ENEMIES      敌方单位
        "all"                           → ALL          所有单位（友方+敌方）
        "adjacent_enemies"              → ADJACENT     邻接敌方
        ─────────────────────────────────────────────────────────────────
        关键区分：
        - "friends"/"friend"/"ally_single" → 不含自己（用于如「まじ本気だすぞー！！」block2
          给自身以外友方加buff、「ブラック・スタイル」EP均摊给其他友方）
        - "ally_back"/"ally_front" → 含自己（用于如「グローリーコール」给后排光属性角色+EP，
          施法者若在后排且满足条件也应被包含）
        - "ally_all" → 含自己（所有友方，用于如「グローリーコール」block1给全体加攻防）
        """
        from ...entities_v2.enums import DisplayTargetType
        t = effect_target_type.lower() if effect_target_type else "unknown"
        if t in ("self",): return DisplayTargetType.SELF.value
        # drawn_target: 来自 random_draw 结果的目标，占位为 SELF，实际目标在 _apply_aura 内部解析
        if t in ("drawn_target",):
            return DisplayTargetType.SELF.value
        # triggered_by: トリガー発火元(被攻撃者等)，占位为 SELF，实际目标在各 _apply_* 中解析
        # （与 _apply_aura/_apply_heal/_apply_remove_mark 中的 target_type=="triggered_by" 分支配合）
        if t in ("triggered_by",):
            return DisplayTargetType.SELF.value
        if t in ("enemies", "enemy", "enemy_single", "enemy_all",
                 "enemy_column", "enemy_row", "enemy_front", "enemy_random",
                 "enemy_highest_atk", "enemy_single_highest_atk",
                 "enemy_single_highest_spd", "enemy_single_lowest_spd",
                 "enemy_single_highest_crit_rate",
                 "enemy_lowest_hp", "enemy_single_furthest", "last_target",
                 "enemy_back_row", "enemy_front_row",
                 "enemy_side_columns",
                 "enemy_single_highest_hp_ratio",
                 "enemy_single_highest_hp_ratio_en_priority",
                 "enemy_single_highest_current_hp",
                 "enemy_single_highest_max_hp",
                 "enemy_row_of_lowest_def",
                 "enemy_single_lowest_def_x2",
                 "enemy_row_highest_atk",
                 "enemy_row_highest_def",
                 "enemy_row_others",
                 "enemy_back_center_single",
                 "enemy_all_exclude_primary",
                 "attacker_row",
                 "enemy_single_lowest_hp",
                 "enemy_single_highest_hp",
                 "attacked_targets"):
            return DisplayTargetType.ENEMIES.value
        if t in ("friends", "friend", "ally_single"):
            return DisplayTargetType.FRIENDS.value
        if t in ("ally_single_include_self", "ally_single_lowest_hp_x2",
                 "ally_single_lowest_hp", "ally_single_highest_damage_dealt"):
            return DisplayTargetType.SELF_AND_FRIENDS.value
        # [GAME_BUG_SIMULATION] 技能「装いを新たに」(110050) 两阶段链式最近索敌
        # 候选池必须含自身（自身在前排时 A=自身），故映射到 SELF_AND_FRIENDS
        if t in ("ally_single_chained_nearest",):
            return DisplayTargetType.SELF_AND_FRIENDS.value
        if t in ("ally_front", "ally_front_row", "ally_back", "ally_column", "ally_row",
                 "ally_row_exclude_self",
                 "ally_highest_atk", "ally_lowest_atk", "ally_adjacent",
                 "self_and_same_row_allies"):
            return DisplayTargetType.SELF_AND_FRIENDS.value
        if t in ("ally_all", "self_and_friends"): return DisplayTargetType.SELF_AND_FRIENDS.value
        if t in ("all",): return DisplayTargetType.SELF_AND_FRIENDS_AND_ENEMIES.value
        if t in ("adjacent_enemies", "adjacent_to_nearest_enemy",): return DisplayTargetType.ADJACENT_ENEMIES.value
        return DisplayTargetType.ENEMIES.value

    def _resolve_target_range(self, effect_target_type: str) -> int:
        from ...entities_v2.enums import DisplayTargetRange
        t = effect_target_type.lower() if effect_target_type else "unknown"
        if t in ("self",): return DisplayTargetRange.ONE_PAWN.value
        if t in ("enemy_single", "ally_single", "ally_single_include_self",
                 "ally_single_chained_nearest",
                 "enemy_single_highest_atk", "enemy_single_highest_spd",
                 "enemy_single_lowest_spd",
                 "enemy_single_furthest",
                 "enemy_single_highest_ep",
                 "enemy_single_highest_hp_ratio",
                 "enemy_single_highest_hp_ratio_en_priority",
                 "enemy_single_highest_current_hp",
                 "enemy_single_highest_max_hp",
                 "enemy_single_lowest_max_hp",
                 "enemy_single_def",
                 "enemy_single_highest_hp_ratio_back_priority",
                 "enemy_single_lowest_hp_ratio",
                 "enemy_single_highest_mark_count",
                 "enemy_single_lowest_mark_count",
                 "enemy_back_center_single",
                 "enemy_single_lowest_hp",
                 "enemy_single_highest_hp",
                 "ally_single_lowest_hp",
                 "ally_single_highest_damage_dealt"): return DisplayTargetRange.ONE_PAWN.value
        if t in ("enemy_row", "enemy_front", "ally_front", "ally_front_row", "ally_back", "ally_row",
                 "ally_row_exclude_self",
                 "enemy_back_row", "enemy_front_row",
                 "enemy_row_of_lowest_def",
                 "enemy_row_of_lowest_mark_count",
                 "enemy_row_highest_atk",
                 "enemy_row_highest_def",
                 "enemy_row_others",
                 "attacker_row"):
            return DisplayTargetRange.LINE.value
        if t in ("enemy_single_lowest_def_x2",
                 "ally_single_lowest_hp_x2"):
            return DisplayTargetRange.TWO_PAWNS.value
        if t in ("enemy_column", "ally_column",
                 "enemy_column_mark_priority",
                 "enemy_column_furthest",
                 "enemy_column_highest_atk",
                 "enemy_column_highest_hp_ratio",
                 "enemy_column_highest_damage_dealt",
                 "enemy_column_lowest_mark_count"): return DisplayTargetRange.COLUMN.value
        if t in ("friends", "friend", "self_and_friends", "all", "adjacent_enemies",
                 "adjacent_to_nearest_enemy",
                 "enemy_all", "ally_all", "enemies", "enemy",
                 "ally_highest_atk", "enemy_highest_atk",
                 "ally_lowest_atk",
                 "ally_adjacent",
                 "enemy_side_columns",
                 "enemy_all_exclude_primary",
                 "self_and_same_row_allies",
                 "attacked_targets"):
            return DisplayTargetRange.ALL_PAWNS.value
        return DisplayTargetRange.ONE_PAWN.value

    def _postfilter_damage_targets(self, target_type: str, targets: list,
                                    caster: UnitState, effect_flags: dict,
                                    consume_stealth: bool = True) -> list:
        """对特殊索敌类型应用后过滤，与实际damage执行的后过滤逻辑保持一致。

        prescan必须调用此方法，否则trigger检查会使用与实际damage不同的目标，
        导致target_is_self等条件误判（如ブレイジングハート误触发bug：
        prescan用NEAREST选了PS持有者，实际damage用后排+最高HP比例选了其他单位）。

        consume_stealth=False 时仅模拟ステルス重定向，不实际消費（用于prescan）。
        """
        if not targets:
            return targets

        dmg_targets = list(targets)

        if target_type and "highest_atk" in target_type and "column_highest_atk" not in target_type:
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type and "lowest_atk" in target_type:
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type and "highest_spd" in target_type:
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: self.damage_service._calculate_final_stat(u, "speed") if self.damage_service else u.speed,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type and "lowest_spd" in target_type:
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: self.damage_service._calculate_final_stat(u, "speed") if self.damage_service else u.speed,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_lowest_def":
            # 防御力最低の敵単体（130175 アブセンストリガー）
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: (self.damage_service._calculate_final_stat(u, "defense") if self.damage_service else u.defense,
                                    self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_highest_crit_rate":
            # 最も会心率の高い敵単体（152301 EX 110087）。buff込みの即時会心率で比較。
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: (self.damage_service._calculate_crit_rate(u)
                                    if self.damage_service else u.crit_rate),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type and "furthest" in target_type and "column_furthest" not in target_type:
            _furthest_key = (
                (lambda u: self._get_farthest_seat_key(caster, u))
                if (effect_flags or {}).get('furthest_seat_priority')
                else (lambda u: self._get_farthest_key(caster.position, u))
            )
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=_furthest_key,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type and "highest_ep" in target_type:
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: u.current_ep,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_highest_hp_ratio_back_priority":
            back_targets = [u for u in dmg_targets if self.target_service._is_back_row(u)]
            search_pool = back_targets if back_targets else dmg_targets
            best = self.target_service.select_max_with_stealth(
                search_pool,
                key_func=lambda u: int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_highest_hp_ratio":
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                    -self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_highest_current_hp":
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: u.current_hp,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_highest_max_hp":
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: u.max_hp,
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_lowest_max_hp":
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: (u.max_hp, self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_lowest_hp":
            # 11.51: 绝对值HP索敌 prescan（230495/130180/130092 数据修正后使用），同HP按位置距离
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: (u.current_hp, self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_highest_hp":
            # 11.51: 绝对值HP索敌 prescan（120008/130017 数据修正后使用），同HP按位置距离
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: (u.current_hp, -self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_lowest_hp_ratio":
            # 平局回退位置距离序（11.51 修订）
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                    self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_highest_mark_count":
            # 按 mark 数量降序选取（prescan 路径，与 damage 路径 L2024 分支保持一致）
            _hmc_mark_name = effect_flags.get('mark_name', '') if effect_flags else ''
            def _count_mark_pre(u):
                cnt = sum(getattr(d, 'stack_count', 1) or 1 for d in u.debuffs
                          if d.effect_type == SkillEffectType.MARK.value
                          and getattr(d, 'name', '') == _hmc_mark_name)
                cnt += sum(getattr(b, 'stack_count', 1) or 1 for b in u.buffs
                           if b.effect_type == SkillEffectType.MARK.value
                           and getattr(b, 'name', '') == _hmc_mark_name)
                return cnt
            best = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: (_count_mark_pre(u), -self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_single_lowest_mark_count":
            # 按 mark 数量升序选取（prescan 路径，与 damage 路径 L2343 分支保持一致）
            _lmc_mark_name = effect_flags.get('mark_name', '') if effect_flags else ''
            def _count_mark_pre_min(u):
                cnt = sum(getattr(d, 'stack_count', 1) or 1 for d in u.debuffs
                          if d.effect_type == SkillEffectType.MARK.value
                          and getattr(d, 'name', '') == _lmc_mark_name)
                cnt += sum(getattr(b, 'stack_count', 1) or 1 for b in u.buffs
                           if b.effect_type == SkillEffectType.MARK.value
                           and getattr(b, 'name', '') == _lmc_mark_name)
                return cnt
            best = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: (_count_mark_pre_min(u), self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_column_furthest":
            anchor = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: self._get_farthest_key(caster.position, u),
                consume=consume_stealth
            )
            if anchor is None:
                dmg_targets = []
            else:
                anchor_col = self.target_service._get_column_index(anchor)
                dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
        elif target_type == "enemy_column_mark_priority":
            mark_name = effect_flags.get('mark_priority', 'サンタタグ')
            marked_units = [u for u in dmg_targets if any(
                getattr(b, 'name', '') == mark_name and getattr(b, 'effect_type', '').lower() == 'mark'
                for b in ((u.buffs or []) + (u.debuffs or []))
            )]
            candidates = marked_units if marked_units else dmg_targets
            anchor = self.target_service.select_min_with_stealth(
                candidates,
                key_func=lambda u: self._get_distance_key(caster, u),
                consume=consume_stealth
            )
            if anchor is None:
                dmg_targets = []
            else:
                anchor_col = self.target_service._get_column_index(anchor)
                dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
        elif target_type == "enemy_column_lowest_mark_count":
            # 优先选择指定mark数量最少的敌方所在列（前后列/纵列）
            # 用于AS2 120122 容疑者を捕捉！「風紀」の数が最も少ない敵を優先
            mark_name = effect_flags.get('mark_priority', '風紀')
            def _mark_count_aura(u):
                return sum(1 for b in ((u.buffs or []) + (u.debuffs or []))
                          if getattr(b, 'name', '') == mark_name
                          and getattr(b, 'effect_type', '').lower() == 'mark')
            anchor = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: (_mark_count_aura(u), self._get_distance_key(caster, u)),
                consume=consume_stealth
            )
            if anchor is None:
                dmg_targets = []
            else:
                anchor_col = self.target_service._get_column_index(anchor)
                dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
        elif target_type == "enemy_row_of_lowest_mark_count":
            # 优先选择指定mark数量最少的敌方所在横一列（120177 軍靴の調べにすくめ！「刻痕」）
            mark_name = effect_flags.get('mark_priority', '刻痕')
            def _row_mark_count_aura(u):
                return sum(1 for b in ((u.buffs or []) + (u.debuffs or []))
                          if getattr(b, 'name', '') == mark_name
                          and getattr(b, 'effect_type', '').lower() == 'mark')
            anchor = self.target_service.select_min_with_stealth(
                dmg_targets,
                key_func=lambda u: (_row_mark_count_aura(u), self._get_distance_key(caster, u)),
                consume=consume_stealth
            )
            if anchor is None:
                dmg_targets = []
            else:
                _anchor_front = self.target_service._is_front_row(anchor)
                dmg_targets = [u for u in dmg_targets
                               if self.target_service._is_front_row(u) == _anchor_front]
        elif target_type == "enemy_column_highest_atk":
            # 先找攻击力最高的敌方，然后选其所在的列（前后列/纵列）
            anchor = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: self.damage_service._calculate_final_stat(u, "attack") if self.damage_service else u.attack,
                consume=consume_stealth
            )
            if anchor is None:
                dmg_targets = []
            else:
                anchor_col = self.target_service._get_column_index(anchor)
                dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
                # exclude_primary：「対象と同じ縦一列の**他の**敵単体」（220512 モーレツドリブル
                # Block2）—— 必须排除同技能前序 damage 的主目标（最高ATK敌本体），
                # 否则同列锚点会被重复命中（G10；己方 120190 原先的已知偏差）。
                #
                # 幂等保护：aura 路径会把**已经后过滤过**的 _block_damage_targets 再喂进来一次
                # （[AURA_APPLY] using cached damage targets → 再次 postfilter）。此时输入只剩
                # 「主目标以外的同列单位」，anchor 就是其中之一；若再排一次就会把整组清空，
                # 导致同技能的 spd_down / dmg_dealt_down 全部落空。
                # 判据：排除后为空 ⇒ 输入已是排除后的结果，原样返回。
                if effect_flags and effect_flags.get('exclude_primary'):
                    _ep_filtered = [u for u in dmg_targets
                                    if u.unit_id != anchor.unit_id]
                    if _ep_filtered:
                        dmg_targets = _ep_filtered
        elif target_type == "enemy_single_highest_hp_ratio_en_priority":
            # ENタイプ(character_type=2)優先でHP割合最高（S7 220463 ウェーブバッシュ）
            _en_pool = [u for u in dmg_targets if getattr(u, 'character_type', 0) == 2]
            _hp_pool = _en_pool if _en_pool else dmg_targets
            best = self.target_service.select_max_with_stealth(
                _hp_pool,
                key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                    -self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            dmg_targets = [best] if best else []
        elif target_type == "enemy_column_highest_hp_ratio":
            # 先找HP割合最高的敌方，然后选其所在的列（S7 220462 ストリームブレイク）
            _hp_en_priority = bool((effect_flags or {}).get('en_priority'))
            anchor = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                    (1 if _hp_en_priority and getattr(u, 'character_type', 0) == 2 else 0),
                                    -self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            if anchor is None:
                dmg_targets = []
            else:
                anchor_col = self.target_service._get_column_index(anchor)
                dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]
        elif target_type == "enemy_column_highest_damage_dealt":
            # 先找累計与ダメージ(damage_dealt_total)最多的敌方，然后选其所在的列（120183）
            anchor = self.target_service.select_max_with_stealth(
                dmg_targets,
                key_func=lambda u: (getattr(u, 'damage_dealt_total', 0) or 0,
                                    -self.target_service._get_sort_key(caster, u)),
                consume=consume_stealth
            )
            if anchor is None:
                dmg_targets = []
            else:
                anchor_col = self.target_service._get_column_index(anchor)
                dmg_targets = [u for u in dmg_targets if self.target_service._get_column_index(u) == anchor_col]

        return dmg_targets

    def _get_distance_key(self, anchor: UnitState, unit: UnitState):
        ar, ac = _POS_RC[anchor.position]
        tr, tc = _POS_RC[unit.position]
        # 欧几里得平方距离（含斜向距离），而非曼哈顿距离
        dist_sq = (tr - ar) ** 2 + (tc - ac) ** 2
        return (dist_sq, tr, tc)

    def _get_farthest_key(self, caster_pos, unit: UnitState):
        """基于列参考点的最远距离排序键（参考position_system.md）"""
        _, cc = _POS_RC[caster_pos]
        tr, tc = _POS_RC[unit.position]
        dist_sq = (tr - 0) ** 2 + (tc - cc) ** 2
        return (-dist_sq, tr, tc)

    def _get_farthest_seat_key(self, caster: UnitState, unit: UnitState):
        """220241 等显式启用座位优先级的技能使用统一 TargetService 最远键。"""
        return self.target_service._get_farthest_key(caster, unit)

    def _is_element_advantage_vs(self, caster: UnitState, target: UnitState) -> bool:
        """「自身が対象に対して有利属性」判定（双属性対応）。

        与伤害计算 `DamageService._get_attribute_factor` 完全同一口径：
        主属性 1.25 / 副属性 1.15 任一成立即视为「有利属性」，
        且防守方的主/副属性都算（任一被克制即成立）。
        """
        if target is None:
            return False
        if self.damage_service is not None:
            try:
                factor = self.damage_service._get_attribute_factor(
                    getattr(caster, 'element', 0), getattr(target, 'element', 0),
                    caster, target)
                return factor > 1.0
            except Exception:
                pass
        _advantages = {1: 3, 2: 1, 3: 4, 4: 2, 5: 6, 6: 5}
        _def_attrs = [getattr(target, 'element', 0)]
        _d_sub = getattr(target, 'sub_element', 0)
        if _d_sub:
            _def_attrs.append(_d_sub)
        _atk_main = getattr(caster, 'element', 0)
        _atk_sub = getattr(caster, 'sub_element', 0)
        if any(_advantages.get(_atk_main) == d for d in _def_attrs if d):
            return True
        if _atk_sub and any(_advantages.get(_atk_sub) == d for d in _def_attrs if d):
            return True
        return False

    def deduct_skill_cost(self, unit: UnitState, skill_id: int) -> bool:
        """公开方法：在技能准备阶段扣除资源"""
        meta = self.data_loader.get_skill_by_id(skill_id)
        if not meta:
            return False
        return self._deduct_cost(unit, meta)

    def _check_execute_condition(self, caster: UnitState, condition: Dict, battlefield: BattlefieldState) -> bool:
        """检查技能执行前置条件（如AS1 120121 HP>=60%才能发动）。

        支持的condition类型：
        - {"type": "self_hp_above", "value": 60}: 自身HP百分比>=value
        - {"type": "self_hp_below", "value": 60}: 自身HP百分比<value
        - {"type": "self_lacks_mark", "mark_name": "創作"}: 自身不持有指定mark
        - {"type": "self_has_mark", "mark_name": "アイデア"}: 自身持有指定mark
        """
        cond_type = condition.get('type', '')
        cond_val = condition.get('value', 0)
        if cond_type == 'self_lacks_mark':
            mark_name = condition.get('mark_name', '')
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                for b in caster.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                for d in caster.debuffs
            )
            result = not has_mark
            _log.info("[EXEC_COND] %s: self_lacks_mark '%s' => %s", caster.name, mark_name, result)
            return result
        elif cond_type == 'self_has_mark':
            mark_name = condition.get('mark_name', '')
            has_mark = any(
                b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == mark_name
                for b in caster.buffs
            ) or any(
                d.effect_type == SkillEffectType.MARK.value and getattr(d, 'name', '') == mark_name
                for d in caster.debuffs
            )
            _log.info("[EXEC_COND] %s: self_has_mark '%s' => %s", caster.name, mark_name, has_mark)
            return has_mark
        if caster.max_hp <= 0:
            return False
        hp_pct = (caster.current_hp / caster.max_hp) * 100.0
        if cond_type == 'self_hp_above':
            result = hp_pct >= cond_val
            _log.info("[EXEC_COND] %s: self_hp_above %.1f%% >= %s%% => %s",
                      caster.name, hp_pct, cond_val, result)
            return result
        elif cond_type == 'self_hp_below':
            result = hp_pct < cond_val
            _log.info("[EXEC_COND] %s: self_hp_below %.1f%% < %s%% => %s",
                      caster.name, hp_pct, cond_val, result)
            return result
        _log.warning("[EXEC_COND] unknown condition type: %s", cond_type)
        return True

    def _deduct_cost(self, unit: UnitState, skill_data) -> bool:
        cost = skill_data.resource_cost
        _log.info("[DEDUCT] %s: skill_type=%d cost=%d AP=%d PP=%d EP=%d/%d",
                  unit.name, skill_data.skill_type, cost,
                  unit.current_ap, unit.current_pp, unit.current_ep, unit.max_extra_point)
        if skill_data.skill_type == 1:  # AS
            if self.resource_service.consume_ap(unit, cost):
                self.resource_service.generate_ep(unit, cost, apply_ep_gain_down=True)
                return True
            return False
        elif skill_data.skill_type == 2:  # PS
            if self.resource_service.consume_pp(unit, cost):
                self.resource_service.generate_ep(unit, cost, apply_ep_gain_down=True)
                return True
            return False
        elif skill_data.skill_type == 3:  # EX
            return self.resource_service.consume_ep_for_ex(unit)
        return True

    def update_cooldown_after_skill_use(self, unit: UnitState, skill_id: int):
        resolved = self._resolver.resolve(skill_id, unit.skill_levels.get(skill_id, 1))
        if not resolved:
            return
        if resolved.cooldown_update_timing is None:
            return
        if resolved.cooldown is not None and resolved.cooldown > 0:
            unit.skill_cooldowns[skill_id] = resolved.cooldown

    def update_action_cooldowns(self, unit: UnitState, pre_action_snapshot: dict = None):
        """行动后冷却递减 (cooldown_update_timing: 2)"""
        if pre_action_snapshot is not None:
            for sid, cd in list(pre_action_snapshot.items()):
                if cd > 0 and sid in unit.skill_cooldowns:
                    if not self._is_turn_end_cooldown(unit, sid):
                        unit.skill_cooldowns[sid] -= 1
                        if unit.skill_cooldowns[sid] <= 0:
                            del unit.skill_cooldowns[sid]
            return
        for sid in list(unit.skill_cooldowns.keys()):
            if unit.skill_cooldowns[sid] > 0:
                if self._is_turn_end_cooldown(unit, sid):
                    continue
                unit.skill_cooldowns[sid] -= 1
                if unit.skill_cooldowns[sid] <= 0:
                    del unit.skill_cooldowns[sid]

    def update_turn_end_cooldowns(self, unit: UnitState, turn_start_snapshot: dict = None):
        """回合结束冷却递减 (cooldown_update_timing: 1)"""
        if turn_start_snapshot is not None:
            for sid, cd in list(turn_start_snapshot.items()):
                if cd > 0 and sid in unit.skill_cooldowns:
                    if self._is_turn_end_cooldown(unit, sid):
                        unit.skill_cooldowns[sid] -= 1
                        if unit.skill_cooldowns[sid] <= 0:
                            del unit.skill_cooldowns[sid]
            return
        for sid in list(unit.skill_cooldowns.keys()):
            if unit.skill_cooldowns[sid] > 0:
                if not self._is_turn_end_cooldown(unit, sid):
                    continue
                unit.skill_cooldowns[sid] -= 1
                if unit.skill_cooldowns[sid] <= 0:
                    del unit.skill_cooldowns[sid]

    def _is_turn_end_cooldown(self, unit: UnitState, skill_id: int) -> bool:
        """判断技能是否采用回合结束冷却 (cooldown_update_timing: 1)"""
        resolved = self._resolver.resolve(skill_id, unit.skill_levels.get(skill_id, 1))
        if not resolved:
            return False
        timing = resolved.cooldown_update_timing
        return timing == 1

    def _apply_consume_hp(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        flags = getattr(effect, 'flags', {}) or {}
        hp_base = flags.get('hp_base', 'current_hp')
        pct = effect.value or 0
        # value_tag解析：支持基于技能等级的动态百分比（如120067 自傷 Lv1-10=50%, Lv15=25%）
        if not pct and getattr(effect, 'value_tag', None):
            resolved = self._resolve_tag_value_for_caster(caster, effect, effect.value_tag)
            if resolved is not None:
                pct = resolved
                _log.info("[CONSUME_HP] %s: resolved value_tag '%s' -> %.1f (Lv%d)",
                          caster.name, effect.value_tag, pct,
                          caster.skill_levels.get(self._current_skill_id, 1))

        if hp_base == 'max_hp':
            effective_max_hp = self.damage_service._calculate_final_stat(caster, "max_hp")
            consume_amount = int(effective_max_hp * pct / 100)
        else:
            consume_amount = int(caster.current_hp * pct / 100)

        hp_before = caster.current_hp

        # 自傷も通常のダメージと同じく「まず盾で吸収 → 子単位 → 残りをHPから消費」する。
        # （以前は盾も子単位も無視して直接HPを削っていた）
        # 盾の順序は他のダメージ経路と同一: EN盾(EN型)/物理盾(非EN型) → 通用盾 → 子単位HP
        is_en_damage = (getattr(caster, 'character_type', 1) == 2)
        shield_absorbed, remaining = self._absorb_secondary_shields(
            caster, consume_amount, is_en_damage)
        sub_absorbed, remaining, sub_unit_absorbs = self._absorb_sub_unit_shields(
            caster, remaining, battlefield)
        shield_absorbed += sub_absorbed

        # 実際にHPから引く分（自傷で死なないよう最低1HPは残す）
        hp_loss = min(remaining, max(0, caster.current_hp - 1))
        caster.current_hp -= hp_loss

        # 「消費分」= 名義消費量。盾で吸収された分も「消費」に含める。
        # 原文「自身の現在HPの10%を消費し、…消費分×{cure}%分回復する」なので、
        # heal_base / shield_base / damage_base = consume_hp の基数はこの名義量。
        self._hp_consumed = consume_amount

        # 自傷HP消費は累計傷害に含まれる（ゲーム内挙動：私に任せて！+の自傷でそれはやりすぎ！+が触发）
        # 盾吸收分は HP を削っていないので、統計は実際の HP 損失のみ計上（他のダメージ経路と同様）
        caster.cumulative_hp_damage += hp_loss
        if hp_loss > 0:
            self._per_hit_hp_losses.setdefault(caster.unit_id, []).append(hp_loss)

        # 自傷もダメージ統計とスコアリングトラッカーに記録（戦術演習計分対象）
        # 敵方自残のダメージは計分に含まれる（target_side=="enemy"で_total_damage_to_enemiesに加算）
        caster.damage_dealt_total += hp_loss
        caster.damage_taken_total += hp_loss
        tracker = getattr(battlefield, 'scoring_tracker', None)
        if tracker is not None:
            source_side = "ally" if caster.side.value == "ally" else "enemy"
            tracker.record_damage(
                source_id=caster.unit_id, source_name=caster.name, source_side=source_side,
                target_id=caster.unit_id, target_name=caster.name, target_side=source_side,
                actual_damage=hp_loss, shield_absorbed=shield_absorbed,
            )

        _log.info("[CONSUME_HP] %s: consume=%d (%.0f%% of %s), hp_loss=%d, shield_absorbed=%d (sub_unit=%d), hp %d→%d, cumulative_hp_damage=%d",
                  caster.name, consume_amount, pct, hp_base,
                  hp_loss, shield_absorbed, sub_absorbed, hp_before,
                  caster.current_hp, caster.cumulative_hp_damage)

        return {
            "effect_type": "consume_hp",
            # consumed = 実際にHPから減った分（従来どおり。叙事の -N HP 表示に使う）
            "consumed": hp_loss,
            # consume_amount = 「消費分」（名義量。盾/子単位で吸収された分も「消費」に含む）
            #   heal_base / shield_base / damage_base = consume_hp の基数（_hp_consumed）と同値
            "consume_amount": consume_amount,
            "shield_absorbed": shield_absorbed,
            # 叙事で「[子单位吸收]」を出すための明細
            "sub_unit_absorbs": sub_unit_absorbs,
            "target": caster.unit_id,
            "target_id": caster.unit_id,
            "hp_before": hp_before,
            "hp_after": caster.current_hp,
            "max_hp": caster.max_hp,
            "pct": pct,
            "hp_base": hp_base,
        }

    def _apply_heal_link(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """回復リンク: 对目标施加回復転送状态，対象受到回復时按転送率転送给施法者"""
        if not self.target_service:
            return None

        flags = getattr(effect, 'flags', {}) or {}
        transfer_pct = effect.value if effect.value is not None else 100.0
        duration = getattr(effect, 'duration', -1)
        duration_type = getattr(effect, 'duration_type', None) or "attacker_action"

        # 特殊索敌类型需用ALL_PAWNS获取全部候选再后过滤
        _HEAL_LINK_SPECIAL_TYPES = {
            "enemy_single_lowest_hp_ratio",
            "enemy_single_highest_hp_ratio",
            "enemy_single_highest_atk",
            "enemy_single_highest_spd",
        }
        _resolved_range = self._resolve_target_range(effect.target_type)
        if effect.target_type in _HEAL_LINK_SPECIAL_TYPES:
            from ...entities_v2.enums import DisplayTargetRange
            _resolved_range = DisplayTargetRange.ALL_PAWNS.value

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': _resolved_range,
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()

        cached_targets = getattr(self, '_block_damage_targets', None)
        if cached_targets and effect.target_type in cached_targets:
            targets = [t for t in cached_targets[effect.target_type] if t.is_alive]
        else:
            targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        # 后过滤特殊索敌类型
        if effect.target_type == "enemy_single_lowest_hp_ratio" and targets:
            best = self.target_service.select_min_with_stealth(
                targets,
                key_func=lambda u: (int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0,
                                    self.target_service._get_sort_key(caster, u)),
                consume=True
            )
            targets = [best] if best else []
            _log.info("[HEAL_LINK] %s: lowest_hp_ratio filter -> %s",
                      caster.name, best.name if best else "none")

        if not targets:
            _log.info("[HEAL_LINK] %s: no targets for target_type=%s", caster.name, effect.target_type)
            return None

        from ...entities_v2.enums import AuraUpdateTiming
        timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value
        if duration_type == "attacker_action":
            timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value

        applied_targets = []
        applied_auras = []
        for target in targets:
            if not target.is_alive:
                continue
            # 黑暗判定：施法者持有darkness时付与按value%掷骰可能MISS（buff付与）
            if self._roll_darkness_miss(caster):
                continue
            aura = BuffState(
                buff_id=f"{caster.unit_id}_heal_link_{target.unit_id}",
                name="回復リンク",
                effect_type=SkillEffectType.HEAL_LINK.value,
                value=transfer_pct,
                duration=duration,
                timing_type=timing,
                source_unit_id=caster.unit_id,
                source_skill_id=self._current_skill_id,
                is_debuff=bool(flags.get('is_debuff', False)),
                original_duration_type=duration_type,
            )
            # 拡張flags（130169 アナライザ・フォーカス Lv15）:
            # linked_buff_id: 随所属mark一同消失（「観察」と同時に解除される）
            # unremovable: 不可驱散（「回復リンクは解除不可」）
            # source_death_remove: 付与者死亡時消失（「付与者が倒れると解除される」）
            if flags.get('linked_buff_id'):
                aura.linked_buff_id = flags['linked_buff_id']
            if flags.get('unremovable'):
                aura.unremovable = True
            if flags.get('source_death_remove'):
                aura.source_death_remove = True
            self.aura_service.add_aura(target, aura)
            applied_targets.append(target.name)
            applied_auras.append({
                "target_id": target.unit_id,
                "target": target.name,
                "effect": "回復リンク",
                "source_id": caster.unit_id,
                "source": caster.name,
                "duration": duration,
                "dur_type": duration_type,
                "transfer_pct": transfer_pct,
            })
            _log.info("[HEAL_LINK] %s -> %s: applied heal_link (transfer=%.0f%%, linked_to=%s, dur=%d, dur_type=%s)",
                      caster.name, target.name, transfer_pct, caster.name, duration, duration_type)

        return {
            "effect_type": "heal_link",
            "targets": applied_targets,
            "auras": applied_auras,
            "transfer_pct": transfer_pct,
            "duration": duration,
            "duration_type": duration_type,
        }

    def _apply_hp_ratio_damage(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        if not self.damage_service or not self.target_service:
            return None

        flags = getattr(effect, 'flags', {}) or {}
        value_source = getattr(effect, 'value_source', None)
        dmg_pct = effect.value or 100

        # damage_cap_atk_pct: 伤害上限为ATK的指定百分比（固定值）
        # damage_cap_atk_pct_tag: 伤害上限为ATK的指定百分比（按等级tag解析）
        cap_atk_pct = flags.get('damage_cap_atk_pct', 0)
        cap_atk_pct_tag = flags.get('damage_cap_atk_pct_tag', None)
        if cap_atk_pct_tag:
            resolved_cap = self._resolve_tag_value_for_caster(caster, effect, cap_atk_pct_tag)
            if resolved_cap is not None:
                cap_atk_pct = resolved_cap
                _log.info("[HP_RATIO_DMG] %s: damage_cap_atk_pct_tag='%s' resolved=%.1f",
                          caster.name, cap_atk_pct_tag, cap_atk_pct)

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()

        # 优先使用mark条件匹配的所有目标（如target_has_mark条件记录的目标列表）
        if (hasattr(self, '_mark_condition_targets') and self._mark_condition_targets
                and effect.target_type in ("enemy_single",)):
            targets = [t for t in self._mark_condition_targets if t.is_alive]
            _log.info("[HP_RATIO_DMG] %s: using _mark_condition_targets=%s",
                      caster.name, [t.name for t in targets])
        elif (hasattr(self, '_mark_condition_target') and self._mark_condition_target
                and effect.target_type in ("enemy_single",)):
            targets = [self._mark_condition_target]
            _log.info("[HP_RATIO_DMG] %s: using _mark_condition_target=%s",
                      caster.name, self._mark_condition_target.name)
        elif (hasattr(self, '_block_damage_targets') and self._block_damage_targets
                and effect.target_type in self._block_damage_targets):
            # 使用block预填的目标（如target_has_mark条件预填的攻击目标）
            targets = [t for t in self._block_damage_targets[effect.target_type] if t.is_alive]
            _log.info("[HP_RATIO_DMG] %s: using _block_damage_targets[%s]=%s",
                      caster.name, effect.target_type, [t.name for t in targets])
        elif getattr(effect, 'target_identifier', None) == "primary_target" and getattr(self, '_primary_target', None):
            # on_hp_below等触发器：primary_target为触发HP阈值的敌方单位
            primary = self._primary_target
            if primary and primary.is_alive:
                targets = [primary]
                _log.info("[HP_RATIO_DMG] %s: using primary_target=%s",
                          caster.name, primary.name)
            else:
                targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
        else:
            targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        total_damage = 0
        # Shield absorption total: the base-value convention for damage-dealt conversion effects is "HP loss + shield absorption" (same as _apply_damage)
        total_shield_absorbed = 0
        targets_hit = []
        # BEFORE_ENEMY_AS_ATTACK / BEFORE_ANY_ATTACKED / BEFORE_AS_ATTACKED 三时机PS触发
        # （与 _apply_damage 一致：hp_ratio_damage 同样是一次攻击，被攻击反应PS
        #   必须在伤害结算前触发/施加，如 120155 被 230499 鉄壁の母娘 格挡）
        self._apply_damage_fire_before_attack_triggers(caster, targets, battlefield)
        # 准备per-target附魔处理：收集ENCHANT_DAMAGE/ADD_DAMAGE/SUB_UNIT/carried_debuff buffs
        # 并初始化 _per_target_enchant_cache（_apply_block_enchant_damage 读取此缓存）
        _sub_unit_buffs, _add_damage_buffs, _enchant_buffs, _carried_debuff_buffs = \
            self._prepare_enchant_buffs_for_damage_effect(caster)
        # 捕获原始主目标（hp_ratio_damage 也需设置，供后续 block 的 damage_link self_and_primary_target 使用，如 110071）
        if getattr(self, '_original_primary_target', None) is None and targets:
            self._original_primary_target = targets[0]
            _log.info("[ORIGINAL_PRIMARY] %s: captured original primary target = %s (hp_ratio_damage)",
                      caster.name, targets[0].name)
        for target in targets:
            if not target.is_alive:
                continue

            # per-target condition check (如120162 後列追加ダメージ的 target_is_back_row 条件)
            effect_condition = getattr(effect, 'condition', None)
            if effect_condition and isinstance(effect_condition, dict):
                cond_type = effect_condition.get('type', '')
                if cond_type == 'target_is_back_row':
                    if not self.target_service._is_back_row(target):
                        _log.info("[HP_RATIO_DMG] %s -> %s: SKIPPED (target_is_back_row condition not met)",
                                  caster.name, target.name)
                        continue

            # 根据value_source确定基础值
            calc_detail = {"value_source": value_source or "consumed_hp", "dmg_pct": dmg_pct}
            # ATK上限延迟应用（pending_cap）：实战验证顺序为 阈值减伤 → cap，
            # 若先cap后减伤，减伤作用在被cap削小的值上导致伤害偏低（如120155 期望61999实际37079）
            pending_cap = None
            # 应用受击方增减伤乘区（received_mult），公式: min(raw * received_mult, cap)
            damage_received_mult = self.damage_service._get_damage_received_multiplier(target, attacker=caster)
            calc_detail["received_mult"] = damage_received_mult
            _log.info("[HP_RATIO_DMG] %s -> %s: received_mult=%.4f", caster.name, target.name, damage_received_mult)
            if value_source == "target_lost_hp":
                # 基于目标已损HP（max_hp - current_hp）
                base_value = target.max_hp - target.current_hp
                raw_power = base_value * dmg_pct / 100.0 * damage_received_mult
                calc_detail["base_value"] = base_value
                calc_detail["raw_power"] = raw_power
                # 计算ATK上限（延迟应用：在阈值减伤之后，见循环开头pending_cap说明）
                if cap_atk_pct > 0:
                    effective_atk = self.damage_service._calculate_final_stat(caster, "attack")
                    cap = effective_atk * cap_atk_pct / 100.0
                    pending_cap = cap
                    calc_detail["cap"] = cap
                    calc_detail["effective_atk"] = effective_atk
                    calc_detail["cap_atk_pct"] = cap_atk_pct
                    _log.info("[HP_RATIO_DMG] %s -> %s: target_lost_hp=%d dmg_pct=%.0f raw=%.1f cap=%.1f(ATK*%d%%)",
                              caster.name, target.name, base_value, dmg_pct, raw_power, cap, cap_atk_pct)
                else:
                    _log.info("[HP_RATIO_DMG] %s -> %s: target_lost_hp=%d dmg_pct=%.0f raw_power=%.1f",
                              caster.name, target.name, base_value, dmg_pct, raw_power)
            elif value_source == "target_current_hp":
                # 基于目标当前HP
                base_value = target.current_hp
                raw_power = base_value * dmg_pct / 100.0 * damage_received_mult
                calc_detail["base_value"] = base_value
                calc_detail["raw_power"] = raw_power
                # 计算ATK上限（延迟应用：在阈值减伤之后，见循环开头pending_cap说明）
                if cap_atk_pct > 0:
                    effective_atk = self.damage_service._calculate_final_stat(caster, "attack")
                    cap = effective_atk * cap_atk_pct / 100.0
                    pending_cap = cap
                    calc_detail["cap"] = cap
                    calc_detail["effective_atk"] = effective_atk
                    calc_detail["cap_atk_pct"] = cap_atk_pct
                    _log.info("[HP_RATIO_DMG] %s -> %s: target_current_hp=%d dmg_pct=%.0f raw=%.1f cap=%.1f(ATK*%d%%)",
                              caster.name, target.name, base_value, dmg_pct, raw_power, cap, cap_atk_pct)
                else:
                    _log.info("[HP_RATIO_DMG] %s -> %s: target_current_hp=%d dmg_pct=%.0f raw_power=%.1f",
                              caster.name, target.name, base_value, dmg_pct, raw_power)
            elif value_source == "caster_current_hp":
                # 基于施法者当前HP（如技能110053 RAY OF HERO）
                base_value = caster.current_hp
                raw_power = base_value * dmg_pct / 100.0 * damage_received_mult
                calc_detail["base_value"] = base_value
                calc_detail["raw_power"] = raw_power
                # 计算ATK上限（延迟应用：在阈值减伤之后，见循环开头pending_cap说明）
                if cap_atk_pct > 0:
                    effective_atk = self.damage_service._calculate_final_stat(caster, "attack")
                    cap = effective_atk * cap_atk_pct / 100.0
                    pending_cap = cap
                    calc_detail["cap"] = cap
                    calc_detail["effective_atk"] = effective_atk
                    calc_detail["cap_atk_pct"] = cap_atk_pct
                    _log.info("[HP_RATIO_DMG] %s -> %s: caster_current_hp=%d dmg_pct=%.0f raw=%.1f cap=%.1f(ATK*%d%%)",
                              caster.name, target.name, base_value, dmg_pct, raw_power, cap, cap_atk_pct)
                else:
                    _log.info("[HP_RATIO_DMG] %s -> %s: caster_current_hp=%d dmg_pct=%.0f raw_power=%.1f",
                              caster.name, target.name, base_value, dmg_pct, raw_power)
            else:
                # 原有逻辑：基于自身消耗的HP
                consumed = getattr(self, '_hp_consumed', 0)
                raw_power = consumed * dmg_pct / 100.0 * damage_received_mult
                calc_detail["base_value"] = consumed
                calc_detail["raw_power"] = raw_power
                _log.info("[HP_RATIO_DMG] %s: consumed=%d dmg_pct=%.0f raw_power=%.1f",
                          caster.name, consumed, dmg_pct, raw_power)

            hp_before = target.current_hp
            actual_damage = int(raw_power)
            # guard减伤：受格挡(Guard)乘区影响（与damage/damage_special路径一致：
            # guard在阈值减伤之前应用，参考damage_service step6_guard_mult）
            guard_mult = self.damage_service._get_guard_multiplier(target)
            if guard_mult != 1.0:
                _orig_guard = actual_damage
                actual_damage = max(1, int(actual_damage * guard_mult))
                calc_detail["guard_mult"] = guard_mult
                _log.info("[HP_RATIO_DMG] %s -> %s: guard_mult=%.4f, damage %d -> %d",
                          caster.name, target.name, guard_mult, _orig_guard, actual_damage)
            # dmg_taken_down_threshold: HP阈值减伤 buff（与damage路径 calculate_damage 一致）
            # 若单次伤害 > threshold (current_hp × threshold_pct%) 则整个伤害按 value% 减免
            # 仅在减伤实际生效时消耗hit_limited（实战验证：低于阈值未减伤不消耗次数）
            _dtd_reduced_ids = set()
            for _dtd_buff in target.buffs:
                if _dtd_buff.effect_type != "dmg_taken_down_threshold":
                    continue
                # hit_limited>0: 次数消耗型(130160)；hit_limited<=0: 时限型(130171)不消耗次数
                _thr_pct = getattr(_dtd_buff, 'threshold_pct', 0) or 0
                _thr_base = getattr(_dtd_buff, 'threshold_base', 'current_hp') or 'current_hp'
                if _thr_base == 'max_hp':
                    _threshold = target.max_hp * _thr_pct / 100.0
                else:
                    _threshold = hp_before * _thr_pct / 100.0
                _reduction_val = self.damage_service._normalize_buff_value(_dtd_buff)
                if actual_damage > _threshold and _threshold > 0:
                    _orig_dtd = actual_damage
                    actual_damage = max(1, int(actual_damage * (1.0 - _reduction_val)))
                    if getattr(_dtd_buff, 'hit_limited', 0) > 0:
                        _dtd_reduced_ids.add(_dtd_buff.buff_id)
                    _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: dmg %d -> %d (threshold=%.0f, reduction=%.1f%%)",
                              target.name, _orig_dtd, actual_damage, _threshold, _reduction_val * 100)
                else:
                    _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: dmg %d <= threshold %.0f, no reduction",
                              target.name, actual_damage, _threshold)
            # 应用ATK上限（在阈值减伤之后，实战验证顺序：减伤 → cap）
            if pending_cap is not None and actual_damage > pending_cap:
                actual_damage = int(pending_cap)
                _log.info("[HP_RATIO_DMG] %s -> %s: ATK cap applied after threshold reduction: %d (cap=%.1f)",
                          caster.name, target.name, actual_damage, pending_cap)
            # 混乱减免（仅减免，不应用代理数值——代理数值仅在ATK-DEF模式适用）
            if getattr(caster, 'is_confused', False):
                confusion_buff = self.damage_service._get_confusion_buff(caster) if self.damage_service else None
                if confusion_buff and confusion_buff.confusion_dmg_reduction > 0:
                    orig_actual = actual_damage
                    actual_damage = max(1, int(actual_damage * (1 - confusion_buff.confusion_dmg_reduction / 100.0)))
                    _log.info("[HP_RATIO_DMG] CONFUSION reduction: %d -> %d (-%.1f%%)",
                              orig_actual, actual_damage, confusion_buff.confusion_dmg_reduction)
            # 护盾吸收（与普通damage一致：en_shield/physical_shield → shield → sub_unit_hp）
            # hp_ratio_damage默认可被盾吸收，ignore_shield控制穿盾比例
            shield_absorbed = 0
            shield_penetration = 0
            if getattr(effect, 'ignore_shield', 0):
                shield_penetration = min(effect.ignore_shield / 100.0, 1.0)

            direct_damage = int(actual_damage * shield_penetration)
            shield_portion = actual_damage - direct_damage

            if shield_penetration < 1.0:
                caster_char_type = getattr(caster, 'character_type', 1)
                is_en_damage = (caster_char_type == 2)

                if is_en_damage and target.en_shield > 0:
                    if shield_portion <= target.en_shield:
                        shield_absorbed += shield_portion
                        target.en_shield -= shield_portion
                        shield_portion = 0
                    else:
                        shield_absorbed += target.en_shield
                        shield_portion -= target.en_shield
                        target.en_shield = 0

                if not is_en_damage and shield_portion > 0 and target.physical_shield > 0:
                    if shield_portion <= target.physical_shield:
                        shield_absorbed += shield_portion
                        target.physical_shield -= shield_portion
                        shield_portion = 0
                    else:
                        shield_absorbed += target.physical_shield
                        shield_portion -= target.physical_shield
                        target.physical_shield = 0

                if shield_portion > 0 and target.shield > 0:
                    _layer_gen_before = target.shield
                    if shield_portion <= target.shield:
                        shield_absorbed += shield_portion
                        target.shield -= shield_portion
                        shield_portion = 0
                    else:
                        shield_absorbed += target.shield
                        shield_portion -= target.shield
                        target.shield = 0
                    self._deduct_shield_layer_amount(target, _layer_gen_before - target.shield)

                # Sub-unit HP absorption
                if shield_portion > 0:
                    sub_unit_buffs = [b for b in target.buffs if b.effect_type == SkillEffectType.SUB_UNIT.value and b.sub_unit_hp > 0]
                    for sub_buff in sub_unit_buffs:
                        if shield_portion <= 0:
                            break
                        if shield_portion <= sub_buff.sub_unit_hp:
                            sub_buff.sub_unit_hp -= shield_portion
                            shield_absorbed += shield_portion
                            shield_portion = 0
                        else:
                            shield_absorbed += sub_buff.sub_unit_hp
                            shield_portion -= sub_buff.sub_unit_hp
                            sub_buff.sub_unit_hp = 0
                        if sub_buff.sub_unit_hp <= 0:
                            target.buffs = [b for b in target.buffs if b.buff_id != sub_buff.buff_id]
                            self.aura_service._cascade_linked_sub_unit_expiry(
                                sub_buff, target, battlefield.get_all_units())

            hp_damage = shield_portion + direct_damage
            # 非闪避命中最低1点伤害，可作用于护盾或HP
            if hp_damage <= 0 and actual_damage > 0:
                min_absorbed = False
                if shield_penetration < 1.0:
                    caster_char_type = getattr(caster, 'character_type', 1)
                    is_en_damage = (caster_char_type == 2)
                    if is_en_damage and target.en_shield > 0:
                        target.en_shield -= 1
                        shield_absorbed += 1
                        min_absorbed = True
                    elif not is_en_damage and target.physical_shield > 0:
                        target.physical_shield -= 1
                        shield_absorbed += 1
                        min_absorbed = True
                    elif target.shield > 0:
                        target.shield -= 1
                        shield_absorbed += 1
                        min_absorbed = True
                        self._deduct_shield_layer_amount(target, 1)
                    if not min_absorbed:
                        sub_unit_buffs_min = [b for b in target.buffs
                                              if b.effect_type == SkillEffectType.SUB_UNIT.value and b.sub_unit_hp > 0]
                        if sub_unit_buffs_min:
                            sub_buff_min = sub_unit_buffs_min[0]
                            sub_buff_min.sub_unit_hp -= 1
                            shield_absorbed += 1
                            min_absorbed = True
                            if sub_buff_min.sub_unit_hp <= 0:
                                target.buffs = [b for b in target.buffs if b.buff_id != sub_buff_min.buff_id]
                                self.aura_service._cascade_linked_sub_unit_expiry(
                                    sub_buff_min, target, battlefield.get_all_units())
                if not min_absorbed:
                    hp_damage = 1

            target.current_hp = max(0, target.current_hp - hp_damage)
            # 累计伤害计数：仅记录HP部分（不含盾吸收）
            hp_loss = hp_before - target.current_hp
            if hp_loss > 0:
                target.cumulative_hp_damage += hp_loss
                # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                target._damage_taken_in_action = getattr(target, '_damage_taken_in_action', 0) + hp_loss
                self._per_hit_hp_losses.setdefault(target.unit_id, []).append(hp_loss)
            total_shield_absorbed += shield_absorbed
            # 最近受到的伤害：包括被盾吸收的部分（用于反撃系PS）
            received_total = hp_loss + shield_absorbed
            if received_total > 0:
                target.last_received_damage += received_total
            total_damage += hp_damage
            caster.damage_dealt_total += hp_damage
            target.damage_taken_total += hp_damage

            # 计分追踪：记录HP比例伤害（hp_damage含溢出，全部计入得分）
            _scoring_tracker = getattr(battlefield, 'scoring_tracker', None)
            if _scoring_tracker is not None:
                _caster_side = "ally" if caster.side.value == "ally" else "enemy"
                _target_side = "ally" if target.side.value == "ally" else "enemy"
                _overflow = max(0, hp_damage - hp_before)
                _scoring_tracker.record_damage(
                    source_id=caster.unit_id, source_name=caster.name, source_side=_caster_side,
                    target_id=target.unit_id, target_name=target.name, target_side=_target_side,
                    actual_damage=hp_damage, shield_absorbed=shield_absorbed,
                    overflow=_overflow if _target_side == "enemy" else 0,
                )

            # RDPS 归因：HP比例伤害
            rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
            if rdps_tracker is not None and hp_damage > 0:
                rdps_tracker.record_damage_with_attribution(
                    caster=caster, target=target, actual_damage=hp_damage,
                    damage_type="hp_ratio", calc_detail=calc_detail,
                    battlefield=battlefield, damage_service=self.damage_service,
                )

            # dmg_taken_down_threshold buff hit_limited 消耗（与damage路径一致：
            # 仅在减伤实际生效的受击消耗1次，实战验证：低于阈值未减伤不消耗次数）
            _dtd_expired = []
            for _dtd_b in target.buffs:
                if _dtd_b.effect_type != "dmg_taken_down_threshold":
                    continue
                if getattr(_dtd_b, 'hit_limited', 0) <= 0:
                    continue
                if _dtd_b.buff_id not in _dtd_reduced_ids:
                    continue
                _dtd_b.hit_limited -= 1
                _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: hit_limited %d->%d (hp_ratio_damage)",
                          target.name, _dtd_b.hit_limited + 1, _dtd_b.hit_limited)
                if _dtd_b.hit_limited <= 0:
                    _dtd_expired.append(_dtd_b.buff_id)
            if _dtd_expired:
                target.buffs = [b for b in target.buffs if b.buff_id not in _dtd_expired]
                _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: %d buff(s) expired (hit_limited reached 0)",
                          target.name, len(_dtd_expired))

            targets_hit.append({
                "target": target.name,
                "target_id": target.unit_id,
                "hp_before": hp_before,
                "hp_after": target.current_hp,
                "damage": actual_damage,
                "actual_damage": hp_damage,
                "shield_absorbed": shield_absorbed,
                "crit": False,
                "hits": [hp_damage],
                "calc_detail": calc_detail,
            })
            # per-target附魔处理（hp_ratio路径：crit固定False无hit_crits字段，force_crit将为False）
            self._process_enchant_damage_for_target(
                caster, targets_hit[-1], battlefield,
                _sub_unit_buffs, _add_damage_buffs,
                _enchant_buffs, _carried_debuff_buffs)

            shield_info = f" [shield={shield_absorbed}]" if shield_absorbed > 0 else ""
            dead_mark = " 💀DEAD" if target.current_hp <= 0 else ""
            _log.info("[HP_RATIO_DMG] %s -> %s: hp %d→%d (-%d)%s%s",
                      caster.name, target.name, hp_before, target.current_hp, hp_damage,
                      shield_info, dead_mark)

            if target.current_hp <= 0:
                self._register_pending_death(target)
                _log.info("[HP_RATIO_DMG] %s: death deferred for %s", caster.name, target.name)

        # per-target附魔处理结束后，统一消耗hit_limited（1次攻击=1次消耗，而非1个目标=1次消耗）
        self._finalize_enchant_buffs_after_damage_effect(
            caster, _add_damage_buffs, _enchant_buffs, _carried_debuff_buffs)

        # damage_link 转送（hp_ratio_damage 也应触发链接，与常规伤害一致）
        # is_en_attack: 若 flags 未显式配置，则根据 caster.character_type 推断
        _link_flags = dict(flags)
        _link_flags.setdefault('is_en_attack', getattr(caster, 'character_type', 1) == 2)
        total_damage, damage_link_transfers = self._apply_damage_process_damage_links(
            caster, _link_flags, targets_hit, battlefield, total_damage)

        # 与ダメージ系转化基数 = HP损失 + 盾/子单位吸收（打在盾上的伤害也计入）
        self._most_recent_damage += total_damage + total_shield_absorbed
        if value_source != "target_lost_hp":
            self._hp_consumed = 0

        return {
            "effect_type": "hp_ratio_damage",
            "targets": targets_hit,
            "total_damage": total_damage,
            "damage": total_damage,
            "damage_link_transfers": damage_link_transfers,
            "caster_hp": caster.current_hp,
            "caster_max_hp": caster.max_hp,
        }

    def _apply_damage_special(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        if not self.target_service:
            return None

        flags = getattr(effect, 'flags', {}) or {}
        apply_guard = flags.get('apply_guard', False)
        can_evade = flags.get('can_evade', False)
        apply_shield = flags.get('apply_shield', False)

        value_source = getattr(effect, 'value_source', None)
        dmg_pct = effect.value or 0

        if value_source == "self_max_hp":
            effective_max_hp = self.damage_service._calculate_final_stat(caster, "max_hp")
            raw_damage = int(float(effective_max_hp) * dmg_pct / 100.0)
            effective_value = effective_max_hp
        elif value_source == "self_current_hp":
            raw_damage = int(float(caster.current_hp) * dmg_pct / 100.0)
            effective_value = caster.current_hp
        elif value_source == "consume_hp":
            # 基于本技能consume_hp消费的HP量（如AS1 120121 風紀を守る一撃）
            consumed = getattr(self, '_hp_consumed', 0)
            raw_damage = int(float(consumed) * dmg_pct / 100.0)
            effective_value = consumed
        else:
            effective_atk = self.damage_service._calculate_final_stat(caster, "attack")
            raw_damage = int(float(effective_atk) * dmg_pct / 100.0)
            effective_value = effective_atk

        _log.info("[DAMAGE_SPECIAL] %s: value_source=%s dmg_pct=%.0f raw_damage=%d flags=%s",
                  caster.name, value_source, dmg_pct, raw_damage, flags)

        target_skill_obj = type('obj', (object,), {
            'display_target_type': self._resolve_target_type(effect.target_type),
            'display_target_range': self._resolve_target_range(effect.target_type),
            'display_target_priority': None,
            'target_type_name': effect.target_type,
        })()

        targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)

        # BEFORE_ENEMY_AS_ATTACK / BEFORE_ANY_ATTACKED / BEFORE_AS_ATTACKED 三时机PS触发
        # （damage_special 同样是一次攻击，被攻击反应PS 必须在伤害结算前触发，与 _apply_damage 一致）
        self._apply_damage_fire_before_attack_triggers(caster, targets, battlefield)

        total_damage = 0
        targets_hit = []
        # 准备per-target附魔处理：收集ENCHANT_DAMAGE/ADD_DAMAGE/SUB_UNIT/carried_debuff buffs
        # 并初始化 _per_target_enchant_cache（_apply_block_enchant_damage 读取此缓存）
        _sub_unit_buffs, _add_damage_buffs, _enchant_buffs, _carried_debuff_buffs = \
            self._prepare_enchant_buffs_for_damage_effect(caster)
        for target in targets:
            if not target.is_alive:
                continue

            current_raw = raw_damage

            # 混乱减免（仅减免，代理数值仅适用于ATK-DEF模式，damage_special不应用代理）
            if getattr(caster, 'is_confused', False):
                confusion_buff = self.damage_service._get_confusion_buff(caster) if self.damage_service else None
                if confusion_buff and confusion_buff.confusion_dmg_reduction > 0:
                    orig_raw = current_raw
                    current_raw = max(1, int(current_raw * (1 - confusion_buff.confusion_dmg_reduction / 100.0)))
                    _log.info("[DAMAGE_SPECIAL] CONFUSION reduction: %d -> %d (-%.1f%%)",
                              orig_raw, current_raw, confusion_buff.confusion_dmg_reduction)

            # evade check: 可被闪避
            evaded = False
            if can_evade:
                evade_buffs = [b for b in target.buffs if b.effect_type == SkillEffectType.EVADE.value and b.hit_limited > 0]
                if evade_buffs and not getattr(target, 'is_charging', False):
                    # 必中效果优先
                    sure_hit_buffs = [b for b in caster.buffs if b.effect_type == SkillEffectType.SURE_HIT.value]
                    if sure_hit_buffs:
                        _log.info("[DAMAGE_SPECIAL] %s has sure_hit, %s's evade NOT triggered",
                                  caster.name, target.name)
                    else:
                        ev_buff = evade_buffs[0]
                        ev_buff.hit_limited -= 1
                        _log.info("[DAMAGE_SPECIAL] %s evades damage_special from %s! hit_limited=%d",
                                  target.name, caster.name, ev_buff.hit_limited)
                        if ev_buff.hit_limited <= 0:
                            target.buffs = [b for b in target.buffs if b.buff_id != ev_buff.buff_id]
                            _log.info("[DAMAGE_SPECIAL] %s: Evade buff EXPIRED", target.name)
                        evaded = True
                        # 技能级别闪避：同一技能内后续所有debuff效果也全部跳过
                        if not hasattr(self, '_skill_evaded_targets'):
                            self._skill_evaded_targets = set()
                        self._skill_evaded_targets.add(target.unit_id)

            if evaded:
                targets_hit.append({
                    "target": target.name,
                    "target_id": target.unit_id,
                    "hp_before": target.current_hp,
                    "hp_after": target.current_hp,
                    "damage": 0,
                    "actual_damage": 0,
                    "shield_absorbed": 0,
                    "crit": False,
                    "evaded": True,
                })
                # per-target附魔处理（evaded路径：fully_evaded=True时跳过sub_unit/add_damage/enchant；
                # carried_debuff使用自身is_alive检查，目标仍存活故会执行）
                self._process_enchant_damage_for_target(
                    caster, targets_hit[-1], battlefield,
                    _sub_unit_buffs, _add_damage_buffs,
                    _enchant_buffs, _carried_debuff_buffs)
                continue

            # guard reduction: 受guard效果影响
            if apply_guard:
                guard_mult = self.damage_service._get_guard_multiplier(target)
                current_raw = max(1, int(current_raw * guard_mult))
                _log.info("[DAMAGE_SPECIAL] %s: guard_mult=%.4f, damage after guard=%d",
                          target.name, guard_mult, current_raw)

            # shield absorption: 可被护盾吸收
            shield_absorbed = 0
            if apply_shield:
                remaining = current_raw
                caster_char_type = getattr(caster, 'character_type', 1)
                is_en_damage = (caster_char_type == 2)

                if is_en_damage and target.en_shield > 0:
                    absorbed = min(remaining, target.en_shield)
                    target.en_shield -= absorbed
                    shield_absorbed += absorbed
                    remaining -= absorbed
                elif not is_en_damage and target.physical_shield > 0:
                    absorbed = min(remaining, target.physical_shield)
                    target.physical_shield -= absorbed
                    shield_absorbed += absorbed
                    remaining -= absorbed

                if remaining > 0 and target.shield > 0:
                    absorbed = min(remaining, target.shield)
                    target.shield -= absorbed
                    shield_absorbed += absorbed
                    remaining -= absorbed
                    self._deduct_shield_layer_amount(target, absorbed)

                # Sub-unit absorption
                if remaining > 0:
                    sub_unit_buffs = [b for b in target.buffs if b.effect_type == SkillEffectType.SUB_UNIT.value and b.sub_unit_hp > 0]
                    for sub_buff in sub_unit_buffs:
                        if remaining <= 0:
                            break
                        absorbed = min(remaining, sub_buff.sub_unit_hp)
                        sub_buff.sub_unit_hp -= absorbed
                        shield_absorbed += absorbed
                        remaining -= absorbed
                        if sub_buff.sub_unit_hp <= 0:
                            target.buffs = [b for b in target.buffs if b.buff_id != sub_buff.buff_id]

                # 非闪避命中最低1点伤害，可作用于护盾或HP
                if remaining <= 0 and raw_damage > 0:
                    min_absorbed = False
                    caster_char_type = getattr(caster, 'character_type', 1)
                    is_en_damage = (caster_char_type == 2)
                    if is_en_damage and target.en_shield > 0:
                        target.en_shield -= 1
                        shield_absorbed += 1
                        min_absorbed = True
                    elif not is_en_damage and target.physical_shield > 0:
                        target.physical_shield -= 1
                        shield_absorbed += 1
                        min_absorbed = True
                    elif target.shield > 0:
                        target.shield -= 1
                        shield_absorbed += 1
                        min_absorbed = True
                        self._deduct_shield_layer_amount(target, 1)
                    if not min_absorbed:
                        remaining = 1

                current_raw = remaining

            hp_before = target.current_hp
            actual_dmg = current_raw
            overflow = max(0, actual_dmg - hp_before)
            target.current_hp = max(0, target.current_hp - actual_dmg)
            hp_loss = hp_before - target.current_hp
            if hp_loss > 0:
                target.cumulative_hp_damage += hp_loss
                # 130158 ヒートアップ・ラブ: 累计当次行动中受到的伤害
                target._damage_taken_in_action = getattr(target, '_damage_taken_in_action', 0) + hp_loss
                self._per_hit_hp_losses.setdefault(target.unit_id, []).append(hp_loss)
            total_damage += actual_dmg
            caster.damage_dealt_total += actual_dmg
            target.damage_taken_total += actual_dmg

            # 计分追踪：记录特殊伤害（actual_dmg含溢出，全部计入得分）
            _scoring_tracker = getattr(battlefield, 'scoring_tracker', None)
            if _scoring_tracker is not None:
                _caster_side = "ally" if caster.side.value == "ally" else "enemy"
                _target_side = "ally" if target.side.value == "ally" else "enemy"
                _scoring_tracker.record_damage(
                    source_id=caster.unit_id, source_name=caster.name, source_side=_caster_side,
                    target_id=target.unit_id, target_name=target.name, target_side=_target_side,
                    actual_damage=actual_dmg, shield_absorbed=shield_absorbed,
                    overflow=overflow if _target_side == "enemy" else 0,
                )

            # RDPS 归因：特殊伤害
            rdps_tracker = getattr(battlefield, 'rdps_tracker', None)
            if rdps_tracker is not None and actual_dmg > 0:
                special_calc_detail = {
                    "value_source": value_source or "",
                    "dmg_pct": dmg_pct,
                    "effective_value": effective_value,
                    "base_value": effective_value,
                }
                rdps_tracker.record_damage_with_attribution(
                    caster=caster, target=target, actual_damage=actual_dmg,
                    damage_type="special", calc_detail=special_calc_detail,
                    battlefield=battlefield, damage_service=self.damage_service,
                )

            targets_hit.append({
                "target": target.name,
                "target_id": target.unit_id,
                "hp_before": hp_before,
                "hp_after": target.current_hp,
                "damage": actual_dmg,
                "actual_damage": actual_dmg,
                "shield_absorbed": shield_absorbed,
                "crit": False,
                "evaded": False,
            })
            # per-target附魔处理（正常路径：crit固定False无hit_crits字段，force_crit将为False）
            self._process_enchant_damage_for_target(
                caster, targets_hit[-1], battlefield,
                _sub_unit_buffs, _add_damage_buffs,
                _enchant_buffs, _carried_debuff_buffs)
            _log.info("[DAMAGE_SPECIAL] %s -> %s: hp %d→%d (-%d, shield_absorbed=%d)",
                      caster.name, target.name, hp_before, target.current_hp, actual_dmg, shield_absorbed)
            if target.current_hp <= 0:
                self._register_pending_death(target)
                _log.info("[DAMAGE_SPECIAL] %s: death deferred for %s", caster.name, target.name)

        # per-target附魔处理结束后，统一消耗hit_limited（1次攻击=1次消耗，而非1个目标=1次消耗）
        self._finalize_enchant_buffs_after_damage_effect(
            caster, _add_damage_buffs, _enchant_buffs, _carried_debuff_buffs)

        # damage_link 转送（damage_special 也应触发链接，与常规伤害一致）
        _link_flags = dict(flags)
        _link_flags.setdefault('is_en_attack', getattr(caster, 'character_type', 1) == 2)
        total_damage, damage_link_transfers = self._apply_damage_process_damage_links(
            caster, _link_flags, targets_hit, battlefield, total_damage)

        return {
            "effect_type": "damage_special",
            "targets": targets_hit,
            "total_damage": total_damage,
            "damage": total_damage,
            "damage_link_transfers": damage_link_transfers,
            "caster_hp": caster.current_hp,
            "caster_max_hp": caster.max_hp,
        }

    def _apply_sub_unit(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """Apply a sub-unit buff to the target(s).

        Sub-unit is a buff that combines:
        1. Shield HP: absorbs damage on behalf of the holder
        2. Additional damage: adds N hits of damage when holder attacks
        3. Optional add_status_to_attack: applies a debuff to attack target when holder attacks

        The sub_unit_hp is based on caster's maxHP × percentage.
        The value field represents the additional damage percentage (ATK × value%).
        Supports target_count > 1 to apply sub_unit to multiple allies.
        """
        effect_flags = getattr(effect, 'flags', None) or {}
        hp_pct = effect_flags.get('sub_unit_hp_pct', 25.0)  # default 25% of maxHP
        atk_pct = effect.value or 0  # additional damage = ATK × atk_pct%
        target_count_limit = effect_flags.get('target_count', 1) or 1

        # add_status_to_attack: 子機追加伤害时同时施加debuff（如spd_down）
        add_status_info = effect_flags.get('add_status_to_attack', None)

        # Calculate sub-unit HP
        # sub_unit_hp_from_damage_pct: HP基于技能已造成的伤害（如100084 めるEX「願い星」
        # 「与えたダメージの125%分のHP」），优先于默认的 caster maxHP × hp_pct
        hp_from_damage_pct = effect_flags.get('sub_unit_hp_from_damage_pct', None)
        if hp_from_damage_pct:
            recent_dmg = getattr(self, '_most_recent_damage', 0)
            sub_unit_max_hp = max(1, int(recent_dmg * float(hp_from_damage_pct) / 100.0))
            _log.info("[SUB_UNIT] %s: sub_unit_hp_from_damage_pct=%s -> HP=%d (recent_damage=%d)",
                      caster.name, hp_from_damage_pct, sub_unit_max_hp, recent_dmg)
        else:
            effective_max_hp = self.damage_service._calculate_final_stat(caster, "max_hp")
            sub_unit_max_hp = int(effective_max_hp * hp_pct / 100.0)
        if sub_unit_max_hp <= 0:
            sub_unit_max_hp = 1

        # Determine targets (support multiple targets via target_count)
        if effect.target_type == "self":
            target_list = [caster]
        else:
            # 优先使用缓存的伤害目标（与def_up等效果共享目标）
            cached_targets = getattr(self, '_block_damage_targets', None)
            if cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
                target_list = list(cached_targets[effect.target_type])
                _log.info("[SUB_UNIT] %s: using cached targets (%d) for target_type=%s",
                          caster.name, len(target_list), effect.target_type)
            else:
                # target_count > 1时扩展目标范围（与_apply_aura一致）
                _su_resolved_range = self._resolve_target_range(effect.target_type)
                if target_count_limit > 1 and _su_resolved_range == 1:  # ONE_PAWN
                    from ...entities_v2.enums import DisplayTargetRange
                    _su_resolved_range = (DisplayTargetRange.TWO_PAWNS.value if target_count_limit == 2
                                          else DisplayTargetRange.ALL_PAWNS.value)
                selected = self.target_service.select_targets(
                    type('obj', (object,), {
                        'display_target_type': self._resolve_target_type(effect.target_type),
                        'display_target_range': _su_resolved_range,
                        'display_target_priority': self._current_skill_priority,
                        'target_type_name': effect.target_type,
                    })(),
                    caster, battlefield
                )
                target_list = selected or []

        # en_type_priority: 优先EN类型友方(自身以外) > 非EN类型友方(自身以外) > 自身
        # 必须对完整友方列表按距离排序后再筛EN/非EN，否则ONE_PAWN缩窄后会遗漏更远的EN友方
        if effect_flags.get('en_type_priority') and target_list:
            from src.entities_v2.enums import Side as _SideSu
            _ally_team = battlefield.friend_team if caster.side == _SideSu.ALLY else battlefield.enemy_team
            _others = [u for u in _ally_team if u.is_alive and u.unit_id != caster.unit_id]
            if _others:
                _others.sort(key=lambda u: self.target_service._get_sort_key(caster, u))
                _en_ordered = [u for u in _others if getattr(u, 'character_type', 0) == 2]
                _non_en_ordered = [u for u in _others if getattr(u, 'character_type', 0) != 2]
                _priority_list = _en_ordered + _non_en_ordered
                if _priority_list:
                    target_list = [_priority_list[0]]
                    _log.info("[SUB_UNIT] %s: en_type_priority -> %s (character_type=%d)",
                              caster.name, target_list[0].name, getattr(target_list[0], 'character_type', 0))
                else:
                    target_list = [caster]
                    _log.info("[SUB_UNIT] %s: en_type_priority fallback -> self", caster.name)
            else:
                target_list = [caster]
                _log.info("[SUB_UNIT] %s: en_type_priority fallback -> self (no other ally)", caster.name)

        # 应用display_target_range限制（如TWO_PAWNS=2体）
        if target_count_limit > 1 and len(target_list) > target_count_limit:
            target_list = target_list[:target_count_limit]

        # 过滤死亡目标
        target_list = [t for t in target_list if t.is_alive]
        if not target_list:
            _log.info("[SUB_UNIT] %s: no valid target for sub_unit", caster.name)
            return None

        # self_and_same_row_allies: 自身+同じ横一列の他の味方（如130165 Block2 Lv11+）
        # 筛选出与施法者同排（前排或后排）的存活友方（含自身）
        if effect.target_type == "self_and_same_row_allies" and self.target_service:
            caster_is_front = self.target_service._is_front_row(caster)
            target_list = [t for t in target_list
                            if self.target_service._is_front_row(t) == caster_is_front]
            _log.info("[SUB_UNIT] %s: self_and_same_row_allies filter (%s row) -> %s",
                      caster.name, "FRONT" if caster_is_front else "BACK",
                      [t.name for t in target_list])
            if not target_list:
                _log.info("[SUB_UNIT] %s: no same-row allies for self_and_same_row_allies", caster.name)
                return None

        # Determine duration
        dur_type = getattr(effect, 'duration_type', None) or "action"
        duration = getattr(effect, 'duration', None) or 1
        if dur_type == "action":
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
        elif dur_type == "turn":
            timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value
        else:
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value

        import uuid
        sub_unit_name = effect_flags.get('sub_unit_name', 'SubUnit')
        caster_atk_snapshot = self.damage_service._calculate_final_stat(caster, "attack")
        # rdps基线快照：付与瞬间排除我方来源ATK buff的攻击力（子单位伤害归因用）
        _rdps_tr_snap = getattr(battlefield, 'rdps_tracker', None)
        caster_atk_snapshot_baseline = (_rdps_tr_snap.compute_ally_excluded_stat(caster, "attack")
                                        if _rdps_tr_snap is not None else caster_atk_snapshot)
        _log.info("[SUB_UNIT_CREATE] %s: base_atk=%d, final_atk(snapshot)=%d (buffs=%d, atk_up=%d)",
                  caster.name, getattr(caster, 'attack', 0), caster_atk_snapshot,
                  len(caster.buffs),
                  sum(1 for b in caster.buffs
                      if b.effect_type == SkillEffectType.STATUS_ATTACK.value))

        # 解析add_status_to_attack中的value_tag为实际数值
        if add_status_info and add_status_info.get('value_tag'):
            _skill_id = self._current_skill_id
            _skill_level = caster.skill_levels.get(_skill_id, 1)
            _skill_meta = self.data_loader.get_skill_by_id(_skill_id)
            if _skill_meta:
                try:
                    _tag_values = self._resolver._resolve_template_tags(_skill_meta, _skill_level)
                    _resolved_val = _tag_values.get(add_status_info['value_tag'])
                    if _resolved_val is not None:
                        add_status_info = dict(add_status_info)  # copy to avoid mutating original
                        add_status_info['value'] = float(_resolved_val)
                        add_status_info.pop('value_tag', None)
                        _log.info("[SUB_UNIT] %s: resolved add_status_to_attack value_tag '%s' -> %.1f (Lv%d)",
                                  caster.name, add_status_info.get('value'), _skill_level)
                except Exception as _e:
                    _log.warning("[SUB_UNIT] %s: failed to resolve value_tag '%s': %s",
                                caster.name, add_status_info.get('value_tag'), _e)

        # apply_count: 对每个目标应用N个独立实例（如PS1/PS2的カムラッド×3）
        apply_count = int(effect_flags.get('apply_count', 1) or 1)
        if apply_count < 1:
            apply_count = 1

        # [GAME_BUG_SIMULATION] 技能「装いを新たに」(110050) 子機Ⅱ跨目标联动失效
        # 游戏内bug: 多个子機Ⅱ的持续时间仅看最先失效的单位，一方失效时另一方同时失效
        # 通过shared link_group_id将本次技能创建的所有子機Ⅱ关联，任一失效时级联移除其余
        # 原实现路径（无linked_expiry flag）保持不变，link_group_id为空字符串不影响原有逻辑
        linked_expiry = bool(effect_flags.get('linked_expiry', False))
        link_group_id = f"linked_subunit_{uuid.uuid4().hex[:8]}" if linked_expiry else ""

        # sub_unit_target_debuffs: 子单位创建后施加给持有者的debuff（如atk_down/dmg_taken_up）
        # 重要: debuff在sub_unit创建后施加，确保sub_unit的快照攻击力是减攻前的值
        # 参考 角色140302 リディア・エルドリッジ おたすけさんぽ・イン・サマー
        holder_debuffs_config = effect_flags.get('sub_unit_target_debuffs', [])
        processed_holder_debuffs = []
        for hd in holder_debuffs_config:
            hd_etype = hd.get('effect_type', '')
            hd_value = hd.get('value')
            hd_value_tag = hd.get('value_tag')
            # 解析value_tag（如"dmg"）为实际数值
            if hd_value is None and hd_value_tag:
                hd_value = self._resolve_tag_value_for_caster(caster, effect, hd_value_tag)
                _log.info("[SUB_UNIT] %s: resolved holder_debuff value_tag '%s' -> %.1f",
                          caster.name, hd_value_tag, hd_value or 0)
            # value=0时跳过该debuff（如Lv15 dmg%=0）
            if hd_value is None or hd_value == 0:
                _log.info("[SUB_UNIT] %s: skip holder_debuff %s (value=%s)",
                          caster.name, hd_etype, hd_value)
                continue
            hd_flags = hd.get('flags', {}) or {}
            hd_mapped = _JSON_EFFECT_TO_ENUM.get(hd_etype, hd_etype)
            hd_duration = hd.get('duration', -1)
            # 永续(duration=-1)使用TARGET_MANEUVER_END，与_apply_aura的默认action timing一致
            hd_timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
            hd_value_type = hd_flags.get('value_type', 'percent')
            hd_resolved_value_tag = 0 if hd_value_type == 'percent' else 1
            processed_holder_debuffs.append({
                'effect_type': hd_mapped,
                'value': float(hd_value),
                'duration': hd_duration,
                'timing': hd_timing,
                'value_tag': hd_resolved_value_tag,
                'is_stackable': hd_flags.get('stackable', False),
                'original_etype': hd_etype,
            })

        applied_targets = []
        for target in target_list:
            for _ in range(apply_count):
                buff_id = f"{caster.unit_id}_SubUnit_{target.unit_id}_{uuid.uuid4().hex[:8]}"

                # 构造hit_limited_flags存储add_status_to_attack信息
                hlf = {}
                if add_status_info:
                    hlf['add_status_to_attack'] = add_status_info

                sub_unit_buff = BuffState(
                    buff_id=buff_id,
                    name=sub_unit_name,
                    effect_type=SkillEffectType.SUB_UNIT.value,
                    value=atk_pct,
                    duration=duration,
                    timing_type=timing,
                    source_unit_id=caster.unit_id,
                    source_skill_id=self._current_skill_id,
                    caster_attack=caster_atk_snapshot,
                    caster_attack_baseline=caster_atk_snapshot_baseline,
                    is_debuff=False,
                    is_stackable=True,  # SubUnit can coexist as multiple instances
                    sub_unit_hp=sub_unit_max_hp,
                    sub_unit_max_hp=sub_unit_max_hp,
                    hit_limited_flags=hlf,
                    sub_unit_link_group=link_group_id,
                )

                self.aura_service.add_aura(target, sub_unit_buff)
                self._newly_created_sub_unit_ids.add(buff_id)
                _log.info("[SUB_UNIT] %s -> %s: sub_unit '%s' applied, HP=%d/%d, atk_dmg=%.1f%%, dur=%d(%s), buff_id=%s, add_status=%s",
                          caster.name, target.name, sub_unit_name,
                          sub_unit_max_hp, sub_unit_max_hp, atk_pct, duration, dur_type, buff_id,
                          add_status_info.get('status') if add_status_info else 'none')

                # 施加holder_debuffs（减攻/被伤害增加等，在sub_unit创建后施加）
                # 确保：先创建sub_unit（快照为减攻前攻击力），再施加减攻debuff
                for hd_info in processed_holder_debuffs:
                    hd_buff_id = f"{caster.unit_id}_HolderDebuff_{target.unit_id}_{uuid.uuid4().hex[:8]}"
                    hd_buff = BuffState(
                        buff_id=hd_buff_id,
                        name=hd_info['effect_type'],
                        effect_type=hd_info['effect_type'],
                        value=hd_info['value'],
                        duration=hd_info['duration'],
                        timing_type=hd_info['timing'],
                        source_unit_id=caster.unit_id,
                        source_skill_id=self._current_skill_id,
                        caster_attack=0,
                        is_debuff=True,
                        is_stackable=hd_info['is_stackable'],
                        value_tag=hd_info['value_tag'],
                    )
                    self.aura_service.add_aura(target, hd_buff)
                    _log.info("[SUB_UNIT] %s -> %s: holder_debuff %s applied, value=%.1f, dur=%d, stackable=%s",
                              caster.name, target.name, hd_info['original_etype'],
                              hd_info['value'], hd_info['duration'], hd_info['is_stackable'])
                # 每个独立 sub_unit 实例作为单独条目，叙事层按实例输出日志
                applied_targets.append({
                    "target": target.name,
                    "target_id": target.unit_id,
                    "sub_unit_name": sub_unit_name,
                    "sub_unit_hp": sub_unit_max_hp,
                    "sub_unit_max_hp": sub_unit_max_hp,
                    "atk_dmg_pct": atk_pct,
                    "duration": duration,
                    "dur_type": dur_type,
                })

        return {
            "effect_type": "sub_unit",
            "targets": applied_targets,
            "total_damage": 0,
        }

    def _apply_remove_shield(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """移除目标所有护盾buff和shield值（天崩等技能）"""
        rs_target_type = getattr(effect, 'target_type', 'enemy_single')
        if getattr(effect, 'target_identifier', None) == 'trigger_attacker':
            # 230381「裂ノ破盾」：自身被攻击前，移除实际来袭者的全部盾。
            # 不能用普通 enemy_single 重新选最近敌，否则来袭者不是最近敌时
            # 会清错人的盾并放过攻击者（C11）。
            _rs_attacker = getattr(self, '_trigger_attacker', None)
            if (_rs_attacker is not None and _rs_attacker.is_alive
                    and _rs_attacker.side != caster.side):
                targets = [_rs_attacker]
                _log.info("[REMOVE_SHIELD] %s: trigger_attacker -> %s",
                          caster.name, _rs_attacker.name)
            else:
                targets = []
                _log.info("[REMOVE_SHIELD] %s: trigger_attacker unavailable, no targets", caster.name)
        elif self.target_service:
            cached_targets = getattr(self, '_block_damage_targets', None)
            if cached_targets is not None and isinstance(cached_targets, dict) and rs_target_type in cached_targets:
                targets = list(cached_targets[rs_target_type])
            else:
                target_skill_obj = type('obj', (object,), {
                    'display_target_type': self._resolve_target_type(rs_target_type),
                    'display_target_range': self._resolve_target_range(rs_target_type),
                    'display_target_priority': None,
                    'target_type_name': rs_target_type,
                })()
                targets = self.target_service.select_targets(target_skill_obj, caster, battlefield)
        elif rs_target_type in ("self",):
            targets = [caster]
        else:
            targets = []
        removed_info = []
        for target in targets:
            if not target.is_alive:
                continue
            # 移除所有shield类型buff
            shield_buffs = [b for b in target.buffs
                           if b.effect_type in (SkillEffectType.SHIELD.value, "shield", "Shield")]
            removed_count = len(shield_buffs)
            removed_names = [getattr(b, 'name', b.effect_type) for b in shield_buffs]
            for b in shield_buffs:
                target.buffs.remove(b)
            # 清零shield值
            old_shield = target.shield
            old_physical = target.physical_shield
            old_en = target.en_shield
            target.shield = 0
            target.physical_shield = 0
            target.en_shield = 0
            _log.info("[REMOVE_SHIELD] %s: removed %d shield buffs, shield %d->0, physical_shield %d->0, en_shield %d->0",
                      target.name, removed_count, old_shield, old_physical, old_en)
            removed_info.append({
                "target_id": target.unit_id,
                "target_name": target.name,
                "removed_count": removed_count,
                "removed_names": removed_names,
            })
        return {"effect_type": "remove_shield", "targets": removed_info}

    def _apply_remove_sub_unit(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """移除目标所有sub_unit buff（如技能130136 PS1清除自身カムラッドⅠ/Ⅱ）"""
        rs_target_type = getattr(effect, 'target_type', 'self')
        if rs_target_type == "self":
            target_list = [caster]
        elif self.target_service:
            cached_targets = getattr(self, '_block_damage_targets', None)
            if cached_targets is not None and isinstance(cached_targets, dict) and rs_target_type in cached_targets:
                target_list = list(cached_targets[rs_target_type])
            else:
                target_skill_obj = type('obj', (object,), {
                    'display_target_type': self._resolve_target_type(rs_target_type),
                    'display_target_range': self._resolve_target_range(rs_target_type),
                    'display_target_priority': None,
                    'target_type_name': rs_target_type,
                })()
                target_list = self.target_service.select_targets(target_skill_obj, caster, battlefield)
        else:
            target_list = []

        removed_info = []
        for target in target_list:
            if not target.is_alive:
                continue
            sub_buffs = [b for b in target.buffs if b.effect_type == SkillEffectType.SUB_UNIT.value]
            removed_count = len(sub_buffs)
            removed_names = [getattr(b, 'name', 'SubUnit') for b in sub_buffs]
            for b in sub_buffs:
                target.buffs.remove(b)
            _log.info("[REMOVE_SUB_UNIT] %s: removed %d sub_unit buffs (names=%s)",
                      target.name, removed_count, removed_names)
            removed_info.append({
                "target_id": target.unit_id,
                "target_name": target.name,
                "removed_count": removed_count,
                "removed_names": removed_names,
            })
        return {"effect_type": "remove_sub_unit", "targets": removed_info}

    def _apply_remove_mark(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """移除指定名称的mark

        支持的flags:
        - mark_name: 要移除的mark名称
        - remove_all: 移除所有匹配的mark
        - remove_linked: 移除mark时联动移除linked_buff_id匹配的buff/debuff（包括buffs，不仅debuffs）
        - value: 移除指定数量的mark（如value=3移除3个）
        """
        effect_flags = getattr(effect, 'flags', None) or {}
        mark_name = effect_flags.get('mark_name', '')
        remove_all = effect_flags.get('remove_all', False)
        remove_linked = effect_flags.get('remove_linked', True)  # 默认联动移除
        # 支持value字段指定移除数量（如負けん気移除3个）
        remove_count = getattr(effect, 'value', None)
        if remove_count is None:
            remove_count = effect_flags.get('count', 0)
        try:
            remove_count = int(remove_count) if remove_count is not None else 0
        except (TypeError, ValueError):
            remove_count = 0

        cached_targets = getattr(self, '_block_damage_targets', None)
        if cached_targets is not None and isinstance(cached_targets, dict) and effect.target_type in cached_targets:
            targets = list(cached_targets[effect.target_type])
        elif effect.target_type == "triggered_by":
            # 130159/230427 アクア・セービング(+): target_type="triggered_by" 使用 _primary_target
            primary = getattr(self, '_primary_target', None)
            if primary and primary.is_alive:
                targets = [primary]
                _log.info("[REMOVE_MARK] %s: triggered_by -> %s", caster.name, primary.name)
            else:
                _log.info("[REMOVE_MARK] %s: triggered_by target not available, skip", caster.name)
                return None
        elif getattr(effect, 'target_identifier', None) == "primary_target" and getattr(self, '_primary_target', None):
            # on_hp_below等触发器：primary_target为触发HP阈值的敌方单位
            primary = self._primary_target
            if primary and primary.is_alive:
                targets = [primary]
                _log.info("[REMOVE_MARK] %s: using primary_target=%s",
                          caster.name, primary.name)
            else:
                targets = self.target_service.select_targets(
                    type('obj', (object,), {
                        'display_target_type': self._resolve_target_type(effect.target_type),
                        'display_target_range': self._resolve_target_range(effect.target_type),
                        'display_target_priority': None,
                        'target_type_name': effect.target_type,
                    })(),
                    caster, battlefield,
                )
        else:
            targets = self.target_service.select_targets(
                type('obj', (object,), {
                    'display_target_type': self._resolve_target_type(effect.target_type),
                    'display_target_range': self._resolve_target_range(effect.target_type),
                    'display_target_priority': None,
                    'target_type_name': effect.target_type,
                })(),
                caster, battlefield,
            )

        # lowest_hp_priority: 按HP百分比升序排序
        if effect_flags.get('lowest_hp_priority') and targets:
            targets.sort(key=lambda u: u.current_hp / u.max_hp if u.max_hp > 0 else 0)

        # target_count: 限制目标数量
        target_count = effect_flags.get('target_count', 0)
        if target_count > 0 and len(targets) > target_count:
            targets = targets[:target_count]

        all_removed = []
        for target in targets:
            if not target.is_alive:
                continue

            removed = 0
            if remove_all:
                # 移除所有匹配名称的 mark / 状态
                #
                # 匹配覆盖两类（否则「偵察」这类状态型 mark 会静默失效）：
                #   1) effect_type == Mark    —— 「注目」「真心」等标准 mark
                #   2) effect_type == 名称本身 —— 「偵察」等由 add_status 写入的原始字符串
                #      状态（_MASTERDATA_STATUS_MAP 对未知状态直接返回原名，
                #      所以 effect_type 就是「偵察」）。
                # 旧实现只认第 1 类：日志 `[REMOVE_MARK] removed 0 mark(s) '偵察'`，
                # 使 210151「自身が「偵察」状態の場合、解除する」与 130200 的
                # 偵察解除长期失效。
                marks_to_remove = [
                    b for b in target.debuffs + target.buffs
                    if getattr(b, 'name', '') == mark_name
                    and (b.effect_type == SkillEffectType.MARK.value
                         or b.effect_type == mark_name)
                ]
                for m in marks_to_remove:
                    if m in target.debuffs:
                        target.debuffs.remove(m)
                    elif m in target.buffs:
                        target.buffs.remove(m)
                    removed += 1
                # 联动移除linked到该mark的buff/debuff
                if remove_linked:
                    self._remove_linked_buffs_by_mark(target, mark_name)
            elif remove_count > 0:
                # 移除指定数量的mark（如負けん気移除3个）
                for _ in range(remove_count):
                    _found = False
                    for lst in [target.debuffs, target.buffs]:
                        for b in lst:
                            if (getattr(b, 'name', '') == mark_name
                                    and (b.effect_type == SkillEffectType.MARK.value
                                         or b.effect_type == mark_name)):
                                lst.remove(b)
                                removed += 1
                                _found = True
                                break
                        if _found:
                            break
                    if not _found:
                        break  # 没有更多mark了
                # 每移除1个mark联动移除1个linked buff/debuff
                if remove_linked and removed > 0:
                    self._remove_linked_buffs_by_mark(target, mark_name, max_count=removed)
            else:
                # 移除1个mark
                for lst in [target.debuffs, target.buffs]:
                    for b in lst:
                        if (getattr(b, 'name', '') == mark_name
                                and (b.effect_type == SkillEffectType.MARK.value
                                     or b.effect_type == mark_name)):
                            lst.remove(b)
                            removed = 1
                            break
                    if removed:
                        break
                # 同时移除linked到该mark的buff/debuff（仅移除1个mark时也联动）
                if remove_linked and removed:
                    self._remove_linked_buffs_by_mark(target, mark_name, max_count=1)

            _log.info("[REMOVE_MARK] %s: removed %d mark(s) '%s'", target.name, removed, mark_name)
            all_removed.append({
                "target_id": target.unit_id,
                "mark_name": mark_name,
                "removed_count": removed,
            })

        return {
            "effect_type": "remove_mark",
            "targets": all_removed,
            "mark_name": mark_name,
        }

    def _remove_linked_buffs_by_mark(self, target: UnitState, mark_name: str, max_count: int = 0) -> None:
        """联动移除linked_buff_id匹配mark_name的buff/debuff

        max_count > 0 时只移除指定数量，max_count=0 时移除全部
        """
        removed = 0
        # 移除linked的buffs
        linked_buffs = [b for b in target.buffs
                       if getattr(b, 'linked_buff_id', '') == mark_name]
        for lb in linked_buffs:
            if max_count > 0 and removed >= max_count:
                break
            target.buffs.remove(lb)
            removed += 1
            _log.info("[LINKED_MARK] %s: buff %s removed (linked to mark %s removal)",
                      target.name, lb.name, mark_name)
        # 移除linked的debuffs
        if max_count == 0 or removed < max_count:
            linked_debuffs = [d for d in target.debuffs
                            if getattr(d, 'linked_buff_id', '') == mark_name]
            for ld in linked_debuffs:
                if max_count > 0 and removed >= max_count:
                    break
                target.debuffs.remove(ld)
                removed += 1
                _log.info("[LINKED_MARK] %s: debuff %s removed (linked to mark %s removal)",
                          target.name, ld.name, mark_name)

    def _apply_cover(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """
        援护效果：从预扫描的攻击目标中选择友方进行援护
        - 优先使用预扫描的cover候选（按block顺序排列的被攻击友方）
        - 如果没有预扫描结果，回退到_current_attack_targets
        - cover_target指向被保护的友方（即攻击目标之一）
        - 当该友方被攻击时，援护者替代承受伤害
        - 真AoE（攻击覆盖所有存活友方）时按位置编号优先：左前>中前>右前>左后>中后>右后
        - 非真AoE时选择距离最近的被攻击友方，同距离优先前列/左列
        """
        effect_flags = getattr(effect, 'flags', None) or {}

        # 优先从预扫描的候选中选择cover目标
        candidates = getattr(self, '_pre_scanned_cover_candidates', [])
        if not candidates:
            # 回退：从_current_attack_targets中选择
            candidates = [t for t in getattr(self, '_current_attack_targets', []) if t.is_alive]

        # 过滤掉B自己（caster是PS持有者）
        covered_candidates = [t for t in candidates if t.unit_id != caster.unit_id and t.is_alive]

        if not covered_candidates:
            _log.info("[COVER] %s: no ally in attack targets to cover, skip", caster.name)
            return None

        # 检测真AoE：攻击目标覆盖了所有存活友方（除caster外）
        from src.entities_v2.enums import Side as _SideCover
        ally_team = battlefield.friend_team if caster.side == _SideCover.ALLY else battlefield.enemy_team
        covered_ids = {t.unit_id for t in covered_candidates}
        # 只在「本次攻击实际涉及的排」内判断是否整排覆盖。旧实现把未受击的后排
        # 也拿来比较，导致 220333 打前排时，存活的后排把攻击误判为非全体，
        # 代受锚点从实机的左前变成距右前最近的中前（VP15）。
        _target_rows = set()
        for _t in candidates:
            if getattr(_t, 'is_alive', False) and _t is not caster:
                _target_rows.add('FRONT' if self.target_service._is_front_row(_t) else 'BACK')
        _eligible_in_rows = [
            u for u in ally_team
            if u.unit_id != caster.unit_id and u.is_alive
            and ('FRONT' if self.target_service._is_front_row(u) else 'BACK') in _target_rows
        ]
        is_true_aoe = bool(_target_rows) and len(covered_candidates) >= len(_eligible_in_rows) and \
            all(u.unit_id in covered_ids for u in _eligible_in_rows)

        from src.entities_v2.enums import Position as _Pos
        # 位置编号优先级（左前=1 > 中前=2 > 右前=3 > 左后=4 > 中后=5 > 右后=6）
        _POSITION_NUMBER = {
            _Pos.ALLY_LEFT_FRONT: 1, _Pos.ALLY_CENTER_FRONT: 2, _Pos.ALLY_RIGHT_FRONT: 3,
            _Pos.ALLY_LEFT_BACK: 4, _Pos.ALLY_CENTER_BACK: 5, _Pos.ALLY_RIGHT_BACK: 6,
            _Pos.ENEMY_LEFT_FRONT: 1, _Pos.ENEMY_CENTER_FRONT: 2, _Pos.ENEMY_RIGHT_FRONT: 3,
            _Pos.ENEMY_LEFT_BACK: 4, _Pos.ENEMY_CENTER_BACK: 5, _Pos.ENEMY_RIGHT_BACK: 6,
        }

        if is_true_aoe:
            # 真 AoE: 按位置编号选择（左前>中前>右前>左后>中后>右后）
            covered_candidates.sort(key=lambda t: _POSITION_NUMBER.get(t.position, 99))
            selected_target = covered_candidates[0]
            _log.info("[COVER] %s: true AoE detected, covering %s by position priority (position=%s, num=%d)",
                      caster.name, selected_target.name, selected_target.position.name,
                      _POSITION_NUMBER.get(selected_target.position, 99))
        else:
            # 非真 AoE: 选择距离最近的被攻击友方
            def get_distance(target: UnitState) -> tuple:
                caster_pos = caster.position
                target_pos = target.position
                pos_scores = {
                    _Pos.ALLY_LEFT_FRONT: (0, 0), _Pos.ALLY_CENTER_FRONT: (0, 1), _Pos.ALLY_RIGHT_FRONT: (0, 2),
                    _Pos.ALLY_LEFT_BACK: (1, 0), _Pos.ALLY_CENTER_BACK: (1, 1), _Pos.ALLY_RIGHT_BACK: (1, 2),
                    _Pos.ENEMY_LEFT_FRONT: (0, 0), _Pos.ENEMY_CENTER_FRONT: (0, 1), _Pos.ENEMY_RIGHT_FRONT: (0, 2),
                    _Pos.ENEMY_LEFT_BACK: (1, 0), _Pos.ENEMY_CENTER_BACK: (1, 1), _Pos.ENEMY_RIGHT_BACK: (1, 2),
                }
                caster_info = pos_scores.get(caster_pos, (2, 2))
                target_info = pos_scores.get(target_pos, (2, 2))
                distance = (caster_info[0] - target_info[0]) ** 2 + (caster_info[1] - target_info[1]) ** 2
                # 同距离时优先前排、左列
                is_front = 0 if 'FRONT' in target_pos.name else 1
                pos_order = target_info[1]
                return (distance, is_front, pos_order)

            covered_candidates.sort(key=get_distance)
            selected_target = covered_candidates[0]
            _log.info("[COVER] %s: covering %s (distance=%d, position=%s)",
                      caster.name, selected_target.name,
                      get_distance(selected_target)[0], selected_target.position)

        # 设置cover_target为被保护的友方unit_id
        caster.cover_target = selected_target.unit_id
        caster.cover_skill_id = self._current_skill_id

        return {
            "effect_type": "cover",
            "target_id": selected_target.unit_id,
            "caster_id": caster.unit_id,
        }

    def _apply_guard(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """
        护卫效果：根据duration_type区分新旧guard机制
        - duration_type="attacker_action"（130034新版cover附带）: 使用新版特殊机制，设置unit.guard_active
        - 其他（130009等旧版guard）: 使用旧版buff机制，通过buff系统添加guard buff
        """
        # 黑暗判定：guard付与（新旧两路径均为对自身/友方的保护效果付与）受命中率操作
        if self._roll_darkness_miss(caster):
            return None

        effect_flags = getattr(effect, 'flags', None) or {}
        duration_type = getattr(effect, 'duration_type', None)

        # 获取guard值（从value_tag解析）
        guard_value = 0.0
        value_tag = getattr(effect, 'value_tag', None)
        if value_tag in ("guard", "guard2"):
            # 从技能数据中解析guard值（130185铁壁の母娘: 攻击者シャイ/スマート时为guard2，否则guard）
            skill_id = self._current_skill_id
            meta = self.data_loader.get_skill_by_id(skill_id)
            if meta:
                skill_level = caster.skill_levels.get(skill_id, 1)
                tag_values = self._resolver._resolve_template_tags(meta, skill_level)
                guard_value = tag_values.get(value_tag, 0.0)

        if guard_value <= 0:
            _log.info("[GUARD] %s: guard value is %f, skip", caster.name, guard_value)
            return None

        # 新版guard（duration_type="attacker_action"）：使用特殊机制，不添加buff
        # guard_standalone: 技能不含cover效果（独立guard架势，如230500/130095）→
        #   对自身受到的所有伤害减伤；含cover（如130034）→ 仅cover转移伤害减伤
        if duration_type == "attacker_action":
            parsed = self.data_loader.get_parsed_skill_data(self._current_skill_id) \
                if self.data_loader else None
            has_cover_effect = False
            if parsed:
                for block in parsed.get('effect_blocks', []):
                    for eff in block.get('effects', []):
                        if eff.get('effect_type') == 'cover':
                            has_cover_effect = True
                            break
                    if has_cover_effect:
                        break
            caster.guard_rate = guard_value
            caster.guard_active = True
            caster.guard_standalone = not has_cover_effect
            _log.info("[GUARD] %s: guard_rate=%.1f%% activated (special mechanism, not a buff, standalone=%s)",
                      caster.name, guard_value, caster.guard_standalone)
            return {
                "effect_type": "guard",
                "guard_rate": guard_value,
                "caster_id": caster.unit_id,
            }

        # 旧版guard（130009等）：通过buff系统添加guard buff
        # guard buff会在受攻击后自动消失（attack_limited=1在buff消耗时处理）
        _log.info("[GUARD] %s: adding guard buff with rate=%.1f%% (legacy buff mechanism)", caster.name, guard_value)
        # _apply_aura は effect.value を参照するため、解決済みの guard_value を設定する
        # （effect.value は null だが value_tag="guard" で template_tags から解決される）
        effect.value = guard_value
        return self._apply_aura(caster, effect, battlefield, is_debuff=False)

    def _apply_modify_pp(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """PP増減効果 (modify_pp): 暴撃時PP回復などのon_crit blockで使用"""
        value = int(getattr(effect, 'value', 0) or 0)
        if value == 0:
            _log.info("[MODIFY_PP] %s: value=0, skip", caster.name)
            return None

        old_pp = caster.current_pp
        if value > 0:
            if self.resource_service:
                self.resource_service.restore_pp(caster, value)
            else:
                cap = caster.initial_passive_point
                caster.current_pp = min(caster.current_pp + value, cap)
        else:
            actual = min(caster.current_pp, -value)
            caster.current_pp -= actual

        _log.info("[MODIFY_PP] %s: PP %d -> %d (delta=%d)",
                  caster.name, old_pp, caster.current_pp, caster.current_pp - old_pp)
        return {
            "effect_type": "modify_pp",
            "caster_id": caster.unit_id,
            "old_pp": old_pp,
            "new_pp": caster.current_pp,
            "delta": caster.current_pp - old_pp,
        }

    def _check_force_crit_if_mark(self, caster: UnitState, effect_flags: dict) -> bool:
        """检查force_crit_if_mark条件：如果caster持有指定mark_name的mark buff则强制暴击

        用于技能120078 リミットブラスト: 持有「パワフル」mark时强制暴击
        """
        mark_name = effect_flags.get('force_crit_if_mark')
        if not mark_name:
            return False
        # 检查caster是否持有指定name的mark buff（is_buff_mark使mark存为buff）
        for buff in caster.buffs:
            if buff.name == mark_name and buff.effect_type == SkillEffectType.MARK.value:
                return True
        return False

    def _apply_reflect_damage(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        """反射伤害效果：设置caster.reflect_rate，cover期间反射受到HP伤害的reflect_rate%给攻击者

        用于技能130088 ネガティブヘイト: cover期间反射受到伤害的50%/75%给攻击者
        反射伤害在_apply_damage中实际结算（与damage_link类似但独立实现）
        """
        # 从value_tag解析reflect值
        reflect_value = 0.0
        value_tag = getattr(effect, 'value_tag', None)
        if value_tag == "reflect":
            skill_id = self._current_skill_id
            meta = self.data_loader.get_skill_by_id(skill_id)
            if meta:
                skill_level = caster.skill_levels.get(skill_id, 1)
                tag_values = self._resolver._resolve_template_tags(meta, skill_level)
                reflect_value = tag_values.get('reflect', 0.0)

        if reflect_value <= 0:
            _log.info("[REFLECT_DAMAGE] %s: reflect value is %f, skip", caster.name, reflect_value)
            return None

        caster.reflect_rate = reflect_value
        _log.info("[REFLECT_DAMAGE] %s: reflect_rate=%.1f%% activated (cover period)",
                  caster.name, reflect_value)
        return {
            "effect_type": "reflect_damage",
            "reflect_rate": reflect_value,
            "caster_id": caster.unit_id,
        }

    def _has_active_cover(self, battlefield: BattlefieldState) -> bool:
        """检查战场上是否有活跃的cover状态"""
        for unit in battlefield.get_all_units():
            if unit.is_alive and unit.cover_target is not None:
                return True
        return False

    def _apply_cover_debuff_replacement(self, caster: UnitState, targets: List[UnitState],
                                         battlefield: BattlefieldState) -> List[UnitState]:
        """cover替换：如果cover生效，debuff目标也应替换为cover者

        当技能对目标施加debuff（包括aura debuff、add_status、remove_ap/pp/ep等）时，
        如果目标正被cover保护，则debuff应施加到cover者身上。
        """
        if not self._has_active_cover(battlefield):
            return targets
        ally_team = battlefield.friend_team if caster.side != battlefield.friend_team[0].side else battlefield.enemy_team
        result = list(targets)
        # 记录cover替换映射：coverer_unit_id -> original_target_name
        if not hasattr(self, '_cover_debuff_replacements'):
            self._cover_debuff_replacements = {}
        for ally in ally_team:
            if ally.is_alive and ally.cover_target is not None:
                for i, t in enumerate(result):
                    if t.unit_id == ally.cover_target:
                        # 记录替换信息供叙事使用
                        self._cover_debuff_replacements[ally.unit_id] = t.name
                        result[i] = ally
                        _log.info("[COVER_DEBUFF] %s: replacing debuff target %s with coverer %s",
                                  caster.name, t.name, ally.name)
                        break
        return result

    def _apply_cover_to_targets(self, attacker: UnitState, targets: List[UnitState], battlefield: BattlefieldState) -> None:
        """
        应用cover目标替换：
        - 如果被攻击目标中有设置了cover_target的友方单位，将其替换为cover者
        - cover者额外承受一份伤害（如果cover者自身也是攻击目标，则为双份；如果不是，则为一份）
        - 替换C为B时，标记这是"cover伤害"（享受guard）
        - 如果B本身也在目标列表中，B的直接伤害不享受guard
        - 使用_cover_replaced_indices记录哪些target index是cover替换（用于区分guard）
        """
        # 获取被攻击方的队友列表
        ally_team = battlefield.friend_team if attacker.side != battlefield.friend_team[0].side else battlefield.enemy_team

        # 初始化cover替换索引集合
        if not hasattr(self, '_cover_replaced_indices'):
            self._cover_replaced_indices = set()
        self._cover_replaced_indices = set()  # 每次调用重置

        # 找出所有设置了cover_target的己方单位
        cover_info_list = []
        for ally in ally_team:
            if ally.is_alive and ally.cover_target is not None:
                # 检查cover_target是否还在当前攻击目标列表中
                covered_target = None
                covered_idx = -1
                for i, t in enumerate(targets):
                    if t.unit_id == ally.cover_target and t.is_alive:
                        covered_target = t
                        covered_idx = i
                        break
                if covered_target is not None:
                    cover_info_list.append({
                        'coverer': ally,
                        'covered': covered_target,
                        'covered_idx': covered_idx,
                        'is_coverer_also_target': any(t.unit_id == ally.unit_id for t in targets)
                    })
                    _log.info("[COVER] %s covers %s at idx=%d (is_self_target=%s)",
                              ally.name, covered_target.name, covered_idx, cover_info_list[-1]['is_coverer_also_target'])

        if not cover_info_list:
            return

        # 应用cover目标替换
        for info in cover_info_list:
            coverer = info['coverer']
            covered = info['covered']
            covered_idx = info['covered_idx']

            # 替换目标列表中的目标
            targets[covered_idx] = coverer
            # 记录该index是cover替换
            self._cover_replaced_indices.add(covered_idx)
            _log.info("[COVER_APPLY] %s: replacing target %s(idx=%d) with coverer %s",
                      attacker.name, covered.name, covered_idx, coverer.name)

            # 记录cover信息，用于后续伤害计算和debuff替换
            # 注意：每个coverer只能cover一个目标
            if not hasattr(self, '_cover_info'):
                self._cover_info = {}
            self._cover_info[coverer.unit_id] = {
                'original_target': covered,
                'is_self_also_target': info['is_coverer_also_target'],
                'guard_rate': coverer.guard_rate if coverer.guard_active else 0.0,
                'covered_unit_id': covered.unit_id,  # 被替换的原始目标ID，用于debuff替换
            }

    def _apply_lifesteal(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        recent_dmg = getattr(self, '_most_recent_damage', 0)
        if recent_dmg <= 0:
            _log.info("[LIFESTEAL] %s: no recent damage, skip", caster.name)
            return None

        cure_pct = effect.value or 0
        heal_amount = int(recent_dmg * cure_pct / 100)

        # target_type扩展：当配置了target_type (如ally_single) + lowest_hp_priority时
        # 吸血治疗目标改为HP比例最低的友方（不含自身），而非施法者自身
        # 注意：按HP百分比（current_hp/max_hp）而非HP绝对值选择
        ls_flags = getattr(effect, 'flags', {}) or {}
        ls_target_type = getattr(effect, 'target_type', None)
        target = caster  # 默认目标为施法者自身
        if ls_target_type in ("ally_single", "ally_all", "friend", "friends") and ls_flags.get('lowest_hp_priority'):
            from src.entities_v2.enums import Side as _SideLS
            ally_team = battlefield.friend_team if caster.side == _SideLS.ALLY else battlefield.enemy_team
            others = [u for u in ally_team if u.is_alive and u.unit_id != caster.unit_id]
            if others:
                # 按HP百分比升序，tiebreaker为距离施法者最近
                others.sort(key=lambda u: (u.current_hp / max(u.max_hp, 1),
                                           self.target_service._get_sort_key(caster, u)))
                target = others[0]
                _log.info("[LIFESTEAL] %s: lowest_hp_priority -> %s (hp_pct=%.1f%%)",
                          caster.name, target.name,
                          target.current_hp / max(target.max_hp, 1) * 100)
            elif caster.is_alive:
                target = caster
            else:
                _log.info("[LIFESTEAL] %s: no valid ally target, skip", caster.name)
                return None

        # 受到治疗量乘区：目标身上的ReceivedHealing buff/debuff (与常规heal一致)
        # 例如 リカバリーアップ (130021) 的 heal_efficacy_up(+50%) 应作用于吸血治疗
        heal_received_mult = self.damage_service._get_heal_received_multiplier(target)
        if heal_received_mult != 1.0:
            heal_amount = int(heal_amount * heal_received_mult)
            _log.info("[LIFESTEAL_EFFICACY] %s: heal_efficacy_mult=%.4f heal_amount=%d",
                      target.name, heal_received_mult, heal_amount)

        hp_before = target.current_hp
        effective_max_hp = self.damage_service._calculate_final_stat(target, "max_hp")
        target.current_hp = min(effective_max_hp, target.current_hp + heal_amount)
        actual_heal = target.current_hp - hp_before

        _log.info("[LIFESTEAL] %s -> %s: healed %d (%.0f%% of %d dmg, efficacy=%.4f), hp %d→%d",
                  caster.name, target.name, actual_heal, cure_pct, recent_dmg, heal_received_mult,
                  hp_before, target.current_hp)

        # 计分追踪：记录吸血治疗
        tracker = getattr(battlefield, 'scoring_tracker', None)
        if tracker is not None and actual_heal > 0:
            caster_side = "ally" if caster.side.value == "ally" else "enemy"
            target_side = "ally" if target.side.value == "ally" else "enemy"
            tracker.record_heal(
                source_id=caster.unit_id, source_name=caster.name, source_side=caster_side,
                target_id=target.unit_id, target_name=target.name, target_side=target_side,
                heal_amount=actual_heal,
            )

        return {
            "effect_type": "lifesteal",
            "heal_amount": actual_heal,
            "damage_based_on": recent_dmg,
            "cure_pct": cure_pct,
            "hp_before": hp_before,
            "hp_after": target.current_hp,
            "target_id": target.unit_id,
            "target_name": target.name,
        }

    def _apply_shield_from_damage(self, caster: UnitState, effect, battlefield: BattlefieldState) -> Optional[Dict]:
        recent_dmg = getattr(self, '_most_recent_damage', 0)
        if recent_dmg <= 0:
            _log.info("[SHIELD_FROM_DMG] %s: no recent damage, skip", caster.name)
            return None

        # value_tag 支持：153301 EX 110088「与えたダメージの{shield}%分のシールドを自身に付与」
        # shield tag 在数据里有 Lv10=200 / Lv15=300 的插值点，必须按等级解析而非写死常量。
        shield_pct = effect.value
        if shield_pct is None and getattr(effect, 'value_tag', None):
            _sfd_resolved = self._resolve_tag_value_for_caster(caster, effect, effect.value_tag)
            if _sfd_resolved is not None:
                shield_pct = float(_sfd_resolved)
                _log.info("[SHIELD_FROM_DMG] %s: resolved value_tag '%s' -> %.1f%% (Lv%d)",
                          caster.name, effect.value_tag, shield_pct,
                          caster.skill_levels.get(self._current_skill_id, 1))
        shield_pct = shield_pct or 0
        shield_value = int(recent_dmg * shield_pct / 100)
        # 优先复用_block_damage_targets缓存（与damage效果共享索敌），否则select_targets
        sf_target_type = getattr(effect, 'target_type', 'self') or 'self'
        sf_targets = []
        sf_flags = getattr(effect, 'flags', {}) or {}
        if sf_target_type == "self":
            sf_targets = [caster]
        elif sf_flags.get('lowest_hp_priority'):
            # 「最もHP割合の低い味方単体」：候选为**全部存活友方（含施法者）**，按 HP 比例升序
            # （万分位截断、同值按距离）。不能走 select_targets —— ally_single 映射 FRIENDS
            # （不含施法者），单挑/无其他友方时会选中空集而整条盾效果丢失
            # （220510 のぼせないようにね！实测：敌方单挑时盾恒不生效）。
            # 参考 aura 路径同名分支（约 L9173）与 heal 路径（约 L7692）。
            if self.target_service:
                from src.entities_v2.enums import Side as _SideSFD
                _ally_team = (battlefield.friend_team if caster.side == _SideSFD.ALLY
                              else battlefield.enemy_team)
                _all_allies = [u for u in _ally_team if u.is_alive]
                if _all_allies:
                    _all_allies.sort(key=lambda u: (
                        int(u.current_hp / max(u.max_hp, 1) * 10000) / 10000,
                        self.target_service._get_sort_key(caster, u)))
                    sf_targets = [_all_allies[0]]
                    _log.info("[SHIELD_FROM_DMG] %s: lowest_hp_priority -> %s (hp_pct=%.1f%%)",
                              caster.name, sf_targets[0].name,
                              sf_targets[0].current_hp / max(sf_targets[0].max_hp, 1) * 100)
        else:
            cached_targets = getattr(self, '_block_damage_targets', None)
            if cached_targets is not None and isinstance(cached_targets, dict) and sf_target_type in cached_targets:
                sf_targets = list(cached_targets[sf_target_type])
                _log.info("[SHIELD_FROM_DMG] %s: using cached targets (%d) for %s",
                          caster.name, len(sf_targets), sf_target_type)
            elif self.target_service:
                sf_skill_obj = type('obj', (object,), {
                    'display_target_type': self._resolve_target_type(sf_target_type),
                    'display_target_range': self._resolve_target_range(sf_target_type),
                    'display_target_priority': self._current_skill_priority,
                    'target_type_name': sf_target_type,
                })()
                sf_targets = self.target_service.select_targets(sf_skill_obj, caster, battlefield)
        sf_targets = [t for t in sf_targets if t.is_alive]
        if not sf_targets:
            _log.info("[SHIELD_FROM_DMG] %s: no valid target for %s, skip", caster.name, sf_target_type)
            return None

        dur = getattr(effect, 'duration', None)
        if dur is None:
            dur = -1

        dur_type = getattr(effect, 'duration_type', None) or "action"
        if dur_type == "action":
            timing = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value
        else:
            timing = AuraUpdateTiming.DURABLE_SOURCE_MANEUVER_END.value

        mapped_effect_type = _JSON_EFFECT_TO_ENUM.get(effect.effect_type, effect.effect_type)
        mapped_effect_type = _MASTERDATA_STATUS_MAP.get(effect.effect_type, mapped_effect_type)

        applied_shields = []
        for sf_target in sf_targets:
            # 黑暗判定：施法者持有darkness时付与按value%掷骰可能MISS（buff付与）
            if self._roll_darkness_miss(caster):
                continue
            sf_target.shield += shield_value

            aura = BuffState(
                buff_id=f"{caster.unit_id}_{mapped_effect_type}_{sf_target.unit_id}",
                name=mapped_effect_type,
                effect_type=mapped_effect_type,
                value=shield_value,
                duration=dur,
                timing_type=timing,
                source_unit_id=caster.unit_id,
                caster_attack=self.damage_service._calculate_final_stat(caster, "attack"),
                is_debuff=False,
                shield_amount=shield_value,
            )
            self.aura_service.add_aura(sf_target, aura)

            _log.info("[SHIELD_FROM_DMG] %s -> %s: +shield %d (%.0f%% of %d dmg), total=%d",
                      caster.name, sf_target.name, shield_value, shield_pct, recent_dmg, sf_target.shield)
            applied_shields.append({
                "target": sf_target.name,
                "target_id": sf_target.unit_id,
                "shield_value": shield_value,
            })

        return {
            "effect_type": "shield_from_damage",
            "targets": applied_shields,
            "shield_value": shield_value,
        }
