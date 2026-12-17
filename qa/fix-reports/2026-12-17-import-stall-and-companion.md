# Fix Report - 整合包导入卡住、伴侣目标/依赖识别与后台取消

日期：2026-12-17
版本：1.27.7

## Bug 描述

朋友实测反馈（本轮四件事）：

1. `PHS-v3.2（fabric1.21.11）整合包.zip` 导入时长时间卡在同一个进度，看起来像卡死。
2. `PHS-v3.4` 纯索引 mrpack 明明本地已有整套 mods，导入仍走「下载整合包文件 57/174 · 50.3/215.1 MB」。
3. 1.21.11 绑定 Fabric 后打开「伴侣模组」，识别不到安装目标；装有 3D 皮肤层时也识别不到，容易重复下载。
4. 伴侣模组下载无法关闭：关掉窗口后任务仍在后台跑，也没有可见的取消入口。

## 问题根因

1. **单线路卡死放大等待**：`cdn.modrinth.com` 没有镜像，只能直连。原 `download_batch` 对每个文件的每个地址最多重试 `attempts` 次、每次 `timeout` 秒，弱网档位是 5×20 秒；期间没有任何字节进展，进度条不动、日志不写，界面看起来就是死程序。
2. **导入没有复用本地文件**：`import_modrinth_pack` 只检查目标版本目录里是否已有同哈希文件（`_file_matches`），不会去 `game_dir/mods`、其它 `versions/*/mods` 或整合包旁边找。用户已经解压过一份实例时，176/178 个文件仍会重新下载。
3. **伴侣目标过滤过严**：`versions.scan_versions` 里 `is_loader_profile` 表示“该版本没有自己的父加载器版本”（即 `fabric-loader-0.20.1-1.21.11` 这类加载器本体）。`companion.list_targets` 直接跳过这类实例，导致只装了 Fabric 本体的玩家完全没有可选目标。
4. **依赖 mod id 与 Modrinth slug 不一致，且新旧 id 并存**：Fabric API 的 slug 和 jar id 都是 `fabric-api`，旧代码却把它映射成 `fabric`；3D Skin Layers 的 slug 是 `3d-skin-layers`，新版 jar id 是 `skinlayers3d`、旧版是 `3dskinlayers`。单值映射按一个 id 去 `scan_mods` 里找，装好了也会判成缺失。
5. **伴侣下载任务没托管**：原实现由对话框自己持有 worker，关闭窗口后任务失去界面与取消入口；顶栏下载中心也看不到进度。
6. **识别阶段在 UI 线程**：`PackImportDialog._load_pack` 同步执行 ZIP 检查和 HMCL 内层 mrpack 解压，大包会让窗口假死。

## 尝试记录

### 尝试 1：只调大超时和重试次数
- 结果：失败
- 原因：等待更久，卡住的观感更严重；弱网下 174 个文件 × 2 并发 × 5 次重试会把总时长拉到不可接受。

### 尝试 2：只加进度心跳（不改下载逻辑）
- 结果：部分成功
- 原因：用户能看到「网络较慢，正在自动重试…」，但死线路仍然占着并发位，实际吞吐没有改善。

### 尝试 3（最终采用）：复用本地文件 + 单地址卡死看门狗 + 心跳
- 结果：成功
- 原因：大部分文件根本不需要联网；真正卡死的地址在 20–45 秒内被切掉，换下一条线路；进度文字始终有变化。

## 最终方案

1. **本地文件 SHA1 复用**（`modrinth_pack.py`）
   - 新增 `_local_scan_roots`：扫描 `game_dir/mods|resourcepacks|shaderpacks`、`game_dir/versions/*/mods|resourcepacks|shaderpacks`、整合包所在目录。
   - 新增 `_index_local_candidates`：按 manifest 文件 basename + 文件大小粗筛，跳过缓存/日志/资源库等大目录，深度 ≤3、候选上限 4 万。
   - 新增 `_reuse_candidate`：对候选文件做 SHA1 校验，命中后用 `shutil.copy2` 复制到目标位置并计入 `reused_files`，完全跳过联网。
   - `ModrinthImportResult` 新增 `reused_files`，完成日志和成功提示都会显示「复用本地 N 个文件」。
2. **单地址卡死看门狗 + 进度心跳**（`downloader.py`）
   - `download_batch` 新增 `stall_idle`，默认 `clamp(stall_timeout + 5, 20, 45)` 秒；每个 attempt 独立 watchdog，连续无新数据就取消本次尝试并抛 `TransferError`，由 `run_task` 换下一条线路。
   - 全局心跳线程：10 秒无数据后在进度文字追加「· 网络较慢，正在自动重试…」，每 30 秒写一条日志；数据恢复后自动清除提示。
3. **伴侣目标与依赖识别**（`companion.py`）
   - `list_targets` 不再跳过 `is_loader_profile`；玩家实例排在前面，加载器本体作为兜底目标。
   - `DEPENDENCY_MOD_IDS` 改为 slug → 候选 id 元组：`{"fabric-api": ("fabric-api", "fabric"), "3d-skin-layers": ("skinlayers3d", "3dskinlayers")}`；新增 `_mod_state_any`，任一 id 命中即按已安装处理。`read_mod_meta` 用 `json.loads(..., strict=False)` 解析，fabric.mod.json 里带裸控制字符的模组不再漏识别。
4. **伴侣安装任务托管到下载中心**（`ui/companion_dialog.py`）
   - `CompanionInstallWorker` 交给 `download_center.start_worker`，顶栏显示进度；对话框内「取消安装」直接调用下载中心取消。
   - 关闭窗口时弹确认框；确认后取消任务。窗口重新打开会恢复正在进行的任务并继续显示进度。
   - worker 的原始结果文案单独保存在 `_pending_result_message`，避免被下载中心统一覆盖成「下载完成」。
5. **整合包识别移出 UI 线程**（`ui/pack_dialog.py`）
   - 新增 `_inspect_pack_file` 与 `_PackInspectWorker`，在后台完成 DKL / Modrinth / CurseForge / HMCL 嵌套 mrpack 的识别与解包；识别期间进度条走不确定动画，窗口不再假死。

## 检查清单

- [x] 对比官方文档：Modrinth `.mrpack` 规范（`modrinth.index.json`、`files[].hashes.sha1`、`overrides/`、`client-overrides/`）与 `fabric.mod.json` 的 `id` 字段语义。
- [x] 检查模块：`modrinth_pack`、`downloader`、`companion`、`ui.companion_dialog`、`ui.pack_dialog`、`workers`、`net_tune`。
- [x] 性能检查：真实 PHS-v3.2 清单 178 个文件，本地索引 0.00 秒、SHA1 校验 176 个文件 0.64 秒；看门狗默认 20–45 秒，不会误杀正常慢速连接（只在零字节进展时触发）。
- [x] 真实文件验证：`D:\资源\整合包\PHS-v3.2（fabric1.21.11）整合包.zip` 能被识别（Minecraft 1.21.11 / Fabric / 194 项内容）；对 `E:\新建文件夹\PHS-v3.2（fabric1.21.11）整合包` 实例复用匹配 176/178。
- [x] 回归测试：新增 `tests/test_import_reuse.py`（本地复用、同名校验失败仍下载、卡死换线），`test_companion.py` 增补依赖别名与加载器本体目标；全量 662 项测试通过。

## 补充：Hubumon 导入要求 Java 与 overrides 解压顺序（同日）

### Bug 描述

1. 导入 `Hubumon.zip`（Minecraft 1.21.1 + NeoForge 21.1.257）时提示需要 Java。本机已装 NeoForge 和 Java，但必须先去设置里手动指定 java.exe 才能继续下载。
2. 包内第一个 Pixelmon 文件约 400MB，下载失败后整合包自带的 70 多个 config 一个都没解压出来，等于没有走解压导入。

### 问题根因

1. `import_modrinth_pack` / `import_curseforge_pack` 在 `loader_kind in ("forge", "neoforge") and not java_path` 时提前抛错；`PackImportDialog` 只传 `config.java_path`，空值不会自动探测本机已有 Java。
2. `install_loader` 对 Forge/NeoForge 无条件下载安装器并运行，即使 `neoforge-21.1.257` 已经装好；安装器运行必须指定 Java，于是「已装加载器」也被卡在 Java 闸门上。
3. overrides 解压原本排在全部 Mod 下载之后（92%–99%），下载失败就完全没有本地内容。

### 最终方案

1. `java.py` 新增 `required_java_major(mc_version)`（自 `servers.py` 迁入，`servers.py` 改为委托）与 `ensure_java(...)`：优先 `pick_java`，指定的 Java 过低时从全部已装 Java 里挑够新的，仍然没有就调用 `java_runtime.ensure_java_runtime` 下载启动器运行时。
2. `loaders.py` 新增 `_expected_loader_versions` / `_loader_version_ready` / `_installed_loader_version`；`install_loader` 先复用已装好的同版本 Forge/NeoForge，不再下载安装器；确需安装且未指定 Java 时调用 `ensure_java` 自动选择。
3. 两个整合包导入都改为「先解压 overrides（3%–11%）→ 复用/安装加载器（11%–46%）→ 写版本骨架（46%）→ 本地 SHA1 复用 + 下载缺失文件（48%–92%）」。下载失败时本地 config 已在版本目录里。
4. `ui/pack_dialog.py` 新增 `_pack_wrapper_resumable`：上次中断留下的 thin wrapper（只有 `inheritsFrom`）再次导入时自动续传，不再要求先删目录。

### 检查清单

- [x] 真实包验证：`D:\资源\整合包\Hubumon.zip` 的 dependencies 为 1.21.1 + neoforge 21.1.257；`versions\neoforge-21.1.257` 的 JSON 有效（47 个 libraries），新逻辑可直接复用，不再要求 Java。
- [x] 回归测试：新增 `tests/test_pack_java_reuse.py`（13 项）与 `tests/test_import_reuse.py` 的 overrides-first / 续传用例；全量 681 项通过。

## 补充：伴侣依赖识别与 OC 菜单入口（同日）

- 真实 PHS-v3.2 的 178 个 jar 中，Fabric API 的 `fabric.mod.json` id 是 `fabric-api`（0.141.6+1.21.11），3D Skin Layers 是 `skinlayers3d`（1.12.0）。旧的单值映射（`fabric` / `3dskinlayers`）导致装好了也显示缺失；改为多候选 id 后两者均识别为「已就绪」。
- OC 菜单的「下载伴侣模组」以前总是显示，只改 tooltip 文案；现在好感度 < 80 且未开开发者模式时直接不添加该菜单项，开发者模式保留入口用于调试。对话框内的按钮仍按同一条件校验，防止从其它调用路径绕过。

## 经验教训

1. 「卡住」不一定是线程死锁，更常见的是**没有可见进展的等待**。下载类长任务必须同时具备：字节级看门狗、换线机制、文字心跳。
2. 判断“已安装”要用 jar 里的真实 mod id，而不是 Modrinth 的 slug；两者不一致的模组要显式建别名表，不能靠猜。同一个模组的新旧 id 也要同时认。
3. 导入的正确顺序是「先找本地、再联网」。本地复用要按 SHA1 校验，不能只看文件名和大小。
4. 任何可能读取大 ZIP 的操作都不要放在 UI 线程，哪怕“通常很快”。
5. 加载器已经装好时不应该再走安装器流程，更不应该因为没指定 Java 被挡在门外；Java 选择要有自动兜底，但保留手动指定的优先级。
6. 纯本地、不联网的步骤（解压 overrides）必须排在下载之前，这样网络失败时用户至少拿到了整合包自带的配置。
