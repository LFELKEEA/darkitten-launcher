# Fix Report - 模组工坊连不上启动器 / 反编译完没有打开目录按钮

日期：2026-12-17
涉及版本：恶魔小猫工坊 3.9.3 → 3.9.4；启动器 1.27.6（联动桥双写）

## Bug 描述

用户反馈两件事：

1. 模组工坊无法连接启动器，版本列表和实例信息拿不到。
2. 反编译完成后没有「打开反编译所在文件夹」的按钮，只能自己去磁盘里翻。

## 问题根因

### 连接失败

- 安装器的目录布局是 `D:\Darkitten Launcher\DarkittenLauncher\`，`APP_DIR` 指向内层 `DarkittenLauncher`。
- 老启动器只把联动桥描述写到 `APP_DIR/bridge.json`，即内层目录。
- 工坊 3.9.3 的 `launcher_candidates()` 只探测外层根目录 `D:\Darkitten Launcher\bridge.json` 和 `DarkittenLauncher-*`，没有探测不带版本号的内层 `DarkittenLauncher`，因此永远读不到描述文件，界面一直显示未连接。
- 用户把启动器装在自定义目录名时，同样完全找不到。

### 没有打开目录按钮

- 「知识库 → 反编译」完成时只弹 `QMessageBox.information`，唯一按钮是「确定」，`target` 路径只出现在正文里，无法点击。
- 「模组工坊 → 反编译模组」完成后状态栏只显示一段路径文本；`open_mod_sources()` 只会遍历 `bridge.learned()` 里已学习的记录，如果本次结果还没写进记录或桥未连接，按钮就找不到目录。

## 尝试记录

### 尝试 1：只让用户在工坊里手动选启动器目录
- 结果：废弃
- 原因：用户反馈的是「开箱连不上」，加一个配置项只是把问题推给用户，不解决默认布局识别。

### 尝试 2：启动器双写 + 工坊多路扫描（采用）
- 结果：成功
- 方案：
  1. 启动器侧：`darkitten/bridge.py` 新增 `_descriptor_paths()`，安装版目录名为 `DarkittenLauncher` 时同时写 `APP_DIR/bridge.json` 和父目录 `bridge.json`；源码运行保持只写自己目录。
  2. 工坊侧：`dma/launcher_bridge.py` 的 `launcher_candidates()` 在每个根目录下追加 `root/DarkittenLauncher`、`root/DarkittenLauncher-*`，并向下扫一层 `*/bridge.json`、`*/config.json`，任意自定义目录名都能被反查出来。
  3. 反编译按钮：`KnowledgePage` 完成弹窗改为自定义 `QMessageBox`，增加「打开目录」（AcceptRole）按钮，点击调用 `main.open_folder(target_path)`；`CenterPage` 新增 `_last_source_dir`，反编译完成时记下结果目录，状态文案提示「点打开源码目录查看」，`open_mod_sources()` 优先打开这个目录。

## 最终方案

- `launcher-repo/darkitten/bridge.py`：`_descriptor_paths()` 双写描述文件。
- `mod-agent-repo/dma/launcher_bridge.py`：候选目录扩展到安装版内层、带版本号目录和任意带标记文件的子目录。
- `mod-agent-repo/dma/ui/center_page.py`：`_last_source_dir` + 状态提示。
- `mod-agent-repo/dma/ui/knowledge_page.py`：完成弹窗「打开目录」按钮。
- 新增 `mod-agent-repo/tests/test_launcher_discovery.py` 6 项测试，覆盖安装版目录、带版本号目录、自定义目录反查和 `discover()` 读取。

## 检查清单

- [x] 对比官方文档：Qt 6 `QMessageBox.addButton` / `ButtonRole` / `clickedButton` 用法；`QTcpServer` 无关，本次不涉及网络栈
- [x] 已检查模块：bridge.py、launcher_bridge.py、center_page.py、knowledge_page.py、main_window.open_folder
- [x] 性能检查：目录扫描只在发现启动器时执行一次，glob 深度固定一层，不递归；无新增轮询
- [x] 回归：DMA 全量 700 项测试通过（新增 6 项）；test_center 18 项、test_knowledge 39 项单独复跑通过
- [x] 线上校验：DMA 3.9.4 Release 资产已上传，gh-pages 的 `mod_agent_release.json` / `mod_agent_bootstrap.json` 均显示 3.9.4

## 经验教训

1. 安装器把程序放在内层同名目录时，任何「按目录名找文件」的逻辑都必须同时考虑内层和外层，否则默认布局先挂。
2. 完成提示框如果只是把路径写进正文，等于没提供入口。凡产出目录的操作，都应该带一个「打开目录」按钮。
