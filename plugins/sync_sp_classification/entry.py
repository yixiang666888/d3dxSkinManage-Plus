"""白银之城角色分类同步（d3dxSkinManage-Plus 版）。

仅用于游戏「白银之城」（Silver Palace，硬编码）。仅手动触发：分类树右键菜单命令
（sync_sp_classification.sync_now），在宿主后台任务中拉取 SilverWiki 角色分片数据，
与当前分类树对比：
  - 缺失的角色名 → 在根目录（mods 根下，不建元素分类）创建 character 节点；
  - 已存在的角色名 → 复用节点（exist_ok），并在宿主支持时补空缩略图；
  - 每个角色下载预览图（ic 大头贴，回退 avatar）转 png 作为节点缩略图；
只增不删不改已有节点属性；界面排序由宿主按名称自然排序，无需额外处理。

数据源：https://silverwiki.pages.dev/ 首页内联 loader 的有序分片清单
（wiki-<hash>.json），角色记录位于 c == "角色" 的分片中。
"""

from __future__ import annotations

import io
import json
import os
import re
import urllib.request

from PIL import Image

from src.plugin_sdk import BackgroundTask, PluginBase, PluginContext, TaskResult

INDEX_URL = "https://silverwiki.pages.dev/"
ASSET_BASE = "https://silverwiki.pages.dev/"
PARTS_RE = re.compile(r"var parts\s*=\s*\[(.*?)\]", re.S)
CATEGORY_KEY = "角色"
RETRIES = 3
TIMEOUT = 15
USER_AGENT = "Mozilla/5.0 (d3dxSkinManage-Plus sync_sp_classification)"
COMMAND_ID = "sync_sp_classification.sync_now"  # 与 plugin.json contributes.commands 一致
TARGET_GAME_ID = "白银之城"  # 插件仅支持该游戏，硬编码不设设置项


def _fetch_text(url: str) -> str:
    last_err = None
    for _ in range(RETRIES):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return response.read().decode("utf-8", "replace")
        except Exception as error:  # noqa: BLE001 - 瞬时错误重试
            last_err = error
    raise RuntimeError(f"获取 {url} 失败（已重试 {RETRIES} 次）: {last_err}")


def _fetch_wiki() -> list:
    """拉首页解析分片清单，逐片取 JSON，汇总 c==角色 的记录（保持分片顺序）。"""
    html = _fetch_text(INDEX_URL)
    match = PARTS_RE.search(html)
    if not match:
        raise RuntimeError("silverwiki 首页未解析到分片清单")
    parts = re.findall(r'"([^"]+)"', match.group(1))
    if not parts:
        raise RuntimeError("silverwiki 分片清单为空")
    records = []
    for part in parts:
        url = part if part.startswith("http") else ASSET_BASE + part.lstrip("/")
        try:
            data = json.loads(_fetch_text(url))
        except Exception as error:  # noqa: BLE001 - 单片失败重试后放弃整次同步
            raise RuntimeError(f"获取分片 {part} 失败: {error}") from error
        if isinstance(data, list):
            records.extend(item for item in data if isinstance(item, dict) and item.get("c") == CATEGORY_KEY)
    if not records:
        raise RuntimeError(f"silverwiki 分片中未找到 {CATEGORY_KEY} 记录")
    return records


def _asset_url(raw: str) -> str:
    """把记录里的相对资源路径（icons/...）转成站点绝对地址。"""
    if not raw:
        return ""
    path = str(raw).replace("\\", "/").lstrip("/")
    if not path:
        return ""
    return ASSET_BASE + path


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
    raise RuntimeError(f"预览图下载失败: {last_err}")


def _cap_image(image: Image.Image, max_side: int = 1024) -> Image.Image:
    """长边超过 max_side 时等比缩小。"""
    width, height = image.size
    side = max(width, height)
    if side > max_side:
        scale = max_side / side
        image = image.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))), Image.LANCZOS
        )
    return image


def _compute_plan(wiki: list, chars: list) -> list:
    """对比 wiki 与当前节点快照，返回全部角色条目（含预览图候选）。

    chars: [{"id","name","parent_id","node_type"}]（宿主线程捕获的只读快照）。
    已存在角色也会入计划：复用节点并尝试补空缩略图（宿主 exist_ok 语义决定是否落图）。
    """
    existing = {item["name"] for item in chars}
    plan = []
    seen = set()
    for character in wiki or []:
        name = character.get("t")
        if not name or name in seen:
            continue
        seen.add(name)
        urls = []
        for field in ("ic", "avatar"):
            candidate = _asset_url(character.get(field))
            if candidate and candidate not in urls:
                urls.append(candidate)
        plan.append(
            {
                "name": name,
                "exists": name in existing,
                "cands": tuple(urls),
                "thumb": "",
            }
        )
    return plan


class Plugin(PluginBase):
    """订阅启动与切游戏事件，后台同步角色节点与预览图。"""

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
            # 宿主线程取好存储目录传给 worker：worker 在后台线程，碰 ctx 接口会触发线程守卫。
            storage_dir = str(ctx.storage.dir)
        except Exception as error:  # noqa: BLE001 - 守卫阶段失败不打断宿主
            ctx.logger.error(f"同步守卫检查失败: {error}")
            return
        self._running = True
        self._cancel_requested = False
        worker = lambda task_context: self._worker(task_context, chars, dry_run, storage_dir)  # noqa: E731
        self._task = ctx.tasks.run(worker, title="同步白银之城角色分类")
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
            dialog = ctx.ui.show_dialog(widget, title="白银之城角色分类同步", modal=True)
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

    def _worker(self, task_context, chars: list, dry_run: bool, storage_dir: str) -> dict:
        task_context.raise_if_cancelled()
        task_context.report_progress(0.05, "拉取 SilverWiki 角色分片")
        wiki = _fetch_wiki()
        plan = _compute_plan(wiki, chars)
        result = {"dry_run": dry_run, "plan": plan}
        total = len(plan)
        if dry_run:
            task_context.report_progress(0.9, "预览模式：仅拉取角色清单")
            return result
        done = 0
        for group in plan:
            task_context.raise_if_cancelled()
            done += 1
            task_context.report_progress(
                0.10 + 0.76 * done / max(1, total),
                f"下载预览图 {done}/{total}（{group['name']}）",
            )
            if not group["cands"]:
                self._ctx.logger.warning(f"角色 {group['name']} 无可用预览图链接，跳过缩略图")
                continue
            try:
                raw = _download_any(group["cands"])
                image = _cap_image(Image.open(io.BytesIO(raw)).convert("RGBA"))
                target = os.path.join(storage_dir, f"thumb_sp_{group['name']}.png")
                image.save(target, "PNG")
                group["thumb"] = target
            except Exception as error:  # noqa: BLE001 - 单张预览图失败不影响其余
                self._ctx.logger.warning(f"角色 {group['name']} 预览图下载失败: {error}")
        task_context.report_progress(0.88, "预览图下载完成")
        return result

    # ---- 宿主线程回调 ----

    def _on_task_finished(self, result: TaskResult) -> None:
        self._running = False
        self._task = None
        if not self._active:
            return
        ctx = self._ctx
        if result.cancelled:
            ctx.logger.info("白银之城角色分类同步已取消")
            self._set_label("已取消同步")
            return
        if not result.ok:
            ctx.logger.error(f"白银之城角色分类同步失败: {result.error}")
            ctx.ui.notify(f"白银之城角色分类同步失败：{result.error}", "error")
            self._set_label(f"同步失败：{result.error}")
            return
        value = result.value or {}
        plan = value.get("plan") or []
        if value.get("dry_run"):
            missing = sum(1 for group in plan if not group["exists"])
            ctx.ui.notify(f"[预览] 将创建角色 {missing} 个（共 {len(plan)} 个角色）", "info")
            ctx.logger.info(f"预览：待创建角色 {missing}，共 {len(plan)}")
            self._finish_dialog(f"[预览] 将创建角色 {missing} 个（共 {len(plan)} 个角色）")
            return
        if not plan:
            ctx.logger.info("wiki 角色清单为空，无需同步")
            self._finish_dialog("wiki 角色清单为空，无需同步")
            return
        self._groups = plan
        self._done_groups = 0
        self._create_group(0)

    def _create_group(self, index: int) -> None:
        """逐个角色节点提交宿主（根目录、character、exist_ok 复用）。"""
        ctx = self._ctx
        if self._cancel_requested:
            ctx.logger.info("同步已取消")
            return
        if index >= len(self._groups):
            self._finish_all()
            return
        group = self._groups[index]
        self._set_progress(
            0.88 + 0.10 * index / max(1, len(self._groups)),
            f"创建角色节点 {index + 1}/{len(self._groups)}（{group['name']}）",
        )
        task = ctx.game.create_category(
            group["name"],
            parent_id="",
            node_type="character",
            thumbnail_path=group.get("thumb", ""),
            exist_ok=True,
        )

        def callback(result, _index=index, _group=group) -> None:
            for warning in result.warnings:
                ctx.logger.warning(f"创建角色节点 {_group['name']}：{warning}")
            if not result.ok:
                ctx.logger.error(f"创建角色节点 {_group['name']} 失败: {result.error}")
            if self._cancel_requested:
                ctx.logger.info("同步已取消")
                return
            self._done_groups += 1
            self._create_group(_index + 1)

        task.on_finished(callback)

    def _finish_all(self) -> None:
        groups = self._groups
        self._groups = []
        self._cleanup_thumbs(groups)
        created = sum(1 for group in groups if not group["exists"])
        reused = sum(1 for group in groups if group["exists"])
        with_thumb = sum(1 for group in groups if group["thumb"])
        summary = f"同步完成：新建角色 {created}，复用 {reused}，预览图下载 {with_thumb}"
        self._ctx.logger.info(summary)
        self._ctx.ui.notify(f"白银之城角色分类同步完成：新建 {created}，复用 {reused}", "success")
        self._finish_dialog(summary)

    def _cleanup_thumbs(self, groups: list) -> None:
        for group in groups:
            path = group.get("thumb")
            if path and os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass