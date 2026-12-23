#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""黄金用例比对器。

用法：
    python tools/check_result.py specs/golden/01_basic_1v1.json my_c_impl_output.json
    python tools/check_result.py specs/golden/            # 批量：同目录下 *.expected.json 与 *.actual.json
    python tools/check_result.py specs/golden/ --list     # 只列出用例

被比对文件（actual）的格式必须与 golden 文件里的 "expected" 字段同构：

    {
      "result": "FINISHED" | "TIMEOUT",
      "winner": "FRIEND" | "ENEMY" | null,
      "total_turns": 3,
      "trace": [ {"k":"skill", "actor":"a0", "skill":120007, "ok":true, "dmg":1234},
                 {"k":"act", "turn":1, "round":1, "actor":"a0", "state":{...}} ],
      "final_state": { "<unit_id>": {"hp":..,"mhp":..,"ap":..,"pp":..,"ep":..,"alive":..,"buffs":[...]} }
    }

比对规则：
  * 整数字段严格相等；
  * 浮点（buff value）按 --tol 容差比较，默认 1e-6；
  * trace 的**顺序与长度**必须完全一致（顺序即行动顺序，是最重要的语义之一）；
  * state 字典必须键集合一致，值逐一比较。

退出码：0 = 全部一致；1 = 存在差异；2 = 用法/文件错误。
"""
import argparse
import json
import os
import sys


def load(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def cmp_value(a, b, tol, path, diffs, limit=20):
    """递归比较，收集前 limit 条差异。"""
    if len(diffs) >= limit:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        ka, kb = set(a), set(b)
        if ka != kb:
            diffs.append('%s: 键集合不同 缺少=%s 多出=%s' % (path, sorted(ka - kb), sorted(kb - ka)))
        for k in sorted(ka & kb):
            cmp_value(a[k], b[k], tol, '%s.%s' % (path, k), diffs, limit)
        return
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            diffs.append('%s: 长度不同 expected=%d actual=%d' % (path, len(a), len(b)))
        for i in range(min(len(a), len(b))):
            cmp_value(a[i], b[i], tol, '%s[%d]' % (path, i), diffs, limit)
        return
    if isinstance(a, bool) or isinstance(b, bool):
        if a != b:
            diffs.append('%s: expected=%r actual=%r' % (path, a, b))
        return
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if abs(float(a) - float(b)) > tol:
            diffs.append('%s: expected=%r actual=%r (差 %r)' % (path, a, b, float(b) - float(a)))
        return
    if a != b:
        diffs.append('%s: expected=%r actual=%r' % (path, a, b))


def compare(golden, actual, tol):
    diffs = []
    cmp_value(golden['expected'], actual, tol, 'expected', diffs, limit=30)
    return diffs


def find_cases(target):
    if os.path.isfile(target):
        return [target]
    out = []
    for name in sorted(os.listdir(target)):
        if name.endswith('.json') and name != 'index.json':
            out.append(os.path.join(target, name))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('golden')
    ap.add_argument('actual', nargs='?')
    ap.add_argument('--tol', type=float, default=1e-6)
    ap.add_argument('--list', action='store_true')
    args = ap.parse_args()

    cases = find_cases(args.golden)
    if args.list:
        for c in cases:
            doc = load(c)
            print('%-26s %s' % (doc.get('case_id', os.path.basename(c)), doc.get('title', '')))
        return 0

    if not args.actual:
        ap.error('缺少 actual 结果文件')

    if os.path.isdir(args.actual):
        pairs = []
        for c in cases:
            cid = os.path.splitext(os.path.basename(c))[0]
            cand = os.path.join(args.actual, cid + '.actual.json')
            if os.path.exists(cand):
                pairs.append((c, cand))
    else:
        pairs = [(cases[0], args.actual)]

    if not pairs:
        print('没有可比对的 (golden, actual) 组合', file=sys.stderr)
        return 2

    failed = 0
    for gpath, apath in pairs:
        doc = load(gpath)
        cid = doc.get('case_id', os.path.basename(gpath))
        got = load(apath)
        diffs = compare(doc, got, args.tol)
        if diffs:
            failed += 1
            print('FAIL %s  (%d 处差异)' % (cid, len(diffs)))
            for d in diffs:
                print('   ' + d)
        else:
            print('PASS %s' % cid)

    print()
    print('%d/%d 通过' % (len(pairs) - failed, len(pairs)))
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
