# MGG 战斗模拟器 — 测试套件交付包

这是 `MGGBattleSimulation`（Muv-Luv Girls Garden 战斗模拟器，Python 实现）的**完整测试套件**，
连同参考实现、战斗数据、以及一套**语言无关的黄金用例**一起打包，
交付给负责把战斗逻辑改写成 C 的开发者。

---

## 1. 这个东西用来干什么

你的任务是把 Python 的战斗逻辑移植成 C。移植的正确性不能靠"看起来对"，要靠**对照**。
这个包里给你三层对照基准，从强到弱：

| 层 | 是什么 | 怎么用 | 适合什么时候用 |
|---|---|---|---|
| **L1 黄金用例** | `specs/golden/*.json`：8 个完整战斗场景的输入 + **逐条行动轨迹** | 你的 C 实现跑同样的输入，产出同构 JSON，用 `tools/check_result.py` 比对 | 每天跑，回归最快；不依赖 Python |
| **L2 单元/集成测试** | `tests/unit/`、`tests/integration/`：把每个战斗机制钉死的可执行规格 | 当**规格文档**读；C 侧为每条写等价断言 | 实现某个模块时逐条对照 |
| **L3 回归测试** | `tests/regression/`：针对历史 bug 的护栏 | 当"这些坑必须不重犯"的清单读 | 自查实现有没有踩回旧坑 |

**建议工作流**：先把 L1 跑通（能整体对上轨迹），再用 L2 逐个机制抠细节，最后用 L3 做体检。

---

## 2. 三条命令上手

```bash
# 1) 装依赖（Python 3.10+）
pip install -r requirements.txt

# 2) 跑全量测试，确认参考实现本身是绿的
pytest tests/ -q -n 4
#    期望：7178 passed（约 5-6 分钟）

# 3) 跑黄金用例，看轨迹长什么样
python tools/gen_golden.py --only 01_basic
python tools/check_result.py specs/golden/ --list
```

C 侧的比对：

```bash
# 你的 C 实现跑完某个场景，输出 <case_id>.actual.json，然后：
python tools/check_result.py specs/golden/01_basic_1v1.json out/01_basic_1v1.actual.json
#   PASS 01_basic_1v1
#   1/1 通过
```

> 并行参数说明：**务必用 `-n 4`，不要用 `-n auto`**。
> 16 核机器上 `-n auto` 会把 16 个 worker 各自加载全量数据（每个 2-7 GB），内存直接爆掉。

---

## 3. 包里有什么

```
MGGBattleSimulation_test_suite/
├── README.md                  ← 你在这里
├── pytest.ini                 测试配置（并行、命名约定）
├── requirements.txt           依赖
│
├── docs/                      文档（先读 01/05）
│   ├── 01_coverage.md         测试覆盖范围：测了什么、没测什么
│   ├── 02_test_structure.md   测试用例结构：目录分层、命名、夹具 API
│   ├── 03_write_tests.md      怎么写测试：范例、断言风格、陷阱清单
│   ├── 04_run_tests.md        怎么跑测试：环境、筛选、并行、排错
│   ├── 05_c_port_checklist.md C 改造核对清单（**最重要**）
│   └── 06_golden_vectors.md   黄金用例格式与使用方法
│
├── specs/golden/              黄金用例（输入 + 期望轨迹）
│   ├── index.json             用例索引
│   └── 0*.json                每个场景一个文件
│
├── tests/                     完整测试套件（409 个文件）
│   ├── unit/                  引擎单元能力（27 文件 / 821 用例）
│   ├── integration/           跨服务协作（7 文件 / 156 用例）
│   ├── regression/            历史 bug 回归（199 文件 / 1897 用例）
│   ├── helpers/               测试夹具（BattleBuilder）
│   ├── memory_card_harness.py 回忆卡测试夹具
│   └── test_*.py              角色/系统级功能测试
│
├── src/                       参考实现（Python，98 个文件）
├── gui/                       图形界面（与战斗逻辑无关，仅少量测试依赖）
├── data/                      战斗数据（JSON，C 实现同样要读这些）
│
└── tools/
    ├── gen_golden.py          生成黄金用例（参考实现侧）
    ├── check_result.py        比对 C 实现输出与黄金用例
    └── run_tests.py           批量跑测试的便捷脚本
```

> `data/` 只包含顶层 JSON（约 25 MB）。原始仓库里的 `data/images/`（卡图）和
> `data/battle_logs/`（实战抓包，168 MB）与战斗逻辑无关，已剔除。

---

## 4. 测试规模

| 指标 | 数值 |
|---|---|
| 测试文件 | 409 个 `.py`（其中 403 个含用例） |
| 测试函数 | 6848 |
| 测试代码量 | 179,262 行 |
| pytest 收集到的用例 | 7178（含参数化与 subTest） |
| 全量运行时间（`-n 4`，16 核） | 约 5 分 20 秒 |
| 当前状态 | **7178 passed, 0 failed** |

按目录：

| 目录 | 文件 | 测试函数 | 定位 |
|---|---|---|---|
| `tests/`（顶层） | 175 | 3974 | 角色技能实现、系统级功能 |
| `tests/regression/` | 199 | 1897 | 历史 bug 护栏 |
| `tests/unit/` | 27 | 821 | 引擎单元能力 |
| `tests/integration/` | 7 | 156 | 跨服务协作 |

其中**与战斗逻辑直接相关**的是 6568 条（95.9%）；GUI、数据导入、发布脚本等 280 条（4.1%）与战斗无关。
必测基线 = 三层引擎契约（unit + integration + regression = 2874 条）+ 角色技能（2888 条）。
详细拆分见 `docs/01_coverage.md`。

---

## 5. 建议的阅读顺序

1. **`docs/05_c_port_checklist.md`** — 直接告诉你按什么顺序移植、每步怎么验。
2. **`docs/01_coverage.md`** — 搞清楚哪些测试与战斗逻辑相关、哪些可以直接忽略
   （GUI、数据导入管线、发布脚本等与战斗无关，约占相当比例）。
3. **`docs/06_golden_vectors.md`** — 学会用黄金用例做日常回归。
4. **`docs/02_test_structure.md`** — 需要读具体测试时，先了解它的组织方式。
5. **`docs/03_write_tests.md`** — 你要给 C 侧补测试时再看。

---

## 6. 重要约定与陷阱（先记住这几条，能省很多时间）

1. **属性名写错不会报错，会静默返回 0。**
   Python 侧的 `_calculate_final_stat(unit, stat_name)` 对不认识的 `stat_name`
   会**回退到防御力**并返回 0。C 侧如果照抄这种"宽容"行为，会让错误的属性名
   一片安静地算出 0。建议 C 侧遇到未知属性直接报错。

2. **会心率不走通用属性通道。**
   必须用 `_calculate_crit_rate()`（返回 0.01 表示 1%），不能用最终属性函数。

3. **暴击是唯一的随机源。**
   核心战斗逻辑（`src/combat_v2/`）里没有其它随机数，也没有时间依赖。
   暴击通过 `DamageService.set_crit_override()` 可完全接管。
   **黄金用例统一把暴击覆盖为恒不触发**，所以轨迹可复现。
   你的 C 实现只要同样把暴击判定替换成"恒 false"，就能逐字段对上。

4. **数据文件行尾是 LF。**
   `data/*.json` 的基线是 LF。写入时若用 Windows 默认转换会刷成 CRLF，
   既污染 diff，也会让依赖文件内容的测试假失败。C 侧请按字节读，不要做行尾转换。

5. **`DataLoader` 是全局单例，缓存对象会被测试直接修改。**
   Python 侧测试需要 `deepcopy` 才能隔离。C 侧没有这个问题，但看测试时要知道：
   某些测试里改对象是**故意的**。

---

## 7. 已知的边界

- 本包是**快照**：打包时的参考实现状态。Python 侧后续改动不会同步过来。
- 黄金用例只覆盖 8 个场景，是**抽样基线**，不是穷举。
  真正的规格在 `tests/` 里那 6848 个用例中。
- 部分测试依赖 `gui/`（21 个文件），与战斗逻辑无关；若你只关心战斗，可以排除它们。
- `tests/regression/test_reg_build_integrity_label.py` 依赖 Windows 的目录完整性标签，
  在非 Windows 环境会跳过或失败，与本任务无关。

---

## 8. 打包信息

- 源仓库：`MGGBattleSimulation`（分支 `master`）
- 打包时全量测试状态：7178 passed, 0 failed（`-n 4`，约 321 秒）
- 战斗数据规模：角色 106、技能 2202、回忆卡 183、回忆卡效果 296 条

详细清单见 `MANIFEST.md`。