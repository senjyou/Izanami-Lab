#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
战斗流程主控制器 v2
src/combat_v2/battle_flow_controller.py

职责：
- 严格按照游戏流程执行战斗
- 协调各Service工作
- 管理行动阶段状态
"""

import sys
import re
import math
from typing import Optional, Dict, Any, List, Tuple, Set

from ..entities_v2.battlefield_state import BattlefieldState
from ..entities_v2.unit_state import UnitState, BuffState
from ..entities_v2.enums import UnitActionPhase, TriggerTiming, Position, SkillEffectType, AuraUpdateTiming, Side

from .services.resource_service import ResourceService
from .services.skill_service import SkillService
from .services.damage_service import DamageService
from .services.aura_service import AuraService
from .services.status_service import StatusService
from .services.target_service import TargetService
from .services.trigger_service import TriggerService, TriggerContext
from .services.action_axis_service import ActionAxisService
from .services.element_synergy import apply_element_synergy
from .battle_logger import battle_logger
from .battle_narrative import BattleNarrativeWriter

_log = battle_logger()

# 心色見つめるムードメーカー 的 EX技能 ID
_MOODMAKER_EX_SKILL_ID = 110069
_MOODMAKER_CHAR_BASE_ID = 145  # character_id // 1000 == 145

# 100303 隣歩む想い 的 AS2技能 ID「献身的な愛」（真心付与对象追踪）
_MAGOKORO_AS2_SKILL_ID = 120181
_MAGOKORO_CHAR_ID = 100303  # 隣歩む想い（base 100 下有多个角色，必须精确匹配）

# character_type → 叙事伤害类型（1/3=物理, 2=能量）
_DMG_TYPE_MAP = {1: "物理", 2: "能量", 3: "物理"}


class BattleConfig:
    def __init__(self, max_turns: int = 15, enable_rdps: bool = True,
                 enable_rdps_tracking: bool = False):
        self.max_turns = max_turns
        self.enable_rdps = enable_rdps
        # RDPS 追踪日志：单次模拟用，记录每次伤害归因的中间值，便于排查归因 bug
        self.enable_rdps_tracking = enable_rdps_tracking


class BattleFlowController:

    def __init__(self, battlefield: BattlefieldState, config: Optional[BattleConfig] = None,
                 data_loader: Any = None, narrative: Optional[BattleNarrativeWriter] = None):
        self.battlefield = battlefield
        self.config = config or BattleConfig()
        self.narrative = narrative

        # 初始化计分追踪器（常规战斗也追踪伤害/治疗统计）
        from .scoring_tracker import ScoringTracker
        self._scoring_tracker = ScoringTracker()
        self.battlefield.scoring_tracker = self._scoring_tracker

        # 初始化 RDPS 追踪器（可配置开关，默认开启）
        if getattr(self.config, 'enable_rdps', True):
            from .rdps_tracker import RDPSTracker
            self._rdps_tracker = RDPSTracker()
            self.battlefield.rdps_tracker = self._rdps_tracker
            if getattr(self.config, 'enable_rdps_tracking', False):
                self._rdps_tracker.enable_tracking()
        else:
            self._rdps_tracker = None
            self.battlefield.rdps_tracker = None

        if data_loader:
            self.data_loader = data_loader
        else:
            from ..data.data_loader import DataLoader
            self.data_loader = DataLoader()

        self.resource_service = ResourceService()
        self.target_service = TargetService()
        self.damage_service = DamageService()
        # 目标选择需要读取有效防御（含增减益）来定位「最高防御敌人所在横排」。
        self.target_service.damage_service = self.damage_service
        self.aura_service = AuraService()
        self.status_service = StatusService()

        # AP上限解析：让 ResourceService 的恢复/封顶逻辑感知 StatusMaxAp buff
        # （回忆卡 400262「1ターンの間、最大APを1増加させる」）
        self.resource_service.set_max_ap_resolver(
            lambda u: self.damage_service._calculate_final_stat(u, "max_ap")
        )
        # 叙事日志使用同一解析函数，保证「日志与实际行为一致」（project_rules 11.5）
        if self.narrative is not None and hasattr(self.narrative, 'set_max_ap_resolver'):
            self.narrative.set_max_ap_resolver(
                lambda u: self.resource_service.get_max_ap(u)
            )

        self.trigger_service = TriggerService()
        self.trigger_service.set_data_loader(self.data_loader)
        self.trigger_service.set_damage_service(self.damage_service)

        self.skill_service = SkillService(
            data_loader=self.data_loader,
            resource_service=self.resource_service,
            target_service=self.target_service,
            damage_service=self.damage_service,
            aura_service=self.aura_service,
            status_service=self.status_service,
            trigger_service=self.trigger_service,
        )
        # 付与者倒下 → 立即解除其施加的 source_death_remove 效果。
        # 延迟阵亡（_pending_deaths）只在技能结束时置 is_alive=False，但这类效果
        # 必须在 HP 归零瞬间失效，否则同一技能的后续 block 仍会吃到已死亡付与者的
        # debuff（实测：ニーナ atk_down -20% 导致「なにするかーーー！！」第二段
        # 142056，实战 167281）。
        self.skill_service.set_source_death_cleanup(
            self._remove_source_death_buffs_from_dead)

        self.action_axis = ActionAxisService()
        self.action_axis.set_damage_service(self.damage_service)
        self._acted_this_round = set()  # 当前轮次已行动的unit_id
        self._round_eligible_ids: set = set()  # 当前轮次初始行动单位集合
        self._unit_display_names: Dict[str, UnitState] = {}
        self._unit_id_map: Dict[str, UnitState] = {}
        self._deferred_crit_triggers: list = []

        # ── 自定义木桩复活（机制参照战术演习 boss 换阶段）──
        # 第一条命的「进场属性」快照（元素协同之后，作为倍率基准）
        self._dummy_revive_base: Dict[str, Dict[str, float]] = {}
        # 延迟输出的复活叙事（确保出现在💀阵亡通知之后）
        self._pending_revive_narrative: list = []
        # 由子类接管死亡钩子时（战术演习/复合演习走各自的阶段复活），置 False
        self._dummy_revive_enabled: bool = True

        # 追踪 心色見つめるムードメーカー EX技能110069「あったかいの、どうぞ♪」的目标选择
        self._ex_target_notes: list = []

        # 追踪 100303隣歩む想い AS2技能120181「献身的な愛」的目标选择
        self._as2_target_notes: list = []

        # 为 RDPS 追踪器注入 damage_service 和 battlefield 引用
        if self._rdps_tracker is not None:
            self._rdps_tracker.set_damage_service(self.damage_service)
            self._rdps_tracker.set_battlefield(self.battlefield)

    def _on_turn_start_effects(self, turn_number: int) -> None:
        """回合开始效果钩子（横幅之后、TURN_START 触发器之前）。

        供子类插入「回合开始时」的环境效果，如对抗压制战的 BOSS 継続回復。
        默认无操作。
        """
        pass

    def _pre_synergy_setup(self) -> None:
        """元素协同计算之前的钩子，供子类快照协同前属性（如基础max_hp）"""
        pass

    def _post_synergy_setup(self) -> None:
        """元素协同计算完成后的钩子，供子类覆写以覆盖单位初始状态（如HP/死亡）"""
        pass

    def _snapshot_dummy_revive_bases(self) -> None:
        """快照自定义木桩「第一条命」的进场属性，作为复活膨胀倍率的基准。

        必须在元素协同之后取：协同会按组队加成直接改写 max_hp/attack/defense，
        以协同前的面板为基准会让复活把组队加成重复乘一遍。
        """
        for unit in self.battlefield.get_all_units():
            if not getattr(self, "_dummy_revive_enabled", True):
                continue
            if getattr(unit, "revive_total", 0) <= 0:
                continue
            self._dummy_revive_base[unit.unit_id] = {
                "hp": float(unit.max_hp),
                "attack": float(unit.attack),
                "defense": float(unit.defense),
                "speed": float(unit.speed),
            }
            # 木桩阵亡与战术演习敌方一样属于「延迟倒下」（等技能结算结束才置
            # is_alive=False）。技能内的 target_survived 类条件由
            # SkillService._will_revive 单独处理，不切换全局 _tactical_exercise_mode，
            # 避免影响同场真实角色的判定口径。
            _log.info("[DUMMY_REVIVE] %s 复活配置: 次数=%d 倍率=%.2f + %.2f×/次（基准 HP=%d ATK=%d DEF=%d SPD=%d）",
                      unit.name, unit.revive_total, unit.revive_mult_start,
                      unit.revive_mult_step, int(unit.max_hp), unit.attack,
                      unit.defense, unit.speed)

    def _log_initial_state(self) -> None:
        """叙事头部输出后的钩子，供子类输出初始状态叙事（如开局即死的单位）"""
        pass

    def execute_battle(self) -> Dict[str, Any]:
        _log.info("[BATTLE] ============ 战斗开始 ============")

        self._pre_synergy_setup()
        apply_element_synergy(self.battlefield.get_all_units(), self.narrative)

        self._build_display_names()
        self._post_synergy_setup()
        self._snapshot_dummy_revive_bases()

        _log.info("[BATTLE] 我方阵容:")
        for u in self.battlefield.friend_team:
            _log.info("[BATTLE]   %s | HP=%d/%d ATK=%d DEF=%d SPD=%d",
                      u.name, u.current_hp, u.max_hp, u.attack, u.defense, u.speed)
        _log.info("[BATTLE] 敌方阵容:")
        for u in self.battlefield.enemy_team:
            _log.info("[BATTLE]   %s | HP=%d/%d ATK=%d DEF=%d SPD=%d",
                      u.name, u.current_hp, u.max_hp, u.attack, u.defense, u.speed)
        self.skill_service.set_battlefield(self.battlefield)

        if self.narrative:
            char_count = len(self.battlefield.get_all_units())
            skills = self.data_loader.load_character_skills()
            skill_count = sum(len(v) for v in skills.values()) if skills else 0
            self.narrative.header(self.battlefield.friend_team, self.battlefield.enemy_team,
                                  char_count, skill_count)
            self.narrative.battle_start()

        self._log_initial_state()

        self.battlefield.current_trigger_phase = TriggerTiming.BATTLE_START
        self._reset_simultaneous_limit_phase_flags()
        battle_start_actions = self.trigger_service.trigger_battle_start(self.battlefield)
        if self.narrative and battle_start_actions:
            self.narrative.wave_start("战斗开始触发")
        self._execute_global_trigger_actions(battle_start_actions)
        self.battlefield.current_trigger_phase = None

        wave_start_actions = self.trigger_service.trigger_wave_start(self.battlefield)
        if self.narrative and wave_start_actions:
            self.narrative.wave_start("波次开始触发")
        self._execute_global_trigger_actions(wave_start_actions)

        self._apply_memory_card_effects()

        battle_result = "TIMEOUT"
        winner = None

        for turn_number in range(1, self.config.max_turns + 1):
            self.battlefield.turn_number = turn_number
            if self._execute_turn(turn_number):
                battle_result = "FINISHED"
                break

        self.trigger_service.trigger_wave_end(self.battlefield)

        # 木桩复活次数用尽后仍处于死亡态的情况下，战斗判定的「敌方全灭」才成立；
        # 若还有剩余复活次数（例如在回合末尾才死亡、没走行动内钩子），这里补一次。
        self._revive_pending_dummy_deaths()

        alive_friends = [u for u in self.battlefield.friend_team if u.is_alive]
        alive_enemies = [u for u in self.battlefield.enemy_team if u.is_alive]
        if alive_friends and not alive_enemies:
            winner = "FRIEND"
        elif alive_enemies and not alive_friends:
            winner = "ENEMY"

        _log.info("[BATTLE] ============ 战斗结果 ============")
        _log.info("[BATTLE] 结果: %s | 回合数: %d | 胜者: %s",
                  battle_result, self.battlefield.turn_number, winner or "DRAW")
        _log.info("[BATTLE] 我方存活: %s",
                  ', '.join(u.name for u in alive_friends) if alive_friends else "全灭")
        _log.info("[BATTLE] 敌方存活: %s",
                  ', '.join(u.name for u in alive_enemies) if alive_enemies else "全灭")

        if self.narrative:
            self.narrative.battle_end(winner, self.battlefield.turn_number)

        # 构建统计结果
        battle_result_str = "UNKNOWN"
        if winner == "FRIEND":
            battle_result_str = "WIN"
        elif winner == "ENEMY":
            battle_result_str = "LOSS"

        score_result = self._scoring_tracker.build_result(
            total_turns=self.battlefield.turn_number,
            battle_result=battle_result_str,
            units=self.battlefield.get_all_units(),
        )

        result_dict = {
            "result": battle_result,
            "total_turns": self.battlefield.turn_number,
            "winner": winner,
            "score": score_result.to_dict(),
        }

        # 构建特殊备注信息（心色EX / 隣歩む想いAS2 等多角色追踪）
        result_dict["special_notes"] = self._build_special_notes()

        # 构建 RDPS 结果（若启用）
        if self._rdps_tracker is not None:
            rdps_result = self._rdps_tracker.build_result(
                units=self.battlefield.get_all_units(),
                memory_cards=self.battlefield.memory_cards,
            )
            result_dict["rdps"] = rdps_result.to_dict()
            if self._rdps_tracker.is_tracking_enabled():
                result_dict["rdps_tracking_log"] = self._rdps_tracker.get_tracking_log()

        return result_dict

    def _track_moodmaker_ex_targets(self, skill_result: Dict[str, Any]):
        """追踪心色見つめるムードメーカー EX技能110069 的友方目标选择。

        从 skill_result 的 effects_applied 中提取 aura 效果的目标名（去重），
        记录到 _ex_target_notes 列表。
        """
        targets = []
        seen_ids = set()
        for applied in skill_result.get("effects_applied", []):
            if applied.get("effect_type") != "aura":
                continue
            for aura in applied.get("auras", []):
                tid = aura.get("target_id")
                tname = aura.get("target")
                if tname and tid not in seen_ids:
                    seen_ids.add(tid)
                    targets.append(tname)
        if targets:
            self._ex_target_notes.append({
                "targets": targets,
            })

    def _find_moodmaker(self) -> Optional[UnitState]:
        """查找己方阵容中的心色見つめるムードメーカー（character_id // 1000 == 145）。"""
        for u in self.battlefield.friend_team:
            cid = getattr(u, 'character_id', 0)
            if cid and cid // 1000 == _MOODMAKER_CHAR_BASE_ID:
                return u
        return None

    def _track_magokoro_as2_targets(self, skill_result: Dict[str, Any],
                                    caster: Optional[UnitState] = None):
        """追踪100303隣歩む想い AS2技能120181「献身的な愛」的目标选择。

        120181 的全部效果（mark「真心」/perfect_evasion/sure_hit）都挂在同一个
        `ally_single_highest_damage_dealt` 目标上，但**每个效果独立掷黑暗/回避**：
        目标可能命中 mark 却被 sure_hit 命中，或 mark 被黑暗 MISS 而 sure_hit 生效。
        因此目标必须按优先级多级兜底，否则单看 mark 会把「只有 mark 被 MISS」的那一次
        记成空目标，GUI 汇总时该次使用序号就整个消失（实测 s7 st100 第2次只有 mark 被 MISS，
        `[免疫减益] 暴風小隊長 阻止了 «标记「真心」»` 与 `[获得增益] 暴風小隊長 «SureHit»`
        同时出现，而备注里 暴風小隊長 只剩 1、3、5-11 次）。

        目标提取优先级：
          1. mark「真心」——本技能名义上的主效果（正常情形均由此命中）
          2. 其它非自身 aura（sure_hit / perfect_evasion）——mark 被 MISS 但同目标另有生效
          3. `blocked` 摘要里的被阻止目标——全部效果都被阻止时，仍保留「本次选了谁」
          4. 空列表——连声明目标都拿不到时保持空，序号真实性由 GUI 侧仍照常计数

        记录到 _as2_target_notes 列表（每次使用一条）。该技能使用频率高，GUI按目标
        聚合展示使用序号，此处保持逐次记录的原始数据。
        """
        caster_id = getattr(caster, 'unit_id', None) if caster is not None else None

        def _mark_targets(applied_list) -> list:
            out, seen = [], set()
            for applied in applied_list:
                if applied.get("effect_type") != "aura":
                    continue
                for aura in applied.get("auras", []):
                    if not str(aura.get("effect", "")).startswith("标记「"):
                        continue
                    tid, tname = aura.get("target_id"), aura.get("target")
                    if tname and tid not in seen:
                        seen.add(tid)
                        out.append(tname)
            return out

        def _non_self_aura_targets(applied_list) -> list:
            """非自身代价的 aura 目标（sure_hit/perfect_evasion 等）。

            只排除「自身代价」——即该效果是**减益**且目标就是施法者本人（如 120181
            的 atk_down[self]）。注意不能简单地排除施法者 id：真心目标本身可能是
            隣歩む想い 自己（实战日志里出现过她给自己上 标记「真心」），那种情况仍需记录。
            """
            out, seen = [], set()
            for applied in applied_list:
                if applied.get("effect_type") != "aura":
                    continue
                for aura in applied.get("auras", []):
                    tid, tname = aura.get("target_id"), aura.get("target")
                    if not tname or tid in seen:
                        continue
                    if caster_id is not None and tid == caster_id and applied.get("is_debuff"):
                        continue  # 自身代价（减益打在自己身上）
                    seen.add(tid)
                    out.append(tname)
            return out

        def _blocked_targets(applied_list) -> list:
            """被阻止（黑暗/免疫/闪避）但已声明过目标的效果目标，同样排除自身代价。"""
            out, seen = [], set()
            for applied in applied_list:
                for b in applied.get("blocked", []) or []:
                    tid, tname = b.get("target_id"), b.get("target")
                    if not tname or tid in seen:
                        continue
                    if caster_id is not None and tid == caster_id and applied.get("is_debuff"):
                        continue  # 自身代价
                    seen.add(tid)
                    out.append(tname)
            return out

        applied_list = skill_result.get("effects_applied", []) or []
        targets = _mark_targets(applied_list)
        if not targets:
            targets = _non_self_aura_targets(applied_list)
        if not targets:
            targets = _blocked_targets(applied_list)
        self._as2_target_notes.append({"targets": targets})

    def _find_magokoro_char(self) -> Optional[UnitState]:
        """查找己方阵容中的隣歩む想い（character_id == 100303）。"""
        for u in self.battlefield.friend_team:
            if getattr(u, 'character_id', 0) == _MAGOKORO_CHAR_ID:
                return u
        return None

    def _build_special_notes(self) -> Optional[Dict[str, Any]]:
        """构建特殊备注信息（多角色追踪，按在场角色生成）。

        返回结构（无任何追踪角色在场时为 None）:
            {
                "moodmaker_ex": {  # 心色見つめるムードメーカー EX技能追踪
                    "char_name": str,
                    "ex_skill_name": str,
                    "ex_uses": [{"targets": [str, ...]}, ...],  # 每次EX使用的目标列表
                    "died": bool,        # 角色是否阵亡
                    "used_ex": bool,     # 是否使用过EX
                },
                "magokoro_as2": {  # 100303隣歩む想い AS2技能追踪
                    "char_name": str,
                    "skill_name": str,   # 献身的な愛
                    "skill_uses": [{"targets": [str, ...]}, ...],  # 每次AS2使用的目标列表
                    "used_skill": bool,  # 是否使用过AS2
                },
            }
        """
        notes: Dict[str, Any] = {}
        moodmaker = self._find_moodmaker()
        if moodmaker:
            notes["moodmaker_ex"] = {
                "char_name": moodmaker.name,
                "ex_skill_name": "あったかいの、どうぞ♪",
                "ex_uses": list(self._ex_target_notes),
                "died": not moodmaker.is_alive,
                "used_ex": len(self._ex_target_notes) > 0,
            }
        magokoro = self._find_magokoro_char()
        if magokoro:
            notes["magokoro_as2"] = {
                "char_name": magokoro.name,
                "skill_name": "献身的な愛",
                "skill_uses": list(self._as2_target_notes),
                "used_skill": len(self._as2_target_notes) > 0,
            }
        return notes or None

    def _execute_turn(self, turn_number: int) -> bool:
        _log.info("[TURN] ==================================================")
        _log.info("[TURN] 回合 %d 开始", turn_number)
        # 初始化延迟暴击触发器收集器（每回合重置）
        if not hasattr(self, '_deferred_crit_triggers'):
            self._deferred_crit_triggers = []
        self._deferred_crit_triggers.clear()

        if self.narrative:
            self.narrative.turn_start(turn_number, self.config.max_turns)

        self._restore_ap_pp_for_all()

        # 子类钩子：回合开始、横幅已出、资源已恢复后执行（如对抗压制战 BOSS 回血）
        # 放在这里而不是覆写 _execute_turn，是为了让叙事顺序正确：
        # 「第N回合」横幅 → 资源恢复 → 回合开始效果。
        self._on_turn_start_effects(turn_number)

        # 快照所有存活单位的冷却（用于回合结束冷却递减判断）
        self._turn_start_cooldowns_snapshot = {
            u.unit_id: dict(u.skill_cooldowns)
            for u in self.battlefield.get_all_units() if u.is_alive
        }

        if self.narrative:
            for u in self.battlefield.get_all_units():
                if u.is_alive:
                    self.narrative.resource_restore(self._get_display_name(u), u.current_ap,
                                                    self.resource_service.get_max_ap(u),
                                                    u.current_pp, u.initial_passive_point)

        # TURN_START触发器分两阶段执行：
        # Phase 1: 先制技能（is_preemptive）优先于非先制技能，先收集并执行
        # Phase 2: 在先制技能执行后重新收集非先制技能（状态可能已因先制技能改变）
        self.battlefield.current_trigger_phase = TriggerTiming.TURN_START

        # 回忆卡 turn_start / periodic_start 触发
        self._apply_memory_card_effects_by_trigger("turn_start")
        self._apply_memory_card_effects_by_trigger("periodic_start")

        # 同時発動制限新机制：回合开始时重置全局标志位
        self._reset_simultaneous_limit_phase_flags()

        preemptive_actions = self.trigger_service.trigger_turn_start_preemptive(self.battlefield)
        if self.narrative and preemptive_actions:
            for action in preemptive_actions:
                owner = action.instance.owner
                skill_data = self.data_loader.get_skill_by_id(action.skill_id)
                skill_name = skill_data.name if skill_data else "?"
                self.narrative.global_trigger(self._get_display_name(owner), skill_name, "回合开始")
        self._execute_global_trigger_actions(preemptive_actions)

        non_preemptive_actions = self.trigger_service.trigger_turn_start_non_preemptive(self.battlefield)
        if self.narrative and non_preemptive_actions:
            for action in non_preemptive_actions:
                owner = action.instance.owner
                skill_data = self.data_loader.get_skill_by_id(action.skill_id)
                skill_name = skill_data.name if skill_data else "?"
                self.narrative.global_trigger(self._get_display_name(owner), skill_name, "回合开始")
        self._execute_global_trigger_actions(non_preemptive_actions)
        self.battlefield.current_trigger_phase = None

        # グローバル触发器（turn_start/memory_card）で付与されたbuffのjust_appliedをクリア
        # これらは行動中に付与されたものではないため、最初の行動終了時に正常に減算されるべき
        # （just_appliedは「当次行動中に付与されたbuffを递減から保護」する仕組みだが、
        #   グローバル触发器は行動中ではないため保護対象外）
        for u in self.battlefield.get_all_units():
            for b in u.buffs + u.debuffs:
                b.just_applied = False
            # ダメージリンク（独立存储）も同様にjust_appliedをクリア
            for entry in u.damage_links:
                entry.just_applied = False

        round_in_turn = 0
        while True:
            self.action_axis.generate_action_axis(self.battlefield)
            if self.action_axis.is_empty():
                break

            # 记录本轮初始行动单位集合，本轮内不允许添加新单位
            # 避免复活/EP满的单位在当轮被加入行动轴
            self._round_eligible_ids = {u.unit_id for u in self.action_axis.action_axis}

            round_in_turn += 1
            self._acted_this_round.clear()
            _log.info("[ROUND] 回合 %d 第 %d 轮 开始", turn_number, round_in_turn)

            if self.narrative:
                self.narrative.action_axis_display([self._get_display_name(u) for u in self.action_axis.action_axis])

            while not self.action_axis.is_empty():
                unit = self.action_axis.get_next_unit()
                if not unit:
                    break

                self._acted_this_round.add(unit.unit_id)
                self.battlefield.total_actions += 1
                self._execute_unit_action(unit, turn_number)

                if self._check_battle_end():
                    return True

                self.action_axis.resort_action_axis()
                # 本轮内不允许添加新单位（复活/EP满的单位等下一轮）
                self.action_axis.action_axis = [
                    u for u in self.action_axis.action_axis
                    if u.unit_id in self._round_eligible_ids
                ]

                if self.narrative and not self.action_axis.is_empty():
                    self.narrative.action_order(self._get_display_name(unit), [self._get_display_name(u) for u in self.action_axis.action_axis])

                self._process_aura_expiry(unit)

                all_alive = [u for u in self.battlefield.friend_team + self.battlefield.enemy_team if u.is_alive]
                hp_line = ' | '.join(f"{u.name}:{u.current_hp}/{u.max_hp}" for u in all_alive)
                _log.info("[HP] %s", hp_line)

        self.battlefield.current_trigger_phase = TriggerTiming.TURN_END

        # 回忆卡 turn_end / periodic_end 触发
        self._apply_memory_card_effects_by_trigger("turn_end")
        self._apply_memory_card_effects_by_trigger("periodic_end")

        # 同時発動制限新机制：回合结束时重置全局标志位
        self._reset_simultaneous_limit_phase_flags()

        turn_end_actions = self.trigger_service.trigger_turn_end(self.battlefield)
        if self.narrative and turn_end_actions:
            for action in turn_end_actions:
                owner = action.instance.owner
                skill_data = self.data_loader.get_skill_by_id(action.skill_id)
                skill_name = skill_data.name if skill_data else "?"
                self.narrative.global_trigger(self._get_display_name(owner), skill_name, "回合结束")
        self._execute_global_trigger_actions(turn_end_actions)
        self.battlefield.current_trigger_phase = None

        # グローバル触发器（turn_end/memory_card）で付与されたbuffのjust_appliedをクリア
        # グローバル触发器は行動中ではないため、just_applied保護は不要
        # 次ターンの最初の行動終了時に正常にdurationが減算されるようにする
        # （例: グローリーコール(130022)のatk_up buff duration=2が
        #   次ターン2行動で正常に消失するように）
        for u in self.battlefield.get_all_units():
            for b in u.buffs + u.debuffs:
                b.just_applied = False
            # ダメージリンク（独立存储）も同様にjust_appliedをクリア
            for entry in u.damage_links:
                entry.just_applied = False

        # 回合结束冷却递减 (cooldown_update_timing: 1)
        snapshot = getattr(self, '_turn_start_cooldowns_snapshot', {})
        for u in self.battlefield.get_all_units():
            if u.is_alive:
                self.skill_service.update_turn_end_cooldowns(u, snapshot.get(u.unit_id, {}))
                # 回合制buff/debuff持续时间递减 (duration_type="turn"，如damage_link)
                self.aura_service.process_turn_end(u)
                # 清理过期buff/debuff
                self.aura_service.check_expiration(u, self.battlefield.get_all_units())

        if self.narrative:
            all_alive = [u for u in self.battlefield.friend_team + self.battlefield.enemy_team if u.is_alive]
            self.narrative.turn_end_summary(all_alive, self._unit_display_names)

        return False

    def _execute_unit_action(self, unit: UnitState, turn: int) -> None:
        # 行动轴在轮初生成；若该单位排队期间已因DOT/反击等阵亡，不得再执行
        # 回合开始的HoT/DOT结算或行动。否则死者还会被回血/继续耗状态。
        if not unit.is_alive:
            _log.info("[ACT] %s is dead before its action starts, skip", unit.name)
            return
        self.battlefield.round_number += 1

        # 同時発動制限新机制：单位行动开始时重置全局标志位（AS执行前阶段开始）
        self._reset_simultaneous_limit_phase_flags()

        # 130158 ヒートアップ・ラブ: 重置所有单位的 _damage_taken_in_action
        # 该字段在 skill_service 伤害结算时累加，供 damage_taken_in_action_percent 条件检查
        # 每次单位行动开始时清零，确保只追踪当次行动中受到的伤害
        for _u in self.battlefield.get_all_units():
            _u._damage_taken_in_action = 0

        # once_per_action: 「一次行动」的边界 = 行动单位变化。
        # 行动单位自本行起不变，直到下一个单位进入 _execute_unit_action，
        # 因此同一行动内其他单位的追击（如 after_ally_as_attack 追撃）仍属同一行动，
        # 其 once_per_action PS 会被拦截；进入下一个单位行动时才清空并重新允许触发。
        self._reset_once_per_action_records(unit)

        # 220466 断罪の時だ！等 hit_count_per_mark：快照「行動開始時」的mark层数。
        # 必须在下方 before_skill_use / before_ally_as_attack 窗口（PS可对攻击目标追加mark）
        # 之前取快照，使「対象に付与されている刻痕1つにつき1ヒット」按攻击宣言时的持有数计，
        # 同一次行动内刚赋予的刻痕不计入本次攻击的hit数。
        self.damage_service.snapshot_mark_counts_at_action_start(self.battlefield)

        # 更新所有存活单位的prev_hp_percent为当前HP百分比
        # 修复: 行动间治疗（HOT/技能治疗）后prev_hp_percent未更新，
        # 导致下次DOT降血时阈值跨越检测失效（如「再起律動」不触发）
        for u in self.battlefield.get_all_units():
            if u.is_alive and u.max_hp > 0:
                u.prev_hp_percent = (u.current_hp / u.max_hp) * 100

        _log.info("[ACT] --------------------------------------------------")
        _log.info("[ACT] T%dR%d %s (HP:%d/%d AP:%d EP:%d/%d) 开始行动",
                  turn, self.battlefield.round_number, unit.name, unit.current_hp, unit.max_hp,
                  unit.current_ap, unit.current_ep, unit.max_extra_point)

        unit.action_phase = UnitActionPhase.CHECKING_STATUS

        if self.narrative:
            self.narrative.unit_action_start_display(self._get_display_name(unit), unit.current_ap,
                                                      self.resource_service.get_max_ap(unit),
                                                      unit.current_pp, unit.initial_passive_point,
                                                      unit.current_ep, unit.max_extra_point)

        self._check_and_apply_status_effects(unit)

        # 检测DOT（炎上/毒/行動時ダメージ）导致的死亡，触发击杀触发器
        self._handle_dot_deaths()

        pre_action_cooldowns = dict(unit.skill_cooldowns)

        if not self._can_act(unit):
            reason = ""
            if not unit.is_alive:
                reason = "已阵亡"
            elif unit.is_stunned:
                reason = "眩晕"
            elif unit.is_frozen:
                reason = "冰冻"
            if self.narrative:
                self.narrative.standby(self._get_display_name(unit), reason)
            self._execute_standby(unit)
            self.skill_service.update_action_cooldowns(unit, pre_action_cooldowns)
            return

        # 蓄力完成：如果单位正在蓄力中，执行蓄力效果
        # 蓄力释放视为AS技能攻击，执行与普通AS相同的5阶段post-skill trigger流程
        if unit.is_charging and unit.charge_skill_id:
            self._execute_charge_release(unit, pre_action_cooldowns)
            return

        selected_skill = self.skill_service.select_skill(unit)

        if selected_skill is None:
            _log.info("[ACT]   %s 无可选技能, 待机", unit.name)
            if self.narrative:
                self.narrative.standby(self._get_display_name(unit), "无可选技能")
            self._execute_standby(unit)
            self.skill_service.update_action_cooldowns(unit, pre_action_cooldowns)
            return

        meta = self.data_loader.get_skill_by_id(selected_skill)
        skill_name = meta.name if meta else f"Skill_{selected_skill}"
        resolved = self.skill_service._resolver.resolve(selected_skill, unit.skill_levels.get(selected_skill, 1))
        skill_type = resolved.skill_type if resolved else (meta.skill_type if meta else 1)

        _log.info("[ACT]   %s 使用技能 [%s] (ID=%d)", unit.name, skill_name, selected_skill)

        if not self.skill_service.check_skill_cost(unit, selected_skill):
            _log.info("[ACT]   %s 资源不足，待机", unit.name)
            if self.narrative:
                self.narrative.standby(self._get_display_name(unit), "资源不足")
            self._execute_standby(unit)
            self.skill_service.update_action_cooldowns(unit, pre_action_cooldowns)
            return

        if self.narrative:
            if skill_type == 3 and unit.current_ep >= unit.max_extra_point:
                self.narrative.ep_full(self._get_display_name(unit))
            self.narrative.unit_hp_status(unit, self._get_display_name(unit))
            self.narrative.skill_prepare(unit, skill_name, skill_type, self._get_display_name(unit))

        if not self.skill_service.deduct_skill_cost(unit, selected_skill):
            _log.info("[ACT]   %s 资源扣除失败，待机", unit.name)
            if self.narrative:
                self.narrative.standby(self._get_display_name(unit), "资源扣除失败")
            self._execute_standby(unit)
            self.skill_service.update_action_cooldowns(unit, pre_action_cooldowns)
            return

        if self.narrative:
            cost = meta.resource_cost if meta else 1
            self.narrative.resource_deduct(self._get_display_name(unit), skill_type, cost,
                                           unit.current_ap, self.resource_service.get_max_ap(unit),
                                           unit.current_pp, unit.initial_passive_point,
                                           unit.current_ep, unit.max_extra_point)

        unit.action_phase = UnitActionPhase.BEFORE_SKILL

        if skill_type != 3:
            trigger_actions = self.trigger_service.trigger_before_skill_use(unit, selected_skill, self.battlefield)
            self._execute_trigger_actions(trigger_actions, unit)

            # before_ally_as_attack 仅在AS技能(skill_type=1)时触发
            if skill_type == 1:
                ally_trigger_actions = self.trigger_service.trigger_before_ally_as_attack(unit, selected_skill, self.battlefield)
                self._execute_trigger_actions(ally_trigger_actions, unit)

        units_before = set(u.unit_id for u in self.battlefield.get_all_units() if u.is_alive)

        # 初始化暴击触发收集器：所有crit triggers统一收集，在复活后执行
        self._deferred_crit_triggers = []

        # 蓄力技能：不立即执行效果，标记为蓄力状态，下次行动时执行
        # 检测条件：features包含32(RequiresCharging)
        # 注意：skill_kind==3表示debuff技能（如atk_down），不是蓄力技能
        is_charge_skill = skill_type == 1 and meta and (meta.features & 32)
        if is_charge_skill:
            if self._start_charging(unit, selected_skill, skill_name, skill_type, pre_action_cooldowns):
                return

        # 同時発動制限：攻方前置窗口（before_skill_use / before_ally_as_attack）到此结束，
        # execute_skill 内部将进入守方反应窗口（before_enemy_as_attack / before_any_attacked /
        # before_as_attacked 三连，游戏逻辑上的同一时机）。两个窗口各自独立计算
        # simultaneous_limit 名额：攻方辅助PS（如追撃符130051）触发后不应占用守方
        # 格挡/援护PS（如230500ランパートシャッター+）的发动名额（实测双方都会发动）。
        self.trigger_service._simultaneous_limit_triggered_in_phase = False

        skill_result = self.skill_service.execute_skill(
            caster=unit,
            skill_id=selected_skill,
            battlefield=self.battlefield,
            skip_cost=True,
            defer_crit_triggers=True,
        )

        # 追踪 心色見つめるムードメーカー EX技能110069 的目标选择
        if selected_skill == _MOODMAKER_EX_SKILL_ID and skill_result.get("success"):
            self._track_moodmaker_ex_targets(skill_result)

        # 追踪 100303隣歩む想い AS2技能120181「献身的な愛」的目标选择
        if (selected_skill == _MAGOKORO_AS2_SKILL_ID and skill_result.get("success")
                and getattr(unit, 'character_id', 0) == _MAGOKORO_CHAR_ID):
            self._track_magokoro_as2_targets(skill_result, unit)

        # 同一行动内的 post-AS 追击（130184等）仍属于本次已付费代受的攻击行动：
        # 实机 VP09/R6 两次伤害均继续由同一代受者承受，因此不能在AS主结算后
        # 立即清掉 cover/guard。统一延后到本行动结束的 _cleanup_guard_buffs(...,
        # action_ended=True)；单次独立 PS 的清理点保持不变。

        # 充能技能检测：如果AS技能的Features包含RequiresCharging(32)，触发on_ally_charge_use
        # 注意：蓄力技能已在上方提前处理，此处保留用于非蓄力的充能检测
        if skill_type == 1 and meta and (meta.features & 32):
            _log.info("[CHARGE] %s: 充能技能 [%s] (Features=%d, RequiresCharging=True)",
                      unit.name, skill_name, meta.features)
            charge_actions = self.trigger_service.trigger_ally_charge_use(unit, self.battlefield)
            if charge_actions:
                self._execute_trigger_actions(charge_actions, unit)

        # SAFETY: 确保所有HP<=0的单位都被标记为死亡（兜底保护）
        # 防止_pending_deaths因嵌套save/restore导致部分死亡未处理
        forced_dead = []
        for u in self.battlefield.get_all_units():
            if u.unit_id in units_before and u.current_hp <= 0 and u.is_alive:
                u.is_alive = False
                forced_dead.append(u.name)
                _log.info("[SAFETY] Forcing is_alive=False for %s (HP=%d/%d)", u.name, u.current_hp, u.max_hp)
        if forced_dead:
            _log.info("[SAFETY] Forced dead units: %s", forced_dead)

        # 1. 先输出AS技能的叙事日志（伤害、治疗等），确保AS伤害日志在PS之前
        damaged_targets = []
        if skill_result.get("success"):
            damaged_targets = self._log_narrative_effects(unit, skill_result, skill_name, skill_type, selected_skill)

        # 同時発動制限新机制：AS执行后阶段开始，重置全局标志位（timing 4: AS執行後行動終了前）
        # 与 timing 3 (AS執行前) 独立，before-AS 的 simultaneous_limit 不影响 after-AS 的 PS
        self._reset_simultaneous_limit_phase_flags()

        # 2. 检测新阵亡单位
        newly_dead = []
        for u in self.battlefield.get_all_units():
            if u.unit_id in units_before and not u.is_alive:
                newly_dead.append(u)

        # 3. 输出死亡通知（在复活逻辑之前，确保💀在复活叙事之前）
        if self.narrative:
            for u in newly_dead:
                if not u.is_death_notified:
                    self.narrative.death(self._get_display_name(u))
                    u.is_death_notified = True

        # 4. 死亡触发器（PAWN_DIED/PAWN_KILLED/PAWN_ANY_KILL/HP_BELOW/UNIT_COUNT_BELOW）
        if newly_dead:
            death_actions = self.trigger_service.trigger_pawn_died(newly_dead, self.battlefield, killer=unit)
            self._execute_trigger_actions(death_actions, unit)
            kill_actions = self.trigger_service.trigger_pawn_killed(unit, self.battlefield)
            self._execute_trigger_actions(kill_actions, unit)
            any_kill_actions = self.trigger_service.trigger_pawn_any_kill(unit, self.battlefield)
            self._execute_trigger_actions(any_kill_actions, unit)

            # 4.3 回忆卡 on_any_kill（敌方被击杀）→400247 等
            if self.battlefield.memory_cards:
                self._apply_memory_card_effects_by_trigger("on_any_kill", actor=unit, target=unit)

            hp_below_actions = self.trigger_service.trigger_hp_below(self.battlefield)
            # 回忆卡 hp_below（400287「味方のHPが50%以下になった際に発動」）
            self._apply_memory_card_hp_below_trigger()
            self._execute_global_trigger_actions(hp_below_actions)

            cumulative_dmg_actions = self.trigger_service.trigger_cumulative_damage(self.battlefield)
            if cumulative_dmg_actions:
                self._execute_global_trigger_actions(cumulative_dmg_actions)

            unit_count_actions = self.trigger_service.trigger_unit_count_below(self.battlefield)
            self._execute_global_trigger_actions(unit_count_actions)

            # 4.5-4.8 清除死亡单位施加的效果（高揚mark / damage_link / heal_link /
            #        source_death_remove标志的buff・debuff）
            self._remove_caster_death_effects(newly_dead)

            # 5. 钩子：击杀触发器处理完毕后，允许子类（如战术演习）在此执行复活等逻辑
            self._on_deaths_resolved(newly_dead)

        # 6. 输出复活叙事（在_on_deaths_resolved复活逻辑之后，确保复活叙事在死亡通知之后）
        if newly_dead and self.narrative:
            self._on_death_narrative_complete(newly_dead)

        # 7. 暴击触发PS：收集AS技能的pending_crit_triggers，与PS产生的crit triggers统一在复活后执行
        as_pending_crit = skill_result.get("pending_crit_triggers", [])
        if as_pending_crit:
            self._deferred_crit_triggers.extend(as_pending_crit)
            _log.info("[CRIT_COLLECT] AS skill: collected %d crit triggers (total=%d)",
                      len(as_pending_crit), len(self._deferred_crit_triggers))

        if skill_result.get("success"):
            had_aura = any(
                applied.get("effect_type") in ("aura", "add_status")
                for applied in skill_result.get("effects_applied", [])
            )

            # AS技能使用次数计数：无论是否造成伤害都需更新（如支援型AS技能 120111/120112）
            # 必须在收集 skill_count_actions 之前更新，以确保 on_skill_use_count 触发器（如 130119/130081）能正确匹配
            # 注意：此更新需在调用 _collect_and_run_post_as_triggers 之前完成
            if skill_type == 1:
                unit.skill_use_count[selected_skill] = unit.skill_use_count.get(selected_skill, 0) + 1
                _log.info("[SKILL_COUNT] AS skill_use_count updated: %s skill[%d] -> count=%d, full=%s",
                          unit.name, selected_skill, unit.skill_use_count[selected_skill], dict(unit.skill_use_count))

            # ===== debuff付与触发（on_debuff_applied）=====
            # 时序：付与者スキルがデバフを付与 → 被付与者の on_debuff_applied 反応 →
            #       攻撃者の AS後追撃トリガー(Phase1-3)
            # 必须晚于 _on_deaths_resolved（确保被击杀后复活的目标能触发自身PS），
            # 但必须早于 _collect_and_run_post_as_triggers / 非AS触发器，
            # 否则会出现「ストレラ(Phase2 AFTER_ALLY_AS_ATTACK) が先、
            # おたすけもとむ(PAWN_RECEIVED_AURA) が後」的时序倒错。
            if had_aura:
                aura_target_ids, new_knockout_target_ids, applied_debuff_types = \
                    self._collect_debuff_trigger_data(skill_result)
                _log.info("[AURA_TRIGGER] aura_target_ids=%s new_knockout_target_ids=%s applied_debuff_types=%s",
                          aura_target_ids, new_knockout_target_ids, applied_debuff_types)
                if aura_target_ids:
                    aura_actions = self.trigger_service.trigger_pawn_received_aura(
                        self.battlefield, aura_target_ids, actor=unit,
                        new_knockout_target_ids=new_knockout_target_ids,
                        applied_debuff_types=applied_debuff_types)
                    _log.info("[AURA_TRIGGER] aura_actions=%d, primary_targets=%s",
                              len(aura_actions),
                              [a.parameters.get('primary_target').name if hasattr(a, 'parameters') and a.parameters.get('primary_target') else None for a in aura_actions])
                    self._execute_trigger_actions(aura_actions, unit)

            if skill_type == 1:
                # AS技能：调用统一的5阶段post-skill trigger流程
                # _collect_and_run_post_as_triggers 内部根据 damaged_targets 自动分支：
                # - 伤害型路径：执行 hp_below + Phase1a-pre(累計傷害) + Phase1a(被攻撃反応+自身行動後発動)
                #   + Phase1a-crit(暴撃) + Phase1b(技能使用次数) + Phase2(AS攻撃後追撃) + Phase3(主动技能结束后)
                # - 非伤害型路径：跳过被攻撃反応/追撃，仅处理 Phase1a-pre(自傷累計) + Phase1a(自身行動後)
                #   + Phase1a-crit(暴撃) + Phase1b(技能使用次数) + Phase2(空) + Phase3(主动技能结束后)
                # 同时内部处理 skill_use_count 清理逻辑
                self._collect_and_run_post_as_triggers(
                    unit, selected_skill, skill_result, damaged_targets,
                )
            else:
                # 非AS技能（EX/PS）：保留原有简化流程，不进入5阶段触发器
                # 仅处理 hp_below + 被攻撃反応(after_ally/after_self) + 累計傷害
                if damaged_targets:
                    unique_damaged = list({u.unit_id: u for u in damaged_targets}.values())
                    # hp_below triggers FIRST (priority over after_ally_attacked for same character,
                    # e.g. ぽよぽよプロテクト(130041) before イケてる♡イケてる(130025))
                    hp_below_normal = self.trigger_service.trigger_hp_below(self.battlefield, unique_damaged)
                    # 回忆卡 hp_below（400287「味方のHPが50%以下になった際に発動」）
                    self._apply_memory_card_hp_below_trigger()
                    self._execute_global_trigger_actions(hp_below_normal)
                    # Track which owners had hp_below triggers fire (used to suppress after_ally_attacked)
                    owners_with_hp_below = set()
                    for a in hp_below_normal:
                        owners_with_hp_below.add(a.instance.owner.unit_id)

                    # primary_target优先使用cover替换前的原始主目标
                    _original_primary = getattr(self.skill_service, '_original_primary_target', None)
                    primary_target = _original_primary if _original_primary else (
                        damaged_targets[0] if damaged_targets else None)

                    # 非AS技能：先执行暴击触发器，再执行其他触发器
                    self._flush_deferred_crit_triggers(unit)

                    after_ally = self.trigger_service.trigger_after_ally_attacked(
                        damaged_targets, self.battlefield, actor=unit, primary_target=primary_target
                    )
                    # Suppress after_ally_attacked for owners who already triggered hp_below
                    after_ally = [a for a in after_ally if a.instance.owner.unit_id not in owners_with_hp_below]
                    self._execute_trigger_actions(after_ally, unit)
                    after_self = self.trigger_service.trigger_after_self_attacked(
                        damaged_targets, self.battlefield, actor=unit, primary_target=primary_target
                    )
                    self._execute_trigger_actions(after_self, unit)

                    # after_as_attacked: 被AS/EX技能攻击后触发 (如 ヒートアップ・ラブ+ 230426)
                    # 非AS技能(EX)路径原缺少此调用, 导致EX技能攻击后 after_as_attacked 类型PS不触发
                    after_as_attacked = self.trigger_service.trigger_after_as_attacked(
                        damaged_targets, self.battlefield, actor=unit, primary_target=primary_target
                    )
                    self._execute_trigger_actions(after_as_attacked, unit)

                    # 回忆卡受击触发（trigger=after_ally_attacked，如400244 回復被ダメ時）
                    self._apply_memory_card_effects_on_ally_attacked(
                        damaged_targets, attacker=unit,
                        is_critical=self._skill_result_any_crit(skill_result))
                    

                    # 非AS技能的累计伤害触发器检查（保持原路径）
                    _per_hit_resets = self._compute_per_hit_reset_values(unique_damaged)
                    cumulative_dmg_actions = self.trigger_service.trigger_cumulative_damage(
                        self.battlefield, unique_damaged,
                        per_hit_reset_values=_per_hit_resets)
                    if cumulative_dmg_actions:
                        self._execute_global_trigger_actions(cumulative_dmg_actions)

        self.skill_service.update_cooldown_after_skill_use(unit, selected_skill)

        # PS技能的skill_use_count更新（AS技能已在调用_collect_and_run_post_as_triggers前更新）
        # EX技能(skill_type=3)不更新计数也不检查触发器
        if skill_type == 2:
            unit.skill_use_count[selected_skill] = unit.skill_use_count.get(selected_skill, 0) + 1
            _log.info("[SKILL_COUNT] PS skill_use_count updated: %s skill[%d] -> count=%d, full=%s",
                      unit.name, selected_skill, unit.skill_use_count[selected_skill], dict(unit.skill_use_count))

        # AS技能的skill_count_actions已在_collect_and_run_post_as_triggers的Phase1b中合并执行+清理
        # 非AS技能（PS/EX）在此处独立执行；EX技能不触发skill_use_count_modulo
        # （如「ぜ～～ったい負けないから！」只应在AS技能使用后触发）
        if skill_type != 1:
            skill_count_actions = self.trigger_service.trigger_skill_use_count(unit, self.battlefield) if skill_type != 3 else []

            if skill_count_actions:
                pp_snapshot = {}
                for action in skill_count_actions:
                    owner = action.instance.owner
                    pp_snapshot[owner.unit_id] = owner.current_pp

                self._execute_trigger_actions(skill_count_actions, unit)

                if skill_count_actions:
                    any_executed = False
                    for action in skill_count_actions:
                        owner = action.instance.owner
                        if pp_snapshot.get(owner.unit_id, 999) > owner.current_pp:
                            any_executed = True
                            break

                    if any_executed:
                        for action in skill_count_actions:
                            owner = action.instance.owner
                            if owner.skill_use_count:
                                skill_data_for_action = self.data_loader.get_skill_by_id(action.skill_id)
                                parsed = self.data_loader.get_parsed_skill_data(action.skill_id) if hasattr(self.data_loader, 'get_parsed_skill_data') else None
                                gc = parsed.get('global_condition') if parsed else None
                                if gc and isinstance(gc, dict) and gc.get('type') == 'skill_use_count_modulo':
                                    count_skill_types = gc.get('count_skill_types', [1])
                                    exclude_skill_ids = gc.get('exclude_skill_ids', [])
                                    is_ps_modulo_trigger = (count_skill_types == [2])
                                    if is_ps_modulo_trigger:
                                        _log.info("[SKILL_COUNT] %s is PS-modulo trigger, NOT clearing counts (handled in PS execution)",
                                                  owner.name)
                                        continue
                                    cleared_ids = []
                                    for sid in list(owner.skill_use_count.keys()):
                                        if sid in exclude_skill_ids:
                                            continue
                                        sd = self.data_loader.get_skill_by_id(sid) if self.data_loader else None
                                        if sd and sd.skill_type in count_skill_types:
                                            del owner.skill_use_count[sid]
                                            cleared_ids.append(sid)
                                    _log.info("[SKILL_COUNT] %s skill_use_count selective reset after trigger: cleared skill_ids=%s, remaining=%s",
                                              owner.name, cleared_ids, dict(owner.skill_use_count))
                                else:
                                    _log.info("[SKILL_COUNT] %s skill_use_count full reset after trigger: %s -> {}",
                                              owner.name, dict(owner.skill_use_count))
                                    owner.skill_use_count.clear()
                    # PP不足时保留skill_use_count，下次技能使用后 >= 阈值会再次触发

        unit.action_phase = UnitActionPhase.AFTER_SKILL

        # AS技能的after_own_action/after_as_attack触发器已在_collect_and_run_post_as_triggers的Phase1a/Phase3中合并处理
        # 此处仅对非AS技能调用，保持 after_own_action 先于 after_as_attack 的顺序
        if skill_type != 1:
            _as_primary_target = getattr(self.skill_service, '_last_primary_target', None)
            after_own = self.trigger_service.trigger_after_own_action(
                unit, selected_skill, skill_result, self.battlefield,
                primary_target=_as_primary_target
            )
            self._execute_trigger_actions(after_own, unit)
            after_as_atk = self.trigger_service.trigger_after_as_attack(
                unit, selected_skill, skill_result, self.battlefield,
                primary_target=_as_primary_target
            )
            self._execute_trigger_actions(after_as_atk, unit)

        # 处理后续触发器（after_ally_attacked等）产生的crit triggers
        # 这些触发器在复活后执行，其crit triggers可以立即执行
        self._flush_deferred_crit_triggers(unit)

        unit.action_phase = UnitActionPhase.IDLE
        unit.action_count_total += 1
        self.skill_service.update_action_cooldowns(unit, pre_action_cooldowns)

        # Guard cleanup: remove guard buffs triggered by this unit's action
        # action_ended=True: 行动结束，清除行動級attacker_action buff（如130168 dmg_taken_down）
        self._cleanup_guard_buffs(unit, action_ended=True)

    def _handle_dot_deaths(self) -> None:
        """检测DOT（炎上/毒/行動時ダメージ）导致的死亡并触发击杀触发器。

        在 _execute_unit_action 中 _check_and_apply_status_effects 之后调用，
        处理因DoT结算导致的死亡：输出死亡通知、查找DOT施法者作为击杀者、
        触发 PAWN_KILLED / PAWN_ANY_KILL 触发器，并允许子类执行复活等逻辑。

        从 _execute_unit_action 提取，保持原逻辑等价。
        """
        dot_killed = [u for u in self.battlefield.get_all_units()
                      if not u.is_alive and not u.is_death_notified]
        if not dot_killed:
            return

        for u in dot_killed:
            if self.narrative:
                self.narrative.death(self._get_display_name(u))
            u.is_death_notified = True
            # 炎上/毒/行动时伤害的付与者是持续伤害来源，但不是一个刚完成
            # 直接击杀的技能施放者。实机 120025 炎上致死时 130033 不发动；
            # 后来直接击杀才获得奖励。因此这里只做死亡通知/清理/复活钩子，
            # 不向 DoT 付与者派发 PAWN_KILLED / PAWN_ANY_KILL 奖励。
            _log.info("[DOT_DEATH] %s: death from DoT, no direct-kill trigger reward", u.name)
        # 付与者死亡清理（必须早于复活钩子：复活=视为倒下）
        self._remove_caster_death_effects(dot_killed)
        self._cleanup_self_statuses_on_death(dot_killed)
        # 允许子类（如战术演习）在此执行复活等逻辑
        self._on_deaths_resolved(dot_killed)
        if self.narrative:
            self._on_death_narrative_complete(dot_killed)

    def _cleanup_self_statuses_on_death(self, newly_dead: list) -> None:
        """阵亡者的自身状态随退场移除（保留不可解除与回忆卡自带层）。"""
        for _dead in newly_dead:
            if _dead.is_alive:
                continue
            _kept_buffs = [b for b in _dead.buffs
                           if getattr(b, 'is_memory_buff', False)
                           or getattr(b, 'unremovable', False)]
            _kept_debuffs = [d for d in _dead.debuffs
                             if getattr(d, 'is_memory_buff', False)
                             or getattr(d, 'unremovable', False)]
            if len(_kept_buffs) != len(_dead.buffs) or len(_kept_debuffs) != len(_dead.debuffs):
                _log.info("[DEATH_CLEANUP] %s: removed %d buffs / %d debuffs on death",
                          _dead.name, len(_dead.buffs) - len(_kept_buffs),
                          len(_dead.debuffs) - len(_kept_debuffs))
            _dead.buffs = _kept_buffs
            _dead.debuffs = _kept_debuffs
            _dead.is_stunned = False
            _dead.is_frozen = False

    def _start_charging(
        self,
        unit: UnitState,
        selected_skill: int,
        skill_name: str,
        skill_type: int,
        pre_action_cooldowns: dict,
    ) -> bool:
        """启动蓄力状态：标记单位为蓄力中，下次行动时执行效果。

        蓄力技能不立即执行效果，标记 is_charging=True 并记录 charge_skill_id，
        触发 on_ally_charge_use（友方响应蓄力），然后结束本次行动。

        Args:
            unit: 蓄力单位
            selected_skill: 蓄力技能ID
            skill_name: 技能名称（用于日志和叙事）
            skill_type: 技能类型（1=AS, 2=PS, 3=EX）
            pre_action_cooldowns: 行动前的技能冷却快照

        Returns:
            True 表示已进入蓄力状态（调用方应 return 结束本次行动）

        从 _execute_unit_action 提取，保持原逻辑等价。
        """
        _log.info("[CHARGE] %s: 蓄力技能 [%s] 开始蓄力，下次行动时执行效果",
                  unit.name, skill_name)
        unit.is_charging = True
        unit.charge_skill_id = selected_skill
        if self.narrative:
            self.narrative.charge_start(self._get_display_name(unit), skill_name, skill_type)
        # 触发on_ally_charge_use（友方响应蓄力）
        charge_actions = self.trigger_service.trigger_ally_charge_use(unit, self.battlefield)
        if charge_actions:
            self._execute_trigger_actions(charge_actions, unit)
        # 蓄力技能当前行动结束，其他技能冷却正常递减
        unit.action_phase = UnitActionPhase.AFTER_SKILL
        unit.action_count_total += 1
        self.skill_service.update_action_cooldowns(unit, pre_action_cooldowns)
        return True

    def _execute_charge_release(self, unit: UnitState, pre_action_cooldowns: dict) -> None:
        """蓄力完成时执行蓄力技能效果。

        蓄力释放视为AS技能攻击（skill_type=1），执行与普通AS相同的5阶段post-skill trigger流程：
        Phase 1a-pre（累計傷害）→ Phase 1a（被攻撃反応+自身行動後発動+暴撃）
        → Phase 1b（技能使用次数）→ Phase 2（AS攻撃後追撃）→ Phase 3（主动技能结束后）

        从 _execute_unit_action 提取，保持原逻辑等价。
        """
        charge_skill_id = unit.charge_skill_id
        charge_meta = self.data_loader.get_skill_by_id(charge_skill_id)
        charge_name = charge_meta.name if charge_meta else f"Skill_{charge_skill_id}"
        _log.info("[CHARGE_EXECUTE] %s: executing charge effect [%s] (ID=%d)",
                  unit.name, charge_name, charge_skill_id)
        unit.is_charging = False
        unit.charge_skill_id = 0
        if self.narrative:
            self.narrative.charge_complete(self._get_display_name(unit), charge_name, 1)

        # 初始化暴击触发收集器：所有crit triggers统一收集，在复活后执行
        self._deferred_crit_triggers = []

        # 捕获技能执行前的存活单位集合（用于检测新阵亡）
        units_before = set(u.unit_id for u in self.battlefield.get_all_units() if u.is_alive)

        # 执行蓄力效果（跳过资源消耗，已在蓄力时消耗）
        skill_result = self.skill_service.execute_skill(
            caster=unit,
            skill_id=charge_skill_id,
            battlefield=self.battlefield,
            skip_cost=True,
            defer_crit_triggers=True,
        )
        # Guard cleanup: 蓄力技能执行完毕后立即清理由该攻击者触发的Guard buff
        self._cleanup_guard_buffs(unit)

        # SAFETY: 确保所有HP<=0的单位都被标记为死亡（兜底保护）
        forced_dead = []
        for u in self.battlefield.get_all_units():
            if u.unit_id in units_before and u.current_hp <= 0 and u.is_alive:
                u.is_alive = False
                forced_dead.append(u.name)
                _log.info("[SAFETY] Forcing is_alive=False for %s (HP=%d/%d)",
                          u.name, u.current_hp, u.max_hp)
        if forced_dead:
            _log.info("[SAFETY] Forced dead units: %s", forced_dead)

        # 1. 先输出蓄力技能的叙事日志（伤害、治疗等）
        damaged_targets = []
        if skill_result.get("success"):
            damaged_targets = self._log_narrative_effects(
                unit, skill_result, charge_name, 1, charge_skill_id)

        # 2. 检测新阵亡单位
        newly_dead = []
        for u in self.battlefield.get_all_units():
            if u.unit_id in units_before and not u.is_alive:
                newly_dead.append(u)

        # 3. 输出死亡通知（在复活逻辑之前）
        if self.narrative:
            for u in newly_dead:
                if not u.is_death_notified:
                    self.narrative.death(self._get_display_name(u))
                    u.is_death_notified = True

        # 4. 死亡触发器（PAWN_DIED/PAWN_KILLED/PAWN_ANY_KILL/HP_BELOW/UNIT_COUNT_BELOW）
        if newly_dead:
            death_actions = self.trigger_service.trigger_pawn_died(newly_dead, self.battlefield)
            self._execute_trigger_actions(death_actions, unit)
            kill_actions = self.trigger_service.trigger_pawn_killed(unit, self.battlefield)
            self._execute_trigger_actions(kill_actions, unit)
            any_kill_actions = self.trigger_service.trigger_pawn_any_kill(unit, self.battlefield)
            self._execute_trigger_actions(any_kill_actions, unit)

            # 4.3 回忆卡 on_any_kill（敌方被击杀）→400247 等
            if self.battlefield.memory_cards:
                self._apply_memory_card_effects_by_trigger("on_any_kill", actor=unit, target=unit)

            hp_below_actions = self.trigger_service.trigger_hp_below(self.battlefield)
            # 回忆卡 hp_below（400287「味方のHPが50%以下になった際に発動」）
            self._apply_memory_card_hp_below_trigger()
            self._execute_global_trigger_actions(hp_below_actions)

            cumulative_dmg_actions = self.trigger_service.trigger_cumulative_damage(self.battlefield)
            if cumulative_dmg_actions:
                self._execute_global_trigger_actions(cumulative_dmg_actions)

            unit_count_actions = self.trigger_service.trigger_unit_count_below(self.battlefield)
            self._execute_global_trigger_actions(unit_count_actions)

            self._remove_caster_death_effects(newly_dead)
            self._on_deaths_resolved(newly_dead)

        # 6. 输出复活叙事
        if newly_dead and self.narrative:
            self._on_death_narrative_complete(newly_dead)

        # 7. 暴击触发PS：收集蓄力技能的pending_crit_triggers
        as_pending_crit = skill_result.get("pending_crit_triggers", [])
        if as_pending_crit:
            self._deferred_crit_triggers.extend(as_pending_crit)
            _log.info("[CRIT_COLLECT] Charge skill: collected %d crit triggers (total=%d)",
                      len(as_pending_crit), len(self._deferred_crit_triggers))

        if skill_result.get("success"):
            had_aura = any(
                applied.get("effect_type") in ("aura", "add_status")
                for applied in skill_result.get("effects_applied", [])
            )

            # 蓄力技能成功释放，AS技能计数+1（开始蓄力不算使用AS技能）
            # 在5阶段流程的 phase1b 收集 trigger_skill_use_count 之前更新
            unit.skill_use_count[charge_skill_id] = \
                unit.skill_use_count.get(charge_skill_id, 0) + 1
            _log.info("[SKILL_COUNT] Charge skill_use_count updated: %s skill[%d] -> count=%d, full=%s",
                      unit.name, charge_skill_id,
                      unit.skill_use_count[charge_skill_id], dict(unit.skill_use_count))

            # 蓄力释放视为AS技能攻击（skill_type=1），执行5阶段post-skill trigger流程
            self._collect_and_run_post_as_triggers(
                unit, charge_skill_id, skill_result, damaged_targets,
                is_charge_release=True,
            )

            # Aura trigger handling
            if had_aura:
                aura_target_ids, new_knockout_target_ids, applied_debuff_types = \
                    self._collect_debuff_trigger_data(skill_result)
                _log.info("[AURA_TRIGGER] charge release: aura_target_ids=%s new_knockout_target_ids=%s applied_debuff_types=%s",
                          aura_target_ids, new_knockout_target_ids, applied_debuff_types)
                if aura_target_ids:
                    aura_actions = self.trigger_service.trigger_pawn_received_aura(
                        self.battlefield, aura_target_ids, actor=unit,
                        new_knockout_target_ids=new_knockout_target_ids,
                        applied_debuff_types=applied_debuff_types)
                    _log.info("[AURA_TRIGGER] charge release: aura_actions=%d",
                              len(aura_actions))
                    self._execute_trigger_actions(aura_actions, unit)

        # 蓄力技能释放后进入冷却
        self.skill_service.update_cooldown_after_skill_use(unit, charge_skill_id)

        # 蓄力效果执行完毕，行动结束，其他技能冷却正常递减
        unit.action_phase = UnitActionPhase.AFTER_SKILL
        unit.action_count_total += 1
        self.skill_service.update_action_cooldowns(unit, pre_action_cooldowns)

    def _reset_skill_use_count_after_as(self, phase1b_actions: List) -> None:
        """AS技能执行完 Phase1b（技能使用次数）触发器后，清理贡献计数的 skill_use_count。

        仅当 PS 实际执行成功（PP 减少）时清理；PP 不足/幻惑阻止时保留计数，
        下次技能使用后仍满足 `count >= val` 会再次触发。

        清理粒度由 PS 的 global_condition 决定：
        - `skill_use_count_modulo` + count_skill_types：只清除这些技能类型的计数
          （如 130119 清除 AS 计数，避免累加后每次 AS 都触发）
        - 其他（无 global_condition，全量模式）：清空整个 skill_use_count

        PS计数型触发器（count_skill_types=[2]，如 130135）不在此处清理，
        由 `_check_and_execute_ps_skill_count_triggers` 在执行后处理。

        伤害型与非伤害型 AS 路径都必须调用本方法：104302 的 AS 技能
        （120111 幸運のデコイ / 120112 仲間想いのリカバリー）均为非伤害型，
        缺少清理会导致 AS 计数只增不减，PS 从第2次AS起每次AS都触发。
        """
        if not phase1b_actions:
            return

        any_executed = False
        pp_snap = getattr(self, '_pp_snapshot_before_as_triggers', {})
        for action in phase1b_actions:
            owner = action.instance.owner
            pp_before = pp_snap.get(owner.unit_id, owner.current_pp)
            if owner.current_pp < pp_before:
                any_executed = True
                break
        if not any_executed:
            _log.info("[SKILL_COUNT] no PS executed successfully in Phase1b, preserving skill_use_count")
            return

        for action in phase1b_actions:
            owner = action.instance.owner
            if not owner.skill_use_count:
                continue
            parsed = (self.data_loader.get_parsed_skill_data(action.skill_id)
                      if hasattr(self.data_loader, 'get_parsed_skill_data') else None)
            gc = parsed.get('global_condition') if parsed else None
            if gc and isinstance(gc, dict) and gc.get('type') == 'skill_use_count_modulo':
                count_skill_types = gc.get('count_skill_types', [1])
                if count_skill_types == [2]:
                    _log.info("[SKILL_COUNT] %s is PS-modulo trigger, NOT clearing counts "
                              "(handled in PS execution)", owner.name)
                    continue
                exclude_skill_ids = gc.get('exclude_skill_ids', [])
                cleared_ids = []
                for sid in list(owner.skill_use_count.keys()):
                    if sid in exclude_skill_ids:
                        continue
                    sd = self.data_loader.get_skill_by_id(sid) if self.data_loader else None
                    if sd and sd.skill_type in count_skill_types:
                        del owner.skill_use_count[sid]
                        cleared_ids.append(sid)
                _log.info("[SKILL_COUNT] %s skill_use_count selective reset: cleared=%s, remaining=%s",
                          owner.name, cleared_ids, dict(owner.skill_use_count))
            else:
                _log.info("[SKILL_COUNT] %s skill_use_count full reset: %s -> {}",
                          owner.name, dict(owner.skill_use_count))
                owner.skill_use_count.clear()

    def _collect_and_run_post_as_triggers(
        self,
        unit: UnitState,
        skill_id: int,
        skill_result: Dict,
        damaged_targets: List[UnitState],
        is_charge_release: bool = False,
    ) -> None:
        """收集并执行AS技能后的5阶段触发器流程。

        Phase 1a-pre（累計傷害）→ Phase 1a（被攻撃反応+自身行動後発動+暴撃）
        → Phase 1b（技能使用次数）→ Phase 2（AS攻撃後追撃）→ Phase 3（主动技能结束后）

        根据 damaged_targets 是否为空自动分支：
        - 伤害型路径：收集全部5阶段（被攻撃反応+追撃+...）
        - 非伤害型路径：跳过被攻撃反応/追撃，仅处理 after_own_action/暴击/skill_count/after_as_attack

        Args:
            unit: AS施法者
            skill_id: AS技能ID
            skill_result: execute_skill返回结果
            damaged_targets: 受伤目标列表（可能为空）
            is_charge_release: 是否为蓄力释放（仅影响日志前缀和skill_use_count清理位置）

        从 _execute_unit_action 和 _execute_charge_release 提取，保持原逻辑等价。
        """
        _log_prefix = "Charge release" if is_charge_release else ""

        if damaged_targets:
            # ========== 伤害型路径 ==========
            primary_target = damaged_targets[0] if damaged_targets else None

            unique_damaged = list({u.unit_id: u for u in damaged_targets}.values())
            hp_below_normal = self.trigger_service.trigger_hp_below(self.battlefield, unique_damaged)
            # 回忆卡 hp_below（400287「味方のHPが50%以下になった際に発動」）
            self._apply_memory_card_hp_below_trigger()
            self._execute_global_trigger_actions(hp_below_normal)
            owners_with_hp_below = set()
            for a in hp_below_normal:
                owners_with_hp_below.add(a.instance.owner.unit_id)

            _original_primary = getattr(self.skill_service, '_original_primary_target', None)
            primary_target = _original_primary if _original_primary else (
                damaged_targets[0] if damaged_targets else None)

            # ===== 收集 Phase 1a-pre: 累計傷害 =====
            cumulative_check_units = list(unique_damaged)
            hp_consumed = getattr(self.skill_service, '_hp_consumed', 0)
            if hp_consumed and unit.unit_id not in {u.unit_id for u in cumulative_check_units}:
                cumulative_check_units.append(unit)
            _per_hit_resets = (self._compute_per_hit_reset_values(cumulative_check_units)
                               if cumulative_check_units else {})
            phase1_cumulative_actions = self.trigger_service.trigger_cumulative_damage(
                self.battlefield, cumulative_check_units,
                per_hit_reset_values=_per_hit_resets) if cumulative_check_units else []

            # ===== 收集 Phase 1a: 被攻撃反応 + 自身行動後発動 + 暴撃 =====
            # 暴击触发器（PAWN_CAUSED_CRITICAL，如 ラッキー4！）单独收集为 Phase1a-crit：
            # 根据实战验证，被攻撃反応（如 ヒートアップ・ラブ+ 230426）无视速度快慢，
            # 必须先于暴击触发器执行，因此暴击类PS从Phase1a主批次分离，延后执行
            phase1_actions = []
            phase1_crit_actions = []

            after_ally = self.trigger_service.trigger_after_ally_attacked(
                damaged_targets, self.battlefield, actor=unit, primary_target=primary_target
            )
            after_ally = [a for a in after_ally
                          if a.instance.owner.unit_id not in owners_with_hp_below]
            phase1_actions.extend(after_ally)

            after_self = self.trigger_service.trigger_after_self_attacked(
                damaged_targets, self.battlefield, actor=unit, primary_target=primary_target
            )
            phase1_actions.extend(after_self)

            # ===== 收集 Phase 1a-react: AS攻撃への反応（同一窗口，按速度排序）=====
            # after_as_attacked / after_as_attacked_ally（被AS攻击后反击）与
            # after_ally_as_attack（友方AS后追撃）在游戏里同属一个「AS攻击反应」时机，
            # 彼此之间按速度决定先后（用户裁定）。
            # 实例：敌方コトハ PS[仲間想いは変わらず+](230510, after_as_attacked,
            # speed 592) 与己方繋がり合う母娘の絆 PS[ストレラ](130184,
            # after_ally_as_attack, speed 879) 必须同阶段按速度排序 → ストレラ 先。
            # 该窗口位于纯守方反应(after_ally_attacked/after_self_attacked)之后、
            # 暴击触发(Phase1a-crit)之前：保持「被攻撃反応先于暴击PS」的既有实战结论
            # （如 230426 ヒートアップ・ラブ+ 先于 130047 ラッキー4！）。
            phase1_react_actions = []
            after_as_attacked = self.trigger_service.trigger_after_as_attacked(
                damaged_targets, self.battlefield, actor=unit, primary_target=primary_target
            )
            phase1_react_actions.extend(after_as_attacked)

            after_as_ally = self.trigger_service.trigger_after_as_attacked_ally(
                damaged_targets, self.battlefield, actor=unit, primary_target=primary_target
            )
            phase1_react_actions.extend(after_as_ally)

            # 回忆卡受击触发（trigger=after_ally_attacked，如400244 回復被ダメ時）
            self._apply_memory_card_effects_on_ally_attacked(
                damaged_targets, attacker=unit,
                is_critical=self._skill_result_any_crit(skill_result))

            _as_primary_target = getattr(self.skill_service, '_last_primary_target', None)
            after_own_action = self.trigger_service.trigger_after_own_action(
                unit, skill_id, skill_result, self.battlefield,
                primary_target=_as_primary_target
            )
            phase1_actions.extend(after_own_action)

            if self._deferred_crit_triggers:
                for entry in list(self._deferred_crit_triggers):
                    c, bf = entry[0], entry[1]
                    crit_count = entry[2] if len(entry) > 2 else 1
                    crit_tgt = entry[3] if len(entry) > 3 else None
                    crit_actions = self.trigger_service.trigger_pawn_caused_critical(
                        c, bf, count=crit_count, crit_target=crit_tgt)
                    phase1_crit_actions.extend(crit_actions)
                self._deferred_crit_triggers = []

            # ===== 收集 Phase 1b: 技能使用次数 =====
            # skill_use_count 由调用方在调用前更新（_execute_unit_action L650-L655 预更新，
            # _execute_charge_release 在调用本方法前更新），此处仅收集触发器
            phase1b_actions = self.trigger_service.trigger_skill_use_count(unit, self.battlefield)

            # ===== 收集 Phase 2: AS攻击反应窗口（与 Phase1a-react 同池）=====
            # after_ally_as_attack（友方AS后追撃）与被AS攻击后反应(after_as_attacked /
            # after_as_attacked_ally)同属一个时机，最终一起按速度排序执行；
            # 收集仍留在 Phase2 位置（需要 damaged_targets/primary_target 已确定），
            # 执行时并入 phase1_react_actions。
            after_ally_as = self.trigger_service.trigger_after_ally_as_attack(
                unit, skill_id, damaged_targets, self.battlefield,
                primary_target=primary_target,
            )
            phase1_react_actions.extend(after_ally_as)

            # ===== 收集 Phase 3: 主动技能结束后 =====
            phase3_actions = self.trigger_service.trigger_after_as_attack(
                unit, skill_id, skill_result, self.battlefield,
                primary_target=_as_primary_target
            )

            # 记录PP快照（所有阶段合并）
            all_for_snapshot = (phase1_cumulative_actions + phase1_actions
                                + phase1_react_actions
                                + phase1_crit_actions
                                + phase1b_actions + phase3_actions)
            self._pp_snapshot_before_as_triggers = {}
            for a in all_for_snapshot:
                o = a.instance.owner
                self._pp_snapshot_before_as_triggers[o.unit_id] = o.current_pp

            # ===== 执行 Phase 1a-pre: 累計傷害 =====
            if phase1_cumulative_actions:
                phase1_cumulative_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase1a-pre (累計傷害): %d actions",
                          _log_prefix, len(phase1_cumulative_actions))
            self._execute_trigger_actions(phase1_cumulative_actions, unit)
            self._flush_deferred_crit_triggers(unit)

            # ===== 执行 Phase 1a: 被攻撃反応 + 自身行動後発動 =====
            if phase1_actions:
                phase1_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase1a: %d actions",
                          _log_prefix, len(phase1_actions))
            self._execute_trigger_actions(phase1_actions, unit)

            # ===== 执行 Phase 1b: 技能使用次数 =====
            # 必须在 Phase1a-react（AS攻击反应）之前：
            # 「自分のAS使用で発動する自身のPS」属于本行动的直接结果，
            # 早于「被这次攻击激怒的敌方/友方反应」。若放到 react 之后，
            # react 里的反击（如 230510 仲間想いは変わらず+ 付与冻结）会先施加冻结，
            # 导致技能计数PS（130152 リラックスだよ～♪）执行时被判 frozen 而跳过，
            # 被迫延后到下一次行动才触发（日志 step_crit_console_tactical_20261114_124514：
            # L3945 条件已满足并 matched，L4084 反击冻结，L4106 才 SKIPPED）。
            # 用户裁定：技能计数类PS先于「AS攻击反应」执行，
            # 130152 与 130081 都应早于 130184 ストレラ。
            if phase1b_actions:
                phase1b_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase1b: %d actions",
                          _log_prefix, len(phase1b_actions))
            self._execute_trigger_actions(phase1b_actions, unit)
            # 处理skill_use_count清理（与regular AS path一致）
            self._reset_skill_use_count_after_as(phase1b_actions)
            self._flush_deferred_crit_triggers(unit)

            # ===== 执行 Phase 1a-react: AS攻击反应窗口（被AS攻击后反击 + 友方AS后追撃）=====
            # 三者同属一个时机，按速度排序（calculate_priority 越小=速度越快=越先执行）。
            if phase1_react_actions:
                phase1_react_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase1a-react (AS攻击反应): %d actions, order=%s",
                          _log_prefix, len(phase1_react_actions),
                          [(a.instance.owner.name, a.skill_id) for a in phase1_react_actions])
            self._execute_trigger_actions(phase1_react_actions, unit)
            self._flush_deferred_crit_triggers(unit)

            # ===== 执行 Phase 1a-crit: 暴击触发器（被攻撃反応之后执行，无视速度快慢） =====
            if phase1_crit_actions:
                phase1_crit_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase1a-crit (暴撃): %d actions",
                          _log_prefix, len(phase1_crit_actions))
            self._execute_trigger_actions(phase1_crit_actions, unit)
            self._flush_deferred_crit_triggers(unit)

            # ===== Phase 2 的 after_ally_as_attack 已并入 Phase1a-react 窗口执行 =====
            # （与 after_as_attacked / after_as_attacked_ally 同阶段、按速度排序）
            self._flush_deferred_crit_triggers(unit)

            # ===== 执行 Phase 3: 主动技能结束后 =====
            if phase3_actions:
                phase3_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase3: %d actions",
                          _log_prefix, len(phase3_actions))
            self._execute_trigger_actions(phase3_actions, unit)
            self._flush_deferred_crit_triggers(unit)
        else:
            # ========== 非伤害型路径 ==========
            # 非伤害型AS技能（如支援型AS）：damaged_targets为空，跳过伤害相关触发器
            # 仍需处理 after_own_action、暴击触发器、skill_count_actions、after_as_attack
            _as_primary_target = getattr(self.skill_service, '_last_primary_target', None)

            # Phase 1a-pre: 累計傷害（仅consume_hp自傷チェック）
            hp_consumed = getattr(self.skill_service, '_hp_consumed', 0)
            phase1_cumulative_actions = []
            if hp_consumed:
                _per_hit_resets = self._compute_per_hit_reset_values([unit])
                phase1_cumulative_actions = self.trigger_service.trigger_cumulative_damage(
                    self.battlefield, [unit],
                    per_hit_reset_values=_per_hit_resets)

            # Phase 1a: 自身行動後発動 + 暴击（暴击类PS延后到Phase1a-crit执行，
            # 与伤害型路径一致：被攻撃反応/自身行動後発動先于暴击触发器，无视速度）
            phase1_actions = self.trigger_service.trigger_after_own_action(
                unit, skill_id, skill_result, self.battlefield,
                primary_target=_as_primary_target
            )
            phase1_crit_actions = []
            if self._deferred_crit_triggers:
                for entry in list(self._deferred_crit_triggers):
                    c, bf = entry[0], entry[1]
                    crit_count = entry[2] if len(entry) > 2 else 1
                    crit_tgt = entry[3] if len(entry) > 3 else None
                    crit_actions = self.trigger_service.trigger_pawn_caused_critical(
                        c, bf, count=crit_count, crit_target=crit_tgt)
                    phase1_crit_actions.extend(crit_actions)
                self._deferred_crit_triggers = []

            # Phase 1b: 技能使用次数
            # skill_use_count 由调用方在调用前更新，此处仅收集触发器
            phase1b_actions = self.trigger_service.trigger_skill_use_count(unit, self.battlefield)

            # Phase 2: 空
            phase2_actions = []

            # Phase 3: 主动技能结束后
            phase3_actions = self.trigger_service.trigger_after_as_attack(
                unit, skill_id, skill_result, self.battlefield,
                primary_target=_as_primary_target
            )

            # 记录PP快照
            all_for_snapshot = (phase1_cumulative_actions + phase1_actions
                                + phase1_crit_actions
                                + phase1b_actions + phase2_actions + phase3_actions)
            self._pp_snapshot_before_as_triggers = {}
            for a in all_for_snapshot:
                o = a.instance.owner
                self._pp_snapshot_before_as_triggers[o.unit_id] = o.current_pp

            # 执行各阶段
            if phase1_cumulative_actions:
                phase1_cumulative_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
            self._execute_trigger_actions(phase1_cumulative_actions, unit)
            self._flush_deferred_crit_triggers(unit)

            if phase1_actions:
                phase1_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
            self._execute_trigger_actions(phase1_actions, unit)

            # Phase 1a-crit: 暴击触发器（自身行動後発動之后执行，无视速度）
            if phase1_crit_actions:
                phase1_crit_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase1a-crit (暴撃): %d actions",
                          _log_prefix, len(phase1_crit_actions))
            self._execute_trigger_actions(phase1_crit_actions, unit)
            self._flush_deferred_crit_triggers(unit)

            if phase1b_actions:
                phase1b_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
                _log.info("[POST_AS_TRIGGERS] %s Phase1b (non-damage AS): %d actions",
                          _log_prefix, len(phase1b_actions))
            self._execute_trigger_actions(phase1b_actions, unit)
            # 处理skill_use_count清理（与伤害型路径一致：PS执行成功后清除计数）
            self._reset_skill_use_count_after_as(phase1b_actions)
            self._flush_deferred_crit_triggers(unit)

            self._execute_trigger_actions(phase2_actions, unit)
            self._flush_deferred_crit_triggers(unit)

            if phase3_actions:
                phase3_actions.sort(
                    key=lambda a: self.trigger_service.calculate_priority(a.instance.owner)
                )
            self._execute_trigger_actions(phase3_actions, unit)
            self._flush_deferred_crit_triggers(unit)

    def _cleanup_guard_buffs(self, attacker: UnitState, action_ended: bool = False) -> None:
        """清理由指定攻击者触发的guard buff和attacker_action类型的debuff/buff。

        Guard效果只在触发它的那次技能攻击中生效，技能执行完毕后立即清理。
        attacker_action类型的debuff/buff持续到攻击发起者的该次行动结束。
        同时清理新版cover/guard特殊机制状态。

        action_ended=True 时额外清理「行動級」attacker_action buff（duration==-1，
        生命周期完全由triggered_by_attacker控制，如130168 スペシャル・アピール的
        dmg_taken_down——防御方PS持有者施加给自己，覆盖攻击者行动内全部技能的
        全部hit，仅在攻击者行动结束时清除，不能在单次技能结束后清除）。
        """
        for unit in self.battlefield.get_all_units():
            if not unit.is_alive:
                continue
            to_remove = []
            # Guard cleanup (旧版buff机制)
            for buff in unit.buffs:
                if (buff.effect_type == SkillEffectType.GUARD.value
                        and buff.triggered_by_attacker == attacker.unit_id):
                    to_remove.append(buff.buff_id)
                    _log.info("[GUARD_CLEANUP] %s: guard buff removed (attacker %s action ended)",
                              unit.name, attacker.name)
            # attacker_action duration_type cleanup: 攻击者行动结束时清除由攻击者施加的临时debuff/buff
            # just_applied保护：当次行动中付与的duration>0的attacker_action buff跳过清除（如heal_link）
            for buff in unit.buffs + unit.debuffs:
                if (buff.source_unit_id == attacker.unit_id
                        and getattr(buff, 'original_duration_type', '') == 'attacker_action'
                        and not (getattr(buff, 'just_applied', False) and buff.duration > 0)):
                    to_remove.append(buff.buff_id)
                    _log.info("[ATTACKER_ACTION_CLEANUP] %s: %s %s removed (attacker %s action ended)",
                              unit.name, 'debuff' if buff.is_debuff else 'buff',
                              buff.effect_type, attacker.name)
            # 行動級attacker_action cleanup（仅行动结束调用）: 防御方PS持有者施加的
            # attacker_action buff（duration==-1, triggered_by_attacker记录攻击者），
            # 持续整个攻击者行动（含后续PS追击连动的全部hit），行动结束时统一清除
            if action_ended:
                for buff in unit.buffs + unit.debuffs:
                    if (getattr(buff, 'triggered_by_attacker', '') == attacker.unit_id
                            and getattr(buff, 'original_duration_type', '') == 'attacker_action'
                            and buff.duration == -1
                            and buff.buff_id not in to_remove):
                        to_remove.append(buff.buff_id)
                        _log.info("[ATTACKER_ACTION_CLEANUP] %s: %s %s removed (attacker %s ACTION ended)",
                                  unit.name, 'debuff' if buff.is_debuff else 'buff',
                                  buff.effect_type, attacker.name)
            # block_buff_by_type with triggered_by_attacker cleanup:
            # PS触发的block_debuffs(buff_block)在攻击者行动结束时清除（如141301 風紀委員会の管轄だよ～ L11+ デバフ無効）
            # 这些buff的source_unit_id是PS持有者而非攻击者，通过triggered_by_attacker匹配
            for buff in unit.debuffs:
                if (buff.effect_type == SkillEffectType.BLOCK_BUFF_BY_TYPE.value
                        and getattr(buff, 'triggered_by_attacker', '') == attacker.unit_id
                        and getattr(buff, 'original_duration_type', '') == 'attacker_action'
                        and buff.buff_id not in to_remove):
                    to_remove.append(buff.buff_id)
                    _log.info("[BLOCK_DEBUFFS_CLEANUP] %s: block_buff_by_type removed (attacker %s action ended)",
                              unit.name, attacker.name)

            # 新版cover/guard特殊机制清理：清理所有cover/guard状态已激活的单位
            # （cover附带型：cover_target已设置；独立guard架势：仅guard_active无cover_target，
            #   如230500 ランパートシャッター——不清理会残留到后续攻击）
            if unit.cover_target is not None or unit.guard_active:
                unit.cover_target = None
                unit.cover_skill_id = 0
                unit.guard_rate = 0.0
                unit.guard_active = False
                unit.guard_standalone = False
                unit.reflect_rate = 0.0
                _log.info("[COVER_CLEANUP] %s: cover/guard/reflect state cleared (attacker %s action ended)",
                          unit.name, attacker.name)

            if to_remove:
                unit.buffs = [b for b in unit.buffs if b.buff_id not in to_remove]
                unit.debuffs = [b for b in unit.debuffs if b.buff_id not in to_remove]

    def _flush_deferred_crit_triggers(self, source_unit: UnitState) -> None:
        """执行所有收集的暴击触发PS，循环处理直到没有新的crit triggers产生。

        确保所有crit-triggered PS都在复活后执行，且PS自身产生的crit triggers也能被正确处理。
        """
        max_iterations = 10  # 防止无限循环
        iteration = 0
        while self._deferred_crit_triggers and self.trigger_service and iteration < max_iterations:
            iteration += 1
            triggers_to_execute = list(self._deferred_crit_triggers)
            self._deferred_crit_triggers = []
            _log.info("[CRIT_EXEC] Iteration %d: executing %d deferred crit triggers",
                      iteration, len(triggers_to_execute))
            for entry in triggers_to_execute:
                c, bf = entry[0], entry[1]
                crit_count = entry[2] if len(entry) > 2 else 1
                crit_tgt = entry[3] if len(entry) > 3 else None
                # 一个技能内即使多hit暴击，PS也只触发1次
                # 但crit_counter按暴击hit数累加（影响crit_count_mod条件判断）
                crit_actions = self.trigger_service.trigger_pawn_caused_critical(c, bf, count=crit_count, crit_target=crit_tgt)
                self._execute_trigger_actions(crit_actions, source_unit)

    def _on_deaths_resolved(self, newly_dead: list) -> None:
        """击杀触发器处理完毕后的钩子。子类可覆写此方法执行复活等逻辑。

        此方法在 PAWN_DIED/PAWN_KILLED/HP_BELOW/UNIT_COUNT_BELOW 触发器之后、
        AFTER_ALLY_ATTACKED 触发器之前调用，确保复活后的单位能正常响应后续触发器。

        基类实现：处理「自定义木桩复活」（`UnitState.revive_total > 0`）。
        机制与 `TacticalExerciseController` 的 boss 换阶段**完全一致**：
        满血复活 → 按倍率重置属性 → 清除非回忆卡/不可解除的 buff・debuff →
        恢复眩晕/冻结标志 → 保持 AP/PP/EP → 重新加入行动轴 → 叙事延后输出。
        战术演习/复合演习子类覆写本方法并走各自的阶段机制（不叠加木桩复活）。

        Args:
            newly_dead: 本次行动中新阵亡的单位列表
        """
        self._revive_dummies(newly_dead)

    # ══════════════════════════════════════════════════════════════════════
    # 自定义木桩复活（参照 TacticalExerciseController._resurrect_enemy）
    # ══════════════════════════════════════════════════════════════════════

    @staticmethod
    def _dummy_life_multiplier(unit: UnitState, revive_index: int) -> float:
        """第 N 次复活时的属性膨胀倍率（revive_index 从 1 起；0 = 第一条命 = 1.0）。"""
        if revive_index <= 0:
            return 1.0
        from ..entities_v2.custom_dummy import dummy_revive_multiplier
        return dummy_revive_multiplier(
            getattr(unit, "revive_mult_start", 1.0),
            getattr(unit, "revive_mult_step", 0.0),
            revive_index,
        )

    def _dummy_can_revive(self, unit: UnitState) -> bool:
        """该单位是否还能按配置复活（只有木桩有 revive_total > 0）。"""
        if not getattr(self, "_dummy_revive_enabled", True):
            return False
        return (getattr(unit, "revive_total", 0) > getattr(unit, "revives_used", 0))

    def _revive_dummies(self, newly_dead: list) -> list:
        """对本次阵亡中「还有复活次数」的木桩执行复活。返回实际复活的单位列表。

        叙事数据只入队（`_pending_revive_narrative`），由 `_on_death_narrative_complete`
        （或调用方）统一 flush，确保♻复活框出现在💀阵亡通知之后。
        """
        revived = []
        for unit in newly_dead:
            if unit.is_alive or not self._dummy_can_revive(unit):
                continue
            data = self._revive_dummy(unit)
            if data is None:
                continue
            revived.append(unit)
            self._pending_revive_narrative.append(data)
        return revived

    def _revive_dummy(self, unit: UnitState) -> Optional[Dict[str, Any]]:
        """木桩复活：满血、属性按倍率重置、清除非回忆卡buff/debuff、AP/PP/EP不变。

        与 `TacticalExerciseController._resurrect_enemy` 保持同一口径（唯一的差别
        是倍率来源：演习用固定阶段公式，木桩用配置的 start + step×(N−1)）。

        Returns:
            叙事数据字典（供延迟输出）；无需复活时返回 None。
        """
        if not self._dummy_can_revive(unit):
            return None

        unit.revives_used = int(getattr(unit, "revives_used", 0)) + 1
        n = unit.revives_used

        base = self._dummy_revive_base.get(unit.unit_id)
        if not base:
            _log.warning("[DUMMY_REVIVE] %s 未找到第一条命属性快照，使用当前属性作为基准",
                         unit.name)
            base = {
                "hp": float(unit.max_hp),
                "attack": float(unit.attack),
                "defense": float(unit.defense),
                "speed": float(unit.speed),
            }
            self._dummy_revive_base[unit.unit_id] = base

        mult = self._dummy_life_multiplier(unit, n)
        prev_mult = self._dummy_life_multiplier(unit, n - 1)

        # 保留死亡前的永久 max_hp_up 增量（与战术演习同口径）：
        #   死亡时 max_hp = base·prev_mult + permanent_flat
        #   复活后 max_hp = base·mult      + permanent_flat
        death_max_hp = unit.max_hp
        permanent_flat = int(round(death_max_hp - base["hp"] * prev_mult))

        new_hp = max(1, math.floor(base["hp"] * mult + permanent_flat))
        new_attack = max(1, math.floor(base["attack"] * mult))
        new_defense = max(1, math.floor(base["defense"] * mult))
        new_speed = max(1, math.floor(base["speed"] * mult))

        old_hp = unit.max_hp
        old_atk = self.damage_service._calculate_final_stat(unit, "attack")
        old_def = self.damage_service._calculate_final_stat(unit, "defense")
        old_spd = self.damage_service._calculate_final_stat(unit, "speed")

        # 保持 AP/PP/EP 不变（与战术演习一致）
        saved_ap = unit.current_ap
        saved_pp = unit.current_pp
        saved_ep = unit.current_ep

        # 清除非回忆卡 buff/debuff，保留回忆卡(is_memory_buff)与不可解除(unremovable)。
        # 旧的 revive_ 增量倍率 buff 必须清除，否则跨命累积叠加。
        kept_buffs = [b for b in unit.buffs
                      if (b.is_memory_buff or getattr(b, "unremovable", False))
                      and not b.buff_id.startswith("revive_")]
        buffs_cleared = len(unit.buffs) - len(kept_buffs)
        kept_debuffs = [d for d in unit.debuffs
                        if d.is_memory_buff or getattr(d, "unremovable", False)]
        debuffs_cleared = len(unit.debuffs) - len(kept_debuffs)
        unit.buffs = kept_buffs
        unit.debuffs = kept_debuffs

        # 状态标志位从过滤后的 debuffs 重新派生
        unit.is_stunned = any(b.effect_type == SkillEffectType.KNOCKOUT.value
                              for b in unit.debuffs)
        unit.is_frozen = any(b.effect_type == SkillEffectType.FREEZE.value
                             for b in unit.debuffs)

        # 属性重置：HP/ATK/DEF/SPD 回到「第一条命 × 本次倍率」，暴击率不变
        unit.max_hp = new_hp
        unit.current_hp = new_hp
        unit.attack = int(base["attack"])
        unit.defense = int(base["defense"])
        unit.speed = int(base["speed"])
        unit.prev_hp_percent = 100.0

        # 倍率增量以百分比 buff 形式存储（is_memory_buff=True 无条件叠加），
        # 与 PS 技能 buff 一起参与 Base ×(1 + Σ%)，口径与战术演习阶段增量一致。
        delta_pct = (mult - 1.0) * 100.0
        if abs(delta_pct) > 1e-9:
            for effect_type, label in (
                (SkillEffectType.STATUS_ATTACK.value, "复活增量ATK"),
                (SkillEffectType.STATUS_DEFENSE.value, "复活增量DEF"),
                (SkillEffectType.STATUS_SPEED.value, "复活增量SPD"),
            ):
                unit.buffs.append(BuffState(
                    buff_id=f"revive_{n}_{effect_type}_{unit.unit_id}",
                    name=label,
                    effect_type=effect_type,
                    value=delta_pct,
                    duration=-1,          # 永久（下一命复活时清除）
                    timing_type=0,
                    source_unit_id=unit.unit_id,
                    source_skill_id=0,
                    is_debuff=False,
                    value_tag=0,          # 百分比
                    is_memory_buff=True,  # 无条件叠加
                ))

        # 护盾/盾池在倒下时已被打空，复活重置为 0（避免残留孤儿盾池）
        unit.shield = 0
        unit.physical_shield = 0
        unit.en_shield = 0

        unit.current_ap = saved_ap
        unit.current_pp = saved_pp
        unit.current_ep = saved_ep

        unit.is_alive = True
        unit.is_death_notified = False

        _log.info("[DUMMY_REVIVE] ==================================================")
        _log.info("[DUMMY_REVIVE] %s 第 %d/%d 次复活（倍率 x%.4f）",
                  unit.name, n, unit.revive_total, mult)
        _log.info("[DUMMY_REVIVE] HP:  %d -> %d (permanent_flat=%d)",
                  old_hp, new_hp, permanent_flat)
        _log.info("[DUMMY_REVIVE] ATK: %d -> %d | DEF: %d -> %d | SPD: %d -> %d",
                  old_atk, new_attack, old_def, new_defense, old_spd, new_speed)
        _log.info("[DUMMY_REVIVE] 清除 Buff x%d, Debuff x%d",
                  buffs_cleared, debuffs_cleared)
        _log.info("[DUMMY_REVIVE] AP=%d PP=%d EP=%d (保持不变)",
                  saved_ap, saved_pp, saved_ep)
        _log.info("[DUMMY_REVIVE] ==================================================")

        # 重新加入行动轴（与战术演习同规则：本轮初始在轴内且尚未行动过）
        self._rejoin_action_axis_after_revive(unit)

        return {
            "unit_name": self._get_display_name(unit),
            "revive_index": n,
            "revive_total": int(unit.revive_total),
            "multiplier": mult,
            "new_hp": new_hp, "new_atk": new_attack,
            "new_def": new_defense, "new_spd": new_speed,
            "old_hp": old_hp, "old_atk": old_atk,
            "old_def": old_def, "old_spd": old_spd,
            "buffs_cleared": buffs_cleared, "debuffs_cleared": debuffs_cleared,
            "ap": saved_ap, "pp": saved_pp, "ep": saved_ep,
        }

    def _rejoin_action_axis_after_revive(self, unit: UnitState) -> None:
        """复活后按战术演习规则重新加入行动轴（本轮已行动/不在初始轴内则等下轮）。"""
        if not (unit.current_ap > 0 or self.action_axis._is_ep_full(unit)):
            return
        if unit.unit_id in self._acted_this_round:
            _log.info("[DUMMY_REVIVE] %s 本轮已行动，不重新加入行动轴", unit.name)
            return
        if unit.unit_id not in self._round_eligible_ids:
            _log.info("[DUMMY_REVIVE] %s 不在本轮初始行动轴，等下一轮", unit.name)
            return
        # 移除行动轴中已有的同 unit_id 条目，避免重复
        self.action_axis.action_axis = [
            u for u in self.action_axis.action_axis if u.unit_id != unit.unit_id
        ]
        self.action_axis.action_axis.append(unit)
        self.action_axis.resort_action_axis()
        _log.info("[DUMMY_REVIVE] %s 已重新加入行动轴", unit.name)

    def _revive_pending_dummy_deaths(self) -> None:
        """安全网：复活所有「已死亡但仍有复活次数」的木桩（防漏掉钩子的路径）。

        在战斗结束判定前调用，避免「本可复活却被判敌方全灭直接结束」。
        """
        leftovers = [u for u in self.battlefield.get_all_units()
                     if not u.is_alive and self._dummy_can_revive(u)]
        if not leftovers:
            return
        for unit in leftovers:
            _log.warning("[DUMMY_REVIVE] 安全网：%s 死亡但未经过复活钩子，补执行复活",
                         unit.name)
        self._revive_dummies(leftovers)
        if self.narrative:
            self._flush_revive_narrative()

    def _flush_revive_narrative(self) -> None:
        """输出延迟的木桩复活叙事（确保在💀阵亡通知之后）。"""
        for data in getattr(self, "_pending_revive_narrative", []) or []:
            if self.narrative:
                self.narrative.dummy_revive(**data)
        self._pending_revive_narrative = []

    def _remove_caster_death_effects(self, newly_dead: list) -> None:
        """清除新阵亡单位作为「付与者」施加的所有效果（caster-death cleanup）。

        必须在 `_on_deaths_resolved`（战术演习在此复活敌方）**之前**调用：
        复活是「视为倒下」的时点，付与者一旦倒下，其施加的以下效果都应立即解除。

        包含4类（原先只在主AS路径各自调用，导致PS击杀/DoT击杀/蓄力路径漏清理）：
          1. 「高揚」mark 及其 linked debuff（_remove_marks_from_dead_caster）
          2. damage_link buff（死亡者自身 + 以死亡者为source）
          3. heal_link buff（同上）
          4. 带 source_death_remove 标志的 buff/debuff
             （例：220467「軍靴の調べにすくめ！」刻痕「自身が倒れると解除される」、
               130161 def_down、130169「観察」等）

        背景（bug 实例）：军靴の調べにすくめ！赋予我方的「刻痕」带 source_death_remove，
        但该次击杀发生在 PS（ストレラ）结算中，走的是 `_execute_trigger_actions` 的
        PS击杀分支——该分支只调用了 `_on_deaths_resolved`（直接复活、跳过清理），
        于是阶段推进（=视为倒下）后刻痕仍然残留并继续生效。
        """
        if not newly_dead:
            return
        # トリガー検査の後に実行され、self_damage_link_active条件は死亡者のbuff残存を考慮済み
        self._remove_marks_from_dead_caster(newly_dead)
        self._remove_damage_link_from_dead(newly_dead)
        self._remove_heal_link_from_dead(newly_dead)
        self._remove_source_death_buffs_from_dead(newly_dead)

    def _remove_marks_from_dead_caster(self, newly_dead: list) -> None:
        """清除死亡单位施加的「高揚」mark及其linked debuff。
        当施加者被击败时，其施加的所有「高揚」mark及绑定的debuff应立即消失。
        """
        dead_ids = {u.unit_id for u in newly_dead}
        all_units = self.battlefield.get_all_units()
        for alive_unit in all_units:
            if alive_unit.unit_id in dead_ids:
                continue
            # 查找由死亡单位施加的「高揚」mark
            marks_to_remove = [
                d for d in alive_unit.debuffs
                if d.effect_type == SkillEffectType.MARK.value
                and getattr(d, 'name', '') == '高揚'
                and getattr(d, 'source_unit_id', None) in dead_ids
            ]
            for mark in marks_to_remove:
                mark_name = mark.name
                # 移除linked debuff
                linked_debuffs = [
                    d for d in alive_unit.debuffs
                    if getattr(d, 'linked_buff_id', '') == mark_name
                    and getattr(d, 'source_unit_id', None) in dead_ids
                ]
                for ld in linked_debuffs:
                    alive_unit.debuffs.remove(ld)
                    _log.info("[MARK_DEATH] %s: linked debuff '%s' removed (caster %s died)",
                              alive_unit.name, ld.name, mark.source_unit_id)
                alive_unit.debuffs.remove(mark)
                _log.info("[MARK_DEATH] %s: mark '高揚' removed (caster %s died)",
                          alive_unit.name, mark.source_unit_id)

    def _remove_damage_link_from_dead(self, newly_dead: list) -> None:
        """清除死亡单位相关的ダメージリンク（独立存储，不属于buff/debuff）。

        重构后：damage_link存储在unit.damage_links（DamageLinkEntry列表）
        - 死亡者自身的damage_links全部清除
        - 其他单位上partner_unit_id指向死亡者的damage_links也清除（双向同步消失）
        """
        dead_ids = {u.unit_id for u in newly_dead}
        all_units = self.battlefield.get_all_units()
        for unit in all_units:
            # 死亡者自身的damage_links全部清除
            if unit.unit_id in dead_ids:
                if unit.damage_links:
                    _log.info("[DAMAGE_LINK_DEATH] %s: removed all %d damage_link entries (unit dead)",
                              unit.name, len(unit.damage_links))
                    unit.damage_links = []
                continue
            # 其他单位上partner_unit_id指向死亡者的damage_links清除
            to_keep = []
            removed = 0
            for entry in unit.damage_links:
                if entry.partner_unit_id in dead_ids:
                    removed += 1
                    _log.info("[DAMAGE_LINK_DEATH] %s: damage_link removed (partner=%s dead, link_id=%s, direction=%s)",
                              unit.name, entry.partner_unit_id, entry.link_id, entry.direction)
                else:
                    to_keep.append(entry)
            if removed > 0:
                unit.damage_links = to_keep

    def _remove_heal_link_from_dead(self, newly_dead: list) -> None:
        """清除死亡单位相关的回復リンクbuff。
        - 死亡者自身のheal_link buffを削除
        - 死亡者をsource_unit_id(転送先)とするheal_link buffを全ユニットから削除
        """
        dead_ids = {u.unit_id for u in newly_dead}
        all_units = self.battlefield.get_all_units()
        for unit in all_units:
            to_remove = []
            for buff in unit.buffs + unit.debuffs:
                if buff.effect_type != SkillEffectType.HEAL_LINK.value:
                    continue
                # 死亡者自身のbuff、または死亡者をsource(転送先)とするbuffを削除
                if unit.unit_id in dead_ids or buff.source_unit_id in dead_ids:
                    to_remove.append(buff.buff_id)
                    _log.info("[HEAL_LINK_DEATH] %s: heal_link buff removed (buff_id=%s, source=%s, unit_dead=%s)",
                              unit.name, buff.buff_id, buff.source_unit_id,
                              unit.unit_id in dead_ids)
            if to_remove:
                unit.buffs = [b for b in unit.buffs if b.buff_id not in to_remove]
                unit.debuffs = [b for b in unit.debuffs if b.buff_id not in to_remove]

    def _remove_source_death_buffs_from_dead(self, newly_dead: list) -> None:
        """清除死亡单位施加的带 source_death_remove 标志的 buff/debuff。

        当施加者被击败时，其施加的所有 source_death_remove=True 的 buff/debuff 应立即消失。
        例: 130161 PS1 オブ・ザ・グラウンド「防御デバフは付与者が倒れると解除される」
        """
        dead_ids = {u.unit_id for u in newly_dead}
        all_units = self.battlefield.get_all_units()
        for unit in all_units:
            if unit.unit_id in dead_ids:
                continue
            to_remove = []
            for buff in unit.buffs + unit.debuffs:
                if getattr(buff, 'source_death_remove', False) and buff.source_unit_id in dead_ids:
                    to_remove.append(buff.buff_id)
                    _log.info("[SOURCE_DEATH_REMOVE] %s: buff '%s' (effect_type=%s) removed (caster %s died)",
                              unit.name, buff.name, buff.effect_type, buff.source_unit_id)
            if to_remove:
                unit.buffs = [b for b in unit.buffs if b.buff_id not in to_remove]
                unit.debuffs = [b for b in unit.debuffs if b.buff_id not in to_remove]

    def _trigger_damage_link_for_dot(self, unit: UnitState, dot_damage: int) -> None:
        """DoT（炎上/毒）ダメージに対するダメージリンク転送。
        公式仕様: DoTリンクダメージはシールドで吸収不可、直接HPに適用。
        リンクダメージは再度リンクされない（再帰防止）。

        重构后：从unit.damage_links读取（DamageLinkEntry列表），
        仅处理direction="outgoing"或"bidirectional"的entry。

        【伤害转移】outgoing方向（to_caster/to_primary_target）：源目标回退HP
        is_sharing=True时：伤害共享，源目标不回退HP（如110071/210114）
        bidirectional方向（「共有」）：伤害复制，源目标不回退
        """
        if dot_damage <= 0:
            return
        # 仅处理outgoing和bidirectional方向的link
        active_links = [dl for dl in unit.damage_links
                        if dl.direction in ("outgoing", "bidirectional")]
        if not active_links:
            return
        all_units = self.battlefield.get_all_units()
        for dl in active_links:
            linker = next((u for u in all_units if u.unit_id == dl.partner_unit_id), None)
            if linker and linker.is_alive and linker.unit_id != unit.unit_id:
                transfer_dmg = int(dot_damage * dl.value / 100)
                if transfer_dmg <= 0:
                    continue

                # 【伤害转移】outgoing方向且非共享模式：源目标回退HP（DoT伤害转移）
                # is_sharing=True时：伤害共享，源目标不回退HP
                # 回退量 = 实际HP损失 - 应该HP损失
                #   实际HP损失 = dot_damage（DoT造成的HP损失）
                #   应该HP损失 = min(剩余伤害, hp_before)（转移后源目标应承受的HP损失）
                #   剩余伤害 = dot_damage - transfer_dmg
                source_hp_restored = 0
                if dl.direction == "outgoing" and not dl.is_sharing:
                    remaining_dot_dmg = dot_damage - transfer_dmg
                    source_expected_hp_loss = min(remaining_dot_dmg, unit.current_hp + dot_damage)
                    source_hp_restored = dot_damage - source_expected_hp_loss
                    if source_hp_restored > 0:
                        unit.current_hp = min(unit.max_hp, unit.current_hp + source_hp_restored)
                        unit.damage_taken_total -= source_hp_restored
                        unit.cumulative_hp_damage -= source_hp_restored
                        _log.info("[DAMAGE_LINK_DOT_TRANSFER] %s: HP restored %d (transfer mode, %.0f%%), hp %d->%d, remaining_dmg=%d",
                                  unit.name, source_hp_restored, dl.value,
                                  unit.current_hp - source_hp_restored, unit.current_hp, remaining_dot_dmg)

                # DoTリンクダメージはシールド吸収不可、直接HP減少
                linker.current_hp = max(0, linker.current_hp - transfer_dmg)
                linker.damage_taken_total += transfer_dmg
                # 累计伤害更新（用于触发on_cumulative_damage类PS）
                linker.cumulative_hp_damage += transfer_dmg
                _log.info("[DAMAGE_LINK_DOT] %s -> %s: transferred %d dmg (DoT, %.0f%% of %d), linker hp %d->%d",
                          unit.name, linker.name, transfer_dmg, dl.value,
                          dot_damage, linker.current_hp + transfer_dmg, linker.current_hp)

                # DoT链接伤害叙事日志输出
                if self.narrative:
                    source_dname = self._get_display_name(unit)
                    linker_dname = self._get_display_name(linker)
                    line = (f"  [链接伤害] {source_dname} → {linker_dname} (HP:{linker.current_hp}/{linker.max_hp}): "
                            f"{transfer_dmg} 点DoT链接伤害 (源DoT伤害:{dot_damage} × {dl.value:.0f}%)")
                    if source_hp_restored > 0:
                        line += (f" [伤害转移] {source_dname} HP回复{source_hp_restored} "
                                 f"(HP:{unit.current_hp}/{unit.max_hp})")
                    elif dl.is_sharing:
                        line += f" [伤害共享] {source_dname} 承受全部伤害"
                    self.narrative._add(line)

    def _on_death_narrative_complete(self, newly_dead: list) -> None:
        """死亡通知叙事输出完毕后的钩子。子类可覆写此方法输出复活等叙事。

        此方法在死亡通知（💀【阵亡】）输出之后调用，确保复活叙事出现在死亡通知之后。

        Args:
            newly_dead: 本次行动中新阵亡的单位列表
        """
        self._flush_revive_narrative()

    @staticmethod
    def _is_element_advantage(caster_elem: int, target_elem: int) -> bool:
        advantages = {1: 3, 2: 1, 3: 4, 4: 2, 5: 6, 6: 5}
        return advantages.get(caster_elem) == target_elem

    def _check_and_apply_status_effects(self, unit: UnitState) -> None:
        # 始终从debuff列表同步标志位，确保与实际状态一致
        # 避免因aura过期/移除时_sync_stun_freeze_flags未被调用导致标志位不同步
        unit.is_stunned = self.status_service.is_stunned(unit)
        if unit.is_stunned:
            _log.info("[ACT]   %s 眩晕中", unit.name)
            if self.narrative:
                self.narrative.stunned(self._get_display_name(unit))

        unit.is_frozen = self.status_service.is_frozen(unit)
        if unit.is_frozen:
            _log.info("[ACT]   %s 冰冻中", unit.name)
            if self.narrative:
                self.narrative.frozen(self._get_display_name(unit))

        # DoT结算顺序: 毒 → 炎上（按游戏内表现）
        # 毒伤害依赖当前HP（current_hp * pct），必须先结算，否则炎上先扣HP会导致毒伤害亏损
        poison_dmg, poison_calc = self.status_service.apply_poison_damage(unit)
        if poison_dmg > 0:
            unit.damage_taken_total += poison_dmg
            poison_sources = [b for b in unit.debuffs if b.effect_type == SkillEffectType.POISON.value]
            if poison_sources:
                source_id = poison_sources[0].source_unit_id
                source_unit = next((u for u in self.battlefield.get_all_units() if u.unit_id == source_id), None)
                if source_unit:
                    source_unit.damage_dealt_total += poison_dmg
                tracker = getattr(self.battlefield, 'scoring_tracker', None)
                if tracker is not None:
                    source_side = "ally" if source_unit and source_unit.side.value == "ally" else "enemy"
                    target_side = "ally" if unit.side.value == "ally" else "enemy"
                    source_name = source_unit.name if source_unit else source_id
                    tracker.record_damage(
                        source_id=source_id, source_name=source_name, source_side=source_side,
                        target_id=unit.unit_id, target_name=unit.name, target_side=target_side,
                        actual_damage=poison_dmg, shield_absorbed=0,
                    )
            if self.narrative:
                self.narrative.poison_damage(self._get_display_name(unit), poison_dmg, unit.current_hp, unit.max_hp, poison_calc)

        burn_dmg, burn_stacks, burn_calc = self.status_service.apply_burn_damage(unit)
        if burn_dmg > 0:
            unit.damage_taken_total += burn_dmg
            # Find burn source and update their damage_dealt_total + tracker
            burn_sources = [b for b in unit.debuffs if b.effect_type == SkillEffectType.CONFLAGRATION.value]
            if burn_sources:
                source_id = burn_sources[0].source_unit_id
                source_unit = next((u for u in self.battlefield.get_all_units() if u.unit_id == source_id), None)
                if source_unit:
                    source_unit.damage_dealt_total += burn_dmg
                tracker = getattr(self.battlefield, 'scoring_tracker', None)
                if tracker is not None:
                    source_side = "ally" if source_unit and source_unit.side.value == "ally" else "enemy"
                    target_side = "ally" if unit.side.value == "ally" else "enemy"
                    source_name = source_unit.name if source_unit else source_id
                    tracker.record_damage(
                        source_id=source_id, source_name=source_name, source_side=source_side,
                        target_id=unit.unit_id, target_name=unit.name, target_side=target_side,
                        actual_damage=burn_dmg, shield_absorbed=0,
                    )
            if self.narrative:
                self.narrative.burn_damage(self._get_display_name(unit), burn_dmg, unit.current_hp, unit.max_hp, burn_stacks, burn_calc)

        # ダメージリンク転送（DoT用）: 炎上/毒のダメージもリンク対象
        # ただしDoTリンクダメージはシールドで吸収不可（公式仕様）
        if (burn_dmg > 0 or poison_dmg > 0) and unit.is_alive:
            self._trigger_damage_link_for_dot(unit, burn_dmg + poison_dmg)

        # 行動時ダメージ：行动时受到施法者攻击力x%的EN伤害
        action_dmg, action_shield_absorbed = self.status_service.apply_action_damage(unit)
        if action_dmg > 0 or action_shield_absorbed > 0:
            unit.damage_taken_total += action_dmg
            action_dmg_sources = [b for b in unit.debuffs if b.effect_type == SkillEffectType.ACTION_DAMAGE.value]
            if action_dmg_sources:
                source_id = action_dmg_sources[0].source_unit_id
                source_unit = next((u for u in self.battlefield.get_all_units() if u.unit_id == source_id), None)
                if source_unit:
                    source_unit.damage_dealt_total += action_dmg
            if self.narrative:
                self.narrative.action_damage(self._get_display_name(unit), action_dmg, unit.current_hp, unit.max_hp,
                                             shield_absorbed=action_shield_absorbed)

        # DOT/行動時ダメージ处理后、HOT回復前にHP阈值触发器检查（如再起律動、リカバリーブースト）
        # 必须在HOT回復前检查，否则DOT将HP打到阈值以下后HOT又把HP拉回阈值以上，
        # trigger_hp_below会因prev和current都高于阈值而检测不到跨越（如技能「再起律動」bug）
        if burn_dmg > 0 or poison_dmg > 0 or action_dmg > 0:
            hp_below_actions = self.trigger_service.trigger_hp_below(self.battlefield, [unit])
            if hp_below_actions:
                self._execute_global_trigger_actions(hp_below_actions)

            # 累计伤害触发器检查
            cumulative_dmg_actions = self.trigger_service.trigger_cumulative_damage(self.battlefield, [unit])
            if cumulative_dmg_actions:
                self._execute_global_trigger_actions(cumulative_dmg_actions)

        regen_amount, regen_details = self.status_service.apply_regen(unit, self.damage_service, self.battlefield)
        if regen_amount > 0:
            # 计分追踪：按HOT来源分别记录回复（敌方回复需要从得分中扣除）
            # 修复: 之前source/target都填被治疗者，导致hp_healed错误累加到被治疗者
            tracker = getattr(self.battlefield, 'scoring_tracker', None)
            if tracker is not None:
                unit_side = "ally" if unit.side.value == "ally" else "enemy"
                all_units = self.battlefield.get_all_units()
                for rd in regen_details:
                    source_id = rd.get('source_unit_id') or unit.unit_id
                    source_unit = next((u for u in all_units if u.unit_id == source_id), None)
                    if source_unit:
                        source_name = source_unit.name
                        source_side = "ally" if source_unit.side.value == "ally" else "enemy"
                    else:
                        # 施法者已不在战场，回退到自身（保持兼容）
                        source_name = unit.name
                        source_side = unit_side
                    tracker.record_heal(
                        source_id=source_id, source_name=source_name, source_side=source_side,
                        target_id=unit.unit_id, target_name=unit.name, target_side=unit_side,
                        heal_amount=rd['amount'],
                    )
            if self.narrative:
                # HOT可能有多个来源，每个来源单独输出
                # 2026-10-12: 来源=HOTの施加者（source_unit_id），与游戏 log 的 SourcePawn 一致。
                # 旧实现误用持有者(unit)自身；game 实测（battle_004）唯一無二 的 HOT tick
                # 来源恒为施加者 唯一無二，即使目标是 混沌/世界/ノーブル/心色。
                for rd in regen_details:
                    _src_id = rd.get('source_unit_id')
                    _src_unit = next((u for u in self.battlefield.get_all_units()
                                      if u.unit_id == _src_id), None) if _src_id else None
                    self.narrative.heal(source_name=self._get_display_name(_src_unit or unit),
                                       target_name=self._get_display_name(unit),
                                       amount=rd['amount'],
                                       source_hp=f"HP:{unit.current_hp}/{unit.max_hp}",
                                       hp_before=unit.current_hp - regen_amount if len(regen_details) == 1 else unit.current_hp - rd['amount'],
                                       target_max_hp=unit.max_hp)
                    # 回復リンク転送叙事ログ (HOT経由)
                    for lt in rd.get('heal_link_transfers', []):
                        self.narrative.heal_link_transfer(
                            source_name=self._get_display_name(lt["source_id"]),
                            linker_name=self._get_display_name(lt["linker_id"]),
                            transfer_heal=lt["transfer_heal"],
                            hp_before=lt["hp_before"],
                            hp_after=lt["hp_after"],
                            max_hp=lt["max_hp"],
                            link_value=lt["link_value"],
                            source_theoretical_heal=lt["source_theoretical_heal"],
                        )
        else:
            # regen_amount=0（満血等）でもheal_link転送は発生する（理論回復量で転送）
            # HOT回復の叙事ログは出力しないが、heal_link転送の叙事ログのみ出力
            # 2026-10-12: 満血時も amount=0 のHOT tick叙事を出力——游戏服务端对
            # 满血 HOT tick 也发 PawnReceivedHealing（amount=0）事件，
            # battle_compare HP 轨迹校验依赖两侧事件序列一致（实测 game 27 vs sim 26）。
            if self.narrative:
                for rd in regen_details:
                    # 来源=HOTの施加者（与上分支同理，游戏 log 的 SourcePawn 恒为施加者）
                    _src_id = rd.get('source_unit_id')
                    _src_unit = next((u for u in self.battlefield.get_all_units()
                                      if u.unit_id == _src_id), None) if _src_id else None
                    self.narrative.heal(source_name=self._get_display_name(_src_unit or unit),
                                        target_name=self._get_display_name(unit),
                                        amount=rd['amount'],
                                        source_hp=f"HP:{unit.current_hp}/{unit.max_hp}",
                                        hp_before=unit.current_hp,
                                        target_max_hp=unit.max_hp)
                    for lt in rd.get('heal_link_transfers', []):
                        self.narrative.heal_link_transfer(
                            source_name=self._get_display_name(lt["source_id"]),
                            linker_name=self._get_display_name(lt["linker_id"]),
                            transfer_heal=lt["transfer_heal"],
                            hp_before=lt["hp_before"],
                            hp_after=lt["hp_after"],
                            max_hp=lt["max_hp"],
                            link_value=lt["link_value"],
                            source_theoretical_heal=lt["source_theoretical_heal"],
                        )

    def _collect_debuff_trigger_data(self, skill_result: Dict) -> Tuple[List[str], Set[str], Set[str]]:
        """从技能结果中收集debuff触发器数据（同时处理aura和add_status两种类型）"""
        aura_target_ids = []
        new_knockout_target_ids = set()
        applied_debuff_types = set()
        for applied in skill_result.get("effects_applied", []):
            et = applied.get("effect_type")
            is_debuff = applied.get("is_debuff")
            if not is_debuff:
                continue
            if et == "aura":
                for aura_detail in applied.get("auras", []):
                    aura_target_ids.append(aura_detail["target_id"])
                    if aura_detail.get("is_new_knockout"):
                        new_knockout_target_ids.add(aura_detail["target_id"])
                    effect_type = aura_detail.get("effect", "")
                    if effect_type:
                        applied_debuff_types.add(effect_type)
            elif et == "add_status":
                for status_detail in applied.get("statuses", []):
                    aura_target_ids.append(status_detail["target_id"])
                    effect_type = status_detail.get("effect", "")
                    if effect_type:
                        applied_debuff_types.add(effect_type)
                        if effect_type.lower() == "knockout":
                            new_knockout_target_ids.add(status_detail["target_id"])
        return aura_target_ids, new_knockout_target_ids, applied_debuff_types

    # 主动攻击型 PS trigger_type 集合：这些 PS 的伤害应触发被攻撃反応（after_self_attacked 等）。
    # after_as_attacked 是反击型 PS（被 AS 攻击后主动反击），其攻击应触发被攻撃反応，
    # 与 on_skill_use_count/on_critical/after_as_attack/after_ally_as_attack 等主动攻击型 PS 一致。
    # 反应型 PS（after_self_attacked/after_ally_attacked 等）不在集合中，避免反应链递归：
    # after_as_attacked 反击 → _trigger_being_attacked_reactions → after_self_attacked/after_ally_attacked
    # → after_self_attacked/after_ally_attacked 不在集合中，不会再次触发 _trigger_being_attacked_reactions，链终止。
    # on_cumulative_damage 已从全局路径移到 Phase2 的 _execute_trigger_actions 路径，
    # 需加入此集合以确保其攻击触发被攻撃反応（如 それはやりすぎ！+ 攻击触发 ブレイブリフト）。
    # 其他全局型 PS（on_turn_end/on_hp_below/on_unit_count_below）
    # 仍走 _execute_global_trigger_actions 路径，已自带被攻撃反応处理，不在此集合中。
    _ACTIVE_ATTACK_TRIGGER_TYPES = {
        'on_skill_use_count', 'on_critical',
        'after_as_attack', 'after_own_action', 'after_ally_as_attack',
        'after_as_attacked', 'on_cumulative_damage',
    }

    def _trigger_being_attacked_reactions(self, attacker: UnitState,
                                          damaged_targets: list,
                                          skill_name: str) -> None:
        """对 PS 攻击的 damaged_targets 触发被攻撃反応触发器。

        顺序：hp_below → after_self_attacked → after_ally_attacked（hp_below owner 抑制 after_ally_attacked）。
        必须在死亡处理前执行，确保被攻击方的 PS（如「外殻強化」230029 的 def_up）
        在被击杀前能反应。

        与 AS 路径不同，PS 攻击不触发 after_as_attacked/after_as_attacked_ally
        （仅 AS 主目标）和 after_ally_as_attack/after_self_as（AS 攻撃後追撃型PS）。
        """
        if not damaged_targets:
            return
        unique_damaged = list({u.unit_id: u for u in damaged_targets}.values())
        primary_target = damaged_targets[0]

        # hp_below 优先于 after_self_attacked（与 AS 路径保持一致）
        hp_below_actions = self.trigger_service.trigger_hp_below(
            self.battlefield, unique_damaged)
        self._execute_trigger_actions(hp_below_actions, attacker)
        owners_with_hp_below = set(
            a.instance.owner.unit_id for a in hp_below_actions)

        # after_self_attacked: 被攻击方自身的 PS（如「外殻強化」def_up）
        after_self_actions = self.trigger_service.trigger_after_self_attacked(
            unique_damaged, self.battlefield,
            actor=attacker, primary_target=primary_target)
        if after_self_actions:
            _log.info("[POST_PS_ATTACK] after_self_attacked triggers: %d (from PS[%s] by %s)",
                      len(after_self_actions), skill_name, attacker.name)
        self._execute_trigger_actions(after_self_actions, attacker)

        # after_ally_attacked: 被攻击方友方的 PS（hp_below owner 抑制）
        after_ally_actions = self.trigger_service.trigger_after_ally_attacked(
            unique_damaged, self.battlefield,
            actor=attacker, primary_target=primary_target)
        after_ally_actions = [
            a for a in after_ally_actions
            if a.instance.owner.unit_id not in owners_with_hp_below]
        if after_ally_actions:
            _log.info("[POST_PS_ATTACK] after_ally_attacked triggers: %d (from PS[%s] by %s)",
                      len(after_ally_actions), skill_name, attacker.name)
        self._execute_trigger_actions(after_ally_actions, attacker)

        # 被攻撃反応 PS 可能产生新的暴击触发器
        self._flush_deferred_crit_triggers(attacker)

    def _compute_per_hit_reset_values(self, damaged_units) -> dict:
        """per-hit replayによる累計傷害PP不足時のリセット値を計算。

        ゲーム内挙動：累計傷害はper-hit判定（各hit後に閾値チェック）。
        PP不足でPS実行不可の場合：
        - 中間hit（最終hit以外）で閾値超過 → excess (cumulative - threshold) にリセット
        - 最終hitで閾値超過 → 0にリセット
        単hitスキルは唯一のhit=最終hit → 常に0リセット（従来通り）。
        多hitスキルの中間hitはexcessを保持し、後続hitが累積して閾値再超過可能。

        skill_service._per_hit_hp_lossesから各目標のper-hit HP損失を取得し、
        per-hit閾値チェックをreplayしてリセット値を決定する。
        """
        reset_values = {}
        per_hit_data = getattr(self.skill_service, '_per_hit_hp_losses', {})
        if not per_hit_data:
            return reset_values
        for unit in damaged_units:
            if unit.unit_id not in per_hit_data:
                continue
            threshold = self.trigger_service._get_cumulative_damage_threshold(unit)
            if threshold is None:
                continue
            threshold_value = unit.max_hp * threshold / 100
            threshold_int = int(threshold_value)
            hit_losses = per_hit_data[unit.unit_id]
            if not hit_losses:
                continue
            # per-hit replay
            cumulative = unit.cumulative_hp_damage - sum(hit_losses)
            for i, hit_loss in enumerate(hit_losses):
                cumulative += hit_loss
                is_last_hit = (i == len(hit_losses) - 1)
                if cumulative >= threshold_value:
                    if is_last_hit:
                        cumulative = 0
                    else:
                        cumulative = cumulative - threshold_int
            reset_values[unit.unit_id] = cumulative
            _log.info("[CUMULATIVE_PER_HIT] %s: per-hit replay reset_value=%d (hit_count=%d, threshold=%.0f)",
                      unit.name, cumulative, len(hit_losses), threshold_value)
        return reset_values

    def _reset_simultaneous_limit_phase_flags(self) -> None:
        """同時発動制限新机制：重置全局标志位（每个战斗流程时机开始时调用）
        5类时机：战斗开始/回合开始/AS执行前/AS执行后行动结束前/回合结束
        """
        self.trigger_service._simultaneous_limit_triggered_in_phase = False
        self.trigger_service._exclusive_group_triggered = set()
        # 130159 アクア・セービング: PS互斥机制，重置当前phase内已触发的PS skill_id集合
        # self_ps_lower_priority_than 条件通过此集合检查高优先级PS是否已触发
        self.trigger_service._triggered_ps_ids_in_phase = set()

    def _reset_once_per_action_records(self, acting_unit: UnitState) -> None:
        """once_per_action：行动单位变化时清空全体单位的本行动触发记录。

        「一次行动」定义为**行动单位不变**：从行动轴上的单位开始行动，
        到下一个单位开始行动为止。因此同一行动内由其他单位发起的追击
        （after_ally_as_attack 追撃等）仍属于同一行动，其 once_per_action PS
        不得重复发动（如 230500 ランパートシャッター+ 不得重复生效格挡）。

        与 `_reset_simultaneous_limit_phase_flags` 的区别：后者按「时机(phase)」
        重置（5类时机各一次），本方法按「行动」重置——追击处于不同 phase，
        故 phase 级标志无法阻止同一行动内的重复发动。
        """
        self._once_per_action_acting_unit = acting_unit.unit_id
        for _u in self.battlefield.get_all_units():
            if _u.once_per_action_triggered:
                _log.info("[ONCE_PER_ACTION] %s: clearing once_per_action record for new action (acting unit: %s)",
                          _u.name, acting_unit.name)
                _u.once_per_action_triggered.clear()

    def _mark_simultaneous_limit_triggered(self, skill_id: int) -> None:
        """同時発動制限新机制：PS成功执行后设置标志位
        - simultaneous_limit PS: 设置全局标志位，该时机内其他simultaneous_limit PS不可触发
        - exclusive_group PS: 添加group到集合，同group的其他PS不可触发
        - _triggered_ps_ids_in_phase: 记录所有成功执行的PS skill_id（无条件下添加），
          供 self_ps_lower_priority_than 条件检查
        """
        # 130159 アクア・セービング: 无条件记录PS skill_id，供 self_ps_lower_priority_than 检查
        self.trigger_service._triggered_ps_ids_in_phase.add(skill_id)
        parsed = self.data_loader.get_parsed_skill_data(skill_id) if self.data_loader else None
        if not parsed:
            return
        if parsed.get('simultaneous_limit'):
            self.trigger_service._simultaneous_limit_triggered_in_phase = True
            _log.info("[SIMULTANEOUS_LIMIT_PHASE] PS[%d] set phase flag (simultaneous_limit)", skill_id)
        excl_group = parsed.get('exclusive_group')
        if excl_group:
            self.trigger_service._exclusive_group_triggered.add(excl_group)
            _log.info("[EXCLUSIVE_GROUP] PS[%d] marked group '%s' as triggered", skill_id, excl_group)

    def _execute_trigger_actions(self, actions, source_unit: UnitState) -> None:
        if not actions:
            return
        _log.info("[TRIGGER_EXEC] _execute_trigger_actions called with %d actions, source=%s",
                  len(actions), source_unit.name)
        for i, action in enumerate(actions):
            owner = action.instance.owner
            skill_data = self.data_loader.get_skill_by_id(action.skill_id)
            skill_name = skill_data.name if skill_data else "?"
            _log.info("[PS_EXEC] %s triggers %s PS[%s] (id=%d)",
                      source_unit.name, owner.name,
                      skill_name, action.skill_id)

            if not owner.is_alive:
                continue
            if owner.is_stunned or owner.is_frozen or owner.is_charging:
                _log.info("[PS_EXEC] %s: SKIPPED PS[%s] (stunned=%s frozen=%s charging=%s)",
                          owner.name, skill_name, owner.is_stunned, owner.is_frozen, owner.is_charging)
                continue
            if getattr(owner, 'is_confused', False) or getattr(owner, 'is_genwaku', False):
                _log.info("[PS_EXEC] %s: SKIPPED PS[%s] (confused=%s genwaku=%s)",
                          owner.name, skill_name, owner.is_confused, owner.is_genwaku)
                continue

            if not self.skill_service.check_skill_cost(owner, action.skill_id):
                _log.info("[PS_EXEC] PS[%s] insufficient resources for %s", skill_name, owner.name)
                # on_cumulative_damage触发器：PP不足无法执行时，按per-hit重置值清空累计伤害计数器
                # 单hit技能重置为0；多hit技能中间hit重置为超额部分(cumulative-threshold)，最后hit重置为0
                _parsed_fail = self.data_loader.get_parsed_skill_data(action.skill_id) if self.data_loader else None
                if _parsed_fail and _parsed_fail.get('trigger_type') == 'on_cumulative_damage':
                    _reset_val = action.parameters.get('cumulative_pp_zero_reset', 0) if hasattr(action, 'parameters') else 0
                    owner.cumulative_hp_damage = _reset_val
                    _log.info("[CUMULATIVE_DMG_RESET] %s: cumulative_hp_damage reset to %d (PP insufficient, PS[%s] cannot execute)",
                              owner.name, _reset_val, skill_name)
                    # 味方累計型（他の味方が累計…）：被弾単位のカウンターもリセットして再装填
                    # （同一イベントで複数味方が越えた場合、mergedリスト全員分リセット。
                    #   残留すると次回の全スキャンで再収集・再発動してしまう）
                    _tb_list = action.parameters.get('cumulative_triggered_by') if hasattr(action, 'parameters') else None
                    if _tb_list:
                        _reset_names = [u.name for u in _tb_list if u is not owner]
                        for _tb in _tb_list:
                            if _tb is not owner:
                                _tb.cumulative_hp_damage = _reset_val
                        if _reset_names:
                            _log.info("[CUMULATIVE_DMG_RESET] triggered_by %s: cumulative_hp_damage reset to %d (ally-cumulative PS[%s] cannot execute)",
                                      ", ".join(_reset_names), _reset_val, skill_name)
                # crit_count_mod条件触发器（如 ラッキー4！）：PP不足无法执行时直接清空暴击计数
                # 实战验证：若保留计数，下次暴击后会立即误触发（跨技能残留）
                if _parsed_fail:
                    _gc_fail = _parsed_fail.get('global_condition', {})
                    if _gc_fail and _gc_fail.get('type') == 'crit_count_mod':
                        owner.crit_counter = 0
                        _log.info("[CRIT_RESET] %s: crit_counter reset to 0 (PP insufficient, PS[%s] cannot execute)",
                                  owner.name, skill_name)
                continue

            if self.narrative:
                self.narrative.ps_trigger(self._get_display_name(owner), skill_name, self._get_display_name(source_unit))
                self.narrative.skill_prepare(owner, skill_name, 2, self._get_display_name(owner))


            self.skill_service.deduct_skill_cost(owner, action.skill_id)

            if self.narrative:
                cost = skill_data.resource_cost if skill_data else 1
                self.narrative.resource_deduct(self._get_display_name(owner), 2, cost,
                                               owner.current_ap, self.resource_service.get_max_ap(owner),
                                               owner.current_pp, owner.initial_passive_point,
                                               owner.current_ep, owner.max_extra_point)

            units_before = set(u.unit_id for u in self.battlefield.get_all_units() if u.is_alive)

            trigger_attacker = action.parameters.get('trigger_attacker') if hasattr(action, 'parameters') else None
            primary_target = action.parameters.get('primary_target') if hasattr(action, 'parameters') else None
            damaged_targets = action.parameters.get('targets') if hasattr(action, 'parameters') else None
            total_damage = action.parameters.get('total_damage') if hasattr(action, 'parameters') else None
            if trigger_attacker:
                self.skill_service._trigger_attacker = trigger_attacker
            if primary_target:
                self.skill_service._primary_target = primary_target
            if damaged_targets:
                self.skill_service._damaged_targets = damaged_targets
            if total_damage is not None:
                self.skill_service._trigger_total_damage = total_damage
            else:
                self.skill_service._trigger_total_damage = 0

            skill_result = self.skill_service.execute_skill(
                caster=owner,
                skill_id=action.skill_id,
                battlefield=self.battlefield,
                skip_cost=True,
                defer_crit_triggers=True,
            )

            if trigger_attacker:
                self.skill_service._trigger_attacker = None
            if primary_target:
                self.skill_service._primary_target = None
            if damaged_targets:
                self.skill_service._damaged_targets = None

            # Guard cleanup: PS技能执行完毕后立即清理由该施法者触发的Guard buff
            # Guard效果只在触发它的那次技能攻击中生效，后续技能不应享受Guard减伤
            self._cleanup_guard_buffs(owner)

            if skill_result.get("success"):
                # 同時発動制限新机制：PS成功执行后设置标志位（影响该时机内后续PS的触发资格）
                self._mark_simultaneous_limit_triggered(action.skill_id)
                damaged_targets_reaction = self._log_narrative_effects(owner, skill_result, skill_name, 2, action.skill_id)
                self.skill_service.update_cooldown_after_skill_use(owner, action.skill_id)

                # crit_count_mod触发器：PS技能执行成功后清空暴击计数器
                # 延迟清空确保PP不足时计数器保持不变，下次暴击仍可触发
                parsed = self.data_loader.get_parsed_skill_data(action.skill_id) if self.data_loader else None
                trigger_type = None
                if parsed:
                    gc = parsed.get('global_condition', {})
                    if gc and gc.get('type') == 'crit_count_mod':
                        owner.crit_counter = 0
                        _log.info("[CRIT_RESET] %s: crit_counter reset to 0 after PS[%s] executed successfully",
                                  owner.name, skill_name)

                    # on_cumulative_damage触发器：PS技能执行成功后清空累计伤害计数器
                    trigger_type = parsed.get('trigger_type')
                    if trigger_type == 'on_cumulative_damage':
                        owner.cumulative_hp_damage = 0
                        _log.info("[CUMULATIVE_DMG_RESET] %s: cumulative_hp_damage reset to 0 after PS[%s] executed successfully",
                                  owner.name, skill_name)
                        # 味方累計型（他の味方が累計…）：被弾単位のカウンターもリセット
                        # （「たびに」=25%チャunksごとの再装填。リセットしないと閾値超過中の
                        #   全ての被弾で再発動してしまう。同一イベントで複数味方が越えた場合は
                        #   mergedリスト全員分リセット）
                        _tb_list = action.parameters.get('cumulative_triggered_by') if hasattr(action, 'parameters') else None
                        if _tb_list:
                            _reset_names = [u.name for u in _tb_list if u is not owner]
                            for _tb in _tb_list:
                                if _tb is not owner:
                                    _tb.cumulative_hp_damage = 0
                            if _reset_names:
                                _log.info("[CUMULATIVE_DMG_RESET] triggered_by %s: cumulative_hp_damage reset to 0 (ally-cumulative PS[%s] executed)",
                                          ", ".join(_reset_names), skill_name)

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

                # Update skill_use_count for PS skills (needed for skill_use_count_modulo triggers)
                owner.skill_use_count[action.skill_id] = owner.skill_use_count.get(action.skill_id, 0) + 1
                _log.info("[SKILL_COUNT] PS skill_use_count updated (_execute_trigger_actions): %s skill[%d] -> count=%d, full=%s",
                          owner.name, action.skill_id, owner.skill_use_count[action.skill_id], dict(owner.skill_use_count))

                # 检查PS技能触发的skill_use_count_modulo触发器（如「お母様、見ててください……！」）
                # 如果PP足够，立即执行；PP不足则设置pending，等待下一次PS技能执行后再检查
                self._check_and_execute_ps_skill_count_triggers(owner)

                # 触发被攻撃反応触发器：主动攻击型 PS（如 on_skill_use_count 的「期待に応えたい」、
                # on_critical、after_as_attack、after_ally_as_attack）的攻击应触发被攻击方的 PS
                # （如「外殻強化」after_self_attacked 的 def_up），与全局 PS 攻击路径一致。
                # 必须在死亡处理前触发，确保被攻击方的 PS 在被击杀前能反应。
                # 反应型 PS（after_self_attacked/after_ally_attacked 等）不再触发被攻撃反応，避免递归。
                if trigger_type in self._ACTIVE_ATTACK_TRIGGER_TYPES and damaged_targets_reaction:
                    self._trigger_being_attacked_reactions(owner, damaged_targets_reaction, skill_name)

                # 收集debuff触发数据（但延迟到复活后执行，确保被击杀的目标复活后能触发自身PS）
                ps_deferred_aura_data = None
                had_aura = any(
                    applied.get("effect_type") in ("aura", "add_status")
                    for applied in skill_result.get("effects_applied", [])
                )
                if had_aura:
                    aura_target_ids, new_ko_ids, applied_debuff_types = \
                        self._collect_debuff_trigger_data(skill_result)
                    if aura_target_ids:
                        ps_deferred_aura_data = (aura_target_ids, new_ko_ids, applied_debuff_types)

                ps_newly_dead = []
                for u in self.battlefield.get_all_units():
                    if u.unit_id in units_before and not u.is_alive:
                        ps_newly_dead.append(u)

                if self.narrative:
                    for u in ps_newly_dead:
                        if not u.is_death_notified:
                            self.narrative.death(self._get_display_name(u))
                            u.is_death_notified = True

                if ps_newly_dead:
                    death_actions = self.trigger_service.trigger_pawn_died(ps_newly_dead, self.battlefield, killer=owner)
                    self._execute_trigger_actions(death_actions, owner)
                    kill_actions = self.trigger_service.trigger_pawn_killed(owner, self.battlefield)
                    self._execute_trigger_actions(kill_actions, owner)
                    any_kill_actions = self.trigger_service.trigger_pawn_any_kill(owner, self.battlefield)
                    self._execute_trigger_actions(any_kill_actions, owner)
                    # 付与者死亡清理（必须早于复活钩子：复活=视为倒下）
                    self._remove_caster_death_effects(ps_newly_dead)
                    # 钩子：PS击杀后也执行复活逻辑
                    self._on_deaths_resolved(ps_newly_dead)
                    if self.narrative:
                        self._on_death_narrative_complete(ps_newly_dead)

                # 复活后执行debuff触发检查（确保被击杀的目标复活后能触发自身PS）
                if ps_deferred_aura_data:
                    aura_target_ids, new_ko_ids, applied_debuff_types = ps_deferred_aura_data
                    aura_actions = self.trigger_service.trigger_pawn_received_aura(
                        self.battlefield, aura_target_ids, actor=owner,
                        new_knockout_target_ids=new_ko_ids,
                        applied_debuff_types=applied_debuff_types)
                    self._execute_trigger_actions(aura_actions, owner)

                # PS技能的暴击触发：收集到_deferred_crit_triggers，由_execute_unit_action统一在复活后执行
                ps_pending_crit = skill_result.get("pending_crit_triggers", [])
                if ps_pending_crit:
                    self._deferred_crit_triggers.extend(ps_pending_crit)
                    _log.info("[CRIT_COLLECT] PS %s: collected %d crit triggers (total=%d)",
                              skill_name, len(ps_pending_crit), len(self._deferred_crit_triggers))

                # 累计伤害再检查：PS技能造成伤害后，被攻击单位的累计伤害可能超过阈值
                # 需要立即重新检查并触发on_cumulative_damage PS
                # （如 アンデッドリベンジ on_critical 造成伤害→それはやりすぎ！+ on_cumulative_damage 触发）
                # cumulative_hp_damage在PS成功执行后重置为0，避免无限递归
                # 死亡的被弹单位也传入：味方累計型PS（シャドウグー230491等）は
                # 被弾味方が一撃死しても発動する（直接型はtrigger_service内でスキップ）
                if damaged_targets_reaction:
                    _seen_ids = set()
                    _unique_damaged = []
                    for _u in damaged_targets_reaction:
                        if _u.unit_id not in _seen_ids:
                            _seen_ids.add(_u.unit_id)
                            _unique_damaged.append(_u)
                    if _unique_damaged:
                        _per_hit_resets = self._compute_per_hit_reset_values(
                            [_u for _u in _unique_damaged if _u.is_alive])
                        cumulative_dmg_actions = self.trigger_service.trigger_cumulative_damage(
                            self.battlefield, _unique_damaged,
                            per_hit_reset_values=_per_hit_resets)
                        if cumulative_dmg_actions:
                            _log.info("[CUMULATIVE_DMG_RECHECK] PS[%s] dealt damage, re-checking cumulative damage: %d triggers",
                                      skill_name, len(cumulative_dmg_actions))
                            self._execute_trigger_actions(cumulative_dmg_actions, owner)
            else:
                _log.info("[PS_EXEC] PS[%s] execution failed: %s", skill_name, skill_result.get("error", "unknown"))
                # 执行失败（资源不足等）**不产出任何叙事**：游戏侧 prepare 与 use 数量恒等，
                # 失败时不发 PawnUsesSkillEvent（见 docs/GAME_BUGS.md 与 skill_service 同处注释）。

    def _check_and_execute_ps_skill_count_triggers(self, ps_owner: UnitState) -> None:
        """PS技能执行后，立即检查skill_use_count_modulo触发器。

        用于「お母様、見ててください……！」等PS技能：
        - 当PS技能触发并更新skill_use_count后，立即检查是否有满足条件的计数触发器
        - 如果PP足够，立即执行触发的技能
        - 如果PP不足，设置pending，等待下一次PS技能执行后再检查
        """
        ctx = TriggerContext(
            TriggerTiming.SKILL_USE_COUNT,
            self.battlefield,
            actor=ps_owner,
        )
        ps_count_actions = self.trigger_service.check_triggers(
            TriggerTiming.SKILL_USE_COUNT, ctx)

        if not ps_count_actions:
            return

        # 过滤出属于ps_owner的触发器（确保是owner自己的技能触发）
        ps_owner_actions = [a for a in ps_count_actions if a.instance.owner.unit_id == ps_owner.unit_id]
        if not ps_owner_actions:
            return

        _log.info("[PS_COUNT] Checking PS skill_use_count triggers for %s: %d actions",
                  ps_owner.name, len(ps_owner_actions))

        # 检查每个触发器
        for action in ps_owner_actions:
            owner = action.instance.owner
            skill_data = self.data_loader.get_skill_by_id(action.skill_id)
            skill_name = skill_data.name if skill_data else "?"
            parsed = self.data_loader.get_parsed_skill_data(action.skill_id) if hasattr(self.data_loader, 'get_parsed_skill_data') else None
            gc = parsed.get('global_condition') if parsed else None

            # 检查是否为skill_use_count_modulo条件
            is_modulo_trigger = (gc and isinstance(gc, dict) and gc.get('type') == 'skill_use_count_modulo')
            if not is_modulo_trigger:
                continue

            # 检查是否为PS-modulo触发器（count_skill_types=[2]）
            count_skill_types = gc.get('count_skill_types', [1]) if isinstance(gc, dict) else [1]
            is_ps_modulo_trigger = (count_skill_types == [2])

            # 只处理PS-modulo触发器，AS-modulo触发器由AS技能执行后处理
            if not is_ps_modulo_trigger:
                _log.info("[PS_COUNT] %s is AS-modulo trigger, skipping in PS check",
                          owner.name)
                continue

            if not self.skill_service.check_skill_cost(owner, action.skill_id):
                # PP不足，保留skill_use_count，下次PS技能执行后 >= 阈值会再次检查
                _log.info("[PS_COUNT] %s PP insufficient for %s, preserving skill_use_count for next PS",
                          owner.name, skill_name)
                continue

            # PP足够，立即执行
            _log.info("[PS_COUNT] %s PP sufficient, executing %s immediately",
                      owner.name, skill_name)

            # 执行触发的技能
            self._execute_single_ps_action(action, ps_owner)

            # 执行后清除skill_use_count中贡献的计数
            if owner.skill_use_count:
                exclude_skill_ids = gc.get('exclude_skill_ids', [])
                cleared_ids = []
                for sid in list(owner.skill_use_count.keys()):
                    if sid in exclude_skill_ids:
                        continue
                    sd = self.data_loader.get_skill_by_id(sid) if self.data_loader else None
                    if sd and sd.skill_type in count_skill_types:
                        del owner.skill_use_count[sid]
                        cleared_ids.append(sid)
                _log.info("[PS_COUNT] %s skill_use_count cleared after immediate execution: %s",
                          owner.name, cleared_ids)

    def _execute_single_ps_action(self, action, source_unit: UnitState) -> None:
        """执行单个PS技能动作（用于PS技能触发的计数触发器）"""
        owner = action.instance.owner
        skill_data = self.data_loader.get_skill_by_id(action.skill_id)
        skill_name = skill_data.name if skill_data else "?"
        _log.info("[PS_IMMEDIATE] %s triggers %s PS[%s] (id=%d) immediately",
                  source_unit.name, owner.name, skill_name, action.skill_id)

        if not owner.is_alive:
            return
        if owner.is_stunned or owner.is_frozen or owner.is_charging:
            _log.info("[PS_IMMEDIATE] %s: SKIPPED %s (stunned=%s frozen=%s charging=%s)",
                      owner.name, skill_name, owner.is_stunned, owner.is_frozen, owner.is_charging)
            return

        self.skill_service.deduct_skill_cost(owner, action.skill_id)

        if self.narrative:
            cost = skill_data.resource_cost if skill_data else 1
            self.narrative.ps_trigger(self._get_display_name(owner), skill_name, self._get_display_name(source_unit))
            self.narrative.skill_prepare(owner, skill_name, 2, self._get_display_name(owner))
            self.narrative.resource_deduct(self._get_display_name(owner), 2, cost,
                                           owner.current_ap, self.resource_service.get_max_ap(owner),
                                           owner.current_pp, owner.initial_passive_point,
                                           owner.current_ep, owner.max_extra_point)

        trigger_attacker = action.parameters.get('trigger_attacker') if hasattr(action, 'parameters') else None
        primary_target = action.parameters.get('primary_target') if hasattr(action, 'parameters') else None
        if trigger_attacker:
            self.skill_service._trigger_attacker = trigger_attacker
        if primary_target:
            self.skill_service._primary_target = primary_target

        skill_result = self.skill_service.execute_skill(
            caster=owner,
            skill_id=action.skill_id,
            battlefield=self.battlefield,
            skip_cost=True,
            defer_crit_triggers=True,
        )

        if trigger_attacker:
            self.skill_service._trigger_attacker = None
        if primary_target:
            self.skill_service._primary_target = None

        # Guard cleanup: PS技能执行完毕后立即清理由该施法者触发的Guard buff
        self._cleanup_guard_buffs(owner)

        if skill_result.get("success"):
            # 同時発動制限新机制：PS成功执行后设置标志位（影响该时机内后续PS的触发资格）
            self._mark_simultaneous_limit_triggered(action.skill_id)
            self._log_narrative_effects(owner, skill_result, skill_name, 2, action.skill_id)
            self.skill_service.update_cooldown_after_skill_use(owner, action.skill_id)
        # 执行失败（资源不足等）不产出叙事：游戏侧 prepare 与 use 数量恒等。

    def _execute_global_trigger_actions(self, actions: list) -> None:
        if not actions:
            return
        for action in actions:
            owner = action.instance.owner
            skill_name = "?"
            skill_data = self.data_loader.get_skill_by_id(action.skill_id)
            if skill_data:
                skill_name = skill_data.name
            _log.info("[PS_EXEC] Global trigger: %s PS[%s] (id=%d)",
                      owner.name, skill_name, action.skill_id)

            if not owner.is_alive:
                continue
            if owner.is_stunned or owner.is_frozen or owner.is_charging:
                _log.info("[PS_EXEC] %s: SKIPPED global PS[%s] (stunned=%s frozen=%s charging=%s)",
                          owner.name, skill_name, owner.is_stunned, owner.is_frozen, owner.is_charging)
                continue
            if getattr(owner, 'is_confused', False) or getattr(owner, 'is_genwaku', False):
                _log.info("[PS_EXEC] %s: SKIPPED global PS[%s] (confused=%s genwaku=%s)",
                          owner.name, skill_name, owner.is_confused, owner.is_genwaku)
                continue

            if not self.skill_service.check_skill_cost(owner, action.skill_id):
                _log.info("[PS_EXEC] Global PS[%s] insufficient resources for %s", skill_name, owner.name)
                # on_cumulative_damage触发器：PP不足无法执行时，按per-hit重置值清空累计伤害计数器
                # 单hit技能重置为0；多hit技能中间hit重置为超额部分(cumulative-threshold)，最后hit重置为0
                _parsed_fail = self.data_loader.get_parsed_skill_data(action.skill_id) if self.data_loader else None
                if _parsed_fail and _parsed_fail.get('trigger_type') == 'on_cumulative_damage':
                    _reset_val = action.parameters.get('cumulative_pp_zero_reset', 0) if hasattr(action, 'parameters') else 0
                    owner.cumulative_hp_damage = _reset_val
                    _log.info("[CUMULATIVE_DMG_RESET] %s: cumulative_hp_damage reset to %d (PP insufficient, global PS[%s] cannot execute)",
                              owner.name, _reset_val, skill_name)
                    # 味方累計型：被弾単位のカウンターもリセットして再装填（mergedリスト全員分）
                    _tb_list = action.parameters.get('cumulative_triggered_by') if hasattr(action, 'parameters') else None
                    if _tb_list:
                        _reset_names = [u.name for u in _tb_list if u is not owner]
                        for _tb in _tb_list:
                            if _tb is not owner:
                                _tb.cumulative_hp_damage = _reset_val
                        if _reset_names:
                            _log.info("[CUMULATIVE_DMG_RESET] triggered_by %s: cumulative_hp_damage reset to %d (ally-cumulative global PS[%s] cannot execute)",
                                      ", ".join(_reset_names), _reset_val, skill_name)
                # crit_count_mod条件触发器（如 ラッキー4！）：PP不足无法执行时直接清空暴击计数
                # 实战验证：若保留计数，下次暴击后会立即误触发（跨技能残留）
                if _parsed_fail:
                    _gc_fail = _parsed_fail.get('global_condition', {})
                    if _gc_fail and _gc_fail.get('type') == 'crit_count_mod':
                        owner.crit_counter = 0
                        _log.info("[CRIT_RESET] %s: crit_counter reset to 0 (PP insufficient, global PS[%s] cannot execute)",
                                  owner.name, skill_name)
                continue

            if self.narrative:
                self.narrative.ps_trigger(self._get_display_name(owner), skill_name, "全局")
                self.narrative.skill_prepare(owner, skill_name, 2, self._get_display_name(owner))

            self.skill_service.deduct_skill_cost(owner, action.skill_id)

            if self.narrative:
                cost = skill_data.resource_cost if skill_data else 1
                self.narrative.resource_deduct(self._get_display_name(owner), 2, cost,
                                               owner.current_ap, self.resource_service.get_max_ap(owner),
                                               owner.current_pp, owner.initial_passive_point,
                                               owner.current_ep, owner.max_extra_point)

            units_before = set(u.unit_id for u in self.battlefield.get_all_units() if u.is_alive)

            # Set trigger context on skill_service (primary_target from action params)
            params = getattr(action, 'parameters', {}) or {}
            if params.get('primary_target'):
                self.skill_service._primary_target = params['primary_target']
            if params.get('trigger_attacker'):
                self.skill_service._trigger_attacker = params['trigger_attacker']
            if params.get('targets'):
                self.skill_service._damaged_targets = params['targets']

            skill_result = self.skill_service.execute_skill(
                caster=owner,
                skill_id=action.skill_id,
                battlefield=self.battlefield,
                skip_cost=True,
                defer_crit_triggers=True,
            )

            # Guard cleanup: PS技能执行完毕后立即清理由该施法者触发的Guard buff
            self._cleanup_guard_buffs(owner)

            # Clean up trigger context
            if params.get('primary_target'):
                self.skill_service._primary_target = None
            if params.get('trigger_attacker'):
                self.skill_service._trigger_attacker = None
            if params.get('targets'):
                self.skill_service._damaged_targets = None

            if skill_result.get("success"):
                # 同時発動制限新机制：PS成功执行后设置标志位（影响该时机内后续PS的触发资格）
                self._mark_simultaneous_limit_triggered(action.skill_id)
                damaged_targets_reaction = self._log_narrative_effects(owner, skill_result, skill_name, 2, action.skill_id)
                self.skill_service.update_cooldown_after_skill_use(owner, action.skill_id)

                # crit_count_mod触发器：PS技能执行成功后清空暴击计数器
                parsed = self.data_loader.get_parsed_skill_data(action.skill_id) if self.data_loader else None
                if parsed:
                    gc = parsed.get('global_condition', {})
                    if gc and gc.get('type') == 'crit_count_mod':
                        owner.crit_counter = 0
                        _log.info("[CRIT_RESET] %s: crit_counter reset to 0 after global PS[%s] executed successfully",
                                  owner.name, skill_name)

                    # on_cumulative_damage触发器：PS技能执行成功后清空累计伤害计数器
                    trigger_type = parsed.get('trigger_type')
                    if trigger_type == 'on_cumulative_damage':
                        owner.cumulative_hp_damage = 0
                        _log.info("[CUMULATIVE_DMG_RESET] %s: cumulative_hp_damage reset to 0 after global PS[%s] executed successfully",
                                  owner.name, skill_name)
                        # 味方累計型：被弾単位のカウンターもリセット（mergedリスト全員分、L2218と同様）
                        _tb_list = params.get('cumulative_triggered_by')
                        if _tb_list:
                            _reset_names = [u.name for u in _tb_list if u is not owner]
                            for _tb in _tb_list:
                                if _tb is not owner:
                                    _tb.cumulative_hp_damage = 0
                            if _reset_names:
                                _log.info("[CUMULATIVE_DMG_RESET] triggered_by %s: cumulative_hp_damage reset to 0 (ally-cumulative global PS[%s] executed)",
                                          ", ".join(_reset_names), skill_name)

                    # once_per_battle: 全局PS成功执行后同样标记（S7 230489 ダイブスリープ等），
                    # 与_execute_trigger_actions的once_per_battle标记保持一致
                    if parsed.get('once_per_battle'):
                        owner.once_per_battle_triggered.add(action.skill_id)
                        _log.info("[ONCE_PER_BATTLE] %s: global PS[%s](id=%d) marked as triggered, will not trigger again this battle",
                                  owner.name, skill_name, action.skill_id)

                    # once_per_action: 全局PS同样标记（与_execute_trigger_actions保持一致）
                    if parsed.get('once_per_action'):
                        owner.once_per_action_triggered.add(action.skill_id)
                        _log.info("[ONCE_PER_ACTION] %s: global PS[%s](id=%d) marked as triggered, will not trigger again this action",
                                  owner.name, skill_name, action.skill_id)

                # Update skill_use_count for PS skills (needed for skill_use_count_modulo triggers)
                owner.skill_use_count[action.skill_id] = owner.skill_use_count.get(action.skill_id, 0) + 1

                # 触发被攻撃反応触发器：on_turn_end 等全局PS攻击技能（如「リストリクションエッジ」）
                # 的攻击应触发被攻击方的 PS（如「外殻強化」after_self_attacked）
                # 必须在死亡处理前触发，确保被攻击方的 PS 在被击杀前能反应
                # 注意：与 AS 路径不同，全局PS攻击不触发 after_as_attacked/after_as_attacked_ally
                #       （那两个仅 AS 主目标触发），也不触发 after_ally_as_attack/after_self_as
                #       （那两个是 AS 攻击后的追撃型PS）
                if damaged_targets_reaction:
                    self._trigger_being_attacked_reactions(owner, damaged_targets_reaction, skill_name)

                # 收集debuff触发数据（但延迟到复活后执行，确保被击杀的目标复活后能触发自身PS）
                global_deferred_aura_data = None
                had_aura = any(
                    applied.get("effect_type") in ("aura", "add_status")
                    for applied in skill_result.get("effects_applied", [])
                )
                if had_aura:
                    aura_target_ids, new_ko_ids, applied_debuff_types = \
                        self._collect_debuff_trigger_data(skill_result)
                    if aura_target_ids:
                        global_deferred_aura_data = (aura_target_ids, new_ko_ids, applied_debuff_types)

                global_newly_dead = []
                for u in self.battlefield.get_all_units():
                    if u.unit_id in units_before and not u.is_alive:
                        global_newly_dead.append(u)

                if self.narrative:
                    for u in global_newly_dead:
                        if not u.is_death_notified:
                            self.narrative.death(self._get_display_name(u))
                            u.is_death_notified = True

                if global_newly_dead:
                    death_actions = self.trigger_service.trigger_pawn_died(global_newly_dead, self.battlefield, killer=owner)
                    self._execute_trigger_actions(death_actions, owner)
                    kill_actions = self.trigger_service.trigger_pawn_killed(owner, self.battlefield)
                    self._execute_trigger_actions(kill_actions, owner)
                    any_kill_actions = self.trigger_service.trigger_pawn_any_kill(owner, self.battlefield)
                    self._execute_trigger_actions(any_kill_actions, owner)
                    # 付与者死亡清理（必须早于复活钩子：复活=视为倒下）
                    self._remove_caster_death_effects(global_newly_dead)
                    # 钩子：全局PS击杀后也执行复活逻辑
                    self._on_deaths_resolved(global_newly_dead)
                    if self.narrative:
                        self._on_death_narrative_complete(global_newly_dead)

                # 复活后执行debuff触发检查（确保被击杀的目标复活后能触发自身PS）
                if global_deferred_aura_data:
                    aura_target_ids, new_ko_ids, applied_debuff_types = global_deferred_aura_data
                    aura_actions = self.trigger_service.trigger_pawn_received_aura(
                        self.battlefield, aura_target_ids, actor=owner,
                        new_knockout_target_ids=new_ko_ids,
                        applied_debuff_types=applied_debuff_types)
                    self._execute_trigger_actions(aura_actions, owner)

                # 全局PS技能的暴击触发：收集到_deferred_crit_triggers，由_execute_unit_action统一在复活后执行
                global_pending_crit = skill_result.get("pending_crit_triggers", [])
                if global_pending_crit:
                    self._deferred_crit_triggers.extend(global_pending_crit)
                    _log.info("[CRIT_COLLECT] Global PS %s: collected %d crit triggers (total=%d)",
                              skill_name, len(global_pending_crit), len(self._deferred_crit_triggers))

                # 累计伤害再检查：全局PS技能造成伤害后，被攻击单位的累计伤害可能超过阈值
                # 需要立即重新检查并触发on_cumulative_damage PS
                # cumulative_hp_damage在PS成功执行后重置为0，避免无限递归
                # 死亡的被弹单位也传入（味方累計型PSは一撃死でも発動、L2303と同様）
                if damaged_targets_reaction:
                    _seen_ids = set()
                    _unique_damaged = []
                    for _u in damaged_targets_reaction:
                        if _u.unit_id not in _seen_ids:
                            _seen_ids.add(_u.unit_id)
                            _unique_damaged.append(_u)
                    if _unique_damaged:
                        _per_hit_resets = self._compute_per_hit_reset_values(
                            [_u for _u in _unique_damaged if _u.is_alive])
                        cumulative_dmg_actions = self.trigger_service.trigger_cumulative_damage(
                            self.battlefield, _unique_damaged,
                            per_hit_reset_values=_per_hit_resets)
                        if cumulative_dmg_actions:
                            _log.info("[CUMULATIVE_DMG_RECHECK] Global PS[%s] dealt damage, re-checking cumulative damage: %d triggers",
                                      skill_name, len(cumulative_dmg_actions))
                            self._execute_trigger_actions(cumulative_dmg_actions, owner)
            else:
                _log.info("[PS_EXEC] PS[%s] execution failed: %s", skill_name, skill_result.get("error", "unknown"))
                # 执行失败（资源不足等）不产出叙事：游戏侧 prepare 与 use 数量恒等。

    def _log_narrative_effects(self, caster: UnitState, skill_result: dict,
                                skill_name: str, skill_type: int, skill_id: int = 0) -> List[str]:
        damaged_targets = []

        # 始终从skill_result中提取damaged_targets（触发器逻辑依赖此返回值）
        # 包含damage/hp_ratio_damage/damage_special三种伤害类型，确保被攻击反应触发器能正确响应
        for applied in skill_result.get("effects_applied", []):
            if applied.get("effect_type") in ("damage", "hp_ratio_damage", "damage_special"):
                for t in applied.get("targets", []):
                    target_unit = self._find_unit(t)
                    if target_unit:
                        damaged_targets.append(target_unit)

        if not self.narrative:
            return damaged_targets

        dmg_type = _DMG_TYPE_MAP.get(caster.character_type, "物理")

        primary_target = None
        all_target_names = []
        # 目标名提取器：将每个 effect_type 映射到原始目标名列表（target_id 或 target 字段）
        # 提取器只返回原始字段值，由循环体调用 _get_display_name 转换为显示名
        # consume_hp 依赖 caster 兜底（提取器无法访问），保留为 elif 分支
        _target_name_extractors = {
            "damage": lambda a: [t.get('target_id', t['target']) for t in a.get("targets", [])],
            "hp_ratio_damage": lambda a: [t.get('target_id', t['target']) for t in a.get("targets", [])],
            "damage_special": lambda a: [t.get('target_id', t['target']) for t in a.get("targets", [])],
            "heal": lambda a: [h.get('target_id', h['target']) for h in a.get("heals", [])],
            "split_heal_by_damage": lambda a: [h.get('target_id', h['target']) for h in a.get("heals", [])],
            "aura": lambda a: [x.get('target_id', x['target']) for x in (a.get("auras", []) or a.get("statuses", []))],
            "add_status": lambda a: [x.get('target_id', x['target']) for x in (a.get("auras", []) or a.get("statuses", []))],
            "block_buff_by_type": lambda a: [x.get('target_id', x['target']) for x in (a.get("auras", []) or a.get("statuses", []))],
            "stealth": lambda a: [x.get('target_id', x['target']) for x in (a.get("auras", []) or a.get("statuses", []))],
            "heal_link": lambda a: [x.get('target_id', x['target']) for x in a.get("auras", [])],
            # mark / perfect_evasion / sure_hit：带显式目标的增益类效果。
            # 缺这几个提取器时 primary_target 会退化到前面的 self 类效果
            # （如 120181「献身的な愛」的 atk_down[self]），叙事就把技能目标记成施法者本人，
            # 而游戏侧记的是 ally_single_highest_damage_dealt 那一位。
            "mark": lambda a: [x.get('target_id', x['target']) for x in (a.get("auras", []) or a.get("statuses", []))],
            "perfect_evasion": lambda a: [x.get('target_id', x['target']) for x in (a.get("auras", []) or a.get("statuses", []))],
            "sure_hit": lambda a: [x.get('target_id', x['target']) for x in (a.get("auras", []) or a.get("statuses", []))],
        }
        # 　需要按**效果级**区分，所以循环里同时记录每组目标来自哪个 target_type。
        _target_groups = []   # [(target_type, [dname...]), ...]
        for applied in skill_result.get("effects_applied", []):
            etype = applied.get("effect_type")
            extractor = _target_name_extractors.get(etype)
            _names_here = []
            if extractor:
                for raw_name in extractor(applied):
                    dname = self._get_display_name(raw_name)
                    if primary_target is None:
                        primary_target = dname
                    all_target_names.append(dname)
                    _names_here.append(dname)
            elif etype == "consume_hp":
                dname = self._get_display_name(applied.get('target_id', caster.unit_id))
                if primary_target is None:
                    primary_target = dname
                all_target_names.append(dname)
                _names_here.append(dname)
            if _names_here:
                _target_groups.append((etype, applied.get("target_type"),
                                       bool(applied.get("is_debuff")), _names_here))

        # 规则：只看**第一个有目标的效果组**（空组跳过，如「募る想い」的 grp0 是 add_ep、无目标）：
        #   - 该组只含自己 且 is_debuff=True（自身代价）→ 跳过它，取后续首个他人目标
        #   - 否则若该组只含自己 → 记自己
        #   - 否则 → 记该组首个他人目标（攻击类技能）
        caster_dname = self._get_display_name(caster)
        # cover 类机制会把 effects_applied 里的实际受击目标改写成「掩护者」，
        # 但游戏侧 PawnUsesSkillEvent.TargetPawnId 记的是**原始声明目标**（cover 替换前）。
        # skill_service 在结算时已把它存进 _original_primary_target，优先用它。
        _orig_pt = getattr(self.skill_service, '_original_primary_target', None)
        if _orig_pt is not None:
            primary_target = self._get_display_name(_orig_pt)
        elif _target_groups:
            _filled = [g for g in _target_groups if g[3]]
            if _filled:
                _g_etype, _g_ttype, _g_debuff, _g_names = _filled[0]
                _g_self_only = all(n == caster_dname for n in _g_names)
                _g_is_cost = (_g_self_only and _g_debuff)
                primary_target = caster_dname
                if not _g_self_only:
                    _others = [n for n in _g_names if n and n != caster_dname]
                    primary_target = _others[0] if _others else caster_dname
                elif _g_is_cost:
                    for _etype, _ttype, _deb, _names in _filled[1:]:
                        _others = [n for n in _names if n and n != caster_dname]
                        if _others:
                            primary_target = _others[0]
                            break
        elif primary_target is None:
            primary_target = caster_dname

        if not all_target_names:
            all_target_names = [primary_target]

        # inline PS 叙事分组：narrate_early=True（before_*窗口及其嵌套链，如after_ps_use链）
        # 的PS在**本技能 skill_use 之前**输出（游戏侧正是如此：掩护/反击类 before_* PS
        # 的 PawnUsesSkillEvent 先于被反应的攻击）；否则在伤害行之后输出。
        # 两组均按执行起始seq排序，保证嵌套链仍按实际执行顺序显示。
        _inline_ps = list(skill_result.get("inline_ps_results", []))
        _early_ps = []
        _late_ps = []
        for _r in _inline_ps:
            if _r.get("narrate_early", str(_r.get("trigger_timing", "")).startswith("before_")):
                _early_ps.append(_r)
            else:
                _late_ps.append(_r)
        _early_ps.sort(key=lambda r: r.get("seq", 0))
        _late_ps.sort(key=lambda r: r.get("seq", 0))

        for ps_result in _early_ps:
            ps_owner = ps_result["owner"]
            ps_name = ps_result["skill_name"]
            ps_dname = self._get_display_name(ps_owner)
            if self.narrative:
                self.narrative.ps_trigger(ps_dname, ps_name, caster_dname)
                self.narrative.skill_prepare(ps_owner, ps_name, 2, ps_dname)
                # 目标取触发上下文里的 primary_target（如 cover 类 PS 的「被掩护者」），
                # 游戏把 PawnUsesSkillEvent.TargetPawnId 记成它而非施法者自己；
                # target_is_self 型PS例外，见 _ps_narrative_target。
                _pt = self._ps_narrative_target(ps_result, ps_owner)
                _ps_tgt = self._get_display_name(_pt) if _pt else ps_dname
                self.narrative.skill_use(ps_dname, _ps_tgt, ps_name, 2)
            _ps_dmg_type = _DMG_TYPE_MAP.get(ps_owner.character_type, "物理")
            for applied in ps_result["result"].get("effects_applied", []):
                self._log_narrative_applied_effect(ps_owner, ps_dname, _ps_dmg_type, applied)

        self.narrative.skill_use(caster_dname, primary_target, skill_name, skill_type)
        self.narrative.skill_targets(caster_dname, skill_name, list(dict.fromkeys(all_target_names)))

        for applied in skill_result.get("effects_applied", []):
            self._log_narrative_applied_effect(caster, caster_dname, dmg_type, applied)

        for ps_result in _late_ps:
            ps_owner = ps_result["owner"]
            ps_name = ps_result["skill_name"]
            ps_dname = self._get_display_name(ps_owner)
            if self.narrative:
                self.narrative.ps_trigger(ps_dname, ps_name, caster_dname)
                self.narrative.skill_prepare(ps_owner, ps_name, 2, ps_dname)
                _pt = self._ps_narrative_target(ps_result, ps_owner)
                _ps_tgt = self._get_display_name(_pt) if _pt else ps_dname
                self.narrative.skill_use(ps_dname, _ps_tgt, ps_name, 2)
            _ps_dmg_type = _DMG_TYPE_MAP.get(ps_owner.character_type, "物理")
            for applied in ps_result["result"].get("effects_applied", []):
                self._log_narrative_applied_effect(ps_owner, ps_dname, _ps_dmg_type, applied)

        self.narrative.skill_cast(caster_dname, primary_target, skill_name, skill_type)

        return damaged_targets

    def _ps_narrative_target(self, ps_result: dict, ps_owner: UnitState):
        """inline PS 的叙事目标（对应游戏的 PawnUsesSkillEvent.TargetPawnId）。

        默认取触发上下文里的 primary_target（如 cover 类 PS 的「被掩护者」）。
        但 `target_is_self` 型 PS（如 130185 鉄壁の母娘「自身が攻撃される直前に発動」）
        是「自己被攻击」才发动的，触发上下文的主目标会是本次被攻击的**其他**友方；
        游戏把 TargetPawnId 记为 PS 持有者自身，故此类PS改取自身。
        """
        parsed = (self.data_loader.get_parsed_skill_data(ps_result.get("skill_id"))
                  if self.data_loader else None)
        if parsed and self._ps_global_condition_is_self_targeted(parsed.get('global_condition')):
            return ps_owner
        return ps_result.get("primary_target")

    @staticmethod
    def _ps_global_condition_is_self_targeted(gc) -> bool:
        """global_condition（含 condition_list/and 组合）是否含 target_is_self。"""
        if not isinstance(gc, dict):
            return False
        if gc.get('type') == 'target_is_self':
            return True
        for sub in (gc.get('conditions') or []):
            if isinstance(sub, dict) and sub.get('type') == 'target_is_self':
                return True
        return False

    def _log_narrative_applied_effect(self, caster: UnitState, caster_dname: str,
                                      dmg_type: str, applied: dict) -> None:
        """输出单条 effect 的叙事日志（外层技能效果与inline PS效果共用调度）"""
        etype = applied.get("effect_type")
        if etype == "damage":
            self._log_narrative_damage(caster, caster_dname, dmg_type, applied)
        elif etype == "heal":
            self._log_narrative_heal(caster, caster_dname, applied)
        elif etype == "split_heal_by_damage":
            self._log_narrative_heal(caster, caster_dname, applied)
        elif etype == "heal_link":
            self._log_narrative_heal(caster, caster_dname, applied)
        elif etype == "consume_hp":
            self._log_narrative_damage_variants(caster, caster_dname, dmg_type, applied)
        elif etype in ("aura", "block_buff_by_type", "stealth"):
            self._log_narrative_aura_block(caster, caster_dname, applied)
        elif etype == "hp_ratio_damage":
            self._log_narrative_damage_variants(caster, caster_dname, dmg_type, applied)
        elif etype == "damage_special":
            self._log_narrative_damage_variants(caster, caster_dname, dmg_type, applied)
        elif etype == "lifesteal":
            self._log_narrative_damage_variants(caster, caster_dname, dmg_type, applied)
        elif etype == "add_fury":
            self._log_narrative_damage_variants(caster, caster_dname, dmg_type, applied)
        elif etype == "add_status":
            self._log_narrative_aura_block(caster, caster_dname, applied)
        elif etype == "reset_cooldown":
            self._log_narrative_other(caster, caster_dname, applied)
        elif etype == "remove_debuff":
            self._log_narrative_remove(caster, caster_dname, applied)
        elif etype in ("remove_buff", "remove_buff_by_type"):
            self._log_narrative_remove(caster, caster_dname, applied)
        elif etype == "remove_shield":
            self._log_narrative_remove(caster, caster_dname, applied)
        elif etype == "remove_sub_unit":
            self._log_narrative_remove(caster, caster_dname, applied)
        elif etype == "sub_unit":
            self._log_narrative_other(caster, caster_dname, applied)
        elif etype == "shield_from_damage":
            self._log_narrative_other(caster, caster_dname, applied)
        elif etype in ("add_ap", "add_ep", "remove_ap"):
            self._log_narrative_resource(caster, caster_dname, applied)
        elif etype == "remove_pp":
            self._log_narrative_resource(caster, caster_dname, applied)
        elif etype == "remove_ep":
            self._log_narrative_resource(caster, caster_dname, applied)
        elif etype == "remove_mark":
            self._log_narrative_remove(caster, caster_dname, applied)
        elif etype == "modify_pp":
            self._log_narrative_resource(caster, caster_dname, applied)
        elif etype == "damage_link":
            self._log_narrative_other(caster, caster_dname, applied)
        elif etype == "remove_damage_links":
            self._log_narrative_other(caster, caster_dname, applied)

    def _log_narrative_aura_status(self, applied: dict, source_dname: str) -> None:
        """输出PS技能的aura/add_status效果日志"""
        if not self.narrative:
            return
        if applied.get("effect_type") == "aura":
            for a in applied.get("auras", []):
                target_unit = self._find_unit(a)
                target_dname = self._get_display_name(a.get('target_id', a['target']))
                detail = a.get('detail', '')
                if target_unit and not detail:
                    detail = self._get_buff_debuff_detail(target_unit, a['effect'])
                if applied.get("is_debuff"):
                    self.narrative.debuff_applied(target_dname, a['effect'], source_dname,
                                                a.get('duration', 0), a.get('dur_type', 'turn'), detail)
                else:
                    self.narrative.buff_applied(target_dname, a['effect'], source_dname,
                                               a.get('duration', 0), a.get('dur_type', 'turn'), detail)
        elif applied.get("effect_type") == "add_status":
            for s in applied.get("statuses", []):
                target_unit = self._find_unit(s)
                target_dname = self._get_display_name(s.get('target_id', s['target']))
                detail = s.get('detail', '')
                if target_unit and not detail:
                    detail = self._get_buff_debuff_detail(target_unit, s['effect'])
                if applied.get("is_debuff"):
                    self.narrative.debuff_applied(target_dname, s['effect'], source_dname,
                                                s.get('duration', 0), s.get('dur_type', 'turn'), detail)
                else:
                    self.narrative.buff_applied(target_dname, s['effect'], source_dname,
                                               s.get('duration', 0), s.get('dur_type', 'turn'), detail)
    def _narrative_ordered_targets(self, targets: list) -> list:
        """叙事显示顺序：按目标 (Line, Position) 升序，与游戏 UI 的行顺序一致。

        **只影响叙事输出顺序，不改内部结算**：引擎的命中/结算顺序仍按
        「距施法者距离」（见 target_service._NEAREST_PRIORITY_MAP），
        游戏 UI 只是把这些结果按队伍站位行优先的顺序列出来。
        实测（battle_001_20261021_024413，210129 新しき一歩を enemy_all）：
          内部/结算：唯一無二(L1P1) → 隣歩む想い(L1P3) → 心色(L2P2) → 混沌(L2P1) → 繋がり(L2P3)
          游戏显示：唯一無二(L1P1) → 隣歩む想い(L1P3) → 混沌(L2P1) → 心色(L2P2) → 繋がり(L2P3)
        sorted 为稳定排序，同一目标的多个 hit 相对顺序保持不变。
        """
        from src.combat_v2.services.target_service import _POS_RC

        def _key(t):
            u = self._find_unit(t)
            if u is None:
                return (99, 99)
            rc = _POS_RC.get(getattr(u, 'position', None))
            return rc if rc is not None else (99, 99)

        return sorted(list(targets or []), key=_key)

    def _log_narrative_damage(self, caster: UnitState, caster_dname: str, dmg_type: str, applied: dict) -> None:
        """输出 damage 效果的叙事日志（含sub_unit/enchant/add_damage/genwaku/常规伤害/damage_link/reflect）"""
        # 使用伤害发生时的caster HP（而非叙事输出时的current_hp，避免后续consume_hp等效果导致HP不一致）
        _caster_hp = applied.get("caster_hp", caster.current_hp)
        _caster_max_hp = applied.get("caster_max_hp", caster.max_hp)
        _caster_hp_str = f"HP:{_caster_hp}/{_caster_max_hp}"
        # 输出条件暴击率上升信息
        bonus_crit = applied.get("bonus_crit_applied", 0)
        if bonus_crit > 0:
            self.narrative.bonus_crit(caster_dname, bonus_crit)
        for t in self._narrative_ordered_targets(applied.get("targets", [])):
            # SubUnit追加伤害使用专门的叙事方法
            sub_unit_name = t.get("sub_unit_name")
            if sub_unit_name:
                target_unit = self._find_unit(t)
                max_hp = target_unit.max_hp if target_unit else t['hp_before']
                target_dname = self._get_display_name(t.get('target_id', t['target']))
                shield_abs = t.get('shield_absorbed', 0)
                # 显示盾吸收后的HP部分伤害，与主伤害行约定一致（"N点伤害 + [盾吸収:M]"，
                # N为实际打在血条上的量）。实测：子单位总额6713=盾5138+HP1575，应显示1575，
                # 显示总额会被读成"全额打在血条上、盾未吸收"
                _sub_hp_dmg = t.get('actual_damage', t['damage']) - shield_abs
                self.narrative.sub_unit_damage(
                    sub_unit_name, target_dname,
                    _sub_hp_dmg,
                    t['hp_after'], max_hp, t.get('crit', False),
                    shield_absorbed=shield_abs,
                    calc_detail=t.get('calc_detail'),
                    owner_name=t.get('sub_unit_owner'))
                continue

            # 附魔伤害使用专门的叙事方法
            is_enchant = "附魔" in (t.get("modifiers") or [])
            if is_enchant:
                target_unit = self._find_unit(t)
                max_hp = target_unit.max_hp if target_unit else t.get('hp_before', 0)
                target_dname = self._get_display_name(t.get('target_id', t['target']))
                modifiers = list(t.get("modifiers", []))
                if t.get("crit"):
                    modifiers.append("Critical")
                # 显示盾吸收后的HP部分伤害（与主伤害/子单位行约定一致）
                _ench_shield_abs = t.get('shield_absorbed', 0)
                self.narrative.enchant_damage(
                    attacker_name=caster_dname,
                    attacker_hp=_caster_hp_str,
                    target_name=target_dname,
                    hp_before=t['hp_before'],
                    hp_after=t['hp_after'],
                    damage=t.get('actual_damage', t['damage']) - _ench_shield_abs,
                    damage_type=dmg_type,
                    modifiers=modifiers,
                    calc_detail=t.get('calc_detail'),
                    max_hp=max_hp,
                    shield_absorbed=_ench_shield_abs,
                )
                continue

            # 追加伤害(ADD_DAMAGE)使用专门的叙事方法
            is_add_damage = "追加" in (t.get("modifiers") or [])
            if is_add_damage:
                target_unit = self._find_unit(t)
                max_hp = target_unit.max_hp if target_unit else t.get('hp_before', 0)
                target_dname = self._get_display_name(t.get('target_id', t['target']))
                # 追加伤害的伤害类型取决于buff赋予来源（非持有者），取 calc_detail.damage_element
                _add_elem = (t.get('calc_detail') or {}).get('damage_element')
                add_dmg_type = _DMG_TYPE_MAP.get(_add_elem, dmg_type)
                # 显示盾吸收后的HP部分伤害（与主伤害/子单位行约定一致）
                _add_shield_abs = t.get('shield_absorbed', 0)
                self.narrative.add_damage(
                    attacker_name=caster_dname,
                    attacker_hp=_caster_hp_str,
                    target_name=target_dname,
                    hp_before=t['hp_before'],
                    hp_after=t['hp_after'],
                    damage=t.get('actual_damage', t['damage']) - _add_shield_abs,
                    damage_type=add_dmg_type,
                    crit=t.get('crit', False),
                    calc_detail=t.get('calc_detail'),
                    max_hp=max_hp,
                    shield_absorbed=_add_shield_abs,
                )
                continue

            # 幻惑(伤害转回复)叙事ログ
            if t.get('genwaku_heal') is not None:
                target_unit = self._find_unit(t)
                max_hp = target_unit.max_hp if target_unit else t.get('hp_before', 0)
                target_dname = self._get_display_name(t.get('target_id', t['target']))
                hit_details = t.get("hits", [])
                hit_crits = t.get("hit_crits", [])
                hit_count = len(hit_details)
                total_heal = t['genwaku_heal']
                if hit_count > 1 and len(hit_crits) == hit_count and total_heal > 0:
                    running_hp = t['hp_before']
                    total_original = sum(hit_details) or 1
                    # per-hit回复値があれば使用（キャップされていない場合）
                    hit_heals = t.get("genwaku_hit_heals", [])
                    use_per_hit = (hit_heals and sum(hit_heals) == total_heal
                                   and len(hit_heals) == hit_count)
                    remaining_heal = total_heal
                    for i, hit_dmg in enumerate(hit_details):
                        hp_before_hit = running_hp
                        if use_per_hit:
                            hit_heal = hit_heals[i]
                        elif i == hit_count - 1:
                            hit_heal = remaining_heal
                        else:
                            hit_heal = int(total_heal * hit_dmg / total_original)
                            remaining_heal -= hit_heal
                        running_hp = running_hp + hit_heal
                        modifiers = []
                        if hit_crits[i]:
                            modifiers.append("Critical")
                        if target_unit:
                            target_elem = target_unit.element if hasattr(target_unit, 'element') else 0
                            if self._is_element_advantage(caster.element, target_elem):
                                modifiers.append("Effective")
                        self.narrative.genwaku_heal(
                            attacker_name=caster_dname,
                            attacker_hp=_caster_hp_str,
                            target_name=target_dname,
                            hp_before=hp_before_hit,
                            hp_after=running_hp,
                            heal_amount=hit_heal,
                            damage_type=dmg_type,
                            modifiers=modifiers,
                            max_hp=max_hp,
                            calc_detail=t.get('calc_detail') if i == 0 else None,
                        )
                else:
                    modifiers = list(t.get("modifiers", []))
                    if t.get("crit"):
                        modifiers.append("Critical")
                    if target_unit:
                        target_elem = target_unit.element if hasattr(target_unit, 'element') else 0
                        if self._is_element_advantage(caster.element, target_elem):
                            modifiers.append("Effective")
                    self.narrative.genwaku_heal(
                        attacker_name=caster_dname,
                        attacker_hp=_caster_hp_str,
                        target_name=target_dname,
                        hp_before=t['hp_before'],
                        hp_after=t['hp_after'],
                        heal_amount=total_heal,
                        damage_type=dmg_type,
                        modifiers=modifiers,
                        max_hp=max_hp,
                        calc_detail=t.get('calc_detail'),
                    )
                continue

            target_unit = self._find_unit(t)
            max_hp = target_unit.max_hp if target_unit else t['hp_before']
            hit_details = t.get("hits", [t.get('actual_damage', t['damage'])])
            hit_crits = t.get("hit_crits", [t.get("crit")])
            hit_evades = t.get("hit_evades", [])
            hit_shield_list = t.get("hit_shield_absorbed", [])
            # 每hit真实HP损失（含最低1点/HP上限封顶）。仅用于推进 hp_after 轨迹，
            # 不可用作「显示伤害」——见下方 display_damage 注释。
            hit_hp_losses = t.get("hit_hp_losses") or []
            hit_count = len(hit_details)
            if hit_count > 1 and len(hit_crits) == hit_count:
                running_hp = t['hp_before']
                for i, hit_dmg in enumerate(hit_details):
                    hp_before_hit = running_hp
                    hit_shield = hit_shield_list[i] if i < len(hit_shield_list) else 0
                    is_evaded = hit_evades[i] if i < len(hit_evades) else False
                    if is_evaded:
                        modifiers = ["Miss"]
                        display_damage = 0
                        hp_loss_this_hit = 0
                    else:
                        # 显示伤害 = 该hit的真实伤害（扣盾后），**不因目标HP见底而截断**。
                        # 口径与单hit分支（actual_damage）、以及附魔/追加/子单位叙事一致：
                        # 附魔伤害在 HP:0 时仍显示全额（实测 91339），主伤害也应如此。
                        # 若改用被HP截断的损失值，致死后各hit会被压成「剩余HP」和「0」，
                        # 丢失真实伤害记录（如 169736→102375、89632→0）。
                        display_damage = max(0, hit_dmg - hit_shield)
                        # HP轨迹推进用引擎记录的真实HP损失（含最低1点/HP上限封顶），
                        # 使 hp_after 与引擎实际HP一致；缺失时回退显示伤害。
                        hp_loss_this_hit = (hit_hp_losses[i] if i < len(hit_hp_losses)
                                            else display_damage)
                        running_hp = max(0, running_hp - hp_loss_this_hit)
                        modifiers = []
                        if hit_crits[i]:
                            modifiers.append("Critical")
                        if target_unit:
                            target_elem = target_unit.element if hasattr(target_unit, 'element') else 0
                            if self._is_element_advantage(caster.element, target_elem):
                                modifiers.append("Effective")
                    self.narrative.damage(
                        attacker_name=caster_dname,
                        attacker_hp=_caster_hp_str,
                        target_name=self._get_display_name(t.get('target_id', t['target'])),
                        hp_before=hp_before_hit,
                        hp_after=running_hp,
                        damage=display_damage,
                        damage_type=dmg_type,
                        modifiers=modifiers,
                        shield_absorbed=hit_shield,
                        max_hp=max_hp,
                        calc_detail=t.get('calc_detail') if i == 0 else None,
                    )
            else:
                is_evaded = hit_evades[0] if hit_evades else False
                if is_evaded:
                    modifiers = ["Miss"]
                else:
                    modifiers = list(t.get("modifiers", []))
                    if t.get("crit"):
                        modifiers.append("Critical")
                    if target_unit:
                        target_elem = target_unit.element if hasattr(target_unit, 'element') else 0
                        if self._is_element_advantage(caster.element, target_elem):
                            modifiers.append("Effective")
                hit_shield = hit_shield_list[0] if hit_shield_list else t.get('shield_absorbed', 0)
                self.narrative.damage(
                    attacker_name=caster_dname,
                    attacker_hp=_caster_hp_str,
                    target_name=self._get_display_name(t.get('target_id', t['target'])),
                    hp_before=t['hp_before'],
                    hp_after=t['hp_after'],
                    damage=t.get('actual_damage', t['damage']),
                    damage_type=dmg_type,
                    modifiers=modifiers,
                    shield_absorbed=hit_shield,
                    max_hp=max_hp,
                    calc_detail=t.get('calc_detail'),
                )
            # SubUnit吸收伤害叙事
            for sa in t.get("sub_unit_absorbs", []):
                target_dname = self._get_display_name(t.get('target_id', t['target']))
                self.narrative.sub_unit_absorb(
                    target_dname, sa['sub_unit_name'], sa['absorbed'],
                    sa['sub_unit_hp_after'], sa['sub_unit_max_hp'])
            # 护盾消失叙事（按次数/按攻击次数消耗的盾）
            shield_expired = t.get("shield_expired")
            if shield_expired:
                target_dname = self._get_display_name(t.get('target_id', t['target']))
                self.narrative.effect_expired(target_dname, shield_expired, is_debuff=False)
        # ダメージリンク転送叙事日志出力
        for dl_transfer in applied.get("damage_link_transfers", []):
            source_dname = self._get_display_name(dl_transfer["source_target_id"])
            linker_dname = self._get_display_name(dl_transfer["linker_id"])
            self.narrative.damage_link_transfer(
                source_target_name=source_dname,
                linker_name=linker_dname,
                transfer_dmg=dl_transfer["transfer_dmg"],
                hp_before=dl_transfer["hp_before"],
                hp_after=dl_transfer["hp_after"],
                max_hp=dl_transfer["max_hp"],
                damage_type=dl_transfer["damage_type"],
                link_value=dl_transfer["link_value"],
                source_total_damage=dl_transfer["source_total_damage"],
                shield_absorbed=dl_transfer["shield_absorbed"],
                source_hp_restored=dl_transfer.get("source_hp_restored", 0),
                source_hp_before=dl_transfer.get("source_hp_before", 0),
                source_hp_after=dl_transfer.get("source_hp_after", 0),
                source_max_hp=dl_transfer.get("source_max_hp", 0),
                direction=dl_transfer.get("direction", "outgoing"),
                is_sharing=dl_transfer.get("is_sharing", False),
            )
        # 反射ダメージ叙事ログ出力
        for r_transfer in applied.get("reflect_transfers", []):
            coverer_dname = self._get_display_name(r_transfer["coverer_id"])
            attacker_dname = self._get_display_name(r_transfer["attacker_id"])
            self.narrative.reflect_damage_transfer(
                coverer_name=coverer_dname,
                attacker_name=attacker_dname,
                reflect_dmg=r_transfer["reflect_dmg"],
                hp_before=r_transfer["hp_before"],
                hp_after=r_transfer["hp_after"],
                max_hp=r_transfer["max_hp"],
                reflect_rate=r_transfer["reflect_rate"],
                source_total_damage=r_transfer["source_total_damage"],
            )

    def _log_narrative_heal(self, caster: UnitState, caster_dname: str, applied: dict) -> None:
        """输出 heal/split_heal_by_damage/heal_link 效果的叙事日志"""
        _caster_hp_str = f"HP:{applied.get('caster_hp', caster.current_hp)}/{applied.get('caster_max_hp', caster.max_hp)}"
        etype = applied.get("effect_type")
        if etype == "heal" or etype == "split_heal_by_damage":
            for h in applied.get("heals", []):
                target_unit = self._find_unit(h)
                target_max = target_unit.max_hp if target_unit else 0
                if etype == "heal":
                    hp_before_heal = h['hp_after'] - h['amount']
                else:
                    hp_before_heal = h.get('hp_before', h.get('hp_after', 0) - h.get('amount', 0))
                self.narrative.heal(
                    source_name=caster_dname,
                    source_hp=_caster_hp_str,
                    target_name=self._get_display_name(h.get('target_id', h['target'])),
                    hp_before=hp_before_heal,
                    amount=h.get('amount', 0),
                    target_max_hp=target_max,
                    is_crit=h.get('is_crit', False),
                    formula=h.get('heal_formula', ''),
                    hp_after=h.get('hp_after'),
                )
            # 回復リンク転送叙事ログ
            for lt in applied.get("heal_link_transfers", []):
                self.narrative.heal_link_transfer(
                    source_name=self._get_display_name(lt["source_id"]),
                    linker_name=self._get_display_name(lt["linker_id"]),
                    transfer_heal=lt["transfer_heal"],
                    hp_before=lt["hp_before"],
                    hp_after=lt["hp_after"],
                    max_hp=lt["max_hp"],
                    link_value=lt["link_value"],
                    source_theoretical_heal=lt["source_theoretical_heal"],
                )
        elif etype == "heal_link":
            # 回復リンク付与叙事ログ
            for a in applied.get("auras", []):
                self.narrative.heal_link_applied(
                    target_name=self._get_display_name(a.get('target_id', a['target'])),
                    source_name=self._get_display_name(a.get('source_id', a['source'])),
                    transfer_pct=a.get('transfer_pct', 100.0),
                    duration=a.get('duration', 1),
                    dur_type=a.get('dur_type', 'action'),
                )

    def _log_narrative_aura_block(self, caster: UnitState, caster_dname: str, applied: dict) -> None:
        """输出 aura/block_buff_by_type/stealth/add_status 效果的叙事日志"""
        etype = applied.get("effect_type")
        if etype in ("aura", "block_buff_by_type", "stealth"):
            for a in applied.get("auras", []):
                target_unit = self._find_unit(a)
                detail = a.get('detail', '')
                if target_unit and not detail:
                    detail = self._get_buff_debuff_detail(target_unit, a['effect'])
                target_dname = self._get_display_name(a.get('target_id', a['target']))
                source_dname = self._get_display_name(a.get('source_id', a['source']))
                if applied.get("is_debuff"):
                    self.narrative.debuff_applied(target_dname, a['effect'], source_dname, a.get('duration', 0), a.get('dur_type', 'turn'), detail)
                else:
                    self.narrative.buff_applied(target_dname, a['effect'], source_dname, a.get('duration', 0), a.get('dur_type', 'turn'), detail)
                # 眩晕打断蓄力叙事
                if a.get("charge_cancelled"):
                    self.narrative.charge_cancelled(target_dname, a["charge_skill_name"], "眩晕")
            # 输出被免疫/闪避的debuff叙事
            for b in applied.get("blocked", []):
                target_dname = self._get_display_name(b.get('target_id', b['target']))
                source_dname = self._get_display_name(b.get('source_id', b['source']))
                self.narrative.debuff_blocked(target_dname, b['effect'], source_dname, b.get('reason', 'debuff_immune'))
        elif etype == "add_status":
            for s in applied.get("statuses", []):
                target_unit = self._find_unit(s)
                detail = ""
                if target_unit:
                    detail = self._get_buff_debuff_detail(target_unit, s['effect'])
                target_dname = self._get_display_name(s.get('target_id', s['target']))
                source_dname = self._get_display_name(s.get('source_id', s['source']))
                if applied.get("is_debuff"):
                    self.narrative.debuff_applied(target_dname, s['effect'], source_dname, s.get('duration', 0), s.get('dur_type', 'turn'), detail)
                else:
                    self.narrative.buff_applied(target_dname, s['effect'], source_dname, s.get('duration', 0), s.get('dur_type', 'turn'), detail)
                # 眩晕打断蓄力叙事
                if s.get("charge_cancelled"):
                    self.narrative.charge_cancelled(target_dname, s["charge_skill_name"], "眩晕")
            # 输出被免疫/闪避的状態異常叙事（debuff_immune / BlockSpecificAura 等）
            # 異常状態は debuff 的子集，被免疫时应与aura同样输出「免疫减益」叙事
            for b in applied.get("blocked", []):
                target_dname = self._get_display_name(b.get('target_id', b['target']))
                source_dname = self._get_display_name(b.get('source_id', b['source']))
                self.narrative.debuff_blocked(target_dname, b['effect'], source_dname,
                                              b.get('reason', 'debuff_immune'))

    def _log_narrative_damage_variants(self, caster: UnitState, caster_dname: str, dmg_type: str, applied: dict) -> None:
        """输出 hp_ratio_damage/damage_special/lifesteal/add_fury/consume_hp 效果的叙事日志"""
        # 使用效果发生时的caster HP（避免后续效果导致HP不一致）
        _caster_hp_str = f"HP:{applied.get('caster_hp', caster.current_hp)}/{applied.get('caster_max_hp', caster.max_hp)}"
        etype = applied.get("effect_type")
        if etype == "hp_ratio_damage":
            for t in applied.get("targets", []):
                target_unit = self._find_unit(t)
                max_hp = target_unit.max_hp if target_unit else t.get('hp_before', 0)
                target_dname = self._get_display_name(t.get('target_id', t['target']))
                self.narrative.hp_ratio_damage(
                    attacker_name=caster_dname,
                    attacker_hp=_caster_hp_str,
                    target_name=target_dname,
                    hp_before=t['hp_before'],
                    hp_after=t['hp_after'],
                    damage=t.get('actual_damage', t['damage']),
                    damage_type=dmg_type,
                    calc_detail=t.get('calc_detail'),
                    max_hp=max_hp,
                    shield_absorbed=t.get('shield_absorbed', 0),
                )
        elif etype == "damage_special":
            for t in applied.get("targets", []):
                if isinstance(t, dict):
                    target_dname = self._get_display_name(t.get('target_id', t['target']))
                    target_unit = self._find_unit(t)
                    max_hp = target_unit.max_hp if target_unit else t.get('hp_before', 0)
                    if t.get('evaded'):
                        self.narrative.evade(target_dname, caster_dname)
                    else:
                        self.narrative.damage(
                            attacker_name=caster_dname,
                            attacker_hp=_caster_hp_str,
                            target_name=target_dname,
                            hp_before=t['hp_before'],
                            hp_after=t['hp_after'],
                            damage=t.get('actual_damage', t['damage']),
                            damage_type=dmg_type,
                            modifiers=["特殊"],
                            shield_absorbed=t.get('shield_absorbed', 0),
                            max_hp=max_hp,
                        )
        elif etype == "lifesteal":
            heal_amount = applied.get("heal_amount", 0)
            if heal_amount > 0:
                self.narrative.lifesteal(
                    source_name=caster_dname,
                    heal_amount=heal_amount,
                    damage_based_on=applied.get("damage_based_on", 0),
                    hp_before=applied.get("hp_before", caster.current_hp - heal_amount),
                    hp_after=applied.get("hp_after", caster.current_hp),
                    max_hp=caster.max_hp,
                    cure_pct=applied.get("cure_pct", 0),
                )
        elif etype == "add_fury":
            fc = applied.get("fury_count", 0)
            self.narrative.fury_add(self._get_display_name(caster), fc)
        elif etype == "consume_hp":
            # HP消耗（自傷）叙事ログ
            # -N HP には「実際にHPから減った分」(consumed) を出す。
            # 盾で吸収された分は (护盾吸收:N) として別途表示。
            # 「消費分」(consume_amount) = 盾吸収 + HP損失 で、heal_base=consume_hp の基数。
            self.narrative.consume_hp(
                source_name=caster_dname,
                amount=applied.get('consumed', 0),
                hp_before=applied.get('hp_before', 0),
                hp_after=applied.get('hp_after', 0),
                max_hp=applied.get('max_hp', 0),
                pct=applied.get('pct', 0),
                hp_base=applied.get('hp_base', 'current_hp'),
                shield_absorbed=applied.get('shield_absorbed', 0),
            )
            # 子单位（子機）が自傷を吸収した場合も叙事に出す
            for sa in (applied.get('sub_unit_absorbs') or []):
                self.narrative.sub_unit_absorb(
                    caster_dname, sa['sub_unit_name'], sa['absorbed'],
                    sa['sub_unit_hp_after'], sa['sub_unit_max_hp'])

    def _log_narrative_resource(self, caster: UnitState, caster_dname: str, applied: dict) -> None:
        """输出 add_ap/add_ep/remove_ap/remove_pp/remove_ep/modify_pp 效果的叙事日志"""
        etype = applied.get("effect_type")
        if etype in ("add_ap", "add_ep", "remove_ap"):
            if not applied.get("skipped"):
                rtype = applied["effect_type"]
                if rtype == "add_ap":
                    ap_targets = applied.get("targets", [])
                    if ap_targets:
                        for at in ap_targets:
                            target_dname = self._get_display_name(at.get('target_id', at.get('target')))
                            self.narrative.resource_restore(target_dname, at['ap_after'], at['ap_max'])
                    else:
                        self.narrative.resource_restore(caster_dname, caster.current_ap,
                                                        self.resource_service.get_max_ap(caster))
                elif rtype == "add_ep":
                    # add_ep 可能有多个目标，逐个显示
                    ep_targets = applied.get("targets", [])
                    if ep_targets:
                        for et in ep_targets:
                            target_dname = self._get_display_name(et.get('target_id', et.get('target')))
                            self.narrative.resource_restore_ep(
                                target_dname, et['amount'], et['ep_after'], et['ep_max'])
                    else:
                        self.narrative.resource_restore_ep(caster_dname, 0, caster.current_ep, caster.max_extra_point)
                elif rtype == "remove_ap":
                    ap_targets = applied.get("targets", [])
                    for at in ap_targets:
                        target_dname = self._get_display_name(at.get('target_id', at.get('target')))
                        cover_for = at.get('cover_replaced_for')
                        if cover_for:
                            self.narrative.ap_removed(target_dname, at['amount'], at['ap_after'], at['ap_max'], caster_dname, cover_for)
                        else:
                            self.narrative.ap_removed(target_dname, at['amount'], at['ap_after'], at['ap_max'], caster_dname)
        elif etype == "remove_pp":
            pp_targets = applied.get("targets", [])
            for pt in pp_targets:
                target_dname = self._get_display_name(pt.get('target_id', pt.get('target')))
                cover_for = pt.get('cover_replaced_for')
                if cover_for:
                    self.narrative.pp_removed(target_dname, pt['amount'], pt['pp_after'], pt['pp_max'], caster_dname, cover_for)
                else:
                    self.narrative.pp_removed(target_dname, pt['amount'], pt['pp_after'], pt['pp_max'], caster_dname)
        elif etype == "remove_ep":
            ep_targets = applied.get("targets", [])
            for et in ep_targets:
                target_dname = self._get_display_name(et.get('target_id', et.get('target')))
                cover_for = et.get('cover_replaced_for')
                if cover_for:
                    self.narrative.ep_removed(target_dname, et['amount'], et['ep_after'], et['ep_max'], caster_dname, cover_for)
                else:
                    self.narrative.ep_removed(target_dname, et['amount'], et['ep_after'], et['ep_max'], caster_dname)
        elif etype == "modify_pp":
            delta = applied.get("delta", 0)
            if delta != 0:
                target_dname = self._get_display_name(caster)
                if delta > 0:
                    self.narrative.pp_restored(
                        target_dname, delta,
                        applied.get("new_pp", caster.current_pp),
                        caster.initial_passive_point)
                else:
                    self.narrative.pp_removed(
                        target_dname, -delta,
                        applied.get("new_pp", caster.current_pp),
                        caster.initial_passive_point, caster_dname)

    def _log_narrative_remove(self, caster: UnitState, caster_dname: str, applied: dict) -> None:
        """输出 remove_debuff/remove_buff/remove_shield/remove_sub_unit/remove_mark 效果的叙事日志"""
        etype = applied.get("effect_type")
        if etype == "remove_debuff":
            for rd in applied.get("removed_details", []):
                target_dname = self._get_display_name(rd.get('target_id', rd.get('target')))
                self.narrative.debuff_removed(target_dname, rd['removed_count'], rd['removed_names'], caster_dname)
        elif etype in ("remove_buff", "remove_buff_by_type"):
            for rd in applied.get("removed_details", []):
                target_dname = self._get_display_name(rd.get('target_id', rd.get('target')))
                self.narrative.buff_removed(target_dname, rd['removed_count'], rd['removed_names'], caster_dname)
        elif etype == "remove_shield":
            for rd in applied.get("targets", []):
                target_dname = self._get_display_name(rd.get('target_id', rd.get('target')))
                self.narrative.shield_removed(target_dname, rd.get('removed_count', 0), rd.get('removed_names', []), caster_dname)
        elif etype == "remove_sub_unit":
            for rd in applied.get("targets", []):
                target_dname = self._get_display_name(rd.get('target_id', rd.get('target')))
                self.narrative.sub_unit_removed(target_dname, rd.get('removed_count', 0), rd.get('removed_names', []), caster_dname)
        elif etype == "remove_mark":
            for rm in applied.get("targets", []):
                target_dname = self._get_display_name(rm.get('target_id', rm.get('target')))
                self.narrative.mark_removed(target_dname, rm['mark_name'], rm['removed_count'], caster_dname)

    def _log_narrative_other(self, caster: UnitState, caster_dname: str, applied: dict) -> None:
        """输出 sub_unit/shield_from_damage/reset_cooldown/damage_link/remove_damage_links 效果的叙事日志"""
        etype = applied.get("effect_type")
        if etype == "sub_unit":
            for su in applied.get("targets", []):
                target_dname = self._get_display_name(su.get('target_id', su.get('target')))
                self.narrative.sub_unit_applied(
                    target_dname, su.get('sub_unit_name', 'SubUnit'),
                    su.get('sub_unit_hp', 0), su.get('sub_unit_max_hp', 0),
                    su.get('atk_dmg_pct', 0), su.get('duration', 1),
                    su.get('dur_type', 'action'), caster_dname)
        elif etype == "shield_from_damage":
            shield_value = applied.get("shield_value", 0)
            if shield_value > 0:
                self.narrative.shield_added(caster_dname, shield_value, caster.shield)
        elif etype == "reset_cooldown":
            if applied.get("was_on_cd"):
                sk_name = applied.get("skill_name", f"技能ID:{applied.get('skill_id', '?')}")
                self.narrative.reset_cooldown(caster_dname, sk_name)
        elif etype == "damage_link":
            # ダメージリンク付与叙事日志出力
            link_mode = applied.get("link_mode", "to_caster")
            duration = applied.get("duration", -1)
            duration_type = applied.get("duration_type", "")
            unremovable = applied.get("unremovable", False)
            for a in applied.get("applied", []):
                target_dname = self._get_display_name(a.get('target_id'))
                partner_dname = self._get_display_name(a.get('partner_id'))
                self.narrative.damage_link_applied(
                    source_name=caster_dname,
                    target_name=target_dname,
                    partner_name=partner_dname,
                    link_value=a.get('value', 0),
                    duration=duration,
                    duration_type=duration_type,
                    link_mode=link_mode,
                    unremovable=unremovable,
                )
        elif etype == "remove_damage_links":
            # ダメージリンク解除叙事日志出力
            removed_count = applied.get("removed_count", 0)
            if removed_count > 0:
                for a in applied.get("removed", []):
                    target_dname = self._get_display_name(a.get('target_id'))
                    self.narrative._add(f"  [伤害链接解除] {target_dname}: 解除伤害链接 (方向:{a.get('direction', '?')})")


    _POSITION_BITMASK_MAP = {
        Position.ALLY_LEFT_FRONT: 1,
        Position.ALLY_CENTER_FRONT: 2,
        Position.ALLY_RIGHT_FRONT: 4,
        Position.ALLY_LEFT_BACK: 8,
        Position.ALLY_CENTER_BACK: 16,
        Position.ALLY_RIGHT_BACK: 32,
        Position.ENEMY_LEFT_FRONT: 1,
        Position.ENEMY_CENTER_FRONT: 2,
        Position.ENEMY_RIGHT_FRONT: 4,
        Position.ENEMY_LEFT_BACK: 8,
        Position.ENEMY_CENTER_BACK: 16,
        Position.ENEMY_RIGHT_BACK: 32,
    }

    def _apply_memory_card_effects(self) -> None:
        if not self.battlefield.memory_cards:
            return

        _log.info("[MEMORY] ============ 回忆卡效果处理 ============")

        for card in self.battlefield.memory_cards:
            card_name = getattr(card, 'name', f"回忆卡#{getattr(card, 'card_id', '?')}")
            card_id = getattr(card, 'card_id', 0)
            _log.info("[MEMORY] 处理回忆卡: %s (ID=%d)", card_name, card_id)

            # 注册记忆卡的 skill_id -> card_id 映射（供 RDPS 归因使用）
            if self._rdps_tracker is not None and card_id:
                self._rdps_tracker.ensure_memory_card(card_id, card_name)
                for highlight in card.highlights:
                    sid = highlight.skill_master_id
                    if sid:
                        self._rdps_tracker.register_card_skill(card_id, sid)

            for highlight in card.highlights:
                skill_id = highlight.skill_master_id
                if not skill_id:
                    continue

                skill_name = self.data_loader.get_skill_name(skill_id)

                # 优先尝试结构化效果路径（新路径，从 memory_effects.json 读取）
                applied = self._apply_memory_card_structured_effect(
                    card_name, highlight, skill_id, skill_name,
                    expected_trigger="battle_start"
                )
                if applied:
                    continue

                # 检查是否有其他trigger类型的结构化数据，有则跳过旧路径。
                #
                # 判据必须写成「非 battle_start 一律跳过」，而不是枚举一份白名单：
                # 白名单漏一个类型，该技能就会在**错误时机**走旧路径（正则解析 +
                # execute_skill），额外施加一次效果。实例：30044 的 400287
                # （trigger=hp_below）曾因 hp_below 不在白名单，每次战斗开始都被
                # 旧路径当成 battle_start 技能执行一次，幻惑被提前挂上；同时
                # execute_skill 找不到 400xxx 的 skill_effects_hybrid 数据而刷 WARN。
                effect_data = self.data_loader.get_memory_effect(skill_id)
                if effect_data:
                    other_trigger = effect_data.get("trigger", {}).get("type", "battle_start")
                    if other_trigger != "battle_start":
                        continue  # 由对应 trigger 的专用入口处理，此处不走旧路径

                # 回退到旧路径（正则解析 + execute_skill）
                matched_units = self._resolve_memory_card_targets(highlight)
                if not matched_units:
                    _log.info("[MEMORY]   highlight skill=%d -> 无匹配单位", skill_id)
                    continue

                _log.info("[MEMORY]   skill=%d [%s] -> 旧路径 %d 个单位匹配",
                          skill_id, skill_name, len(matched_units))

                for target_unit in matched_units:
                    if not target_unit.is_alive:
                        continue

                    _log.info("[MEMORY]     -> %s (position=%s)", target_unit.name,
                              target_unit.position)

                    self.skill_service._is_memory_card_execution = True
                    skill_result = self.skill_service.execute_skill(
                        caster=target_unit,
                        skill_id=skill_id,
                        battlefield=self.battlefield,
                        skip_cost=True,
                    )
                    self.skill_service._is_memory_card_execution = False

                    if not skill_result.get("success"):
                        _log.info("[MEMORY]     skill=%d execute_skill failed: %s, trying direct effect",
                                  skill_id, skill_result.get("error", "unknown"))
                        self._apply_memory_card_direct_effect(card_name, target_unit, skill_id, skill_name)

                    if self.narrative and skill_result.get("success"):
                        self._log_memory_skill_effects(card_name, skill_name, target_unit, skill_result)

        _log.info("[MEMORY] ============ 回忆卡效果处理完成 ============")

    def _apply_memory_card_effects_by_trigger(self, trigger_type: str, actor=None, target=None) -> None:
        """根据trigger类型应用回忆卡结构化效果（用于turn_start/turn_end/periodic_start/periodic_end/on_any_kill）

        Args:
            trigger_type: 要处理的trigger类型（turn_start/turn_end/periodic_start/periodic_end/on_any_kill）
            actor: 触发者（如击杀者），用于 on_any_kill 等场景
            target: 触发对象（如被击杀单位），用于 on_any_kill 等场景
        """
        if not self.battlefield.memory_cards:
            return

        _log.info("[MEMORY] ============ 回忆卡效果处理 (trigger=%s, turn=%d) ============",
                  trigger_type, self.battlefield.turn_number)

        for card in self.battlefield.memory_cards:
            card_name = getattr(card, 'name', f"回忆卡#{getattr(card, 'card_id', '?')}")

            for highlight in card.highlights:
                skill_id = highlight.skill_master_id
                if not skill_id:
                    continue

                skill_name = self.data_loader.get_skill_name(skill_id)

                # 只处理匹配trigger类型的结构化效果
                self._apply_memory_card_structured_effect(
                    card_name, highlight, skill_id, skill_name,
                    expected_trigger=trigger_type, actor=actor, target=target
                )

        _log.info("[MEMORY] ============ 回忆卡效果处理完成 (trigger=%s) ============", trigger_type)

    def _apply_memory_card_hp_below_trigger(self) -> None:
        """回忆卡 trigger=hp_below（400287「味方のHPが50%以下になった際に発動」）。

        判定：任一同阵营存活单位的 HP 比例 <= trigger.hp_threshold_pct。
        复用 once_per_battle / max_uses 语义，与受击技能一致。
        """
        if not self.battlefield.memory_cards:
            return
        for card in self.battlefield.memory_cards:
            card_name = getattr(card, 'name', f"回忆卡#{getattr(card, 'card_id', '?')}")
            for highlight in card.highlights:
                skill_id = highlight.skill_master_id
                if not skill_id:
                    continue
                effect_data = self.data_loader.get_memory_effect(skill_id)
                if not effect_data:
                    continue
                trigger = effect_data.get("trigger", {}) or {}
                if trigger.get("type") != "hp_below":
                    continue
                thr = float(trigger.get("hp_threshold_pct", 50) or 50)
                team = (self.battlefield.friend_team
                        if getattr(highlight, 'is_targeting_friendly_party', True)
                        else self.battlefield.enemy_team)
                hit = [u for u in team
                       if u.is_alive and u.max_hp > 0
                       and (u.current_hp / u.max_hp) * 100.0 <= thr]
                if not hit:
                    continue
                if effect_data.get("once_per_battle", False):
                    if skill_id in self.battlefield.memory_card_once_triggered:
                        continue
                max_uses = int(trigger.get("max_uses", 0) or 0)
                if max_uses > 0 and self.battlefield.memory_card_use_count.get(skill_id, 0) >= max_uses:
                    continue
                skill_name = self.data_loader.get_skill_name(skill_id)
                _log.info("[MEMORY]   hp_below: skill=%d [%s] trigger (hp<=%.0f%%, %d units)",
                          skill_id, skill_name, thr, len(hit))
                applied = self._apply_memory_card_structured_effect(
                    card_name, highlight, skill_id, skill_name,
                    expected_trigger="hp_below", actor=None, target=hit[0]
                )
                if applied:
                    if effect_data.get("once_per_battle", False):
                        self.battlefield.memory_card_once_triggered.add(skill_id)
                    if max_uses > 0:
                        self.battlefield.memory_card_use_count[skill_id] = (
                            self.battlefield.memory_card_use_count.get(skill_id, 0) + 1
                        )

    @staticmethod
    def _skill_result_any_crit(skill_result: dict) -> bool:
        """本次技能是否出现过会心（供回忆卡「会心攻撃を受けた際」判定）。"""
        if not isinstance(skill_result, dict):
            return False
        if skill_result.get("any_critical") or skill_result.get("is_critical"):
            return True
        for applied in skill_result.get("effects_applied", []) or []:
            if applied.get("crit"):
                return True
            for t in applied.get("targets", []) or []:
                if t.get("crit"):
                    return True
                if any(t.get("hit_crits") or []):
                    return True
        return False

    def _apply_memory_card_effects_on_ally_attacked(self, damaged_targets: list,
                                                   attacker=None, is_critical: bool = False) -> None:
        """友方单位受到攻击后触发回忆卡受击效果（trigger=after_ally_attacked）

        对应描述「味方が攻撃を受けた直後に発動」的回忆卡技能（如400244 回復被ダメ時）。
        目标为实际受到攻击的友方单位；支持「戦闘中に1度しか発動しない」限制。

        Args:
            damaged_targets: 本次攻击中受到伤害的友方单位列表
        """
        if not self.battlefield.memory_cards or not damaged_targets:
            return

        # 仅保留存活且仍受击的友方目标
        ally_hit = [u for u in damaged_targets
                    if u.is_alive and u.side == Side.ALLY]
        if not ally_hit:
            return

        _log.info("[MEMORY] ============ 回忆卡受击效果处理 (trigger=after_ally_attacked) ============")

        for card in self.battlefield.memory_cards:
            card_name = getattr(card, 'name', f"回忆卡#{getattr(card, 'card_id', '?')}")

            for highlight in card.highlights:
                skill_id = highlight.skill_master_id
                if not skill_id:
                    continue

                effect_data = self.data_loader.get_memory_effect(skill_id)
                if not effect_data:
                    continue  # 无结构化数据不处理（不走旧路径，避免误触发）

                trigger = effect_data.get("trigger", {})
                if trigger.get("type") != "after_ally_attacked":
                    continue

                skill_name = self.data_loader.get_skill_name(skill_id)

                # only_on_critical：描述「会心攻撃を受けた際」（400270 转写字段），非会心不触发
                if trigger.get("only_on_critical") and not is_critical:
                    _log.info("[MEMORY]   skill=%d [%s] 仅在会心受击时触发，本次非会心，跳过",
                              skill_id, skill_name)
                    continue

                # once_per_battle 由「硬闸门」改为可选修饰符：
                #   无该字段 = 每次受击都可触发（如 400270 无次数限制）
                #   显式 true = 战斗内仅 1 次（400244 等既有条目行为不变）
                # max_uses = 战斗内 N 次上限（400281「このスキルは戦闘中に3回しか発動しない」）
                if effect_data.get("once_per_battle", False):
                    if skill_id in self.battlefield.memory_card_once_triggered:
                        continue
                max_uses = int(trigger.get("max_uses", 0) or 0)
                if max_uses > 0:
                    used = self.battlefield.memory_card_use_count.get(skill_id, 0)
                    if used >= max_uses:
                        continue

                blocks = effect_data.get("blocks", [])
                if not blocks:
                    continue

                _log.info("[MEMORY]   skill=%d [%s] -> 受击触发 (once=%.0f max_uses=%d)",
                          skill_id, skill_name, float(bool(effect_data.get("once_per_battle"))), max_uses)

                applied_any = False
                for block in blocks:
                    target_type = block.get("target_type", "highlight_targets")
                    effects = block.get("effects", [])
                    block_condition = block.get("condition")

                    # trigger_attacker：目标为该次攻击的攻击者（400270/400281「攻撃してきた敵単体」）
                    if target_type == "trigger_attacker":
                        if attacker is None or not attacker.is_alive:
                            _log.info("[MEMORY]   skill=%d trigger_attacker 不可用（无攻击者）", skill_id)
                            continue
                        if block_condition and not self._memory_block_condition_ok(block_condition, attacker):
                            continue
                        _log.info("[MEMORY]     -> %s (trigger_attacker)", attacker.name)
                        for effect in effects:
                            self._apply_structured_effect_to_unit(
                                card_name, attacker, skill_id, skill_name, effect
                            )
                            applied_any = True
                        continue

                    # 受击目标：命中但未死亡的友方单位（依次对每个受击单位施加）
                    for target_unit in ally_hit:
                        # 若block要求highlight过滤，则校验受击单位是否匹配
                        if target_type == "highlight_targets":
                            if not self._match_memory_card_unit(target_unit, highlight):
                                continue
                        _log.info("[MEMORY]     -> %s (position=%s)", target_unit.name, target_unit.position)
                        for effect in effects:
                            self._apply_structured_effect_to_unit(
                                card_name, target_unit, skill_id, skill_name, effect
                            )
                            applied_any = True

                # 仅在实际施加效果后才登记次数
                if applied_any:
                    if effect_data.get("once_per_battle", False):
                        self.battlefield.memory_card_once_triggered.add(skill_id)
                    if int(trigger.get("max_uses", 0) or 0) > 0:
                        self.battlefield.memory_card_use_count[skill_id] = (
                            self.battlefield.memory_card_use_count.get(skill_id, 0) + 1
                        )

        _log.info("[MEMORY] ============ 回忆卡受击效果处理完成 ============")

    def _resolve_memory_card_targets(self, highlight) -> list:
        targets = []

        team = self.battlefield.friend_team if highlight.is_targeting_friendly_party else self.battlefield.enemy_team

        for unit in team:
            if not unit.is_alive:
                continue

            if not self._match_memory_card_unit(unit, highlight):
                continue

            targets.append(unit)

        return targets

    def _resolve_memory_card_targets_with_position(self, highlight,
                                                     block_party_position: int) -> list:
        """使用block级别的位置位掩码过滤目标

        与 _resolve_memory_card_targets 类似，但使用 block_party_position
        覆盖 highlight 的 party_position 进行位置过滤。
        用于"変動"类技能对不同位置施加不同效果。
        """
        targets = []

        team = self.battlefield.friend_team if highlight.is_targeting_friendly_party else self.battlefield.enemy_team

        for unit in team:
            if not unit.is_alive:
                continue

            # 复用highlight的其他过滤条件（角色/属性/队伍等），但位置过滤使用block级别
            if not self._match_memory_card_unit_with_position(unit, highlight, block_party_position):
                continue

            targets.append(unit)

        return targets

    def _memory_block_condition_ok(self, cond: dict, unit: UnitState) -> bool:
        """回忆卡 block 级条件判定（目标维度）。

        目前支持：
        - {"type": "target_element", "value"|"values": [...]}  目标属性（主/副属性任一命中）
        - {"type": "target_is_front_row"} / {"type": "target_is_back_row"}
        - {"type": "target_has_mark", "mark_name": "..."} / target_without_mark
        - {"type": "active_level_min", "value": N}（memory 路径无技能等级，恒真）
        其他未知条件一律视为 True（保持向后兼容，不静默丢弃效果）。
        """
        if not isinstance(cond, dict):
            return True
        ctype = cond.get("type")
        if ctype == "target_element":
            values = cond.get("values")
            if values is None:
                single = cond.get("value")
                values = [single] if single is not None else []
            if not values:
                return True
            return any(self._unit_matches_attribute(unit, int(v)) for v in values)
        if ctype == "target_is_front_row":
            return self._is_front_row(unit)
        if ctype == "target_is_back_row":
            return self._is_back_row(unit)
        if ctype in ("target_has_mark", "target_without_mark"):
            mark_name = cond.get("mark_name", "")
            if not mark_name:
                return True
            has = any(
                getattr(b, 'name', '') == mark_name
                for b in (getattr(unit, 'buffs', []) or []) + (getattr(unit, 'debuffs', []) or [])
            )
            return has if ctype == "target_has_mark" else (not has)
        if ctype == "active_level_min":
            return True
        _log.info("[MEMORY]      unknown block condition type=%s (treated as True)", ctype)
        return True

    def _unit_matches_attribute(self, unit: UnitState, attr: int) -> bool:
        """角色属性匹配：主属性或副属性任一命中即匹配（双属性角色副属性也触发回忆卡属性highlight）。"""
        if unit.element == attr:
            return True
        sub = getattr(unit, 'sub_element', 0)
        return bool(sub) and sub == attr

    def _match_memory_card_unit_with_position(self, unit: UnitState, highlight,
                                                block_party_position: int) -> bool:
        """与 _match_memory_card_unit 类似，但位置过滤使用 block_party_position"""
        if highlight.character_master_id is not None:
            if unit.character_id != highlight.character_master_id:
                return False

        if highlight.character_base_master_id is not None:
            char_data = self.data_loader.get_character(unit.character_id)
            if char_data:
                if char_data.character_base_id != highlight.character_base_master_id:
                    return False
            else:
                _log.info("[MEMORY]     无法获取角色数据 unit=%d, 跳过 base_master_id 检查", unit.character_id)
                return False

        if highlight.character_attribute is not None:
            if not self._unit_matches_attribute(unit, highlight.character_attribute):
                return False

        if highlight.character_role is not None:
            if unit.role_type != highlight.character_role:
                return False

        if highlight.character_type is not None:
            if unit.character_type != highlight.character_type:
                return False

        if highlight.character_team_master_id is not None:
            if not self._check_character_team(unit, highlight.character_team_master_id):
                return False

        # 使用block级别的位置过滤
        pos_bit = self._POSITION_BITMASK_MAP.get(unit.position, 0)
        if pos_bit == 0 or (block_party_position & pos_bit) == 0:
            return False

        return True

    def _match_memory_card_unit(self, unit: UnitState, highlight) -> bool:
        if highlight.character_master_id is not None:
            if unit.character_id != highlight.character_master_id:
                return False

        if highlight.character_base_master_id is not None:
            char_data = self.data_loader.get_character(unit.character_id)
            if char_data:
                if char_data.character_base_id != highlight.character_base_master_id:
                    return False
            else:
                _log.info("[MEMORY]     无法获取角色数据 unit=%d, 跳过 base_master_id 检查", unit.character_id)
                return False

        if highlight.character_attribute is not None:
            if not self._unit_matches_attribute(unit, highlight.character_attribute):
                return False

        if highlight.character_role is not None:
            if unit.role_type != highlight.character_role:
                return False

        if highlight.character_type is not None:
            if unit.character_type != highlight.character_type:
                return False

        if highlight.character_team_master_id is not None:
            if not self._check_character_team(unit, highlight.character_team_master_id):
                return False

        if highlight.party_position is not None:
            pos_bit = self._POSITION_BITMASK_MAP.get(unit.position, 0)
            if pos_bit == 0 or (highlight.party_position & pos_bit) == 0:
                return False

        return True

    def _check_character_team(self, unit: UnitState, team_master_id: int) -> bool:
        char_data = self.data_loader.get_character(unit.character_id)
        if not char_data:
            _log.info("[MEMORY]     团队检查: %s -> 团队%d(无角色数据, 不匹配)", unit.name, team_master_id)
            return False
        unit_team_id = self.data_loader.get_character_team_id(char_data.character_base_id)
        if unit_team_id is None:
            _log.info("[MEMORY]     团队检查: %s(base=%d) -> 团队%d(该角色无团队数据, 不匹配)",
                      unit.name, char_data.character_base_id, team_master_id)
            return False
        if unit_team_id == team_master_id:
            _log.info("[MEMORY]     团队检查: %s(base=%d) -> 团队%d(匹配)",
                      unit.name, char_data.character_base_id, team_master_id)
            return True
        _log.info("[MEMORY]     团队检查: %s(base=%d) -> 团队%d(角色团队=%d, 不匹配)",
                  unit.name, char_data.character_base_id, team_master_id, unit_team_id)
        return False

    def _log_memory_skill_effects(self, card_name: str, skill_name: str,
                                   target_unit: UnitState, skill_result: dict) -> None:
        target_dname = self._get_display_name(target_unit)

        for applied in skill_result.get("effects_applied", []):
            if applied.get("effect_type") == "heal":
                for h in applied.get("heals", []):
                    target_u = self._find_unit(h)
                    target_max = target_u.max_hp if target_u else 0
                    self.narrative.memory_effect(
                        card_name, target_dname,
                        f"回复 {h['amount']} HP (HP:{h['hp_after']}/{target_max})"
                    )
            elif applied.get("effect_type") == "aura":
                for a in applied.get("auras", []):
                    aura_target = self._find_unit(a)
                    detail = ""
                    if aura_target:
                        detail = self._get_buff_debuff_detail(aura_target, a['effect'])
                    aura_target_dname = self._get_display_name(a.get('target_id', a['target']))
                    effect_text = f"获得 «{a['effect']}»"
                    if a.get('duration', 0) > 0:
                        dur_type = a.get('dur_type', 'turn')
                        effect_text += f" 持续{a['duration']}{'行动' if dur_type == 'action' else '回合'}"
                    if detail:
                        effect_text += f" [{detail}]"
                    self.narrative.memory_effect(card_name, aura_target_dname, effect_text)
            elif applied.get("effect_type") == "add_status":
                for s in applied.get("statuses", []):
                    status_target = self._find_unit(s)
                    detail = ""
                    if status_target:
                        detail = self._get_buff_debuff_detail(status_target, s['effect'])
                    status_target_dname = self._get_display_name(s.get('target_id', s['target']))
                    effect_text = f"获得 «{s['effect']}»"
                    if s.get('duration', 0) > 0:
                        dur_type = s.get('dur_type', 'turn')
                        effect_text += f" 持续{s['duration']}{'行动' if dur_type == 'action' else '回合'}"
                    if detail:
                        effect_text += f" [{detail}]"
                    self.narrative.memory_effect(card_name, status_target_dname, effect_text)

    def _parse_memory_skill_value(self, skill_id: int, effect_type: str) -> tuple:
        desc = self.data_loader.get_skill_description(skill_id)
        if not desc:
            # Fallback: 从skills.json获取描述文本
            skill_data = self.data_loader.get_skill_by_id(skill_id)
            if skill_data and hasattr(skill_data, 'get_description_at_level'):
                desc = skill_data.get_description_at_level(1)
        if not desc:
            if effect_type == SkillEffectType.STATUS_MAX_HP.value:
                return 10.0, 0
            return 5.0, 0

        pct_match = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
        if pct_match:
            return float(pct_match.group(1)), 0

        fixed_match = re.search(r'(\d+)\s*(?:上昇|下降|低下)', desc)
        if fixed_match:
            return float(fixed_match.group(1)), 1

        if effect_type == SkillEffectType.STATUS_MAX_HP.value:
            return 10.0, 0
        return 5.0, 0

    def _apply_memory_card_structured_effect(self, card_name: str, highlight,
                                              skill_id: int, skill_name: str,
                                              expected_trigger: str = "battle_start",
                                              actor=None, target=None) -> bool:
        """应用回忆卡结构化效果（新路径）

        从 memory_effects.json 读取结构化数据，独立施加效果，不经过 skill_service.execute_skill。

        Args:
            expected_trigger: 期望的trigger类型，只处理匹配的trigger
            actor: 触发者（如 on_any_kill 的击杀者）
            target: 被触发对象（如 on_any_kill 被击杀单位，供「烙印」状态检查）

        Returns:
            True if 成功应用结构化效果；False if 无结构化数据需回退旧路径
        """
        effect_data = self.data_loader.get_memory_effect(skill_id)
        if not effect_data:
            return False  # 无结构化数据，回退到旧路径

        trigger = effect_data.get("trigger", {})
        trigger_type = trigger.get("type", "battle_start")

        # 只处理匹配的trigger类型
        if trigger_type != expected_trigger:
            return False  # 不匹配，不处理也不回退（由调用方决定）

        # 周期触发检查：判断当前回合是否是触发周期
        if trigger_type in ("periodic_start", "periodic_end"):
            periodic_turn = trigger.get("periodic_turn", 1)
            if self.battlefield.turn_number % periodic_turn != 0:
                return True  # 本回合不触发，但算作已处理（不回退旧路径）

        # on_any_kill 前置条件：目标需持有「烙印」mark（400247）
        # trigger 中可配置 required_mark_on_target：仅当被击杀单位持有指定mark时触发
        required_mark = trigger.get("required_mark_on_target")
        if required_mark and target is not None:
            has_mark = any(
                (b.effect_type == SkillEffectType.MARK.value and getattr(b, 'name', '') == required_mark)
                for b in (getattr(target, 'buffs', []) or []) + (getattr(target, 'debuffs', []) or [])
            )
            if not has_mark:
                _log.info("[MEMORY]     skill=%d [%s] on_any_kill 目标 %s 无「%s」mark，跳过",
                          skill_id, skill_name, getattr(target, 'name', '?'), required_mark)
                return True  # 已处理（不满足前置条件，不触发）
            _log.info("[MEMORY]     skill=%d [%s] on_any_kill 目标 %s 持有「%s」mark，触发",
                      skill_id, skill_name, getattr(target, 'name', '?'), required_mark)

        # require_highlight_match 前置条件：highlight 未命中任何单位时，整个技能不发动
        # （如400246「榊野ヒイロ[疾走する自由の孤狼]が編成されていない場合、このスキルは発動しない」）
        # 必要性：该技能含「他の味方全体」block，若仅靠 highlight_targets 无匹配自然跳过，
        # 第二block仍会生效给全员付与mark，与描述不符
        if trigger.get("require_highlight_match"):
            if not self._resolve_memory_card_targets(highlight):
                _log.info("[MEMORY]     skill=%d [%s] highlight 无匹配单位，技能不发动（require_highlight_match）",
                          skill_id, skill_name)
                return True  # 已处理（不发动），不回退旧路径

        blocks = effect_data.get("blocks", [])
        if not blocks:
            _log.info("[MEMORY]     skill=%d 无blocks定义，回退旧路径", skill_id)
            return False

        _log.info("[MEMORY]   skill=%d [%s] -> 结构化路径 (trigger=%s)", skill_id, skill_name, trigger_type)

        for block in blocks:
            target_type = block.get("target_type", "highlight_targets")
            effects = block.get("effects", [])
            block_party_position = block.get("party_position")
            block_condition = block.get("condition")

            # on_any_kill 的 target_type 固定为 highlight_targets（不需动态索敌）
            if trigger_type == "on_any_kill":
                targets = self._resolve_memory_card_targets(highlight)
            else:
                targets = self._select_memory_card_targets(highlight, target_type, block_party_position)
            if not targets:
                _log.info("[MEMORY]     target_type=%s 无匹配单位", target_type)
                continue

            _log.info("[MEMORY]     target_type=%s -> %d 个单位", target_type, len(targets))

            for target_unit in targets:
                if not target_unit.is_alive:
                    continue
                # block 级条件（400273/400274「対象の属性に応じて」的 6 分支靠此分流）
                if block_condition and not self._memory_block_condition_ok(block_condition, target_unit):
                    continue
                _log.info("[MEMORY]       -> %s (position=%s)", target_unit.name, target_unit.position)
                for effect in effects:
                    self._apply_structured_effect_to_unit(
                        card_name, target_unit, skill_id, skill_name, effect
                    )

        return True

    def _select_memory_card_targets(self, highlight, target_type: str,
                                      block_party_position: int = None) -> list:
        """根据 target_type 选取目标单位

        highlight_targets / ally_position / enemy_position 使用 highlight 条件过滤；
        其他类型按描述语义直接选取。

        Args:
            block_party_position: block级别的位置位掩码，当target_type=ally_position且
                                  此值不为None时，覆盖highlight的party_position进行位置过滤。
                                  用于"変動"类技能对不同位置施加不同效果。
        """
        if target_type in ("highlight_targets", "ally_position", "enemy_position"):
            # enemy_position 是显式敌方语义：不采用 highlight.is_targeting_friendly_party
            # （原始数据存在 flag 错标，如 400280「敵中央列前衛」被标成 friendly=true，
            #   会导致 debuff 打到自家；30043 的 400280/400281 同卡两条 flag 互相矛盾）。
            if target_type == "enemy_position":
                pos_mask = (block_party_position if block_party_position is not None
                            else getattr(highlight, 'party_position', None))
                out = []
                for u in self.battlefield.enemy_team:
                    if not u.is_alive:
                        continue
                    if pos_mask is not None:
                        bit = self._POSITION_BITMASK_MAP.get(u.position, 0)
                        if bit == 0 or (pos_mask & bit) == 0:
                            continue
                    out.append(u)
                return out
            if block_party_position is not None and target_type == "ally_position":
                return self._resolve_memory_card_targets_with_position(
                    highlight, block_party_position
                )
            return self._resolve_memory_card_targets(highlight)

        if target_type == "ally_all":
            return [u for u in self.battlefield.friend_team if u.is_alive]

        # ally_all_exclude_self: "他の味方全体"（400246 陽翔なくない？等）
        # 排除当前highlight匹配的单位（该回忆卡专属角色），其余友方全体
        if target_type == "ally_all_exclude_self":
            exclude_ids = set()
            if highlight is not None and getattr(highlight, 'character_master_id', None):
                cmid = highlight.character_master_id
                for u in self.battlefield.friend_team:
                    if u.character_id == cmid:
                        exclude_ids.add(u.unit_id)
            if getattr(highlight, 'character_base_master_id', None):
                bmid = highlight.character_base_master_id
                for u in self.battlefield.friend_team:
                    if (u.character_id // 1000) == bmid:
                        exclude_ids.add(u.unit_id)
            return [u for u in self.battlefield.friend_team
                    if u.is_alive and u.unit_id not in exclude_ids]

        if target_type == "ally_front_row":
            front = {Position.ALLY_LEFT_FRONT, Position.ALLY_CENTER_FRONT, Position.ALLY_RIGHT_FRONT}
            return [u for u in self.battlefield.friend_team if u.is_alive and u.position in front]

        if target_type == "ally_back_row":
            back = {Position.ALLY_LEFT_BACK, Position.ALLY_CENTER_BACK, Position.ALLY_RIGHT_BACK}
            return [u for u in self.battlefield.friend_team if u.is_alive and u.position in back]

        if target_type == "ally_single_lowest_max_hp":
            allies = [u for u in self.battlefield.friend_team if u.is_alive]
            if not allies:
                return []
            return [min(allies, key=lambda u: u.max_hp)]

        if target_type == "ally_single_lowest_spd":
            # 400236 行動速度が最も低い味方単体
            allies = [u for u in self.battlefield.friend_team if u.is_alive]
            if not allies:
                return []
            return [min(allies, key=lambda u: u.speed)]

        if target_type == "enemy_front_row":
            front = {Position.ENEMY_LEFT_FRONT, Position.ENEMY_CENTER_FRONT, Position.ENEMY_RIGHT_FRONT}
            return [u for u in self.battlefield.enemy_team if u.is_alive and u.position in front]

        if target_type == "enemy_back_row":
            back = {Position.ENEMY_LEFT_BACK, Position.ENEMY_CENTER_BACK, Position.ENEMY_RIGHT_BACK}
            return [u for u in self.battlefield.enemy_team if u.is_alive and u.position in back]

        # 动态单目标选取
        enemies = [u for u in self.battlefield.enemy_team if u.is_alive]
        if not enemies:
            return []

        if target_type == "enemy_single_highest_hp":
            return [max(enemies, key=lambda u: u.max_hp)]
        if target_type == "enemy_single_lowest_hp":
            return [min(enemies, key=lambda u: u.max_hp)]
        if target_type == "enemy_single_highest_atk":
            return [max(enemies, key=lambda u: u.attack)]
        if target_type == "enemy_single_highest_spd":
            return [max(enemies, key=lambda u: u.speed)]
        if target_type == "enemy_single_lowest_hp_ratio":
            return [min(enemies, key=lambda u: int((u.current_hp / u.max_hp) * 10000) / 10000 if u.max_hp > 0 else 0)]
        if target_type == "enemy_single_highest_ep":
            return [max(enemies, key=lambda u: u.current_ep)]
        if target_type == "enemy_single_lowest_def":
            return [min(enemies, key=lambda u: u.defense)]
        if target_type == "enemy_single_highest_def":
            return [max(enemies, key=lambda u: u.defense)]
        # 400287「最も累計与ダメージの高い敵単体」：按 damage_dealt_total 降序，
        # 同值按距离施法者近优先（与技能路径 ally_single_highest_damage_dealt 的口径一致）
        if target_type in ("enemy_single_highest_damage_dealt",
                           "enemy_single_highest_damage"):
            return [max(enemies, key=lambda u: (getattr(u, 'damage_dealt_total', 0),))]

        # 未知 target_type：回退 highlight 条件**并在日志中告警**。
        # 回退本身是既有兼容行为（旧卡可能依赖），但静默回退会让「效果打到错误的阵营」
        # 这类 bug 无法被发现（400287 曾因未登记 enemy_single_highest_damage_dealt
        # 而把对敌 debuff 挂到了自家友方身上）。故此处用 WARNING 级别留痕。
        _log.warning("[MEMORY]     未知 target_type=%s，回退 highlight_targets（可能导致阵营错位，请登记该类型）",
                     target_type)
        return self._resolve_memory_card_targets(highlight)

    def _apply_structured_effect_to_unit(self, card_name: str, target_unit: UnitState,
                                          skill_id: int, skill_name: str, effect: dict) -> None:
        """对单个单位施加一个结构化效果"""
        effect_type = effect.get("effect_type")
        value = effect.get("value", 0)
        value_tag = effect.get("value_tag", 0)
        is_buff = effect.get("is_buff", True)
        duration = effect.get("duration", -1)
        timing_type = effect.get("timing_type", 3)
        damage_element = effect.get("damage_element", 0)
        value_source = effect.get("value_source", "")
        attack_limited = effect.get("attack_limited", 0)

        # 目标条件 skip_if_current_ap_at_least：目标「已持有」的 AP 达到该值时整条效果无效。
        # 依据：回忆卡 400262（卡 30030「取り返した学園生活」，原 30039）描述新增
        #   「※既に所持APが6である場合、この効果は無効となる」——
        # 该效果同时提升上限并补发等量当前 AP，若目标当前 AP 已经是 6（游戏内 AP 上限），
        # 再提升上限也没有意义，故整条效果（含补发 AP）都不施加。
        skip_ap = effect.get("skip_if_current_ap_at_least")
        if skip_ap is not None and target_unit.current_ap >= int(skip_ap):
            _log.info("[MEMORY]       skip: %s current_ap=%d >= %s（效果无效）",
                      target_unit.name, target_unit.current_ap, skip_ap)
            if self.narrative:
                self.narrative.memory_effect(card_name, self._get_display_name(target_unit),
                                             "AP已满，效果无效")
            return

        # duration_type="turn"（回合制）必须改走回合结束递减，否则永不生效：
        #   - timing_type=DURABLE_WHEN_USED(6)：让 process_maneuver_end 跳过（不在行动结束递减）
        #   - original_duration_type="turn"：让 aura_service.process_turn_end 在回合结束递减
        # 与 skill_service 的 turn 分支（_resolve_aura_timing ~L8673）保持一致。
        # 回忆卡 400262「1ターンの間、最大APを1増加させる」依赖此语义（原本被静默忽略 → buff 永续）。
        original_duration_type = ""
        if effect.get("duration_type") == "turn":
            timing_type = AuraUpdateTiming.DURABLE_WHEN_USED.value
            original_duration_type = "turn"

        # AcquireMark 类型：获得mark标记
        # duration支持：默认-1（永続，如400205「三ツ星」）；带duration/duration_type时为行動制mark
        # （如400232「1行動の『アイデア』を付与する」→ duration=1, duration_type="action"，
        #   timing_type=3 + source=self，目标自身行动结束时递减并过期）
        if effect_type == "AcquireMark":
            mark_name = effect.get("mark_name", "")
            if not mark_name:
                _log.info("[MEMORY]       AcquireMark 缺少 mark_name，跳过")
                return
            # AcquireMark 支持：count（一次多个mark）/ attack_limited（1行动消1个）/ duration_type
            acq_count = int(effect.get("count", 1) or 1)
            acq_attack_limited = int(effect.get("attack_limited", 0) or 0)
            acq_decay_per_action = int(effect.get("decay_per_action", 0) or 0)
            acq_duration_type = effect.get("duration_type", None) or duration  # 优先用duration_type，fallback duration
            # timing_type: effect 字段或 fallback
            acq_timing_type = timing_type
            # attack_limited=1 + duration=-1 + timing_type=3 → 行动结束时消失；每受攻击1次消失1个
            mark_buff = BuffState(
                buff_id=f"memory_{skill_id}_{target_unit.unit_id}_{mark_name}",
                name=mark_name,
                effect_type=SkillEffectType.MARK.value,
                value=0,
                duration=duration,
                timing_type=acq_timing_type,
                stack_count=acq_count,
                attack_limited=acq_attack_limited,
                decay_per_action=acq_decay_per_action,
                source_unit_id=target_unit.unit_id,
                source_skill_id=skill_id,
                is_debuff=False,
                is_memory_buff=True,
            )
            # 若duration_type为"action"，timing_type=3(attack_ended) + attack_limited=1 实现「1行動ごとに1つずつ消滅」
            success = self.aura_service.add_aura(target_unit, mark_buff)
            _log.info("[MEMORY]       acquire_mark: %s -> %s mark=%s cnt=%d attack_limited=%d ok=%s",
                      card_name, target_unit.name, mark_name, acq_count, acq_attack_limited, success)
            if self.narrative:
                target_dname = self._get_display_name(target_unit)
                cnt_str = f"×{acq_count}" if acq_count > 1 else ""
                self.narrative.memory_effect(card_name, target_dname, f"获得标记「{mark_name}{cnt_str}」")
            return

        # RecoverSkillCooldown 类型：恢复指定技能的冷却
        # （400247「CT解除敵撃破時」→ 复活 130180 "ファーストブランド"）
        if effect_type == "RecoverSkillCooldown":
            skill_id_to_recover = effect.get("recover_skill_id")
            if not skill_id_to_recover:
                _log.info("[MEMORY]       RecoverSkillCooldown 缺少 recover_skill_id，跳过")
                return
            # 释放目标的该技能冷却
            self.skill_service.reset_skill_cooldown(target_unit, skill_id_to_recover)
            # once_per_battle技能（如130180ファーストブランド）：描述「戦闘中に1度しか発動できないが、
            # 条件を満たした場合再び使用できる」。回忆卡条件的冷却解除必须同时清除once标志，
            # 否则触发器仍被 once_per_battle_triggered 拦截，冷却解除成为空操作。
            if skill_id_to_recover in target_unit.once_per_battle_triggered:
                target_unit.once_per_battle_triggered.discard(skill_id_to_recover)
                _log.info("[MEMORY]       RecoverSkillCooldown: 清除 skill=%d 的 once_per_battle 标记，允许再次发动",
                          skill_id_to_recover)
            _log.info("[MEMORY]       recover_cooldown: %s -> %s skill_id=%d",
                      card_name, target_unit.name, skill_id_to_recover)
            if self.narrative:
                target_dname = self._get_display_name(target_unit)
                self.narrative.memory_effect(card_name, target_dname, f"恢复技能 {skill_id_to_recover} 冷却")
            return

        # Heal 类型：直接治疗，不创建 buff
        if effect_type == SkillEffectType.HEAL.value:
            heal_amount = self._calculate_memory_heal(target_unit, value, value_tag, value_source)
            if heal_amount > 0:
                actual_heal = min(heal_amount, target_unit.max_hp - target_unit.current_hp)
                target_unit.current_hp += actual_heal
                _log.info("[MEMORY]       heal: %s -> %s val=%d (actual=%d)",
                          card_name, target_unit.name, heal_amount, actual_heal)
                if self.narrative:
                    target_dname = self._get_display_name(target_unit)
                    self.narrative.memory_effect(card_name, target_dname, f"HP回复 {actual_heal}")
            return

        # buff/debuff 类型：创建 BuffState 施加
        # value保持正值：符号由buff/debuff池分离处理(_aggregate_buff_value_signed做buff_val-debuff_val)
        # 对debuff取负值会导致双重取反，使debuff效果反向(如atk_down变atk_up, 易伤变减伤)
        is_debuff = not is_buff
        final_value = abs(value)

        # 固定值最大HP上昇の回忆卡（400055「味方全体のHPを300上昇」等）：
        # 文字与400206实机都是「最大HP+当前HP」同步上升。BuffState 仍保留为
        # 回忆卡来源记录，但实际增量直接落到 UnitState.max_hp/current_hp；
        # BuffState.max_hp_applied_to_base=True 令动态属性计算跳过这一层，防重复。
        _fixed_perm_maxhp = (
            effect_type == SkillEffectType.STATUS_MAX_HP.value
            and bool(is_buff) and value_tag == 1 and duration < 0
            and final_value > 0 and not is_debuff
        )
        if _fixed_perm_maxhp and any(
                b.source_skill_id == skill_id and getattr(b, 'max_hp_applied_to_base', False)
                for b in target_unit.buffs):
            _log.info("[MEMORY]       %s: fixed max HP already applied (source skill=%d), skip duplicate",
                      target_unit.name, skill_id)
            return

        buff = BuffState(
            buff_id=f"memory_{skill_id}_{target_unit.unit_id}",
            name=skill_name,
            effect_type=effect_type,
            value=final_value,
            duration=duration,
            timing_type=timing_type,
            stack_count=1,
            value_tag=value_tag,
            source_unit_id=target_unit.unit_id,
            source_skill_id=skill_id,
            is_debuff=is_debuff,
            is_memory_buff=True,
            damage_element=damage_element,
            attack_limited=attack_limited,
            original_duration_type=original_duration_type,
            # BlockSpecificAura（400272「状態異常を1つ無効」）：原缺失 → buff 存在但不免疫
            block_status_list=list(effect.get("block_status_list") or []),
            block_status_count=int(effect.get("block_status_count", 0) or 0),
            # 防守侧次数限制（「Nヒットまで被ダメージ減少」，400271）
            hit_limited=int(effect.get("hit_limited", 0) or 0),
            # 解除不可（「解除不可」类 buff，如履历里的 mark 联动）
            unremovable=bool(effect.get("unremovable", False)),
            max_hp_applied_to_base=_fixed_perm_maxhp,
        )

        success = self.aura_service.add_aura(target_unit, buff)

        if success and _fixed_perm_maxhp:
            _delta = int(abs(final_value))
            _old_max = target_unit.max_hp
            _old_hp = target_unit.current_hp
            target_unit.max_hp += _delta
            target_unit.current_hp = min(target_unit.max_hp, target_unit.current_hp + _delta)
            _log.info("[MEMORY]       max_hp: %s -> %s maxHP %d->%d (+%d), HP %d->%d",
                      card_name, target_unit.name, _old_max, target_unit.max_hp, _delta,
                      _old_hp, target_unit.current_hp)
            if self.narrative:
                self.narrative.memory_effect(
                    card_name, self._get_display_name(target_unit),
                    f"最大HP+{_delta} HP {_old_hp}→{target_unit.current_hp}")

        # StatusMaxAp（最大AP修正）：除创建 buff 外，还需让本回合的额外AP立即可用。
        # 原因：回合流程中 AP 恢复（_restore_ap_pp_for_all）发生在回忆卡触发**之前**，
        # 恢复量按旧上限封顶；若不在此处补足，上限提升在当回合不可观测
        # （400262 每2回合的回合开始触发、回合末即过期，用户永远看不到那1点AP）。
        # 语义依据：技能路径的 add_max_ap 与 add_ap 是两条**独立**效果（130075），
        # 即「提升上限」本身不自动发放当前AP，故此处显式补发等量当前AP。
        if success and effect_type == SkillEffectType.STATUS_MAX_AP.value:
            new_cap = self.damage_service._calculate_final_stat(target_unit, "max_ap")
            old_ap = target_unit.current_ap
            if is_buff:
                target_unit.current_ap = min(old_ap + int(abs(final_value)), new_cap)
            else:
                # 最大AP降低：当前AP不得超过新上限
                target_unit.current_ap = min(old_ap, new_cap)
            _log.info("[MEMORY]       max_ap: %s -> %s cap=%d current_ap %d->%d",
                      card_name, target_unit.name, new_cap, old_ap, target_unit.current_ap)
            if self.narrative and target_unit.current_ap != old_ap:
                target_dname = self._get_display_name(target_unit)
                self.narrative.memory_effect(
                    card_name, target_dname,
                    f"最大AP→{new_cap}  AP {old_ap}→{target_unit.current_ap}")

        if value_tag == 1:
            _log.info("[MEMORY]       structured: %s -> %s type=%s val=%d(fixed) buff=%s ok=%s",
                      card_name, target_unit.name, effect_type, int(abs(final_value)), is_buff, success)
        else:
            _log.info("[MEMORY]       structured: %s -> %s type=%s val=%.1f%% buff=%s ok=%s",
                      card_name, target_unit.name, effect_type, abs(final_value), is_buff, success)

        if self.narrative:
            target_dname = self._get_display_name(target_unit)
            effect_label = "减益" if is_debuff else "增益"
            self.narrative.memory_effect(card_name, target_dname,
                                         f"获得 «{skill_name}» [{effect_label}]")

    def _calculate_memory_heal(self, target_unit: UnitState, value: float,
                                value_tag: int, value_source: str) -> int:
        """计算回忆卡治疗量"""
        if value_source == "target_max_hp":
            # 基于目标最大HP的百分比治疗（如"最大HPの10.5%回復"）
            return int(target_unit.max_hp * value / 100)
        if value_source == "target_lost_hp":
            # 基于目标已损失HP的百分比治疗（如400244「失ったHPの15%分回復」）
            lost_hp = max(0, target_unit.max_hp - target_unit.current_hp)
            return int(lost_hp * value / 100)
        if value_tag == 0:
            # 百分比治疗（基于最大HP）
            return int(target_unit.max_hp * value / 100)
        # 固定值治疗
        return int(value)

    def _apply_memory_card_direct_effect(self, card_name: str, target_unit: UnitState,
                                          skill_id: int, skill_name: str) -> None:
        name = skill_name
        skill_kind = 0
        skill_data = self.data_loader.get_skill_by_id(skill_id)
        if skill_data:
            skill_kind = skill_data.skill_kind

        is_debuff = skill_kind == 3
        if skill_kind == 0:
            if "減少" in name or "ダウン" in name:
                is_debuff = True
            elif "上昇" in name or "アップ" in name:
                is_debuff = False

        effect_type = self._infer_memory_effect_type(name)
        if not effect_type:
            _log.info("[MEMORY]     skill=%d effect_type unknown for '%s'", skill_id, name)
            return

        buff_value, value_tag = self._parse_memory_skill_value(skill_id, effect_type)

        # 判断DealtDamage的属性过滤
        damage_element = 0  # 0=全属性
        if effect_type == SkillEffectType.DEALT_DAMAGE.value:
            if "物理" in name:
                damage_element = 1  # 仅物理
            elif "EN" in name or "エナジー" in name:
                damage_element = 2  # 仅能量

        buff_duration = -1  # 永续buff，不随时间衰减

        delayed_turn = 0
        if "3T開始" in name:
            delayed_turn = 3
            _log.info("[MEMORY]     skill=%d delayed activation: turn %d", skill_id, delayed_turn)
        elif "4T終了" in name:
            _log.info("[MEMORY]     skill=%d periodic heal, turn 4 only", skill_id)

        final_value = -buff_value if is_debuff else buff_value

        buff = BuffState(
            buff_id=f"memory_{skill_id}_{target_unit.unit_id}",
            name=skill_name,
            effect_type=effect_type,
            value=final_value,
            duration=buff_duration,
            timing_type=3,  # DURABLE_SOURCE_MANEUVER_END: 永续buff，随施法者行动结束计时
            stack_count=1,
            value_tag=value_tag,
            source_unit_id=target_unit.unit_id,
            source_skill_id=skill_id,
            is_debuff=is_debuff,
            is_memory_buff=True,
            damage_element=damage_element,
        )

        success = self.aura_service.add_aura(target_unit, buff)

        if value_tag == 1:
            _log.info("[MEMORY]     direct effect: %s -> %s type=%s val=%d(fixed) debuff=%s ok=%s",
                      card_name, target_unit.name, effect_type, int(abs(final_value)), is_debuff, success)
        else:
            _log.info("[MEMORY]     direct effect: %s -> %s type=%s val=%.1f%% debuff=%s ok=%s",
                      card_name, target_unit.name, effect_type, abs(final_value), is_debuff, success)

        if self.narrative:
            target_dname = self._get_display_name(target_unit)
            effect_label = "减益" if is_debuff else "增益"
            self.narrative.memory_effect(card_name, target_dname,
                                         f"获得 «{skill_name}» [{effect_label}]")

    def _infer_memory_effect_type(self, skill_name: str) -> Optional[str]:
        if "攻撃" in skill_name:
            return SkillEffectType.STATUS_ATTACK.value
        elif "防御" in skill_name:
            return SkillEffectType.STATUS_DEFENSE.value
        elif "速度" in skill_name or "素早さ" in skill_name:
            return SkillEffectType.STATUS_SPEED.value
        elif "HP" in skill_name:
            return SkillEffectType.STATUS_MAX_HP.value
        elif "会心率" in skill_name:
            return SkillEffectType.STATUS_CRITICAL_CHANCE.value
        elif "会心ダメージ" in skill_name or "クリティカルダメージ" in skill_name:
            return SkillEffectType.CRITICAL_BONUS_MODIFICATION.value
        elif "与ダメージ" in skill_name:
            return SkillEffectType.DEALT_DAMAGE.value
        elif "物理ダメージ" in skill_name or "ENダメージ" in skill_name:
            return SkillEffectType.DEALT_DAMAGE.value
        elif "ダメージ" in skill_name:
            return SkillEffectType.DEALT_DAMAGE.value
        elif "回復量" in skill_name:
            return SkillEffectType.RECEIVED_HEALING.value
        elif "回復" in skill_name:
            return SkillEffectType.HEAL.value
        return None

    def _can_act(self, unit: UnitState) -> bool:
        if not unit.is_alive:
            return False
        if unit.is_stunned or unit.is_frozen:
            return False
        return True

    def _execute_standby(self, unit: UnitState) -> None:
        unit.action_phase = UnitActionPhase.STANDBY
        _log.info("[ACT]   %s 待机", unit.name)
        if unit.current_ap > 0:
            self.resource_service.consume_ap(unit, 1)
        elif unit.max_extra_point > 0 and unit.current_ep > 0:
            # AP=0且因眩晕而待机时，清空所有EP（冻结不清空EP，只待机）
            if unit.is_stunned:
                ep_before = unit.current_ep
                self.resource_service.consume_ep(unit, ep_before)
                _log.info("[STANDBY] %s AP=0 + 眩晕, EP清空: %d -> 0", unit.name, ep_before)
            elif unit.is_frozen:
                _log.info("[STANDBY] %s AP=0 + 冻结, EP不变: %d (冻结不清空EP)", unit.name, unit.current_ep)
            else:
                _log.info("[STANDBY] %s AP=0 (非眩晕/冻结), EP不变: %d", unit.name, unit.current_ep)
        unit.action_phase = UnitActionPhase.IDLE

    def _check_battle_end(self) -> bool:
        # 安全网：仍有复活次数的木桩必须先复活，否则某些未走复活钩子的死亡路径
        # （例如回合末尾的 DoT 结算）会让战斗提前判「全灭」结束。
        self._revive_pending_dummy_deaths()

        alive_friends = [u for u in self.battlefield.friend_team if u.is_alive]
        if not alive_friends:
            _log.info("[BATTLE] ============ 战斗结束：我方全灭 ============")
            return True

        alive_enemies = [u for u in self.battlefield.enemy_team if u.is_alive]
        if not alive_enemies:
            _log.info("[BATTLE] ============ 战斗结束：敌方全灭 ============")
            return True
        return False

    def _build_display_names(self) -> None:
        all_units = self.battlefield.get_all_units()
        self._unit_id_map = {u.unit_id: u for u in all_units}
        name_counts: Dict[str, int] = {}
        for u in all_units:
            name_counts[u.name] = name_counts.get(u.name, 0) + 1
        from .battle_narrative import POSITION_DISPLAY
        name_indices: Dict[str, int] = {}
        for u in all_units:
            if name_counts.get(u.name, 1) > 1:
                pos_str = POSITION_DISPLAY.get(u.position, "?")
                self._unit_display_names[u.unit_id] = f"{u.name}({pos_str})"
            else:
                self._unit_display_names[u.unit_id] = u.name

    def _get_display_name(self, target_id_or_unit: Any) -> str:
        if isinstance(target_id_or_unit, UnitState):
            uid = target_id_or_unit.unit_id
        elif isinstance(target_id_or_unit, str):
            uid = target_id_or_unit
            if uid in self._unit_id_map:
                unit = self._unit_id_map[uid]
                return self._unit_display_names.get(uid, unit.name)
        else:
            return str(target_id_or_unit)
        return self._unit_display_names.get(uid, str(target_id_or_unit))

    def _find_unit(self, target_dict_or_name: Any) -> Optional[UnitState]:
        if isinstance(target_dict_or_name, dict):
            target_id = target_dict_or_name.get('target_id')
            if target_id and target_id in self._unit_id_map:
                return self._unit_id_map[target_id]
            target_name = target_dict_or_name.get('target', target_dict_or_name)
        else:
            target_name = target_dict_or_name
        return next((u for u in self.battlefield.get_all_units() if u.name == target_name), None)

    def _restore_ap_pp_for_all(self):
        for unit in self.battlefield.friend_team + self.battlefield.enemy_team:
            if not unit.is_alive:
                continue
            self.resource_service.restore_ap_pp(unit)

    def _generate_ep_for_all(self):
        for unit in self.battlefield.friend_team + self.battlefield.enemy_team:
            if not unit.is_alive:
                continue
            if unit.max_extra_point > 0:
                self.resource_service.generate_ep(unit, 1, apply_ep_gain_down=True)
                _log.info("[EP] %s generate_ep: %d/%d", unit.name, unit.current_ep, unit.max_extra_point)

    def _process_aura_expiry(self, unit: UnitState):
        if not unit.is_alive:
            return
        # 记录递减前存活的buff/debuff（用于过期叙事日志）
        prev_alive = {}
        for b in unit.buffs:
            if b.duration > 0:
                prev_alive[id(b)] = (b, "buff", b.effect_type)
        for b in unit.debuffs:
            if b.duration > 0:
                prev_alive[id(b)] = (b, "debuff", b.effect_type)
        # narrative日志：输出duration变化（just_applied的buff跳过，不递减也不输出）
        if self.narrative:
            for b in unit.buffs:
                if b.duration > 0 and not (getattr(b, 'just_applied', False) and not getattr(b, 'skip_restore', False)):
                    dur_after = b.duration - 1
                    if dur_after > 0:
                        dur_type = "action" if b.timing_type == AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value else "turn"
                        self.narrative.effect_update(unit.name, b.effect_type, dur_after, dur_type)
            for b in unit.debuffs:
                if b.duration > 0 and not (getattr(b, 'just_applied', False) and not getattr(b, 'skip_restore', False)):
                    dur_after = b.duration - 1
                    if dur_after > 0:
                        dur_type = "action" if b.timing_type == AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value else "turn"
                        self.narrative.effect_update(unit.name, b.effect_type, dur_after, dur_type)
        # process_maneuver_end 内部跳过 just_applied 的buff
        self.aura_service.process_maneuver_end(unit)
        # 施法者行动结束时，递减其他单位上由该施法者施加的DURABLE_SOURCE_MANEUVER_END buff
        _other_units_buff_ids_before = {}
        if self.narrative:
            for u in self.battlefield.get_all_units():
                if u.unit_id != unit.unit_id and u.is_alive:
                    _other_units_buff_ids_before[u.unit_id] = set()
                    for b in u.buffs + u.debuffs:
                        if hasattr(b, 'buff_id'):
                            _other_units_buff_ids_before[u.unit_id].add((id(b), b.effect_type, getattr(b, 'is_debuff', False)))
        self.aura_service.process_source_maneuver_end(unit, self.battlefield.get_all_units())
        if self.narrative:
            for u in self.battlefield.get_all_units():
                if u.unit_id == unit.unit_id or not u.is_alive:
                    continue
                before_set = _other_units_buff_ids_before.get(u.unit_id, set())
                curr_ids = set(id(b) for b in u.buffs + u.debuffs)
                for bid, etype, is_debuff in before_set:
                    if bid not in curr_ids:
                        self.narrative.effect_expired(u.name, etype, is_debuff=is_debuff)
        # 衰减型盾
        decay_details = self.aura_service.process_shield_decay(unit)
        if decay_details and self.narrative:
            display_name = self._get_display_name(unit)
            for buff_name, reduction, old_amt, new_amt, initial, expired in decay_details:
                self.narrative.shield_decay(
                    display_name, buff_name, reduction, old_amt, new_amt, initial, expired
                )
        # 过期叙事日志
        for buff_obj, kind, etype in prev_alive.values():
            if buff_obj.duration <= 0:
                if self.narrative:
                    if etype == "SubUnit":
                        self.narrative.sub_unit_expired(unit.name, getattr(buff_obj, 'name', 'SubUnit'))
                    else:
                        self.narrative.effect_expired(unit.name, etype, is_debuff=(kind == "debuff"))
        # 清除 just_applied 标记（所有单位）
        for u in self.battlefield.get_all_units():
            for b in u.buffs + u.debuffs:
                b.just_applied = False
            # ダメージリンク（独立存储）も同様にjust_appliedをクリア
            for entry in u.damage_links:
                entry.just_applied = False
        # 统一清理已过期的buff/debuff
        self.aura_service.check_expiration(unit, self.battlefield.get_all_units())

    def _log(self, message: str) -> None:
        _log.info(message)

    def _get_buff_debuff_detail(self, unit: UnitState, effect: str) -> str:
        # Fallback：当 skill_service 未填充 detail 时使用。
        # 注意：此时 aura 已添加到单位身上，只能显示"后"值，无法显示"前→后"。
        # 正常情况下 skill_service 已在 add_aura 前后计算并填充"前→后"格式 detail。
        _CARRIED_DEBUFF_DISPLAY = {
            'atk_down': ('StatusAttack', 'ATK'),
            'def_down': ('StatusDefense', 'DEF'),
            'spd_down': ('StatusSpeed', 'SPD'),
            'crit_rate_down': ('StatusCriticalChance', 'CRT'),
        }
        for b in unit.buffs + unit.debuffs:
            hlf = getattr(b, 'hit_limited_flags', {}) or {}
            if hlf.get('carried_debuff'):
                payload_type = hlf.get('carried_debuff_type', 'spd_down')
                payload_val = hlf.get('carried_debuff_value', 0)
                payload_vt = hlf.get('carried_debuff_value_tag', 1)
                stat_info = _CARRIED_DEBUFF_DISPLAY.get(payload_type)
                if stat_info is None:
                    continue
                stat_label = stat_info[1]
                val_display = f"-{payload_val:.0f}%" if payload_vt == 0 else f"-{int(payload_val)}"
                return f"携带式{stat_label}载荷({stat_label}{val_display})"

        # 复用 skill_service 的辅助方法，确保格式一致
        if self.skill_service:
            label, value = self.skill_service._compute_stat_display(unit, effect)
            if label:
                return f"{label}:{value}"
        return ""
