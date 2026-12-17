# Fix Report - 伴侣模组：3D Skin Layers 已装仍缺失、绑定 Fabric 的 1.21.11 不在目标列表

日期：2026-12-17
版本：1.27.9

## Bug 描述

朋友实测反馈（两件事）：

1. 首页「猫窝档案」里的 `1.21.11` 显示「Fabric · 已绑定」，但「伴侣模组」窗口的「安装到」下拉框里只有整合包和 `fabric-loader-0.19.5-1.21.11` / `fabric-loader-0.20.1-1.21.11`，没有这个已绑定的实例。
2. `PHS-v3.2（fabric1.21.11）整合包` 的 mods 里明明装着 `skinlayers3d-fabric-1.12.0-mc1.21.11.jar`（模组列表可见），伴侣模组检查却显示「3D Skin Layers · 缺失」，还会引导去补装。

## 问题根因

1. **只看版本 JSON 自带的加载器**：启动器的「绑定加载器」存在配置里（`config.version_loaders`），原版实例的 JSON 本身仍是原版。`companion.list_targets` 只判断 `summary.loader == "Fabric"`，所以「原版 + 绑定 Fabric」的实例被整条跳过；首页用的是 `main.loader_profile_for`（会读绑定），两边判定不一致。
2. **别名表键写错**：Modrinth 上 3D Skin Layers 的真实 slug 是 `3dskinlayers`（没有连字符），旧代码按 `3d-skin-layers` 登记别名，`DEPENDENCY_MOD_IDS.get(slug.lower())` 永远不命中，于是退回 slug 本身 `3dskinlayers` 去找。1.11.0 及更早的 jar 内 id 恰好也是 `3dskinlayers`，所以以前“碰巧能用”；1.12.0 把 id 改成了 `skinlayers3d`，就变成明明装了却报缺失。

## 尝试记录

### 尝试 1：只给别名表补 `skinlayers3d`
- 结果：失败
- 原因：别名表的键仍然对不上真实 slug，根本走不到别名分支；测试里用的是假 slug `3d-skin-layers`，把问题掩盖了。

### 尝试 2（最终采用）：按归一化 slug 查别名 + 复用启动器的绑定解析
- 结果：成功
- 原因：slug 归一化后 `3d-skin-layers` 与 `3dskinlayers` 等价，新旧两种写法都能命中；目标列表改用 `game_context.resolve_context`，与首页/启动逻辑保持同一套绑定判定。

## 最终方案

1. **别名表按 `_norm_id(slug)` 索引**（`companion.py`）
   - 键改为 `fabricapi` / `3dskinlayers`，查询时 `DEPENDENCY_MOD_IDS.get(_norm_id(slug))`。
   - `3dskinlayers` 对应候选 id `("skinlayers3d", "3dskinlayers")`，`fabricapi` 对应 `("fabric-api", "fabric")`。
2. **目标列表识别绑定加载器**（`companion.py`）
   - `list_targets` 对每个版本调用 `resolve_context(summary.id, scanned, config)`，用解析后的 `mc_version` / `loader` 判断是否为 1.21.11 + Fabric。
   - 绑定有效性沿用启动器的规则：目标加载器必须是同 base 的纯加载器配置；绑定失效时退回原版，不会被误认成 Fabric。
   - 排序不变：玩家实例在前，`fabric-loader-*` 模板在后。
3. **测试**（`tests/test_companion.py`）
   - 新增 `test_list_targets_includes_bound_vanilla_instance`：绑定 `fabric-loader-0.16.9-1.21.11` 后，`1.21.11` 出现在列表首位。
   - `test_dependency_mod_ids_use_jar_ids` 改用真实 slug `3dskinlayers` 与 1.12.0 文件名。
   - 新增 `test_dependency_slug_with_hyphens_still_matches`：带连字符的旧写法归一化后同样命中。

## 检查清单

- [x] 对比官方资料：Modrinth API `project.slug`（core-companion 2.6.0 的 required dependencies 实际返回 `3dskinlayers`、`fabric-api`、`geckolib`、`modmenu`）；`fabric.mod.json` 的 `id` 语义。
- [x] 检查模块：`companion`、`game_context`、`versions`、`config`、`ui.companion_dialog`、`ui.pages.home`。
- [x] 真实数据验证：本机 5 个目标全部列出（`1.21.11` 排在首位）；PHS 实例 6 项依赖全部 `ok`，`pending` 为空。
- [x] 回归测试：`test_companion.py` 20 项通过；全量 683 项测试通过。

## 经验教训

1. 「已绑定」是启动器的配置状态，不是版本 JSON 的属性；任何判断「这个实例用什么加载器」的逻辑都必须走 `game_context.resolve_context`，不能自己读 `summary.loader`。
2. 第三方 slug 不能凭印象写：Modrinth 的 slug 本身可能不带连字符。别名表键统一用归一化形式，避免“看起来对、永远不命中”的死映射。
3. 测试夹具要和真实 API 返回保持一致（slug、文件名、jar 内 id 三处都对），否则假数据会把 bug 藏起来。
