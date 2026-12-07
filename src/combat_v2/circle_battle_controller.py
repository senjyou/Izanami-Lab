#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
对抗压制战（公会战）模式控制器
src/combat_v2/circle_battle_controller.py

职责：
- 管理对抗压制战模式的战斗流程
- 回合耗尽未全灭敌方视为失败
- 无复活机制（与战术演习不同）
- 支持指定赛季和阶段
- 支持敌方初始状态覆盖（自定义当前HP、初始死亡）
"""

from typing import Optional, Dict, Any

from .battle_flow_controller import BattleFlowController, BattleConfig
from .battle_logger import battle_logger
from ..entities_v2.enums import Position, SkillEffectType
from ..entities_v2.unit_state import BuffState

_log = battle_logger()


class CircleBattleController(BattleFlowController):
    """对抗压制战模式控制器"""

    def __init__(self, battlefield, config: Optional[BattleConfig] = None,
                 data_loader: Any = None, narrative: Any = None,
                 season: int = 5, stage: int = 100,
                 enemy_state_overrides: Optional[Dict[int, Dict[str, Any]]] = None):
        super().__init__(battlefield, config, data_loader, narrative)
        self._season = season
        self._stage = stage
        self._is_circle_battle = True
        # enemy_state_overrides: {slot: {"current_hp": int, "dead": bool}}
        # slot 为 1-6，未列出的 slot 使用默认值（满血存活）
        # 兼容JSON反序列化后的字符串键，统一转为int
        self._enemy_state_overrides = {}
        if enemy_state_overrides:
            for k, v in enemy_state_overrides.items():
                try:
                    self._enemy_state_overrides[int(k)] = v
                except (ValueError, TypeError):
                    pass
        # 缓存初始死亡单位，供 _log_initial_state 输出叙事
        self._initial_dead_units: list = []
        # 快照协同前基础max_hp，用于缩放用户自定义HP
        self._enemy_base_max_hp: Dict[int, int] = {}
        # 对抗压制战 v2 修饰（未调用 set_circle_battle_modifiers 时为空）
        self._affliction_selections: list = []
        self._affliction_types: dict = {}
        self._strategy_buff_specs: list = []
        # 局外白值类作戦バフ（Type 1~7），在元素协同之前乘算到面板
        self._panel_buff_specs: list = []
        self._boss_regen_pct: float = 0.0
        self._fear_mult: float = 1.0

    def _pre_synergy_setup(self) -> None:
        """元素协同之前：套用恐怖心（我方局外白值），并快照敌方基础 max_hp。

        恐怖心必须在协同**之前**套用 —— 它改的是「基礎ステータス」，
        与元素协同的百分比加成是相乘关系，先乘后乘数值等价，但先套用能让
        战斗日志里打印的阵容面板与实际一致。
        """
        # 局外白值加成（作戦バフ Type 1~7 + 恐怖心），必须在协同之前套用
        self._apply_fear_to_allies()
        self._apply_panel_buffs()
        self._enemy_base_max_hp = {}
        for unit in self.battlefield.enemy_team:
            try:
                slot = int(unit.unit_id.rsplit("_", 1)[-1])
            except (ValueError, IndexError):
                continue
            self._enemy_base_max_hp[slot] = unit.max_hp

    def _post_synergy_setup(self) -> None:
        """元素协同计算完成后，应用敌方初始状态覆盖。

        元素协同已经基于所有加载单位（含预死单位）计算了属性加成并缩放了
        max_hp/attack/defense。在此之后覆盖 current_hp 和 is_alive，
        既能保证组队加成正确计入，又能实现开局即死/自定义HP。

        用户在GUI输入的current_hp是局外基础血量（协同前），
        需按协同倍率缩放为局内实际血量：scaled_hp = base_hp × (max_hp_after / max_hp_before)
        """
        if not self._enemy_state_overrides:
            return

        self._initial_dead_units = []

        for unit in self.battlefield.enemy_team:
            # 从 unit_id 解析 slot：格式为 "E_{enemy_id}_{slot}"
            try:
                slot = int(unit.unit_id.rsplit("_", 1)[-1])
            except (ValueError, IndexError):
                continue

            override = self._enemy_state_overrides.get(slot)
            if not override:
                continue

            if override.get("dead"):
                unit.current_hp = 0
                unit.is_alive = False
                # 标记已通知，防止战斗流程在首次行动时重复输出阵亡日志
                unit.is_death_notified = True
                self._initial_dead_units.append(unit)
                _log.info("[CIRCLE_BATTLE] 敌方 slot=%d %s 初始状态: 死亡", slot, unit.name)
            elif "current_hp" in override:
                base_hp = override["current_hp"]
                base_max_hp = self._enemy_base_max_hp.get(slot, unit.max_hp)
                # 按协同倍率缩放：用户输入的是局外血量，需套用组队加成
                if base_max_hp > 0:
                    synergy_mult = unit.max_hp / base_max_hp
                    scaled_hp = int(base_hp * synergy_mult)
                else:
                    scaled_hp = base_hp
                # 限制不超过协同后max_hp
                unit.current_hp = min(scaled_hp, unit.max_hp)
                unit.is_alive = unit.current_hp > 0
                if not unit.is_alive:
                    unit.is_death_notified = True
                    self._initial_dead_units.append(unit)
                _log.info("[CIRCLE_BATTLE] 敌方 slot=%d %s 初始HP覆盖: 局外=%d × 协同倍率=%.4f → 局内=%d/%d",
                          slot, unit.name, base_hp,
                          unit.max_hp / base_max_hp if base_max_hp > 0 else 1.0,
                          unit.current_hp, unit.max_hp)

    def _log_initial_state(self) -> None:
        """在叙事头部输出之后、触发器之前，输出开局即死单位的阵亡叙事"""
        if not self._initial_dead_units or not self.narrative:
            return
        self.narrative._add("【初始状态】以下敌方单位在战斗开始前已倒下：")
        for unit in self._initial_dead_units:
            display_name = self._get_display_name(unit)
            self.narrative.death(display_name)

    def execute_battle(self) -> Dict[str, Any]:
        """执行对抗压制战，返回包含阶段信息的结果"""
        result = super().execute_battle()

        # 回合耗尽未全灭敌方 → 失败
        if result.get("result") == "TIMEOUT":
            alive_enemies = [u for u in self.battlefield.enemy_team if u.is_alive]
            if alive_enemies:
                result["winner"] = "ENEMY"
                result["result"] = "TIMEOUT_LOSS"
                _log.info("[CIRCLE_BATTLE] 回合耗尽，敌方仍有 %d 个单位存活，判定失败",
                          len(alive_enemies))

        # 添加对抗压制战元数据
        result["is_circle_battle"] = True
        result["season"] = self._season
        result["stage"] = self._stage

        _log.info("[CIRCLE_BATTLE] 第%d赛季 阶段%d 战斗结束: %s",
                  self._season, self._stage,
                  "胜利" if result.get("winner") == "FRIEND" else "失败")

        return result

    # ── 对抗压制战 v2：威胁度词条 + 作戦バフ ──────────────────────────────

    def set_circle_battle_modifiers(self, affliction_selections=None,
                                    affliction_types=None,
                                    strategy_buff_specs=None,
                                    boss_regen_pct: float = 0.0,
                                    fear_mult: float = 1.0) -> None:
        """注入威胁度与作戦バフ参数。

        必须在 execute_battle() 之前调用。

        Args:
            affliction_selections: List[AfflictionSelection]，用于 AP/PP 削减判定
            affliction_types: Dict[int, AfflictionType]
            strategy_buff_specs: List[BuffSpec]（已按 masterdata Type 转好符号）
            boss_regen_pct: BOSS 每回合回血百分比（基数为 max_hp）
            fear_mult: 恐怖心对我方白值的乘数（局外，构建 UnitState 时应已应用；
                       此处仅用于校验，实际不再二次应用）
        """
        self._affliction_selections = list(affliction_selections or [])
        self._affliction_types = dict(affliction_types or {})

        # 作戦バフ按层级分流（2026-12-07 实战修正）：
        #   Type 1~7（攻/防/速）-> 局外白值，协同之前乘算到面板
        #   Type 8/9（增伤/减伤）-> 局内 buff，仍在 battle_start 挂载
        from ..circle_battle.strategy_buff import (
            IN_BATTLE_BUFF_TYPES, PANEL_APPLIED_TYPES,
        )
        specs = list(strategy_buff_specs or [])
        self._strategy_buff_specs = [
            s for s in specs if getattr(s, "buff_type", 0) in IN_BATTLE_BUFF_TYPES
        ]
        self._panel_buff_specs = [
            s for s in specs if getattr(s, "buff_type", 0) in PANEL_APPLIED_TYPES
        ]
        self._boss_regen_pct = float(boss_regen_pct)
        self._fear_mult = float(fear_mult)

    def _apply_memory_card_effects(self) -> None:
        """覆写：在回忆卡效果之后挂载对抗压制战的威胁度/作戦バフ buff。

        时机 = battle_start 之后、首个 turn_start 之前。
        全部为永续（duration=-1）、不可解除（unremovable=True）。
        """
        super()._apply_memory_card_effects()
        self._apply_circle_battle_buffs()

    def _apply_circle_battle_buffs(self) -> None:
        """挂载威胁度局内效果与作戦バフ。

        时机 = battle_start（回忆卡之后、首个 turn_start 之前）。
        全部永续（duration=-1）、不可解除（unremovable=True）。

        修复记录（2026-12-04 管线接通）：
          - 威胁度 Type 2（PP減少）此前只挂 StatusMaxPp buff，但引擎没有任何
            消费者，等于无效 → 改为直接下调 initial_passive_point 并夹住 current_pp。
          - 威胁度 Type 1（AP減少）挂 StatusMaxAp 后 current_ap 仍停在旧值
            （4 > 新上限 3）→ 挂载后立即夹到新上限。
          - 恐怖心（Type 7）此前只记录 _fear_mult 从不应用 → 新增
            _apply_fear_to_allies()，在协同之前按局外白值乘算。
        """
        if not getattr(self, "_affliction_selections", None) and                 not getattr(self, "_strategy_buff_specs", None):
            return

        from ..circle_battle.affliction import (
            has_ap_reduction, has_pp_reduction,
        )
        from ..entities_v2.enums import AuraUpdateTiming

        # 永续 buff 必须用 DURABLE_* 时机。用 EPHEMERAL_SKILL_END(=1) 会在技能
        # 结束时被 _update_duration 直接置 0 —— 实战表现为「日志显示已挂载，
        # 但伤害乘区仍是 1.0000」（2026-12-05 修复）。
        _PERMA_TIMING = AuraUpdateTiming.DURABLE_TARGET_MANEUVER_END.value

        allies = self.battlefield.friend_team
        applied = []

        # ── 威胁度 Type 1：AP 上限 -1（固定值）──
        if has_ap_reduction(self._affliction_selections, self._affliction_types):
            for u in allies:
                u.buffs.append(BuffState(
                    buff_id="CB_AFF_AP_DOWN",
                    name="AP減少",
                    effect_type=SkillEffectType.STATUS_MAX_AP.value,
                    value=-1.0,
                    duration=-1,
                    timing_type=_PERMA_TIMING,
                    value_tag=1,
                    unremovable=True,
                ))
                # 上限下降后当前 AP 必须同时夹住，否则会出现 AP=4 / 上限=3
                cap = self.resource_service.get_max_ap(u)
                if u.current_ap > cap:
                    u.current_ap = cap
            applied.append("AP減少(全体-1)")

        # ── 威胁度 Type 2：PP 上限 -1（固定值）──
        if has_pp_reduction(self._affliction_selections, self._affliction_types):
            for u in allies:
                # 引擎没有 StatusMaxPp 的消费点（ResourceService.restore_pp /
                # restore_ap_pp 都直接读 initial_passive_point），因此直接下调
                # 基准值 —— 这与技能路径 add_max_ap 直接改 initial_active_point
                # 的做法一致。
                u.initial_passive_point = max(0, int(u.initial_passive_point) - 1)
                if u.current_pp > u.initial_passive_point:
                    u.current_pp = u.initial_passive_point
            applied.append("PP減少(全体-1)")

        # ── 作戦バフ：属性 / 增伤 / 减伤 ──
        for spec in getattr(self, "_strategy_buff_specs", []) or []:
            targets = self._units_in_scope(allies, spec.scope)
            for u in targets:
                u.buffs.append(BuffState(
                    buff_id=spec.buff_id,
                    name=spec.name,
                    effect_type=spec.effect_type,
                    value=spec.value,
                    duration=spec.duration,
                    timing_type=_PERMA_TIMING,
                    value_tag=spec.value_tag,
                    unremovable=spec.unremovable,
                    is_stackable=True,
                ))
            applied.append(f"{spec.name}({spec.scope}, {len(targets)}体)")

        if self._boss_regen_pct > 0:
            applied.append(f"BOSS回血({self._boss_regen_pct:g}%/回合)")

        if applied:
            _log.info("[CIRCLE_BATTLE] battle_start 挂载: %s", ", ".join(applied))
            if self.narrative:
                self.narrative._add("【对抗压制战】" + "，".join(applied))

    #: 判定阈值：HP 达到「同阵营中位数 × 此倍率」的单位视为 BOSS。
    #: 赛季 8 实测 BOSS/杂兵 ≈ 51,975,531 / 242,683 ≈ 214 倍，取 4.0 有充足余量。
    BOSS_HP_RATIO = 4.0

    def _boss_units(self):
        """识别 BOSS 单位。

        优先用「HP 远高于同阵营中位数」这一特征，避免依赖 unit_id 的构造约定
        （批量模拟与单场模拟的 unit_id 前缀不同）。若全场 HP 相近则回退到
        「slot==5」。
        """
        enemies = [u for u in self.battlefield.enemy_team if u.is_alive]
        if not enemies:
            return []
        hps = sorted(u.max_hp for u in enemies)
        median = hps[len(hps) // 2]
        if median > 0:
            bosses = [u for u in enemies if u.max_hp >= median * self.BOSS_HP_RATIO]
            if bosses:
                return bosses
        # 回退：约定 slot 5 为 BOSS（赛季 8 全部 100 关均满足）
        out = []
        for u in enemies:
            try:
                if int(str(u.unit_id).rsplit("_", 1)[-1]) == 5:
                    out.append(u)
            except (ValueError, IndexError):
                continue
        return out

    @staticmethod
    def _units_in_scope(units, scope: str):
        """按 scope 过滤单位（all / front / back）。"""
        if scope == "all":
            return list(units)
        front = {Position.ALLY_LEFT_FRONT, Position.ALLY_CENTER_FRONT,
                 Position.ALLY_RIGHT_FRONT}
        back = {Position.ALLY_LEFT_BACK, Position.ALLY_CENTER_BACK,
                Position.ALLY_RIGHT_BACK}
        target = front if scope == "front" else back
        return [u for u in units if getattr(u, "position", None) in target]

    def _apply_panel_buffs(self) -> None:
        """作戦バフ Type 1~7：**局外白值**加成，在元素协同之前乘算到面板。

        2026-12-07 实战修正：此前七项都当作局内 buff 挂载，导致
          - 面板显示与实际战斗不一致（战斗日志里 ATK 是基础值）；
          - 与元素协同的乘算顺序错位（协同先放大基础值，buff 后加，
            结果与「先加白值再协同」不同）。

        与恐怖心一样，这些是「基礎ステータス」修正，必须早于协同。
        """
        specs = getattr(self, "_panel_buff_specs", None) or []
        if not specs:
            return

        # BuffSpec.effect_type 存的是 SkillEffectType 名（StatusAttack 等），
        # 需要映射到 UnitState 的面板字段名。
        # 兼容两种写法：BuffSpec 若来自 to_buff_specs 是 "StatusAttack"，
        # 来自 to_panel_stats 则是 "attack"。
        _STAT_OF = {
            "StatusAttack": "attack",
            "StatusDefense": "defense",
            "StatusSpeed": "speed",
            "attack": "attack",
            "defense": "defense",
            "speed": "speed",
        }

        allies = self.battlefield.friend_team

        # 同一单位同一属性上的多条加成必须**先加总再乘一次**，
        # 否则「全体攻+25%」与「前列攻+25%」会变成 1.25×1.25=1.5625
        # （正确应为 1 + 0.25 + 0.25 = 1.50）。
        # 用 id(unit) 作键，避免 UnitState 不可哈希。
        pending = {}   # (id(unit), stat) -> [unit, total_pct, names]
        applied = []
        for spec in specs:
            stat = _STAT_OF.get(spec.effect_type)
            if stat is None:
                continue
            pct = float(spec.value)          # +25.0
            targets = self._units_in_scope(allies, spec.scope)
            for u in targets:
                key = (id(u), stat)
                if key not in pending:
                    pending[key] = [u, 0.0, []]
                pending[key][1] += pct
                pending[key][2].append(spec.name)
            applied.append(f"{spec.name}({spec.scope}, {len(targets)}体 +{pct:g}%)")

        for (_, stat), (u, total_pct, names) in pending.items():
            base = getattr(u, stat, 0)
            setattr(u, stat, int(base * (1.0 + total_pct / 100.0)))

        if applied:
            _log.info("[CIRCLE_BATTLE] 局外白值加成: %s", ", ".join(applied))
            if self.narrative:
                self.narrative._add("【对抗压制战】局外白值：" + "，".join(applied))


    def _apply_fear_to_allies(self) -> None:
        """恐怖心（威胁度 Type 7）：我方基础四维 × fear_mult。

        原文「味方の基礎ステータス（HP・攻撃力・防御力・行動速度）が N% ダウン」，
        属**局外**白值修正，因此必须在元素协同之前套用（协同按比例放大，
        先乘后乘等价，但先套用可让面板展示与实际一致）。
        乘数为 1 - Σpct/100；无恐怖心时为 1.0，直接跳过。
        """
        mult = getattr(self, "_fear_mult", 1.0)
        if mult >= 1.0:
            return
        for u in self.battlefield.friend_team:
            u.max_hp = max(1, int(u.max_hp * mult))
            u.current_hp = min(u.current_hp, u.max_hp)
            u.attack = max(0, int(u.attack * mult))
            u.defense = max(0, int(u.defense * mult))
            u.speed = max(0, int(u.speed * mult))
            base = getattr(u, "_base_max_hp_for_calc", 0)
            if base:
                u._base_max_hp_for_calc = max(1, int(base * mult))
        _log.info("[CIRCLE_BATTLE] 恐怖心: 我方四维 ×%.4f（%d 体）",
                  mult, len(self.battlefield.friend_team))
        if self.narrative:
            self.narrative._add(
                "【对抗压制战】恐怖心：我方基础属性 ×%.2f" % mult)

    def _execute_turn(self, turn_number: int) -> bool:
        """覆写：回合开始时先执行 BOSS 継続回復，再走正常回合流程。"""
        self._on_circle_battle_turn_start(turn_number)
        return super()._execute_turn(turn_number)

    def _on_circle_battle_turn_start(self, turn_number: int) -> None:
        """每回合开始：**BOSS** 継続回復（基数 max_hp）。

        原文「ターン開始時にボスのHPが N% 回復する」—— 只作用于 BOSS，
        此前实现会连杂兵一起回血。
        """
        pct = getattr(self, "_boss_regen_pct", 0.0)
        if pct <= 0:
            return
        for u in self._boss_units():
            if not u.is_alive or u.max_hp <= 0:
                continue
            heal = int(u.max_hp * pct / 100.0)
            if heal <= 0:
                _log.info("[CIRCLE_BATTLE] turn %d: %s 回血取整为 0（max_hp=%d, %.1f%%）",
                          turn_number, u.name, u.max_hp, pct)
                continue
            before = u.current_hp
            u.current_hp = min(u.max_hp, u.current_hp + heal)
            actual = u.current_hp - before
            if actual > 0:
                _log.info("[CIRCLE_BATTLE] turn %d: BOSS回血 %s +%d (%d→%d/%d)",
                          turn_number, u.name, actual, before, u.current_hp, u.max_hp)
                if self.narrative:
                    self.narrative._add(
                        "【BOSS継続回復】%s +%d (%d/%d)"
                        % (u.name, actual, u.current_hp, u.max_hp))
