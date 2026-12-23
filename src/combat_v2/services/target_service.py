from typing import List, Optional
from ...entities_v2.unit_state import UnitState
from ...entities_v2.battlefield_state import BattlefieldState
from ...entities_v2.enums import (
    Side, Position,
    DisplayTargetType, DisplayTargetRange, DisplayTargetPriority,
    SkillEffectType
)
from ..battle_logger import battle_logger

_log = battle_logger()

_POS_RC = {
    Position.ALLY_LEFT_FRONT: (0, 0), Position.ALLY_CENTER_FRONT: (0, 1), Position.ALLY_RIGHT_FRONT: (0, 2),
    Position.ALLY_LEFT_BACK: (1, 0), Position.ALLY_CENTER_BACK: (1, 1), Position.ALLY_RIGHT_BACK: (1, 2),
    Position.ENEMY_LEFT_FRONT: (0, 0), Position.ENEMY_CENTER_FRONT: (0, 1), Position.ENEMY_RIGHT_FRONT: (0, 2),
    Position.ENEMY_LEFT_BACK: (1, 0), Position.ENEMY_CENTER_BACK: (1, 1), Position.ENEMY_RIGHT_BACK: (1, 2),
}

# 最近索敌优先级映射表：施法者位置 -> 目标位置优先级顺序（按用户定义的规则硬编码）
# 注意：友方和敌方视角的优先级顺序完全一致，只是目标阵营不同
_NEAREST_PRIORITY_MAP = {
    # 友方法师位置 -> 敌方目标优先级
    Position.ALLY_LEFT_FRONT: [
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_LEFT_BACK, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_RIGHT_BACK
    ],
    Position.ALLY_CENTER_FRONT: [
        Position.ENEMY_CENTER_FRONT, Position.ENEMY_LEFT_FRONT, Position.ENEMY_RIGHT_FRONT,
        Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_BACK, Position.ENEMY_RIGHT_BACK
    ],
    Position.ALLY_RIGHT_FRONT: [
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_RIGHT_BACK, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_LEFT_BACK
    ],
    Position.ALLY_LEFT_BACK: [
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_LEFT_BACK,
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_RIGHT_BACK
    ],
    Position.ALLY_CENTER_BACK: [
        Position.ENEMY_CENTER_FRONT, Position.ENEMY_LEFT_FRONT, Position.ENEMY_RIGHT_FRONT,
        Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_BACK, Position.ENEMY_RIGHT_BACK
    ],
    Position.ALLY_RIGHT_BACK: [
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_RIGHT_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_BACK
    ],
    # 敌方法师位置 -> 友方目标优先级（顺序与友方相同，只是阵营反转）
    Position.ENEMY_LEFT_FRONT: [
        Position.ALLY_LEFT_FRONT, Position.ALLY_CENTER_FRONT,
        Position.ALLY_LEFT_BACK, Position.ALLY_CENTER_BACK,
        Position.ALLY_RIGHT_FRONT, Position.ALLY_RIGHT_BACK
    ],
    Position.ENEMY_CENTER_FRONT: [
        Position.ALLY_CENTER_FRONT, Position.ALLY_LEFT_FRONT, Position.ALLY_RIGHT_FRONT,
        Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_BACK, Position.ALLY_RIGHT_BACK
    ],
    Position.ENEMY_RIGHT_FRONT: [
        Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_FRONT,
        Position.ALLY_RIGHT_BACK, Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_FRONT, Position.ALLY_LEFT_BACK
    ],
    Position.ENEMY_LEFT_BACK: [
        Position.ALLY_LEFT_FRONT, Position.ALLY_CENTER_FRONT,
        Position.ALLY_LEFT_BACK,
        Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_BACK,
        Position.ALLY_RIGHT_BACK
    ],
    Position.ENEMY_CENTER_BACK: [
        Position.ALLY_CENTER_FRONT, Position.ALLY_LEFT_FRONT, Position.ALLY_RIGHT_FRONT,
        Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_BACK, Position.ALLY_RIGHT_BACK
    ],
    Position.ENEMY_RIGHT_BACK: [
        Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_FRONT,
        Position.ALLY_RIGHT_BACK,
        Position.ALLY_LEFT_FRONT, Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_BACK
    ],
}

# 最远索敌优先级映射表：施法者位置 -> 目标位置优先级顺序
_FARTHEST_PRIORITY_MAP = {
    # 友方法师位置 -> 敌方目标优先级
    Position.ALLY_LEFT_FRONT: [
        Position.ENEMY_RIGHT_BACK, Position.ENEMY_CENTER_BACK, Position.ENEMY_LEFT_BACK,
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_FRONT, Position.ENEMY_LEFT_FRONT
    ],
    Position.ALLY_CENTER_FRONT: [
        Position.ENEMY_LEFT_BACK, Position.ENEMY_RIGHT_BACK, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_FRONT
    ],
    Position.ALLY_RIGHT_FRONT: [
        Position.ENEMY_LEFT_BACK, Position.ENEMY_CENTER_BACK, Position.ENEMY_RIGHT_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_CENTER_FRONT, Position.ENEMY_RIGHT_FRONT
    ],
    Position.ALLY_LEFT_BACK: [
        Position.ENEMY_RIGHT_BACK, Position.ENEMY_CENTER_BACK, Position.ENEMY_LEFT_BACK,
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_FRONT, Position.ENEMY_LEFT_FRONT
    ],
    Position.ALLY_CENTER_BACK: [
        Position.ENEMY_LEFT_BACK, Position.ENEMY_RIGHT_BACK, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_FRONT
    ],
    Position.ALLY_RIGHT_BACK: [
        Position.ENEMY_LEFT_BACK, Position.ENEMY_CENTER_BACK, Position.ENEMY_RIGHT_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_CENTER_FRONT, Position.ENEMY_RIGHT_FRONT
    ],
    # 敌方法师位置 -> 友方目标优先级
    Position.ENEMY_LEFT_FRONT: [
        Position.ALLY_RIGHT_BACK, Position.ALLY_CENTER_BACK, Position.ALLY_LEFT_BACK,
        Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_FRONT, Position.ALLY_LEFT_FRONT
    ],
    Position.ENEMY_CENTER_FRONT: [
        Position.ALLY_LEFT_BACK, Position.ALLY_RIGHT_BACK, Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_FRONT, Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_FRONT
    ],
    Position.ENEMY_RIGHT_FRONT: [
        Position.ALLY_LEFT_BACK, Position.ALLY_CENTER_BACK, Position.ALLY_RIGHT_BACK,
        Position.ALLY_LEFT_FRONT, Position.ALLY_CENTER_FRONT, Position.ALLY_RIGHT_FRONT
    ],
    Position.ENEMY_LEFT_BACK: [
        Position.ALLY_RIGHT_BACK, Position.ALLY_CENTER_BACK, Position.ALLY_LEFT_BACK,
        Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_FRONT, Position.ALLY_LEFT_FRONT
    ],
    Position.ENEMY_CENTER_BACK: [
        Position.ALLY_LEFT_BACK, Position.ALLY_RIGHT_BACK, Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_FRONT, Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_FRONT
    ],
    Position.ENEMY_RIGHT_BACK: [
        # 敌我座位在战斗画面中镜像；敌方“右后”的最远目标是画面另一端的我方右后。
        # 实测 220241：B右后施放，原选靶为 A右后，不是同画面侧的 A左后。
        Position.ALLY_RIGHT_BACK, Position.ALLY_RIGHT_FRONT,
        Position.ALLY_CENTER_BACK, Position.ALLY_CENTER_FRONT,
        Position.ALLY_LEFT_BACK, Position.ALLY_LEFT_FRONT
    ],
}

# 同阵营最近索敌优先级映射表：施法者位置 -> 同阵营目标位置优先级顺序
# 规则：优先选取最近目标，同距离下优先前排/左列目标
_NEAREST_ALLY_MAP = {
    # 友方施法者 -> 友方目标
    Position.ALLY_LEFT_FRONT: [
        Position.ALLY_LEFT_FRONT, Position.ALLY_CENTER_FRONT,
        Position.ALLY_LEFT_BACK, Position.ALLY_CENTER_BACK,
        Position.ALLY_RIGHT_FRONT, Position.ALLY_RIGHT_BACK
    ],
    Position.ALLY_CENTER_FRONT: [
        Position.ALLY_CENTER_FRONT, Position.ALLY_LEFT_FRONT, Position.ALLY_RIGHT_FRONT,
        Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_BACK, Position.ALLY_RIGHT_BACK
    ],
    Position.ALLY_RIGHT_FRONT: [
        Position.ALLY_RIGHT_FRONT, Position.ALLY_CENTER_FRONT,
        Position.ALLY_RIGHT_BACK, Position.ALLY_CENTER_BACK,
        Position.ALLY_LEFT_FRONT, Position.ALLY_LEFT_BACK
    ],
    Position.ALLY_LEFT_BACK: [
        Position.ALLY_LEFT_BACK, Position.ALLY_LEFT_FRONT,
        Position.ALLY_CENTER_BACK, Position.ALLY_CENTER_FRONT,
        Position.ALLY_RIGHT_BACK, Position.ALLY_RIGHT_FRONT
    ],
    Position.ALLY_CENTER_BACK: [
        Position.ALLY_CENTER_BACK, Position.ALLY_CENTER_FRONT,
        Position.ALLY_LEFT_BACK, Position.ALLY_RIGHT_BACK,
        Position.ALLY_LEFT_FRONT, Position.ALLY_RIGHT_FRONT
    ],
    Position.ALLY_RIGHT_BACK: [
        Position.ALLY_RIGHT_BACK, Position.ALLY_RIGHT_FRONT,
        Position.ALLY_CENTER_BACK, Position.ALLY_CENTER_FRONT,
        Position.ALLY_LEFT_BACK, Position.ALLY_LEFT_FRONT
    ],
    # 敌方施法者 -> 敌方目标
    Position.ENEMY_LEFT_FRONT: [
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_LEFT_BACK, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_RIGHT_BACK
    ],
    Position.ENEMY_CENTER_FRONT: [
        Position.ENEMY_CENTER_FRONT, Position.ENEMY_LEFT_FRONT, Position.ENEMY_RIGHT_FRONT,
        Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_BACK, Position.ENEMY_RIGHT_BACK
    ],
    Position.ENEMY_RIGHT_FRONT: [
        Position.ENEMY_RIGHT_FRONT, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_RIGHT_BACK, Position.ENEMY_CENTER_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_LEFT_BACK
    ],
    Position.ENEMY_LEFT_BACK: [
        Position.ENEMY_LEFT_BACK, Position.ENEMY_LEFT_FRONT,
        Position.ENEMY_CENTER_BACK, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_RIGHT_BACK, Position.ENEMY_RIGHT_FRONT
    ],
    Position.ENEMY_CENTER_BACK: [
        Position.ENEMY_CENTER_BACK, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_LEFT_BACK, Position.ENEMY_RIGHT_BACK,
        Position.ENEMY_LEFT_FRONT, Position.ENEMY_RIGHT_FRONT
    ],
    Position.ENEMY_RIGHT_BACK: [
        Position.ENEMY_RIGHT_BACK, Position.ENEMY_RIGHT_FRONT,
        Position.ENEMY_CENTER_BACK, Position.ENEMY_CENTER_FRONT,
        Position.ENEMY_LEFT_BACK, Position.ENEMY_LEFT_FRONT
    ],
}

_FRONT_POSITION_MAP = {
    Position.ALLY_LEFT_BACK: Position.ALLY_LEFT_FRONT,
    Position.ALLY_CENTER_BACK: Position.ALLY_CENTER_FRONT,
    Position.ALLY_RIGHT_BACK: Position.ALLY_RIGHT_FRONT,
    Position.ENEMY_LEFT_BACK: Position.ENEMY_LEFT_FRONT,
    Position.ENEMY_CENTER_BACK: Position.ENEMY_CENTER_FRONT,
    Position.ENEMY_RIGHT_BACK: Position.ENEMY_RIGHT_FRONT,
}

class TargetService:
    """
    目标选择服务
    根据技能配置 (Type, Range, Priority) 选择目标
    距离计算基于列参考点：(0, caster_col)
    """

    def select_targets(self, skill_data, caster: UnitState, battlefield: BattlefieldState) -> List[UnitState]:
        candidates = self._get_candidates_by_type(skill_data.display_target_type, caster, battlefield)

        _log.info("[TARGET] %s selects: type=%d range=%d priority=%s | candidates=%d",
                  caster.name, skill_data.display_target_type, skill_data.display_target_range,
                  skill_data.display_target_priority, len(candidates))

        if not candidates:
            return []

        # 传递原始target_type名称，用于LINE范围时显式区分前排/后排
        target_type_name = getattr(skill_data, 'target_type_name', None)
        # mark_priority: 仅在显式设置且非None时使用
        # 注意：MagicMock的hasattr/getattr会自动创建属性，需用spec检查
        mark_priority = None
        try:
            mp = object.__getattribute__(skill_data, 'mark_priority')
            if mp is not None:
                mark_priority = mp
        except AttributeError:
            pass
        final_targets = self._select_targets(
            caster, candidates,
            skill_data.display_target_priority,
            skill_data.display_target_range,
            target_type_name,
            mark_priority
        )

        _log.info("[TARGET]   final_targets=%d: %s",
                  len(final_targets), [t.name for t in final_targets])

        return final_targets

    def _get_candidates_by_type(self, target_type: int, caster: UnitState, bf: BattlefieldState) -> List[UnitState]:
        t_type = DisplayTargetType(target_type) if isinstance(target_type, int) else target_type

        all_units = bf.get_all_units()
        ally_side = caster.side
        enemy_side = Side.ENEMY if ally_side == Side.ALLY else Side.ALLY

        # 混乱中：敌方↔友方反转
        is_confused = getattr(caster, 'is_confused', False)

        if t_type == DisplayTargetType.SELF:
            return [caster]

        elif t_type == DisplayTargetType.SELF_AND_FRIENDS:
            if is_confused:
                # 反转：自身 + 所有敌方（自身优先级最后，在_select_targets中处理）
                return [caster] + bf.get_alive_units(enemy_side)
            return bf.get_alive_units(ally_side)

        elif t_type == DisplayTargetType.FRIENDS:
            if is_confused:
                # 反转：所有敌方
                return bf.get_alive_units(enemy_side)
            return [u for u in bf.get_alive_units(ally_side) if u.unit_id != caster.unit_id]

        elif t_type == DisplayTargetType.ENEMIES:
            if is_confused:
                # 反转：所有友方（含自身，自身优先级最后在_select_targets中处理）
                return bf.get_alive_units(ally_side)
            return bf.get_alive_units(enemy_side)

        elif t_type == DisplayTargetType.SELF_AND_FRIENDS_AND_ENEMIES:
            return [u for u in all_units if u.is_alive]

        elif t_type == DisplayTargetType.ADJACENT_ENEMIES:
            if is_confused:
                # 反转：邻接友方（不含自身，自身优先级最后）
                ally_units = [u for u in all_units if u.side == ally_side and u.is_alive and u.unit_id != caster.unit_id]
                if not ally_units:
                    return []
                return self._get_adjacent_to_closest(ally_units, caster)
            enemy_units = [u for u in all_units if u.side == enemy_side and u.is_alive]
            if not enemy_units:
                return []
            return self._get_adjacent_to_closest(enemy_units, caster)

        return []

    def _select_targets(self, caster: UnitState, candidates: List[UnitState],
                        priority, range_type: int, target_type_name: str = None,
                        mark_priority: str = None) -> List[UnitState]:
        r_type = DisplayTargetRange(range_type)

        # 即使是ALL_PAWNS也需要先排序（保持优先级顺序）
        ordered = self._order_by_priority(caster, candidates, priority)

        # enemy_side_columns: 敌方左列+右列（共4体，排除中列）
        # 参考 リディアたいちょうのめいれい(110039) / ジャマしちゃ、めっ……だよ？(120088)
        # 描述「敵右列・左列」/「敵右列および左列」选择左右两列4体单位
        # Must be checked BEFORE ALL_PAWNS early return, since enemy_side_columns
        # resolves to ALL_PAWNS range but needs column filtering.
        if target_type_name == 'enemy_side_columns':
            side_units = [u for u in candidates if self._get_column_index(u) in (0, 2)]
            # 按距离排序输出（保持稳定顺序）
            side_units.sort(key=lambda u: self._get_sort_key(caster, u))
            _log.info("[TARGET]   enemy_side_columns: %d units (left+right columns)",
                      len(side_units))
            return side_units

        # ally_adjacent: 自身に隣接する同阵营友方（不含自身）
        # 参考 イグナイト(120053)「自身に隣接する味方に対して威力{威力}でHPを回復する」
        # 邻接 = caster.position 的前后左右4方向（同阵营，不含caster自身）
        # candidates已由_get_candidates_by_type过滤为同阵营友方（含自身），此处再过滤邻接位置
        if target_type_name == 'ally_adjacent':
            adj_positions = self._get_adjacent_positions(caster.position)
            result = [u for u in candidates if u.unit_id != caster.unit_id
                      and u.position in adj_positions]
            _log.info("[TARGET]   ally_adjacent: caster=%s -> %d allies: %s",
                      caster.name, len(result), [u.name for u in result])
            return result

        # enemy_row_highest_atk: 攻撃力最高の敵を含む横一列（前/後列）
        # 参考 スタンサプレッション(120054)「攻撃力が最も高い敵が含まれる横一列」
        if target_type_name == 'enemy_row_highest_atk':
            if not ordered:
                return []
            # 攻撃力降順でステルス適用後、先頭をanchorとする
            ordered.sort(key=lambda u: -u.attack)
            self.apply_stealth_redirection(ordered, consume=True)
            highest_atk_unit = ordered[0]
            anchor_is_front = self._is_front_row(highest_atk_unit)
            result = [u for u in candidates if self._is_front_row(u) == anchor_is_front]
            _log.info("[TARGET]   enemy_row_highest_atk: highest_atk=%s (atk=%d, %s row) -> %d units: %s",
                      highest_atk_unit.name, highest_atk_unit.attack,
                      "FRONT" if anchor_is_front else "BACK",
                      len(result), [u.name for u in result])
            return result

        # 220356「裂ノ掃射」：最も防御力が高い敵が含まれる敵横一列。
        # 与最高攻击横排同型，但比较的是含buff/debuff的有效防御力。
        if target_type_name == 'enemy_row_highest_def':
            if not ordered:
                return []
            def _effective_def(u):
                dmg = getattr(self, 'damage_service', None)
                if dmg is not None:
                    return dmg._calculate_final_stat(u, 'defense')
                return u.defense
            ordered.sort(key=lambda u: -_effective_def(u))
            self.apply_stealth_redirection(ordered, consume=True)
            anchor = ordered[0]
            anchor_is_front = self._is_front_row(anchor)
            result = [u for u in candidates if self._is_front_row(u) == anchor_is_front]
            _log.info("[TARGET]   enemy_row_highest_def: highest_def=%s (def=%d, %s row) -> %d units: %s",
                      anchor.name, _effective_def(anchor),
                      "FRONT" if anchor_is_front else "BACK",
                      len(result), [u.name for u in result])
            return result

        # enemy_nearest_and_farthest: 选取距离施法者最近和最远的两个敌方单位（如PS1ダメージリンク）
        # Must be checked BEFORE ALL_PAWNS early return, since _resolve_damage_link_targets
        # resolves this target_type with ALL_PAWNS range but needs nearest+farthest filtering.
        if target_type_name == 'enemy_nearest_and_farthest':
            if not ordered:
                return []
            if len(ordered) == 1:
                _log.info("[TARGET]   enemy_nearest_and_farthest: only 1 candidate, returning single target")
                return [ordered[0]]
            nearest = ordered[0]
            # 使用_get_farthest_key正确破平局（同距离优先左列），参考カオスキャノンのfurthest filter
            farthest = min(candidates, key=lambda u: self._get_farthest_key(caster, u))
            # 防止最近和最远是同一单位（理论上不会，但安全检查）
            if nearest.unit_id == farthest.unit_id:
                return [nearest]
            _log.info("[TARGET]   enemy_nearest_and_farthest: nearest=%s, farthest=%s",
                      nearest.name, farthest.name)
            return [nearest, farthest]

        # 11.51: 最もHPが高い敵単体（残りHP绝对值，非比例；120008/130017 修正后使用）
        # 描述「HPが最も多い敵単体」。同HP回退位置距离序。
        # Must be checked BEFORE ALL_PAWNS early return（_resolve_target_range 登记为 ONE_PAWN，
        # 但 damage pre-pop 路径用 ALL_PAWNS 拉全候选后传回）
        if target_type_name == 'enemy_single_highest_hp':
            if not ordered:
                return []
            sorted_by_hp = sorted(ordered, key=lambda u: (-u.current_hp, self._get_sort_key(caster, u)))
            self.apply_stealth_redirection(sorted_by_hp, consume=True)
            result = sorted_by_hp[:1]
            _log.info("[TARGET]   enemy_single_highest_hp: -> %s",
                      [(u.name, u.current_hp) for u in result])
            return result

        if r_type == DisplayTargetRange.ALL_PAWNS:
            return ordered

        if not ordered:
            return []

        # 混乱中：自身优先级最后（攻击优先度最後尾）
        # 将自身移到候选列表末尾，使其他单位优先被选中
        if getattr(caster, 'is_confused', False) and len(ordered) > 1:
            non_self = [u for u in ordered if u.unit_id != caster.unit_id]
            self_in_list = [u for u in ordered if u.unit_id == caster.unit_id]
            if self_in_list and non_self:
                ordered = non_self + self_in_list
                _log.info("[TARGET]   CONFUSED: self moved to last priority -> %s",
                          [t.name for t in ordered])

        # ally_single_include_self: 优先自身以外的友方，无其他友方时回退自身
        if target_type_name == 'ally_single_include_self':
            others = [u for u in ordered if u.unit_id != caster.unit_id]
            if others:
                ordered = others
            else:
                ordered = [caster]
            _log.info("[TARGET]   ally_single_include_self -> %d others, fallback=%s",
                      len(others), "no" if others else "yes(self)")

        if not ordered:
            return []

        # enemy_nearest_and_farthest: 选取距离施法者最近和最远的两个敌方单位（如PS1ダメージリンク）
        if target_type_name == 'enemy_nearest_and_farthest':
            if len(ordered) == 1:
                _log.info("[TARGET]   enemy_nearest_and_farthest: only 1 candidate, returning single target")
                return [ordered[0]]
            nearest = ordered[0]
            # 使用_get_farthest_key正确破平局（同距离优先左列），参考カオスキャノンのfurthest filter
            farthest = min(candidates, key=lambda u: self._get_farthest_key(caster, u))
            # 防止最近和最远是同一单位（理论上不会，但安全检查）
            if nearest.unit_id == farthest.unit_id:
                return [nearest]
            _log.info("[TARGET]   enemy_nearest_and_farthest: nearest=%s, farthest=%s",
                      nearest.name, farthest.name)
            return [nearest, farthest]

        # [GAME_BUG_SIMULATION] 技能「装いを新たに」(110050) 两阶段链式最近索敌
        # 仿真游戏内bug：原技能配置为 ally_single + target_count:2（走下方 TWO_PAWNS 分支，
        # 选距离自身最近的A + 距离A最近的B）。但游戏内实际表现为：
        #   Stage 1: A = 距离自身最近的前排友方（自身位于前排时 A = 自身）
        #   Stage 2: B = 距离A最近的友方（不分前后排，排除A本身）
        # 友方A和友方B为该技能的目标。
        # 注意：原 ally_single + target_count 实现路径保留在下方 TWO_PAWNS 分支，未删除。
        if target_type_name == 'ally_single_chained_nearest':
            # Stage 1: 选取距离自身最近的前排友方A
            if self._is_front_row(caster):
                ally_a = caster
            else:
                front_allies = [u for u in ordered if self._is_front_row(u)]
                if front_allies:
                    front_allies.sort(key=lambda u: self._get_sort_key(caster, u))
                    ally_a = front_allies[0]
                else:
                    # 回退：无前排友方时取距离自身最近的友方
                    ally_a = ordered[0]
            # Stage 2: 选取距离A最近的友方B（不分前后排，排除A本身）
            other_allies = [u for u in ordered if u.unit_id != ally_a.unit_id]
            if other_allies:
                other_allies.sort(key=lambda u: self._get_sort_key(ally_a, u))
                ally_b = other_allies[0]
                _log.info("[TARGET]   ally_single_chained_nearest: A=%s(front), B=%s(nearest to A)",
                          ally_a.name, ally_b.name)
                return [ally_a, ally_b]
            _log.info("[TARGET]   ally_single_chained_nearest: A=%s(front), no other ally for B",
                      ally_a.name)
            return [ally_a]

        # S6 若雷 220360: 防御力最低の敵1体を含む横一列
        if target_type_name == 'enemy_row_of_lowest_def':
            if not ordered:
                return []
            # 按防御力升序排序，应用ステルス重定向后取首位作为锚点
            ordered.sort(key=lambda u: u.defense)
            self.apply_stealth_redirection(ordered, consume=True)
            lowest_def_unit = ordered[0]
            # 返回与该单位同排的所有敌方单位
            anchor_is_front = self._is_front_row(lowest_def_unit)
            result = [u for u in candidates if self._is_front_row(u) == anchor_is_front]
            _log.info("[TARGET]   enemy_row_of_lowest_def: lowest_def=%s (def=%d, %s row) -> %d units: %s",
                      lowest_def_unit.name, lowest_def_unit.defense,
                      "FRONT" if anchor_is_front else "BACK",
                      len(result), [u.name for u in result])
            return result

        # S6 若雷 220361: 防御力最低の敵2体 (TWO_PAWNS custom)
        if target_type_name == 'enemy_single_lowest_def_x2':
            if not ordered:
                return []
            # 按防御力升序排序，应用ステルス重定向，取前2
            sorted_by_def = sorted(ordered, key=lambda u: (u.defense, self._get_sort_key(caster, u)))
            self.apply_stealth_redirection(sorted_by_def, consume=True)
            result = sorted_by_def[:min(2, len(sorted_by_def))]
            _log.info("[TARGET]   enemy_single_lowest_def_x2: -> %s",
                      [(u.name, u.defense) for u in result])
            return result

        # S6 若雷 220361: HP最低の味方2体 (TWO_PAWNS custom)
        if target_type_name == 'ally_single_lowest_hp_x2':
            if not ordered:
                return []
            # 按当前HP升序排序，应用ステルス重定向，取前2
            sorted_by_hp = sorted(ordered, key=lambda u: (u.current_hp, self._get_sort_key(caster, u)))
            self.apply_stealth_redirection(sorted_by_hp, consume=True)
            result = sorted_by_hp[:min(2, len(sorted_by_hp))]
            _log.info("[TARGET]   ally_single_lowest_hp_x2: -> %s",
                      [(u.name, u.current_hp) for u in result])
            return result

        # 100303 める: 最も残りHPの少ない味方単体（残りHP绝对值，非比例）
        if target_type_name == 'ally_single_lowest_hp':
            if not ordered:
                return []
            # 按当前HP升序排序（同HP按距离），取首位；友方目标不触发stealth
            sorted_by_hp = sorted(ordered, key=lambda u: (u.current_hp, self._get_sort_key(caster, u)))
            result = sorted_by_hp[:1]
            _log.info("[TARGET]   ally_single_lowest_hp: -> %s",
                      [(u.name, u.current_hp) for u in result])
            return result

        # 100303 める: 最も残りHPの少ない敵単体（残りHP绝对值，非比例）
        # 11.51 修订: 230495/130180/130092 等描述「最も(残り)HPが低い敵単体」同族，同HP回退位置距离序
        if target_type_name == 'enemy_single_lowest_hp':
            if not ordered:
                return []
            # 按当前HP升序排序（同HP按距离），应用ステルス重定向，取首位
            sorted_by_hp = sorted(ordered, key=lambda u: (u.current_hp, self._get_sort_key(caster, u)))
            self.apply_stealth_redirection(sorted_by_hp, consume=True)
            result = sorted_by_hp[:1]
            _log.info("[TARGET]   enemy_single_lowest_hp: -> %s",
                      [(u.name, u.current_hp) for u in result])
            return result

        # 100303 める: 自身以外を優先し、最も累計与ダメージの多い味方単体
        # 优先非自身（有其他存活友方时排除自身），按 damage_dealt_total 降序，同值按距离
        if target_type_name == 'ally_single_highest_damage_dealt':
            if not ordered:
                return []
            pool = [u for u in ordered if u.is_alive and u.unit_id != caster.unit_id]
            if not pool:
                pool = [u for u in ordered if u.is_alive]
            if not pool:
                return []
            sorted_by_dealt = sorted(
                pool,
                key=lambda u: (-getattr(u, 'damage_dealt_total', 0), self._get_sort_key(caster, u)))
            result = sorted_by_dealt[:1]
            _log.info("[TARGET]   ally_single_highest_damage_dealt: -> %s (dealt=%s)",
                      [(u.name, u.current_hp) for u in result],
                      [getattr(u, 'damage_dealt_total', 0) for u in result])
            return result

        if r_type == DisplayTargetRange.ONE_PAWN:
            # ステルス消費：第一優先対象がステルス所持時、末尾に移動してステルス消費
            # (S6 土雷 220362: stealth 2 actions → 2回の単体攻撃対象選択を回避)
            # 仅当候选单位与施法者不同阵营时才触发stealth（敌方攻击触发）
            # 同阵营目标（自身/友方）不触发stealth，避免PS2(130130)自身HOT/減傷付与时消耗stealth
            if ordered and ordered[0].side != caster.side:
                self.apply_stealth_redirection(ordered, consume=True)
            return [ordered[0]]

        elif r_type == DisplayTargetRange.LINE:
            # ally_front_row: 返回所有前排友方（如さて……準備はできたわ的治疗/加攻目标）
            if target_type_name == 'ally_front_row':
                result = [u for u in candidates if self._is_front_row(u)]
                _log.info("[TARGET]   LINE: ally_front_row -> all FRONT row (%d units): %s",
                          len(result), [u.name for u in result])
                return result
            # ally_row: 返回与施法者同排的友方（含自身，如みんなで温泉入ろ♪的增伤减伤目标）
            if target_type_name == 'ally_row':
                caster_is_front = self._is_front_row(caster)
                result = [u for u in candidates if self._is_front_row(u) == caster_is_front]
                _log.info("[TARGET]   LINE: ally_row -> same row as caster (%s, %d units): %s",
                          "FRONT" if caster_is_front else "BACK", len(result), [u.name for u in result])
                return result
            # ally_row_exclude_self: 与施法者同排的「他の味方」（排除自身，如130182 Lv11+ 同横一列の他の味方）
            if target_type_name == 'ally_row_exclude_self':
                caster_is_front = self._is_front_row(caster)
                result = [u for u in candidates
                          if self._is_front_row(u) == caster_is_front and u.unit_id != caster.unit_id]
                _log.info("[TARGET]   LINE: ally_row_exclude_self -> same row excl. self (%s, %d units): %s",
                          "FRONT" if caster_is_front else "BACK", len(result), [u.name for u in result])
                return result
            # ally_front: 仅返回正前方单一单位（如再起律動的代疗对象）
            if target_type_name == 'ally_front':
                front_pos = _FRONT_POSITION_MAP.get(caster.position)
                if front_pos:
                    result = [u for u in candidates if u.position == front_pos]
                    _log.info("[TARGET]   LINE: ally_front -> front_pos=%s => %d units: %s",
                              front_pos, len(result), [u.name for u in result])
                    if result:
                        return result
                    # 120117「カバーは任せて！」：正前席为空时仍应保护存活的前排友方。
                    # 实机右后施放、右前空，保护落到最近的中前而不是整段空放。
                    _ally_order = _NEAREST_ALLY_MAP.get(caster.position, [])
                    _rank = {p: i for i, p in enumerate(_ally_order)}
                    _front_alive = [u for u in candidates if self._is_front_row(u)]
                    if _front_alive:
                        _front_alive.sort(key=lambda u: (_rank.get(u.position, len(_rank)), u.unit_id))
                        _log.info("[TARGET]   LINE: ally_front -> preferred seat empty, alive front ally fallback: %s",
                                  _front_alive[0].name)
                        return [_front_alive[0]]
                    return []
                _log.info("[TARGET]   LINE: ally_front -> caster at front, no front ally")
                return []
            # 如果target_type_name明确指定了前排/后排，优先使用该排
            # 否则按anchor的位置决定（保持原有逻辑兼容性）
            if target_type_name and target_type_name.endswith('_front'):
                result = [u for u in candidates if self._is_front_row(u)]
                _log.info("[TARGET]   LINE: target_type_name=%s -> force FRONT row (%d units)",
                          target_type_name, len(result))
                # 友方行目标：该行为空时回退到另一行（G2，见 145302 PS2 130203
                # 「後列優先で味方横一列」——全前排编队时后列为空，不得整条技能空放）
                if not result and target_type_name.startswith('ally'):
                    result = [u for u in candidates if self._is_back_row(u)]
                    _log.info("[TARGET]   LINE: %s -> front empty, fallback BACK row (%d units)",
                              target_type_name, len(result))
                return result
            if target_type_name and target_type_name.endswith('_back'):
                result = [u for u in candidates if self._is_back_row(u)]
                _log.info("[TARGET]   LINE: target_type_name=%s -> force BACK row (%d units)",
                          target_type_name, len(result))
                if not result and target_type_name.startswith('ally'):
                    result = [u for u in candidates if self._is_front_row(u)]
                    _log.info("[TARGET]   LINE: %s -> back empty, fallback FRONT row (%d units)",
                              target_type_name, len(result))
                return result
            # 显式检查 enemy_back_row（endswith在某些环境下可能不生效）
            if target_type_name == 'enemy_back_row':
                result = [u for u in candidates if self._is_back_row(u)]
                _log.info("[TARGET]   LINE: enemy_back_row explicit -> force BACK row (%d units)",
                          len(result))
                return result
            # 显式检查 enemy_front_row（如 ルミナス・ガード 130110 Lv11+ 敵前衛デバフ）
            if target_type_name == 'enemy_front_row':
                result = [u for u in candidates if self._is_front_row(u)]
                _log.info("[TARGET]   LINE: enemy_front_row explicit -> force FRONT row (%d units)",
                          len(result))
                return result
            # 默认行为：按anchor所在排选择
            # LINE 主目标 = 那一排中距离 caster 最近的单位（ordered[0]）
            # 若主目标持ステルス → 触发，重定向到次选主目标（新 ordered[0]）
            # 重定向后副目标范围仍包含 stealth 单位时，stealth 单位会被攻击到
            # mark_priority 优先于 stealth（mark 是强制标记选择，不走优先级排序）
            # （103303 よわよわすぎ～♪: 「失勢」が最も多い敵を優先し、敵横一列に…）
            if mark_priority:
                anchor = self._select_anchor_by_mark(candidates, mark_priority)
                if anchor is None:
                    self.apply_stealth_redirection(ordered, consume=True)
                    anchor = ordered[0]
            else:
                self.apply_stealth_redirection(ordered, consume=True)
                anchor = ordered[0]
            anchor_is_front = self._is_front_row(anchor)
            return [u for u in candidates if self._is_front_row(u) == anchor_is_front]

        elif r_type == DisplayTargetRange.COLUMN:
            # COLUMN 主目标 = 前列距离 caster 最近的单位（ordered[0]）
            # 若主目标持ステルス → 触发，重定向到次选主目标
            # mark_priority 优先于 stealth（mark 是强制标记选择，不走优先级排序）
            if mark_priority:
                anchor = self._select_anchor_by_mark(candidates, mark_priority)
                if anchor is None:
                    anchor = ordered[0]
            else:
                self.apply_stealth_redirection(ordered, consume=True)
                anchor = ordered[0]
            anchor_col = self._get_column_index(anchor)
            return [u for u in candidates if self._get_column_index(u) == anchor_col]

        elif r_type in (DisplayTargetRange.TWO_PAWNS, DisplayTargetRange.THREE_PAWNS,
                        DisplayTargetRange.FOUR_PAWNS):
            count_map = {
                DisplayTargetRange.TWO_PAWNS: 2,
                DisplayTargetRange.THREE_PAWNS: 3,
                DisplayTargetRange.FOUR_PAWNS: 4,
            }
            count = count_map[r_type]
            # ステルス連鎖：第一優先対象がステルス所持時、末尾に移動してステルス消費
            # 候选数不足（甚至只有1个）也触发并消耗
            # 被重定向的 stealth 单位移到 ordered 末尾，但在副目标选择中仍处于最低優先級
            redirected_ids = self.apply_stealth_redirection(ordered, consume=True)
            primary = ordered[0]
            remaining = [u for u in ordered[1:] if u != primary]
            # 副目标排序：被重定向的 stealth 单位排到最后（即使距离 primary 最近也不优先）
            remaining.sort(key=lambda u: (id(u) in redirected_ids, self._get_sort_key(primary, u)))
            return [primary] + remaining[:min(count - 1, len(remaining))]

        return [ordered[0]]

    def _order_by_priority(self, caster: UnitState, candidates: List[UnitState],
                           priority) -> List[UnitState]:
        if priority is not None:
            try:
                p_type = DisplayTargetPriority(priority)
            except ValueError:
                p_type = None
        else:
            p_type = None

        if p_type is None or p_type == DisplayTargetPriority.NEAREST:
            candidates.sort(key=lambda u: self._get_sort_key(caster, u))
            return candidates

        if p_type == DisplayTargetPriority.FARTHEST:
            candidates.sort(key=lambda u: self._get_farthest_key(caster, u))
            return candidates

        if p_type == DisplayTargetPriority.LOWEST_HP_PERCENT:
            # HP比例は万分位（0.01%）精度に切り捨て（ゲーム内挙動：精度損失あり）
            # roundでは-1血が100%に繰り上がるため、int切捨てで99.99%とする
            candidates.sort(key=lambda u: (int(u.current_hp / u.max_hp * 10000) / 10000 if u.max_hp > 0 else 1.0,
                                           self._get_sort_key(caster, u)))
            return candidates

        if p_type == DisplayTargetPriority.HIGHEST_ATK:
            candidates.sort(key=lambda u: (-u.attack, self._get_sort_key(caster, u)))
            return candidates

        if p_type == DisplayTargetPriority.HIGHEST_SPEED:
            candidates.sort(key=lambda u: (-u.speed, self._get_sort_key(caster, u)))
            return candidates

        filtered = self._filter_by_priority(candidates, priority)
        remaining = [u for u in candidates if u not in filtered]
        filtered.sort(key=lambda u: self._get_sort_key(caster, u))
        remaining.sort(key=lambda u: self._get_sort_key(caster, u))
        return filtered + remaining

    def _has_stealth(self, unit: UnitState) -> bool:
        """检查单位是否持有未过期的ステルス buff"""
        if not unit or not getattr(unit, 'is_alive', False):
            return False
        buffs = getattr(unit, 'buffs', None) or []
        for b in buffs:
            if b.effect_type == SkillEffectType.STEALTH.value and b.duration != 0:
                return True
        return False

    def _consume_stealth(self, unit: UnitState) -> bool:
        """消費单位的一个ステルス buff 触发。
        根据 original_duration_type 决定消耗方式：
        - "action"（土ノ浸食等）: 触发不消耗 duration，duration 仅在持有者行动结束时
          由 AuraService 递减。一轮行动中无论触发多少次都不影响 duration。
        - "skill"（未来扩展）: 某技能触发stealth效果，技能结束时 duration-1。
          当前仅保留语义骨架，不实际修改 duration（由调用方/流程负责）。
        返回 True 表示成功触发（不论是否实际修改 duration）。
        """
        buffs = getattr(unit, 'buffs', None) or []
        for b in buffs:
            if b.effect_type == SkillEffectType.STEALTH.value and b.duration != 0:
                dur_type = getattr(b, 'original_duration_type', '') or ''
                if dur_type == 'action':
                    # 行动制：触发不消耗 duration（duration 由 AuraService 在持有者
                    # 行动结束时递减）
                    _log.info("[STEALTH_CONSUME] %s: action-based stealth triggered, duration unchanged (%d)",
                              unit.name, b.duration)
                    return True
                elif dur_type == 'skill':
                    # 技能制（如130130 風紀委員長としての矜持）：被选为主目标时消耗1点duration
                    # duration到0时移除buff，stealth消失
                    b.duration -= 1
                    _log.info("[STEALTH_CONSUME] %s: skill-based stealth triggered, duration %d->%d",
                              unit.name, b.duration + 1, b.duration)
                    if b.duration <= 0:
                        unit.buffs.remove(b)
                        _log.info("[STEALTH_CONSUME] %s: skill-based stealth EXPIRED (duration=0)", unit.name)
                    return True
                else:
                    # 兜底：未知/未指定 duration_type → 按「行动制」处理（触发不消耗 duration）。
                    # 130200 プレイコール 的ステルス是永续（duration=-1、duration_type 未指定），
                    # 由 linked_buff_id 随盾消失解除，因此这里保持 duration 不变是正确的。
                    # 仅在 duration < 0 且无 duration_type 时不打「unknown」噪音日志。
                    if dur_type or b.duration >= 0:
                        _log.info("[STEALTH_CONSUME] %s: unknown dur_type=%s, treat as action-based (duration unchanged %d)",
                                  unit.name, dur_type, b.duration)
                    else:
                        _log.info("[STEALTH_CONSUME] %s: permanent stealth triggered, duration unchanged (%d)",
                                  unit.name, b.duration)
                    return True
        return False

    def apply_stealth_redirection(self, candidates: List[UnitState],
                                  consume: bool = True) -> set:
        """ステルス redirection: 若候选列表的第一优先位（第一優先対象）持有ステルス，
        将其移动到候选列表末尾（最低優先級）并（可选）消費ステルス。

        机制（用户提供）：
        - ステルス仅在自身被选为「第一優先対象」（候选列表首位）时触发。
        - 触发后将自身移到末尾（append，不是移除）：自身仍留在候选列表中，
          但处于最低優先級。即使距离新 primary 最近，也不优先选为副目标；
          只有当场上没有其他非stealth单位可选时，才会轮到 stealth 单位。
        - 连锁：若移到末尾后新的首位仍持ステルス，继续触发。用 triggered 集合
          记录已触发单位，每个单位一次调用中只触发一次（防 duration>1 时死循环）。
        - 候选数不足（甚至只有1个）也触发并消耗：只要自身是 primary 就触发，
          不论最终是否被攻击到。
        - consume=False 用于 prescan 等场景（仅模拟重定向，不实际消費）。

        注意：调用方需先按优先级排序 candidates，再传入。本方法原地修改 candidates。
        返回 (redirected_ids): 被重定向的单位 id 集合，供调用方在副目标排序时
        将这些单位排到最后。
        """
        triggered = set()  # 记录本次调用已触发的 unit id（防同单位重复触发）
        while candidates and self._has_stealth(candidates[0]):
            unit = candidates[0]
            uid = id(unit)
            if uid in triggered:
                break  # 同一单位本次调用中已触发过，停止连锁
            triggered.add(uid)
            candidates.pop(0)
            candidates.append(unit)  # 移到末尾（最低優先級），不是移除
            if consume:
                self._consume_stealth(unit)
            _log.info("[TARGET]   STEALTH: %s moved to end of candidates%s",
                      unit.name, ", stealth consumed" if consume else " (prescan, not consumed)")
        return triggered

    def select_min_with_stealth(self, candidates: List[UnitState],
                                key_func, consume: bool = True) -> Optional[UnitState]:
        """按 key_func 升序排序后应用ステルス重定向，返回首位。
        被重定向的 stealth 单位移到末尾（最低優先級），即使原本 key 最小也不优先。
        """
        if not candidates:
            return None
        ordered = sorted(candidates, key=key_func)
        self.apply_stealth_redirection(ordered, consume=consume)
        return ordered[0] if ordered else None

    def select_max_with_stealth(self, candidates: List[UnitState],
                                key_func, consume: bool = True) -> Optional[UnitState]:
        """按 key_func 降序排序后应用ステルス重定向，返回首位。
        被重定向的 stealth 单位移到末尾（最低優先級），即使原本 key 最大也不优先。
        """
        if not candidates:
            return None
        ordered = sorted(candidates, key=key_func, reverse=True)
        self.apply_stealth_redirection(ordered, consume=consume)
        return ordered[0] if ordered else None

    def _filter_by_priority(self, candidates: List[UnitState], priority) -> List[UnitState]:
        p_type = DisplayTargetPriority(priority)

        if p_type == DisplayTargetPriority.FRONT_LINE:
            front = [u for u in candidates if self._is_front_row(u)]
            return front if front else [u for u in candidates if self._is_back_row(u)]

        elif p_type == DisplayTargetPriority.BACK_LINE:
            back = [u for u in candidates if self._is_back_row(u)]
            return back if back else [u for u in candidates if self._is_front_row(u)]

        elif p_type == DisplayTargetPriority.LEFT_COLUMN:
            left = [u for u in candidates if self._get_column_index(u) == 0]
            if left:
                return left
            center = [u for u in candidates if self._get_column_index(u) == 1]
            if center:
                return center
            return [u for u in candidates if self._get_column_index(u) == 2]

        elif p_type == DisplayTargetPriority.CENTER_COLUMN:
            center = [u for u in candidates if self._get_column_index(u) == 1]
            if center:
                return center
            left = [u for u in candidates if self._get_column_index(u) == 0]
            right = [u for u in candidates if self._get_column_index(u) == 2]
            if left and right:
                return left + right
            return left if left else right

        elif p_type == DisplayTargetPriority.RIGHT_COLUMN:
            right = [u for u in candidates if self._get_column_index(u) == 2]
            if right:
                return right
            center = [u for u in candidates if self._get_column_index(u) == 1]
            if center:
                return center
            return [u for u in candidates if self._get_column_index(u) == 0]

        return list(candidates)

    def _get_sort_key(self, caster: UnitState, unit: UnitState):
        """最近索敌排序键：基于硬编码的优先级映射表，区分同阵营和异阵营"""
        # 判断是否同阵营
        is_same_side = caster.side == unit.side
        caster_pos = caster.position
        
        # 选择对应的映射表
        if is_same_side:
            priority_order = _NEAREST_ALLY_MAP.get(caster_pos)
        else:
            priority_order = _NEAREST_PRIORITY_MAP.get(caster_pos)
        
        if priority_order:
            priority_index = {pos: i for i, pos in enumerate(priority_order)}
            return priority_index.get(unit.position, len(priority_order))
        
        # 回退到距离计算
        _, cc = _POS_RC[caster_pos]
        tr, tc = _POS_RC[unit.position]
        dist_sq = (tr - 0) ** 2 + (tc - cc) ** 2
        return dist_sq

    def _get_farthest_key(self, caster: UnitState, unit: UnitState):
        """最远索敌排序键：基于硬编码的优先级映射表（仅用于异阵营）"""
        caster_pos = caster.position
        priority_order = _FARTHEST_PRIORITY_MAP.get(caster_pos)
        
        if priority_order:
            priority_index = {pos: i for i, pos in enumerate(priority_order)}
            return priority_index.get(unit.position, len(priority_order))
        
        # 回退到距离计算
        _, cc = _POS_RC[caster_pos]
        tr, tc = _POS_RC[unit.position]
        dist_sq = (tr - 0) ** 2 + (tc - cc) ** 2
        return -dist_sq

    def _is_front_row(self, unit: UnitState) -> bool:
        name = unit.position.name
        return "FRONT" in name

    def _is_back_row(self, unit: UnitState) -> bool:
        name = unit.position.name
        return "BACK" in name

    def _get_column_index(self, unit: UnitState) -> int:
        name = unit.position.name
        if "LEFT" in name:
            return 0
        if "RIGHT" in name:
            return 2
        return 1

    def _count_mark(self, unit: UnitState, mark_name: str) -> int:
        """统计单位身上持有指定 mark_name 的数量（同时检查 debuffs 和 buffs）"""
        # 层数按stack_count加总（兼容回忆卡count=N单实例与多次stackable实例）
        count = sum(getattr(b, 'stack_count', 1) or 1 for b in unit.debuffs
                    if b.effect_type == SkillEffectType.MARK.value and b.name == mark_name)
        count += sum(getattr(b, 'stack_count', 1) or 1 for b in unit.buffs
                     if b.effect_type == SkillEffectType.MARK.value and b.name == mark_name)
        return count

    def _select_anchor_by_mark(self, candidates: List[UnitState], mark_name: str) -> Optional[UnitState]:
        """从 candidates 中选择持有指定 mark 最多的单位作为 anchor，无 mark 则返回 None"""
        best_unit = None
        best_count = 0
        for u in candidates:
            c = self._count_mark(u, mark_name)
            if c > best_count:
                best_count = c
                best_unit = u
        if best_count > 0:
            _log.info("[TARGET]   COLUMN mark_priority='%s': anchor=%s (mark_count=%d)",
                      mark_name, best_unit.name, best_count)
            return best_unit
        return None

    def select_fewest_mark_target(self, caster: UnitState, candidates: List[UnitState],
                                   mark_name: str) -> Optional[UnitState]:
        """从 candidates 中选择持有指定 mark 最少的单位（含0个），平局按距离最近优先"""
        if not candidates:
            return None
        # 按 (mark_count, distance) 排序，mark数最少+距离最近优先
        def _sort_key(u):
            c = self._count_mark(u, mark_name)
            d = self._get_sort_key(caster, u)
            return (c, d)
        best_unit = min(candidates, key=_sort_key)
        best_count = self._count_mark(best_unit, mark_name)
        _log.info("[TARGET]   fewest_mark_priority='%s': target=%s (mark_count=%d)",
                  mark_name, best_unit.name, best_count)
        return best_unit

    def _get_adjacent_to_closest(self, enemy_units: List[UnitState], caster: UnitState) -> List[UnitState]:
        if not enemy_units:
            return []
        closest = min(enemy_units, key=lambda u: self._get_sort_key(caster, u))
        adj_positions = self._get_adjacent_positions(closest.position)
        # Exclude the reference target (closest) itself — it is only a reference, not a valid adjacent target
        return [u for u in enemy_units if u.position in adj_positions and u != closest]

    def get_adjacent_to_unit(self, unit: UnitState, battlefield: BattlefieldState, caster: UnitState = None) -> List[UnitState]:
        """获取与参照单位同阵营的邻接存活单位（不含参照单位自身）"""
        same_side_units = [u for u in battlefield.get_alive_units(unit.side) if u.unit_id != unit.unit_id]
        adj_positions = self._get_adjacent_positions(unit.position)
        return [u for u in same_side_units if u.position in adj_positions]

    def get_nearest_enemy(self, caster: UnitState, enemies: List[UnitState]) -> Optional[UnitState]:
        """获取距离施法者最近的敌方单位（基于 _NEAREST_PRIORITY_MAP 优先级）"""
        if not enemies:
            return None
        priority = _NEAREST_PRIORITY_MAP.get(caster.position)
        if priority:
            # 按优先级顺序查找第一个存活的敌方
            pos_rank = {p: i for i, p in enumerate(priority)}
            return min(enemies, key=lambda e: pos_rank.get(e.position, len(priority)))
        # 回退: 欧几里得距离
        cr, cc = _POS_RC[caster.position]
        def _dist(e):
            er, ec = _POS_RC[e.position]
            return (er - cr) ** 2 + (ec - cc) ** 2
        return min(enemies, key=_dist)

    def get_nearest_ally(self, caster: UnitState, allies: List[UnitState]) -> Optional[UnitState]:
        """获取距离施法者最近的同阵营友方单位（基于 _NEAREST_ALLY_MAP 优先级）"""
        if not allies:
            return None
        # 这里的目标与施法者同阵营：必须用同阵营座位顺序，不能用敌人目标表。
        priority = _NEAREST_ALLY_MAP.get(caster.position)
        if priority:
            pos_rank = {p: i for i, p in enumerate(priority)}
            return min(allies, key=lambda a: pos_rank.get(a.position, len(priority)))
        # 回退: 欧几里得距离
        cr, cc = _POS_RC[caster.position]
        def _dist(a):
            ar, ac = _POS_RC[a.position]
            return (ar - cr) ** 2 + (ac - cc) ** 2
        return min(allies, key=_dist)

    def _get_adjacent_positions(self, pos: Position) -> set:
        rc = _POS_RC.get(pos)
        if rc is None:
            return set()
        r, c = rc
        adj = set()
        for dr, dc in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
            nr, nc = r + dr, c + dc
            for p, (pr, pc) in _POS_RC.items():
                if (pr, pc) == (nr, nc):
                    adj.add(p)
        return adj
