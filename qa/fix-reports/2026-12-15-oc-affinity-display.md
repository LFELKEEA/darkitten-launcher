# Fix Report - 启动器 OC 好感度显示不出来

日期：2026-12-15
涉及版本：1.27.5 → 1.27.6（未发布，等恶魔小猫伴侣 0.2.0 交付后一起发）

## Bug 描述

用户反馈：「好感度显示不出来，请修复。同时完善一下好感度系统默认值为零，好感度的加减由 AI 判别。」

实际观察到的现象：

1. 好感度只在 OCChatDialog「眷恋之心」人格下以一行 11px 灰色小字（`记得 N 轮对话 · 聊过 M 次 · 好感度 X`）显示，字号小、位置不显眼。
2. 主界面右键 OC 菜单里完全没有好感度入口。
3. 「破碎之躯」人格下这行文字不显示好感度数字。
4. 旧逻辑好感度固定每轮聊天 +2、每次游戏事件再加，玩家感觉不到「涨」也看不到「值」。

## 问题根因

- 显示层面：好感度只有 `memory_label` 一个展示点，且被包在人格判断（`attachment`）里；右键菜单、破碎之躯人格两个最常见的接触面都没有展示。
- 逻辑层面：`oc.remember()` 里写死 `AFFINITY_PER_CHAT = 2`，`ingest_game_events()` 里写死 `AFFINITY_PER_GAME_EVENT`，好感度跟玩家说了什么、AI 回复了什么没有任何关系，默认值也不是 0。这与「好感度由 AI 判别、默认 0」的目标不符。

## 尝试记录

### 尝试 1：只修显示（加文字）
- 结果：中途放弃
- 原因：只把文字挪到显眼位置不解决「好感度怎么涨」的问题，用户要的是整条链路（默认 0 + AI 判别 + 可见）。

### 尝试 2：完整协议改造（采用）
- 结果：成功
- 方案：
  1. 规则注入：`oc_sync.AFFINITY_RULE` 通过 `shared_style().rules` 发布给桌宠/模组/启动器三端，要求 AI 在回复最后单独一行输出 `[[affinity:+N]]`（N 为 -5..+5，正常闲聊 +1~+2，开心 +3~+5，被冒犯 -3~-5，没感觉 0），并明确「不要在正文里提到它」。
  2. 解析剥离：`oc.parse_affinity_reply()` 用正则取出最后一个读数并钳制到 ±5，把机器读数行从正文里剥掉，再显示给玩家。没有标记则本轮 delta=0（宁缺毋滥，不瞎猜）。
  3. 累计：`remember(player, user, reply, affinity_delta)` 按 delta 累计并钳制 0~100；`ingest_game_events()` 读 `oc_chat`/`game_interaction` 事件的可选 `affinity_delta` 字段累计，删除固定 +2 逻辑。
  4. 默认值：`DEFAULT_AFFINITY = 0`。
  5. 上下文：`_memory_text()` 增加一行「你现在对他的好感度是 X（0~100）。这决定你说话的温度，但不要提到这个数字。」
  6. 显示：OCChatDialog 顶部新增 `QProgressBar`（0~100，%v / 100），两种人格都显示；`_refresh_memory()` 同步更新进度条；主界面右键 OC 菜单新增「好感度：X / 100」disabled 菜单项。
  7. 增删提示：AI 回复带来非 0 delta 时，对话窗插入一条「好感度 +2」的小提示。

## 最终方案

如上尝试 2。新增/修改文件：

- `darkitten/oc_sync.py`：新增 `AFFINITY_RULE`，`shared_style()` 注入
- `darkitten/oc.py`：`DEFAULT_AFFINITY=0`、`MAX_AFFINITY_DELTA=5`、`AFFINITY_MARK` 正则、`_clamp_delta()`、`parse_affinity_reply()`；`remember()` 改 delta 制；`ingest_game_events()` 改读事件字段；`ATTACHED_PROMPT` 第 8 条注入规则；`_memory_text()` 加基线行
- `darkitten/ui/oc_dialog.py`：好感度进度条 + 两处文字更新 + delta 提示
- `darkitten/ui/main_window.py`：右键菜单好感度行
- `tests/test_oc.py`：新增 `AffinityTests` 6 项 + 提示词断言
- `tests/test_oc_sync.py`：共享规则断言 + oc_chat/游戏事件 delta 用例拆分

## 检查清单

- [x] 对比官方文档：Qt 6 `QProgressBar` 的 `setRange/setValue/setFormat/setTextVisible` 用法；`json` 读写约定沿用仓库既有 `_read_json/_write_json`
- [x] 已检查模块：oc.py、oc_sync.py、oc_dialog.py、main_window.py、oc_dialog 的 15 秒轮询刷新路径
- [x] 性能检查：正则解析 O(1)；进度条 setValue 只在刷新时调用；无新增轮询或 IO
- [x] 回归：全量 616 项测试通过（原 609 + 新增 7）；离屏 UI 验证进度条显示 `X / 100`
- [x] 兼容：旧 oc_memory.json 里已有 affinity 值（54）继续沿用，新装用户从 0 开始

## 经验教训

1. 状态类 UI 只在一个隐蔽位置显示，等于没有显示。重要数值至少要有两个接触面（主界面入口 + 对话窗）。
2. 「固定 +N」的数值系统玩家感知不到因果；让 AI 在回复里产出机器可读的读数，是「行为驱动数值」的最低成本做法，前提是正则容错 + 无标记不猜。
3. 机器读数必须从正文剥离后再落盘和显示，否则会被写进记忆、污染后续上下文。
