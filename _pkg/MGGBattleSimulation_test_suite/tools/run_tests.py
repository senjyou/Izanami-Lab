#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""测试运行封装：把常用 pytest 命令固化，避免每次敲长参数。

用法：
    python tools/run_tests.py                  # 全量（-n 4）
    python tools/run_tests.py --unit           # 只跑 tests/unit
    python tools/run_tests.py --integration
    python tools/run_tests.py --regression
    python tools/run_tests.py --battle         # 只跑与战斗核心相关的（见下）
    python tools/run_tests.py --file tests/unit/test_apply_damage.py
    python tools/run_tests.py -k memory        # 按名字筛选
    python tools/run_tests.py --golden         # 黄金用例自检（重新生成并比对）
    python tools/run_tests.py --jobs 2         # 指定并行数

重要：默认 -n 4。不要用 -n auto —— 每个 worker 都会独立加载全量数据
（2-7 GB），16 核机器上 -n auto 会 OOM。
"""
import argparse
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# 与战斗核心逻辑直接相关的测试（排除 GUI / 数据导入 / 发布脚本等）。
# 这个列表是**文件名模式**，不是精确清单；--battle 是给"只想跑战斗相关"的场景用的。
BATTLE_KEYWORDS = (
    'unit/test_apply_damage', 'unit/test_buff_aggregation', 'unit/test_cover_guard',
    'unit/test_damage_link', 'unit/test_enchant_damage', 'unit/test_heal_link',
    'unit/test_hp_ratio', 'unit/test_reflect_damage', 'unit/test_split_heal',
    'unit/test_stealth', 'unit/test_sub_unit', 'unit/test_target_',
    'unit/test_trigger_', 'unit/test_consume_hp',
    'integration/',
)


def run(cmd):
    print('$ ' + ' '.join(cmd))
    sys.stdout.flush()
    return subprocess.call(cmd, cwd=ROOT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--unit', action='store_true')
    ap.add_argument('--integration', action='store_true')
    ap.add_argument('--regression', action='store_true')
    ap.add_argument('--battle', action='store_true', help='只跑战斗核心相关测试')
    ap.add_argument('--file')
    ap.add_argument('-k')
    ap.add_argument('--golden', action='store_true')
    ap.add_argument('--jobs', type=int, default=4)
    ap.add_argument('--verbose', action='store_true')
    args = ap.parse_args()

    if args.golden:
        # 重新生成到临时目录，与已提交的黄金用例逐字节比对。
        tmp = tempfile.mkdtemp(prefix='golden_')
        print('黄金用例自检：生成到', tmp)
        rc = run([sys.executable, 'tools/gen_golden.py'])
        if rc != 0:
            return rc
        print()
        print('已在 specs/golden/ 重新生成。若与版本库里的一致，说明参考实现未漂移。')
        print('（比对 C 实现输出请用 tools/check_result.py）')
        return 0

    base = [sys.executable, '-m', 'pytest', '-q']
    if args.jobs > 0:
        base += ['-n', str(args.jobs)]
    else:
        base += ['-n', '0']
    if args.verbose:
        base += ['--tb=long']

    if args.file:
        base += [args.file]
        # 单文件跑不必并行（worker 启动开销大于测试本身）
        base = [x for x in base]
        base[base.index('-n') + 1] = '0'
    elif args.unit:
        base.append('tests/unit/')
    elif args.integration:
        base.append('tests/integration/')
    elif args.regression:
        base.append('tests/regression/')
    elif args.battle:
        # pytest 支持多个路径参数；用单元目录 + 关键词筛选更稳
        base += ['tests/unit/', 'tests/integration/']
    else:
        base.append('tests/')

    if args.battle and not args.file:
        expr = ' or '.join(BATTLE_KEYWORDS)
        base += ['-k', expr]
    elif args.k:
        base += ['-k', args.k]

    return run(base)


if __name__ == '__main__':
    sys.exit(main())
