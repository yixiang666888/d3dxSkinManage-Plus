# 异环角色分类同步（d3dxSkinManage-Plus 版）

将原版管理器插件 `sync_esper_classification` v1.2.0 迁移到 d3dxSkinManage-Plus（SDK 2.x）。

## 行为

- **手动触发（唯一方式）**：在分类树右键菜单点「立即同步角色分类」（命令 `sync_nte_classification.sync_now`）。当前游戏不是「异环」时会提示本插件仅用于异环。插件不在启动/切游戏时自动执行。
- 点击后弹出**模态进度弹框**：头像下载 → 补建分类 → 创建角色/皮肤逐段更新进度条与文案；模态期间主窗口不可交互，天然防连点。运行中再次触发命令会收到「同步任务已在进行中」通知。弹框不设额外按钮，关闭走右上角 ×：运行中关闭即取消任务，结束后关闭仅关弹框。无图形环境或缺 `ui:views` 权限时自动退回纯通知路径。
- 同步在宿主后台任务中拉取 `https://api.everness.info/data/main/zh-Hans/espers.json`。
- 与当前分类树对比，只增不删：
  - 缺失的「异能·X」顶层分类（咒/暗/相/灵/魂/光）先自动补建，再补角色/皮肤；
  - 缺失的角色基础名 → 在对应「异能·X」分类下创建 `character` 节点；
  - 缺失的「角色名·皮肤名」→ 创建与角色基础节点**同级**的 `character` 节点（直接挂分类下，与迁移数据的历史结构一致，不嵌在角色节点内）；`isDefault` 默认皮肤不创建；「零」不创建；wiki 重复名去重。
- 新增角色节点创建时下载全身立绘头像（设置 `thumb_field`，默认 `iconGacha`，回退 `iconBig`→`icon`），webp 转 RGBA png 后经 `create_category(thumbnail_path=...)` 交给宿主存为节点资产，临时文件在创建完成后清理。
- 新增皮肤节点创建时下载该皮肤对应的**立绘缩略图**（wiki `fashion.portraitImg` 原生 2160×2560 高清 RGBA，经 `_cap_image` 等比缩到长边 1024 存 png；回退 `headIconBig`→`headIcon`→`icon` 方图），与角色头像同链路（重试、临时文件清理）；单张失败记日志跳过，不影响节点创建。存量皮肤节点的缩略图替换 SDK 无接口，用仓库外一次性脚本处理。
- 已有节点不做任何改动；分类树排序由宿主按名称自然排序（`sort_order, name`），无需插件干预。
- 失败（网络、wiki 数据不完整、单张头像下载失败）记录日志并继续其余项；整体失败时弹出错误通知。

## 设置（插件设置页）

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `thumb_field` | str | `iconGacha` | 头像源 wiki 字段 |
| `dry_run` | bool | `false` | 只通知预览数量，不创建节点/头像 |

## 权限

`mods:read`（读分类树）、`mods:write`（创建节点）、`network`（拉 wiki 与头像）、`background`（后台任务）、`storage`（临时头像目录）、`ui:settings`（设置页）、`ui:menus`（右键菜单命令入口）、`ui:views`（进度弹框）。首次安装需在插件页授权。

## 与原版（v1.2.0）的差异

1. 分类树为宿主 SQLite 节点（`nodes` 表），不再是文本文件行；「排序」由宿主界面自然完成。
2. 头像只在节点创建时写入；Plus SDK 未提供修改已有节点缩略图的接口，故原版「头像源变更自动替换」在 Plus 版中不可用（如需更换请在宿主界面手动改，或删除节点后重跑同步）。
3. 清单文件（记录托管头像来源）不再需要，权限中保留 `storage` 仅用于临时头像目录。
4. 触发时机：仅手动（右键菜单命令）；原版为登录/启动钩子。

## 开发

- 源码目录即插件目录（`plugin.json` + `entry.py`），可直接放入 `<应用目录>/plugins/` 或开发仓库 `plugins/`。
- 测试 harness：`test_harness_plus.py`（stub `src.plugin_sdk`，不依赖宿主运行）。