# -*- coding: utf-8 -*-
"""
定时抓取 + 微信推送（GitHub Actions 版）

设计目标之一：**仓库设为 public 也不泄漏任何身份信息**。
  - 目标 UID 与显示名全部放在仓库 Secrets（TARGETS），代码里没有任何硬编码。
  - 去重基线 state.json 存的是动态 ID 的加盐摘要（不是原文），既反推不出
    UID，也反推不出是哪条动态 —— 拿 ID 去 bilibili.com/opus/<id> 也拼不出来。
  - 日志不打印 UP 名字、不打印动态正文，只打序号和字数。
  - 所有 Cookie / token 只在 Secrets。

数据源：x/polymer/web-dynamic/v1/opus/feed/space
  免 wbi 签名、免登录可拿到公开动态；带 SESSDATA 才能看到充电专属正文。
"""

import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

OPUS_API = "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/feed/space"
FEED_SPACE_API = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"
NAV_API = "https://api.bilibili.com/x/web-interface/nav"
WXPUSH_API = "https://wxpusher.zjiecode.com/api/send/message"

# wbi 签名用的字符重排表（B 站前端硬编码，固定 64 位）
MIXIN_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9,
             42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1,
             60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52]
FEATURES = ("itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote,endFooterHidden,"
            "decorationCard,onlyfansAssetsV2,ugcDelete,onlyfansQaCard")

_MIXIN = {"key": "", "ts": 0.0}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "state.json")
SEEN_LIMIT = 600
FAST_PAGES = 3
# 数据源版本：每次新增/变更抓取通路都 +1，触发一次静默吸收（只补基线不推送）
SRC_VER = 3

# 加盐哈希：即使有人拿到 state.json 也无法反推 UID / 动态 ID。
# SALT 本身也是密钥，放在 Secrets.STATE_SALT，不写在公开代码里 —— 否则
# 拿公开代码里的 salt 去暴力枚举 9 位 UID 就能对上。
SALT = ""


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


def init_salt():
    """从 Secrets 读盐；缺省时退化成一个不含任何历史指纹的固定串。

    注意：这里的兜底值刻意与任何历史版本用过的盐都不同，避免有人拿旧提交里的
    哈希反推。公开部署必须配 STATE_SALT。
    """
    global SALT
    SALT = env("STATE_SALT") or "nosalt-v1"
    if not env("STATE_SALT"):
        print("[warn] 未配置 STATE_SALT，使用兜底盐")
    return SALT


def key_of(uid):
    """uid -> 脱敏 key，形如 t_9f2c1a4b7e0d"""
    h = hashlib.sha256((SALT + ":" + str(uid)).encode("utf-8")).hexdigest()
    return "t_" + h[:12]


def did_of(opus_id):
    """opus_id -> 脱敏去重标记。state.json 里只存这个，公开也拼不回原动态。"""
    h = hashlib.sha256((SALT + ":id:" + str(opus_id)).encode("utf-8")).hexdigest()
    return h[:16]


def load_state():
    if not os.path.exists(STATE_PATH):
        return {}
    with open(STATE_PATH, encoding="utf-8-sig") as f:
        try:
            return json.load(f)
        except Exception:
            return {}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def build_cookie():
    bits = []
    for k, v in (
        ("SESSDATA", env("SESSDATA")),
        ("bili_jct", env("BILI_JCT")),
        ("DedeUserID", env("DEDEUSERID")),
        ("buvid3", env("BUVID3")),
    ):
        if v:
            bits.append("%s=%s" % (k, v))
    return "; ".join(bits)


def http_get(url, cookie, headers_extra=None):
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://space.bilibili.com/",
        "Origin": "https://space.bilibili.com",
    }
    if cookie:
        headers["Cookie"] = cookie
    if headers_extra:
        headers.update(headers_extra)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.read().decode("utf-8", "replace")


def httpsify(u):
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http://"):
        return "https://" + u[7:]
    return u


def fetch_opus(uid, pages, cookie):
    out = []
    offset = ""
    for p in range(pages):
        url = "%s?host_mid=%s&page=%d&type=all&offset=%s" % (
            OPUS_API, uid, p + 1, urllib.parse.quote(offset, safe="")
        )
        st, body = http_get(
            url, cookie,
            {"Referer": "https://space.bilibili.com/%s/dynamic" % uid},
        )
        if st != 200:
            raise RuntimeError("HTTP %s" % st)
        j = json.loads(body)
        if j.get("code") != 0:
            raise RuntimeError("code=%s %s" % (j.get("code"), j.get("message")))
        d = j.get("data") or {}
        for it in (d.get("items") or []):
            oid = str(it.get("opus_id") or "")
            if not oid:
                continue
            text = str(it.get("content") or "").strip()
            badge = it.get("badge")
            badge_text = str(badge.get("text") or "") if isinstance(badge, dict) else str(badge or "")
            cover = httpsify((it.get("cover") or {}).get("url") or "")
            out.append({
                "id": oid,
                "text": text,
                "cover": cover,
                "url": httpsify(it.get("jump_url") or "") or "https://t.bilibili.com/" + oid,
                "likes": str((it.get("stat") or {}).get("like") or ""),
                "exclusive": ("充电专属" in badge_text) or ("充电专属" in text),
                "locked": ("加入即可解锁" in text) or ("解锁观看" in text),
            })
        offset = d.get("offset") or ""
        if not d.get("has_more") or not offset:
            break
        time.sleep(1.2)
    out.sort(key=lambda x: int(x["id"]), reverse=True)
    return out


FEED_ALL_API = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/all"


def _get_mixin(cookie):
    """取 wbi 密钥（img_key + sub_key 按 MIXIN_TAB 重排后取前 32 位），缓存 50 分钟。"""
    if _MIXIN["key"] and time.time() - _MIXIN["ts"] < 3000:
        return _MIXIN["key"]
    try:
        st, body = http_get(NAV_API, cookie)
        wi = ((json.loads(body).get("data") or {}).get("wbi_img") or {})
        img = (wi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
        sub = (wi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
        if len(img + sub) >= 64:
            _MIXIN["key"] = "".join((img + sub)[i] for i in MIXIN_TAB)[:32]
            _MIXIN["ts"] = time.time()
    except Exception as e:
        print("[wbi] 取 key 失败 %s" % e)
    return _MIXIN["key"]


def sign_params(params, cookie):
    """wbi 签名：wts + 参数按键名排序（去掉 !'()* ）+ mixin 密钥做 md5 -> w_rid。"""
    p = dict(params)
    p["wts"] = int(time.time())
    clean = []
    for k, v in sorted(p.items()):
        s = str(v)
        for ch in "!'()*":
            s = s.replace(ch, "")
        clean.append((k, s))
    p["w_rid"] = hashlib.md5(
        (urllib.parse.urlencode(clean) + (_get_mixin(cookie) or "")).encode("utf-8")
    ).hexdigest()
    return p


def _feed_items_to_models(j):
    """把 feed 系列（feed/space 与 feed/all 同构）的 items 转成统一模型。"""
    out = []
    for it in (j.get("data") or {}).get("items") or []:
        mods = it.get("modules") or {}
        author = mods.get("module_author") or {}
        oid = str(it.get("id_str") or "").strip()
        if not oid:
            continue
        md = mods.get("module_dynamic") or {}
        major = md.get("major") or {}
        op = major.get("opus") if isinstance(major.get("opus"), dict) else {}
        text = str((md.get("desc") or {}).get("text") or "").strip()
        if not text and op:
            text = str((op.get("summary") or {}).get("text") or "").strip()
        cover = ""
        pics = (op.get("pics") or []) if op else []
        if pics and isinstance(pics[0], dict):
            cover = httpsify(pics[0].get("url") or "")
        basic = it.get("basic") or {}
        jump = httpsify(basic.get("jump_url") or "") or ("https://www.bilibili.com/opus/" + oid)

        # 视频投稿 / 专栏：空间时间线 opus 通道完全看不到，只有 feed 通路能拿到
        arch = major.get("archive") if isinstance(major.get("archive"), dict) else {}
        if arch:
            cover = cover or httpsify(arch.get("cover") or "")
            jump = httpsify(arch.get("jump_url") or "") or jump
            title_v = str(arch.get("title") or "").strip()
            if not text:
                text = "【视频】" + title_v
        art = major.get("article") if isinstance(major.get("article"), dict) else {}
        if art:
            covs = art.get("covers") or []
            if covs and not cover:
                cover = httpsify(covs[0])
            jump = httpsify(art.get("jump_url") or "") or jump
            if not text:
                text = "【专栏】" + str(art.get("title") or "")

        badge = it.get("badge") or {}
        badge_text = str(badge.get("text") or "") if isinstance(badge, dict) else ""
        out.append({
            "id": oid,
            "mid": str(author.get("mid") or ""),
            "text": text,
            "cover": cover,
            "url": jump,
            "likes": "",
            "exclusive": bool(basic.get("is_only_fans")) or ("充电专属" in badge_text),
            "locked": ("加入即可解锁" in text) or ("解锁观看" in text),
            "pub_ts": int(author.get("pub_ts") or 0),
        })
    return out


def fetch_feedspace(uid, cookie):
    """空间时间线 feed/space（wbi 签名）—— 含视频投稿等全部类型，且带 pub_ts。

    opus/feed/space 只覆盖图文（DYNAMIC_TYPE_DRAW/OPUS），视频投稿
    （DYNAMIC_TYPE_AV）完全不在里面；这条通路是视频唯一的入口。
    feed/space 返回不稳定（偶发 items=0），故重试 3 次。
    """
    if not cookie:
        return []
    params = {"host_mid": uid, "offset": "", "timezone_offset": -480, "platform": "web",
              "features": FEATURES, "web_location": 33333}
    for i in range(3):
        try:
            url = "%s?%s" % (FEED_SPACE_API, urllib.parse.urlencode(sign_params(params, cookie)))
            st, body = http_get(url, cookie)
            if st != 200:
                print("[feed/space] http %s" % st)
                time.sleep(2.0)
                continue
            j = json.loads(body)
            if j.get("code") != 0:
                print("[feed/space] code=%s msg=%s" % (j.get("code"), j.get("msg")))
                time.sleep(2.0)
                continue
            got = _feed_items_to_models(j)
            if got:
                return [x for x in got if x["mid"] in ("", str(uid))]
        except Exception as e:
            print("[feed/space] 重试 %d: %s" % (i + 1, e))
            time.sleep(2.0)
    return []


def fetch_myfeed(uid, pages, cookie):
    """从「关注动态流」筛出目标 UP 的条目 —— 索引比空间时间线快几分钟。

    必须带登录 Cookie（否则 code=-101 账号未登录）；免 wbi 签名，
    实测连打 6 次稳定返回 20 条，且每条都带 pub_ts（真实发布时间）。
    """
    if not cookie:
        return []
    out = []
    offset = ""
    for p in range(pages):
        url = ("%s?type=all&page=%d&offset=%s&timezone_offset=-480&platform=web"
               "&web_location=31827" % (FEED_ALL_API, p + 1, urllib.parse.quote(offset, safe="")))
        try:
            st, body = http_get(url, cookie, {"Referer": "https://t.bilibili.com/"})
            if st != 200:
                print("[快源] http %s" % st)
                break
            j = json.loads(body)
        except Exception as e:
            print("[快源] 异常 %s" % e)
            break
        if j.get("code") != 0:
            print("[快源] code=%s msg=%s" % (j.get("code"), j.get("msg")))
            break
        d = j.get("data") or {}
        items = d.get("items") or []
        if not items:
            break
        for it in _feed_items_to_models(j):
            if it["mid"] == str(uid):
                it.pop("mid", None)
                out.append(it)
        offset = d.get("offset") or ""
        if not d.get("has_more") or not offset:
            break
        time.sleep(1.0)
    return out


def _absorb(base, extra):
    """把 extra 并入 base：同 id 只补缺失字段，不同 id 追加。返回补充条数。"""
    have = {i["id"]: i for i in base}
    add = 0
    for e in extra:
        tgt = have.get(e["id"])
        if tgt is None:
            e.pop("mid", None)
            base.append(e)
            have[e["id"]] = e
            add += 1
        else:
            if e.get("pub_ts") and not tgt.get("pub_ts"):
                tgt["pub_ts"] = e["pub_ts"]
            if len(e.get("text") or "") > len(tgt.get("text") or ""):
                tgt["text"] = e["text"]
            if not tgt.get("cover") and e.get("cover"):
                tgt["cover"] = e["cover"]
            if e.get("url") and not tgt.get("url"):
                tgt["url"] = e["url"]
            if e.get("exclusive") and not tgt.get("exclusive"):
                tgt["exclusive"] = True
            if e.get("locked"):
                tgt["locked"] = True
    if add:
        base.sort(key=lambda x: int(x["id"]) if str(x["id"]).isdigit() else 0, reverse=True)
    return add


def merge_fast(uid, items, cookie, pages):
    """把「空间时间线 feed/space」与「关注流 feed/all」并入 opus 结果。

    三条通路互补，缺一条就漏：
      opus/feed/space  图文覆盖最深（免签名，但滞后几分钟、完全没有视频投稿）
      feed/space       含视频投稿/转发等全部类型，带 pub_ts（需 wbi 签名）
      feed/all         索引最快，接近实时（需登录 + 已关注）
    返回 (新列表, 补充条数)。
    """
    if not cookie:
        return items, 0
    add = 0
    try:
        add += _absorb(items, fetch_feedspace(uid, cookie))
    except Exception as e:
        print("[feed/space 失败] %s" % e)
    try:
        add += _absorb(items, fetch_myfeed(uid, pages, cookie))
    except Exception as e:
        print("[快源失败] %s" % e)
    return items, add


def esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def build_message(name, items):
    n_ex = sum(1 for i in items if i["exclusive"])
    who = name or "UP 主"
    title = "【B站动态】%s 更新了 %d 条" % (who, len(items))
    if n_ex:
        title += "（含 %d 条充电专属）" % n_ex

    html_parts = []
    plain_parts = []
    for it in items[:5]:
        tags = []
        if it["locked"]:
            tags.append("🔒 未解锁")
        elif it["exclusive"]:
            tags.append("⚡ 充电专属")
        if it["likes"]:
            tags.append("👍 " + it["likes"])
        body = esc(it["text"] or "(无文字内容)").replace("\n", "<br>")
        if it["locked"]:
            body = "⚠️ 这条是充电专属，当前账号未解锁正文<br>" + body
        h = "<hr>"
        if tags:
            h += "<p style='color:#ff6699;font-size:12px;margin:0 0 4px'>%s</p>" % " · ".join(tags)
        h += "<p style='margin:0'>%s</p>" % body
        if it["cover"]:
            h += "<p style='margin:6px 0 0'><img src='%s' style='max-width:100%%'></p>" % it["cover"]
        h += "<p style='margin:6px 0 0'><a href='%s'>查看原文 →</a></p>" % it["url"]
        html_parts.append(h)

        mark = "🔒" if it["locked"] else ("⚡" if it["exclusive"] else "·")
        plain_parts.append("%s %s\n  %s" % (mark, (it["text"] or "(无文字)")[:160], it["url"]))

    return title, "".join(html_parts), "\n".join(plain_parts)


def push_wxpusher(title, html_):
    token = env("WXPUSHER_TOKEN")
    if not token:
        return False, "WXPUSHER_TOKEN 未配置"
    uids = [s.strip() for s in env("WXPUSHER_UID").split(",") if s.strip()]
    body = {
        "appToken": token,
        "content": html_,
        "summary": title[:99],
        "contentType": 2,
    }
    if uids:
        body["uids"] = uids
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        WXPUSH_API, data=data,
        headers={"Content-Type": "application/json", "User-Agent": UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        j = json.loads(r.read().decode("utf-8", "replace"))
    return j.get("code") == 1000, str(j.get("msg") or j)[:200]


# ───────────── 去重基线：仓库 state.json 是唯一权威（防重复推送） ─────────────
# 关键设计：用 Contents API 的 sha 做「乐观锁」——
#   1) 只读远端 state.json，把它当作唯一真相（本地 checkout 里的副本可能过期）
#   2) 推送微信【之前】先把这批 ID 写进远端（抢坑）。写成功才算抢到。
#   3) 抢坑用 sha 条件写，并发时必有一个 409 失败；失败方重读后会发现 ID 已被占，直接跳过推送。
# 这样「推了但没记住」不可能再发生，重复推送被从根上堵住。
# （历史 bug 原因：原来靠 push.yml 里 `git commit && git push` 落地基线，
#   并发 run 时 git pull --rebase 冲突 → exit 1 → 微信推出去了但基线没落地 → 下一轮再推一遍。）
GH_API = "https://api.github.com"


def repo_state_url():
    repo = env("GITHUB_REPOSITORY")
    if not repo:
        return ""
    return "%s/repos/%s/contents/state.json" % (GH_API, repo)


def _state_headers(tok):
    return {
        "Authorization": "token " + tok,
        "Accept": "application/vnd.github+json",
        "User-Agent": "state-store",
        "Content-Type": "application/json",
    }


def pull_remote_state():
    """读远端 state.json，返回 (dict, sha)。失败返回 ({}, None)。"""
    tok = env("GH_PAT")
    url = repo_state_url()
    if not tok or not url:
        return {}, None
    req = urllib.request.Request(url + "?ref=main&_=%d" % int(time.time() * 1000),
                                 headers=_state_headers(tok))
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        raw = base64.b64decode(j.get("content") or "").decode("utf-8-sig")
        st = json.loads(raw) if raw.strip() else {}
        return (st if isinstance(st, dict) else {}), j.get("sha")
    except Exception as e:
        print("[基线] 读取远端失败: %s" % e)
        return {}, None


def push_remote_state(st, sha):
    """条件写远端 state.json。返回 (成功?, 新 sha 或 None, 是否 sha 冲突)。"""
    tok = env("GH_PAT")
    url = repo_state_url()
    if not tok or not url:
        return False, None, False
    body = {
        "message": "state %s" % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "content": base64.b64encode(
            json.dumps(st, ensure_ascii=False, indent=1).encode("utf-8")).decode("ascii"),
        "branch": "main",
    }
    if sha:
        body["sha"] = sha
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 method="PUT", headers=_state_headers(tok))
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        return True, (j.get("content") or {}).get("sha"), False
    except urllib.error.HTTPError as e:
        conflict = e.code in (409, 422)
        print("[基线] 写入失败 HTTP %d%s" % (e.code, "（sha 冲突，将重试）" if conflict else ""))
        return False, None, conflict
    except Exception as e:
        print("[基线] 写入失败: %s" % e)
        return False, None, False


def claim(key, ids):
    """把 ids 原子地"抢"进远端 seen。

    返回真正抢到的 id 列表（别处已记录的会被过滤掉 → 那些就是重复推送）。
    远端不可用时退化为全量返回（按本地判定继续，宁可漏也不错杀）。
    """
    ids = [str(x) for x in ids]
    if not ids:
        return []
    for attempt in range(3):
        st, sha = pull_remote_state()
        if sha is None:
            return ids
        bucket = st.get(key) if isinstance(st.get(key), dict) else {}
        seen = [str(x) for x in (bucket.get("seen") or [])]
        sset = set(seen)
        got = [x for x in ids if x not in sset]
        if not got:
            return []
        bucket["seen"] = (got + seen)[:SEEN_LIMIT]
        bucket["srcver"] = SRC_VER
        bucket["last_check"] = int(time.time())
        st[key] = bucket
        ok, _, conflict = push_remote_state(st, sha)
        if ok:
            return got
        if not conflict:
            break
        time.sleep(1.0 + attempt)
    print("[占坑] 远端写入失败，本轮按本地判定继续")
    return ids


def store_baseline(key, bucket):
    """把基线整份写回远端（带冲突重试）。"""
    for attempt in range(3):
        st, sha = pull_remote_state()
        if sha is None:
            return False
        st[key] = bucket
        ok, _, conflict = push_remote_state(st, sha)
        if ok:
            return True
        if not conflict:
            return False
        time.sleep(1.0 + attempt)
    return False


def parse_targets():
    """TARGETS 格式：uid 或 uid:显示名，逗号分隔。全部来自 Secrets。"""
    raw = env("TARGETS")
    targets = []
    for i, part in enumerate(raw.split(",")):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            uid, name = part.split(":", 1)
        else:
            uid, name = part, ""
        uid = uid.strip()
        if not uid.isdigit():
            continue
        targets.append({
            "uid": uid,
            "name": name.strip(),
            # 日志里只用序号，绝不打印名字
            "label": "#%d" % (i + 1),
            "key": key_of(uid),
        })
    return targets


def run_round(targets, pages, cookie):
    """跑一轮：抓取 -> 比对 -> 抢坑 -> 推送。返回 (推送次数, 退出码)。

    远端 state.json 是唯一权威基线；本地 checkout 里那份含 git 快照滞后，
    所以每轮都重新从 API 拉，不拿它做判断依据（只作远端不可用时的兜底）。
    """
    local = load_state()
    pushed_total = 0
    exit_code = 0

    for t in targets:
        key = t["key"]

        # ── 基线来源：远端优先 ──
        rstate, rsha = pull_remote_state()
        if rsha is not None:
            bucket = rstate.get(key) if isinstance(rstate.get(key), dict) else {}
        else:
            bucket = local.get(key) if isinstance(local.get(key), dict) else {}
            print("[基线] 远端不可用，暂用本地副本（%d 条）" % len(bucket.get("seen") or []))
        seen = [str(x) for x in (bucket.get("seen") or [])]

        try:
            items = fetch_opus(t["uid"], pages, cookie)
        except Exception as e:
            print("[抓取失败] %s: %s" % (t["label"], e))
            exit_code = 1
            continue

        # 空间时间线索引会滞后几分钟；关注流几乎实时，补并进来
        items, n_fast = merge_fast(t["uid"], items, cookie, FAST_PAGES)
        if n_fast:
            print("[快源] 关注流多出 %d 条" % n_fast)

        if not items:
            print("[空结果] %s" % t["label"])
            continue

        # 数据源升级（接入视频投稿等）时，历史条目会一次性涌进来；
        # 静默吸收一轮，只补基线不推送，避免「一次性刷十几条老动态」。
        # 用 srcver 而不是布尔值 —— 本机与云端各自吸收时可见条数不同，
        # 布尔标记会让两边基线不一致，下一轮把差值当新动态推出去。
        if seen and bucket.get("srcver") != SRC_VER:
            all_ids = [did_of(i["id"]) for i in items]
            nb = dict(bucket)
            nb["seen"] = list(dict.fromkeys(all_ids + seen))[:SEEN_LIMIT]
            nb["srcver"] = SRC_VER
            nb["absorbed_at"] = int(time.time())
            nb["last_check"] = int(time.time())
            store_baseline(key, nb)
            print("[吸收] %s 数据源升级到 v%d，静默补基线（可见 %d 条，基线 %d 条）" % (
                t["label"], SRC_VER, len(items), len(nb["seen"])))
            continue

        if not seen:
            ids = [did_of(i["id"]) for i in items]
            n_ex = sum(1 for i in items if i["exclusive"])
            n_lock = sum(1 for i in items if i["locked"])
            store_baseline(key, {
                "seen": ids[:SEEN_LIMIT],
                "baseline_at": int(time.time()),
                "srcver": SRC_VER,
            })
            print("[基线] %s 记录 %d 条 | %s | 专属 %d 条（未解锁 %d 条）" % (
                t["label"], len(items),
                "已登录" if cookie else "未登录", n_ex, n_lock))
            continue

        seen_set = set(seen)
        new_items = [i for i in items if did_of(i["id"]) not in seen_set]

        if not new_items:
            print("[无更新] %s 可见 %d 条 | %s" % (
                t["label"], len(items), "已登录" if cookie else "未登录"))
            continue

        # ── 抢坑：先把这批 ID 写进远端，抢到了才推送 ──
        # 并发的另一个 run（Cloudflare 派发 + cron 兜底可能同时命中）如果先写过，
        # claim() 会把它们过滤掉 → 这里拿到空列表 → 直接跳过，不会重复推。
        claimed = claim(key, [did_of(i["id"]) for i in new_items])
        if not claimed:
            print("[跳过] %s 这批更新已被其他实例推送，不重复推送" % t["label"])
            continue
        got = set(claimed)
        new_items = [i for i in new_items if did_of(i["id"]) in got]

        # 不打印正文、不打印名字，只打条数与字数
        print("[发现更新] %s 新增 %d 条（%s 字）" % (
            t["label"], len(new_items),
            "/".join(str(len(i["text"])) for i in new_items)))

        title, html_, plain = build_message(t["name"], new_items)
        try:
            ok, msg = push_wxpusher(title, html_)
        except Exception as e:
            ok, msg = False, "异常 %s" % e
        print("  渠道 wxpusher -> %s %s" % ("OK" if ok else "FAIL", msg))
        if ok:
            pushed_total += 1
        else:
            exit_code = 1
            # 推送失败：把刚抢的坑回滚，下一轮重试（否则会永久漏掉这条）
            st2, sha2 = pull_remote_state()
            if sha2 is not None:
                b2 = st2.get(key) if isinstance(st2.get(key), dict) else {}
                keep = [x for x in (b2.get("seen") or []) if str(x) not in got]
                b2["seen"] = keep
                st2[key] = b2
                push_remote_state(st2, sha2)

    save_state(local)
    return pushed_total, exit_code


def main():
    init_salt()
    targets = parse_targets()
    if not targets:
        print("TARGETS 未配置（应放在仓库 Secrets 里）")
        return 0

    pages = max(1, min(5, int(env("PAGES", "2") or 2)))
    cookie = build_cookie()

    rounds = max(1, min(6, int(env("ROUNDS", "1") or 1)))
    gap = max(0, min(300, int(env("ROUND_GAP", "30") or 30)))

    total_push = 0
    rc = 0
    for i in range(rounds):
        if i:
            print("—— 等待 %d 秒后开始第 %d 轮 ——" % (gap, i + 1))
            time.sleep(gap)
        print("== 第 %d/%d 轮 ==" % (i + 1, rounds))
        n, code = run_round(targets, pages, cookie)
        total_push += n
        rc = rc or code

    print("完成：推送 %d 次（%d 轮）" % (total_push, rounds))
    return rc


if __name__ == "__main__":
    sys.exit(main())
