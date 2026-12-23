from dataclasses import dataclass
from typing import List, Optional, Any, Callable, Dict
from unittest.mock import MagicMock
import math
import random

from ...entities_v2.unit_state import UnitState, BuffState
from ...entities_v2.enums import SkillEffectType, Attribute
from ..battle_logger import battle_logger

_log = battle_logger()

# 230359「サバイバルスキン」: 「自身のHPが最大HPの{hp}%以下の場合にのみ被ダメージ30%減少」
# (skills.json hp=50)。该效果以 ReceivedDamage buff 常驻挂层，但只在持有者当前HP
# 满足条件时才应在减伤乘区生效。数据里的 flags(threshold_pct/threshold_base) 目前
# 未写入 BuffState，运行时唯一可判别字段是 source_skill_id，故在此按来源登记条件
# (分子, 分母)，语义为 current_hp / max_hp <= 分子 / 分母。其它 ReceivedDamage
# buff 不带该条件，保持原有聚合逻辑。
_RECEIVED_DAMAGE_HP_LE_RATIO = {
    230359: (1, 2),
}


@dataclass
class DamageResult:
    total_damage: int
    is_critical: bool
    attribute_factor: float
    hit_details: List[int]
    hit_crits: List[bool]
    hit_evades: List[bool] = None  # 每hit是否被闪避
    calc_detail: Dict[str, Any] = None  # 伤害计算分解

class DamageService:
    def __init__(self):
        self._crit_override_func: Optional[Callable[[Dict], bool]] = None
        self._crit_context: Dict[str, Any] = {}
        self._darkness_override_func = None  # 黑暗掷骰覆盖（逐步暴击分支决策，与skill_service共用random_draw通道）
        # 「行動開始時」的mark数快照 {unit_id: {mark_name: 层数}}，供 hit_count_per_mark 使用。
        # None = 未取快照（直接用实时层数，兼容直接调用 execute_skill 的单元测试路径）。
        # 由 BattleFlowController._execute_unit_action 在每次行动开始时刷新。
        self._mark_counts_at_action_start: Optional[Dict[str, Dict[str, int]]] = None

    def set_darkness_override(self, func):
        """设置黑暗掷骰覆盖函数。func接收context dict，返回候选索引（0=MISS, 1=命中）"""
        self._darkness_override_func = func

    def clear_darkness_override(self):
        """清除黑暗掷骰覆盖函数，恢复随机判定"""
        self._darkness_override_func = None

    def _decide_darkness_roll(self, attacker: UnitState, d_pct: float, skill_data) -> bool:
        """黑暗単一debuffの掷骰（逐步暴击分支决策対応）。True=MISS。

        _darkness_override_func 設定時はユーザー選択を優先：
        candidates=[{index:0, 黑暗発動→MISS, weight=pct}, {index:1, 命中, weight=100-pct}]、
        decision_type='darkness'。未設定時は random.random()*100 < d_pct。
        """
        override = getattr(self, '_darkness_override_func', None)
        if override is not None:
            ctx = {
                'caster_name': attacker.name,
                'caster_id': attacker.unit_id,
                'skill_name': getattr(skill_data, 'name', '?'),
                'skill_id': getattr(skill_data, 'skill_id', 0),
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
                              attacker.name, "MISS" if selected_idx == 0 else "命中", d_pct)
                    return selected_idx == 0
                _log.warning("[DARKNESS_MISS] %s: invalid override index %s, fallback to random",
                             attacker.name, selected_idx)
            except Exception as e:
                _log.warning("[DARKNESS_MISS] %s: override error %s, fallback to random",
                             attacker.name, e)
        import random as _rng
        return _rng.random() * 100 < d_pct

    def set_crit_override(self, func: Optional[Callable[[Dict], bool]]):
        """设置暴击覆盖函数。func接收context dict，返回bool（True=暴击）"""
        self._crit_override_func = func

    def clear_crit_override(self):
        """清除暴击覆盖函数，恢复随机判定"""
        self._crit_override_func = None
        self._crit_context = {}

    @staticmethod
    def _normalize_buff_value(buff: BuffState) -> float:
        tag = getattr(buff, "value_tag", 0)
        if tag == 1:
            return float(buff.value)
        return buff.value / 100.0

    @staticmethod
    def _aggregate_buff_value(buffs: List[BuffState], effect_type: str, is_debuff_list: bool = False,
                              value_tag: int = None, unit: UnitState = None,
                              attacker: UnitState = None) -> float:
        """
        按三类buff规则汇总某effect_type的总值：
        - 记忆卡buff (is_memory_buff): 无条件可叠加，全部求和
        - 技能可叠加buff (is_stackable): 可叠加，全部求和
        - 技能不可叠加buff (默认): 取最大值（同effect_type只保留最大）
          注意：debuff也是同理，三类debuff规则相同

        Args:
            value_tag: 可选过滤器，None=不区分，0=仅聚合百分比buff，1=仅聚合固定值buff
            unit: 可选，用于hp_threshold条件检查
            attacker: 可选，用于mark_condition条件检查
        """
        memory_sum = 0.0
        stackable_sum = 0.0
        non_stackable_max = 0.0
        has_non_stackable = False

        for buff in buffs:
            if buff.effect_type != effect_type:
                continue
            # Skip carried_debuff payloads - they don't affect the unit's own stats
            if getattr(buff, 'hit_limited_flags', {}).get('carried_debuff'):
                continue
            # 条件性buff：hp_threshold检查，仅当HP≥阈值时生效
            hp_threshold = getattr(buff, 'hp_threshold', 0)
            if hp_threshold > 0 and unit is not None:
                hp_pct = unit.current_hp / unit.max_hp * 100 if unit.max_hp > 0 else 0
                if hp_pct < hp_threshold:
                    _log.info("[CONDITIONAL_BUFF] %s: %s skipped (HP %.1f%% < threshold %.1f%%)",
                              unit.name, buff.name, hp_pct, hp_threshold)
                    continue
            # 条件性减伤：HPが上限のX%以下の場合のみ生效（230359 サバイバルスキン）。
            # 仅跳过不满足条件的减伤值；buff 层本身仍保留在持有者身上。
            if (effect_type == SkillEffectType.RECEIVED_DAMAGE.value
                    and not is_debuff_list
                    and not DamageService._received_damage_condition_met(buff, unit)):
                _log.info("[CONDITIONAL_BUFF] %s: %s skipped (source_skill_id=%s, HP condition not met: %s/%s)",
                          getattr(unit, 'name', '?'), buff.name,
                          getattr(buff, 'source_skill_id', 0),
                          getattr(unit, 'current_hp', 0), getattr(unit, 'max_hp', 0))
                continue
            # 条件性buff：mark_condition检查，仅当攻击者持有指定mark时生效
            mark_cond = getattr(buff, 'mark_condition', '')
            if mark_cond:
                if attacker is None:
                    _log.info("[CONDITIONAL_BUFF] %s: %s skipped (no attacker for mark_condition='%s')",
                              getattr(unit, 'name', '?'), buff.name, mark_cond)
                    continue
                attacker_has_mark = any(
                    (b.effect_type == SkillEffectType.MARK.value and b.name == mark_cond)
                    for b in attacker.buffs
                ) or any(
                    (d.effect_type == SkillEffectType.MARK.value and d.name == mark_cond)
                    for d in attacker.debuffs
                )
                if not attacker_has_mark:
                    _log.info("[CONDITIONAL_BUFF] %s: %s skipped (attacker %s lacks mark '%s')",
                              getattr(unit, 'name', '?'), buff.name, attacker.name, mark_cond)
                    continue
            # 可选：按value_tag过滤（0=百分比，1=固定值）
            if value_tag is not None:
                tag = getattr(buff, "value_tag", 0)
                if tag != value_tag:
                    continue
            val = DamageService._normalize_buff_value(buff)
            # hp_ratio_dynamic: 动态减伤（如130155 たまには羽を伸ばして）
            # 减伤值随持有者实时HP比例变化：HP100%→0%, HP40%及以下→最大值, 线性插值
            # 公式: hp_pct>=0.4时 effective = val * (1-hp_pct)/0.6; hp_pct<0.4时 effective = val
            if getattr(buff, 'hp_ratio_dynamic', False) and unit is not None:
                hp_ratio = unit.current_hp / unit.max_hp if unit.max_hp > 0 else 0
                if hp_ratio >= 0.4:
                    val = val * (1 - hp_ratio) / 0.6
                else:
                    val = val  # 最大值
                _log.info("[HP_RATIO_DYNAMIC] %s: %s hp_ratio=%.4f => dynamic_val=%.4f (max=%.4f)",
                          getattr(unit, 'name', '?'), buff.name, hp_ratio, val,
                          DamageService._normalize_buff_value(buff))
            # hp_ratio_dynamic_direct: 增益值基于施法时HP比例（如130156 油断は禁物ですよ）
            # 正常流程下value已在buff施加时冻结(skill_service._apply_aura)，此处不再重新计算
            # 此分支仅用于兼容直接构造buff的单元测试（test_buff_aggregation）
            if getattr(buff, 'hp_ratio_dynamic_direct', False) and unit is not None:
                hp_ratio = unit.current_hp / unit.max_hp if unit.max_hp > 0 else 0
                val = val * hp_ratio
                _log.info("[HP_RATIO_DYNAMIC_DIRECT] %s: %s hp_ratio=%.4f => dynamic_val=%.4f (max=%.4f)",
                          getattr(unit, 'name', '?'), buff.name, hp_ratio, val,
                          DamageService._normalize_buff_value(buff))
            # hp_ratio_dynamic_inverse: 动态增益（如130059 まだ終わんないけど？）
            # 增益值随持有者实时HP比例反比变化：HP100%→0%, HP0%→max, 线性插值
            # 公式: effective = val * (1 - hp_ratio)
            if getattr(buff, 'hp_ratio_dynamic_inverse', False) and unit is not None:
                hp_ratio = unit.current_hp / unit.max_hp if unit.max_hp > 0 else 0
                val = val * (1 - hp_ratio)
                _log.info("[HP_RATIO_DYNAMIC_INVERSE] %s: %s hp_ratio=%.4f => dynamic_val=%.4f (max=%.4f)",
                          getattr(unit, 'name', '?'), buff.name, hp_ratio, val,
                          DamageService._normalize_buff_value(buff))
            if buff.is_memory_buff:
                memory_sum += val
            elif buff.is_stackable:
                stackable_sum += val
            else:
                if abs(val) > abs(non_stackable_max) or not has_non_stackable:
                    non_stackable_max = val
                    has_non_stackable = True

        result = memory_sum + stackable_sum + non_stackable_max
        return result

    @staticmethod
    def _received_damage_condition_met(buff: BuffState, unit: UnitState = None) -> bool:
        """ReceivedDamage buff 的HP条件是否满足。

        目前只有 230359 带「当前HP <= 最大HP的50%」条件（见模块常量）。没有登记
        条件的其它 ReceivedDamage buff 一律返回 True，继续走原有减伤逻辑。
        条件在每次调用聚合时按 unit 当前HP实时判断；不修改/移除 buff。
        """
        ratio = _RECEIVED_DAMAGE_HP_LE_RATIO.get(getattr(buff, 'source_skill_id', 0))
        if ratio is None:
            return True
        if unit is None or getattr(unit, 'max_hp', 0) <= 0:
            return False
        numerator, denominator = ratio
        # 整数交叉相乘避免浮点误差：恰好50%时也必须生效（技能文字为「以下」）。
        return unit.current_hp * denominator <= unit.max_hp * numerator

    def _aggregate_buff_value_signed(self, buffs: List[BuffState], debuffs: List[BuffState],
                                      effect_type: str, value_tag: int = None, unit: UnitState = None,
                                      attacker: UnitState = None) -> float:
        """汇总buff和debuff的净值：buff加，debuff减"""
        buff_val = self._aggregate_buff_value(buffs, effect_type, value_tag=value_tag, unit=unit, attacker=attacker)
        debuff_val = self._aggregate_buff_value(debuffs, effect_type, is_debuff_list=True, value_tag=value_tag, unit=unit, attacker=attacker)
        return buff_val - debuff_val

    def _get_confusion_buff(self, unit: UnitState):
        """获取单位的混乱debuff，无则返回None"""
        for buff in unit.debuffs:
            if buff.effect_type == SkillEffectType.CONFUSION.value:
                return buff
        for buff in unit.buffs:
            if buff.effect_type == SkillEffectType.CONFUSION.value:
                return buff
        return None

    def _aggregate_buff_value_signed_filtered(self, buffs: List[BuffState], debuffs: List[BuffState],
                                               effect_type: str, damage_element: int = 0,
                                               value_tag: int = None, unit: UnitState = None,
                                               attacker: UnitState = None) -> float:
        """汇总buff和debuff的净值，根据damage_element过滤DealtDamage类型buff

        Args:
            damage_element: 0=全属性(不过滤), 1=仅物理, 2=仅能量
        """
        if damage_element == 0:
            return self._aggregate_buff_value_signed(buffs, debuffs, effect_type, value_tag, unit=unit, attacker=attacker)

        # 过滤buffs：仅保留damage_element=0(全属性)或damage_element匹配的buff
        filtered_buffs = []
        for b in buffs:
            if b.effect_type == effect_type:
                b_elem = getattr(b, 'damage_element', 0)
                if b_elem == 0 or b_elem == damage_element:
                    filtered_buffs.append(b)
            else:
                filtered_buffs.append(b)

        filtered_debuffs = []
        for d in debuffs:
            if d.effect_type == effect_type:
                d_elem = getattr(d, 'damage_element', 0)
                if d_elem == 0 or d_elem == damage_element:
                    filtered_debuffs.append(d)
            else:
                filtered_debuffs.append(d)

        buff_val = self._aggregate_buff_value(filtered_buffs, effect_type, value_tag=value_tag, unit=unit, attacker=attacker)
        debuff_val = self._aggregate_buff_value(filtered_debuffs, effect_type, is_debuff_list=True, value_tag=value_tag, unit=unit, attacker=attacker)
        return buff_val - debuff_val

    def snapshot_mark_counts_at_action_start(self, battlefield) -> None:
        """行动开始时快照所有单位的mark层数（供 hit_count_per_mark 判定「所持している」）。

        由 BattleFlowController._execute_unit_action 在每次行动开始时调用，必须在
        before_skill_use / before_ally_as_attack 窗口（PS可追加mark）之前取快照。

        背景：220466「断罪の時だ！」的描述为「対象に付与されている『刻痕』1つにつき
        1ヒット追加」，即按**攻击宣言时已持有**的刻痕数追加hit。而 PS 230497
        「我が雄姿を見よ！+」是 before_skill_use 触发、对攻击目标追加1行动刻痕 +
        附魔伤害——同一次行动内刚赋予的刻痕不应计入该次攻击的hit数。
        """
        counts: Dict[str, Dict[str, int]] = {}
        for u in battlefield.get_all_units():
            per_unit: Dict[str, int] = {}
            for b in (getattr(u, 'buffs', []) or []) + (getattr(u, 'debuffs', []) or []):
                if getattr(b, 'effect_type', None) == SkillEffectType.MARK.value:
                    mname = getattr(b, 'name', '')
                    if mname:
                        per_unit[mname] = per_unit.get(mname, 0) + int(getattr(b, 'stack_count', 1) or 1)
            counts[u.unit_id] = per_unit
        self._mark_counts_at_action_start = counts

    def _count_marks_for_hit_count_per_mark(self, defender: UnitState, mark_name: str) -> int:
        """统计 defender 持有的指定mark层数（hit_count_per_mark 用）。

        已取「行动开始」快照时按快照计数（同一次行动内新赋予的mark不计入）；
        未取快照时（直接调用 execute_skill / calculate_damage 的单元测试路径）
        回退到实时层数，保持原有行为不变。
        """
        snap = self._mark_counts_at_action_start
        if snap is not None:
            return snap.get(defender.unit_id, {}).get(mark_name, 0)
        cnt = 0
        for _m in defender.buffs + defender.debuffs:
            if (_m.effect_type == SkillEffectType.MARK.value
                    and getattr(_m, 'name', '') == mark_name):
                cnt += int(getattr(_m, 'stack_count', 1) or 1)
        return cnt

    def calculate_damage(self, attacker: UnitState, defender: UnitState, skill_data: Any,
                         is_cover_damage: bool = False, on_crit_callback=None) -> DamageResult:
        """
        核心伤害计算
        Formula:
        Damage = (Base Diff) * (Skill Power) * (Attribute Factor) * (Crit Factor) * (Damage Dealt Multiplier) * (Damage Received Multiplier)

        Args:
            is_cover_damage: 是否是cover替换伤害（享受新版guard），默认False
            on_crit_callback: 暴击时的回调函数 callback(attacker, defender, hit_number)，
                              用于在多hit中暴击后立即施加易伤等debuff，使后续hit享受该效果
        """
        
        _log.info("[DMG_CALC] %s -> %s | base_ATK=%d base_DEF=%d power=%.1f hits=%d elem=%d ignore_def=%s ignore_shield=%s",
                  attacker.name, defender.name,
                  attacker.attack, defender.defense,
                  getattr(skill_data, "power", 100) or 100,
                  getattr(skill_data, "hit_count", 1) or 1,
                  getattr(skill_data, "element", None) or attacker.element,
                  getattr(skill_data, 'ignore_defense', 0),
                  getattr(skill_data, 'ignore_shield', 0))

        # 1. 基础攻防差
        # base_value_source="received_damage": 反撃系PS（如ストイックリコイル）
        # base值 = 受到伤害 × 威力%，替换一般公式的 (atk-def) × 威力%
        # 享受所有乘区（暴击、克制、增减伤），可作用于盾上
        penetrate = 0.0
        skill_ignore_def = 0
        base_value_source = getattr(skill_data, 'base_value_source', None)
        if base_value_source == "received_damage":
            received_dmg = getattr(attacker, 'last_received_damage', 0)
            base_diff = max(1, received_dmg)
            # 反撃模式仍需atk/defense用于calc_detail记录（不参与base_diff计算）
            atk = self._calculate_final_stat(attacker, "attack")
            defense = self._calculate_final_stat(defender, "defense")
            _log.info("[DMG_CALC] step1_base_diff: RECEIVED_DAMAGE mode, last_received_damage=%d => base_diff=%d",
                      received_dmg, base_diff)
        elif base_value_source == "consume_hp":
            # 自傷HP消費をベース値とするダメージ（如 120156 追加ダメージ）
            # base_diff = 消費HP × 威力% / 100，享受全乘区
            consumed_hp = getattr(attacker, 'last_consumed_hp', 0) or 0
            base_diff = max(1, consumed_hp)
            atk = self._calculate_final_stat(attacker, "attack")
            defense = self._calculate_final_stat(defender, "defense")
            _log.info("[DMG_CALC] step1_base_diff: CONSUME_HP mode, last_consumed_hp=%d => base_diff=%d",
                      consumed_hp, base_diff)
        else:
            atk = self._calculate_final_stat(attacker, "attack")
            defense = self._calculate_final_stat(defender, "defense")

            penetrate = self._aggregate_buff_value_signed(attacker.buffs, attacker.debuffs,
                                                         SkillEffectType.PENETRATE_DEFENSE.value)

            skill_ignore_def = getattr(skill_data, 'ignore_defense', 0) or 0
            if skill_ignore_def > 0:
                penetrate += skill_ignore_def / 100.0

            if penetrate > 0:
                orig = defense
                defense = max(0, int(defense * (1 - min(penetrate, 1.0))))
                if defense != orig:
                    _log.info("[DMG_CALC] penetrate_defense: def %d → %d (%.0f%%)",
                              orig, defense, penetrate * 100)

            # base_diff 不做 min1（2026-10-12 服务端回放对比器判定）:
            # ATK<DEF 时 base=0，raw 伤害=0，由 per-hit 的 max(1, floor(raw))
            # （L540 附近）保证最低 1 点——与游戏一致（EX 威力200.8% 打高防目标
            # 实测 1 点非暴击；若 base min1 则为 2，与游戏不符）。
            # 暴击不放大最低1点（raw=0 → 1×crit 仍是 max(1,0)=1），与游戏一致。
            base_diff = max(0, atk - defense)
            _log.info("[DMG_CALC] step1_base_diff: final_atk=%d final_def=%d => base_diff=%d", atk, defense, base_diff)

        # 混乱处理：代理数值（ATK ≤ DEF时用ATK×代理%替代base_diff）
        confusion_dmg_reduction = 0.0
        if getattr(attacker, 'is_confused', False):
            confusion_buff = self._get_confusion_buff(attacker)
            if confusion_buff:
                confusion_dmg_reduction = confusion_buff.confusion_dmg_reduction
                proxy_pct = confusion_buff.confusion_proxy_atk_pct
                # 仅在正常 ATK-DEF 模式下应用代理数值（received_damage/consume_hp模式不适用）
                if base_value_source not in ("received_damage", "consume_hp") and atk <= defense and proxy_pct > 0:
                    orig_base_diff = base_diff
                    base_diff = max(1, int(atk * proxy_pct / 100.0))
                    _log.info("[DMG_CALC] CONFUSION proxy: atk=%d <= def=%d, base_diff %d -> %d (atk×%.0f%%)",
                              atk, defense, orig_base_diff, base_diff, proxy_pct)
                _log.info("[DMG_CALC] CONFUSION: dmg_reduction=%.1f%%", confusion_dmg_reduction)
        
        # 2. 技能威力因子
        skill_power_val = getattr(skill_data, "power", 100) or 100
        skill_factor = skill_power_val / 100.0
        # skill_power_down debuff: 攻击者持有的SkillPower威力扣减debuff (S6 若雷 230384)
        # 多个skill_power_down debuff叠加（取和），按百分比扣减skill_factor
        _sp_down_pct = 0.0
        for _db in attacker.debuffs:
            if _db.effect_type == SkillEffectType.SKILL_POWER_DOWN.value:
                _sp_down_pct += float(getattr(_db, 'value', 0) or 0)
        if _sp_down_pct > 0:
            _orig_factor = skill_factor
            skill_factor = skill_factor * max(0.0, 1.0 - _sp_down_pct / 100.0)
            _log.info("[DMG_CALC] SKILL_POWER_DOWN: %.1f%% reduction -> factor %.4f -> %.4f",
                      _sp_down_pct, _orig_factor, skill_factor)
        # skill_power_up buff: 攻击者持有的スキル威力上昇buff（102303 イントロダクションライド130178）
        # 多个buff叠加（取和），按百分比提升skill_factor
        _sp_up_pct = 0.0
        for _bb in attacker.buffs:
            if _bb.effect_type == SkillEffectType.MODIFY_SKILL_POWER.value:
                _sp_up_pct += float(getattr(_bb, 'value', 0) or 0)
        if _sp_up_pct > 0:
            _orig_factor = skill_factor
            skill_factor = skill_factor * (1.0 + _sp_up_pct / 100.0)
            _log.info("[DMG_CALC] SKILL_POWER_UP: +%.1f%% -> factor %.4f -> %.4f",
                      _sp_up_pct, _orig_factor, skill_factor)
        _log.info("[DMG_CALC] step2_skill_factor: power=%.1f => factor=%.4f (after sp_down=%.1f%%)",
                  skill_power_val, skill_factor, _sp_down_pct)
        
        # 3. 属性克制因子
        skill_element = getattr(skill_data, "element", None) or attacker.element
        attr_factor = self._get_attribute_factor(skill_element, defender.element, attacker, defender)
        secondary_only = self._is_secondary_only_advantage(
            skill_element, attacker, defender, attr_factor)
        if secondary_only:
            # 220295 实测：单属性攻击者以自身属性仅克制防守方副属性时倍率为1.15，
            # 而非 _get_attribute_factor 合并主/副属性后的1.25。只在直接伤害路径收窄处理，
            # 不改变 _get_attribute_factor 本身，避免影响其它伤害路径/双属性攻击者。
            attr_factor = 1.15
            _log.info("[DMG_CALC] step3_attr_factor: single-element attacker only beats defender sub-element => factor=1.15")
        _log.info("[DMG_CALC] step3_attr_factor: atk_elem=%d def_elem=%d => factor=%.4f",
                  skill_element, defender.element, attr_factor)
        # 与原先 base_diff * skill_factor * attr_factor 的乘法分组保持一致；
        # 仅1.15(=23/20)分支对整数乘积做精确有理数乘法，避免二进制浮点把
        # floor(53960 * 1.15) 算成62053（精确值应为62054）。
        _base_skill = base_diff * skill_factor
        if (secondary_only and isinstance(_base_skill, (int, float))
                and math.isfinite(_base_skill)
                and 0 <= _base_skill < 2**48
                and _base_skill == int(_base_skill)):
            base_skill_attr = float((int(_base_skill) * 23) // 20)
        else:
            base_skill_attr = _base_skill * attr_factor
        
        # 5. 给予伤害倍率（根据技能伤害类型过滤）
        # character_type: 1=物理, 2=EN(能量), 3=敏捷(物理)
        char_type = getattr(attacker, 'character_type', 0)
        skill_damage_element = 2 if char_type == 2 else 1
        damage_dealt_mult = self._get_damage_dealt_multiplier(attacker, defender, damage_element=skill_damage_element)
        _log.info("[DMG_CALC] step4_dealt_mult: %.4f", damage_dealt_mult)
        
        # 6. 受击方增减伤倍率（根据技能伤害类型过滤）
        damage_received_mult = self._get_damage_received_multiplier(defender, damage_element=skill_damage_element, attacker=attacker)
        _log.info("[DMG_CALC] step5_received_mult: %.4f", damage_received_mult)

        # 7. 格挡(Guard)倍率
        guard_mult = self._get_guard_multiplier(defender, is_cover_damage=is_cover_damage)
        _log.info("[DMG_CALC] step6_guard_mult: %.4f", guard_mult)
        
        # 8. 多Hit + 暴击计算
        hit_count = getattr(skill_data, "hit_count", 1) or 1

        # 动态hit数：按目标持有的mark数追加hit（120176「断罪の時だ！」刻痕1つにつき1ヒット追加、上限+9）
        # 「付与されている」按**攻击宣言时已持有**的层数计（行动开始快照），
        # 同一次行动内 PS 刚赋予的刻痕不计入（否则220466会被自身PS2多加1hit）。
        _hcpm = getattr(skill_data, "hit_count_per_mark", None)
        if _hcpm and isinstance(_hcpm, dict) and defender is not None:
            _hcpm_mark = _hcpm.get('mark_name', '')
            _hcpm_max_extra = int(_hcpm.get('max_extra', 0) or 0)
            if _hcpm_mark:
                _hcpm_cnt = self._count_marks_for_hit_count_per_mark(defender, _hcpm_mark)
                _hcpm_extra = min(_hcpm_cnt, _hcpm_max_extra) if _hcpm_max_extra > 0 else _hcpm_cnt
                if _hcpm_extra > 0:
                    hit_count += _hcpm_extra
                    _log.info("[DMG_CALC] %s -> %s: hit_count_per_mark '%s' count=%d extra=%d -> hit_count=%d",
                              attacker.name, defender.name, _hcpm_mark, _hcpm_cnt, _hcpm_extra, hit_count)
        
        total_damage = 0
        hits = []
        hit_crits = []
        hit_evades = []
        hit_crit_factors = []  # 每hit实际暴击倍率（供RDPS归因直接读取，避免比值推断）
        is_any_crit = False
        crit_factor = 1.0
        hp_scaling_factor = 1.0
        
        crit_rate = self._calculate_crit_rate(attacker)
        bonus_crit = getattr(skill_data, "bonus_crit_rate", 0.0) or 0.0
        if bonus_crit > 0:
            crit_rate += bonus_crit / 100.0
        cannot_crit = getattr(skill_data, "cannot_crit", False) or False
        if not cannot_crit:
            for debuff in attacker.debuffs:
                if debuff.effect_type == SkillEffectType.CRITICAL_FORBIDDEN.value:
                    cannot_crit = True
                    _log.info("[DMG_CALC] %s: critical_forbidden debuff active -> cannot_crit=True", attacker.name)
                    break
        # force_crit: 强制必定暴击（无视暴击率和暴击禁止debuff）
        # 参考 リディアたいちょうのめいれい(110039) L11+ 後列横一列会心攻撃
        _fc = getattr(skill_data, "force_crit", False)
        force_crit = _fc if isinstance(_fc, bool) else False
        if force_crit:
            cannot_crit = False  # force_crit 覆盖 cannot_crit
            _log.info("[DMG_CALC] %s: force_crit=True, critical forced", attacker.name)
        _log.info("[DMG_CALC] step6_crit_loop: hit_count=%d crit_rate=%.4f cannot_crit=%s bonus_crit=%.1f force_crit=%s",
                  hit_count, crit_rate, cannot_crit, bonus_crit, force_crit)

        # 暗闇チェック（per-skill 一次判定）：攻撃者が暗闇debuffを持有する場合、指定確率でMISS
        # 暗闇はバフ「必中」の効果を無視し、指定確率でスキルの命中を操作
        # 複数の暗闇debuffは独立共存、各々独立して掷骰、いずれか命中即MISS（実MISS率 = 1 - ∏(1-pᵢ)）
        darkness_debuffs = [d for d in attacker.debuffs if d.effect_type == SkillEffectType.DARKNESS.value]
        if darkness_debuffs:
            darkness_miss = False
            for d_buff in darkness_debuffs:
                d_pct = getattr(d_buff, 'value', 0) or 0
                if self._decide_darkness_roll(attacker, d_pct, skill_data):
                    darkness_miss = True
                    _log.info("[DARKNESS_MISS] %s: darkness debuff (pct=%.1f%%) triggered MISS on skill %s -> %s",
                              attacker.name, d_pct, getattr(skill_data, 'skill_id', '?'), defender.name)
                    break
            if darkness_miss:
                # 全hit设置为闪避（MISS），伤害为0
                for i_hit in range(hit_count):
                    hits.append(0)
                    hit_crits.append(False)
                    hit_evades.append(True)
                _log.info("[DARKNESS_MISS] %s -> %s: all %d hits MISS due to darkness (no evade buff consumed)",
                          attacker.name, defender.name, hit_count)
                return DamageResult(
                    total_damage=0,
                    is_critical=False,
                    attribute_factor=1.0,
                    hit_details=[0] * hit_count,
                    hit_crits=[False] * hit_count,
                    hit_evades=[True] * hit_count,
                    calc_detail={"darkness_miss": True},
                )

        for i_hit in range(hit_count):
            # Per-hit evade check
            # 蓄力中不能回避
            evade_buffs = [b for b in defender.buffs if b.effect_type == SkillEffectType.EVADE.value and b.hit_limited > 0]
            if evade_buffs and not getattr(defender, 'is_charging', False):
                # 必中效果优先：攻击者持有sure_hit时，防御者的闪避不触发且不消耗
                sure_hit_buffs = [b for b in attacker.buffs if b.effect_type == SkillEffectType.SURE_HIT.value]
                if sure_hit_buffs:
                    _log.info("[EVADE_HIT] %s has sure_hit, %s's evade NOT triggered (hit[%d])",
                              attacker.name, defender.name, i_hit + 1)
                else:
                    ev_buff = evade_buffs[0]
                    # 概率回避判定: ev_buff.value > 0 时表示回避概率%（如60.0=60%）
                    # value为0或null时默认100%回避（向后兼容）
                    evade_chance = getattr(ev_buff, 'value', 0) or 0
                    if evade_chance <= 0:
                        # 默认100%回避（向后兼容）
                        evade_triggered = True
                    else:
                        evade_triggered = random.random() * 100 < evade_chance
                        _log.info("[EVADE_HIT] %s evade chance=%.1f%%, hit[%d] roll=%s",
                                  defender.name, evade_chance, i_hit + 1,
                                  "SUCCESS" if evade_triggered else "FAIL")

                    if evade_triggered:
                        ev_buff.hit_limited -= 1
                        _log.info("[EVADE_HIT] %s evades hit[%d] from %s! hit_limited=%d",
                                  defender.name, i_hit + 1, attacker.name, ev_buff.hit_limited)
                        if ev_buff.hit_limited <= 0:
                            defender.buffs = [b for b in defender.buffs if b.buff_id != ev_buff.buff_id]
                            _log.info("[EVADE_HIT] %s: Evade buff EXPIRED", defender.name)
                        # This hit is evaded
                        hits.append(0)
                        hit_crits.append(False)
                        hit_evades.append(True)
                        hit_crit_factors.append(1.0)
                        continue
                    # 回避失败：hit_limited不消耗，继续伤害计算

            # 4. 暴击因子 (每Hit独立)
            if cannot_crit:
                is_crit = False
                crit_factor = 1.0
            elif force_crit:
                # force_crit: 必定暴击（无视暴击率）
                is_crit = True
                crit_factor = 1.5 + self._get_crit_damage_bonus(attacker)
                is_any_crit = True
                _log.info("[DMG_CALC] %s: force_crit hit[%d] -> is_crit=True, crit_factor=%.3f",
                          attacker.name, i_hit + 1, crit_factor)
            else:
                # 设置暴击上下文（供crit_override使用）
                self._crit_context = {
                    'source': 'main_attack',
                    'attacker_name': attacker.name,
                    'attacker_id': attacker.unit_id,
                    'target_name': defender.name,
                    'target_id': defender.unit_id,
                    'skill_name': getattr(skill_data, 'name', ''),
                    'skill_id': getattr(skill_data, 'skill_id', 0),
                    'hit_number': i_hit + 1,
                    'total_hits': hit_count,
                    'cannot_crit': cannot_crit,
                }
                is_crit = self._check_crit(crit_rate)
                if is_crit:
                    crit_factor = 1.5 + self._get_crit_damage_bonus(attacker)
                    is_any_crit = True
                else:
                    crit_factor = 1.0
            
            # 计算单Hit伤害
            hp_scaling_bonus = getattr(skill_data, "hp_scaling_bonus", 0.0) or 0.0
            hp_scaling_factor = 1.0 + hp_scaling_bonus / 100.0 if hp_scaling_bonus > 0 else 1.0
            raw_damage = (
                base_skill_attr *
                crit_factor *
                damage_dealt_mult *
                damage_received_mult *
                guard_mult *
                hp_scaling_factor
            )

            final_hit_damage = math.floor(raw_damage)
            final_hit_damage = max(1, final_hit_damage)

            # 130160 サマータイム・ロマンス: HP阈值减伤 (dmg_taken_down_threshold)
            # 描述「自身の現在HPのX%を超えるダメージのみ{dmg}%減少させる」:
            # 若单次伤害 > threshold (current_hp × threshold_pct%) 则整个伤害按 value% 减免,
            # 否则不减伤。公式: actual = dmg × (1 - value/100) if dmg > threshold else dmg
            # hit_limited 控制可生效的hit次数 (1/2/3)，仅在减伤实际生效的hit消耗1次
            # （实战验证：低于阈值未减伤的受击不消耗次数，否则buff提前耗尽，
            #   后续超阈值伤害吃不到减伤）
            _dtd_reduced_ids = set()
            for _dtd_buff in defender.buffs:
                if _dtd_buff.effect_type != "dmg_taken_down_threshold":
                    continue
                # hit_limited>0: 次数消耗型(130160「Nヒットまで」)
                # hit_limited<=0: 时限型(130171「1ターンの間」无hit次数限制，
                #                 减伤不消耗次数、随duration到期由通用aura机制移除)
                _thr_pct = getattr(_dtd_buff, 'threshold_pct', 0) or 0
                _thr_base = getattr(_dtd_buff, 'threshold_base', 'current_hp') or 'current_hp'
                if _thr_base == 'max_hp':
                    _threshold = defender.max_hp * _thr_pct / 100.0
                else:
                    _threshold = defender.current_hp * _thr_pct / 100.0
                _reduction_val = DamageService._normalize_buff_value(_dtd_buff)
                if final_hit_damage > _threshold and _threshold > 0:
                    _orig_dtd = final_hit_damage
                    final_hit_damage = max(1, int(final_hit_damage * (1.0 - _reduction_val)))
                    _dtd_reduced_ids.add(_dtd_buff.buff_id)
                    _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: dmg %d -> %d (threshold=%.0f, reduction=%.1f%%)",
                              defender.name, _orig_dtd, final_hit_damage, _threshold, _reduction_val * 100)
                else:
                    _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: dmg %d <= threshold %.0f, no reduction",
                              defender.name, final_hit_damage, _threshold)

            # 混乱伤害减免：所有伤害按dmg_reduction%减少
            if confusion_dmg_reduction > 0:
                orig_final = final_hit_damage
                final_hit_damage = max(1, int(final_hit_damage * (1 - confusion_dmg_reduction / 100.0)))
                _log.info("[DMG_CALC] CONFUSION reduction: %d -> %d (-%.1f%%)",
                          orig_final, final_hit_damage, confusion_dmg_reduction)

            _log.info("[DMG_CALC]   hit[%d]: base_diff=%d skill_factor=%.4f attr_factor=%.4f crit_factor=%.2f dealt_mult=%.4f received_mult=%.4f guard_mult=%.4f hp_scaling=%.4f raw=%.2f final=%d",
                      i_hit + 1, base_diff, skill_factor, attr_factor, crit_factor,
                      damage_dealt_mult, damage_received_mult, guard_mult, hp_scaling_factor,
                      raw_damage, final_hit_damage)
            
            total_damage += final_hit_damage
            hits.append(final_hit_damage)
            hit_crits.append(is_crit)
            hit_evades.append(False)
            hit_crit_factors.append(crit_factor)

            # Hit-limited dmg_dealt_down debuff on attacker: 消耗1次后重算dealt_mult
            # 用于实现"1ヒット分の与ダメージを減少させる"（仅1 hit减伤）的精准减伤机制
            # 与attack_limited(per-skill)不同，hit_limited是per-hit消耗，多hit技能仅第1hit减伤
            attacker_hit_limited_dealt_debuffs = [
                d for d in attacker.debuffs
                if d.hit_limited > 0 and d.attack_limited <= 0
                and d.effect_type == SkillEffectType.DEALT_DAMAGE.value
            ]
            for d in attacker_hit_limited_dealt_debuffs:
                d.hit_limited -= 1
                _log.info("[HIT_LIMITED] %s: attacker debuff %s hit_limited %d->%d (after hit[%d])",
                          attacker.name, d.effect_type, d.hit_limited + 1, d.hit_limited, i_hit + 1)
                if d.hit_limited <= 0:
                    attacker.debuffs = [x for x in attacker.debuffs if x.buff_id != d.buff_id]
                    _log.info("[HIT_LIMITED] %s: attacker debuff %s EXPIRED (hit_limited reached 0)",
                              attacker.name, d.effect_type)
            # 若有消耗，重算dealt_mult供后续hit使用
            if attacker_hit_limited_dealt_debuffs:
                damage_dealt_mult = self._get_damage_dealt_multiplier(
                    attacker, defender, damage_element=skill_damage_element)
                _log.info("[HIT_LIMITED] %s: recalculated dealt_mult=%.4f for subsequent hits",
                          attacker.name, damage_dealt_mult)

            # 130160 サマータイム・ロマンス: dmg_taken_down_threshold buff hit_limited消耗
            # 仅在减伤实际生效的hit消耗1次（_dtd_reduced_ids），hit_limited归零时移除buff
            # 实战验证：低于阈值未减伤的受击不消耗次数
            _dtd_expired = []
            for _dtd_b in defender.buffs:
                if _dtd_b.effect_type != "dmg_taken_down_threshold":
                    continue
                if getattr(_dtd_b, 'hit_limited', 0) <= 0:
                    continue
                if _dtd_b.buff_id not in _dtd_reduced_ids:
                    continue
                _dtd_b.hit_limited -= 1
                _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: hit_limited %d->%d (after hit[%d])",
                          defender.name, _dtd_b.hit_limited + 1, _dtd_b.hit_limited, i_hit + 1)
                if _dtd_b.hit_limited <= 0:
                    _dtd_expired.append(_dtd_b.buff_id)
            if _dtd_expired:
                defender.buffs = [b for b in defender.buffs if b.buff_id not in _dtd_expired]
                _log.info("[DMG_TAKEN_DOWN_THRESHOLD] %s: %d buff(s) expired (hit_limited reached 0)",
                          defender.name, len(_dtd_expired))

            # 防守方 hit_limited 减伤 buff 的按 hit 消耗（「Nヒットまで被ダメージをX%減少」）。
            # 与上方 dmg_taken_down_threshold 的「仅减伤生效才消耗」不同，本类是
            # 「最多 N 次受击都减伤」：只要该 hit 实际命中了持有者就消耗 1 次。
            # 消耗后重算 damage_received_mult，使后续 hit 不再吃这次减伤。
            _def_hit_limited_consumed = False
            for _dhl_b in defender.buffs:
                if getattr(_dhl_b, 'hit_limited', 0) <= 0:
                    continue
                if _dhl_b.effect_type != SkillEffectType.RECEIVED_DAMAGE.value:
                    continue
                # 带 attack_limited 的走 per-skill 计数（由 aura 层处理），此处不重复消耗
                if getattr(_dhl_b, 'attack_limited', 0) > 0:
                    continue
                _dhl_b.hit_limited -= 1
                _def_hit_limited_consumed = True
                _log.info("[DEF_HIT_LIMITED] %s: buff %s hit_limited %d->%d (after hit[%d])",
                          defender.name, _dhl_b.name, _dhl_b.hit_limited + 1, _dhl_b.hit_limited, i_hit + 1)
                if _dhl_b.hit_limited <= 0:
                    defender.buffs = [x for x in defender.buffs if x.buff_id != _dhl_b.buff_id]
                    _log.info("[DEF_HIT_LIMITED] %s: buff %s EXPIRED (hit_limited reached 0)",
                              defender.name, _dhl_b.name)
            if _def_hit_limited_consumed:
                damage_received_mult = self._get_damage_received_multiplier(
                    defender, damage_element=skill_damage_element, attacker=attacker)
                _log.info("[DEF_HIT_LIMITED] %s: recalculated received_mult=%.4f for subsequent hits",
                          defender.name, damage_received_mult)

            # 暴击回调：在当前hit伤害计算完毕后调用，使后续hit能享受易伤效果
            # 回调可能修改defender的debuffs（如施加dmg_taken_up），需重算damage_received_mult
            if is_crit and on_crit_callback:
                on_crit_callback(attacker, defender, i_hit + 1)
                damage_received_mult = self._get_damage_received_multiplier(
                    defender, damage_element=skill_damage_element, attacker=attacker)
                _log.info("[DMG_CALC] on_crit_callback: recalculated received_mult=%.4f for subsequent hits",
                          damage_received_mult)

        _log.info("[DMG_CALC] RESULT: total=%d crit=%s hit_details=%s",
                  total_damage, is_any_crit, hits)

        calc_detail = {
            "atk": atk,
            "def_orig": self._calculate_final_stat(defender, "defense"),
            "def_after_penetrate": defense,
            "penetrate_pct": penetrate * 100,
            "ignore_def_pct": skill_ignore_def,
            "ignore_shield_pct": getattr(skill_data, 'ignore_shield', 0) or 0,
            "base_diff": base_diff,
            "skill_power": skill_power_val,
            "skill_power_after": skill_factor * 100,
            "skill_power_down_pct": _sp_down_pct,
            "skill_factor": skill_factor,
            "attr_factor": attr_factor,
            "crit_factor": crit_factor if hit_count == 1 else 1.0,
            "crit_rate": crit_rate,
            "hit_crit_factors": list(hit_crit_factors),
            "dealt_mult": damage_dealt_mult,
            "received_mult": damage_received_mult,
            "guard_mult": guard_mult,
            "hp_scaling": hp_scaling_factor,
            # 伤害属性（1=物理/2=EN，随攻击者character_type）：供RDPS归因按属性过滤
            # DealtDamage/ReceivedDamage乘区buff（如回忆卡30037的物理/EN各1.75%增伤）
            "damage_element": skill_damage_element,
        }

        return DamageResult(
            total_damage=total_damage,
            is_critical=is_any_crit,
            attribute_factor=attr_factor,
            hit_details=hits,
            hit_crits=hit_crits,
            hit_evades=hit_evades,
            calc_detail=calc_detail,
        )

    def _calculate_final_stat(self, unit: UnitState, stat_name: str) -> int:
        """计算战斗内最终属性: Base * (1 + Sum(百分比/100)) + Sum(固定值) —— 三类buff规则"""
        # max_ap 无 UnitState 字段：AP上限的基准值是 initial_active_point
        # （ResourceService.restore_ap/restore_ap_pp 原本直接读该字段）
        if stat_name == "max_ap":
            base_val = getattr(unit, "initial_active_point", 0)
        else:
            base_val = getattr(unit, stat_name, 0)

        if stat_name == "attack":
            target_effect = SkillEffectType.STATUS_ATTACK.value
        elif stat_name == "defense":
            target_effect = SkillEffectType.STATUS_DEFENSE.value
        elif stat_name == "speed":
            target_effect = SkillEffectType.STATUS_SPEED.value
        elif stat_name == "max_hp":
            target_effect = SkillEffectType.STATUS_MAX_HP.value
        elif stat_name == "max_ap":
            # StatusMaxAp（最大AP修正）：回忆卡 400262「1ターンの間、最大APを1増加させる」
            # 技能路径的等价效果 add_max_ap 直接改 initial_active_point，不创建 buff；
            # 回忆卡路径创建 StatusMaxAp buff，故此处按三类buff规则聚合使其生效。
            target_effect = SkillEffectType.STATUS_MAX_AP.value
        else:
            target_effect = SkillEffectType.STATUS_DEFENSE.value

        # 回忆卡固定HP上昇（400055等）在施加时已同步进 unit.max_hp/current_hp。
        # 它仍保留为 StatusMaxHp 的 memory buff 作记录，但属性计算不能再加一次。
        _stat_buffs = unit.buffs
        if stat_name == "max_hp":
            _stat_buffs = [b for b in unit.buffs if not getattr(b, 'max_hp_applied_to_base', False)]

        # 百分比buff/debuff：使用三类buff规则汇总 (value_tag=0)
        # 传递 unit 参数以启用 hp_ratio_dynamic_direct 缩放逻辑（如 130156 油断は禁物ですよ）
        multiplier = self._aggregate_buff_value_signed(_stat_buffs, unit.debuffs, target_effect, value_tag=0, unit=unit)

        # 固定值buff/debuff：同样使用三类buff规则汇总 (value_tag=1)
        fixed_add = self._aggregate_buff_value_signed(_stat_buffs, unit.debuffs, target_effect, value_tag=1, unit=unit)

        # 公式: Base * (1 + Sum(Percent)) + Sum(Fixed)
        final_val = base_val * (1.0 + multiplier) + fixed_add
        # mark_stat_bonus: 「闘志1つにつき攻撃力4%」类按mark数实时属性加成
        # （115302 ブレイブバレット120171/オーバーバースト120172「闘志」）
        # stat: 该buff适用的属性名（attack/defense/speed/max_hp）；per_mark_pct: 每枚加成%；
        # max_marks: 计入上限（0=不限）。mark数按持有者当前buffs+debuffs中同名MARK实时统计。
        final_val += self._calc_mark_stat_bonus(unit, stat_name)
        # ATK/DEF/SPD等属性最低为0，不允许负数
        return max(0, int(final_val))

    @staticmethod
    def _resolve_mark_rule(rule: dict, stat_name: str, unit: UnitState, seen_rules: set) -> float:
        """解析单条 mark_stat_bonus 规则，返回该规则的加成（已按 seen_rules 去重）。

        row 条件：规则仅对持有者对应前后排生效（如「真心」前列/後列两组加成）；
        mark 层数按同名 MARK 的 stack_count 之和统计，受 max_marks 钳制。
        """
        rule_row = rule.get('row')
        if rule_row:
            pos_name = getattr(getattr(unit, 'position', None), 'name', '') or ''
            is_front = 'FRONT' in pos_name
            if rule_row == 'front' and not is_front:
                return 0.0
            if rule_row == 'back' and is_front:
                return 0.0
        mark_name = rule.get('mark_name', '')
        per_pct = float(rule.get('per_mark_pct', 0) or 0)
        max_marks = int(rule.get('max_marks', 0) or 0)
        if not mark_name or per_pct == 0:
            return 0.0
        rule_key = (mark_name, stat_name, per_pct, max_marks, rule_row)
        if rule_key in seen_rules:
            return 0.0
        seen_rules.add(rule_key)
        cnt = 0
        for m in unit.buffs:
            if m.effect_type == SkillEffectType.MARK.value and getattr(m, 'name', '') == mark_name:
                cnt += int(getattr(m, 'stack_count', 1) or 1)
        for m in unit.debuffs:
            if m.effect_type == SkillEffectType.MARK.value and getattr(m, 'name', '') == mark_name:
                cnt += int(getattr(m, 'stack_count', 1) or 1)
        if max_marks > 0:
            cnt = min(cnt, max_marks)
        return per_pct * cnt

    def _calc_mark_stat_bonus(self, unit: UnitState, stat_name: str) -> float:
        """mark_stat_bonus实时加成（按持有mark数×每枚加成，受max_marks钳制）

        「闘志」等mark体系技能：mark被移除/耗尽时，属性加成立即按当前数重新计算
        （区别于申请时快照的 value_scales_with_self_mark_count）。
        规则由持有mark_stat_bonus的carrier buff提供（120171的atk_up/crit_dmg_up），
        mark的「个数」由同名MARK统计：
        - stackable的mark：每个独立实例算1层
        - 回忆卡 count=N 的mark：stack_count=N 算N层
        stat语义差异：
        - attack/defense/speed/max_hp: 每枚per_mark_pct%加成（乘基础值，返回绝对值加数）
        - crit_damage: 会心ダメージは絶対値ポイント加算（per_mark_pctをポイントとみなす）。
          返回值为「1.0=100%」单位的小数（如4枚×3=12ポイント=0.12），
          由 _get_crit_damage_bonus 直接加进暴击倍率（1.5+bonus）。
          不能返回 total_pct 原始值（会把12ポイント误当+1200%翻倍暴击伤害，fix: 3x bug）
        - dealt_damage: 与ダメージ乘区加数（正=增伤，负=减伤），返回 total_pct/100
        - heal_efficacy: 受疗乘区加数（正=受疗增加），返回 total_pct/100，
          由 _get_heal_received_multiplier 加进 net（100303「真心」前列 HP回復量+10%/枚）
        - taken_damage: 被ダメージ乘区加数（**正=减伤**，与 RECEIVED_DAMAGE 乘区
          「buff=减伤正值」约定一致），返回 total_pct/100，
          由 _get_damage_received_multiplier 加进 net（100303「真心」前列 被ダメージ-2.5%/枚）
        规则可选字段 row: "front"/"back" —— 仅当持有者处于对应前后排时该规则生效
        （100303「真心」按付与された味方の前列/後列編成切换加成组；站位战斗中不变）
        """
        total_pct = 0.0
        seen_rules = set()  # 同名mark_stat_bonusのcarrierが複数あっても1回だけ適用
        # 热路径：每场战斗调用数十万次，直接遍历两个列表避免 buffs+debuffs 拼接分配
        for b in unit.buffs:
            msb = getattr(b, 'mark_stat_bonus', None)
            if not msb:
                continue
            # 支持单规则(dict)或多规则(list of dict)：如「刻痕」同时降低攻撃力与与ダメージ
            rules = msb if isinstance(msb, list) else [msb]
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                if rule.get('stat', 'attack') != stat_name:
                    continue
                total_pct += DamageService._resolve_mark_rule(
                    rule, stat_name, unit, seen_rules)
        for b in unit.debuffs:
            msb = getattr(b, 'mark_stat_bonus', None)
            if not msb:
                continue
            rules = msb if isinstance(msb, list) else [msb]
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                if rule.get('stat', 'attack') != stat_name:
                    continue
                total_pct += DamageService._resolve_mark_rule(
                    rule, stat_name, unit, seen_rules)
        if total_pct == 0:
            return 0.0
        # crit_damage は絶対ポイントとして加算（per_mark_pct をポイントとみなす）
        # 但返回值必须是「1.0=100%」单位（/100），与attack路径返回绝对值加数的语义对齐。
        if stat_name == "crit_damage":
            _log.info("[DMG_CALC] %s mark_stat_bonus crit_damage: +%.1f pts", unit.name, total_pct)
            return total_pct / 100.0
        # dealt_damage: 与ダメージ乘区的加数（1.0=100%单位，正=增伤，负=减伤）
        # 如「刻痕」per_mark_pct=-5 → 每枚 -0.05，由 _get_damage_dealt_multiplier 加进 mult
        if stat_name == "dealt_damage":
            _log.info("[DMG_CALC] %s mark_stat_bonus dealt_damage: %.1f%%", unit.name, total_pct)
            return total_pct / 100.0
        # heal_efficacy: 受疗乘区加数（正=受疗增加）
        if stat_name == "heal_efficacy":
            _log.info("[DMG_CALC] %s mark_stat_bonus heal_efficacy: +%.2f%%", unit.name, total_pct)
            return total_pct / 100.0
        # taken_damage: 被ダメージ乘区加数（正=减伤，与RECEIVED_DAMAGE乘区buff约定一致）
        if stat_name == "taken_damage":
            _log.info("[DMG_CALC] %s mark_stat_bonus taken_damage: %.2f%%", unit.name, total_pct)
            return total_pct / 100.0
        base_val = getattr(unit, stat_name, 0)
        _log.info("[DMG_CALC] %s mark_stat_bonus %s: +%.1f%% (base=%d -> +%.0f)",
                  unit.name, stat_name, total_pct, base_val, base_val * total_pct / 100.0)
        return base_val * total_pct / 100.0


    def _get_attribute_factor(self, atk_attr: int, def_attr: int, attacker: UnitState,
                              defender: Optional[UnitState] = None) -> float:
        """
        计算属性克制系数（支持双属性）。

        单属性: 主属性克制 → 1.25 + advantage_damage
        双属性(500301等): 主属性克制 → 1.25 + bonus；副属性克制 → 1.15 + bonus；
                          两者都克制时取最大值（主属性优先）。
        防守方同样支持双属性: 防守方主/副属性任一被克制即构成克制。
        副属性只在攻击使用角色自身属性（skill_element == attacker.element）时参与。

        有利属性ダメージ修正（130191 開戦時戦況判定）：
        攻击者持有的 advantage_damage_up buff / advantage_damage_down debuff 会以
        百分点形式加算到同一个 bonus 上（与装备词条「有利属性ダメージ」口径一致），
        因此只在克制成立时生效（非克制攻击仍为 1.0）。
        """
        bonus = getattr(attacker, "advantage_damage", 0.0)
        # 有利属性ダメージ増減 buff/debuff（仅作用于克制成立的攻击）
        _adv_up = self._aggregate_buff_value_signed(
            attacker.buffs, attacker.debuffs, "AdvantageDamageUp", unit=attacker)
        _adv_down = self._aggregate_buff_value_signed(
            attacker.buffs, attacker.debuffs, "AdvantageDamageDown", unit=attacker)
        bonus += _adv_up + _adv_down   # down 侧为 debuff → signed 值为负
        # 攻击方主/副属性
        atk_main = atk_attr
        atk_sub = getattr(attacker, "sub_element", 0)
        # 副属性仅当攻击属性为角色主属性时参与
        if atk_sub and atk_main != getattr(attacker, "element", atk_main):
            atk_sub = 0
        # 防守方主/副属性
        defender_attrs = [def_attr]
        if defender is not None:
            d_sub = getattr(defender, "sub_element", 0)
            if d_sub:
                defender_attrs.append(d_sub)

        factor = 1.0
        # 主属性克制: 1.25 + bonus
        if any(self._check_element_advantage(atk_main, d) for d in defender_attrs if d):
            factor = max(factor, 1.25 + bonus)
        # 副属性克制: 1.15 + bonus
        if atk_sub and any(self._check_element_advantage(atk_sub, d) for d in defender_attrs if d):
            factor = max(factor, 1.15 + bonus)
        return factor

    def _is_secondary_only_advantage(self, skill_element: Any, attacker: UnitState,
                                     defender: UnitState, attr_factor: float) -> bool:
        """是否为「单属性攻击者以自身属性攻击，仅克制防守方副属性」的窄分支。

        限定条件（缺一不可）：
        - 攻击者无副属性，技能属性 == 攻击者主属性；
        - 攻守双方主属性均未被克制，仅克制防守方副属性；
        - 无额外有利属性修正：advantage_damage == 0，且不带 AdvantageDamageUp/Down buff/debuff；
        - _get_attribute_factor 当前返回1.25（确认命中“主/副合并”的旧分支）；
        - 攻守双方为不同阵营（直接伤害的正常情形）。
        """
        if attr_factor != 1.25:
            return False
        attacker_main = getattr(attacker, "element", None)
        defender_main = getattr(defender, "element", None)
        defender_sub = getattr(defender, "sub_element", None)
        attacker_sub = getattr(attacker, "sub_element", None)
        if (not isinstance(skill_element, int) or isinstance(skill_element, bool)
                or not (1 <= skill_element <= 6)):
            return False
        if any(not isinstance(x, int) or isinstance(x, bool) or not (1 <= x <= 6)
               for x in (attacker_main, defender_main, defender_sub)):
            return False
        if attacker_sub is not None and attacker_sub != 0:
            return False
        if skill_element != attacker_main:
            return False
        attacker_side = getattr(attacker, "side", None)
        defender_side = getattr(defender, "side", None)
        if attacker_side is None or defender_side is None or attacker_side == defender_side:
            return False
        if self._check_element_advantage(skill_element, defender_main):
            return False
        if not self._check_element_advantage(skill_element, defender_sub):
            return False
        bonus = getattr(attacker, "advantage_damage", None)
        if type(bonus) not in (int, float) or bonus != 0:
            return False
        for buff in tuple(getattr(attacker, "buffs", ()) or ()) + tuple(getattr(attacker, "debuffs", ()) or ()):
            if getattr(buff, "effect_type", None) in ("AdvantageDamageUp", "AdvantageDamageDown"):
                return False
        return True


    def _check_element_advantage(self, atk_element: int, def_element: int) -> bool:
        """
        判断是否属性克制
        1=火, 2=水, 3=风, 4=土, 5=光, 6=暗
        火(1) > 风(3) > 土(4) > 水(2) > 火(1)
        光(5) <-> 暗(6)
        """
        # 转为 Attribute Enum 比较安全
        try:
            a = Attribute(atk_element)
            d = Attribute(def_element)
        except ValueError:
            return False
            
        if a == Attribute.FIRE: return d == Attribute.WIND
        if a == Attribute.WIND: return d == Attribute.EARTH
        if a == Attribute.EARTH: return d == Attribute.WATER
        if a == Attribute.WATER: return d == Attribute.FIRE
        if a == Attribute.LIGHT: return d == Attribute.DARK
        if a == Attribute.DARK: return d == Attribute.LIGHT
        return False

    def _get_damage_dealt_multiplier(self, unit: UnitState, defender: Optional[UnitState] = None,
                                      damage_element: int = 0,
                                      defender_hp_for_condition: Optional[int] = None) -> float:
        """给予伤害倍率: 1.0 + Sum(三类buff) - Sum(三类debuff)

        Args:
            unit: 攻击者
            defender: 防御者（用于条件判断）
            damage_element: 伤害属性过滤 0=全属性(默认), 1=仅物理, 2=仅能量
            defender_hp_for_condition: 条件判断时使用的防御者HP（用于附魔伤害等场景，
                                       避免因直伤已扣减HP导致条件判断错误）
        """
        target_type = SkillEffectType.DEALT_DAMAGE.value

        attacker_hp_pct = unit.current_hp / unit.max_hp if unit.max_hp > 0 else 0

        # 使用三类buff规则汇总，但根据damage_element过滤
        mult = self._aggregate_buff_value_signed_filtered(
            unit.buffs, unit.debuffs, target_type, damage_element, unit=unit)

        # 条件性dmg_dealt_up buff：根据攻击者与防御者HP比例关系决定是否生效
        # - target_hp_ratio_lower_than_self: 仅当攻击者HP比例高于防御者时生效 (130122)
        # - target_hp_ratio_higher_than_self: 仅当防御者HP比例高于攻击者时生效 (130155 Lv11+)
        # 不满足条件时需从mult中扣除（_aggregate已加入）
        for buff in unit.buffs:
            if buff.effect_type == target_type:
                # 属性过滤
                buff_elem = getattr(buff, 'damage_element', 0)
                if damage_element != 0 and buff_elem != 0 and buff_elem != damage_element:
                    continue
                # 130122: 仅对HP比例低于自身的敌人生效（向后兼容hardcoded检查）
                if buff.source_skill_id == 130122 and defender is not None:
                    cond_hp = defender_hp_for_condition if defender_hp_for_condition is not None else defender.current_hp
                    defender_hp_pct = cond_hp / defender.max_hp if defender.max_hp > 0 else 0
                    if defender_hp_pct >= attacker_hp_pct:
                        val = self._normalize_buff_value(buff)
                        mult -= val
                # 130155 Lv11+: 仅对HP比例高于自身的敌人生效（flag-based）
                elif getattr(buff, 'target_hp_ratio_higher_than_self', False) and defender is not None:
                    cond_hp = defender_hp_for_condition if defender_hp_for_condition is not None else defender.current_hp
                    defender_hp_pct = cond_hp / defender.max_hp if defender.max_hp > 0 else 0
                    if defender_hp_pct <= attacker_hp_pct:
                        val = self._normalize_buff_value(buff)
                        mult -= val
                        _log.info("[DMG_DEALT_COND] %s: %s skipped (defender hp_pct=%.4f <= attacker=%.4f)",
                                  unit.name, buff.name, defender_hp_pct, attacker_hp_pct)

        # mark_stat_bonus(dealt_damage): 「刻痕」等mark按层降低/提升持有者的与ダメージ
        # per_mark_pct=-5 → mult 累加 -0.05×层数，实现「1つにつき与ダメージ5%減少」
        mult += self._calc_mark_stat_bonus(unit, 'dealt_damage')

        return 1.0 + mult

    def _get_damage_received_multiplier(self, unit: UnitState, damage_element: int = 0,
                                         attacker: UnitState = None) -> float:
        """受击方增减伤乘区: 1.0 - 减伤Buff总和 + 易伤Debuff总和（三类buff规则）

        Args:
            unit: 受击方
            damage_element: 伤害属性过滤 0=全属性(默认), 1=仅物理, 2=仅能量
            attacker: 攻击方，用于mark_condition条件检查
        """
        target_type = SkillEffectType.RECEIVED_DAMAGE.value

        _log.info("[DEBUG_RCVD] %s: checking buffs=%d debuffs=%d damage_element=%d",
                  unit.name, len(unit.buffs), len(unit.debuffs), damage_element)

        # 使用三类buff规则：buff = 减伤（负值），debuff = 易伤（正值）
        # 根据damage_element过滤dmg_taken_up/dmg_taken_down
        if damage_element != 0:
            net = self._aggregate_buff_value_signed_filtered(
                unit.buffs, unit.debuffs, target_type, damage_element, unit=unit, attacker=attacker)
        else:
            net = self._aggregate_buff_value_signed(unit.buffs, unit.debuffs, target_type, unit=unit, attacker=attacker)

        # mark_stat_bonus(taken_damage): 「真心」等mark按层数减伤（100303前列-2.5%/枚）
        # 正值=减伤（与buff约定一致，net增加→result=1-net减小）
        net += self._calc_mark_stat_bonus(unit, 'taken_damage')

        # 条件性dmg_taken_down buff：根据攻击者与受击者HP比例关系决定是否生效
        # - attacker_hp_ratio_gt_self: 仅当攻击者HP比例高于受击者时生效 (130103)
        # 不满足条件时需从net中扣除（_aggregate已加入）
        if attacker is not None:
            self_hp_pct = unit.current_hp / unit.max_hp if unit.max_hp > 0 else 0
            attacker_hp_pct = attacker.current_hp / attacker.max_hp if attacker.max_hp > 0 else 0
            for buff in unit.buffs:
                if buff.effect_type == target_type:
                    # 属性过滤
                    buff_elem = getattr(buff, 'damage_element', 0)
                    if damage_element != 0 and buff_elem != 0 and buff_elem != damage_element:
                        continue
                    # attacker_hp_ratio_gt_self: 攻击者HP比例 > 自身HP比例 时生效
                    if getattr(buff, 'attacker_hp_ratio_gt_self', False):
                        if attacker_hp_pct <= self_hp_pct:
                            val = self._normalize_buff_value(buff)
                            net -= val  # buff値は减伤(負値)，netから引くことで无効化
                            _log.info("[DMG_RCVD_COND] %s: %s skipped (attacker hp_pct=%.4f <= self=%.4f)",
                                      unit.name, buff.name, attacker_hp_pct, self_hp_pct)

        result = max(0.0, 1.0 - net)
        _log.info("[DEBUG_RCVD] %s: net=%.4f result=%.4f",
                  unit.name, net, result)
        return result

    def _get_shield_damage_multiplier(self, unit: UnitState, damage_element: int = 0) -> float:
        """「シールドで受けるダメージ」乘区（120193 / 120194 Lv11+）。

        与 _get_damage_received_multiplier 分开：只有 shield_damage_only=True 的
        ReceivedDamage 效果进入此乘区，正=护盾承伤增加（护盾被更快打穿），负=减少。

        返回「额外穿透比例」：实际 HP 伤害 = 原值 + shield_absorbed * 本返回值。
        """
        net = 0.0
        for container in (unit.buffs, unit.debuffs):
            for b in container:
                if b.effect_type != SkillEffectType.RECEIVED_DAMAGE.value:
                    continue
                if not getattr(b, 'shield_damage_only', False):
                    continue
                b_elem = getattr(b, 'damage_element', 0)
                if damage_element != 0 and b_elem != 0 and b_elem != damage_element:
                    continue
                # buff(减伤) → 负值；debuff(增伤) → 正值（与 _aggregate 的符号约定一致）
                val = self._normalize_buff_value(b)
                net += val if b.is_debuff else -val
        return net

    def _get_heal_received_multiplier(self, unit: UnitState) -> float:
        """受到治疗量乘区: 1.0 + ReceivedHealing buff总和 - ReceivedHealing debuff总和

        Args:
            unit: 被治疗方
        """
        target_type = SkillEffectType.RECEIVED_HEALING.value
        net = self._aggregate_buff_value_signed(unit.buffs, unit.debuffs, target_type)
        # mark_stat_bonus(heal_efficacy): 「真心」等mark按层数提升受疗（100303前列+10%/枚）
        net += self._calc_mark_stat_bonus(unit, 'heal_efficacy')
        result = max(0.0, 1.0 + net)
        _log.info("[HEAL_RCVD] %s: heal_efficacy net=%.4f result=%.4f",
                  unit.name, net, result)
        return result

    def _get_guard_multiplier(self, unit: UnitState, is_cover_damage: bool = False) -> float:
        """格挡(Guard)乘区: 1.0 - (旧版buff guard减伤 + 新版特殊机制guard减伤)
        - 旧版guard（130009等）：通过buff系统生效，不受is_cover_damage影响
        - 新版guard：通过unit.guard_active生效（guard_standalone区分两种语义）
          - 独立guard架势（230500/130095等，激活时技能无cover效果）：对所有伤害减伤
          - cover附带型（130034等）：仅cover转移伤害享受（直接攻击援护者不减免）
        """
        # 旧版guard：通过buff系统
        guard_reduction = self._aggregate_buff_value_signed(unit.buffs, unit.debuffs, SkillEffectType.GUARD.value)

        # 新版guard：unit.guard_active
        guard_active = getattr(unit, 'guard_active', False)
        if guard_active and not isinstance(guard_active, MagicMock):
            # 独立guard架势对所有伤害生效；cover附带型仅对cover转移伤害生效
            if getattr(unit, 'guard_standalone', False) or is_cover_damage:
                guard_rate = getattr(unit, 'guard_rate', 0.0)
                if not isinstance(guard_rate, MagicMock):
                    guard_reduction += guard_rate / 100.0

        return max(0.0, 1.0 - guard_reduction)

    def _calculate_crit_rate(self, unit: UnitState) -> float:
        """计算最终暴击率（三类buff规则）"""
        base_crit = unit.crit_rate
        t_type = SkillEffectType.STATUS_CRITICAL_CHANCE.value
        bonus = self._aggregate_buff_value_signed(unit.buffs, unit.debuffs, t_type)
        result = max(0.0, base_crit + bonus)
        _log.debug("[CRIT_RATE] %s: base=%.4f buff_bonus=%.4f final=%.4f",
                   unit.name, base_crit, bonus, result)
        return result

    def _check_crit(self, rate: float) -> bool:
        """判定暴击"""
        if self._crit_override_func is not None:
            ctx = self._crit_context.copy()
            ctx['crit_rate'] = rate
            return self._crit_override_func(ctx)
        return random.random() < rate

    def check_heal_crit(self, caster: UnitState, context: Dict = None) -> bool:
        """判定治疗暴击。暴击率引用治疗发起者，暴击时治疗量固定1.5倍。

        Args:
            caster: 治疗发起者
            context: 额外上下文（用于crit_override），如healer_name, target_name等
        """
        crit_rate = self._calculate_crit_rate(caster)
        return self._check_heal_crit_impl(crit_rate, caster, context)

    def check_heal_crit_with_rate(self, snapshot_crit_rate: float, context: Dict = None) -> bool:
        """判定HOT治疗暴击。使用快照暴击率。

        Args:
            snapshot_crit_rate: HOT创建时快照的暴击率
            context: 额外上下文（用于crit_override）
        """
        return self._check_heal_crit_impl(snapshot_crit_rate, None, context)

    def _check_heal_crit_impl(self, crit_rate: float, caster: Optional[UnitState] = None,
                               context: Dict = None) -> bool:
        """治疗暴击判定内部实现"""
        if self._crit_override_func is not None:
            ctx = {
                'source': 'heal',
                'attacker_name': context.get('healer_name', caster.name if caster else '') if context else (caster.name if caster else ''),
                'attacker_id': caster.unit_id if caster else '',
                'target_name': context.get('target_name', '') if context else '',
                'target_id': context.get('target_id', '') if context else '',
                'skill_name': context.get('skill_name', '') if context else '',
                'skill_id': context.get('skill_id', 0) if context else 0,
                'hit_number': 1,
                'total_hits': 1,
                'crit_rate': crit_rate,
                'cannot_crit': False,
            }
            return self._crit_override_func(ctx)
        return random.random() < crit_rate

    def _get_crit_damage_bonus(self, unit: UnitState) -> float:
        """暴击伤害倍率修正（三类buff规则）"""
        bonus = 0.0
        bonus += getattr(unit, "crit_damage", 0.0)
        # mark_stat_bonus: 「闘志1つにつき会心ダメージ3%」实时加成
        if unit.is_alive:
            bonus += self._calc_mark_stat_bonus(unit, 'crit_damage')

        t_type = SkillEffectType.CRITICAL_BONUS_MODIFICATION.value
        bonus += self._aggregate_buff_value_signed(unit.buffs, unit.debuffs, t_type)

        return bonus
