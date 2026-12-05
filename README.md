# B站 UP 主动态 → 微信推送（GitHub Actions 版）

监控指定 B 站 UP 主的动态，一有新动态就往微信推一条通知。**不需要电脑开机**，也**不需要云服务器**。

> 本仓库刻意做成「公开也看不出是谁」：目标 UP 主的 UID 与名字只存在 Secrets 里，去重基线存的是加盐摘要而不是原始 ID，日志不打印名字、不打印正文。仓库里没有任何能指回具体账号或具体动态的内容。

---

## 为什么是 GitHub Actions

先试过 Cloudflare Workers（免费、自带 Cron、延迟低），被 B 站直接封死：

```
opus/feed/space(带cookie) -> HTTP 412 code=-412 msg=request was banned
x/web-interface/card      -> HTTP 412 code=-412 msg=request was banned
x/web-interface/nav       -> HTTP 412 code=-412 msg=request was banned
```

7 个 B 站端点**全部** 412，加全套浏览器请求头（sec-ch-ua / sec-fetch-*）也没用 —— 是 Cloudflare 数据中心 IP 段被 B 站风控整段封。所有公共 CORS 中转（allorigins / codetabs / corsproxy / jina / thingproxy / yacdn）和十几个公共 RSSHub 实例也都失效了。

GitHub Actions 的 runner（Azure `eastus2`）实测**正常**：

```
opus: 200
opus+cookie: 200
card: 200
```

所以改用 Actions 跑。代价是：Cron 最细 5 分钟，实际延迟通常 5–15 分钟（GitHub 的定时任务排队不精确）。

---

## 工作方式

- `bili_actions.py` 每轮拉 `x/polymer/web-dynamic/v1/opus/feed/space`（免 wbi 签名），最多翻 2 页约 40 条。
- `state.json` 存已推送过的动态指纹，提交回仓库形成持久基线。首次运行只建基线不推送。
- 带 `SESSDATA` 才能看到**充电专属**动态的正文；不带只能看到「充电专属动态，加入即可解锁观看」的占位文案。
- 有新指纹就调 WxPusher 发微信，然后只把那批新指纹写回基线。
- 判两个独立字段：`exclusive`（是否充电专属，看 badge.text 或正文）和 `locked`（是否真没解锁，看正文含「加入即可解锁」/「解锁观看」）。拆开是因为登录后 badge 会变成对象但正文已解锁，混在一起会误报。

### 隐私设计

| 位置 | 处理 |
| --- | --- |
| 目标 UID / 名字 | 只存 Secrets 的 `TARGETS`，代码里零硬编码 |
| `state.json` 的 key | `t_` + `sha256(SALT:uid)` 前 12 位 → 仓库里看到的是 `t_7b5cd3ef1950` 这种 |
| `state.json` 的 value | 每条动态存 `sha256(SALT:id:opus_id)` 前 16 位，拼不出 `bilibili.com/opus/<id>` |
| 日志 | 只用 `#1` 序号，不打印名字、不打印正文，只打条数与字数 |
| Cookie / token | 全部在 Secrets，任何文件里都不出现 |

所以即使把仓库设为 public，公开内容也只是「某个不知道是谁的 UP，有若干条动态」这种无信息量的计数，不构成身份泄漏。

---

## 部署

1. 本仓库只放代码、README 和 `state.json`。
2. Secrets 需要配：`TARGETS` `SESSDATA` `BILI_JCT` `DEDEUSERID` `BUVID3` `WXPUSHER_TOKEN` `WXPUSHER_UID` `GH_PAT`
3. 工作流：`.github/workflows/bili-push.yml`
4. `TARGETS` 格式（**只在 Secrets 里填**，不要写进 yml）：

   ```
   <uid>:<显示名>,<uid>:<显示名>
   ```

   显示名只用于推送标题，不会出现在日志或任何提交里。

### 关于 Actions 配额

| 仓库类型 | 免费额度 |
| --- | --- |
| public | 不计分钟数，随便跑 |
| private | 2000 分钟/月，每次 run **向上取整到分钟** |

本仓库是 **public**，所以配额不构成约束，单次跑 2 轮（`ROUNDS: "2"`，间隔 30 秒），9–15 点约 30 秒时效。

若以后改回 private，必须把 `ROUNDS` 调回 `"1"`，并把 Cloudflare 触发器的 `FAST_EVERY` 改成 10、`SLOW_EVERY` 改成 60，否则 2000 分钟几天就耗尽。

### 换 B 站账号（SESSDATA 过期时）

SESSDATA 一般能撑几个月。过期后日志会变成「未登录」，充电动态退回占位文案。重新扫码后重传 secrets 即可。

### 加更多 UP 主

只改 Secrets 里的 `TARGETS`，逗号分隔，不需要改代码。

---

## 接口现状（2026-12 实测）

| 接口 | 状态 |
| --- | --- |
| `x/polymer/web-dynamic/v1/opus/feed/space` | ✅ 主源，免签名，20 条/页 |
| `x/polymer/web-dynamic/v1/feed/space` | ⚠️ 需 wbi 签名，且常返回 0 条 |
| `dynamic_svr/v1/dynamic_svr/space_history` | ❌ 404 已下线 |
| `x/space/dynamic` | ❌ 404 |
| `x/polymer/web-dynamic/v1/opus/detail` | ❌ code=-400 |
| `x/polymer/web-dynamic/v1/detail` | ❌ code=4101139 |

`opus/feed/space` 的 `pub_time` 恒为空字符串、`author` 为 null，所以推送里不带发布时间。

（推送渠道用 WxPusher：免费额度 2000 条/天，不需要实名。PushPlus 已弃用 —— 2024-08-01 起强制实名认证，未实名返回 `code 905 未实名认证用户无法发送消息`。）
