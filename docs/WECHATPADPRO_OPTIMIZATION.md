# WeChatPadPro API 对标分析与 `wxr sendapi` 优化方案

> 本文基于本地离线参考文档 `/Users/lily/Documents/wechatpadpro-api-docs/`（Swagger `2.0` / `v1.0.0`，**23** 个模块、**473** 个去重接口、**352** 个数据模型，生成于 `2026-12-30`），对照本仓库现有实现：
> - [docs/API.md](./API.md)（`wxr sendapi` 本地服务与底层接口手册）
> - [docs/PRIVATE_INTERFACES.md](./PRIVATE_INTERFACES.md)（协议边界与逆向结构记录）
> - [src/wxr/sendapi.py](../src/wxr/sendapi.py)（纯 Python 标准库 HTTP / SSE / Webhook 服务，默认 `127.0.0.1:8779`）
> - [src/wxr/mcp.py](../src/wxr/mcp.py)（解耦 MCP Server，16 个工具，`readonly` / `assistant` / `full` 分级）
> - [tools/wxagent.mm](../tools/wxagent.mm)（进程内 Mach-O 自愈引擎、Raw-PB 调度与 `NewSync` 内存拦截，已内置 27 个 CGI 路由）

**核心结论**：两个项目定位完全不同。本仓库**不应**照搬 WeChatPadPro 的多槽位云端登录、SOCKS5 代理池或支付/红包能力，而应精准吸收其最优秀的 **API 工程化设计**：统一追踪 ID 与错误分类、SSE 断点续传、事件预解析上下文、Webhook 过滤/投递观测/防重放签名，并按优先级补齐高频消息与社交 CGI 缺口。

---

## 1. 架构与定位对比

| 维度 | WeChatPadPro（参考架构） | `wechat-macos-reverse`（本仓库） | 启示 |
| :--- | :--- | :--- | :--- |
| **核心定位** | 多槽位隔离的云端微信协议网关与自动化平台 | 个人自有设备的本地 macOS 微信控制面 + 只读历史库 | 坚持 local-first，不引入多租户/云托管复杂度 |
| **底层协议版本** | Android `8.0.80` / iPad `8.0.80.34` (`0x18005022`) | macOS WeChat `4.2.2`（`wxagent.dylib` 进程内注入） | 协议字段需以 macOS `4.2.2` 实测抓包为准 |
| **接口规模** | 23 模块 / 473 接口 / 352 模型（含大量静态分析待验接口） | 48 个 HTTP API 路由（`/health` + 47 个 `/api/*`，含 `/api/rawcgi` 万能透传）+ 16 个 MCP 工具 | 保持接口精简可测，优先高 ROI 稳定接口 |
| **通信通道** | REST + WebSocket (`/ws/sync`) + Webhook + 小微 SSE + `/mcp` 占位 | HTTP REST + SSE (`/api/events`) + Webhook + Unix Socket JSON-RPC + 完整 MCP (`stdio`/HTTP) | 本仓库 MCP Schema 反而更完整；实时通道缺断点续传 |
| **鉴权与安全** | 双轨制：`X-Access-Token` Header（45 必填 / 5 可选）与 `?authcode=` Query（241 必填 / 178 可选）；支持多槽位代理 | 默认仅绑 `127.0.0.1`、可选 `--token`（`X-WXR-Token` / `?token=`，常量时间比对）、默认关闭 CORS、MCP `--allow-chats` 白名单 | 鉴权模型已优于 Query 明文传凭据；只需补齐请求追踪与 Webhook v2 签名 |
| **历史消息与媒体** | 依赖服务端缓存（如 `reply_context` 24h TTL）与在线 CDN 分片下载 | 本地只读 SQLCipher 历史库（`wxq` / `core.py`）+ 离线 `.dat` V1/V2、`WXGF`、`SILK_V3`/`OPUS_RAW_V1` 解码 | 离线历史与本地媒体解密是本仓库独特优势 |
| **依赖体积** | 商业 Go 网关（含多外部组件/数据库） | `sendapi.py` 与 `mcp.py` 均为零第三方依赖 Python stdlib | 所有本地改进必须坚持 stdlib-only |
| **大整数精度** | 文档明确提醒朋友圈 ID、`NewMsgId` 等 64 位 ID 应以字符串保存 | 顶层 `new_msg_id` 为 JSON `int`（JS 超过 `2^53-1` 会丢精度） | 新增 `reply_context` 中使用字符串 `new_msg_id`，保留顶层 `int` 兼容旧调用方 |

> **WeChatPadPro 自身也暴露出的反面教材（本仓库应避免）**：
> 1. 历史拼写错误与双前缀路径（`/User/SetAlisa`、`/Tools/GetBandCardList`、`/FriendCircle/GetCommnet`、`/Wxapp/Wxapp/*`、`fristpagemd5`）。
> 2. 鉴权位置不统一（Header vs Query 混用）。
> 3. 覆盖 vs 增量语义混杂（如 `Label/UpdateList` 全量覆盖 vs `Label/ModifyContacts` 增量修改），本仓库未来新增写接口应显式区分语义。

---

## 2. 优先级优化矩阵（P0 本地即改 vs P1/P2 协议演进）

| 优先级 | 优化主题 | WeChatPadPro 参考机制 | 本仓库现状 | 落地方案与影响面 |
| :---: | :--- | :--- | :--- | :--- |
| **P0** | **请求追踪与结构化错误** | `models.ResponseResultDoc` 含 `request_id`、`CodeValue`、`retry_after_seconds` 与 HTTP `Retry-After`；`429`/`503` 退避 | 仅返回 `ok`、`code`（0-7 整数）、`error`，无 `request_id`，无稳定字符串错误码 | 仅做**向后兼容新增**：所有响应头加 `X-Request-ID`；JSON 响应附 `request_id`；错误响应附 `error_code`（如 `AGENT_UNAVAILABLE`）；429/503 附 `retry_after_seconds` + `Retry-After` |
| **P0** | **SSE 断点续传与缓冲** | `GET /api/XiaoWei/Chat/Sessions/{session_id}/Events` 支持 `Last-Event-ID` / `after_sequence`，游标过期返回 `409` | `_RealtimeSyncHub` 仅向当前活跃队列广播，无历史环形缓冲、无 SSE `id:` 行、断线即丢事件 | `_RealtimeSyncHub` 增加有界 `deque(maxlen=512)`；SSE 输出标准 `id: <seq>` 行；支持 `Last-Event-ID` / `after_seq` 补发；游标过期时在 `hello` 中标明 `resumed: false, gap: true, earliest_seq` |
| **P0** | **Webhook 过滤、观测与 v2 签名** | `Webhook/Set` 支持 `messageTypes`、`includeSelfMessage`、`timeout`、`retryCount`；v2 签名头 `X-Webhook-Signature` 覆盖 `${TimestampMs}.${DeliveryID}.${rawBody}` | 已支持 `self_echo`、`X-WXR-Signature` (v1)、1 次重试和聚合 `stats`；**缺**事件过滤、最近投递明细、防重放时间戳/Delivery ID | 新增 `events`（兼容别名 `message_types`/`messageTypes`）白名单过滤 + 有界 `recent_deliveries` 环（50 条，脱敏不存密钥与正文）+ 保留 `X-WXR-Signature` 并追加 `X-WXR-Delivery` / `X-WXR-Timestamp` / `X-WXR-Timestamp-Ms` / `X-WXR-Signature-V2` |
| **P0** | **事件预解析上下文** | `wechatpad.message.v2` 预解析 `reply_context`、`download_context`、`friend_request.accept_body`、`app.group_invite.accept_body`、`contact_card` | `_normalize_event` 已有 `chat`/`chat_name`/`sender`/`sender_name`/`mine`/`kind`，但缺 `chat_kind`、`reply_context` 与轻量 XML 提示 | 新增 `chat_kind`（`private`/`group`/`official`/`system`）、`reply_context`（含字符串 `new_msg_id`）、以及针对 `msg_type=49`/`37`/`42` 的安全轻量元数据提示（不碰外部依赖、防 XXE） |
| **P1** | **Webhook 路由拆分与重试策略** | `Webhook/Business/Set` 按事件分 URL；`timeout`/`retryCount` 可配 | 单组 URL 固定 8s 超时 + 1 次重试 | 在 `_WebhookHub` 中支持可选 `timeout`（1–30s）、`retry_count`（0–3）与按事件路由规则 |
| **P1** | **引用回复与群 `@` 提及** | `POST /api/Msg/Quote`（直接透传 `reply_context`）；`POST /api/Msg/SendTxt` 支持 `At` 字段 | `wx_send_text_cgi` 仅发 `type=1` 纯文本，未填 `msg_source` `<atuserlist>`，无引用回复 `type=49 / appmsg type=57` | 在 `wxagent.mm` 扩展 `send_text` 支持 `at_wxids` 写入 `msg_source`，并新增 `quote` CGI 封装直接消费 `reply_context` |
| **P1** | **好友申请/入群邀请闭环** | `Friend/GetFriendRequestList` + `PassVerify`（吃 `accept_body`）；`Group/ConsentToJoin` | 已有 `/api/contacts/verify` 与 `/api/chatrooms/members/approve`，但需调用方手工解析 XML 提取 `v3`/`v4`/`ticket` | 在实时事件中解析 `msg_type=37`（`v1`/`v2`/`scene`）与群邀请链接（`msg_type=49`），并提供只读 pending 队列接口 |
| **P1** | **媒体下载与发送增强** | `Tools/Download*Binary`、`Voice/MessageTranscribe`、`Msg/UploadImg`/`SendFile`/`SendVoice`/`SendVideo`/`SendEmoji` | 已有本地离线 `.dat`/WXGF/SILK/OPUS 解码（`/api/media/*`）；**缺**在线发送图片/文件/语音/表情与在线消息 CDN 拉取 | 优先补齐常用 CDN/媒体发送（`uploadimg`/`sendfile`）以及 `media` 在线兜底下载；保留本地离线解码为首选零风控路径 |
| **P1** | **通讯录备注/黑名单与群治理** | `Friend/SetRemarks`、`Blacklist`、`GetFriendstate`；`Group/OperateChatRoomAdmin`、`GetQRCode`、`Quit`、`SetChatRoomRemarks`、`MoveContractList` | 已有 `oplog` 通用通道与建群/拉人/踢人/审批/改名/公告/详情 | 通过 `oplog` 快捷 `action` 补齐改备注、黑名单、群备注、保存通讯录；按需封装退群/管理员/群二维码 |
| **P2** | **联系人标签体系** | `Label/BatchAdd`、`List`、`ModifyContacts`（增量读后写，避免误清空）、`UpdateOrderVerified` | 暂未封装标签接口 | 参考 `Label/ModifyContacts` 设计**增量追加/移除**语义，明确隔离全量覆盖接口 |
| **P2** | **朋友圈素材上传与结构化同步** | `FriendCircle/UploadImage(s)`、`UploadVideo`、结构化 `SnsObject.Id` 字符串化、`MmSnsSync` 增量 | 已有 `sns/post`（纯文本/链接/raw XML）、`like`/`comment`/`op`/`timeline`/`userpage`/`detail` | 增加 CDN 图/视频上传闭环，以及把 `parsed` 中的 64 位 `sns_id` 输出为字符串副本 |
| **P2** | **幂等键（`client_request_id`）与限流保护** | `client_request_id` 防重复提交（冲突返回 `409`）；高频写操作返回 `429` + `Retry-After` | 发送依赖调用方不重试（`sendapi.py` 约定失败不自动重试）；`pat`/`revoke` 可传 `client_msg_id` | 对 `/api/send`、`/api/sns/post` 等写接口可选支持内存 TTL 幂等去重表 |
| **明确不做** | **支付/红包/云登录农场/灰产与未验证模块** | `TenPay/*`（16 个）、`Tools/GeneratePayQCode`、`GetBandCardList`、`Login/62data`/`A16Data`、`Tools/SetStep`、`QW/*`（76）、`Wxapp/*`（32）、`XiaoWei/*`（66） | `docs/PRIVATE_INTERFACES.md` §7.3 明确排除 `mmpay-bin` 支付/红包/密码令牌绕过 | **严格维持仓库边界**：不实现任何资金划转、红包、收款码、支付密码/证书绕过、修改步数或云端协议多槽位登录 |

---

## 3. `src/wxr/sendapi.py` 立即可落地的 4 项安全改进（Top 4 Safe Immediate Wins）

以下 4 项改进**完全在纯 Python `src/wxr/sendapi.py` 内完成**，零第三方依赖、不修改 `tools/wxagent.mm`、不破坏 [tests/test_smoke.py](../tests/test_smoke.py) 和 [tests/test_p0_security_and_bugs.py](../tests/test_p0_security_and_bugs.py) 中任何现有断言与契约，全部为**纯增量字段/头/可选参数**。

> **顺带已清理的既有死代码**：[src/wxr/sendapi.py](../src/wxr/sendapi.py) `do_POST` 中原第 1393 行被遮蔽的重复 `if path == "/api/friends":` 分支（读取 `qs` 而非 `body`）已在本次实现中移除，现仅保留 `do_GET` 与 `do_POST` 各一处合法路由，无行为变化。

### Win 1：请求追踪 `X-Request-ID` 与结构化错误字段（`request_id` / `error_code` / `retry_after_seconds`）

**现有契约保护**：不修改 `ok`、`code`、`error`、`hint`、`sock` 的语义与值。

**具体规格**：
- **请求头解析**：`H._request_id()` 读取入站请求头 `X-Request-ID`，仅允许 `[A-Za-z0-9._-]{1,64}`（防日志注入）；缺失或非法时生成 `req-<12位随机hex>`。
- **响应头**：在 `end_headers()`（或统一出口）固定附加：
  - `X-Request-ID: <request_id>`
  - 若 `_json(..., retry_after=N)` 传入正整数 `N`，同时附加 `Retry-After: <N>`。
- **JSON 响应体增量字段**：
  - 在 `_json(obj, code=200, retry_after=None)` 中，若 `isinstance(obj, dict)`：
    - 默认补 `"request_id": <request_id>`（不覆盖调用方已显式填入的值）。
    - 当 `obj.get("ok") is False` 且未显式含 `"error_code"` 时，按以下映射补充稳定字符串分类：

| 条件 | `error_code` |
| :--- | :--- |
| HTTP `400` / agent `code=1` | `"BAD_REQUEST"` |
| HTTP `401` | `"UNAUTHORIZED"` |
| HTTP `404` / agent `code=2` | `"NOT_FOUND"` |
| HTTP `409` / agent `code=3` | `"CONFLICT"` |
| agent `code=6` | `"RESOLVE_FAILED"` |
| HTTP `422` | `"UNPROCESSABLE_ENTITY"` |
| HTTP `429` | `"RATE_LIMITED"` |
| HTTP `503` / agent `code=7` | `"AGENT_UNAVAILABLE"` |
| agent `code=5` / HTTP `502` | `"BAD_GATEWAY"` |
| 其他 `ok=False` | `"INTERNAL_ERROR"` |

  - 当 `retry_after is not None and retry_after > 0` 时，附 `"retry_after_seconds": int(retry_after)`。

### Win 2：SSE 断点续传（`Last-Event-ID` / `after_seq`）与有界事件环

**现有契约保护**：[tests/test_smoke.py](../tests/test_smoke.py) 逐行读取 `if line.startswith("data: "): json.loads(line[6:])`，因此增加标准 SSE `id: <seq>\n` 行完全兼容现有客户端与测试；`hello` 帧保留 `type="hello"`、`mode="newsync"`、`hooked`、`seq`、`chat`。

**具体规格**：
- 在 `_RealtimeSyncHub` 中新增有界环形缓冲：
  - `self._history = collections.deque(maxlen=512)`（与 `wxagent.mm` 的 512 槽环对齐）。
  - 每条标准化事件入队前写入 `_history`，并记录 `_earliest_seq`（若缓冲非空为 `self._history[0]["seq"]`，否则 `0`）。
  - 新增方法 `history_since(after_seq: int, limit: int = 512) -> tuple[list[dict], bool, int]`：
    - 返回 `(events_with_seq_gt_after, has_gap, earliest_seq)`。
    - `has_gap` 判定：`after_seq > 0` 且缓冲非空且 `after_seq < earliest_seq - 1`（说明 `after_seq + 1` 已被淘汰）。
- 在 `_sse_sync(qs, hook_info=None)` 中：
  - 游标解析优先级：`after_seq` Query 参数 → `Last-Event-ID` HTTP 请求头；非数字或负值忽略并按 `0` 处理。
  - `hello` 帧新增增量字段：
    - `after_seq`: 解析出的续传游标（默认 `0`）
    - `resumed`: `bool`（当 `after_seq > 0` 且 `not has_gap` 时为 `True`）
    - `gap`: `bool`（游标过旧发生断档时为 `True`）
    - `earliest_seq`: 当前可回放的最小 `seq`
    - `replayed`: 即将补发的事件条数
  - 在 `hello` 帧之后、`while` 实时循环之前，补发所有匹配 `chat_filter` 且 `ev["seq"] > after_seq` 的缓冲事件，并用 `seen_seq` 去重避免与刚入 `sub_q` 的事件重复推送。
  - `_ev(obj, event_id=None)`：当传入 `event_id`（或 `obj.get("seq")` 为正整数且 `obj.get("type") == "message"`）时，先写入 `id: <seq>\n`，再写入 `data: <json>\n\n`。
- `_SYNC_HUB.status()`（同步透出到 `GET /api/sync/status` 和 `GET /api/webhook` 的 `sync` 字段）增量返回 `buffered`、`earliest_seq`。

### Win 3：Webhook 事件过滤（`events`）、投递历史环与兼容 v2 签名头

**现有契约保护**：
- [tests/test_smoke.py](../tests/test_smoke.py) 强断言：
  - `X-WXR-Signature` 必须继续为 `sha256=<hmac(secret, raw_body_bytes)>`；
  - `GET /api/webhook` 必须保留 `enabled`、`urls`、`has_secret`、`self_echo`、`stats`（`sent`、`failed`、`last_ts`、`last_status`、`last_error`）；
  - `POST /api/webhook` 仅传 `{"url": ..., "secret": ...}` 时默认行为不变（订阅全部事件）。

**具体规格**：
- **事件过滤配置**：
  - `POST /api/webhook` 接受可选字段 `events`（兼容别名 `message_types`、`messageTypes`）：字符串数组或逗号分隔字符串；未传时保持原值，初始默认 `["*"]`。
  - 非法类型（非 list/str）返回 HTTP `400` `{"ok": false, "error": "events 必须是字符串数组"}`。
  - 统一规范化为小写去重列表；匹配规则（任一命中即投递）：
    - `"*"`：全部放行；
    - 精确匹配 `event["type"]`（如 `"message"`、`"test"`）；
    - `"sync_message"`：匹配 `event["type"] == "message"` 且 `event.get("source") == "newsync"`（兼容 WeChatPadPro 习惯）；
    - `event.get("chat_kind")`（如 `"group"`、`"private"`、`"official"`、`"system"`）；
    - `f"msg_type:{event.get('msg_type')}"`（如 `"msg_type:1"`、`"msg_type:49"`）；
    - `event.get("kind")` 小写（如 `"文本"`、`"图片"`、`"卡片"`）。
- **投递历史环形日志**：
  - `_WebhookHub` 新增 `self._deliveries = collections.deque(maxlen=50)`。
  - 每次投递完成后记录一条**脱敏**元数据（绝不记录 `secret` 或消息正文 `text`/`raw_content`）：
    ```json
    {
      "delivery_id": "dlv-9f3c1a2b4d5e",
      "ts": 1798102600,
      "url": "http://127.0.0.1:9000/hook",
      "event": "message",
      "seq": 10,
      "ok": true,
      "status": 200,
      "error": "",
      "attempts": 1,
      "elapsed_ms": 14
    }
    ```
  - `snapshot()`（即 `GET /api/webhook`）增量返回 `"events": [...]` 与 `"recent_deliveries": [...]`（倒序或正序文档化，建议最新在前方便控制台直接渲染）。
- **附加 v2 投递头（保留 v1 `X-WXR-Signature`）**：
  - 每次 POST 固定附加：
    - `X-WXR-Delivery: <delivery_id>`
    - `X-WXR-Timestamp: <unix_seconds>`
    - `X-WXR-Timestamp-Ms: <unix_ms>`
  - 若配置了 `secret`：
    - **保留** `X-WXR-Signature: sha256=<HMAC-SHA256(secret, raw_body_bytes)>`（100% 兼容既有测试与接收端）；
    - **新增** `X-WXR-Signature-Version: v2`
    - **新增** `X-WXR-Signature-V2: sha256=<HMAC-SHA256(secret, f"{ts_ms}.{delivery_id}.".encode("utf-8") + raw_body_bytes)>`（防重放、防跨投递伪造）。

### Win 4：实时事件预解析上下文（`chat_kind`、`reply_context` 与轻量 `event_meta`）

**现有契约保护**：`_normalize_event` 的所有现有字段（`type`、`source`、`seq`、`msg_id`、`new_msg_id`、`msg_seq`、`ts`、`msg_type`、`kind`、`chat`、`chat_name`、`from_user`、`to_user`、`sender`、`sender_name`、`mine`、`text`、`raw_content`、`push_content`）**名称与类型全部保持不变**。

**具体规格**：
- `chat_kind`（字符串）：
  - 复用现有会话分类逻辑：`"chatroom"` → `"group"`，`"friend"` → `"private"`，`"official"` → `"official"`，`"system"` → `"system"`。
- `reply_context`（对象）：
  ```json
  {
    "chat": "123456@chatroom",
    "chat_kind": "group",
    "msg_id": 1631208726,
    "new_msg_id": "8287051121387889586",
    "msg_seq": 826879956,
    "msg_type": 1,
    "create_time": 1798102494,
    "from_user": "123456@chatroom",
    "sender": "wxid_example_0001",
    "sender_name": "张三"
  }
  ```
  - 关键设计：`reply_context.new_msg_id` 使用**字符串**编码 64 位 ID，彻底规避 JS / JSON 解析器浮点精度丢失（可直接透传给未来 `POST /api/quote` 与现有 `/api/revoke`）。
- 轻量 `event_meta`（可选字典，仅在能安全提取时填充，**零外部依赖、禁止解析 DTD/外部实体**）：
  - `msg_type == 49`：用简单正则提取 `<appmsg>...<type>N</type>`（如 `app_type: 57` → `subtype: "quote"`、`6` → `"file"`、`5` → `"link"`、`33`/`36` → `"miniprogram"`）。若匹配到 `<title>` 仅做长度截断（≤ 120 字符）的非敏感摘要，解析异常一律静默忽略。
  - `msg_type == 37`：标记 `{"subtype": "friend_request"}`（待 P1 实测 macOS XML 结构后再补 `accept_body`）。
  - `msg_type == 42`：标记 `{"subtype": "contact_card"}`。
  - 其他类型不强行解析 XML，保持事件体轻量。

---

## 4. 推荐验收用例（供 `tests/` 扩展）

1. **`X-Request-ID` 与 `error_code`**：
   - 传入自定义 `X-Request-ID: my-trace-1` 时，响应头与 JSON body 的 `request_id` 均原样回显；缺失时自动生成非空 `req-*`；
   - 传入含换行/空格的非法 `X-Request-ID` 时被忽略并重新生成；
   - `400` / `401` / `404` / `503` 错误响应携带对应 `error_code` 且保留原有 `ok`/`code`/`error`。
2. **SSE 断点续传**：
   - 先产生 3 条事件（`seq=1,2,3`），再使用 `after_seq=1` 或请求头 `Last-Event-ID: 1` 连接 `/api/events?mode=sync`，验证 `hello` 含 `resumed: true, replayed: 2`，且收到 `id: 2`、`id: 3` 两条补发帧、不重复收到 `seq=1`；
   - 当 `after_seq` 过旧超出 512 缓冲时，`hello` 返回 `resumed: false, gap: true, earliest_seq > after_seq`。
3. **Webhook 过滤、投递记录与 v2 签名**：
   - 配置 `events: ["group"]` 后，私聊消息不投递，群聊消息正常投递；
   - 配置 `events: ["*"]` 或省略 `events` 时全部投递；
   - 配置 `events: "not-a-valid-type"`（如整型）返回 `400`；
   - 接收端同时校验 `X-WXR-Signature`（v1，原文为 raw body）和 `X-WXR-Signature-V2`（原文为 `${ts_ms}.${delivery_id}.${raw_body}`）均通过；
   - `GET /api/webhook` 的 `recent_deliveries` 记录最近投递状态且**不包含** `secret` 与消息正文 `text`。
4. **预解析上下文**：
   - 群聊消息包含 `chat_kind == "group"` 且 `reply_context.new_msg_id` 为字符串；
   - 私聊文本包含 `chat_kind == "private"`；
   - `msg_type=49` 且 `<type>57</type>` 的引用消息包含 `event_meta.subtype == "quote"`；畸形 XML 不崩溃。

---

## 5. 消息发送链路深度优化方案（Message Sending Optimization Spec）

> 对照来源：`docs/Msg.md`（`SendTxt.At`、`Quote.reply_context`、`SendAppMessage` 批前校验与上限 20）、`docs/Group.md`、`docs/Tools.md`、`docs/Voice.md`、`docs/Friend.md`，以及本仓库现有实现：
> - [tools/wxagent.mm](../tools/wxagent.mm)（`CoQuoteReq`、`core_probe_or_send`、`wx_send_text_cgi`、`op_send`、`resolve_cgi_cmdid_by_uri`、`jstr_list`）
> - [src/wxr/agent.py](../src/wxr/agent.py)（`send()`）
> - [src/wxr/sendapi.py](../src/wxr/sendapi.py)（`POST /api/send`、`_normalize_event`、`reply_context`）
> - [src/wxr/cli.py](../src/wxr/cli.py)（`cmd_send`）
> - [src/wxr/mcp.py](../src/wxr/mcp.py)（`wx_send_text`）
> - [src/wxr/sendapi_ui/js/catalog.js](../src/wxr/sendapi_ui/js/catalog.js)（`messaging` 分组）

### 5.1 `tools/wxagent.mm` 原生发送链路核查结论

| 能力 | `wxagent.mm` 精确位置 | 底层现状 | 本轮是否可安全改 `wxagent.mm` |
| :--- | :--- | :--- | :---: |
| **CGI 文本发送 (`newsendmsg` `522`)** | `wx_send_text_cgi`（第 3756–3806 行） | `PbW item` 仅写 field `1`（`to_wxid` SKStr）、`2`（`text`）、`3`（`1` Text）、`4`（`now_ts`）、`5`（`cid`）、`7`（`0`）；**缺少 field `6`（`MsgSource`）** | ✅ **安全可改**（可选参数默认空；为空时 Wire 字节与现状完全一致，不破坏 `make agent && make probe`） |
| **群 `@` 提及 (`msg_source`)** | `op_send`（第 4289–4390 行） | 可新增 `char msg_source[4096]`（`jstr(js, "msg_source", ...)`）透传至 `wx_send_text_cgi` 写入 field `6`：`<msgsource><atuserlist>wxid_a,wxid_b</atuserlist></msgsource>`；当 `msg_source` 非空时应走 `via="cgi"` | ✅ **安全可改**（纯增量可选字段；纯文本默认行为不变） |
| **Core 引用 (`CoSendTextMessage`)** | `CoQuoteReq`（第 1281–1286 行）；`core_probe_or_send`（第 1349–1351 行） | `struct CoQuoteReq { int32_t refer_flag; uint32_t _pad; std::string quote_str; }`（`static_assert == 32`）已占位，默认 `{-1, 0, {}}`；`ext_str` 为空 | ❌ **暂不盲改**（macOS `4.2.2` 运行期 `refer_flag` 非 `-1` 枚举与 `quote_str` XML 格式尚未实测抓包） |
| **CGI 引用 (`sendappmsg` `222`)** | 仓库内暂未出现 `sendappmsg` | `resolve_cgi_cmdid_by_uri(uri, fallback)`（第 1396 行）支持按 `__cstring` 动态解析任意 CGI，但 `sendappmsg` 请求结构体及 `222` 尚未在 `4.2.2` 实测 | ⚠️ **仅在 Python 侧封装显式可选通道**（不盲改 `wxagent.mm`；通过 `rawcgi` 透传或明确返回 `QUOTE_UNVERIFIED` / 显式 `quote_fallback`） |
| **文本缓冲上限保护** | `op_send`（第 4290 行） | `char text[32768]`（UTF-8 字节上限约 ~10,900 个中文字符），超长会被静默截断 | ✅ **Python 侧先分片保护**（`split_long` + `max_chars` 避免触发底层截断） |

**推荐对 `tools/wxagent.mm` 的最小安全补丁（可选、向后兼容）**：
1. `wx_send_text_cgi`（第 3756 行）末尾新增默认参数 `const char *msg_source = nullptr`：
   ```cpp
   if (msg_source && msg_source[0]) item.str(6, msg_source);
   ```
2. `op_send`（第 4290 行）新增 `char msg_source[4096] = {0};` 与 `jstr(js, "msg_source", msg_source, sizeof msg_source);`：
   - 若 `via == "cgi"` 调用 `wx_send_text_cgi(core_to, text, &mid, &nmid, &cts, msg_source)`；
   - 若 `via == "core"` 且 `msg_source[0]` 非空，直接跳过 `CoSendTextMessage`（因其不接受 XML `msg_source`）而走 `wx_send_text_cgi`（返回 `via: "core->cgi"` 或 `via: "cgi"`）。
3. 既有 `jstr_list`（第 2972 行）已存在，无需再新增 JSON 解析器；XML `<msgsource>` 建议在 `sendapi.py` 侧完成校验、XML 转义与去重拼接，减少 C++ 侧字符串处理风险。

### 5.2 向后兼容的发送优化规格（`sendapi.py` / `agent.py` / `cli.py` / `mcp.py` / `sendapi_ui`）

#### (1) `client_request_id` 幂等去重表（TTL + 冲突检测）

- **参数**：`POST /api/send`（与 `POST /api/send/batch` 单项）接受可选字符串 `client_request_id`（限长 `[A-Za-z0-9._:-]{1,128}`，非法返回 `400 BAD_REQUEST`）。
- **存储**：`sendapi.py` 内存线程安全 `_IdempotencyStore`（`OrderedDict`，TTL 默认 `600s`、上限 `1024` 条，过期惰性清理）。
- **指纹**：对归一化请求摘要（`wxid/chat`, `text`, `via`, `dry`, `at_list`, `reply_to` 的 canonical JSON）计算 SHA-256。
- **语义**：
  - 首次请求：正常执行并仅对 `ok: true`（或确定性结果）缓存响应快照（不含动态 `request_id`），响应含 `client_request_id` 与 `"deduplicated": false`；
  - 同 ID 同指纹命中：直接返回缓存结果，**不再调 agent**，附 `"deduplicated": true`；
  - 同 ID 不同指纹：返回 HTTP `409`、`error_code: "IDEMPOTENCY_CONFLICT"`、`ok: false`（对齐 WeChatPadPro `409` 语义）。

#### (2) 可选防刷限流器（默认关闭）

- **配置**：`--send-interval-ms <int>` / 环境变量 `WXR_SEND_MIN_INTERVAL_MS`（默认 `0` = **关闭**，确保所有现有测试与正常交互零延迟）。
- **规则**：当 `min_interval_ms > 0` 且非 `dry=true` 时，对真实发送按全局（或可选按 `chat`）记录上次发送单调时间戳：
  - 若距离上次发送不足 `min_interval_ms`，立即拒绝发送（不阻塞工作线程），返回：
    - HTTP **`429`**
    - Header `Retry-After: <ceil_seconds>`
    - Body：`{"ok": false, "error": "rate limited", "error_code": "RATE_LIMITED", "retry_after_seconds": <int>, "retry_after_ms": <int>}`
- 同步对齐 WeChatPadPro `429` + `Retry-After` + `retry_after_seconds` 约定。

#### (3) `POST /api/send/batch`（批量多目标发送）

- 参考 WeChatPadPro `POST /api/Msg/SendAppMessage`：**在发送第一条前完成全批校验**，默认上限 `20` 条（硬上限 `50` 条，防止误操作刷屏）。
- **请求体**：
  ```json
  {
    "items": [
      {"chat": "filehelper", "text": "hello 1", "client_request_id": "b-001"},
      {"wxid": "123456@chatroom", "text": "@张三 同步进度", "at_list": ["wxid_example_0001"]}
    ],
    "via": "core",
    "dry": false,
    "delay_ms": 0,
    "stop_on_error": false,
    "split_long": false,
    "max_chars": 2000
  }
  ```
- **校验与约束**：
  - `items` 必须为非空列表且长度 `<= 20`（超限返回 `400 BAD_REQUEST`；可通过 `max_items` 显式放宽但不超过 `50`）；
  - `delay_ms` 范围 `[0, 5000]`（避免长时间占住 HTTP 线程；`dry=true` 时忽略 sleep）；
  - 每项校验 `chat`/`wxid` 与 `text` 必填，`via` 合法；任一项非法则整批返回 `400` 且零发送。
- **响应体**（逐项返回，不因单项失败吞掉结果）：
  ```json
  {
    "ok": true,
    "total": 2,
    "succeeded": 2,
    "failed": 0,
    "items": [
      {"index": 0, "ok": true, "wxid": "filehelper", "via": "cgi", "new_msg_id": "702216530442881701", "receipt": null},
      {"index": 1, "ok": true, "wxid": "123456@chatroom", "via": "cgi", "new_msg_id": "702216530442881702", "receipt": null}
    ]
  }
  ```

#### (4) 长文本安全自动分片（`split_long` / `max_chars`）

- **参数**：`POST /api/send` 新增可选 `split_long: bool = false`、`max_chars: int = 2000`（允许范围 `[100, 8000]`；同时确保单块 UTF-8 字节数不超过安全阈值 `24000`，远离 `wxagent.mm` 的 `32768` 字节缓冲上限）。
- **分片算法**：纯 Python 确定性切分，优先按 `\n\n` → `\n` → 中文/英文句号（`。！？.!?`）→ 空白 → 硬切分，不拆断 Unicode 字符、不丢内容。
- **行为**：
  - `split_long=false`（默认）：单次发送保持完全向后兼容；
  - `split_long=true` 且需分片（`len(chunks) > 1`）：仅在首块附带 `at_list`/`reply_to`（避免重复 `@` 或重复引用），按序发送，响应保留顶层兼容字段（取首块/末块）并新增：
    - `"chunked": true`
    - `"chunk_count": N`
    - `"chunks": [{"index": 0, "chars": 1800, "ok": true, "msg_id": ..., "new_msg_id": "..."}, ...]`
  - 某分片失败时立即停止后续分片，返回 `ok: false` 与已完成 `chunks` 供调用方人工处理（遵守失败不自动重试原则）。

#### (5) 群 `@` 提及（`at_list` / `mentions`）与引用回复（`reply_to` / `reply_context`）

- **群 `@` 提及**：
  - `POST /api/send` 接受可选 `at_list`（别名 `mentions`）：`list[str]` 或逗号分隔字符串；允许普通 `wxid` 与 `"notify@all"`（`@所有人`）。
  - 仅在 `chat_kind == "group"`（`...@chatroom`）时生成 XML：`"<msgsource><atuserlist>" + ",".join(xml_escape_dedup(at_list)) + "</atuserlist></msgsource>"`（非群聊传 `at_list` 返回 `400 BAD_REQUEST` 或显式校验报错，避免误发脏 `msgsource`）。
  - 若请求同时带 `at_list` 与 `via="core"`，自动路由到 `via="cgi"` 并附 `msg_source`（因 `CoSendTextMessage` 不接受 `msg_source`）；若 `agent.send(..., msg_source=...)` 透传给支持 `msg_source` 的 `wxagent.dylib`，即可原生生效。
  - **幂等指纹与日志**：`at_list` 纳入 `client_request_id` 哈希，且不把敏感正文写入日志。
- **引用回复**：
  - `POST /api/send` 接受可选 `reply_to`（别名 `reply_context`）：支持直接透传 `newsync` 事件产出的 `reply_context` dict（含 `new_msg_id` 字符串、`msg_type`、`sender`、`sender_name`、`chat`、`create_time`），或简写整数/字符串 `new_msg_id`。
  - 新增纯 Python 构造器 `_build_quote_appmsg_xml(text, reply_ctx, quote_content="")`（严格 XML 转义，包含 `<appmsg appid="" sdkver="0"><title>...</title><type>57</type><refermsg>...</refermsg></appmsg>`）。
  - **安全策略（绝不静默伪造原生引用）**：
    - `quote_mode` 可选：
      - `"cgi"`（默认当传了 `reply_context`）：若显式启用 `rawcgi` 试验通道（如 `WXR_ENABLE_QUOTE_CGI=1` 或传 `quote_mode="rawcgi"`），通过 `rawcgi` 调用 `/cgi-bin/micromsg-bin/sendappmsg`（`cmdid=222`）；否则明确返回 `501` / `422`（`error_code: "QUOTE_NOT_ENABLED"`，附可透传 `appmsg_xml` 预检结果或提示）；
      - `"prefix"` / `quote_fallback: true`：仅在调用方**显式要求**降级时，自动拼装可读文本引用前缀（如 `「张三: 原文摘要」\n────────\n回复正文`）走普通文本发送，并在响应中标注 `"quote_applied": "text_prefix"`。
  - `dry=true` 时可完整校验 `reply_context` 并返回 `"quote_ready": true` 与 `"chat_kind"`，方便联调与单测。

#### (6) 统一发送响应增量字段

在保留原有 `ok`、`via`、`task_id`、`local_id`、`msg_id`、`create_time`、`ret`、`receipt`、`request_id` 的基础上，统一补充（向后兼容）：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `wxid` | `string` | 归一化后的目标 `wxid` / `@chatroom` / `filehelper` |
| `chat_kind` | `string` | `"private"` / `"group"` / `"official"` / `"system"` |
| `via` | `string` | 实际生效路线（`"core"` / `"core->cgi"` / `"cgi"` / `"slot"` / `"key"` / `"dry"`） |
| `msg_id` | `int` | 服务端短消息 ID（若可得） |
| `new_msg_id` | `string` | **字符串**化的 64 位服务端消息 ID（防 JS `2^53-1` 精度丢失；注：顶层若 `wxagent` 原生返回了整数 `new_msg_id`，可提供 `new_msg_id_str` 或统一字符串化前先核对现有测试——**建议保留原有 `new_msg_id` 并确保 `reply_context.new_msg_id` 与新增 `new_msg_id_str` 为字符串，或仅在无现有 int 强断言时转为字符串**） |
| `client_request_id` | `string` | 传入时回显；命中幂等缓存时附 `"deduplicated": true` |
| `at_list` | `string[]` | 实际附加 `@` 提及的去重列表（仅在传入时返回） |
| `quote_applied` | `string` | `"none"` / `"rawcgi"` / `"text_prefix"`（仅在传入 `reply_to` 时返回） |
| `receipt` | `bool \| null` | DB 落库回查结果（`null` 表示未配密钥） |
| `request_id` | `string` | 与 HTTP `X-Request-ID` 响应头一致 |

> **兼容性提醒**：[tests/test_smoke.py](../tests/test_smoke.py) 第 486 行附近测试 `via="cgi"` 时请勿破坏既有数值字段类型，因此推荐**保留 `new_msg_id` 原值并补充 `new_msg_id_str: "<str>"`**，同时确保 `reply_context.new_msg_id` 始终为字符串。

#### (7) `agent.py` · `cli.py` · `mcp.py` · `sendapi_ui/js/catalog.js` 同步清单

1. **[src/wxr/agent.py](../src/wxr/agent.py)**：
   - `send(..., msg_source: str | None = None)`：仅在 `msg_source` 非空时写入 JSON 请求字段 `"msg_source"`（完全向后兼容）。
2. **[src/wxr/cli.py](../src/wxr/cli.py)**：
   - `./wxr send` 增加可选参数：`--via {core,cgi,auto,slot,key}`、`--at <wxid[,wxid2]>`、`--reply-to <new_msg_id>`、`--quote-prefix`、`--split-long`、`--max-chars <int>`、`--idempotency-key <id>`（默认参数保持旧行为）。
   - 若指定 `--via`/`--at`/`--split-long`/`--idempotency-key` 等新能力，走 `sendapi` HTTP 或 `agent.send`（无密钥同样可用）。
3. **[src/wxr/mcp.py](../src/wxr/mcp.py)**：
   - 升级 `wx_send_text` `inputSchema`（增量可选字段）：
     - `at_list`: `array[string]`（群 `@` 提及）
     - `reply_context`: `object`（直接透传 `wx_recent_events` 返回的 `reply_context`）
     - `quote_fallback`: `boolean`（是否允许降级为文本引用前缀，默认 `false`）
     - `split_long`: `boolean`（长文本自动分片，默认 `false`）
     - `max_chars`: `integer`（分片阈值，默认 `2000`）
     - `client_request_id`: `string`（幂等去重键）
   - 可选新增 `wx_send_batch`（`min_profile: "assistant"`，走 `POST /api/send/batch`，受 `--allow-chats` 逐项白名单校验！）。
4. **[src/wxr/sendapi_ui/js/catalog.js](../src/wxr/sendapi_ui/js/catalog.js)**：
   - 在 `messaging` 分组更新 `send` 预设（增加「群 @ 提及」「长文本分片」「幂等重试」presets），并新增 `send-batch` 条目（`POST /api/send/batch`）。
