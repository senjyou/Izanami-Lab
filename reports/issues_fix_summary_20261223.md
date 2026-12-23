# issues 问题修复实施记录

> 日期：2026-12-23  
> 依据：用户对 [只读审查报告](</F:/MGG/muv_luv_girlsgardenx_cl/MGGBattleSimulation/reports/issues_audit_20261223.md>) 的裁定  
> 代码工作区：`F:\MGG\muv_luv_girlsgardenx_cl\MGGBattleSimulation`

## 1. 用户裁定与实际处理范围

| 组别 | 用户裁定 | 本次处理 |
|---|---|---|
| A 组 23 项 | 全部修复 | 22 项落代码修复；VP14 复核为“展示顺序已正确、内部遍历不应改”，不把内部顺序错误地当伤害排序（见下） |
| 06 · 130034 | 无特殊“实际代受才付费”机制；所有 PS 按通用规则，发动后按技能配置扣 PP，与谁受击无关 | 当前实现已符合，无需改产品逻辑；新增真实战斗回归锁定该通用规则 |
| 08 · 补扣 1 点盾/等额保护 | 之前实机证实过的机制，无需修改 | 保持原实现与相关数据不变 |
| VP04 · 230359 | 层一直挂着，仅在 HP 条件满足时减伤 | 已修复为条件参与伤害乘区；层不删除、不改挂层时点 |
| VP11 · 首被动同速顺序 | 不修改，缺证据链 | 未改 |
| C 组 10 项 | 以同版说明文字为准，全部修复 | 10 项全部实现并验证核心行为 |

问题包的 37 项只是编号，不代表 37 个互不相关的独立根因。本次没有回退前序“第二期复合战术演习”的未提交工作。

## 2. A/B 已确认项的修复

### 2.1 伤害、护盾、状态消耗

| 项 | 修改 |
|---|---|
| 01 220295 | `damage_service.py`：直接伤害路径识别“单属性→仅克制防守副属性、无其他有利加成”时使用 1.15，并以 23/20 做精确整数分支；双属性、主克制、中性、额外加成保持原行为。53959/53960/53961 → 62052/62054/62055。 |
| 03 130126 | `skill_service.py`：`attack_limited` 消耗前检查 debuff 的 `damage_element`；纯物理命中不再扣 EN 易伤层，EN 命中照常增伤并扣一次。 |
| 04 55% 分伤 | `skill_service.py` 无盾单段 outgoing 转移：转移额与原目标余伤各自向下取整。59169 → [26626,32542]；65904 → [29656,36247]；60000 → [27000,33000]。 |
| 07 120117 | 一次性无效化按“一次技能攻击”计次：新增显式数据 opt-in `consume_once_per_skill` 和技能级集合；同一技能的多个伤害block共享一次消耗，技能结束才移除耗尽层。其他阈值型 `dmg_invulnerable` 保持逐hit规则，未误伤旧测试。220390 两段后剩1次，下一发220102才移除。 |
| 09 230224反伤 | `skill_service.py` 反射伤害先走普通盾吸收，剩余才扣HP；返回/计分记录同步拆分盾吸收与HP伤。仅普通盾池，带特殊生命周期的盾不猜规则。 |
| VP10 130126联动 | EN盾实际吸收后若池归零，清除该次付与的 Shield，并仅按 `source_skill_id+source_unit_id` 清除配对的 StatusAttack/atk_up；留1盾或其他来源加攻保留。 |
| VP16 230011 | ①数据 `global_condition.inclusive=true`，skill/trigger两侧阈值均支持含等号，并从 `pct` 读50；②`value=None,value_tag="shield",flags.one_hit_en_pool=true`，Lv1=51,446、Lv10/15=154,338；③EN单层一击盾在首次实际吸收后清余量/移除，实测行为支持的一击即消。 |
| VP04 230359 | `damage_service.py` 仅在持有者当前 HP≤有效最大HP的50%时把该减伤计入；满血/略高于半血乘区为1.0，正好半血及以下0.7；层本身始终存在。满血后来回血恢复不再减伤。 |

### 2.2 治疗、死亡、索敌与代受

| 项 | 修改 |
|---|---|
| 02 120117援护对象 | `target_service.py`：正前席为空时回退到存活的同阵营前排，用 `_NEAREST_ALLY_MAP` 选最近，再以unit_id稳定破平；实机右后施放、右前空，保护落中前，放回右前则落右前。 |
| VP05 120021 | `skill_service.py`：`lowest_hp_row_only` 仅当本技能前序block确实直疗了anchor时排除该直疗对象；120021/220097的“他の味方”不重复挂HoT，孤列不回退全体。120016等纯HoT技能仍覆盖整行/列，未误改。 |
| VP08 阵亡与HoT | `status_service.py`：`apply_regen` 对 `not is_alive` 或HP≤0直接返回；`battle_flow_controller.py` 行动入口跳过已死排队者；DoT死亡收尾清自身可清除状态（保留不可解除/回忆卡层，随后仍走原复活钩子）；实机炎上致死后 Conflagration、HoT移除且无回血。 |
| VP09 / R6 代受追击 | `battle_flow_controller.py`：AS主结算后不再立刻清 cover/guard，同一行动内 post-AS 追击沿用已付费代受；行动结束统一清理。外围单次PS清理点不变。 |
| VP15 220333代受锚点 | `skill_service.py` 的 `is_true_aoe` 只比较“本次攻击实际涉及的排”中的存活友方，不再把未受击后排算进全体；存活后排不再把右前从代受左前改成中前。 |
| VP17 230012反应治疗 | `skill_service.py` 实际受击者全阵亡时不再保留默认目标继续治疗；`trigger_service.py` 在实际受击友方全死且该PS仅含 `primary_target` 的治疗/净化时直接不产生动作，不扣PP。存活受击友方/无护卫对照仍按原逻辑。 |
| VP01 220241最远 | `target_service.py` 修正敌方右后座位的镜像最远优先级；`skill_service.py` 为该技能显式加 `furthest_seat_priority` 并使用统一座位最远键。原右侧B右后→A左前的错误改为 A右后。其他依赖原最远距离键的技能保持原读数，避免无证据扩大影响。 |

### 2.3 触发、资源、输出顺序

| 项 | 修改 |
|---|---|
| VP06 炎上致死奖励 | `battle_flow_controller.py`：DoT致死仍通知死亡、清理付与者、走复活钩子，但不再把DoT付与者当成“直接击杀者”派发 PAWN_KILLED/PAWN_ANY_KILL 奖励；直接技能击杀路径保留。 |
| VP07 230248本人击杀 | `trigger_service.py`：`on_pawn_killed` 映射到 PAWN_KILLED，与 on_kill 同语义且要求同owner；真实战斗入口 220240击杀后230248 可发动并按配置 PP4→3。只修触发，不额外补AP。 |
| VP14 220172直接受击输出 | 复核确认 `battle_flow_controller._narrative_ordered_targets` 已在叙事日志层按 (行,列) 排成 LF,CF,RF,CB,RB，与实机两次一致；既有 `test_reg_gando_chorai_cover_primary` 还依赖 `effects_applied.targets` 内部首项为实际承伤者。试改返回记录顺序会破坏该真实回归，已回退。因此本项不改内部遍历/返回顺序，保留“内部结算按距离、UI/叙事按行序”的既有裁定。 |
| VP12 120039闪避后给盾 | `skill_service.py` 技能入口给全体buff ID拍快照，block条件 `target_has_buff` 读技能开始时的状态，不再因block1消耗Evade而误判。无buff对照不加盾。 |
| VP17的附加动态过滤 | 见上表，`trigger_service.py` 新增加 `AFTER_ALLY_ATTACKED` 的“全部实际承伤者阵亡→不发动仅治疗型PS”判定。 |
| R7 230349补刀后防守名额 | `skill_service.py` 每次新的攻击触发窗口临时取得独立 simultaneous_limit 名额，结束后恢复外层；同一次攻击的多个时点仍共享互斥。追击230349不再阻止下一攻击的230037替中前挡130153。 |
| R8 追击自保通知对象 | `skill_service.py` 当受击/追击PS的真实伤害目标来自 `_primary_target` 且与本次`targets`一致时，before攻击通知使用真实目标，不用预扫描最近候选；被攻击的右前持130185才会付费，未被打的后左不再误扣。 |
| T043 130043额外EP | `target_service.py` 的 `get_nearest_ally` 改用同阵营 `_NEAREST_ALLY_MAP`，不再误用只有敌方座位的 `_NEAREST_PRIORITY_MAP`。固定名单下正确选最近友方，反转输入名单不漂移；Lv10仍无额外EP。 |
| 05 开场最大HP | `battle_flow_controller.py` 对固定值永续 StatusMaxHp回忆卡同步提高 `max_hp` 与 `current_hp`，同时保留 memory BuffState 作记录；`unit_state.py` 新增 `max_hp_applied_to_base`，`damage_service.py` 动态汇总跳过已落账层，防重复；重复来源跳过。400055(30026)/30032 均500000→500300，空卡不变。 |
| 06 130034通用PP | 无产品改动。当前通用PS付费已按技能resource_cost扣PP，自受击/实际代受/纯效果均不享豁免；新增三个真实入口测试验证。 |

## 3. C 组按同版文字实现（10/10）

| 项 | 落实行为与位置 |
|---|---|
| 10 220356 | 新索敌类型 `enemy_row_highest_def`；按含buff/debuff的有效防御从高到低、稳定排序并保留ステルス重定向，取最高防敌人所在横排；`TargetService.damage_service` 由controller接线。防2000在左前/中后互换，分别命中所在一排。 |
| 11 230381 | `_apply_remove_shield` 读取 `target_identifier=trigger_attacker`，只清实际来袭者所有盾值/Buff；来袭者CB时CB清0、LF保留5000，不再清最近者。来源失效时不误清他人。 |
| 12 220462 | `enemy_column_highest_hp_ratio` 在本技能显式 `en_priority` 下，同HP比例优先 `character_type==2` 的EN敌人，随后展开其纵列；不同血比仍以HP比例为第一键，不改伤害属性。EN在CB时选CB所在列。 |
| 13 220357 | per-target HP scaling 支持 `hp_scaling.inverse`：每个目标取自己受击前HP比例，`bonus=max_bonus_pct*(1-HP比例)`线性、每目标独立、上限100%；Lv1满血扣16188、半血扣24282，另一满血目标不受半血目标影响。 |
| K110024 / K210019 | 重写为与同文已修族210027同构：回复自身已损HP30%（不是威力×ATK的对敌heal），自身速度+150一行动，自增伤实际给自身（110024 Lv11+，210019 Lv5+，DealtDamage25）。零值tag错误回退加守卫，未影响非零旧回退解析。 |
| K130204 | 从无条件on_battle_start改为 `on_debuff_applied` + `condition_list(all)`：`target_is_ally(exclude_self)+actor_is_enemy`；trigger_service新增actor_is_enemy。效果改为解2个实际受到减益、给该友方实际攻击力40%的盾（不再双倍）、2次EN攻击最快敌并降速、伤害按cure%均分给持有「祝福」的友方。`_apply_split_heal_by_damage` 支持 `flags.target_status_name`，只分给命名状态持有者，空池不分给其他人。自方给自方上debuff/自身仅受击不触发、不扣PP。 |
| K220210 | 删除对敌治疗；对最近敌人 `add_status` 炎上5行动，快照法攻×30%（Lv1 15000），自身回复ATK×15%=7500。 |
| K220325 | 改为真实3HIT（总伤害59880示例）、自身按实际伤害×cure50%吸血且只回自身、目标致死保持死亡不救活、击杀给自身「三张牌」buff(value2,duration1)。沿同文已修120125/220389结构。 |
| K230120 | 数据加 `self_has_mark:ストイック`门槛；`trigger_attacker`预填与直接路径都按 `target_count=2` 扩展为攻击者+最近其他存活敌人、去重，不足不少打也不重复同一人。三敌时攻击者与最近第二敌各扣39920，一敌只一次；无ストイック不扣PP/不反击；被动受击不发保持。 |

### 数据/解析层改动

- `data/skill_effects_hybrid.json`：重写 K 组六条，更新 220356/220462/220357 的 C 组语义，补 120117 的 `consume_once_per_skill`、220241 的 `furthest_seat_priority`、230011 的阈值的等级tag/含等号/一击EN盾标记。已保留前序复合演习的所有条目。
- `src/combat_v2/skill_data_resolver.py`：仅11行保守守卫，阻止零值 `dmg/atk/def/spd/crit/crt` 被错误套作零值heal/shield的tag来源；全量解析快照对比，除目标六条外仅120198 Lv1/5/10及220206 Lv1的无效治疗value 0→None（实际治疗量仍0），其余解析不变。

## 4. 验证

### 4.1 问题包读数

最终 `verify.py "<repo>" --jobs 2`：`Total 37 | same 4 | changed 33 | unavailable 0`。

- **33 项 CHANGED**：所有实际改变行为的授权修复项已偏离旧错误行为。
- **仅剩4项 MATCH**：`06`（当前已是通用PP，外部探针本来符合）、`08`（补扣机制保留）、`VP11`（缺实机证据链）、`VP14`（问题包量的是内部返回顺序，不是叙事/UI顺序；叙事已正确且内部不应改，详见上表）。
- 特别说明：内置 `K230120` 探针的 with_stoic 是 timing_type=1 的临时状态，在敌人技能结束时已被清掉，所以不能以它判断门槛；使用 durable timing_type=4 的正负控实测：无状态 PP4/无伤/不触发；有状态 PP4→3、使用1次、两名敌人各损39920（不同对象）；一敌只一伤；timing1在结束时已消失为无状态负控。
- 130204正向实测（自写 `_analysis/c_k_probe_130204.py`，用真实敌方减益触发）：HOLDER PP4→3、使用1次；被减益目标3个debuff→剩1个；该目标得Shield21624（40%×54060，不是双份）；最快敌损53960并获StatusSpeed70/1行动，另一敌不变；祝福池中伤者回26980，满血祝福者回0，无祝福者回0；仅自身受减益不触发、不扣PP。

### 4.2 新增回归测试

- `tests/regression/test_issue_damage_fixes.py`：14 passed（01、VP04，含反向验证曾证实旧实现失败）。
- `tests/regression/test_issue_trigger_fixes.py`：11 passed（VP07、VP16阈值/等号/严格边界及其他trigger回归）。
- `tests/regression/test_issue_fix_audit_core.py`：18 passed（04/03/07/VP12/VP05/VP16/VP08/C10-13/130034通用PP，以及230359由独立用例覆盖）。
- 以上新增合计 **43 passed**。旧测试更新：`test_actor_109301.py` 的5个120021用例由“直疗对象也挂HoT”的旧断言改为“直疗对象不重复、同列另一友机获得HoT”；纯HoT的120016等旧期望保持通过。`_analysis/p5_patch_F0a.json` 参考补丁中220356、220357同步为本次已确认语义，避免参考快照落后。

### 4.3 全量回归

最终工作树全量：`python -m pytest tests/ -q --tb=short --basetemp=.pt_issue3`  
结果：**`1 failed, 7250 passed, 5 skipped, 2639 subtests passed in 1421.87s`**。

- 唯一失败 `tests/test_import_luts.py::TestLutFiles::test_build_luts_check_mode_passes` 是本次工作开始前就存在的基线：`data/character_skill_master.json` 比 `split_data/CharacterSkillMaster.json` 少10条新角色映射。本次未改LUT或CharacterSkillMaster，与 issues 修复无关。
- 另做了 `tests/unit tests/integration`：985 passed；定向回归最终：134 passed（包含新增43项及受影响的旧测试）。
- 中间版本的全量曾暴露与旧断言冲突，已逐项处理：旧120021用例“直疗对象也重复HoT”改为排除；纯HoT120016等不排除；逐hit阈值保护保留，仅120117显式opt-in；VP14试排 `effects_applied.targets` 被证明会破坏后续反应PS依赖的真实回归，已回退，保留叙事层排序。最终全量没有 issues 相关的失败。

## 5. 兼容性与注意事项

- 前序“第二期复合战术演习”的源码/数据改动全程保留；在其上增量修改并复跑其相关回归。
- `tests/`、`reports/`、`_analysis/` 等受仓库现有 `.gitignore`规则影响，新测试/报告/参考补丁修改不会自动出现在普通 `git status`；产品源码和数据修改在工作树中。
- 未执行git提交、推送、版本发布。
- C 组按用户指示以同版文字为准；不是另行完成了客户端实机验证。VP16精确50%等边界按数据语义/文字实现，并在代码中用显式数据开关，未把未证规则推广到其他技能。
- 失败历史：首次全量曾出现16个与旧断言/旧参考快照相关的差异（旧HoT重复期望、旧逐hit保护、F0a快照落后、死亡清理静态位置），均已通过收窄实现到证据范围、更新过时测试断言、同步参考快照解决；不是放宽产品功能。
