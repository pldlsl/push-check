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

所以改用 Actions 跑。延迟由外部定时器每分钟派发一次来压缩，详见下文「频率」。

---

## 工作方式

### 三条数据通路取并集

单看任何一条都会漏或慢，所以每轮三条都拉，谁有就用谁：

| 通路 | 需要什么 | 特点 |
| --- | --- | --- |
| `x/polymer/web-dynamic/v1/opus/feed/space` | 免签名免登录 | 图文覆盖最深（20 条/页，可翻页）；但索引滞后几分钟，且**完全不含视频投稿** |
| `x/polymer/web-dynamic/v1/feed/space` | wbi 签名 | 含视频（`DYNAMIC_TYPE_AV`）、转发等全部类型；返回不稳定，需重试 |
| `x/polymer/web-dynamic/v1/feed/all` | 登录 Cookie + 已关注该 UP | **索引最快**，自带 `pub_ts`；混着所有关注 UP，本 UP 条数少 |

三条按 opus ID 合并去重，同 ID 时用信息更全的那份（更长的正文、`pub_ts`、封面、链接）。
所以既不会漏视频，也能在最快的那条通路上抢先看到新动态。

### 去重与「抢坑」

`state.json` 存已推送过的动态指纹，作为持久基线。首次运行只建基线不推送。

**推送前先抢坑，再推送** —— 顺序决定会不会重复：

```
1. 抓取，算出 new_items（基线里没有的 ID）
2. claim()：把这批 ID 写进云端 state.json
   ├─ 写成功 → 这批归我，继续推送
   └─ 已被别人写进去（sha 冲突重试后仍被占）→ 什么都不做，
      日志打印「[跳过] 这批更新已被其他实例推送，不重复推送」
3. 调 WxPusher 推送微信
4. 推送失败 → 回滚：把刚抢到的 ID 从基线移除，避免永久漏推
```

写基线走 GitHub Contents API 的条件写（带 `sha`），冲突返回 409 自动重试 3 次，
**不经过 `git`**，所以不会有 rebase 冲突导致「推了但基线没落地」的情况。

### 充电专属动态

带 `SESSDATA` 才能看到**充电专属**动态的正文；不带只能看到「充电专属动态，加入即可解锁观看」的占位文案。

判两个独立字段：`exclusive`（是否充电专属，看 `basic.is_only_fans` 或 badge 文案）和 `locked`（是否真没解锁，看正文含「加入即可解锁」/「解锁观看」）。拆开是因为登录后 badge 会变成对象但正文已解锁，混在一起会误报。

### 隐私设计

| 位置 | 处理 |
| --- | --- |
| 目标 UID / 名字 | 只存 Secrets 的 `TARGETS`，代码里零硬编码 |
| `state.json` 的 key | `t_` + `sha256(SALT:uid)` 前 12 位 |
| `state.json` 的 value | 每条动态存 `sha256(SALT:id:opus_id)` 前 16 位，拼不出 `bilibili.com/opus/<id>` |
| 日志 | 只用 `#1` 序号，不打印名字、不打印正文，只打条数与字数 |
| Cookie / token / 盐 | 全部在 Secrets，任何文件里都不出现 |

盐（`STATE_SALT`）本身也是密钥，不写在代码里 —— 否则拿公开代码里的固定盐
去枚举 9 位 UID 就能对上号。

所以即使仓库是 public，公开内容也只是「某个不知道是谁的 UP，有若干条动态」这种无信息量的计数。

---

## 频率

外部定时器（Cloudflare Cron，最小 1 分钟）按北京时间分时段派发，工作流被派发一次跑 2 轮（间隔 30 秒）：

| 时段 | 派发 | 实际时效 |
| --- | --- | --- |
| 09:00–14:59 | 每 1 分钟 | **约 30 秒** |
| 15:00–23:59 | 每 5 分钟 | 5 分钟 |
| 00:00–08:59 | 不唤醒 | — |

GitHub 自带的 cron（`*/30 1-15 * * *`）只作兜底，平时用不上（它的排队不精确，最细 5 分钟）。

---

## 部署

1. 本仓库只放代码、README 和 `state.json`。
2. Secrets 需要配：`TARGETS` `STATE_SALT` `SESSDATA` `BILI_JCT` `DEDEUSERID` `BUVID3` `WXPUSHER_TOKEN` `WXPUSHER_UID` `GH_PAT`
3. 工作流：`.github/workflows/push.yml`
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

若以后改回 private，必须把 `ROUNDS` 调回 `"1"`，并把外部定时器的 `FAST_EVERY` 改成 10、`SLOW_EVERY` 改成 60，否则 2000 分钟几天就耗尽。

### 换 B 站账号（SESSDATA 过期时）

SESSDATA 一般能撑几个月。过期后日志会变成「未登录」，充电动态退回占位文案。重新扫码后重传 secrets 即可。

### 加更多 UP 主

只改 Secrets 里的 `TARGETS`，逗号分隔，不需要改代码。

---

## 接口现状（2026-12 实测）

| 接口 | 状态 |
| --- | --- |
| `x/polymer/web-dynamic/v1/opus/feed/space` | ✅ 免签名，20 条/页；`pub_time` 恒空、`author` 为 null |
| `x/polymer/web-dynamic/v1/feed/space` | ✅ 需 wbi 签名，含全部类型，常返回 0 条需重试 |
| `x/polymer/web-dynamic/v1/feed/all` | ✅ 需 Cookie + 已关注，索引最快 |
| `dynamic_svr/v1/dynamic_svr/space_history` | ❌ 404 已下线 |
| `x/space/dynamic` | ❌ 404 |
| `x/polymer/web-dynamic/v1/opus/detail` | ❌ code=-400 |
| `x/polymer/web-dynamic/v1/detail` | ❌ code=4101139 |

（推送渠道用 WxPusher：免费额度 2000 条/天，不需要实名。PushPlus 已弃用 —— 2024-08-01 起强制实名认证，未实名返回 `code 905 未实名认证用户无法发送消息`。）
