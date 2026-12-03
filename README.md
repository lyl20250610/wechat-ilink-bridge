# wechat-ilink-bridge（Muse 微信最小桥）

把 Muse 接进微信，走腾讯官方 iLink / ClawBot 通道。代码由 Muse 按腾讯官方
npm 包 `@tencent-weixin/openclaw-weixin` v2.4.10（MIT，Tencent）的公开协议
源码自行实现，不含任何第三方桥接代码。

## 架构

```
微信（主人本人） ──iLink 官方网关 ilinkai.weixin.qq.com──▶ ilink.py daemon
                                                              │ 长轮询收消息
                                                              ▼
                                                         inbox/*.json
                                                              │ Muse hook 每 20 秒检查
                                                              ▼
                                                    Muse 读取、处理、写回复
                                                              │
                                                         outbox/*.json
                                                              │ daemon 每 2 秒发送
                                                              ▼
微信 ◀────────────────────────────── sendmessage ────────────┘
```

- 只出站连接，不开任何入站端口；出站走本机标准 HTTPS 出口（实测官方网关可达，强制直连在本环境反而握手失败）。代理地址等环境配置不写入任何文件。
- 只服务扫码登录者本人：`getupdates` 收到非主人 `from_user_id` 的消息直接丢弃。
- 登录凭证只存本机 `state/session.json`（权限 0600），代码和日志都不打印 token。
- 唯一第三方依赖：`vendor/` 里的纯 Python `qrcode` 库，只用来把登录链接画成二维码图片。

## 文件

- `ilink.py` — 全部协议与队列逻辑（标准库实现）
  - `python3 ilink.py login` — 获取二维码并等待扫码（8 分钟超时，二维码过期自动刷新 ≤3 次）
  - `python3 ilink.py daemon` — 常驻：长轮询收消息 + 发送 outbox 回复
  - `python3 ilink.py send "文本"` — 用缓存的 context_token 主动给主人发一条（主人未先发消息时微信不允许主动发起会话，会失败）
  - `python3 ilink.py send-file <to_user_id> <文件路径>` — 发文件/图片/视频：
    本地读文件 → AES-128-ECB 加密（每文件随机 16 字节密钥）→
    getuploadurl 取上传地址 → 上传到微信 CDN → sendmessage 发文件项。
    按扩展名分流：图片（image/*）走 image_item、视频（video/*）走
    video_item，其余走 file_item。无额外依赖，加密用系统 `openssl` 命令行。
  - `python3 ilink.py send-image <to_user_id> <图片路径>` — 发图片，
    就是 `send-file` 的别名（图片路径在 send-file 里本就走 image_item）。
  - `python3 ilink.py send-voice <to_user_id> <音频路径>` — 发语音消息：
    getuploadurl 用 media_type 4，sendmessage 发 voice_item
    （encode_type / sample_rate / playtime 按官方 proto）。本机 ffmpeg
    没有 SILK 编码器：`.silk` 文件原样发（encode_type 6），`.mp3` 原样发
    （encode_type 7），其余格式先用 ffmpeg 转成单声道 24 kHz MP3 再发，
    时长用 ffprobe 探测。收到的语音是 SILK，只存原始 .silk 文件不转码。
    ⚠️ 平台限制（2026-12-01 实测）：网关会接受语音 sendmessage 并返回
    message_id，但客户端永远收不到——MP3 语音、把主人原生的 SILK 语音
    按原参数回发，三种方式都一样。iLink/ClawBot 通道不投递机器人发的
    语音气泡（官方包本身也从不发语音）。要发音频内容，改用 send-file
    发音频文件附件。
  - `python3 ilink.py status` — 登录状态与队列积压（不含 token）
  - `python3 ilink.py poll-once` — 单次长轮询（调试用）
- `tests/test_bridge.py` — 本地模拟服务器测试，不碰真实账号
- `state/` — session、游标、context_token 缓存、二维码（勿分享、勿提交）
- `inbox/ outbox/ processed/` — 消息文件队列
- `inbox_media/` — 收到的图片/语音/文件/视频解密后落盘的位置，
  文件名 `<message_id>-<item 序号>.<扩展名>`；inbox JSON 的
  `media_files` 字段列出绝对路径，`text` 里也附了路径行
- `logs/daemon.log` — daemon 日志

## 发文件（outbox 格式）

outbox JSON 除了 `{"to_user_id": ..., "text": ...}`（纯文字）之外，
还可以带 `"file"` 字段发文件：

```json
{"to_user_id": "<owner ilink_user_id>",
 "text": "今天的阅读整理成文档发你",
 "file": "/home/hatch/workspace/your_files/xxx.docx"}
```

- `"file"` 是本地文件路径：绝对路径，或相对桥目录的路径。
- 同时有 `"text"` 时，先单独发一条文字消息，再发文件（与官方客户端一致，
  每条 sendmessage 只含一个 item）。
- 只有 `"file"`、没有 `"text"` 时只发文件。
- 文件不存在时该条留在 outbox/ 不处理，daemon 会在 stderr 报
  `file not found`，不会移到 processed/。
- 每日推送（外刊/论文）改发 Word 文档时，就按这个格式写 outbox JSON。

还可以带 `"voice"` 字段发语音（值为本地音频路径，规则同 `"file"`）：

```json
{"to_user_id": "<owner ilink_user_id>",
 "text": "给你发条语音",
 "voice": "/home/hatch/workspace/xxx.mp3"}
```

发送顺序固定为 text → file → voice，每段成功后在 outbox JSON 里标记
`_text_sent` / `_file_sent` / `_voice_sent`，失败重试只补没发成的段，
不会重复发送已成功的段；同一条目的重试间隔至少 45 秒。

## 接收媒体

主人发来的图片、语音、文件、视频会被 daemon 自动从微信 CDN 下载、
AES-128-ECB 解密并存进 `inbox_media/`（单文件上限 100 MB，与官方一致）。
下载地址优先用消息里的 `media.full_url`，否则按官方拼法
`{cdn}/download?encrypted_query_param=...`。密钥编码两种都兼容：图片是
base64(原始 16 字节)，文件/语音/视频是 base64(32 字符 hex 串)；图片 item
自带的 `aeskey`（hex）优先。下载失败只记日志，消息照常进 inbox（只有
占位文本、没有 `media_files`）。图片扩展名按文件头嗅探，判断不了默认
`.jpg`；文件保留原文件名扩展名；视频存 `.mp4`；语音存原始 `.silk`。

## Muse 侧接法

- hook `wechat-bridge`（脚本 `~/hooks/scripts/wechat-bridge.sh`）每 20 秒：
  检查登录态、（在无 systemd 的环境里）拉活 daemon、发现 inbox 新消息时唤醒
  Muse 处理并把回复写进 outbox；登录过期时只提醒一次。

## 已知限制（微信官方规则）

- 仅一对一私聊，不支持群聊。
- 机器人不能主动发起会话：主人先给 ClawBot 发一条消息，之后才能回复；
  主动推送依赖缓存的 context_token，失效后需主人再发一条。
- 登录态约 30 天过期（errcode -14），过期后重新 `login` 扫码。
- 使用前提：主人的微信里要有 ClawBot 插件入口（微信 → 我 → 设置 → 插件），
  该功能由腾讯逐步开放，没有入口的账号暂时接不了。
- 本机重启或被回收后 daemon 会停，hook 的下一次检查会重新拉活；
  若 state/ 一并丢失，需要重新扫码。

## 安全边界

- bot_token 等同于这个机器人通道的钥匙：只存本机 0600 文件，不进聊天、
  不进记忆、不进任何仓库。
- 桥只连 `ilinkai.weixin.qq.com`（及扫码重定向给出的腾讯主机）和微信 CDN
  `novac2c.cdn.weixin.qq.com`；文件在本地先 AES-128-ECB 加密再上传，
  密钥每文件随机生成、与登录 token 无关。收到的媒体按消息自带的密钥在
  本地解密，只落盘到本机 `inbox_media/`，不外传。

## 健康看守（watchdog/）

`watchdog/watchdog.py` 是桥的健康看守，每 15 分钟由外部调度运行一次，
只看桥自身的运行状态，不读消息内容：

- 登录是否过期（`state/session_expired` 标记或会话文件缺失）；过期时微信
  本身发不出提醒，看守只输出结论，由调用方改在主聊天提醒。
- 桥是否卡住：daemon 进程不在、轮询心跳超过 20 分钟没动，或轮询活着但
  超过 60 分钟没有一次成功（网关日常断连不算卡住）。
- 报错是否激增：本周期错误数 ≥ 40 且 ≥ 此前平均的 2 倍。
- 登录剩余 ≤ 5 天 / ≤ 2 天时分阶段提醒重新扫码（会话约 30 天过期）。

同类提醒 6 小时内不重复；情况解除后状态自动重置。提醒通过桥的 outbox
以普通微信消息发出。`watchdog/test_watchdog.py` 是它的场景测试。
