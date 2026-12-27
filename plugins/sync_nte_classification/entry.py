"""异环角色分类同步（d3dxSkinManage-Plus 版）。

仅用于游戏「异环」（硬编码）。仅手动触发：分类树右键菜单命令
（sync_nte_classification.sync_now），在宿主后台任务中拉取 Everness wiki
异环角色列表，与当前分类树对比：
  - 缺失的「异能·X」顶层分类先自动补建（node_type=category）；
  - 缺失的角色基础名 → 在对应「异能·X」分类下创建 character 节点；
  - 缺失的「角色名·皮肤名」→ 在角色节点下创建 character 子节点（默认皮肤不建）；
  - 新增角色节点创建时下载全身立绘头像（设置 thumb_field，默认 iconGacha）转为 png；
只增不删不改已有节点；界面排序由宿主按名称自然排序，无需额外处理。
"""

from __future__ import annotations

import io
import json
import os
import urllib.request

from PIL import Image

from src.plugin_sdk import BackgroundTask, PluginBase, PluginContext, TaskResult

API_URL = "https://api.everness.info/data/main/zh-Hans/espers.json"
ICON_BASE = "https://api.everness.info/data/assets/"
CLASS_PREFIX = "异能·"
EXCLUDE_NAMES = {"「零」"}  # 「零」为鉴定师，不属于异能六分类
SKIP_DEFAULT_FASHION = True
RETRIES = 3
TIMEOUT = 15
USER_AGENT = "Mozilla/5.0 (d3dxSkinManage-Plus sync_nte_classification)"
COMMAND_ID = "sync_nte_classification.sync_now"  # 与 plugin.json contributes.commands 一致
TARGET_GAME_ID = "异环"  # 插件仅支持该游戏，硬编码不设设置项


def _icon_url(raw: str) -> str:
    """把 /Game/UI/... 资源路径转成 CDN webp 地址。"""
    if not raw:
        return ""
    path = str(raw).replace("\\", "/")
    for prefix in ("/Game/UI_Icon/", "/Game/UI/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    path = path.lstrip("/")
    if not path:
        return ""
    if not path.lower().endswith(".webp"):
        path += ".webp"
    return ICON_BASE + path


def _fetch_wiki() -> list:
    last_err = None
    for _ in range(RETRIES):
        try:
            request = urllib.request.Request(API_URL, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                data = json.loads(response.read().decode("utf-8"))
            if not isinstance(data, list) or len(data) < 20:
                raise ValueError(f"wiki 数据不完整（{len(data) if isinstance(data, list) else '?'} 条）")
            return data
        except Exception as error:  # noqa: BLE001 - 网络/数据异常统一重试后放弃
            last_err = error
    raise RuntimeError(f"获取角色列表失败（已重试 {RETRIES} 次）: {last_err}")


def _download_any(urls: tuple) -> bytes:
    """按候选顺序下载，单张重试 RETRIES 次；全部失败抛错（如 404 换下一候选）。"""
    last_err = None
    for url in urls:
        for _ in range(RETRIES):
            try:
                request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                    return response.read()
            except Exception as error:  # noqa: BLE001 - 瞬时错误重试同一候选
                last_err = error
    raise RuntimeError(f"缩略图下载失败: {last_err}")


def _cap_image(image: Image.Image, max_side: int = 1024) -> Image.Image:
    """长边超过 max_side 时等比缩小（portraitImg 2160 档立绘作为节点资产过大）。"""
    width, height = image.size
    side = max(width, height)
    if side > max_side:
        scale = max_side / side
        image = image.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))), Image.LANCZOS
        )
    return image


def _compute_plan(wiki: list, chars: list) -> list:
    """对比 wiki 与当前分类节点快照，返回待创建分组列表。

    chars: [{"id","name","parent_id","node_type"}]（宿主线程捕获的只读快照）。
    """
    existing = {item["name"]: item for item in chars}
    categories = {item["name"]: item for item in chars if item["node_type"] == "category"}
    seen = set()
    plan = []
    for character in wiki or []:
        name = character.get("name")
        if not name or name in EXCLUDE_NAMES:
            continue
        elements = character.get("element") or []
        element = elements[0].get("name") if elements else None
        if not element:
            continue
        category_name = f"{CLASS_PREFIX}{element}"
        category = categories.get(category_name)
        base_missing = name not in existing
        skins = []
        for fashion in character.get("fashion") or []:
            if SKIP_DEFAULT_FASHION and fashion.get("isDefault"):
                continue
            skin_name = fashion.get("name")
            if not skin_name:
                continue
            line = f"{name}·{skin_name}"
            if line not in existing and line not in seen:
                skins.append(line)
                seen.add(line)
        if not base_missing and not skins:
            continue
        plan.append(
            {
                "category_id": category["id"] if category else "",
                "category_name": category_name,
                "base": name if base_missing else "",
                "skins": skins,
                "skin_thumbs": {},
                "thumb": "",
            }
        )
    return plan


class Plugin(PluginBase):
    """订阅启动与切游戏事件，后台同步分类节点与头像。"""

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._active = True
        self._running = False
        self._task: BackgroundTask | None = None
        self._dlg = None
        self._dlg_label = None
        self._dlg_bar = None
        self._cancel_requested = False
        self._groups: list = []
        self._done_groups = 0
        ctx.commands.register(COMMAND_ID, self._on_sync_command)

    def deactivate(self) -> None:
        self._active = False
        if self._task is not None:
            self._task.cancel()
        self._task = None
        self._dlg = None
        self._dlg_label = None
        self._dlg_bar = None

    # ---- 触发 ----

    def _on_sync_command(self, *_args, **_kwargs) -> None:
        self._maybe_sync()

    def _maybe_sync(self) -> None:
        if not self._active:
            return
        ctx = self._ctx
        if self._running:
            ctx.ui.notify("同步任务已在进行中，请等待完成", "warning")
            return
        try:
            game_id = ctx.game.current_game_id()
            if not game_id or game_id != TARGET_GAME_ID:
                ctx.ui.notify(f"本插件仅用于游戏「{TARGET_GAME_ID}」，请先切换", "warning")
                return
            chars = [
                {
                    "id": character.id,
                    "name": character.name,
                    "parent_id": character.parent_id,
                    "node_type": character.node_type,
                }
                for character in ctx.game.get_characters()
            ]
            dry_run = bool(ctx.configuration.get("dry_run"))
            thumb_field = ctx.configuration.get("thumb_field") or "iconGacha"
            # 宿主线程取好存储目录传给 worker：worker 在后台线程，碰 ctx 接口会触发线程守卫。
            storage_dir = str(ctx.storage.dir)
        except Exception as error:  # noqa: BLE001 - 守卫阶段失败不打断宿主
            ctx.logger.error(f"同步守卫检查失败: {error}")
            return
        self._running = True
        self._cancel_requested = False
        worker = lambda task_context: self._worker(task_context, chars, dry_run, thumb_field, storage_dir)  # noqa: E731
        self._task = ctx.tasks.run(worker, title="同步异能者分类")
        # 先订进度再订完成：完成回调可能同步触发并清空 self._task。
        ctx.subscriptions.add(self._task.on_progress(self._on_task_progress))
        ctx.subscriptions.add(self._task.on_finished(self._on_task_finished))
        # 模态对话框的 exec() 会阻塞当前线程，必须在任务启动之后打开。
        self._open_progress_dialog()

    # ---- 进度弹框 ----

    def _open_progress_dialog(self) -> None:
        """展示模态进度弹框；无 PySide6 或缺 ui:views 权限时退回纯 notify 路径。"""
        ctx = self._ctx
        try:
            from PySide6.QtWidgets import QDialog, QLabel, QProgressBar, QVBoxLayout
        except Exception:  # noqa: BLE001 - 无界面环境没有 PySide6
            return
        try:
            widget = QDialog()
            layout = QVBoxLayout(widget)
            self._dlg_label = QLabel("正在准备同步任务…")
            self._dlg_bar = QProgressBar()
            self._dlg_bar.setRange(0, 100)
            self._dlg_bar.setValue(0)
            layout.addWidget(self._dlg_label)
            layout.addWidget(self._dlg_bar)
            dialog = ctx.ui.show_dialog(widget, title="异环角色分类同步", modal=True)
        except Exception as error:  # noqa: BLE001 - 弹框失败不影响同步本身
            ctx.logger.warning(f"进度弹框打开失败: {error}")
            self._dlg_label = None
            self._dlg_bar = None
            return
        if dialog is None:
            return
        self._dlg = dialog
        dialog.finished.connect(self._on_dialog_finished)

    def _set_progress(self, fraction: float, message: str) -> None:
        if self._dlg_label is None or self._dlg_bar is None:
            return
        try:
            self._dlg_label.setText(message or "")
            self._dlg_bar.setValue(max(0, min(100, int(round(fraction * 100)))))
        except Exception:  # noqa: BLE001 - 控件可能已销毁
            pass

    def _set_label(self, message: str) -> None:
        if self._dlg_label is None:
            return
        try:
            self._dlg_label.setText(message or "")
        except Exception:  # noqa: BLE001 - 控件可能已销毁
            pass

    def _finish_dialog(self, message: str) -> None:
        self._set_progress(1.0, message)

    def _on_dialog_finished(self, *_args) -> None:
        task = self._task
        self._dlg = None
        self._dlg_label = None
        self._dlg_bar = None
        if task is not None and not task.done:
            self._cancel_requested = True
            task.cancel()

    def _on_task_progress(self, progress) -> None:
        self._set_progress(progress.fraction, progress.message)

    # ---- 后台任务 ----

    def _worker(self, task_context, chars: list, dry_run: bool, thumb_field: str, storage_dir: str) -> dict:
        task_context.raise_if_cancelled()
        wiki = _fetch_wiki()
        plan = _compute_plan(wiki, chars)
        result = {
            "dry_run": dry_run,
            "plan": plan,
            "bases": 0,
            "skins": 0,
            "cat_ids": {item["name"]: item["id"] for item in chars if item["node_type"] == "category"},
        }
        attempt_total = sum(1 for group in plan if group["base"])
        if dry_run:
            task_context.report_progress(0.9, "预览模式：仅拉取角色清单")
        attempted = 0
        for group in plan:
            result["bases"] += 1 if group["base"] else 0
            result["skins"] += len(group["skins"])
            if dry_run or not group["base"]:
                continue
            attempted += 1
            task_context.report_progress(
                0.02 + 0.48 * attempted / max(1, attempt_total),
                f"下载头像 {attempted}/{attempt_total}",
            )
            order = tuple(dict.fromkeys((thumb_field, "iconGacha", "iconBig", "icon")))
            urls = []
            for field in order:
                for character in wiki:
                    if character.get("name") == group["base"]:
                        candidate = _icon_url(character.get(field))
                        if candidate and candidate not in urls:
                            urls.append(candidate)
                        break
            if not urls:
                self._ctx.logger.warning(f"角色 {group['base']} 无可用头像链接，跳过头像")
                continue
            task_context.raise_if_cancelled()
            try:
                raw = _download_any(tuple(urls))
                image = _cap_image(Image.open(io.BytesIO(raw)).convert("RGBA"))
                target = os.path.join(storage_dir, f"thumb_{group['base']}.png")
                image.save(target, "PNG")
                group["thumb"] = target
            except Exception as error:  # noqa: BLE001 - 单张头像失败不影响其余
                self._ctx.logger.warning(f"角色 {group['base']} 头像下载失败: {error}")
        # 皮肤缩略图：wiki 时装 portraitImg 高清立绘（_cap_image 缩到 1024 档），
        # 回退 headIconBig → headIcon → icon 方图。
        skin_urls = {}
        for character in wiki:
            cname = character.get("name")
            if not cname or cname in EXCLUDE_NAMES:
                continue
            for fashion in character.get("fashion") or []:
                fname = fashion.get("name")
                if not fname:
                    continue
                cands = []
                for field in ("portraitImg", "headIconBig", "headIcon", "icon"):
                    candidate = _icon_url(fashion.get(field))
                    if candidate and candidate not in cands:
                        cands.append(candidate)
                if cands:
                    skin_urls[f"{cname}·{fname}"] = tuple(cands)
        skin_total = sum(len(group["skins"]) for group in plan)
        done_skins = 0
        if not dry_run:
            for group in plan:
                for skin in group["skins"]:
                    skin_cands = skin_urls.get(skin, ())
                    if not skin_cands:
                        self._ctx.logger.warning(f"皮肤 {skin} 无可用缩略图链接，跳过缩略图")
                        continue
                    task_context.raise_if_cancelled()
                    done_skins += 1
                    task_context.report_progress(
                        0.5 + 0.4 * done_skins / max(1, skin_total),
                        f"下载皮肤缩略图 {done_skins}/{skin_total}",
                    )
                    try:
                        raw = _download_any(skin_cands)
                        image = _cap_image(Image.open(io.BytesIO(raw)).convert("RGBA"))
                        target = os.path.join(storage_dir, f"thumb_skin_{skin}.png")
                        image.save(target, "PNG")
                        group["skin_thumbs"][skin] = target
                    except Exception as error:  # noqa: BLE001 - 单张皮肤缩略图失败不影响其余
                        self._ctx.logger.warning(f"皮肤 {skin} 缩略图下载失败: {error}")
            task_context.report_progress(0.9, "头像下载完成")
        return result

    # ---- 宿主线程回调 ----

    def _on_task_finished(self, result: TaskResult) -> None:
        self._running = False
        self._task = None
        if not self._active:
            return
        ctx = self._ctx
        if result.cancelled:
            ctx.logger.info("异环角色分类同步已取消")
            self._set_label("已取消同步")
            return
        if not result.ok:
            ctx.logger.error(f"异环角色分类同步失败: {result.error}")
            ctx.ui.notify(f"异环角色分类同步失败：{result.error}", "error")
            self._set_label(f"同步失败：{result.error}")
            return
        value = result.value or {}
        plan = value.get("plan") or []
        if value.get("dry_run"):
            ctx.ui.notify(
                f"[预览] 将创建角色 {value.get('bases', 0)} 个、皮肤 {value.get('skins', 0)} 个",
                "info",
            )
            ctx.logger.info(f"预览：待创建角色 {value.get('bases', 0)}，皮肤 {value.get('skins', 0)}")
            self._finish_dialog(f"[预览] 将创建角色 {value.get('bases', 0)} 个、皮肤 {value.get('skins', 0)} 个")
            return
        if not plan:
            ctx.logger.info("分类已是最新，无需创建")
            self._finish_dialog("分类已是最新，无需创建")
            return
        self._groups = plan
        self._done_groups = 0
        self._cat_map = dict(value.get("cat_ids") or {})
        self._new_cats: list = []
        self._ensure_categories(plan)

    def _ensure_categories(self, plan: list) -> None:
        """先补建计划中缺失的顶层分类，再提交角色/皮肤节点。"""
        ctx = self._ctx
        missing = []
        seen = set()
        for group in plan:
            name = group["category_name"]
            if name not in self._cat_map and name not in seen:
                seen.add(name)
                missing.append(name)

        def step(index: int) -> None:
            if self._cancel_requested:
                ctx.logger.info("同步已取消")
                return
            if index >= len(missing):
                self._submit_groups()
                return
            name = missing[index]
            task = ctx.game.create_category(name, parent_id="", node_type="category", exist_ok=True)

            def callback(result, _name=name, _index=index) -> None:
                if result.ok:
                    self._cat_map[_name] = result.node_id
                    self._new_cats.append(_name)
                    ctx.logger.info(f"已补建分类 {_name}")
                else:
                    ctx.logger.error(f"补建分类 {_name} 失败: {result.error}")
                self._set_progress(
                    0.90 + 0.02 * (_index + 1) / max(1, len(missing)),
                    f"补建分类 {_index + 1}/{len(missing)}",
                )
                step(_index + 1)

            task.on_finished(callback)

        step(0)

    def _submit_groups(self) -> None:
        if self._cancel_requested:
            self._ctx.logger.info("同步已取消")
            return
        skipped = 0
        actionable = []
        for group in self._groups:
            category_id = group["category_id"] or self._cat_map.get(group["category_name"], "")
            if not category_id:
                skipped += 1
                self._ctx.logger.warning(
                    f"分类 {group['category_name']} 不可用，跳过 {group['base'] or group['skins']}"
                )
                continue
            group["category_id"] = category_id
            actionable.append(group)
        self._groups = actionable
        if not actionable:
            self._finish_group()
            return
        self._set_progress(0.92, f"开始创建角色节点，共 {len(actionable)} 组")
        for group in actionable:
            self._create_group(group)

    def _create_group(self, group: dict) -> None:
        ctx = self._ctx
        if group["base"]:
            task = ctx.game.create_category(
                group["base"],
                parent_id=group["category_id"],
                node_type="character",
                thumbnail_path=group["thumb"],
                exist_ok=True,
            )
            task.on_finished(lambda result, g=group: self._after_base(g, result))
        else:
            self._create_skins(group, group["category_id"], 0)

    def _after_base(self, group: dict, result) -> None:
        ctx = self._ctx
        for warning in result.warnings:
            ctx.logger.warning(f"创建角色节点 {group['base']}：{warning}")
        if not result.ok:
            ctx.logger.error(f"创建角色节点 {group['base']} 失败: {result.error}")
            self._finish_group()
            return
        self._create_skins(group, group["category_id"], 0)

    def _create_skins(self, group: dict, parent_id: str, index: int) -> None:
        # 皮肤与角色基础节点同级（直接挂分类下），不嵌在角色节点内。
        skins = group["skins"]
        if index >= len(skins):
            self._finish_group()
            return
        task = self._ctx.game.create_category(
            skins[index],
            parent_id=parent_id,
            node_type="character",
            thumbnail_path=(group.get("skin_thumbs") or {}).get(skins[index], ""),
            exist_ok=True,
        )

        def callback(result, _index=index) -> None:
            for warning in result.warnings:
                self._ctx.logger.warning(f"创建皮肤节点 {skins[_index]}：{warning}")
            if not result.ok:
                self._ctx.logger.error(f"创建皮肤节点 {skins[_index]} 失败: {result.error}")
            if self._cancel_requested:
                self._ctx.logger.info("同步已取消")
                return
            self._create_skins(group, parent_id, _index + 1)

        task.on_finished(callback)

    def _finish_group(self) -> None:
        self._done_groups += 1
        self._set_progress(
            0.93 + 0.06 * self._done_groups / max(1, len(self._groups)),
            f"已创建角色 {self._done_groups}/{len(self._groups)}（含皮肤）",
        )
        if self._done_groups < len(self._groups):
            return
        groups = self._groups
        self._groups = []
        self._cleanup_thumbs(groups)
        bases = sum(1 for group in groups if group["base"])
        skins = sum(len(group["skins"]) for group in groups)
        cats = len(self._new_cats)
        summary = f"同步完成：新建分类 {cats}，创建角色 {bases}，皮肤 {skins}"
        self._ctx.logger.info(summary)
        self._ctx.ui.notify(f"异环角色分类同步完成：分类 {cats}，角色 {bases}，皮肤 {skins}", "success")
        self._finish_dialog(summary)

    def _cleanup_thumbs(self, groups: list) -> None:
        for group in groups:
            paths = [group.get("thumb"), *(group.get("skin_thumbs") or {}).values()]
            for path in paths:
                if path and os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
