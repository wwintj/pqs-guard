#!/usr/bin/env python3
"""
PQS 服务器 IP 守护 + Telegram 控制机器人（单进程，systemd 常驻）

功能
  * Telegram 手动换 IP（带确认按钮）、查看状态、开关自动模式、查看换 IP 记录
  * 自动检测：被墙（国内 TCP 不可达）→ 换 IP
  * 自动检测：Netflix 不解锁非自制剧 → 换 IP
  * 换 IP 后等待新 IP 生效 → 自动更新 DDNS（Cloudflare / 自定义 URL）→ 复检并推送结果
  * 冷却时间、每日上限、并发锁，防止无限换 IP

用法
  python3 pqs_guard.py                 # 正常运行（读取环境变量，systemd 用 EnvironmentFile 注入）
  python3 pqs_guard.py --env FILE      # 从指定配置文件读取后运行
  python3 pqs_guard.py --env FILE --check   # 只做一次检测并打印结果，不启动机器人、不换 IP
"""

import argparse
import asyncio
import datetime as dt
import functools
import html
import ipaddress
import json
import logging
import os
import random
import socket
import struct
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

__version__ = "1.3.9"

log = logging.getLogger("pqs-guard")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
IP_SOURCES = ["https://api.ipify.org", "https://ipv4.icanhazip.com", "https://ifconfig.me/ip"]
NF_ORIGINAL = "81280792"  # Netflix 自制剧（所有可用地区都有）
NF_LICENSED = "70143836"  # 绝命毒师，非自制剧（只有"全解锁"IP 才能看）


# ───────────────────────────── 配置 ─────────────────────────────

def load_env_file(path):
    """简单的 KEY=VALUE 解析（与 systemd EnvironmentFile 兼容），不覆盖已有环境变量。"""
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k.strip(), v)


def _env(key, default=""):
    return os.environ.get(key, default).strip()


def _env_bool(key, default):
    return _env(key, str(default)).lower() in ("1", "true", "yes", "on")


def _env_list(key, default):
    return [x.strip() for x in _env(key, default).split(",") if x.strip()]


class Config:
    def __init__(self):
        self.server_name = _env("SERVER_NAME", socket.gethostname())
        self.tg_token = _env("TG_BOT_TOKEN")
        self.allowed_ids = [int(x) for x in _env_list("TG_ALLOWED_IDS", "")]
        self.notify_chat = int(_env("TG_NOTIFY_CHAT_ID") or (self.allowed_ids[0] if self.allowed_ids else 0))
        self.pqs_url = _env("PQS_CHANGE_IP_URL")

        self.auto_default = _env_bool("AUTO_CHANGE", True)
        self.check_gfw = _env_bool("CHECK_GFW", True)
        self.check_netflix = _env_bool("CHECK_NETFLIX", True)
        self.nf_require = _env("NF_REQUIRE", "full")  # full | originals
        self.interval = int(_env("CHECK_INTERVAL", "300"))
        self.fail_threshold = int(_env("FAIL_THRESHOLD", "2"))
        self.cooldown = int(_env("CHANGE_COOLDOWN", "600"))
        self.max_per_day = int(_env("MAX_CHANGES_PER_DAY", "8"))
        self.ip_wait = int(_env("IP_WAIT_TIMEOUT", "180"))

        self.cn_targets = _env_list(
            "CN_TARGETS", "114.114.114.114:53,119.29.29.29:53")
        self.intl_targets = _env_list("INTL_TARGETS", "1.1.1.1:443,8.8.8.8:443,9.9.9.9:443")

        self.ddns_mode = _env("DDNS_MODE", "none").lower()  # none | cloudflare | url
        self.ddns_url = _env("DDNS_URL")  # 可含 {ip} 占位符
        self.cf_token = _env("CF_API_TOKEN")
        self.cf_email = _env("CF_EMAIL")
        self.cf_key = _env("CF_GLOBAL_KEY")
        self.cf_zone = _env("CF_ZONE_NAME")
        self.cf_record = _env("CF_RECORD_NAME")

        # 家庭探针：国内设备定时连接节点端口并上报，用来发现"只封端口"和线路问题
        self.probe_port = int(_env("PROBE_PORT", "0") or 0)  # 0 = 不启用
        self.probe_key = _env("PROBE_KEY")
        self.probe_names = _env_list("PROBE_NAMES", "")
        self.node_ports = [int(x) for x in _env_list("NODE_PORTS", "") if x.isdigit()]
        self.probe_stale = int(_env("PROBE_STALE", "600"))
        self.probe_grace = int(_env("PROBE_GRACE", "1200"))
        # 探针全部失联时是否换 IP。默认否：家里断电/断网也会失联，整 IP 被墙已由服务器自身的被墙检测负责
        self.probe_silent_change = _env_bool("PROBE_SILENT_CHANGE", False)

        self.state_file = Path(_env("STATE_FILE", "/var/lib/pqs-guard/state.json"))

    @property
    def probes_enabled(self):
        return self.probe_port > 0 and bool(self.node_ports)

    def validate(self, need_bot=True):
        errs = []
        if need_bot:
            if not self.tg_token:
                errs.append("TG_BOT_TOKEN 未设置")
            if not self.allowed_ids:
                errs.append("TG_ALLOWED_IDS 未设置")
            if not self.pqs_url:
                errs.append("PQS_CHANGE_IP_URL 未设置")
        if self.nf_require not in ("full", "originals"):
            errs.append("NF_REQUIRE 只能是 full 或 originals")
        if self.ddns_mode not in ("none", "cloudflare", "url"):
            errs.append("DDNS_MODE 只能是 none / cloudflare / url")
        if self.ddns_mode == "cloudflare":
            if not (self.cf_token or (self.cf_email and self.cf_key)):
                errs.append("DDNS_MODE=cloudflare 需要 CF_API_TOKEN（推荐）或 CF_EMAIL+CF_GLOBAL_KEY")
            if not (self.cf_zone and self.cf_record):
                errs.append("DDNS_MODE=cloudflare 需要 CF_ZONE_NAME 和 CF_RECORD_NAME")
        if self.ddns_mode == "url" and not self.ddns_url:
            errs.append("DDNS_MODE=url 需要 DDNS_URL")
        if self.probe_port and not self.probe_key:
            errs.append("启用探针（PROBE_PORT）需要设置 PROBE_KEY")
        if self.probe_port and not self.node_ports:
            errs.append("启用探针（PROBE_PORT）需要设置 NODE_PORTS")
        if errs:
            sys.exit("配置错误:\n  - " + "\n  - ".join(errs))


CFG = None  # type: Config


# ───────────────────────────── 状态持久化 ─────────────────────────────

TUNABLE = ("check_gfw", "check_netflix", "nf_require", "interval", "fail_threshold", "max_per_day")
DEFAULTS = {}  # 配置文件里的原始值，用于「恢复默认」（启动时在应用 Telegram 设置之前记下）


class State:
    def __init__(self, path, auto_default):
        self.path = path
        data = {}
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("状态文件损坏，重新开始: %s", e)
        self.auto = data.get("auto", auto_default)
        self.last_change = data.get("last_change", 0.0)
        self.history = data.get("history", [])  # [{t, reason, old, new, ok}]
        self.settings = {k: v for k, v in data.get("settings", {}).items() if k in TUNABLE}
        self.ddns_ip = data.get("ddns_ip")  # 最近一次确认 DDNS 已指向的 IP
        self.ddns_checked = 0.0  # 最近一次向 DDNS 服务确认的时间（不持久化，重启后先校对一次）
        self.probes = data.get("probes", {})  # 探针最近一次上报，重启后恢复，避免面板短暂显示离线

    def apply_settings(self):
        """Telegram 里改过的设置覆盖配置文件里的值"""
        DEFAULTS.update({k: getattr(CFG, k) for k in TUNABLE})
        for k, v in self.settings.items():
            setattr(CFG, k, v)

    def set(self, key, value):
        # 改回和配置文件一样的值时不再算「覆盖」
        if key in DEFAULTS and DEFAULTS[key] == value:
            self.settings.pop(key, None)
        else:
            self.settings[key] = value
        setattr(CFG, key, value)
        self.save()

    def reset_settings(self):
        self.settings.clear()
        for k, v in DEFAULTS.items():
            setattr(CFG, k, v)
        self.save()

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"auto": self.auto, "last_change": self.last_change,
                                       "settings": self.settings, "ddns_ip": self.ddns_ip,
                                       "probes": PROBES, "history": self.history[-100:]},
                                      ensure_ascii=False, indent=1))
            tmp.replace(self.path)
        except Exception as e:
            log.error("保存状态失败: %s", e)

    @staticmethod
    def is_manual(h):
        # 旧记录没有 manual 字段，按原因判断
        return h.get("manual", h.get("reason") == "手动更换")

    def today_count(self, kind="all"):
        """kind: all / auto / manual"""
        today = dt.date.today().isoformat()
        hs = [h for h in self.history if h["t"].startswith(today)]
        if kind == "auto":
            hs = [h for h in hs if not self.is_manual(h)]
        elif kind == "manual":
            hs = [h for h in hs if self.is_manual(h)]
        return len(hs)


ST = None  # type: State
CHANGE_LOCK = None  # 在事件循环内创建（兼容 Python 3.9）
WAKE = None  # 设置变更时唤醒监控循环
LAST = None  # 最近一次检测结果 {"r": ..., "t": timestamp}


# ───────────────────────────── 网络检测 ─────────────────────────────

def http_client(timeout=15.0):
    # local_address=0.0.0.0 强制走 IPv4，避免 IPv6 出口导致误判
    transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=1)
    return httpx.AsyncClient(transport=transport, timeout=timeout, follow_redirects=True,
                             headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})


async def get_public_ip():
    async with http_client(8) as c:
        for url in IP_SOURCES:
            try:
                r = await c.get(url)
                return str(ipaddress.IPv4Address(r.text.strip()))
            except Exception:
                continue
    return None


async def tcp_ok(target, timeout=3.0):
    """TCP 连接耗时（毫秒），连不上返回 None"""
    host, port = target.rsplit(":", 1)
    t0 = time.monotonic()
    try:
        _, w = await asyncio.wait_for(
            asyncio.open_connection(host, int(port), family=socket.AF_INET), timeout)
        ms = round((time.monotonic() - t0) * 1000, 1)
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return ms
    except Exception:
        return None


async def probe(targets, rounds):
    """多轮探测，返回 {target: 毫秒或 None}"""
    res = {t: None for t in targets}
    for i in range(rounds):
        pending = [t for t in targets if res[t] is None]
        if not pending:
            break
        if i:
            await asyncio.sleep(2)
        for t, ms in zip(pending, await asyncio.gather(*(tcp_ok(t) for t in pending))):
            res[t] = ms
    return res


def _reach(d):
    return sum(1 for v in d.values() if v is not None)


async def check_gfw():
    """
    被墙判定：国外目标能通 && 所有国内目标都不通（多轮重试）。
    原理：IP 被墙后，服务器到国内的双向流量都会被丢弃，所以从服务器向国内主动连接也会失败。
    局限：只封端口 / 只做 SNI 阻断的情况探测不到，需要国内节点探测才能发现。
    """
    intl = await probe(CFG.intl_targets, 2)
    if not _reach(intl):
        return {"state": "unknown", "detail": "国外目标也不通，疑似服务器网络故障，不判定", "intl": intl}
    cn = await probe(CFG.cn_targets, 3)
    ok = _reach(cn)
    # cn / intl 里是每个目标的 TCP 连接耗时（毫秒）。国内目标耗时明显低于到大陆的正常延迟，
    # 说明连到的可能是任播 DNS 的境外节点，没经过墙，这个目标对被墙判定没有意义
    return {"state": "ok" if ok else "blocked", "detail": f"国内目标 {ok}/{len(cn)} 可达",
            "cn": cn, "intl": intl}


async def _nf_title(c, tid):
    try:
        r = await c.get(f"https://www.netflix.com/title/{tid}")
        return r.status_code, str(r.url)
    except Exception as e:
        log.debug("netflix %s error: %s", tid, e)
        return None, ""


def _nf_region(url):
    # https://www.netflix.com/hk-en/title/xxx → HK ；无前缀 → US
    parts = [p for p in urlparse(url).path.split("/") if p]
    if parts and parts[0] != "title":
        return parts[0].split("-")[0].upper()
    return "US" if url else "?"


async def check_netflix():
    async with http_client(15) as c:
        (oc, ou), (lc, lu) = await asyncio.gather(_nf_title(c, NF_ORIGINAL), _nf_title(c, NF_LICENSED))
    region = _nf_region(lu or ou)
    if lc == 200:
        state, detail = "full", f"完整解锁（含非自制剧），地区 {region}"
    elif oc == 200:
        state, detail = "originals", f"仅解锁自制剧，地区 {region}"
    elif 403 in (oc, lc):
        state, detail = "none", "Netflix 拒绝此 IP（403）"
    elif oc == 404 and lc == 404:
        state, detail = "none", "该地区无 Netflix 服务"
    else:
        state, detail = "unknown", f"检测失败（自制剧 {oc}，非自制剧 {lc}），不判定"
    ok = None if state == "unknown" else (
        state == "full" if CFG.nf_require == "full" else state in ("full", "originals"))
    return {"state": state, "ok": ok, "detail": detail, "region": region}


async def run_checks():
    global LAST
    ip, gfw, nf = await asyncio.gather(
        get_public_ip(),
        check_gfw() if CFG.check_gfw else _skip(),
        check_netflix() if CFG.check_netflix else _skip(),
    )
    r = {"ip": ip, "gfw": gfw, "nf": nf}
    LAST = {"r": r, "t": time.time()}
    return r


async def _skip():
    return {"state": "skip", "ok": None, "detail": "未启用"}


def _ddns_text():
    if CFG.ddns_mode == "cloudflare":
        return CFG.cf_record
    if CFG.ddns_mode == "url":
        return "自定义 DDNS"
    return ""


# ── 状态显示 ──
# Telegram 用比例字体，靠空格对不齐。所以每一行都是「emoji + 两个汉字 + 全角空格 + 值」，
# 前缀宽度一样，值自然上下对齐。状态图标也只用 ✅ ❌ ⚠️ 🚫 ❔ ⏳ 💤 这类标准彩色 emoji，宽度一致。

def row(icon, label, value):
    return f"{icon} {label}　{value}"


def card(lines):
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def _gfw_val(g):
    cn = g.get("cn") or {}
    return {"ok": "✅ 正常", "blocked": f"🚫 国内 {_reach(cn)}/{len(cn)} 可达",
            "unknown": "❔ 无法判断"}.get(g["state"], "➖ 未启用")


def _nf_val(n):
    st, region = n["state"], n.get("region", "")
    if st == "full":
        return f"✅ 全解锁 · {region}"
    if st == "originals":
        return ("✅" if n.get("ok") else "⚠️") + f" 仅自制剧 · {region}"
    if st == "none":
        return "❌ " + html.escape(n["detail"])
    return "❔ 检测失败"


def _probe_val(pv):
    st, per = pv["state"], pv["per"]
    if st == "grace":
        return "⏳ " + html.escape(pv["detail"])
    if st == "wait":
        return "⏳ 等待首次上报"
    if st == "silent":
        return "💤 全部失联"
    names = [html.escape(k) for k in per]
    if all(v == "ok" for v in per.values()):
        return "✅ " + " · ".join(names)
    icon = {"ok": "✅", "fail": "❌", "mixed": "⚠️", "offline": "💤"}
    head = "❌" if st == "blocked" else "⚠️"
    return head + " " + " · ".join(f"{html.escape(k)}{icon[v]}" for k, v in per.items())


def check_rows(r, pv=None):
    """被墙 / 奈飞 / 探针 三行，未启用的不显示"""
    pv = pv or probe_verdict()
    out = []
    if r["gfw"]["state"] != "skip":
        out.append(row("🧱", "被墙", _gfw_val(r["gfw"])))
    if r["nf"]["state"] != "skip":
        out.append(row("🎬", "奈飞", _nf_val(r["nf"])))
    if pv["state"] != "skip":
        out.append(row("🏠", "探针", _probe_val(pv)))
    return out


def _status(r, pv):
    g, n = r["gfw"], r["nf"]
    if g["state"] == "blocked":
        return "🔴", "IP 被墙"
    if pv["state"] == "blocked":
        return "🔴", "国内连不上节点"
    if n.get("ok") is False:
        return "🟡", "奈飞不达标"
    if pv["state"] == "silent":
        return "🟠", "探针失联"
    if g["state"] == "unknown" or n["state"] == "unknown":
        return "⚪", "部分检测失败"
    if pv["state"] == "partial":
        return "🟢", "基本正常"
    return "🟢", "一切正常"


def fmt_report(r, ts=None):
    """
    🟢 TW-TikTok　一切正常
    ┃ 🌐 地址　1.168.160.130
    ┃ 🔗 域名　tw.coldshrink.cc
    ┃ 🧱 被墙　✅ 正常
    ┃ 🎬 奈飞　✅ 全解锁 · TW
    ┃ 🏠 探针　✅ 浙江
    🤖 自动守护 开 · 今日 0/8 · 16:03
    """
    pv = probe_verdict()
    dot, head = _status(r, pv)
    ip = r["ip"]
    lines = [row("🌐", "地址", f"<code>{ip}</code>" if ip else "❔ 获取失败")]
    if _ddns_text():
        dd = html.escape(_ddns_text())
        if ip and ST.ddns_ip and ST.ddns_ip != ip:
            dd += "　⚠️ 未同步"
        lines.append(row("🔗", "域名", dd))
    lines += check_rows(r, pv)
    when = dt.datetime.fromtimestamp(ts or time.time()).strftime("%H:%M")
    auto, man = ST.today_count("auto"), ST.today_count("manual")
    foot = (f"🤖 自动守护 {'开' if ST.auto else '关'} · 今日 {auto}/{CFG.max_per_day}"
            + (f" · 手动 {man}" if man else "") + f" · {when} 更新")
    if ST.auto and no_checks_enabled():
        foot = f"🤖 自动守护 开 · ⚠️ 没有启用任何检测，不会自动换 IP · {when}"
    return f"{dot} <b>{html.escape(CFG.server_name)}</b>　{head}\n{card(lines)}\n<i>{foot}</i>"


# ───────────────────────────── DDNS ─────────────────────────────

async def update_ddns(ip):
    """返回 (ok, changed, msg)：ok=DDNS 已指向 ip，changed=本次确实改了记录"""
    ok, changed, msg = await _update_ddns(ip)
    if ok:
        ST.ddns_ip, ST.ddns_checked = ip, time.time()
        ST.save()
    return ok, changed, msg


async def _update_ddns(ip):
    if CFG.ddns_mode == "none":
        return False, False, "未配置 DDNS"
    try:
        async with http_client(20) as c:
            if CFG.ddns_mode == "url":
                r = await c.get(CFG.ddns_url.replace("{ip}", ip))
                return (r.status_code < 400, True,
                        f"DDNS URL 返回 {r.status_code}: {r.text.strip()[:100]}")

            api = "https://api.cloudflare.com/client/v4"
            h = ({"Authorization": f"Bearer {CFG.cf_token}"} if CFG.cf_token
                 else {"X-Auth-Email": CFG.cf_email, "X-Auth-Key": CFG.cf_key})
            z = (await c.get(f"{api}/zones", params={"name": CFG.cf_zone}, headers=h)).json()
            if not z.get("success") or not z["result"]:
                return False, False, f"Cloudflare 找不到 zone {CFG.cf_zone}: {z.get('errors')}"
            zid = z["result"][0]["id"]
            ZONE_NS[:] = z["result"][0].get("name_servers") or []
            rec = (await c.get(f"{api}/zones/{zid}/dns_records",
                               params={"type": "A", "name": CFG.cf_record}, headers=h)).json()
            if not rec.get("success") or not rec["result"]:
                return False, False, f"Cloudflare 找不到 A 记录 {CFG.cf_record}: {rec.get('errors')}"
            rid, cur = rec["result"][0]["id"], rec["result"][0]["content"]
            if cur == ip:
                return True, False, f"{CFG.cf_record} 已是 {ip}"
            res = (await c.patch(f"{api}/zones/{zid}/dns_records/{rid}",
                                 json={"content": ip, "ttl": 60}, headers=h)).json()
            if res.get("success"):
                return True, True, f"{CFG.cf_record}: {cur} → {ip}"
            return False, False, f"Cloudflare 更新失败: {res.get('errors')}"
    except Exception as e:
        return False, False, f"DDNS 更新异常: {e}"


DDNS_RECHECK = 3600  # Cloudflare 模式下即使 IP 没变，也每小时核对一次记录（防止被手动改动）
_DDNS_FAIL_NOTIFIED = {"msg": "", "t": 0.0}


async def ddns_watch(app, ip):
    """监控循环每轮调用：公网 IP 与 DDNS 不一致时自动同步（覆盖面板外换 IP、上次同步失败等情况）"""
    if CFG.ddns_mode == "none" or not ip:
        return
    if CHANGE_LOCK is not None and CHANGE_LOCK.locked():
        return  # 换 IP 流程会自己同步
    if ip == ST.ddns_ip and (CFG.ddns_mode != "cloudflare"
                             or time.time() - ST.ddns_checked < DDNS_RECHECK):
        return
    if ip != ST.ddns_ip:
        # IP 刚变时再确认一次，避免某个 IP 查询源偶发返回异常值
        await asyncio.sleep(3)
        if await get_public_ip() != ip:
            return
    prev = ST.ddns_ip
    ok, changed, msg = await update_ddns(ip)
    log.info("DDNS 校对 ip=%s ok=%s changed=%s %s", ip, ok, changed, msg)
    if ok:
        _DDNS_FAIL_NOTIFIED["msg"] = ""
        # url 模式首次启动无从得知旧值，不打扰；cloudflare 模式 changed 说明记录确实是旧的
        if changed and (prev or CFG.ddns_mode == "cloudflare"):
            dns_ok = await verify_dns(ip)
            dns_line = {True: "　✅ 已生效", False: "　⏳ 生效中", None: ""}[dns_ok]
            await notify(app, f"🔗 <b>DDNS 已自动同步</b>\n"
                              f"{card([row('🔗', '域名', html.escape(_ddns_text())), row('🌐', '指向', f'<code>{ip}</code>' + dns_line)])}")
    elif (msg != _DDNS_FAIL_NOTIFIED["msg"] or time.time() - _DDNS_FAIL_NOTIFIED["t"] > 3600):
        _DDNS_FAIL_NOTIFIED.update(msg=msg, t=time.time())
        await notify(app, f"⚠️ <b>DDNS 同步失败</b>　下轮自动重试\n"
                          f"{card([f'<code>{html.escape(msg)}</code>'])}")


ZONE_NS = []  # Cloudflare 权威 DNS 服务器，更新 DDNS 时从 API 获取


def _dns_query_a(server, name, timeout=3.0):
    """向指定 DNS 服务器发一个不递归的 A 记录查询（UDP），返回 IP 列表"""
    tid = random.randint(0, 0xFFFF)
    pkt = struct.pack(">HHHHHH", tid, 0, 1, 0, 0, 0)
    pkt += b"".join(bytes([len(x)]) + x.encode() for x in name.rstrip(".").split(".")) + b"\0"
    pkt += struct.pack(">HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(pkt, (server, 53))
        data = sock.recv(4096)
    if struct.unpack(">H", data[:2])[0] != tid:
        raise ValueError("DNS 响应 ID 不匹配")
    qd, an = struct.unpack(">HH", data[4:8])

    def skip_name(pos):
        while True:
            n = data[pos]
            if n & 0xC0 == 0xC0:
                return pos + 2
            if n == 0:
                return pos + 1
            pos += n + 1

    pos = 12
    for _ in range(qd):
        pos = skip_name(pos) + 4
    ips = []
    for _ in range(an):
        pos = skip_name(pos)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        if rtype == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(data[pos:pos + 4]))
        pos += rdlen
    return ips


async def _authoritative_ok(ip):
    """所有 Cloudflare 权威服务器都返回新 IP 才算生效；查不了返回 None"""
    if not ZONE_NS:
        return None
    loop = asyncio.get_running_loop()
    results = []
    for ns in ZONE_NS:
        try:
            ns_ip = (await loop.getaddrinfo(ns, 53, family=socket.AF_INET))[0][4][0]
            results.append(ip in await loop.run_in_executor(None, _dns_query_a, ns_ip, CFG.cf_record))
        except Exception as e:
            log.debug("权威 DNS %s 查询失败: %s", ns, e)
    return all(results) if results else None


async def _doh_ok(ip):
    async with http_client(10) as c:
        r = await c.get("https://cloudflare-dns.com/dns-query",
                        params={"name": CFG.cf_record, "type": "A"},
                        headers={"accept": "application/dns-json"})
        return ip in [a.get("data") for a in r.json().get("Answer", [])]


async def verify_dns(ip, timeout=60):
    """
    确认 Cloudflare 已把域名解析到新 IP。
    优先直接问 Cloudflare 的权威服务器（不受任何缓存影响，通常几秒内就是新 IP）；
    权威服务器查不了时才退回用 1.1.1.1 的 DoH 查询（会受它自己缓存的影响）。
    """
    if CFG.ddns_mode != "cloudflare":
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            ok = await _authoritative_ok(ip)
            if ok is None:
                ok = await _doh_ok(ip)
            if ok:
                return True
        except Exception as e:
            log.debug("DNS 生效检查失败: %s", e)
        await asyncio.sleep(5)
    return False


# ───────────────────────────── 家庭探针 ─────────────────────────────
# 协议（HTTP，明文，靠 key 鉴权）：
#   GET  /targets?key=K&name=N            → "IP PORT PORT ..."   探针据此知道要测哪个 IP 的哪些端口
#   POST /report   key=K&name=N&ip=..&r=443:ok,8443:fail        探针上报结果
# 被墙时探针连不上本服务器 → 所有探针同时失联。但家里断电断网也会这样，默认只提醒（见 PROBE_SILENT_CHANGE）

PROBES = {}  # name → {"t": ts, "ip": tested_ip, "results": {port: bool}, "src": remote_ip}
PROBE_SERVER = None
_PARTIAL_NOTIFIED = {}  # name → 上次通知时间，避免反复提醒


def restore_probes(saved):
    """从 state.json 恢复探针上报（JSON 会把端口号变成字符串，这里转回来）"""
    for name, p in (saved or {}).items():
        try:
            PROBES[name] = {"t": float(p["t"]), "ip": p.get("ip", "?"), "src": p.get("src", "?"),
                            "results": {int(k): bool(v) for k, v in p["results"].items()}}
        except Exception:
            continue


def probe_status(name, now=None):
    now = now or time.time()
    p = PROBES.get(name)
    if not p or now - p["t"] > CFG.probe_stale:
        return "offline"
    res = p["results"]
    if not res:
        return "offline"
    ok = sum(1 for v in res.values() if v)
    return "ok" if ok == len(res) else ("fail" if ok == 0 else "mixed")


def probe_verdict():
    """
    综合所有探针：
      skip    未启用
      grace   刚换过 IP，探针还在用旧 IP/旧 DNS，不采信
      silent  所有探针都失联（被墙时探针连不上本机，或探针都掉线了）
      blocked 在线探针全部连不上节点端口
      partial 部分探针连不上（线路问题，不换 IP）
      ok      正常
    """
    if not CFG.probes_enabled:
        return {"state": "skip", "per": {}, "detail": "未启用"}
    now = time.time()
    names = list(dict.fromkeys(CFG.probe_names + list(PROBES.keys())))
    per = {n: probe_status(n, now) for n in names}
    if now - ST.last_change < CFG.probe_grace:
        left = int((CFG.probe_grace - (now - ST.last_change)) // 60) + 1
        return {"state": "grace", "per": per, "detail": f"刚换 IP，{left} 分钟后开始采信"}
    online = {n: st for n, st in per.items() if st != "offline"}
    if not names or not PROBES:
        return {"state": "wait", "per": per, "detail": "等待探针首次上报"}
    if not online:
        return {"state": "silent", "per": per, "detail": "全部失联"}
    bad = [n for n, st in online.items() if st == "fail"]
    if bad and len(bad) == len(online):
        return {"state": "blocked", "per": per,
                "detail": "、".join(bad) + (" 均" if len(bad) > 1 else " ") + "连不上节点端口"}
    if bad:
        return {"state": "partial", "per": per, "detail": "、".join(bad) + " 连不上，其余正常"}
    mixed = [n for n, st in online.items() if st == "mixed"]
    if mixed:
        return {"state": "partial", "per": per, "detail": "、".join(mixed) + " 部分端口不通"}
    return {"state": "ok", "per": per, "detail": "正常"}


def probe_detail_text():
    pv = probe_verdict()
    if not CFG.probes_enabled:
        return (f"🏠 <b>家庭探针</b>\n{card(['未启用'])}\n"
                f"<i>在服务器运行 pqs-guard probe 开启</i>")
    head = {"ok": "✅ 全部正常", "partial": "⚠️ 部分不通", "blocked": "❌ 都连不上",
            "silent": "💤 全部失联", "grace": "⏳ 刚换 IP", "wait": "⏳ 等待上报"}.get(pv["state"], "")
    now = time.time()
    blocks = []
    icon = {"ok": "✅", "fail": "❌", "mixed": "⚠️", "offline": "💤"}
    for name, st in pv["per"].items():
        p = PROBES.get(name)
        if not p:
            blocks.append(f"💤 <b>{html.escape(name)}</b>　从未上报")
            continue
        ago = int(now - p["t"])
        ago_s = "刚刚" if ago < 60 else f"{ago // 60} 分钟前" if ago < 3600 else f"{ago // 3600} 小时前"
        ports = " ".join(f"{k} {'✓' if v else '✗'}" for k, v in sorted(p["results"].items()))
        blocks.append(f"{icon[st]} <b>{html.escape(name)}</b>　{ago_s}\n"
                      f"{html.escape(ports)} · 来自 <code>{p['src']}</code>")
    body = "\n\n".join(blocks) or "等待上报"  # 注意：Python 3.9 的 f-string 里不能写反斜杠
    tip = f"{CFG.probe_stale // 60} 分钟没上报算离线 · 换 IP 后 {CFG.probe_grace // 60} 分钟内不采信"
    if pv["state"] == "grace":
        tip = html.escape(pv["detail"]) + f" · {CFG.probe_stale // 60} 分钟没上报算离线"
    return f"🏠 <b>家庭探针</b>　{head}\n{card([body])}\n<i>{tip}</i>"


def _parse_qs(qs):
    from urllib.parse import parse_qsl
    return dict(parse_qsl(qs, keep_blank_values=True))


def _http_resp(status, body):
    b = body.encode()
    return (f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(b)}\r\nConnection: close\r\n\r\n").encode() + b


async def _probe_http(reader, writer):
    src = writer.get_extra_info("peername")[0]
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        if len(head) > 8192:
            raise ValueError("header too large")
        lines = head.decode(errors="replace").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        length = 0
        for ln in lines[1:]:
            if ln.lower().startswith("content-length:"):
                length = min(int(ln.split(":", 1)[1].strip()), 4096)
        body = (await asyncio.wait_for(reader.readexactly(length), 10)).decode(errors="replace") if length else ""
        path, _, qs = target.partition("?")
        params = _parse_qs(qs)
        params.update(_parse_qs(body))

        if params.get("key") != CFG.probe_key:
            resp = _http_resp("403 Forbidden", "bad key")
        elif method == "GET" and path == "/targets":
            ip = (LAST or {}).get("r", {}).get("ip") or await get_public_ip() or ""
            resp = _http_resp("200 OK", f"{ip} {' '.join(map(str, CFG.node_ports))}\n")
        elif method == "POST" and path == "/report":
            name = params.get("name", "").strip()[:32]
            results = {}
            for item in params.get("r", "").split(","):
                port, _, val = item.partition(":")
                if port.strip().isdigit():
                    results[int(port)] = val.strip() == "ok"
            if not name or not results:
                resp = _http_resp("400 Bad Request", "need name and r")
            else:
                PROBES[name] = {"t": time.time(), "ip": params.get("ip", "?")[:45],
                                "results": results, "src": src}
                log.info("探针 %s(%s) 上报: %s", name, src, results)
                ST.save()
                resp = _http_resp("200 OK", "ok\n")
        else:
            resp = _http_resp("404 Not Found", "not found")
        writer.write(resp)
        await writer.drain()
    except Exception as e:
        log.debug("探针请求异常 %s: %s", src, e)
    finally:
        writer.close()


def _ensure_port_open(port):
    import subprocess
    cmd = ["iptables", "-C", "INPUT", "-p", "tcp", "--dport", str(port), "-j", "ACCEPT"]
    try:
        if subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            cmd[1] = "-I"
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


async def start_probe_server():
    global PROBE_SERVER
    if not CFG.probes_enabled:
        return
    _ensure_port_open(CFG.probe_port)
    PROBE_SERVER = await asyncio.start_server(_probe_http, "0.0.0.0", CFG.probe_port)
    log.info("探针接收端口已开启: %d", CFG.probe_port)


# ───────────────────────────── 换 IP ─────────────────────────────

async def notify(app, text, chat_id=None, markup=None):
    """发送消息，返回 Message（失败返回 None）。换 IP 过程中网络会短暂中断，多重试几次"""
    for i in range(6):
        try:
            return await app.bot.send_message(chat_id or CFG.notify_chat, text, parse_mode="HTML",
                                              reply_markup=markup, disable_web_page_preview=True)
        except Exception as e:
            log.warning("Telegram 发送失败(%d): %s", i + 1, e)
            await asyncio.sleep(5 * (i + 1))
    return None


async def update_msg(app, msg, text, markup=None):
    """原地更新同一条消息（换 IP 进度），改不了就发一条新的"""
    if msg is not None:
        for i in range(4):
            try:
                await msg.edit_text(text, parse_mode="HTML", reply_markup=markup,
                                    disable_web_page_preview=True)
                return msg
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    return msg
                break
            except Exception as e:
                log.warning("Telegram 编辑失败(%d): %s", i + 1, e)
                await asyncio.sleep(5 * (i + 1))
    return await notify(app, text, markup=markup)


async def change_ip(app, reason, manual=False):
    global CHANGE_LOCK
    if CHANGE_LOCK is None:
        CHANGE_LOCK = asyncio.Lock()
    if CHANGE_LOCK.locked():
        await notify(app, "⏳ 已有换 IP 任务在进行，请稍候")
        return
    async with CHANGE_LOCK:
        if not manual:
            wait = CFG.cooldown - (time.time() - ST.last_change)
            if wait > 0:
                log.info("冷却中，%ds 后才能自动换 IP", wait)
                return
            if ST.today_count("auto") >= CFG.max_per_day:
                log.warning("今日自动换 IP 已达上限")
                return

        why = "手动" if manual else html.escape(reason.split("（")[0])
        old_ip = await get_public_ip() or (LAST or {}).get("r", {}).get("ip") or ST.ddns_ip
        if not old_ip:
            # 不知道旧 IP 就无法判断“换没换成”，而且本机大概率正在断网，不要冒险换
            await notify(app, f"❌ <b>取消换 IP</b>\n{card(['获取不到当前公网 IP'])}\n<i>原因：{why}</i>",
                         markup=open_kb())
            return

        # 整个流程只用一条消息，像进度清单一样逐项打勾
        steps = ["调用接口", "等待新 IP"] + (["同步 DDNS"] if CFG.ddns_mode != "none" else []) + ["复检"]

        def progress(cur):
            i = steps.index(cur)
            ticks = [("✅" if k < i else "⏳" if k == i else "⬜") + " " + s for k, s in enumerate(steps)]
            return (f"🔄 <b>正在更换 IP</b>\n{card(ticks)}\n"
                    f"<i>原来 {old_ip} · 原因：{why}</i>")

        msg = await notify(app, progress("调用接口"))
        try:
            async with http_client(30) as c:
                r = await c.get(CFG.pqs_url)
            api_resp = f"HTTP {r.status_code}: {r.text.strip()[:200]}"
            api_ok = r.status_code < 400
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
            # 换 IP 会切断本机网络，接口响应回不来是正常现象 → 不判失败，看 IP 有没有变
            api_resp = f"无响应（{type(e).__name__}），换 IP 时连接中断属正常"
            api_ok = None
        except Exception as e:
            api_resp, api_ok = f"请求异常: {type(e).__name__} {e}".strip(), False
        log.info("PQS API: %s", api_resp)

        entry = {"t": dt.datetime.now().isoformat(timespec="seconds"), "reason": reason,
                 "manual": manual, "old": old_ip, "new": None, "ok": False}
        ST.last_change = time.time()
        ST.history.append(entry)
        ST.save()

        if api_ok is False:
            await update_msg(app, msg, f"❌ <b>换 IP 失败</b>　接口调用出错\n"
                                       f"{card([f'<code>{html.escape(api_resp)}</code>'])}", open_kb())
            return
        msg = await update_msg(app, msg, progress("等待新 IP"))

        new_ip, deadline = None, time.time() + CFG.ip_wait
        await asyncio.sleep(10)
        while time.time() < deadline:
            ip = await get_public_ip()
            if ip and ip != old_ip:
                new_ip = ip
                break
            await asyncio.sleep(10)

        if not new_ip:
            await update_msg(app, msg, f"⚠️ <b>IP 没变</b>　已调用接口，{CFG.ip_wait} 秒内未变化\n"
                                       f"{card([f'<code>{html.escape(api_resp)}</code>'])}", open_kb())
            return

        entry.update(new=new_ip, ok=True)
        ST.save()
        if CFG.ddns_mode != "none":
            msg = await update_msg(app, msg, progress("同步 DDNS"))
        ddns_ok, _, ddns = await update_ddns(new_ip)
        dns_ok = await verify_dns(new_ip) if ddns_ok else None
        msg = await update_msg(app, msg, progress("复检"))
        report = await run_checks()

        lines = [row("📜", "原来", f"<code>{old_ip}</code>"),
                 row("🌐", "现在", f"<code>{new_ip}</code>")]
        if CFG.ddns_mode != "none":
            state = ("✅ 已生效" if dns_ok else "✅ 已更新" if ddns_ok and dns_ok is None else
                     "⏳ 生效中" if ddns_ok else "❌ 同步失败，下轮重试")
            lines.append(row("🔗", "域名", state))
        lines += check_rows(report)
        tail = f"原因：{why}"
        if not ddns_ok and CFG.ddns_mode != "none":
            tail += f" · {html.escape(ddns)}"
        elif CFG.ddns_mode != "none":
            tail += " · 国内 DNS 可能还缓存旧 IP 几分钟，急用直接连新 IP"
        await update_msg(app, msg, f"✅ <b>IP 已更换</b>\n{card(lines)}\n<i>{tail}</i>", panel_kb())


# ───────────────────────────── 自动监控循环 ─────────────────────────────

def nf_threshold():
    """奈飞检测偶尔会抽风，比被墙多算一次才换"""
    return CFG.fail_threshold + 1


def no_checks_enabled():
    return not (CFG.check_gfw or CFG.check_netflix or CFG.probes_enabled)


async def local_node_down():
    """本机连不上的节点端口（x-ui / xray 没运行时，探针当然也连不上，换 IP 没用）"""
    res = await asyncio.gather(*(tcp_ok(f"127.0.0.1:{p}", 2) for p in CFG.node_ports))
    return [p for p, ms in zip(CFG.node_ports, res) if ms is None]


async def notify_once(app, key, text, every=3600):
    """同一类提醒每小时最多一次"""
    if time.time() - _PARTIAL_NOTIFIED.get(key, 0) > every:
        _PARTIAL_NOTIFIED[key] = time.time()
        await notify(app, text, markup=open_kb())


def alert(icon, title, action, lines, tip=""):
    """统一的提醒格式：图标 + 粗体标题 + 处理结果，引用块里写原因，最后一行灰色建议"""
    return (f"{icon} <b>{title}</b>" + (f"　{action}" if action else "") + f"\n{card(lines)}"
            + (f"\n<i>{tip}</i>" if tip else ""))

async def monitor_loop(app):
    await asyncio.sleep(20)
    fails = {"gfw": 0, "nf": 0, "probe": 0}
    limit_warned = ""
    probe_seen = 0.0  # 已经计过数的最新一次探针上报时间，同一条上报只算一次
    while True:
        try:
            r = await run_checks()
            g, n = r["gfw"], r["nf"]
            pv = probe_verdict()
            if g["state"] == "blocked":
                fails["gfw"] += 1
            elif g["state"] == "ok":
                fails["gfw"] = 0
            if n.get("ok") is False:
                fails["nf"] += 1
            elif n.get("ok") is True:
                fails["nf"] = 0
            # 探针：
            #   blocked（探针能上报，但连不上节点端口）→ 先确认本机节点服务在运行，再算作只封端口
            #   silent （全部失联）→ 默认只提醒；家里断电断网也会这样，整 IP 被墙交给服务器自身的被墙检测
            node_down, probe_bad = [], False
            if pv["state"] == "blocked":
                node_down = await local_node_down()
                # 探针每 3 分钟才报一次，服务器可能在两次上报之间检测好几轮。
                # 只有收到新上报才计数，否则一次「连不上」会被当成「连续多次」
                newest = max((p["t"] for p in PROBES.values()), default=0.0)
                if not node_down and newest > probe_seen:
                    probe_bad, probe_seen = True, newest
                elif not node_down:
                    probe_bad = None  # 没有新上报：不加也不清零
            elif pv["state"] == "silent":
                probe_bad = CFG.probe_silent_change and g["state"] != "unknown"
            if probe_bad:
                fails["probe"] += 1
            elif probe_bad is None:
                pass
            elif pv["state"] not in ("grace", "wait"):
                fails["probe"] = 0
            log.info("检测 ip=%s gfw=%s nf=%s probe=%s fails=%s",
                     r["ip"], g["state"], n["state"], pv["state"], fails)
            if g.get("cn"):
                log.info("国内目标耗时(ms) %s", g["cn"])
            try:
                await ddns_watch(app, r["ip"])
            except Exception:
                log.exception("DDNS 校对异常")

            if pv["state"] == "partial":
                await notify_once(app, pv["detail"], alert(
                    "⚠️", "线路提醒", "不换 IP", [html.escape(pv["detail"])],
                    "只有部分地区不通，多半是运营商线路问题"))
            if node_down:
                await notify_once(app, "node_down", alert(
                    "🛠️", "节点服务没在运行", "不换 IP",
                    [f"本机连不上端口 <code>{', '.join(map(str, node_down))}</code>"],
                    "换 IP 解决不了，请检查 x-ui / xray"))
            if pv["state"] == "silent" and not CFG.probe_silent_change:
                await notify_once(app, "silent", alert(
                    "💤", "探针全部失联", "不换 IP",
                    [row("🏠", "探针", f"💤 超过 {CFG.probe_stale // 60} 分钟没上报"), row("🧱", "被墙", _gfw_val(g))],
                    "可能是家里断电断网，或探针容器停了"))

            reason = None
            if fails["gfw"] >= CFG.fail_threshold:
                reason = f"IP 被墙（连续 {fails['gfw']} 次国内不可达）"
            elif fails["probe"] >= CFG.fail_threshold:
                reason = (f"家庭探针{pv['detail']}（连续 {fails['probe']} 次）" if pv["state"] == "silent"
                          else f"国内连不上节点端口：{pv['detail']}（连续 {fails['probe']} 次）")
            elif fails["nf"] >= nf_threshold():
                reason = f"Netflix 不达标：{n['detail']}"

            if reason:
                if not ST.auto:
                    await notify(app, alert("⚠️", "检测到异常", "自动守护已关闭", [html.escape(reason)],
                                            "需要的话点「🔄 换 IP」手动更换"), markup=panel_kb())
                    fails = {"gfw": 0, "nf": 0, "probe": 0}  # 避免每轮都提醒
                elif ST.today_count("auto") >= CFG.max_per_day:
                    today = dt.date.today().isoformat()
                    if limit_warned != today:
                        limit_warned = today
                        await notify(app, alert("🛑", "今日自动换 IP 已达上限", f"{CFG.max_per_day} 次",
                                                [html.escape(reason)], "明天自动恢复，或点「🔄 换 IP」手动更换"),
                                     markup=panel_kb())
                else:
                    await change_ip(app, reason)
                    fails = {"gfw": 0, "nf": 0, "probe": 0}
        except Exception:
            log.exception("监控循环异常")
        try:
            await asyncio.wait_for(WAKE.wait(), CFG.interval)
        except asyncio.TimeoutError:
            pass
        WAKE.clear()


# ───────────────────────────── Telegram ─────────────────────────────

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,  # noqa: E402
                      KeyboardButton, ReplyKeyboardMarkup, Update)
from telegram.error import BadRequest  # noqa: E402
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,  # noqa: E402
                          ContextTypes, MessageHandler, filters)

B = InlineKeyboardButton
PANEL_BTN = "🏠 控制面板"
CHOICES = {  # 设置页里直接摆出来的选项（配置文件里的值不在列表里时会自动加进去）
    "interval": [180, 300, 600, 900, 1800],
    "fail_threshold": [2, 3, 5],  # 不提供 1 次：偶发抖动一次就换 IP 风险太大
    "max_per_day": [3, 5, 8, 12, 20],
}
UNIT = {"interval": lambda v: f"{v // 60}分", "fail_threshold": lambda v: f"{v}次",
        "max_per_day": lambda v: f"{v}次"}


def panel_kb():
    auto = "🟢 自动守护：开" if ST.auto else "⚪️ 自动守护：关"
    return InlineKeyboardMarkup([
        [B("🔍 立即检测", callback_data="refresh"), B("🔄 更换 IP", callback_data="change")],
        [B(auto, callback_data="auto"), B("📂 更多", callback_data="more")],
    ])


def open_kb():
    return InlineKeyboardMarkup([[B("🏠 打开面板", callback_data="home")]])


def back_kb(to="home"):
    return InlineKeyboardMarkup([[B("◀️ 返回", callback_data=to)]])


def confirm_kb():
    return InlineKeyboardMarkup([[B("✅ 确认更换", callback_data="change_yes"),
                                  B("✖️ 取消", callback_data="home")]])


def more_kb():
    first = [B("📜 换 IP 记录", callback_data="history")]
    if CFG.probes_enabled:
        first.append(B("🏠 探针状态", callback_data="probes"))
    return InlineKeyboardMarkup([
        first,
        [B("🌐 同步 DDNS", callback_data="ddns"), B("⚙️ 设置", callback_data="settings")],
        [B("❓ 说明", callback_data="help"), B("◀️ 返回", callback_data="home")],
    ])


def settings_kb():
    def hdr(t):
        return [B(f"— {t} —", callback_data="noop")]

    def pick(key):
        cur = getattr(CFG, key)
        opts = sorted(set(CHOICES[key]) | {cur})
        return [B(f"•{UNIT[key](v)}•" if v == cur else UNIT[key](v), callback_data=f"v:{key}:{v}")
                for v in opts]

    tick = lambda b: "✅" if b else "⬜"  # noqa: E731
    full = CFG.nf_require == "full"
    rows = [hdr("检测项目"),
            [B(f"{tick(CFG.check_gfw)} 被墙检测", callback_data="s:check_gfw"),
             B(f"{tick(CFG.check_netflix)} 奈飞检测", callback_data="s:check_netflix")]]
    if CFG.check_netflix:  # 奈飞检测关掉时，解锁要求没意义，不显示
        rows.append([B("•全解锁•" if full else "全解锁", callback_data="v:nf_require:full"),
                     B("•仅自制剧•" if not full else "仅自制剧", callback_data="v:nf_require:originals")])
    rows += [hdr("多久检测一次"), pick("interval"),
             hdr("连续失败几次才换"), pick("fail_threshold"),
             hdr("每天最多自动换"), pick("max_per_day")]
    last = [B("◀️ 返回", callback_data="more")]
    if ST.settings:  # 在 Telegram 里改过才显示
        last.insert(0, B("↩️ 恢复默认", callback_data="reset"))
    rows.append(last)
    return InlineKeyboardMarkup(rows)


def panel_text():
    if LAST:
        return fmt_report(LAST["r"], LAST["t"])
    return f"⚪ <b>{html.escape(CFG.server_name)}</b>\n{card(['还没有检测结果'])}\n<i>点「🔍 立即检测」</i>"


MORE_TEXT = "📂 <b>更多</b>\n<i>换 IP 记录、探针、DDNS 和各项设置</i>"


def _mins(sec):
    return f"{sec // 60} 分钟" if sec < 3600 else f"{sec / 3600:g} 小时"


def settings_text():
    """顶部卡片列出当前设置，并算出「被墙后多久换 IP」，跟着选择实时变"""
    fail = f"连续 {CFG.fail_threshold} 次才换" + (f"（奈飞 {nf_threshold()} 次）" if CFG.check_netflix else "")
    lines = [row("⏱️", "间隔", f"每 {_mins(CFG.interval)}检测"),
             row("🔁", "失败", fail),
             row("📅", "上限", f"每天最多自动换 {CFG.max_per_day} 次")]
    if no_checks_enabled():
        lines.append(row("⚠️", "提醒", "没有启用任何检测，不会自动换 IP"))
    elif CFG.check_gfw:
        lines.append(row("⏰", "预计", f"被墙后约 {_mins(CFG.interval * CFG.fail_threshold)}自动换 IP"))
    else:
        lines.append(row("⏰", "预计", "被墙检测已关闭"))
    tip = "点按钮立即生效 · 手动换 IP 不受上限限制"
    if ST.settings:
        tip += " · 这里的设置优先于配置文件"
    return f"⚙️ <b>设置</b>\n{card(lines)}\n<i>{tip}</i>"


HELP_TEXT = (
    "❓ <b>说明</b>\n"
    "<blockquote>🔍 <b>立即检测</b>　IP、被墙、奈飞、探针\n"
    "🔄 <b>更换 IP</b>　换完自动同步 DDNS 并复检\n"
    "🟢 <b>自动守护</b>　被墙、只封端口或奈飞不达标时自动换\n"
    "📂 <b>更多</b>　记录、探针、DDNS、设置</blockquote>\n"
    "<blockquote><b>被墙</b>：国外能通、国内目标全部连不上，且连续多次\n"
    "<b>探针</b>：家里设备连节点端口；都连不上才换，只一地不通只提醒，全部失联也只提醒</blockquote>\n"
    f"<i>底部「{PANEL_BTN}」随时打开面板</i>"
)


def history_text():
    if not ST.history:
        return f"📜 <b>换 IP 记录</b>\n{card(['暂无记录'])}"
    items = []
    for h in ST.history[-10:][::-1]:
        mark = "✅" if h["ok"] else "❌"
        kind = "🖐️ 手动" if ST.is_manual(h) else "🤖 " + html.escape(h["reason"].split("（")[0])
        items.append(f"{mark} <b>{h['t'][5:16].replace('T', ' ')}</b>　{kind}\n"
                     f"<code>{h['old']}</code> → <code>{h['new'] or '失败'}</code>")
    body = "\n\n".join(items)
    return (f"📜 <b>最近 {len(items)} 次换 IP</b>\n{card([body])}\n"
            f"<i>今日 自动 {ST.today_count('auto')}/{CFG.max_per_day} · 手动 {ST.today_count('manual')}</i>")


def authorized(fn):
    @functools.wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id if update.effective_user else None
        if uid not in CFG.allowed_ids:
            log.warning("未授权用户 %s", uid)
            if update.callback_query:
                await update.callback_query.answer("无权限", show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text("您没有权限使用此机器人。")
            return
        return await fn(update, ctx)
    return wrapper


async def safe_edit(q, text, kb=None):
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb,
                                  disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def send_panel(update: Update, refresh=False):
    msg = update.effective_message
    if refresh or not LAST:
        m = await msg.reply_text("⏳ 正在检测，约 10-20 秒…")
        await run_checks()
        await m.edit_text(panel_text(), parse_mode="HTML", reply_markup=panel_kb())
    else:
        await msg.reply_text(panel_text(), parse_mode="HTML", reply_markup=panel_kb())


async def do_ddns():
    if CFG.ddns_mode == "none":
        return (f"🌐 <b>同步 DDNS</b>\n{card(['未配置 DDNS'])}\n"
                f"<i>需要的话在服务器运行 pqs-guard config</i>")
    ip = await get_public_ip()
    if not ip:
        return f"🌐 <b>同步 DDNS</b>　❌ 失败\n{card(['获取不到当前公网 IP'])}"
    ok, changed, msg = await update_ddns(ip)
    if not ok:
        return f"🌐 <b>同步 DDNS</b>　❌ 失败\n{card([f'<code>{html.escape(msg)}</code>'])}"
    return (f"🌐 <b>同步 DDNS</b>　{'✅ 已更新' if changed else '✅ 已是最新'}\n"
            f"{card([row('🔗', '域名', html.escape(_ddns_text())), row('🌐', '指向', f'<code>{ip}</code>')])}")


# ── 命令 ──

@authorized
async def cmd_start(update: Update, ctx):
    await update.effective_message.reply_text(
        f"👋 欢迎使用 <b>{html.escape(CFG.server_name)}</b> IP 管理机器人\n"
        f"所有功能都在下面的面板里，底部「{PANEL_BTN}」随时打开。",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton(PANEL_BTN)]], resize_keyboard=True,
                                         is_persistent=True))
    await send_panel(update)


@authorized
async def cmd_panel(update: Update, ctx):
    await send_panel(update)


@authorized
async def cmd_status(update: Update, ctx):
    await send_panel(update, refresh=True)


@authorized
async def cmd_change(update: Update, ctx):
    await update.effective_message.reply_text(confirm_text(), parse_mode="HTML",
                                              reply_markup=confirm_kb())


@authorized
async def cmd_auto(update: Update, ctx):
    if ctx.args and ctx.args[0].lower() in ("on", "off"):
        ST.auto = ctx.args[0].lower() == "on"
        ST.save()
    await update.effective_message.reply_text(
        f"🤖 自动换 IP：{'已开启' if ST.auto else '已关闭'}", reply_markup=panel_kb())


@authorized
async def cmd_history(update: Update, ctx):
    await update.effective_message.reply_text(history_text(), parse_mode="HTML", reply_markup=back_kb())


@authorized
async def cmd_ddns(update: Update, ctx):
    m = await update.effective_message.reply_text("⏳ 正在同步 DDNS…")
    await m.edit_text(await do_ddns(), parse_mode="HTML", reply_markup=back_kb())


@authorized
async def cmd_settings(update: Update, ctx):
    await update.effective_message.reply_text(settings_text(), parse_mode="HTML", reply_markup=settings_kb())


def confirm_text():
    ip = (LAST or {}).get("r", {}).get("ip") or "未知"
    return (f"🔄 <b>确定更换 IP？</b>\n"
            f"{card([row('🌐', '当前', f'<code>{ip}</code>'), row('⏱️', '影响', '网络中断约 1 分钟')])}\n"
            f"<i>进度会在下一条消息里实时更新</i>")


# ── 按钮 ──

@authorized
async def on_button(update: Update, ctx):
    q = update.callback_query
    d = q.data

    if d == "change_yes" and CHANGE_LOCK is not None and CHANGE_LOCK.locked():
        await q.answer("已有换 IP 任务在进行，请稍候", show_alert=True)
        return
    if d == "noop":  # 设置页的分组小标题
        await q.answer()
        return
    if d == "reset":  # 清掉 Telegram 里改过的设置，回到配置文件的值（每个按钮只能 answer 一次，所以单独处理）
        ST.reset_settings()
        WAKE.set()
        await q.answer("已恢复为配置文件里的设置")
        await safe_edit(q, settings_text(), settings_kb())
        return
    await q.answer()

    if d == "home":
        await safe_edit(q, panel_text(), panel_kb())
    elif d == "refresh":
        await safe_edit(q, panel_text() + "\n⏳ <b>正在检测，约 10-20 秒…</b>")
        await run_checks()
        await safe_edit(q, panel_text(), panel_kb())
    elif d == "change":
        await safe_edit(q, confirm_text(), confirm_kb())
    elif d == "change_yes":
        await safe_edit(q, f"🔄 <b>已开始更换 IP</b>\n<i>进度见下一条消息</i>", open_kb())
        ctx.application.create_task(change_ip(ctx.application, "手动更换", manual=True))
    elif d == "auto":
        ST.auto = not ST.auto
        ST.save()
        await safe_edit(q, panel_text(), panel_kb())
    elif d == "more":
        await safe_edit(q, MORE_TEXT, more_kb())
    elif d == "ddns":
        await safe_edit(q, "🌐 <b>同步 DDNS</b>\n<i>⏳ 正在同步…</i>")
        await safe_edit(q, await do_ddns(), back_kb("more"))
    elif d == "history":
        await safe_edit(q, history_text(), back_kb("more"))
    elif d == "probes":
        await safe_edit(q, probe_detail_text(), back_kb("more"))
    elif d == "help":
        await safe_edit(q, HELP_TEXT, back_kb("more"))
    elif d == "settings":
        await safe_edit(q, settings_text(), settings_kb())
    elif d.startswith("s:"):  # 开关
        key = d[2:]
        if key in ("check_gfw", "check_netflix"):
            ST.set(key, not getattr(CFG, key))
        await safe_edit(q, settings_text(), settings_kb())
    elif d.startswith("v:"):  # 选择具体值
        _, key, val = d.split(":", 2)
        if key == "nf_require" and val in ("full", "originals"):
            ST.set(key, val)
        elif key in CHOICES and val.isdigit() and int(val) in set(CHOICES[key]) | {getattr(CFG, key)}:
            ST.set(key, int(val))
            if key == "interval":
                WAKE.set()
        await safe_edit(q, settings_text(), settings_kb())


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("处理更新出错: %s", ctx.error, exc_info=ctx.error)


async def post_init(app: Application):
    global WAKE
    WAKE = asyncio.Event()
    await app.bot.set_my_commands([
        BotCommand("menu", "🏠 控制面板"),
        BotCommand("status", "🔍 立即检测"),
        BotCommand("change_ip", "🔄 更换 IP"),
        BotCommand("ddns", "🌐 同步 DDNS"),
        BotCommand("history", "📜 换 IP 记录"),
        BotCommand("auto", "🤖 自动换 IP（on/off）"),
        BotCommand("settings", "⚙️ 设置"),
    ])
    app.bot_data["monitor"] = asyncio.create_task(monitor_loop(app))
    await start_probe_server()
    await run_checks()
    await notify(app, f"🚀 <i>守护已启动 · v{__version__}</i>\n\n{panel_text()}", markup=panel_kb())


async def post_shutdown(app: Application):
    t = app.bot_data.get("monitor")
    if t:
        t.cancel()
        try:
            await t  # 等它真正退出，避免日志里出现 "Task was destroyed but it is pending"
        except (asyncio.CancelledError, Exception):
            pass
    if PROBE_SERVER:
        PROBE_SERVER.close()


def register_handlers(app: Application):
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("menu", cmd_panel))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("change_ip", cmd_change))
    app.add_handler(CommandHandler("auto", cmd_auto))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("ddns", cmd_ddns))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(MessageHandler(filters.Regex(f"^{PANEL_BTN}$"), cmd_panel))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)


def main():
    global CFG, ST
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", help="配置文件路径")
    ap.add_argument("--check", action="store_true", help="只检测一次并打印")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args()

    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.env:
        load_env_file(args.env)
    CFG = Config()
    CFG.validate(need_bot=not args.check)

    if args.check:
        ST = State(Path("/nonexistent/state.json"), CFG.auto_default)
        r = asyncio.run(run_checks())
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return

    ST = State(CFG.state_file, CFG.auto_default)
    ST.apply_settings()
    restore_probes(ST.probes)
    app = (Application.builder().token(CFG.tg_token).concurrent_updates(True)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    register_handlers(app)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
