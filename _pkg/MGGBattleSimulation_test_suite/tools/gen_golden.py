#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""黄金用例生成器（参考实现侧）。

把「场景输入 -> 完整战斗轨迹」冻结成 JSON，作为**语言无关**的验收基线：
C 实现只要产出同样形状的轨迹，逐字段比对即可核对正确性。

用法：
    python tools/gen_golden.py                 # 在仓库根执行，生成 specs/golden/*.json
    python tools/gen_golden.py --only 03_buff  # 只生成名字含该子串的场景

设计约束（保证可复现）：
  * 暴击判定被覆盖为恒定 False（crit="never"），消除唯一的随机源；
  * 关闭 RDPS 统计与叙事输出（narrative=None），它们不影响战斗数值；
  * 场景里显式写出全部单位属性，不依赖随机生成。
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from src.combat_v2.battle_flow_controller import BattleConfig, BattleFlowController  # noqa: E402
from src.data.data_loader import DataLoader  # noqa: E402
from src.entities.memory_card import MemoryCard  # noqa: E402
from src.entities_v2.battlefield_state import BattlefieldState  # noqa: E402
from src.entities_v2.enums import Position, Side  # noqa: E402
from src.entities_v2.unit_state import UnitState  # noqa: E402

POS = {p.name.lower(): p for p in Position}

_DL = None


def loader():
    global _DL
    if _DL is None:
        _DL = DataLoader()
        _DL.load_all()
    return _DL


def _max_ep_for(spec):
    """按技能推导 EP 上限（与生产路径 batch_simulator 同口径）。"""
    skills = spec.get('skills') or []
    if not skills:
        return 0
    from src.utils.batch_simulator import _compute_max_ep_worker
    return _compute_max_ep_worker(loader(), skills)


def make_unit(spec, side):
    pos = POS[spec['position'].lower()]
    u = UnitState(
        unit_id=spec['unit_id'], name=spec.get('name', spec['unit_id']), side=side,
        position=pos, character_id=spec.get('character_id', 0), level=spec.get('level', 10),
        element=spec.get('element', 1), sub_element=spec.get('sub_element', 0),
        character_type=spec.get('character_type', 1),
        max_hp=spec['hp'], current_hp=spec.get('current_hp', spec['hp']),
        attack=spec['atk'], defense=spec['def'], speed=spec['spd'],
        crit_rate=spec.get('crit_rate', 0.0), crit_damage=spec.get('crit_damage', 50.0),
        advantage_damage=spec.get('advantage_damage', 0.0),
        initial_active_point=spec.get('initial_ap', 3),
        initial_passive_point=spec.get('initial_pp', 3),
        # max_ep 必须由技能计算（决定 EP_FULL 优先级）。
        # 若硬编码成 >0 而单位又没有可用 EX 技能，行动轴会反复给它
        # 「EP_FULL 优先回合」，而待机不消耗 EP → 战斗永不终止。
        max_extra_point=spec.get('max_ep', _max_ep_for(spec)),
        current_ap=spec.get('ap', 3), current_pp=spec.get('pp', 3), current_ep=spec.get('ep', 0),
        skills=list(spec.get('skills', [])),
        skill_levels=dict(spec.get('skill_levels', {})),
        skill_cooldowns=dict(spec.get('skill_cooldowns', {})),
    )
    return u


def snapshot(bf):
    """把战场状态压成可比对的字典。"""
    out = {}
    for u in bf.get_all_units():
        buffs = []
        for b in list(u.buffs) + list(u.debuffs):
            buffs.append({
                'type': str(getattr(b, 'effect_type', '')),
                'name': str(getattr(b, 'name', '')),
                'value': round(float(getattr(b, 'value', 0) or 0), 6),
                'duration': int(getattr(b, 'duration', 0) or 0),
                'stacks': int(getattr(b, 'stack_count', 1) or 1),
                'debuff': bool(getattr(b, 'is_debuff', False)),
            })
        buffs.sort(key=lambda x: (x['type'], x['name'], x['value'], x['duration'], x['stacks']))
        out[u.unit_id] = {
            'hp': int(u.current_hp), 'mhp': int(u.max_hp),
            'ap': int(u.current_ap), 'pp': int(u.current_pp), 'ep': int(u.current_ep),
            'alive': bool(u.is_alive),
            'buffs': buffs,
        }
    return out


def run_case(case):
    dl = loader()
    bf = BattlefieldState()
    bf.friend_team = [make_unit(s, Side.ALLY) for s in case['allies']]
    bf.enemy_team = [make_unit(s, Side.ENEMY) for s in case['enemies']]

    if case.get('memory_cards'):
        memories = dl.load_memories()
        cards = []
        for cid in case['memory_cards']:
            info = memories[int(cid)]
            cards.append(MemoryCard(card_id=int(cid), name=info.name,
                                    description=info.description, rarity=info.rarity,
                                    highlights=info.highlights))
        bf.memory_cards = cards

    cfg = BattleConfig(**case.get('config', {}))
    cfg.enable_rdps = False
    ctl = BattleFlowController(bf, cfg, data_loader=dl)

    # 消除唯一随机源：暴击恒不触发
    ctl.damage_service.set_crit_override(lambda ctx: False)

    trace = []
    orig_skill = ctl.skill_service.execute_skill
    orig_act = ctl._execute_unit_action

    def wrapped_skill(caster, skill_id, battlefield, skip_cost=False, defer_crit_triggers=False):
        res = orig_skill(caster, skill_id, battlefield, skip_cost, defer_crit_triggers)
        trace.append({
            'k': 'skill', 'actor': caster.unit_id, 'skill': int(skill_id),
            'ok': bool(res.get('success')),
            'dmg': int(res.get('total_damage') or 0),
        })
        return res

    def wrapped_act(unit, turn):
        orig_act(unit, turn)
        trace.append({
            'k': 'act', 'turn': int(turn),
            'round': int(getattr(bf, 'round_number', 0)),
            'actor': unit.unit_id,
            'state': snapshot(bf),
        })

    ctl.skill_service.execute_skill = wrapped_skill
    ctl._execute_unit_action = wrapped_act

    # 失控护栏：正常战斗 trace 规模在数百条以内。若某场景陷入
    # 「AP=0 仍反复生成 standby 轮」的循环，这里直接中止而不是挂死。
    _MAX_TRACE = 20000

    def _guard(*_a, **_kw):
        if len(trace) > _MAX_TRACE:
            raise RuntimeError('trace 超过 %d 条，疑似行动轴未终止（检查 AP/EP 配置）' % _MAX_TRACE)
    ctl._execute_unit_action = lambda unit, turn: (_guard(), wrapped_act(unit, turn))[1]

    result = ctl.execute_battle()

    return {
        'result': result.get('result'),
        'winner': result.get('winner'),
        'total_turns': int(result.get('total_turns') or 0),
        'trace': trace,
        'final_state': snapshot(bf),
    }


def build_scenarios():
    cs = json.load(open(os.path.join(ROOT, 'data', 'character_skills.json'), encoding='utf-8'))
    chars = json.load(open(os.path.join(ROOT, 'data', 'characters.json'), encoding='utf-8'))
    picks = [cid for cid in sorted(cs) if len(cs[cid]['skill_ids']) >= 3][:3]

    def ally_spec(uid, cid, pos):
        return {
            'unit_id': uid, 'character_id': int(cid), 'position': pos, 'level': 10,
            'hp': 50000, 'atk': 10000, 'def': 5000, 'spd': 500,
            'element': int(chars[cid].get('attribute', 1) or 1),
            'character_type': int(chars[cid].get('character_type', 1) or 1),
            'skills': list(cs[cid]['skill_ids']),
            # 注意：skill_levels 的键必须是 **int**。写成字符串会让引擎
            # 查不到等级（视为未习得），单位于是"无可选技能"反复待机，
            # 整个战斗不终止。
            'skill_levels': {s: 10 for s in cs[cid]['skill_ids']},
        }

    def enemy_spec(uid, pos, **kw):
        spec = {
            'unit_id': uid, 'position': pos, 'level': 10,
            'hp': 40000, 'atk': 8000, 'def': 4000, 'spd': 450,
            'element': 1, 'character_type': 1, 'skills': [],
        }
        spec.update(kw)
        return spec

    return [
        {
            'case_id': '01_basic_1v1',
            'title': '单体攻击最小场景',
            'note': '一个真实角色对木桩，验证 AS 选择、伤害结算、回合推进。',
            'allies': [ally_spec('a0', picks[0], 'ally_left_front')],
            'enemies': [enemy_spec('e0', 'enemy_left_front')],
            'config': {'max_turns': 5},
        },
        {
            'case_id': '02_team_3v3',
            'title': '三人队伍对三人队伍',
            'note': '验证行动轴排序、多单位技能交互、群体目标选取。',
            'allies': [ally_spec('a0', picks[0], 'ally_left_front'),
                       ally_spec('a1', picks[1], 'ally_center_front'),
                       ally_spec('a2', picks[2], 'ally_right_front')],
            'enemies': [enemy_spec('e0', 'enemy_left_front'),
                        enemy_spec('e1', 'enemy_center_front'),
                        enemy_spec('e2', 'enemy_right_front')],
            'config': {'max_turns': 6},
        },
        {
            'case_id': '03_low_hp_enemy',
            'title': '低血量敌人（击杀与目标切换）',
            'note': '敌人 HP 很低，验证击杀判定、目标重选、后续行动。',
            'allies': [ally_spec('a0', picks[0], 'ally_left_front')],
            'enemies': [enemy_spec('e0', 'enemy_left_front', hp=3000, current_hp=3000),
                        enemy_spec('e1', 'enemy_center_back', hp=9000, current_hp=9000)],
            'config': {'max_turns': 5},
        },
        {
            'case_id': '04_element_advantage',
            'title': '属性克制（火 vs 风）',
            'note': 'element=1(火) 攻击 element=3(风)，验证克制加成进入伤害公式。',
            'allies': [dict(ally_spec('a0', picks[0], 'ally_left_front'), element=1)],
            'enemies': [enemy_spec('e0', 'enemy_left_front', element=3)],
            'config': {'max_turns': 4},
        },
        {
            'case_id': '05_high_speed_burst',
            'title': '高速度抢先手',
            'note': '我方速度远高于敌方，验证行动轴按速度排序。',
            'allies': [dict(ally_spec('a0', picks[0], 'ally_left_front'), spd=1200)],
            'enemies': [enemy_spec('e0', 'enemy_left_front', spd=200)],
            'config': {'max_turns': 4},
        },
        {
            'case_id': '06_memory_card',
            'title': '带回忆卡的战斗',
            'note': '战斗开始施加回忆卡效果，验证 battle_start 触发与 buff 生效。',
            'allies': [ally_spec('a0', picks[0], 'ally_left_front')],
            'enemies': [enemy_spec('e0', 'enemy_left_front')],
            'memory_cards': [10001],
            'config': {'max_turns': 4},
        },
        {
            'case_id': '07_resource_starved',
            'title': '资源受限（PP 而非 AP 驱动）',
            'note': 'AP=2 只能放低消耗技能，验证资源扣除与技能可用性判断。'
                    '注意：本仓库的行动轴在 AP=0 时仍会反复生成 standby 轮次，'
                    '因此这里不给 AP=0（会不终止）。',
            'allies': [dict(ally_spec('a0', picks[0], 'ally_left_front'), ap=2, initial_ap=2)],
            'enemies': [enemy_spec('e0', 'enemy_left_front')],
            'config': {'max_turns': 4},
        },
        {
            'case_id': '08_long_battle',
            'title': '多回合持久战',
            'note': '双方血厚，跑满 10 回合，验证冷却递减、buff 到期、回合资源恢复。',
            'allies': [ally_spec('a0', picks[0], 'ally_left_front'),
                       ally_spec('a1', picks[1], 'ally_center_back')],
            'enemies': [enemy_spec('e0', 'enemy_left_front', hp=200000, current_hp=200000),
                        enemy_spec('e1', 'enemy_center_back', hp=200000, current_hp=200000)],
            'config': {'max_turns': 10},
        },
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='')
    args = ap.parse_args()

    out_dir = os.path.join(ROOT, 'specs', 'golden')
    os.makedirs(out_dir, exist_ok=True)

    index = []
    for case in build_scenarios():
        if args.only and args.only not in case['case_id']:
            continue
        try:
            expected = run_case(case)
        except Exception as e:  # noqa: BLE001
            print('SKIP %-24s %s: %s' % (case['case_id'], type(e).__name__, e))
            continue
        doc = dict(case)
        doc['expected'] = expected
        path = os.path.join(out_dir, case['case_id'] + '.json')
        with open(path, 'w', encoding='utf-8', newline='') as f:
            json.dump(doc, f, ensure_ascii=False, indent=1, sort_keys=False)
            f.write('\n')
        index.append({
            'case_id': case['case_id'],
            'title': case['title'],
            'file': case['case_id'] + '.json',
            'trace_len': len(expected['trace']),
            'result': expected['result'],
            'winner': expected['winner'],
            'total_turns': expected['total_turns'],
        })
        print('OK   %-24s trace=%d result=%s/%s turns=%d' % (
            case['case_id'], len(expected['trace']),
            expected['result'], expected['winner'], expected['total_turns']))

    with open(os.path.join(out_dir, 'index.json'), 'w', encoding='utf-8', newline='') as f:
        json.dump({'cases': index}, f, ensure_ascii=False, indent=1)
        f.write('\n')
    print('wrote %d cases to specs/golden/' % len(index))


if __name__ == '__main__':
    main()
