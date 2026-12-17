# Fix Report - 审判战打开停在浏览器开始界面

日期：2026-12-17
涉及版本：启动器 1.27.6（未发布）

## Bug 描述

用户反馈：打开审判战后浏览器一直停在开始界面，游戏页面没有加载出来。

## 问题根因

- 审判战页面由 `ResultServer` 在 `127.0.0.1` 随机端口上提供，但旧实现只接受 `/result` 回传接口，对 `/`、`/index.html` 一律返回 404，且没有任何 `text/html` 响应。
- 浏览器打开根地址时拿到 404 空响应，页面自然停在浏览器自带的空白/开始界面，看起来像「没打开」。
- 另外战果回传缺少 token 校验失败路径的明确状态：无效 token 与合法请求无法区分。

## 尝试记录

### 尝试 1：直接用 `QDesktopServices.openUrl` 打开本地文件
- 结果：废弃
- 原因：`file://` 页面无法把战果 POST 回启动器（跨源限制 + 没有 HTTP 服务），通关后拿不到 route/difficulty。

### 尝试 2：统一由本地 HTTP 服务提供页面（采用）
- 结果：成功
- 方案：
  1. `ResultServer` 启动时把 `assets/judgement/judgement-lfelkeea.html` 读进内存。
  2. `GET /`、`/index.html`、`/judgement` 返回 200 + `Content-Type: text/html; charset=utf-8` + 正确 `Content-Length` + `Cache-Control: no-store`。
  3. `/result` 保持只接受带 token 的请求：token 不对返回 403，合法请求返回 204 并发出 `result` 信号。
  4. 其他路径统一 404，非 GET 的页面请求也拒绝。

## 最终方案

`launcher-repo/darkitten/ui/oc_dialog.py`：

- `ResultServer.__init__` 预读 HTML。
- `_read()` 增加页面路由与 `_respond_html()`。
- 手动验证：`GET /` 返回 200 且正文为 HTML；`/result?token=bad` 返回 403；`/result?token=<正确>` 返回 204。

## 检查清单

- [x] 对比官方文档：HTTP/1.1 响应头要求（Content-Length、Connection: close）；Qt `QTcpSocket.write/flush/disconnectFromHost`
- [x] 已检查模块：oc_dialog.py 的 ResultServer、judgement.py 的状态保存、main_window 的打开入口
- [x] 性能检查：HTML 只在服务创建时读一次（约几百 KB），每个请求只做一次写；无轮询
- [x] 安全：只监听 `QHostAddress.LocalHost`，`/result` 使用 `secrets.compare_digest` 校验 token，请求体上限 16KB
- [x] 验证：手动起服务用 HTTP 客户端请求，三种状态码符合预期；随 1.27.6 全量测试一起回归

## 经验教训

1. 本地服务既要收数据也要发页面时，路由必须显式覆盖 `/`，否则浏览器打开就是错误页。
2. 任何回传接口都要把「token 错误」和「成功」分成不同状态码，方便页面侧判断并给出提示。
