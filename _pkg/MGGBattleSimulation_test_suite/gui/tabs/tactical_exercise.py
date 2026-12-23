# -*- coding: utf-8 -*-
"""战术演习 Tab（单体敌方无限复活，阶段递增）。

从 gui_app.py 抽取，槽位/拖拽/回忆卡等公共方法复用 BattleTabMixin。
"""

import json
import os
import random
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import tkinter as tk
from tkinter import ttk, messagebox

from src.data.stat_calculator import StatCalculator
from src.entities_v2.battlefield_state import BattlefieldState
from src.entities_v2.enums import Side, Position
from src.entities_v2.unit_state import UnitState
from src.combat_v2.battle_flow_controller import BattleConfig
from src.combat_v2.tactical_exercise_controller import TacticalExerciseController
from src.combat_v2.battle_narrative import BattleNarrativeWriter
from src.utils.constants import enemy_skill_levels

from gui.constants import (
    _BASE_PATH,
    _DARK_ACCENT,
    _DARK_FG,
    _DARK_INPUT_BG,
    ALLOWED_ENEMY_IDS,
    AVATAR_DIR,
    ENEMY_AVATAR_MAP,
    ENEMY_SLOT_POSITION_MAP,
    GRID_ALLY_POSITIONS,
    TACTICAL_PRESET_DIR,
)
from gui.dialogs.enemy_detail import EnemyDetailDialog
from gui.utils import _cjk_fit, _format_special_notes_single, _format_special_notes_multi
from gui.widgets.result_table import ResultTablePanel
from gui.widgets.rdps import (
    _build_rdps_summary,
    _build_rdps_tables,
    _export_rdps_tracking_log,
)
from gui.dialogs.enemy_picker import EnemyPickerDialog
from gui.optimizer_tab_mixin import OptimizeTabMixin
from gui.widgets import battle_stats as _stats

from gui.tabs.base import BattleTabMixin


class _TacticalEnemyPickerDialog(EnemyPickerDialog):
    """敌方选择弹窗（战术演习版）：在真实演习敌方之外追加「自定义木桩」分组。

    木桩是负 ID 的合成单位（`src/entities_v2/dummy_factory.py::build_dummy_unit_state`），
    不在 `data/tactical_exercise_enemies.json` 里，因此这里只**追加**一个独立分组，
    不参与原有「当期/往期」分组与白名单过滤逻辑。
    """

    def __init__(self, parent, app, dummy_entries: Optional[Dict[int, Dict]] = None,
                 title: str = "选择敌方单位"):
        self._dummy_entries: Dict[int, Dict] = dict(dummy_entries or {})
        super().__init__(parent, app, title=title)

    def _refresh_grid(self):
        super()._refresh_grid()
        if not self._dummy_entries:
            return
        s = self.app._get_scheme()
        dev_mode = self.app.is_developer_mode()
        COLS, PAD, THUMB_W, THUMB_H = 4, 4, 70, 90

        rows = [int(w.grid_info().get("row", 0))
                for w in self._grid_inner.grid_slaves() if w.grid_info()]
        row = (max(rows) + 1) if rows else 0

        header = tk.Label(self._grid_inner, text="自定义木桩（负 ID 合成单位，可作演习敌方）",
                          bg=s["bg"], fg=s["fg"],
                          font=("Microsoft YaHei UI", 9, "bold"), anchor="w")
        header.grid(row=row, column=0, columnspan=COLS, sticky="ew", padx=PAD, pady=(10, 4))
        row += 1

        items = sorted(self._dummy_entries.items(), key=lambda x: x[1]["character_name"])
        for i, (eid, data) in enumerate(items):
            r, c = divmod(i, COLS)
            self._render_dummy_card(eid, data, row + r, c, s, THUMB_W, THUMB_H, PAD, dev_mode)

    def _render_dummy_card(self, eid, data, row, col, s, THUMB_W, THUMB_H, PAD, dev_mode):
        """渲染单张木桩卡片（无头像，显示「木桩」占位 + [木桩] 名称）。"""
        card = tk.Frame(self._grid_inner, bg=s["surface"], bd=0,
                        highlightbackground=s["border"], highlightthickness=2,
                        cursor="hand2")
        card.grid(row=row, column=col, padx=PAD, pady=PAD)

        placeholder = tk.Label(card, text="木桩", bg=s["surface"], fg=s["border"],
                              width=THUMB_W // 8, height=THUMB_H // 16,
                              font=("Microsoft YaHei UI", 9, "bold"))
        placeholder.pack()

        name_text = f"[木桩] {data['character_name']}"
        if dev_mode:
            name_text = f"[木桩][{eid}] {data['character_name']}"
        tk.Label(card, text=name_text, bg=s["surface"], fg=s["fg"],
                 font=("Microsoft YaHei UI", 8), wraplength=THUMB_W + 10,
                 height=2, justify="center").pack(pady=(2, 0))

        pos_name = ["", "左前", "中前", "右前", "左后", "中后", "右后"][data.get("position", 2)]
        tk.Label(card, text=f"({pos_name})", bg=s["surface"], fg=s["border"],
                 font=("Microsoft YaHei UI", 7)).pack()

        for widget in [card] + list(card.winfo_children()):
            widget.bind("<Button-1>", lambda e, eid=eid: self._on_select(eid))


# ── 自定义木桩 → 演习敌方条目 ────────────────────────────────────────

def build_dummy_enemy_entry(data_loader: Any, char_id: int) -> Optional[Dict[str, Any]]:
    """把「自定义木桩」（负 ID）转成与 `tactical_exercise_enemies.json` 同结构的条目。

    这样敌方选择按钮、阶段属性预览、批量模拟器都能复用真实敌方的数据形状；
    `is_dummy=True` + 负 `enemy_id` 用于在创建单位时分流到 `dummy_factory`。
    """
    cid = int(char_id)
    cfg = data_loader.get_custom_dummy_config(cid)
    char = data_loader.get_character_by_id(cid)
    if cfg is None or char is None:
        return None
    return {
        "enemy_id": cid,
        "character_name": cfg.name or getattr(char, "name", f"木桩{cid}"),
        "hp": int(cfg.hp),
        "attack": int(cfg.attack),
        "defense": int(cfg.defense),
        "speed": int(cfg.speed),
        "critical_rate": float(cfg.crit_rate),
        "attribute": int(getattr(char, "attribute", cfg.element)),
        "type": int(getattr(char, "character_type", cfg.character_type)),
        "role_type": int(getattr(char, "role_type", cfg.role_type)),
        "action_point": int(cfg.ap),
        "passive_point": int(cfg.pp),
        "skill_ids": list(getattr(data_loader, "_custom_character_skills", {}).get(cid, [])),
        "skill_levels": {},
        "position": 2,
        "is_dummy": True,
    }


def build_dummy_enemy_entries(data_loader: Any) -> Dict[int, Dict[str, Any]]:
    """当前已注册的全部木桩 → {负ID: 敌方条目}。"""
    try:
        dummies = data_loader.get_all_custom_dummies()
    except Exception:
        dummies = {}
    entries: Dict[int, Dict[str, Any]] = {}
    for cid in (dummies or {}):
        entry = build_dummy_enemy_entry(data_loader, cid)
        if entry is not None:
            entries[int(cid)] = entry
    return entries




class TacticalExerciseTab(BattleTabMixin, OptimizeTabMixin, ttk.Frame):
    """战术演习模式 - 单体敌方无限复活，阶段递增"""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self._enemy_data: Dict[int, Dict] = self.app.data_loader.get_tactical_exercise_enemies()
        # 自定义木桩（负 ID）也可作为演习敌方；数据在每次使用前重建（见 _refresh_dummy_enemy_data）
        self._dummy_enemy_data: Dict[int, Dict] = {}
        self._refresh_dummy_enemy_data()
        self.friend_slots: List[Dict[str, Any]] = []
        self.mem_friend_slots: List[Dict[str, Any]] = []
        self._drag_source = None
        self._drag_preview = None
        self._rdps_tracking_log: List[str] = []
        self._build()

    # ── 自定义木桩作为演习敌方（负 ID） ─────────────────────────────────

    def _refresh_dummy_enemy_data(self) -> None:
        """重建「可作演习敌方的自定义木桩」列表。

        木桩可能在「自定义木桩」Tab 里新建/改名/改面板，因此每次使用前重建，
        避免把过期快照带进战斗。
        """
        self._dummy_enemy_data = build_dummy_enemy_entries(self.app.data_loader)

    def _get_enemy_entry(self, eid) -> Optional[Dict]:
        """取敌方条目：真实演习敌方优先，其次自定义木桩（负 ID）。"""
        if eid is None:
            return None
        data = self._enemy_data.get(eid)
        if data:
            return data
        self._refresh_dummy_enemy_data()
        return self._dummy_enemy_data.get(eid)

    def _enemy_pos_of(self, enemy_data: Optional[Dict]) -> Position:
        """敌方 dict → 站位枚举（木桩与真实敌方共用）。"""
        pos = (enemy_data or {}).get("position", 2)
        return ENEMY_SLOT_POSITION_MAP.get(pos, Position.ENEMY_CENTER_FRONT)

    def _build(self):
        s = self.app._get_scheme()
        paned = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        left_frame = ttk.Frame(paned)
        paned.add(left_frame, weight=4)

        canvas = tk.Canvas(left_frame, bg=s["bg"], highlightthickness=0)
        scrollbar = ttk.Scrollbar(left_frame, orient="vertical", command=canvas.yview)
        scroll_frame = ttk.Frame(canvas)
        scroll_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def _bind_canvas_width(event):
            canvas.itemconfig(1, width=event.width)

        canvas.bind("<Configure>", _bind_canvas_width)

        def _on_mousewheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")

        def _bind_canvas(event):
            canvas.bind_all("<MouseWheel>", _on_mousewheel)

        def _unbind_canvas(event):
            canvas.unbind_all("<MouseWheel>")

        canvas.bind("<Enter>", _bind_canvas)
        canvas.bind("<Leave>", _unbind_canvas)

        f = scroll_frame

        # ── 敌方选择 ──
        ttk.Label(f, text="=== 战术演习 - 敌方选择 ===", font=("Microsoft YaHei UI", 11, "bold")).pack(
            pady=(10, 5), padx=10, anchor="w")

        enemy_frame = ttk.LabelFrame(f, text="敌方单位")
        enemy_frame.pack(pady=5, fill="x", padx=10)

        # 左右分栏：左边约3/4，右边约1/4
        enemy_left = ttk.Frame(enemy_frame)
        enemy_left.pack(side="left", fill="both", expand=True, padx=(5, 0), pady=5)

        enemy_right = ttk.Frame(enemy_frame)
        enemy_right.pack(side="right", fill="y", padx=(0, 5), pady=5)

        # ── 左侧：选择敌方按钮 + 阶段属性预览 ──
        select_frame = ttk.Frame(enemy_left)
        select_frame.pack(fill="x", pady=(0, 5))

        ttk.Label(select_frame, text="选择敌方:", font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT, padx=(0, 5))
        self._enemy_select_btn = ttk.Button(select_frame, text="点击选择敌方单位", command=self._open_enemy_picker, width=24)
        self._enemy_select_btn.pack(side=tk.LEFT)

        self._selected_enemy_id = None  # 当前选中的敌方ID

        # 阶段属性预览（合并原"阶段0属性预览"和"自定义阶段属性计算"）
        preview_outer = ttk.LabelFrame(enemy_left, text="阶段属性预览")
        preview_outer.pack(fill="x", pady=(0, 5))

        # 顶部：阶段输入行
        calc_frame = ttk.Frame(preview_outer)
        calc_frame.pack(padx=5, pady=(5, 2), fill="x")

        ttk.Label(calc_frame, text="阶段:", font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT, padx=(0, 3))
        self._var_stage_input = tk.IntVar(value=0)
        self._stage_spinbox = ttk.Spinbox(calc_frame, from_=0, to=9999, textvariable=self._var_stage_input,
                                          width=6, command=self._update_stage_calc)
        self._stage_spinbox.pack(side=tk.LEFT, padx=(0, 3))
        self._stage_spinbox.bind("<Return>", lambda e: self._update_stage_calc())

        # 属性标签
        self._enemy_preview_frame = ttk.Frame(preview_outer)
        self._enemy_preview_frame.pack(fill="x", padx=5, pady=(0, 5))

        self._enemy_preview_labels: Dict[str, ttk.Label] = {}
        preview_items = [
            ("HP", "hp"), ("攻击力", "atk"), ("防御力", "def"),
            ("速度", "spd"), ("暴击率", "crit"), ("属性", "elem"),
            ("类型", "ctype"), ("定位", "role"),
        ]
        for i, (label_text, key) in enumerate(preview_items):
            r, c = divmod(i, 4)
            inner = ttk.Frame(self._enemy_preview_frame)
            inner.grid(row=r, column=c, padx=8, pady=2, sticky="w")
            ttk.Label(inner, text=label_text + ":", font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
            lbl = ttk.Label(inner, text="--", font=("Microsoft YaHei UI", 9, "bold"))
            lbl.pack(side=tk.LEFT, padx=(3, 0))
            self._enemy_preview_labels[key] = lbl

        # ── 右侧：选中敌方头像（分辨率 110x140）──
        AVATAR_W, AVATAR_H = 110, 140
        self._enemy_avatar_display = tk.Canvas(enemy_right, width=AVATAR_W, height=AVATAR_H,
                                                bg=s["surface"], highlightthickness=0,
                                                cursor="hand2")
        self._enemy_avatar_display.pack(padx=5, pady=5)
        self._enemy_avatar_display._photo = None
        # 点击头像查看敌方详情（面板 + 技能）
        self._enemy_avatar_display.bind("<Button-1>", lambda e: self._open_enemy_detail())

        self._enemy_detail_hint = ttk.Label(
            enemy_right, text="点击头像查看详情", font=("Microsoft YaHei UI", 8))
        self._enemy_detail_hint.pack(pady=(0, 4))

        # ── 己方编队 + 己方回忆卡（同行） ──
        s = self.app._get_scheme()
        ally_main = tk.Frame(f, bg=s["bg"])
        ally_main.pack(pady=(5, 0), fill="x", padx=10)
        self._ally_main = ally_main

        ttk.Label(ally_main, text="=== 己方编队 ===", font=("Microsoft YaHei UI", 11, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(5, 5))

        ally_form_frame = tk.Frame(ally_main, bg=s["bg"])
        ally_form_frame.grid(row=1, column=0, columnspan=3, sticky="nw")
        self._ally_form_frame = ally_form_frame

        friend_labels = ["左前(1)", "中前(2)", "右前(3)", "左后(4)", "中后(5)", "右后(6)"]
        for i, label in enumerate(friend_labels):
            frame = tk.Frame(ally_form_frame, bg=s["bg"], highlightbackground=s["border"], highlightthickness=1)
            r = 1 if i >= 3 else 0
            c = i % 3
            frame.grid(row=r, column=c, padx=3, pady=3)
            frame.grid_propagate(False)
            frame.configure(width=164, height=140)
            pos_label = ttk.Label(frame, text=label, font=("Microsoft YaHei UI", 8))
            pos_label.grid(row=0, column=0, sticky="w", padx=(3, 0))
            clear_btn = tk.Label(frame, text="\u00d7", fg=s["border"], bg=s["bg"],
                                  font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2")
            clear_btn.grid(row=0, column=1, sticky="e", padx=(0, 3))
            clear_btn.bind("<Button-1>", lambda e, idx=i: self._clear_slot_by_idx(idx))
            clear_btn.grid_remove()
            slot = self._build_slot(frame, i)
            slot["frame"].grid(row=1, column=0, columnspan=2, padx=5, pady=(2, 2))
            slot["clear_btn"] = clear_btn
            slot["outer_frame"] = frame
            self.friend_slots.append(slot)

        ttk.Label(ally_main, text="=== 己方回忆卡 ===", font=("Microsoft YaHei UI", 11, "bold")).grid(
            row=0, column=3, sticky="w", pady=(5, 5), padx=(15, 0))

        ally_mem_frame = tk.Frame(ally_main, bg=s["bg"])
        ally_mem_frame.grid(row=1, column=3, sticky="n", padx=(15, 0))
        self._ally_mem_frame = ally_mem_frame
        for i in range(6):
            r, c = divmod(i, 2)
            slot = self._build_mem_slot(ally_mem_frame, i)
            slot["frame"].grid(row=r, column=c, padx=2, pady=2)
            self.mem_friend_slots.append(slot)

        # ── 配置预设管理 ──
        preset_frame = ttk.LabelFrame(f, text="配置预设（保存/加载当前阵容+敌方+回忆卡）")
        preset_frame.pack(pady=5, fill="x", padx=10)

        self._tactical_preset_listbox = tk.Listbox(preset_frame, height=4,
                                                    bg=_DARK_INPUT_BG, fg=_DARK_FG,
                                                    selectbackground=_DARK_ACCENT, selectforeground="#1e1e2e",
                                                    borderwidth=0, highlightthickness=0,
                                                    font=("Microsoft YaHei UI", 9))
        self._tactical_preset_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=5, pady=5)

        preset_btn_frame = ttk.Frame(preset_frame)
        preset_btn_frame.pack(side=tk.RIGHT, padx=5, pady=5)
        ttk.Button(preset_btn_frame, text="保存", command=self._save_tactical_preset).pack(fill="x", pady=2)
        ttk.Button(preset_btn_frame, text="加载", command=self._load_tactical_preset).pack(fill="x", pady=2)
        ttk.Button(preset_btn_frame, text="删除", command=self._delete_tactical_preset).pack(fill="x", pady=2)
        self._tactical_preset_name_var = tk.StringVar(value="配置1")
        ttk.Entry(preset_btn_frame, textvariable=self._tactical_preset_name_var, width=14).pack(fill="x", pady=2)

        self._refresh_tactical_presets()

        # ── 战斗设置 ──
        battle_frame = ttk.LabelFrame(f, text="")
        battle_frame.pack(pady=(2, 5), fill="x", padx=10)

        ttk.Label(battle_frame, text="模拟次数:").grid(row=0, column=0, padx=5, pady=5, sticky="e")
        self._var_sim_count = tk.IntVar(value=100)
        ttk.Spinbox(battle_frame, from_=1, to=99999, textvariable=self._var_sim_count, width=8).grid(
            row=0, column=1, padx=5, sticky="w")

        self._start_btn = ttk.Button(battle_frame, text="▶ 开始战术演习", command=self._start_battle, width=18)
        self._start_btn.grid(row=0, column=2, padx=5, pady=5)
        self._log_btn = ttk.Button(battle_frame, text="📋 单次演习+日志", command=self._start_single_battle_with_log, width=18)
        self._log_btn.grid(row=0, column=3, padx=5, pady=5)
        self._progress_var = tk.StringVar(value="")
        ttk.Label(battle_frame, textvariable=self._progress_var).grid(row=0, column=4, padx=5)
        self._rdps_log_btn = ttk.Button(battle_frame, text="📤 导出RDPS日志",
                                        command=lambda: _export_rdps_tracking_log(self, self._rdps_tracking_log),
                                        width=16)
        self._rdps_log_btn.grid(row=0, column=5, padx=5, pady=5)
        # 智能优化入口（站位 × 共享回忆搜索；设置走二级弹窗）
        self.build_optimize_button(battle_frame, column=6)

        # ── 特殊值日志导出按钮 ──
        export_frame = ttk.LabelFrame(f, text="特殊值日志导出（多场模拟后可用）")
        export_frame.pack(pady=5, fill="x", padx=10)
        btn_row = ttk.Frame(export_frame)
        btn_row.pack(pady=5)
        self._export_max_btn = ttk.Button(btn_row, text="导出最高分日志", command=self._export_max_log, width=18)
        self._export_max_btn.pack(side=tk.LEFT, padx=3)
        self._export_min_btn = ttk.Button(btn_row, text="导出最低分日志", command=self._export_min_log, width=18)
        self._export_min_btn.pack(side=tk.LEFT, padx=3)
        self._export_q1_btn = ttk.Button(btn_row, text="导出Q1分日志", command=self._export_q1_log, width=18)
        self._export_q1_btn.pack(side=tk.LEFT, padx=3)
        self._export_q3_btn = ttk.Button(btn_row, text="导出Q3分日志", command=self._export_q3_log, width=18)
        self._export_q3_btn.pack(side=tk.LEFT, padx=3)

        # ── 结果输出 ──
        right_frame = ttk.Frame(paned)
        paned.add(right_frame, weight=1)

        self._result_panel = ResultTablePanel(right_frame, self.app, title="演习结果")
        self._result_panel.pack(fill=tk.BOTH, expand=True)
        # 最优阵容缩略预览：卡片图像，显示在演习结果面板下方
        # （id 属解包数据不能显示，纯名称识别度低，故用真实卡图）
        self.build_result_preview(right_frame)

        # 初始化敌方预览（自动选中第一个）
        self._refresh_enemy_selection()

    def _on_enemy_select(self, eid=None):
        """敌方选择变更时更新预览"""
        if eid is not None:
            self._selected_enemy_id = eid
        eid = self._selected_enemy_id
        if eid is None:
            return
        data = self._get_enemy_entry(eid)
        if not data:
            return

        # 更新按钮文字
        pos_name = ["", "左前", "中前", "右前", "左后", "中后", "右后"][data.get("position", 2)]
        is_dummy = bool(data.get("is_dummy")) or (isinstance(eid, int) and eid < 0)
        if is_dummy:
            prefix = f"[木桩][{eid}] " if self.app.is_developer_mode() else "[木桩] "
            self._enemy_select_btn.config(text=f"{prefix}{data['character_name']} ({pos_name})")
        elif self.app.is_developer_mode():
            self._enemy_select_btn.config(text=f"[{eid}] {data['character_name']} ({pos_name})")
        else:
            self._enemy_select_btn.config(text=f"{data['character_name']} ({pos_name})")

        # 更新右侧头像显示
        self._update_enemy_avatar_display(eid, data)

        # 更新属性预览（根据当前阶段输入计算）
        self._update_stage_calc()

    def _update_enemy_avatar_display(self, eid, data):
        """更新右侧敌方头像显示"""
        s = self.app._get_scheme()
        canvas = self._enemy_avatar_display
        canvas.delete("all")
        canvas._photo = None

        # 自动获取Canvas实际尺寸
        canvas.update_idletasks()
        cw = canvas.winfo_width()
        ch = canvas.winfo_height()
        if cw < 2 or ch < 2:
            cw, ch = 110, 140  # fallback

        # 自定义木桩（负 ID）没有敌方头像素材：显示「木桩」占位，避免显示成「无头像」
        if data and (data.get("is_dummy") or (isinstance(eid, int) and eid < 0)):
            canvas.create_text(cw // 2, ch // 2 - 8, text="木桩", fill=s["fg"],
                               font=("Microsoft YaHei UI", 14, "bold"))
            canvas.create_text(cw // 2, ch // 2 + 18, text="负 ID 合成单位", fill=s["border"],
                               font=("Microsoft YaHei UI", 8))
            return

        avatar_cid = ENEMY_AVATAR_MAP.get(eid)
        if avatar_cid:
            photo = self._load_enemy_avatar(avatar_cid, cw, ch)
            if photo:
                canvas._photo = photo
                canvas.create_image(cw // 2, ch // 2, image=photo, anchor="center")

        if canvas._photo is None:
            canvas.create_text(cw // 2, ch // 2, text="无头像", fill=s["border"],
                              font=("Microsoft YaHei UI", 9))

    def _load_enemy_avatar(self, cid, w, h):
        """加载敌方头像（通过同名角色ID）"""
        from PIL import Image
        avatar_path = AVATAR_DIR / f"{cid}.png"
        if not avatar_path.exists():
            return None
        try:
            pil_img = Image.open(avatar_path)
            pil_img = pil_img.resize((w, h), Image.LANCZOS)
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp_path = tmp.name
            pil_img.save(tmp_path, "PNG")
            photo = tk.PhotoImage(file=tmp_path)
            os.unlink(tmp_path)
            return photo
        except Exception:
            return None

    def _open_enemy_picker(self):
        """打开敌方选择二级弹窗（真实演习敌方 + 自定义木桩分组）"""
        self._refresh_dummy_enemy_data()
        dialog = _TacticalEnemyPickerDialog(
            self, self.app,
            dummy_entries=self._dummy_enemy_data,
            title="选择敌方单位",
        )
        self.wait_window(dialog)
        if dialog.result is not None:
            self._on_enemy_select(dialog.result)

    def _refresh_enemy_selection(self):
        """刷新敌方选择区域（启动时调用）"""
        # 自动选中第一个可用敌方
        dev_mode = self.app.is_developer_mode()
        first_eid = None
        for eid, data in sorted(self._enemy_data.items(), key=lambda x: x[1]["character_name"]):
            if not dev_mode and eid not in ALLOWED_ENEMY_IDS:
                continue
            first_eid = eid
            break
        # 没有可用真实敌方时，退回到第一个自定义木桩（负 ID）
        if first_eid is None:
            self._refresh_dummy_enemy_data()
            if self._dummy_enemy_data:
                first_eid = sorted(self._dummy_enemy_data.items(),
                                   key=lambda x: x[1]["character_name"])[0][0]
        if first_eid is not None:
            self._on_enemy_select(first_eid)

    def _update_stage_calc(self, event=None):
        """根据当前阶段数更新属性预览标签"""
        eid = self._selected_enemy_id
        if eid is None:
            return
        data = self._get_enemy_entry(eid)
        if not data:
            return

        n = self._var_stage_input.get()
        base_hp = data["hp"]
        base_atk = data["attack"]
        base_def = data["defense"]
        base_spd = data["speed"]
        base_crit = data["critical_rate"]

        # HP/ATK/DEF不再在阶段20截断，后续阶段继续按此公式提升
        linear_factor = 1.0 + 0.2 * n
        quadratic_factor = 0.005 * max(0, n - 3) * max(0, n - 2)
        stat_mult = linear_factor + quadratic_factor

        hp = int(base_hp * stat_mult)
        atk = int(base_atk * stat_mult)
        defense = int(base_def * stat_mult)
        spd = int(base_spd * (1.0 + 0.05 * n))
        crit = base_crit + 0.01 * n

        attr_names = {1: "火", 2: "水", 3: "风", 4: "土", 5: "光", 6: "暗"}
        type_names = {1: "物理", 2: "EN", 3: "敏捷"}
        role_names = {1: "物理攻击手", 2: "EN攻击手", 3: "坦克", 4: "辅助", 5: "控制"}

        self._enemy_preview_labels["hp"].config(text=str(hp))
        self._enemy_preview_labels["atk"].config(text=str(atk))
        self._enemy_preview_labels["def"].config(text=str(defense))
        self._enemy_preview_labels["spd"].config(text=str(spd))
        self._enemy_preview_labels["crit"].config(text=f"{crit:.4f}")
        self._enemy_preview_labels["elem"].config(text=attr_names.get(data["attribute"], "?"))
        self._enemy_preview_labels["ctype"].config(text=type_names.get(data["type"], "?"))
        self._enemy_preview_labels["role"].config(text=role_names.get(data["role_type"], "?"))

    # ── 敌方详情弹窗（面板 + 技能） ──────────────────────────

    @staticmethod
    def _stage_scaled_stats(data: Dict[str, Any], n: int) -> Dict[str, Any]:
        """按阶段 n 计算面板数值（与 _update_stage_calc / dummy_presets 的公式一致）。"""
        linear_factor = 1.0 + 0.2 * n
        quadratic_factor = 0.005 * max(0, n - 3) * max(0, n - 2)
        stat_mult = linear_factor + quadratic_factor
        return {
            "hp": int(data.get("hp", 0) * stat_mult),
            "attack": int(data.get("attack", 0) * stat_mult),
            "defense": int(data.get("defense", 0) * stat_mult),
            "speed": int(data.get("speed", 0) * (1.0 + 0.05 * n)),
            "critical_rate": data.get("critical_rate", 0) + 0.01 * n,
        }

    def _open_enemy_detail(self):
        """点击敌方头像 → 弹出敌方详情（面板 + 技能），样式与对抗压制战一致。"""
        eid = self._selected_enemy_id
        if eid is None:
            return
        data = self._get_enemy_entry(eid)
        if not data:
            return

        # 自定义木桩（负 ID）没有解包素材，也没有 skill_ids 之外的元数据：
        # 仍复用同一弹窗，只是头像走占位、面板取木桩自身数值。
        n = self._var_stage_input.get()
        stats = self._stage_scaled_stats(data, n)
        meta_lines = [f"阶段: {n}"]
        avatar_cid = ENEMY_AVATAR_MAP.get(eid)

        dialog = EnemyDetailDialog(
            self, self.app, data,
            title="敌方详情",
            stats_override=stats,
            avatar_cid=avatar_cid,
            meta_lines=meta_lines,
        )
        self.wait_window(dialog)

    def _get_selection(self) -> Dict[str, Any]:
        """获取当前选择"""
        friends = []
        friend_positions = []
        for slot in self.friend_slots:
            cid = slot["cid"]
            friend_positions.append(cid)
            if cid:
                friends.append(cid)

        enemy_id = self._selected_enemy_id

        mem_friend_positions = []
        for slot in self.mem_friend_slots:
            mid = slot["mid"]
            if mid is not None:
                mem = self.app.data_loader.get_memory(mid)
                mem_friend_positions.append(f"[{mid}] {mem.name}" if mem else f"[{mid}]")
            else:
                mem_friend_positions.append("")

        return {
            "friends": friends,
            "friend_positions": friend_positions,
            "enemy_id": enemy_id,
            "mems_friend": [e for e in mem_friend_positions if e],
            "mem_friend_positions": mem_friend_positions,
        }

    def _start_battle(self):
        sel = self._get_selection()
        if not sel["friends"] or not sel["enemy_id"]:
            messagebox.showwarning("编队不完整", "请至少为己方选择1个角色，并选择敌方单位")
            return

        self._start_btn.config(state="disabled")
        self._log_btn.config(state="disabled")
        self._result_panel.clear()
        self._result_panel.append_summary("正在进行战术演习...\n")

        thread = threading.Thread(target=self._run_simulation, args=(sel,), daemon=True)
        thread.start()

    def _run_simulation(self, sel):
        try:
            global_vals = self.app.global_tab.get_values()
            sim_count = self._var_sim_count.get()

            panel_config = self.app._build_panel_config_from_gui(global_vals)

            friend_positions = sel.get("friend_positions", sel.get("friends", []))
            enemy_data = self._get_enemy_entry(sel["enemy_id"])
            enemy_pos = self._enemy_pos_of(enemy_data)

            from src.utils.batch_simulator import BatchSimulator

            sim = BatchSimulator(self.app.data_loader)

            def progress_cb(done, total):
                pct = done / total * 100 if total else 0
                self.app.root.after(0, lambda d=done, t=total, p=pct:
                                    self._progress_var.set(f"{d}/{t} ({p:.0f}%)"))

            result = sim.run_batch_tactical(
                panel_config=panel_config,
                friends_chars=sel.get("friends", []),
                friend_positions=friend_positions,
                enemy_data=enemy_data,
                enemy_pos=enemy_pos,
                total_runs=sim_count,
                positions_ally=GRID_ALLY_POSITIONS,
                progress_callback=progress_cb,
                memory_cards=self.app.team_tab._build_memory_cards(sel.get("mems_friend", [])),
                enable_rdps=global_vals.get("enable_rdps", True),
            )

            total_stages = result["total_stages"]
            total_turns = result["total_turns"]
            max_stages = result["max_stages"]
            losses = result["losses"]
            timeouts = result["timeouts"]

            # 构建计分统计数据（与原来一致）
            all_scores = result.get("all_scores", [])
            score_stats = {}
            if all_scores:
                score_records = result.get("score_records", [])
                sorted_records = sorted(score_records, key=lambda x: x[0])
                score_stats = self._compute_score_statistics(
                    all_scores,
                    result.get("all_ally_damage", []),
                    result.get("all_ally_received", []),
                    result.get("all_ally_healed", []),
                    result.get("all_enemy_damage", []),
                    result.get("all_enemy_received", []),
                    result.get("all_enemy_healed", []),
                    result.get("all_enemy_healing_received", []),
                )
                score_stats["max_record"] = sorted_records[-1] if sorted_records else None
                score_stats["min_record"] = sorted_records[0] if sorted_records else None
                score_stats["q1_record"] = self._find_quantile_record(sorted_records, 0.25)
                score_stats["q3_record"] = self._find_quantile_record(sorted_records, 0.75)
                score_stats["score_records"] = score_records
                score_stats["all_scores"] = all_scores
                score_stats["sel"] = sel
                score_stats["friend_positions"] = friend_positions
                score_stats["rate"] = result.get("rate", 0)
                score_stats["elapsed"] = result.get("elapsed", 0)
                score_stats["all_unit_stats"] = result.get("all_unit_stats", [])
                score_stats["rdps_avg"] = result.get("rdps_avg")
                score_stats["special_notes_list"] = result.get("special_notes_list", [])

            self.app.root.after(0, lambda: self._display_results(
                sim_count, total_stages, total_turns, max_stages, losses, timeouts, score_stats))
        except Exception as e:
            import traceback
            err_msg = str(e) + "\n" + traceback.format_exc()
            self.app.root.after(0, lambda msg=err_msg: self._display_error(msg))

    def _create_tactical_enemy(self, enemy_data: Dict, bf: BattlefieldState) -> Optional[UnitState]:
        """创建战术演习敌方单位。

        `enemy_data` 有两种来源：
        - 真实演习敌方：`data/tactical_exercise_enemies.json` 的条目（正 ID）
        - 自定义木桩：负 ID 合成单位（`is_dummy=True`，见 `_refresh_dummy_enemy_data`）
        """
        if enemy_data.get("is_dummy") or int(enemy_data.get("enemy_id", 0)) < 0:
            return self._create_tactical_dummy_enemy(enemy_data)

        pos = enemy_data.get("position", 2)
        enemy_pos = ENEMY_SLOT_POSITION_MAP.get(pos, Position.ENEMY_CENTER_FRONT)

        # 加载敌方技能
        skill_ids = enemy_data.get("skill_ids", [])
        # 敌方技能等级：JSON 有就用 EnemySkillMaster.Level，否则回退 ENEMY_MAX_SKILL_LEVEL(=10)。
        # 敌方技能不存在 Lv11~15（用户裁定，见 src/utils/constants.py 注释），
        # 回退 15 会在 Lv11+ 才出现的 block 条件或含 Lv15 插值点的 tag 上算错数值。
        raw_skill_levels = enemy_data.get("skill_levels", {})
        if raw_skill_levels:
            skill_levels = {int(k): v for k, v in raw_skill_levels.items()}
        else:
            skill_levels = enemy_skill_levels(
                skill_ids, self.app.data_loader.get_skill_by_id)

        # 计算最大EP
        max_ep = 0
        for sid in skill_ids:
            sk = self.app.data_loader.get_skill_by_id(sid)
            if sk and sk.skill_type == 3:
                max_ep = max(max_ep, sk.resource_cost)

        unit_id = f"E_{enemy_data['enemy_id']}"

        return UnitState(
            unit_id=unit_id,
            name=enemy_data["character_name"],
            side=Side.ENEMY,
            position=enemy_pos,
            character_id=enemy_data["enemy_id"],
            level=1,
            element=enemy_data["attribute"],
            character_type=enemy_data["type"],
            max_hp=enemy_data["hp"],
            current_hp=enemy_data["hp"],
            attack=enemy_data["attack"],
            defense=enemy_data["defense"],
            speed=enemy_data["speed"],
            crit_rate=enemy_data["critical_rate"],
            crit_damage=0.0,
            advantage_damage=0.0,
            initial_active_point=enemy_data.get("action_point", 2),
            initial_passive_point=enemy_data.get("passive_point", 2),
            max_extra_point=max_ep,
            current_ap=enemy_data.get("action_point", 2),
            current_pp=enemy_data.get("passive_point", 2),
            current_ep=0,
            skills=skill_ids,
            skill_levels=skill_levels,
            skill_cooldowns={},
            role_type=enemy_data.get("role_type", 0),
            position_type=3,
        )

    def _create_tactical_dummy_enemy(self, enemy_data: Dict) -> Optional[UnitState]:
        """创建「自定义木桩」敌方单位（负 ID）。

        统一走 `dummy_factory.build_dummy_unit_state(..., enemy_style=True)`，
        与真实演习敌方单位口径对齐：level=1、EP 上限=最大 EX 消耗、
        技能等级 15、crit_damage 由 cfg 决定（预设给 1.5 → 0.0 额外暴伤）。
        """
        from src.entities_v2.dummy_factory import build_dummy_unit_state

        cid = int(enemy_data["enemy_id"])
        enemy_pos = self._enemy_pos_of(enemy_data)
        unit = build_dummy_unit_state(
            self.app.data_loader, cid, Side.ENEMY, enemy_pos, enemy_style=True,
        )
        if unit is None:
            raise ValueError(
                f"木桩 [{cid}] 的配置缺失（未注册或已被删除），无法作为演习敌方上场"
            )
        return unit

    def _display_results(self, sim_count, total_stages, total_turns, max_stages, losses, timeouts, score_stats=None):
        self._start_btn.config(state="normal")
        self._log_btn.config(state="normal")
        self._progress_var.set("完成!")
        self._result_panel.clear()

        avg_stages = total_stages / sim_count if sim_count > 0 else 0
        avg_turns = total_turns / sim_count if sim_count > 0 else 0

        out = []
        out.append("=" * 60)
        out.append(f"  战术演习结果")
        out.append("=" * 60)
        out.append(f"  模拟场数: {sim_count}")
        out.append(f"  平均清除阶段数: {avg_stages:.2f}")
        out.append(f"  最高清除阶段数: {max_stages}")
        out.append(f"  平均回合数: {avg_turns:.2f}")
        out.append(f"  败北: {losses}  超时: {timeouts}")
        rate = score_stats.get("rate", 0) if score_stats else 0
        elapsed = score_stats.get("elapsed", 0) if score_stats else 0
        if rate > 0:
            out.append(f"  效率: {rate:.1f} 场/秒 | 耗时 {elapsed:.1f} 秒")
        out.append("=" * 60)

        tables = []
        if score_stats and score_stats.get("all_scores"):
            all_scores = score_stats["all_scores"]
            n = len(all_scores)

            if n == 1:
                # 单场模拟：显示完整的单场明细
                out.append("")
                rec = score_stats.get("score_records", [])
                if rec:
                    _, _, _, result = rec[0]
                    score_data = result.get("score", {})
                    if score_data:
                        self._append_score_display(out, score_data, tables)
            else:
                # 多场模拟：显示统计值
                self._append_multi_score_display(out, score_stats, n, tables)

        rdps_avg = score_stats.get("rdps_avg") if score_stats else None
        if rdps_avg:
            out.append(_build_rdps_summary(rdps_avg))
            tables.extend(_build_rdps_tables(rdps_avg))

        # 特殊备注信息（心色EX / 隣歩む想いAS2 追踪）
        if score_stats:
            all_scores = score_stats.get("all_scores", [])
            n = len(all_scores) if all_scores else 0
            if n == 1:
                # 单场：从 score_records 提取 special_notes
                rec = score_stats.get("score_records", [])
                if rec:
                    _, _, _, single_result = rec[0]
                    notes_lines = _format_special_notes_single(single_result.get("special_notes"))
                else:
                    notes_lines = []
            else:
                # 多场：使用 special_notes_list
                notes_lines = _format_special_notes_multi(
                    score_stats.get("special_notes_list", []), n)
            if notes_lines:
                out.append("")
                out.extend(notes_lines)

        self._result_panel.set_summary("\n".join(out))
        if tables:
            self._result_panel.set_tables(tables)

    def _display_error(self, msg):
        self._start_btn.config(state="normal")
        self._log_btn.config(state="normal")
        self._progress_var.set("错误!")
        self._result_panel.append_summary(f"\n❌ 演习出错:\n{msg}\n")

    def _start_single_battle_with_log(self):
        sel = self._get_selection()
        if not sel["friends"] or not sel["enemy_id"]:
            messagebox.showwarning("编队不完整", "请至少为己方选择1个角色，并选择敌方单位")
            return

        self._start_btn.config(state="disabled")
        self._log_btn.config(state="disabled")
        self._result_panel.clear()
        self._result_panel.append_summary("正在单次战术演习并生成日志...\n")

        thread = threading.Thread(target=self._run_single_with_log, args=(sel,), daemon=True)
        thread.start()

    def _run_single_with_log(self, sel):
        try:
            global_vals = self.app.global_tab.get_values()

            panel_config = self.app._build_panel_config_from_gui(global_vals)
            player_config = panel_config.get_player_config()
            lerp_data = self.app.data_loader.load_level_lerp_data()
            stat_calculator = StatCalculator(lerp_data, data_loader=self.app.data_loader)

            narrative = BattleNarrativeWriter()

            friend_positions = sel.get("friend_positions", sel.get("friends", []))
            bf = BattlefieldState()

            for i, cid in enumerate(friend_positions):
                if cid is not None:
                    u = self.app._create_unit(panel_config, player_config, stat_calculator,
                                              cid, Side.ALLY, GRID_ALLY_POSITIONS[i])
                    if u:
                        bf.add_unit(u)

            enemy_data = self._get_enemy_entry(sel["enemy_id"])
            if enemy_data:
                enemy_unit = self._create_tactical_enemy(enemy_data, bf)
                if enemy_unit:
                    bf.add_unit(enemy_unit)

            bf.memory_cards = self.app.team_tab._build_memory_cards(sel.get("mems_friend", []))

            seed = int(time.time() * 1000000) % (2**31)
            random.seed(seed)

            config = BattleConfig()
            config.max_turns = 5
            config.enable_rdps = global_vals.get("enable_rdps", True)
            config.enable_rdps_tracking = True

            controller = TacticalExerciseController(bf, data_loader=self.app.data_loader,
                                                    config=config, narrative=narrative)
            result = controller.execute_battle()

            log_dir = _BASE_PATH / "data" / "battle_logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / f"tactical_exercise_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            narrative.write(str(log_path))

            winner_text = "胜利" if result['winner'] == 'FRIEND' else ("败北" if result['winner'] == 'ENEMY' else "超时")
            stages = result.get("stages_cleared", 0)
            turns = result["total_turns"]
            score_data = result.get("score")
            rdps_data = result.get("rdps")
            tracking_log = result.get("rdps_tracking_log") or []
            special_notes = result.get("special_notes")

            self.app.root.after(0, lambda: self._display_single_result(
                winner_text, stages, turns, str(log_path), score_data, rdps_data, tracking_log, special_notes))
        except Exception as e:
            import traceback
            err_msg = str(e) + "\n" + traceback.format_exc()
            self.app.root.after(0, lambda msg=err_msg: self._display_error(msg))

    def _display_single_result(self, winner_text, stages, turns, log_path, score_data=None, rdps_data=None, tracking_log=None, special_notes=None):
        self._start_btn.config(state="normal")
        self._log_btn.config(state="normal")
        if tracking_log is not None:
            self._rdps_tracking_log = tracking_log
        self._progress_var.set("完成!")
        self._result_panel.clear()
        out = []
        out.append("=" * 60)
        out.append(f"  战术演习结果: {winner_text}")
        out.append(f"  清除阶段数: {stages}")
        out.append(f"  总回合数: {turns}")
        out.append(f"  日志文件: {log_path}")
        if tracking_log:
            out.append(f"  RDPS追踪日志: {len(tracking_log)} 行（可点击\"导出RDPS日志\"按钮导出）")
        out.append("=" * 60)
        tables = []
        if score_data:
            self._append_score_display(out, score_data, tables)

        if rdps_data:
            out.append(_build_rdps_summary(rdps_data))
            tables.extend(_build_rdps_tables(rdps_data))

        # 特殊备注信息（心色EX / 隣歩む想いAS2 追踪）
        notes_lines = _format_special_notes_single(special_notes)
        if notes_lines:
            out.append("")
            out.extend(notes_lines)

        self._result_panel.set_summary("\n".join(out))
        if tables:
            self._result_panel.set_tables(tables)

    def _append_score_display(self, out: list, score_data: dict, tables: list = None):
        """追加计分统计到输出列表

        Args:
            out: 摘要文本行列表
            score_data: 计分数据
            tables: 角色明细表数据列表（可选，传入则用Treeview表格呈现角色明细）
        """
        out.append("")
        out.append("─" * 60)
        out.append(f"  【计分统计】")
        out.append(f"  总得分: {score_data.get('total_score', 0):,}")
        out.append(f"")
        out.append(f"  得分明细:")
        out.append(f"    对敌方造成伤害: +{score_data.get('total_damage_to_enemies', 0):,}")
        out.append(f"    敌方受到回复:   -{score_data.get('enemy_healing_received', 0):,}")
        out.append("")

        # 我方统计
        out.append(f"  【我方合计】")
        out.append(f"    造成伤害: {score_data.get('ally_total_damage_dealt', 0):,}")
        out.append(f"    受到伤害: {score_data.get('ally_total_damage_received', 0):,}")
        out.append(f"    提供回复: {score_data.get('ally_total_hp_healed', 0):,}")
        out.append("")

        # 敌方统计
        out.append(f"  【敌方合计】")
        out.append(f"    造成伤害: {score_data.get('enemy_total_damage_dealt', 0):,}")
        out.append(f"    受到伤害: {score_data.get('enemy_total_damage_received', 0):,}")
        out.append(f"    提供回复: {score_data.get('enemy_total_hp_healed', 0):,}")
        out.append("")

        # 单位明细：转为 Treeview 表格（角色 / 造成伤害 / 受到伤害 / 提供回复）
        unit_stats = score_data.get("unit_stats", {})
        ally_units = {uid: s for uid, s in unit_stats.items() if s.get("side") == "ally"}
        enemy_units = {uid: s for uid, s in unit_stats.items() if s.get("side") == "enemy"}

        if tables is not None:
            # 角色明细用 Treeview 表格呈现（含存活/阵亡状态）
            columns = ["角色", "造成伤害", "受到伤害", "提供回复", "状态"]
            col_widths = [135, 120, 120, 120, 50]
            col_aligns = ["w", "e", "e", "e", "center"]

            if ally_units:
                ally_rows = []
                for uid, s in ally_units.items():
                    name = s.get("name", uid)[:18]
                    status = "存活" if s.get("alive") else "阵亡"
                    ally_rows.append([name,
                                      f"{s.get('damage_dealt', 0):,}",
                                      f"{s.get('damage_received', 0):,}",
                                      f"{s.get('hp_healed', 0):,}",
                                      status])
                tables.append({"title": "我方角色明细", "columns": columns,
                               "rows": ally_rows, "col_widths": col_widths,
                               "col_aligns": col_aligns})

            if enemy_units:
                enemy_rows = []
                for uid, s in enemy_units.items():
                    name = s.get("name", uid)[:18]
                    status = "存活" if s.get("alive") else "阵亡"
                    enemy_rows.append([name,
                                       f"{s.get('damage_dealt', 0):,}",
                                       f"{s.get('damage_received', 0):,}",
                                       f"{s.get('hp_healed', 0):,}",
                                       status])
                tables.append({"title": "敌方角色明细", "columns": columns,
                               "rows": enemy_rows, "col_widths": col_widths,
                               "col_aligns": col_aligns})
        else:
            # 回退：以文本形式输出角色明细（含存活/阵亡状态）
            if ally_units:
                out.append(f"  【我方角色明细】")
                out.append(f"    {_cjk_fit('角色', 20)} {'造成伤害':>12} {'受到伤害':>12} {'提供回复':>12} {'状态':>6}")
                for uid, s in ally_units.items():
                    name = s.get("name", uid)[:18]
                    status = "存活" if s.get("alive") else "阵亡"
                    out.append(f"    {_cjk_fit(name, 20)} {s['damage_dealt']:>12,} {s['damage_received']:>12,} {s['hp_healed']:>12,} {status:>6}")

            if enemy_units:
                out.append(f"")
                out.append(f"  【敌方角色明细】")
                out.append(f"    {_cjk_fit('角色', 20)} {'造成伤害':>12} {'受到伤害':>12} {'提供回复':>12} {'状态':>6}")
                for uid, s in enemy_units.items():
                    name = s.get("name", uid)[:18]
                    status = "存活" if s.get("alive") else "阵亡"
                    out.append(f"    {_cjk_fit(name, 20)} {s['damage_dealt']:>12,} {s['damage_received']:>12,} {s['hp_healed']:>12,} {status:>6}")

        out.append("─" * 60)

    def _append_multi_score_display(self, out: list, score_stats: dict, n: int, tables: list = None):
        """追加多场模拟计分统计到输出列表"""
        out.append("")
        out.append("─" * 60)
        out.append(f"  【计分统计 ({n} 场平均值)】")
        out.append(f"  场均得分: {score_stats.get('mean_score', 0):,.1f}")
        out.append(f"")
        out.append(f"  得分分布:")
        out.append(f"    最高分: {score_stats.get('max_score', 0):,}")
        out.append(f"    最低分: {score_stats.get('min_score', 0):,}")
        out.append(f"    Q1 (第25百分位): {score_stats.get('q1_score', 0):,.1f}")
        out.append(f"    Q3 (第75百分位): {score_stats.get('q3_score', 0):,.1f}")
        out.append(f"    标准差: {score_stats.get('stdev_score', 0):,.1f}")
        out.append(f"    Roll5期望 (每日5次取最高): {score_stats.get('roll5_mean', 0):,.0f}")
        out.append(f"")

        # 得分区间分布：每1000万（1kw）一档的概率分布
        dist = score_stats.get("score_distribution") or []
        if dist:
            bucket_size = score_stats.get("bucket_size", 10_000_000)
            total = sum(c for _, c in dist)
            out.append(f"  得分区间分布 (每{self._format_score_count(bucket_size)}一档, 共{total}场):")
            for lo, cnt in dist:
                pct = cnt / total * 100 if total else 0.0
                label = _cjk_fit(self._format_score_bucket(lo, bucket_size), 16)
                out.append(f"    {label} {cnt:>5} 场 ({pct:5.1f}%)")
            out.append(f"")

        # 得分明细（平均值）
        out.append(f"  得分明细（场均）:")
        out.append(f"    对敌方造成伤害: +{score_stats.get('mean_damage_to_enemies', 0):,.1f}")
        out.append(f"    敌方受到回复:   -{score_stats.get('mean_enemy_healing_received', 0):,.1f}")
        out.append("")

        # 我方统计（平均值）
        out.append(f"  【我方合计（场均）】")
        out.append(f"    造成伤害: {score_stats.get('mean_ally_damage', 0):,.1f}")
        out.append(f"    受到伤害: {score_stats.get('mean_ally_received', 0):,.1f}")
        out.append(f"    提供回复: {score_stats.get('mean_ally_healed', 0):,.1f}")
        out.append("")

        # 敌方统计（平均值）
        out.append(f"  【敌方合计（场均）】")
        out.append(f"    造成伤害: {score_stats.get('mean_enemy_damage', 0):,.1f}")
        out.append(f"    受到伤害: {score_stats.get('mean_enemy_received', 0):,.1f}")
        out.append(f"    提供回复: {score_stats.get('mean_enemy_healed', 0):,.1f}")
        out.append("")

        # 特殊值日志导出提示
        out.append(f"  ── 特殊值日志导出 ──")
        max_rec = score_stats.get("max_record")
        min_rec = score_stats.get("min_record")
        q1_rec = score_stats.get("q1_record")
        q3_rec = score_stats.get("q3_record")
        if max_rec:
            out.append(f"    最高分: {max_rec[0]:,} (第{max_rec[1]+1}场)")
        if min_rec:
            out.append(f"    最低分: {min_rec[0]:,} (第{min_rec[1]+1}场)")
        if q1_rec:
            out.append(f"    Q1分数: {q1_rec[0]:,} (第{q1_rec[1]+1}场)")
        if q3_rec:
            out.append(f"    Q3分数: {q3_rec[0]:,} (第{q3_rec[1]+1}场)")
        out.append(f"    （点击下方按钮导出对应战斗日志）")
        out.append("─" * 60)

        # 存储导出所需的上下文
        self._score_stats_cache = score_stats

        # 角色明细表格（场均）：聚合 all_unit_stats（含存活率）
        if tables is not None:
            all_unit_stats = score_stats.get("all_unit_stats", [])
            if all_unit_stats:
                ally_agg: Dict[str, Dict[str, Any]] = {}
                enemy_agg: Dict[str, Dict[str, Any]] = {}
                for unit_stats in all_unit_stats:
                    for uid, s in unit_stats.items():
                        side = s.get("side", "ally")
                        target = ally_agg if side == "ally" else enemy_agg
                        if uid not in target:
                            target[uid] = {"name": s.get("name", uid),
                                           "damage_dealt": 0, "damage_received": 0,
                                           "hp_healed": 0, "survivals": 0, "deaths": 0}
                        target[uid]["damage_dealt"] += s.get("damage_dealt", 0)
                        target[uid]["damage_received"] += s.get("damage_received", 0)
                        target[uid]["hp_healed"] += s.get("hp_healed", 0)
                        if s.get("alive"):
                            target[uid]["survivals"] += 1
                        else:
                            target[uid]["deaths"] += 1

                columns = ["角色", "造成伤害", "受到伤害", "提供回复", "存活率"]
                col_widths = [135, 120, 120, 120, 70]
                col_aligns = ["w", "e", "e", "e", "center"]

                if ally_agg:
                    ally_rows = []
                    for uid, s in ally_agg.items():
                        surv = s["survivals"]
                        death = s["deaths"]
                        sr = surv / (surv + death) * 100 if (surv + death) else 0
                        ally_rows.append([s["name"][:18],
                                          f"{s['damage_dealt'] / n:,.1f}",
                                          f"{s['damage_received'] / n:,.1f}",
                                          f"{s['hp_healed'] / n:,.1f}",
                                          f"{sr:.1f}%"])
                    tables.append({"title": "我方角色明细(场均)", "columns": columns,
                                   "rows": ally_rows, "col_widths": col_widths,
                                   "col_aligns": col_aligns})

                if enemy_agg:
                    enemy_rows = []
                    for uid, s in enemy_agg.items():
                        surv = s["survivals"]
                        death = s["deaths"]
                        sr = surv / (surv + death) * 100 if (surv + death) else 0
                        enemy_rows.append([s["name"][:18],
                                           f"{s['damage_dealt'] / n:,.1f}",
                                           f"{s['damage_received'] / n:,.1f}",
                                           f"{s['hp_healed'] / n:,.1f}",
                                           f"{sr:.1f}%"])
                    tables.append({"title": "敌方角色明细(场均)", "columns": columns,
                                   "rows": enemy_rows, "col_widths": col_widths,
                                   "col_aligns": col_aligns})

    @staticmethod
    def _format_score_count(v: int) -> str:
        """分数格式化为可读单位（万/亿）"""
        if v >= 100_000_000:
            return f"{v / 100_000_000:g}亿"
        return f"{v // 10_000:,}万"

    @classmethod
    def _format_score_bucket(cls, lo: int, bucket_size: int) -> str:
        """格式化得分区间标签，如 1000万~2000万 / 1.0亿~1.1亿"""
        return f"{cls._format_score_count(lo)}~{cls._format_score_count(lo + bucket_size)}"

    @staticmethod
    def _calculate_quantile(data: list, q: float) -> float:
        """计算分位数（线性插值法）。委托 `gui.widgets.battle_stats.quantile`。

        Args:
            data: 排序后的数值列表
            q: 分位点（0.0 ~ 1.0）
        """
        from gui.widgets.battle_stats import quantile as _quantile
        return _quantile(data, q)

    @staticmethod
    def _find_quantile_record(sorted_records: list, q: float):
        """在排序后的记录列表中查找最接近指定分位数的记录

        Args:
            sorted_records: 按分数排序的 [(score, run_idx, seed, result), ...]
            q: 分位点

        Returns:
            最接近该分位数的记录元组
        """
        if not sorted_records:
            return None
        n = len(sorted_records)
        idx = int(q * (n - 1))
        idx = max(0, min(idx, n - 1))
        return sorted_records[idx]

    def _compute_score_statistics(self, all_scores, all_ally_damage, all_ally_received,
                                   all_ally_healed, all_enemy_damage, all_enemy_received,
                                   all_enemy_healed, all_enemy_healing_received) -> dict:
        """计算多场模拟的得分统计

        Returns:
            包含各类统计值的字典
        """
        sorted_scores = sorted(all_scores)

        def _mean(lst):
            return sum(lst) / len(lst) if lst else 0.0

        def _stdev(lst, mean_val):
            return _stats.stdev(lst, mean_val)

        mean_score = _mean(all_scores)

        # Roll5 期望（公式见 gui/widgets/battle_stats.py，与其它 Tab 共用一份实现）
        roll5_mean = _stats.roll5_expectation(all_scores)

        # 得分区间分布：每1000万（1kw）一档，覆盖最低分到最高分的连续区间
        bucket_size = _stats.DEFAULT_BUCKET_SIZE
        score_distribution = _stats.distribution(all_scores, bucket_size)

        return {
            "mean_score": mean_score,
            "max_score": max(all_scores),
            "min_score": min(all_scores),
            "q1_score": self._calculate_quantile(sorted_scores, 0.25),
            "q3_score": self._calculate_quantile(sorted_scores, 0.75),
            "stdev_score": _stdev(all_scores, mean_score),
            "roll5_mean": roll5_mean,
            "score_distribution": score_distribution,
            "bucket_size": bucket_size,
            "mean_damage_to_enemies": _mean(all_ally_damage),
            "mean_enemy_healing_received": _mean(all_enemy_healing_received),
            "mean_ally_damage": _mean(all_ally_damage),
            "mean_ally_received": _mean(all_ally_received),
            "mean_ally_healed": _mean(all_ally_healed),
            "mean_enemy_damage": _mean(all_enemy_damage),
            "mean_enemy_received": _mean(all_enemy_received),
            "mean_enemy_healed": _mean(all_enemy_healed),
        }

    def _export_special_log(self, record, log_label: str, sel: dict):
        """导出特殊值对应的战斗日志

        Args:
            record: (score, run_idx, seed, result) 元组
            log_label: 日志标签（如 "最高分"、"Q1"）
            sel: 编队选择信息
        """
        if not record:
            messagebox.showwarning("无数据", f"没有可导出的{log_label}记录")
            return

        score, run_idx, seed, _ = record

        log_dir = _BASE_PATH / "data" / "battle_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"tactical_exercise_{log_label}_{score}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"

        self._start_btn.config(state="disabled")
        self._log_btn.config(state="disabled")
        self._progress_var.set(f"正在导出{log_label}日志...")

        def _do_export():
            try:
                # 先创建panel_config等（与批量运行一致，在seed之前）
                global_vals = self.app.global_tab.get_values()
                panel_config = self.app._build_panel_config_from_gui(global_vals)
                player_config = panel_config.get_player_config()
                lerp_data = self.app.data_loader.load_level_lerp_data()
                stat_calculator = StatCalculator(lerp_data, data_loader=self.app.data_loader)
                narrative = BattleNarrativeWriter()

                # seed在创建单位之前（与批量运行路径一致）
                random.seed(seed)

                friend_positions = sel.get("friend_positions", sel.get("friends", []))
                bf = BattlefieldState()

                for i, cid in enumerate(friend_positions):
                    if cid is not None:
                        u = self.app._create_unit(panel_config, player_config, stat_calculator,
                                                  cid, Side.ALLY, GRID_ALLY_POSITIONS[i])
                        if u:
                            bf.add_unit(u)

                enemy_data = self._get_enemy_entry(sel["enemy_id"])
                if enemy_data:
                    enemy_unit = self._create_tactical_enemy(enemy_data, bf)
                    if enemy_unit:
                        bf.add_unit(enemy_unit)

                bf.memory_cards = self.app.team_tab._build_memory_cards(
                    sel.get("mems_friend", []))

                config = BattleConfig()
                config.max_turns = 5

                controller = TacticalExerciseController(bf, data_loader=self.app.data_loader,
                                                        config=config, narrative=narrative)
                result = controller.execute_battle()
                narrative.write(str(log_path))

                score_data = result.get("score", {})
                export_score = score_data.get("total_score", 0) if score_data else 0
                stages = result.get("stages_cleared", 0)

                def _on_done():
                    self._start_btn.config(state="normal")
                    self._log_btn.config(state="normal")
                    self._progress_var.set("完成!")
                    msg = (f"{log_label}日志已导出:\n{log_path}\n"
                           f"得分: {export_score:,}  阶段: {stages}")
                    if export_score != score:
                        msg += f"\n⚠ 注意: 导出得分({export_score:,})与记录得分({score:,})不一致，可能是计分逻辑已更新"
                    self._result_panel.append_summary(f"\n{msg}\n")

                self.app.root.after(0, _on_done)
            except Exception as e:
                import traceback
                err_msg = str(e) + "\n" + traceback.format_exc()

                def _on_err():
                    self._start_btn.config(state="normal")
                    self._log_btn.config(state="normal")
                    self._progress_var.set("错误!")
                    self._result_panel.append_summary(f"\n❌ 导出{log_label}日志出错:\n{err_msg}\n")

                self.app.root.after(0, _on_err)

        thread = threading.Thread(target=_do_export, daemon=True)
        thread.start()

    def _export_max_log(self):
        """导出最高分日志"""
        cache = getattr(self, '_score_stats_cache', {})
        rec = cache.get("max_record")
        sel = cache.get("sel")
        if rec and sel:
            self._export_special_log(rec, "最高分", sel)

    def _export_min_log(self):
        """导出最低分日志"""
        cache = getattr(self, '_score_stats_cache', {})
        rec = cache.get("min_record")
        sel = cache.get("sel")
        if rec and sel:
            self._export_special_log(rec, "最低分", sel)

    def _export_q1_log(self):
        """导出Q1分日志"""
        cache = getattr(self, '_score_stats_cache', {})
        rec = cache.get("q1_record")
        sel = cache.get("sel")
        if rec and sel:
            self._export_special_log(rec, "Q1", sel)

    def _export_q3_log(self):
        """导出Q3分日志"""
        cache = getattr(self, '_score_stats_cache', {})
        rec = cache.get("q3_record")
        sel = cache.get("sel")
        if rec and sel:
            self._export_special_log(rec, "Q3", sel)

    # ── 配置预设管理 ──

    def _refresh_tactical_presets(self):
        """刷新战术演习预设列表"""
        self._tactical_preset_listbox.delete(0, tk.END)
        TACTICAL_PRESET_DIR.mkdir(parents=True, exist_ok=True)
        for f in sorted(TACTICAL_PRESET_DIR.glob("*.json")):
            self._tactical_preset_listbox.insert(tk.END, f.stem)

    def _save_tactical_preset(self):
        """保存战术演习配置"""
        name = self._tactical_preset_name_var.get().strip()
        if not name:
            messagebox.showwarning("名称", "请输入预设名称")
            return

        sel = self._get_selection()
        TACTICAL_PRESET_DIR.mkdir(parents=True, exist_ok=True)
        path = TACTICAL_PRESET_DIR / f"{name}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(sel, f, ensure_ascii=False, indent=2)
        self._refresh_tactical_presets()
        messagebox.showinfo("保存", f"战术演习配置 '{name}' 已保存")

    def _load_tactical_preset(self):
        """加载战术演习配置"""
        sel_idx = self._tactical_preset_listbox.curselection()
        if not sel_idx:
            return
        name = self._tactical_preset_listbox.get(sel_idx[0])
        path = TACTICAL_PRESET_DIR / f"{name}.json"
        if not path.exists():
            return
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        # 加载己方编队
        friend_positions = data.get("friend_positions")
        if friend_positions is not None:
            for i, cid in enumerate(friend_positions):
                if i < len(self.friend_slots):
                    if cid is not None:
                        self._set_slot_char(self.friend_slots[i], cid)
                    else:
                        self._clear_slot(self.friend_slots[i])
            for i in range(len(friend_positions), len(self.friend_slots)):
                self._clear_slot(self.friend_slots[i])
        else:
            for i, cid in enumerate(data.get("friends", [])):
                if i < len(self.friend_slots):
                    self._set_slot_char(self.friend_slots[i], cid)
            for i in range(len(data.get("friends", [])), len(self.friend_slots)):
                self._clear_slot(self.friend_slots[i])

        # 加载敌方选择（真实敌方或自定义木桩负 ID）
        enemy_id = data.get("enemy_id")
        if enemy_id is not None and self._get_enemy_entry(enemy_id) is not None:
            self._on_enemy_select(enemy_id)

        # 加载回忆卡
        mem_friend_positions = data.get("mem_friend_positions")
        if mem_friend_positions is not None:
            for i, mem_entry in enumerate(mem_friend_positions):
                if i < len(self.mem_friend_slots):
                    mid = self._parse_memory_card_id(mem_entry) if mem_entry else None
                    if mid is not None:
                        self._set_mem_slot(i, mid)
                    else:
                        self._clear_mem_slot(i)
            for i in range(len(mem_friend_positions), len(self.mem_friend_slots)):
                self._clear_mem_slot(i)
        else:
            mems = data.get("mems_friend", [])
            for i, mem_entry in enumerate(mems):
                if i < len(self.mem_friend_slots):
                    mid = self._parse_memory_card_id(mem_entry) if mem_entry else None
                    if mid is not None:
                        self._set_mem_slot(i, mid)
                    else:
                        self._clear_mem_slot(i)
            for i in range(len(mems), len(self.mem_friend_slots)):
                self._clear_mem_slot(i)

    def _delete_tactical_preset(self):
        """删除战术演习配置"""
        sel_idx = self._tactical_preset_listbox.curselection()
        if not sel_idx:
            return
        name = self._tactical_preset_listbox.get(sel_idx[0])
        path = TACTICAL_PRESET_DIR / f"{name}.json"
        if path.exists():
            os.remove(path)
            self._refresh_tactical_presets()
