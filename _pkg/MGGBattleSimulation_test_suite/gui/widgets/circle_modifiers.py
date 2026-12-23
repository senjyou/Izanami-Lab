# -*- coding: utf-8 -*-
"""对抗压制战 v2 GUI 组件：威胁度面板 / 作戦バフ面板 / PT 预估卡片。

三个组件都只负责「选择状态 + 显示」，不参与战斗逻辑。
选择结果通过 get_selections() 取出，交给 controller。
"""

import tkinter as tk
from tkinter import ttk

from src.circle_battle.affliction import (
    AfflictionSelection,
    build_affliction_types,
    max_total_level,
    total_level,
)
from src.circle_battle.contribution import (
    ContributionMultiplier,
    preview_pt,
)
from src.circle_battle.strategy_buff import (
    StrategyBuffSelection,
    build_strategy_buff_types,
    invested_cost,
    remaining_cost,
    selections_total_cost,
    upgrade_cost,
)

FONT = ("Microsoft YaHei UI", 9)
FONT_BOLD = ("Microsoft YaHei UI", 9, "bold")
FONT_BIG = ("Microsoft YaHei UI", 16, "bold")


class AfflictionPanel(ttk.LabelFrame):
    """威胁度面板：7 行，每行复选框 + 档位。"""

    def __init__(self, parent, affliction_rows, on_change=None):
        super().__init__(parent, text="威胁度（敌方词条）")
        self._types = build_affliction_types(affliction_rows)
        self._on_change = on_change
        self._checked = {}        # id -> BooleanVar
        self._levels = {}         # id -> IntVar
        self._effect_labels = {}  # id -> Label（随档位变化）
        self._build()

    def _build(self):
        for aid in sorted(self._types):
            t = self._types[aid]
            row = ttk.Frame(self)
            row.pack(fill="x", padx=4, pady=1)

            var = tk.BooleanVar(value=False)
            self._checked[aid] = var
            ttk.Checkbutton(row, text=t.name, variable=var, width=18,
                            command=self._on_toggle).pack(side=tk.LEFT)

            if t.is_fixed_level:
                ttk.Label(row, text="固定 Lv%d" % t.max_level, font=FONT,
                          width=8).pack(side=tk.LEFT)
                self._levels[aid] = tk.IntVar(value=t.max_level)
            else:
                lv = tk.IntVar(value=t.min_level)
                self._levels[aid] = lv
                sb = ttk.Spinbox(
                    row, from_=t.min_level, to=t.max_level,
                    textvariable=lv, width=4,
                    command=lambda a=aid: self._on_level_spin(a),
                )
                sb.pack(side=tk.LEFT)
                sb.bind("<FocusOut>", lambda e, a=aid: self._on_level_spin(a))
                sb.bind("<Return>", lambda e, a=aid: self._on_level_spin(a))
                self._levels[aid] = lv
                ttk.Label(row, text="Lv" + self._range_text(t), font=FONT,
                          foreground="#aaa").pack(side=tk.LEFT, padx=(1, 6))

            cap = ttk.Label(row, text=self._effect_text(t, self._levels[aid].get()),
                            font=FONT, foreground="#888")
            cap.pack(side=tk.LEFT)
            self._effect_labels[aid] = cap

        self._summary = ttk.Label(self, text="", font=FONT_BOLD, foreground="#2e7d32")
        self._summary.pack(fill="x", padx=4, pady=(3, 2))
        self.refresh_summary()

    @staticmethod
    def _range_text(t) -> str:
        """档位范围提示（如 2~4）。"""
        if t.min_level == t.max_level:
            return ""
        return " (%d~%d)" % (t.min_level, t.max_level)

    def _effect_text(self, t, level: int) -> str:
        """按当前档位显示效果数值。"""
        v = t.value_at(level)
        if t.type == 1:
            return "我方 AP -%g" % v
        if t.type == 2:
            return "我方 PP -%g" % v
        if t.type == 7:
            return "我方白值 -%g%%" % v
        if t.type == 9:
            return "BOSS 每回合回 %g%%" % v
        return "敌方 +%g%%" % v

    def _on_level_spin(self, aid: int) -> None:
        """档位变化：夹到合法区间、刷新注释、刷新合计。"""
        t = self._types[aid]
        var = self._levels[aid]
        try:
            lv = int(var.get())
        except Exception:
            lv = t.min_level
        lv = max(t.min_level, min(lv, t.max_level))
        if lv != var.get():
            var.set(lv)
        lbl = self._effect_labels.get(aid)
        if lbl is not None:
            lbl.config(text=self._effect_text(t, lv))
        self.refresh_summary()
        if self._on_change:
            self._on_change()

    def _on_toggle(self):
        self.refresh_summary()
        if self._on_change:
            self._on_change()

    def refresh_summary(self):
        sels = self.get_selections()
        cur = total_level(sels)
        mx = max_total_level(self._types.values())
        self._summary.config(text="合计 Lv %d / %d ，已选 %d 项" % (cur, mx, len(sels)))

    def get_selections(self):
        out = []
        for aid, var in self._checked.items():
            if not var.get():
                continue
            t = self._types[aid]
            lv = self._levels[aid].get()
            lv = max(t.min_level, min(lv, t.max_level))
            out.append(AfflictionSelection(aid, lv))
        return out

    def restore_selection(self, affliction_id: int, level: int) -> None:
        """从预设恢复某项威胁度的选择状态。"""
        if affliction_id not in self._checked:
            return
        self._checked[affliction_id].set(True)
        t = self._types[affliction_id]
        lv = max(t.min_level, min(int(level), t.max_level))
        self._levels[affliction_id].set(lv)
        lbl = self._effect_labels.get(affliction_id)
        if lbl is not None:
            lbl.config(text=self._effect_text(t, lv))

    def clear_all(self) -> None:
        for var in self._checked.values():
            var.set(False)
        self.refresh_summary()

    @property
    def types(self):
        return self._types

class StrategyBuffPanel(ttk.LabelFrame):
    """作戦バフ面板：9 行，每行档位 + 消耗显示。"""

    def __init__(self, parent, buff_rows, on_change=None):
        super().__init__(parent, text="作戦バフ（己方词条，消耗贡献度 PT）")
        self._types = build_strategy_buff_types(buff_rows)
        self._on_change = on_change
        self._levels = {}       # id -> IntVar
        self._cost_labels = {}  # id -> Label
        self._available_pt = 0
        self._build()

    def _build(self):
        for bid in sorted(self._types):
            t = self._types[bid]
            row = ttk.Frame(self)
            row.pack(fill="x", padx=4, pady=1)

            ttk.Label(row, text=t.name, font=FONT, width=18).pack(side=tk.LEFT)

            lv = tk.IntVar(value=0)
            self._levels[bid] = lv
            ttk.Spinbox(row, from_=0, to=t.max_level, textvariable=lv,
                        width=4, command=self._on_change_inner,
                        ).pack(side=tk.LEFT)
            ttk.Label(row, text="Lv", font=FONT).pack(side=tk.LEFT, padx=(1, 8))

            lbl = ttk.Label(row, text="", font=FONT, foreground="#888")
            lbl.pack(side=tk.LEFT)
            self._cost_labels[bid] = lbl

        self._summary = ttk.Label(self, text="", font=FONT_BOLD)
        self._summary.pack(fill="x", padx=4, pady=(3, 2))
        self.refresh_summary()

    def _on_change_inner(self):
        self.refresh_summary()
        if self._on_change:
            self._on_change()

    def set_available_pt(self, pt: int):
        self._available_pt = int(pt)
        self.refresh_summary()

    def refresh_summary(self):
        for bid, t in self._types.items():
            lv = self._levels[bid].get()
            lv = max(0, min(lv, t.max_level))
            if lv <= 0:
                next_cost = t.costs[0]
                self._cost_labels[bid].config(
                    text=f"未购买（Lv1 需 {next_cost:,}）", foreground="#aaa")
            else:
                used = invested_cost(t, lv)
                if lv >= t.max_level:
                    txt = f"满级  已投入 {used:,}"
                else:
                    nxt = upgrade_cost(t, lv, lv + 1)
                    txt = f"已投入 {used:,} ｜ 下一级 {nxt:,}"
                pct = t.percent_at(lv)
                self._cost_labels[bid].config(
                    text="%s  %+.0f%% ｜ %s" % (t.name[:0], pct, txt),
                    foreground="#333")

        total = self.get_total_cost()
        if self._available_pt > 0:
            remain = self._available_pt - total
            if remain >= 0:
                txt = "合计消耗 %s / 可用 %s（余 %s）" % (
                    f"{total:,}", f"{self._available_pt:,}", f"{remain:,}")
                color = "#2e7d32"
            else:
                txt = "合计消耗 %s / 可用 %s（超支 %s）" % (
                    f"{total:,}", f"{self._available_pt:,}", f"{-remain:,}")
                color = "#c62828"
        else:
            txt = "合计消耗 %s" % f"{total:,}"
            color = "#333"
        self._summary.config(text=txt, foreground=color)

    def get_selections(self):
        out = []
        for bid, var in self._levels.items():
            t = self._types[bid]
            lv = max(0, min(var.get(), t.max_level))
            if lv > 0:
                out.append(StrategyBuffSelection(bid, lv))
        return out

    def restore_selection(self, buff_id: int, level: int) -> None:
        """从预设恢复某条作戦バフ的等级。"""
        if buff_id not in self._levels:
            return
        t = self._types[buff_id]
        lv = max(0, min(int(level), t.max_level))
        self._levels[buff_id].set(lv)

    def clear_all(self) -> None:
        for var in self._levels.values():
            var.set(0)
        self.refresh_summary()

    def get_total_cost(self) -> int:
        return selections_total_cost(self.get_selections(), self._types)

    @property
    def types(self):
        return self._types


class PtPreviewCard(ttk.LabelFrame):
    """PT 预估卡片：大数字 + 分项拆解。"""

    def __init__(self, parent):
        super().__init__(parent, text="贡献度 PT（难度基准）")
        self._big = ttk.Label(self, text="--", font=FONT_BIG, foreground="#1565c0")
        self._big.pack(pady=(4, 0))
        self._formula = ttk.Label(self, text="", font=FONT, foreground="#666")
        self._formula.pack()


    def update_pt(self, mult: ContributionMultiplier, boss_level: int,
                  threat_sum: int, has_scaling: bool = False):
        if not mult or mult.base_contribution <= 0:
            self._big.config(text="--")
            return
        b = preview_pt(mult, boss_level, threat_sum)
        self._big.config(text=f"{b.total:,}")
        self._formula.config(
            text="%d + %d×%d + %d×%d" % (
                b.base, mult.contribution_per_enemy_level, boss_level,
                mult.contribution_per_affliction_level, threat_sum))
        # 灰色说明已按用户要求移除，仅保留主数字与公式
