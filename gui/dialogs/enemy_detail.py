# -*- coding: utf-8 -*-
"""敌方详情弹窗：显示敌方各项属性和技能。

从 gui_app.py 抽取。
"""

import os
import tkinter as tk
from tkinter import ttk
from typing import Dict, Any, Optional

from gui.constants import (
    ELEMENT_NAMES,
    CHAR_TYPE_NAMES,
    ROLE_TYPE_NAMES,
    RARITY_NAMES,
    ENEMY_IMAGE_DIR,
    AVATAR_DIR,
)
from gui.widgets.modal import _bind_modal_minimize_restore
from src.utils.constants import ENEMY_MAX_SKILL_LEVEL, enemy_skill_levels


class EnemyDetailDialog(tk.Toplevel):
    """敌方详情弹窗：显示敌方各项属性和技能（参考角色页角色信息显示）"""

    # 敌方位置名称映射
    POSITION_NAMES = {1: "左前", 2: "中前", 3: "右前", 4: "左后", 5: "中后", 6: "右后"}

    def __init__(self, parent, app, enemy_data: Dict[str, Any], title="敌方详情",
                 stats_override: Optional[Dict[str, Any]] = None,
                 avatar_cid: Optional[int] = None,
                 meta_lines: Optional[list] = None):
        """
        Args:
            enemy_data: 敌方条目（需含 name/hp/attack/defense/speed/critical_rate/
                attribute/type/role_type/rarity/action_point/passive_point/skill_ids）
            stats_override: 覆盖显示用的面板数值（如战术演习的阶段加成后数值）。
                只影响展示，不改变 enemy_data 原始值。
            avatar_cid: 指定用 roles/avatars 目录下的同名角色头像 ID。
                缺省时按 enemy_data["model_asset_id"] 去 enemies（横版）目录取图。
            meta_lines: 追加显示在基本信息区的额外行（如「阶段: 5」）。
        """
        super().__init__(parent)
        self.app = app
        self.enemy_data = enemy_data
        self._stats_override = stats_override or {}
        self._avatar_cid = avatar_cid
        self._meta_lines = meta_lines or []
        self._avatar_photo = None  # 保持头像引用避免被GC回收

        self.title(title)
        self.transient(parent)
        self.grab_set()
        _bind_modal_minimize_restore(self, parent)
        self.resizable(True, True)
        self.geometry("640x720")
        self.minsize(520, 600)

        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # 居中于父窗口
        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        w, h = self.winfo_width(), self.winfo_height()
        self.geometry(f"+{px + (pw - w) // 2}+{py + (ph - h) // 2}")

    def _build(self):
        s = self.app._get_scheme()
        self.configure(bg=s["bg"])

        # ── 可滚动内容容器 ──
        scroll_outer = tk.Frame(self, bg=s["bg"])
        scroll_outer.pack(fill="both", expand=True)
        self._scroll_canvas = tk.Canvas(scroll_outer, bg=s["bg"], highlightthickness=0)
        scrollbar = ttk.Scrollbar(scroll_outer, orient="vertical",
                                   command=self._scroll_canvas.yview)
        self._scroll_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._scroll_canvas.pack(side=tk.LEFT, fill="both", expand=True)

        # 内容载体
        content = tk.Frame(self._scroll_canvas, bg=s["bg"])
        self._scroll_canvas_window = self._scroll_canvas.create_window(
            (0, 0), window=content, anchor="nw")
        content.bind("<Configure>",
                      lambda e: self._scroll_canvas.configure(
                          scrollregion=self._scroll_canvas.bbox("all")))
        self._scroll_canvas.bind("<Configure>", self._on_scroll_canvas_resize)

        # 鼠标滚轮支持
        def _bind_mw(e):
            self._scroll_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")

        def _enter(e):
            self._scroll_canvas.bind_all("<MouseWheel>", _bind_mw)

        def _leave(e):
            self._scroll_canvas.unbind_all("<MouseWheel>")

        self._scroll_canvas.bind("<Enter>", _enter)
        self._scroll_canvas.bind("<Leave>", _leave)

        # ── 顶部：头像 + 基本信息 ──
        top_frame = tk.Frame(content, bg=s["bg"])
        top_frame.pack(fill="x", padx=10, pady=5)

        # 头像：按**原图实际宽高比**等比缩放，不硬压。
        # 两套素材比例差很大：
        #   enemies/（横版）300x144 = 2.08:1  → 展示区按 ~250x120
        #   avatars/（竖版）141x180 = 0.78:1  → 展示区按 ~150x190
        # 之前一律压成 250x120，竖版头像被横向拉伸变形。
        MAX_W, MAX_H = 250, 190
        avatar_path_kind, src_path = self._resolve_avatar_path()
        src_w, src_h = self._image_size(src_path) if src_path else (0, 0)

        if src_w > 0 and src_h > 0:
            # 只缩小、不放大：原图小于展示上限时保持原始像素尺寸，
            # 避免小图被拉糊（竖版 avatar 141x180 比 250x190 上限小）。
            scale = min(MAX_W / src_w, MAX_H / src_h, 1.0)
            AVATAR_W = max(1, int(src_w * scale))
            AVATAR_H = max(1, int(src_h * scale))
        else:
            AVATAR_W, AVATAR_H = 250, 120

        avatar_canvas = tk.Canvas(top_frame, width=AVATAR_W, height=AVATAR_H,
                                   bg=s["bg"], highlightthickness=0)
        avatar_canvas.pack(side=tk.LEFT, padx=(0, 10))

        photo = (self._load_avatar_by_cid(self._avatar_cid, AVATAR_W, AVATAR_H)
                 if self._avatar_cid
                 else self._load_enemy_avatar(
                     self.enemy_data.get("model_asset_id", ""), AVATAR_W, AVATAR_H))
        if photo:
            self._avatar_photo = photo
            avatar_canvas.create_image(AVATAR_W // 2, AVATAR_H // 2,
                                        image=photo, anchor="center")
        else:
            avatar_canvas.create_text(AVATAR_W // 2, AVATAR_H // 2, text="无头像",
                                       fill=s["border"],
                                       font=("Microsoft YaHei UI", 10))

        # 基本信息右侧
        info_frame = tk.Frame(top_frame, bg=s["bg"])
        info_frame.pack(side=tk.LEFT, fill="y")

        name = self.enemy_data.get("name", "???")

        # 站位：对抗压制战用 slot(1-6)，战术演习用 position(1-6)，两者同义。
        # 之前只认 slot，战术演习取不到就默认 1（显示成左前）。
        pos_num = self.enemy_data.get("position")
        if pos_num is None:
            pos_num = self.enemy_data.get("slot")
        pos_text = self.POSITION_NAMES.get(pos_num, "未知") if pos_num else "未知"

        ttk.Label(info_frame, text=name,
                   font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        # 等级：仅当条目**确实带 level** 时才显示。
        # 战术演习的敌方数据没有 level 字段（作战等级不参与模拟），
        # 之前 get("level", 1) 会凭空造出一个「等级: 1」的无用信息。
        level = self.enemy_data.get("level")
        if level is not None:
            ttk.Label(info_frame, text=f"等级: {level}",
                       font=("Microsoft YaHei UI", 10)).pack(anchor="w", pady=(5, 0))
        ttk.Label(info_frame, text=f"位置: {pos_text}",
                   font=("Microsoft YaHei UI", 10)).pack(anchor="w",
                   pady=(5, 0) if level is None else 0)
        for line in self._meta_lines:
            ttk.Label(info_frame, text=line,
                      font=("Microsoft YaHei UI", 10)).pack(anchor="w")

        # ── 中部：属性网格 ──
        stats_frame = ttk.LabelFrame(content, text="属性")
        stats_frame.pack(fill="x", padx=10, pady=5)

        def _stat(key, default=0):
            """优先取 stats_override（如阶段加成后数值），否则取原始条目。"""
            if key in self._stats_override:
                return self._stats_override[key]
            return self.enemy_data.get(key, default)

        hp = _stat("hp")
        attack = _stat("attack")
        defense = _stat("defense")
        speed = _stat("speed")
        crit = _stat("critical_rate")
        attribute = ELEMENT_NAMES.get(self.enemy_data.get("attribute", 0), "未知")
        char_type = CHAR_TYPE_NAMES.get(self.enemy_data.get("type", 0), "未知")
        role_type = ROLE_TYPE_NAMES.get(self.enemy_data.get("role_type", 0), "未知")
        rarity = RARITY_NAMES.get(self.enemy_data.get("rarity", 0), "未知")
        ap = self.enemy_data.get("action_point", 0)
        pp = self.enemy_data.get("passive_point", 0)

        stats = [
            ("HP", str(hp)), ("ATK", str(attack)), ("DEF", str(defense)),
            ("SPD", str(speed)), ("暴击率", f"{crit * 100:.1f}%"), ("属性", attribute),
            ("类型", char_type), ("定位", role_type), ("稀有度", rarity),
            ("AP", str(ap)), ("PP", str(pp)),
        ]
        # 敌方ID仅在开发者模式下显示
        if self.app.is_developer_mode():
            stats.append(("敌方ID", str(self.enemy_data.get("enemy_id", ""))))

        for i, (label, value) in enumerate(stats):
            r, c = divmod(i, 4)
            cell = ttk.Frame(stats_frame)
            cell.grid(row=r, column=c, padx=8, pady=3, sticky="w")
            ttk.Label(cell, text=f"{label}:",
                       font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
            ttk.Label(cell, text=value,
                       font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT, padx=(3, 0))

        # ── 底部：技能列表 ──
        skill_frame = ttk.LabelFrame(content, text="技能")
        skill_frame.pack(fill="x", padx=10, pady=5)

        self._render_skills(skill_frame)

        # ── 关闭按钮 ──
        btn_frame = ttk.Frame(content)
        btn_frame.pack(pady=8)
        ttk.Button(btn_frame, text="关闭", command=self._on_close, width=10).pack()

    def _on_scroll_canvas_resize(self, event):
        """滚动画布尺寸变化时，同步内容宽度"""
        self._scroll_canvas.itemconfig(self._scroll_canvas_window, width=event.width)

    def _resolve_avatar_path(self):
        """按优先级返回 (kind, path)：kind 为 'avatar'|'enemy'|None。

        与 _load_*_avatar 的取图顺序保持一致，供等比缩放读取原始尺寸。
        """
        if self._avatar_cid:
            p = AVATAR_DIR / f"{self._avatar_cid}.png"
            if p.exists():
                return "avatar", p
        model_id = self.enemy_data.get("model_asset_id", "")
        if model_id:
            p = ENEMY_IMAGE_DIR / f"{model_id}.png"
            if p.exists():
                return "enemy", p
        return None, None

    @staticmethod
    def _image_size(path):
        """读取图片原始宽高；失败返回 (0, 0)。"""
        try:
            from PIL import Image
            with Image.open(path) as im:
                return im.width, im.height
        except Exception:
            return 0, 0

    def _load_avatar_by_cid(self, cid: int, w: int, h: int):
        """加载同名角色竖版头像（avatars 目录，按角色 ID 命名）"""
        if not cid:
            return None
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

    def _load_enemy_avatar(self, model_asset_id: str, w: int, h: int):
        """加载敌方头像（按ModelAssetId命名，缩放到指定尺寸）"""
        if not model_asset_id:
            return None
        from PIL import Image
        avatar_path = ENEMY_IMAGE_DIR / f"{model_asset_id}.png"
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

    def _resolve_skill_levels(self):
        """解析各技能的显示等级 —— 与战斗引擎口径一致。

        优先级：
        1. 条目自带 skill_levels（对抗压制战有：EnemySkillMaster.Level）；
        2. 否则按引擎的敌方回退口径 enemy_skill_levels() ——
           取 SkillMaster 的 DefaultMaxLevel 并夹到 ENEMY_MAX_SKILL_LEVEL(=10)。

        不能简单 get("skill_levels", {}) 后回退到 1：战术演习的敌方条目根本没有
        这个字段（作战等级不参与模拟），那样会把所有技能显示成 Lv1，
        而实际战斗用的是 Lv10，导致弹窗里的数值和真实战斗对不上。
        """
        skill_ids = self.enemy_data.get("skill_ids", []) or []
        raw = self.enemy_data.get("skill_levels", {}) or {}
        levels = {}
        for sid in skill_ids:
            val = raw.get(str(sid), raw.get(sid))
            if val is not None:
                levels[sid] = int(val)
        missing = [sid for sid in skill_ids if sid not in levels]
        if missing:
            getter = getattr(self.app.data_loader, "get_skill_by_id", None)
            levels.update(enemy_skill_levels(missing, getter))
        return levels

    def _render_skills(self, parent):
        """渲染技能列表（参考CharacterParamsTab._render_skill_cards，只读版）"""
        s = self.app._get_scheme()
        skill_ids = self.enemy_data.get("skill_ids", [])
        levels = self._resolve_skill_levels()

        if not skill_ids:
            ttk.Label(parent, text="(无技能)",
                       font=("Microsoft YaHei UI", 9)).pack(padx=5, pady=5)
            return

        skill_type_names = {1: "AS", 2: "PS", 3: "EX"}
        cost_unit = {1: "AP", 2: "PP", 3: "EP"}

        for sid in skill_ids:
            skill = self.app.data_loader.get_skill_by_id(sid)
            if skill is None:
                # 技能找不到，仅显示ID
                card = ttk.Frame(parent, relief="groove", borderwidth=1)
                card.pack(fill="x", padx=3, pady=2)
                ttk.Label(card, text=f"[未知] 技能ID: {sid}",
                           font=("Microsoft YaHei UI", 9, "bold")).pack(
                    anchor="w", padx=5, pady=3)
                continue

            level = levels.get(sid, ENEMY_MAX_SKILL_LEVEL)

            card = ttk.Frame(parent, relief="groove", borderwidth=1)
            card.pack(fill="x", padx=3, pady=2)

            # 技能名称行
            info_frame = ttk.Frame(card)
            info_frame.pack(fill="x", padx=3, pady=(3, 0))

            stype = skill_type_names.get(skill.skill_type, str(skill.skill_type))
            ttk.Label(info_frame, text=f"[{stype}] {skill.name}",
                       font=("Microsoft YaHei UI", 9, "bold")).pack(side=tk.LEFT)

            # 消耗点数
            unit = cost_unit.get(skill.skill_type, "AP")
            ttk.Label(info_frame, text=f" | 消耗: {skill.resource_cost}{unit}",
                       font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT, padx=(5, 0))

            # 冷却信息
            if skill.cooldown:
                if skill.cooldown_update_timing == 1:
                    cd_text = f" | 冷却: {skill.cooldown}回合"
                elif skill.cooldown_update_timing == 2:
                    cd_text = f" | 冷却: {skill.cooldown}行动"
                else:
                    cd_text = f" | 冷却: {skill.cooldown}无"
            else:
                cd_text = " | 冷却: 无"
            ttk.Label(info_frame, text=cd_text,
                       font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT, padx=(5, 0))

            # 描述区域
            desc_text = self._format_skill_description(skill, level)
            desc_widget = tk.Text(card, wrap=tk.WORD,
                                   font=("Microsoft YaHei UI", 9),
                                   height=3, relief="flat", borderwidth=0,
                                   padx=5, pady=2,
                                   bg=s["input_bg"], fg=s["fg"],
                                   state="disabled")
            desc_widget.pack(fill="x", padx=5, pady=3)
            desc_widget.config(state="normal")
            desc_widget.insert("1.0", desc_text)
            desc_widget.config(state="disabled")

    def _format_skill_description(self, skill, level):
        """格式化技能描述，替换模板标签为实际数值"""
        template = skill.get_description_at_level(level)
        if not template:
            return "(无描述)"
        result = template
        for tag_name, tag in skill.template_tags.items():
            val = tag.get_value_at_level(level)
            if val == int(val):
                val_str = str(int(val))
            else:
                val_str = f"{val:.2f}".rstrip('0').rstrip('.')
            result = result.replace(f"{{{tag_name}}}", val_str)
        return result

    def _on_close(self):
        self.destroy()
