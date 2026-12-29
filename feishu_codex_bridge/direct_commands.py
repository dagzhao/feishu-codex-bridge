"""飞书桥接层免模型直通命令：常用只读/确定性 Skill 命令直接调本地脚本，零 token、不带历史包袱。

所有命令均按手机飞书排版规范输出（表格 ≤ 5 列、单元格紧凑不换行、说明放表下），
且仅在严格匹配命令词/参数格式时拦截，普通自然语言对话原样交回大模型。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from .agy import query_usage_direct
from .backend import Backend
from .config import resolve_agy_bin

SKILLS_DIR = Path.home() / ".dsh" / "skills"

_AP_SHORT = {
    "AP-1Floor": "1F",
    "AP-1FloorTV": "1F-TV",
    "AP-2Floor": "2F",
    "AP-2Floor-Baby": "2F-BB",
    "AP-3Floor": "3F",
    "AP-3Floor-Yan": "3F-Yan",
}

_HELP_CMDS = ("/help", "快捷命令", "直通命令", "命令列表")
_USAGE_CMDS = ("/usage", "/quota", "配额", "查配额", "额度", "查额度")
_INSPECT_CMDS = ("/inspect", "网络巡检")
_TEMP_CMDS = ("/temp", "查温度", "网络温度", "设备温度", "机柜温度")
_POWER_CMDS = ("/power", "查功耗", "poe功耗", "网络功耗", "ap功耗")
_SCAN2G_CMDS = ("/scan2g", "信道扫描", "扫信道", "2.4g扫描")
_CLIENTS_CMDS = ("/clients", "在线设备", "在线客户端")
_RESTART_AGY_CMDS = ("重启agt", "重启agy", "重启antigravity", "/restart-agy", "/restart-agt")
_RESTART_DSH_CMDS = ("重启dsh", "/restart-dsh")

_BRIDGE_SERVICES = {
    "agy": ("AGY 飞书桥", "com.antigravity.feishu-bridge"),
    "dsh": ("DSH 飞书桥", "com.dsh.feishu-bridge"),
}

_NETLOG_RE = re.compile(
    r"^(?:/netlog|分析网络日志|网络日志分析|分析网络|网络分析|分析日志)(?:\s+(\d{4}-\d{2}-\d{2}))?$",
    re.IGNORECASE,
)
_WIFI_RE = re.compile(
    r"^(?:/wifi|查无线|无线巡检|无线网络|wifi巡检)(?:\s+([A-Za-z0-9_-]{1,24}))?$",
    re.IGNORECASE,
)
_TARGET_PAT = (
    r"(?:\d{1,3}(?:\.\d{1,3}){3}"
    r"|(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}"
    r"|[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4})"
)
_DEVICE_RE = re.compile(
    rf"^(?:/device|查设备|查一下)\s*({_TARGET_PAT})\s*(?:设备|是什么)?$",
    re.IGNORECASE,
)
_INVOICE_RE = re.compile(
    r"^(?:/invoice\s+|(?:生成|开)\s*)(\d{6})(?:的)?(?:发票|票)?$",
    re.IGNORECASE,
)


def _short_ap(name: object) -> str:
    s = str(name or "").strip()
    star = "*" if s.startswith("*") else ""
    canon = s.lstrip("*")
    return star + _AP_SHORT.get(canon, canon)


def _find_system_python() -> str:
    """优先使用带 paramiko/lxml 的系统 Python（非桥接自身 .venv）。"""
    for cand in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    found = shutil.which("python3")
    return found or sys.executable


def _skill_script(skill: str, rel_path: str) -> Path:
    return (SKILLS_DIR / skill / rel_path).resolve()


def _run_py(
    skill: str,
    rel_script: str,
    args: list[str] | None = None,
    *,
    timeout: float = 45.0,
) -> tuple[bool, str]:
    script = _skill_script(skill, rel_script)
    if not script.is_file():
        return False, f"❌ 找不到脚本：{script}"
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    cmd = [_find_system_python(), "-B", str(script), *(args or [])]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"⏱️ 脚本执行超时（>{timeout:g}s）：{script.name}"
    except OSError as exc:
        return False, f"❌ 启动脚本失败：{exc}"

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0 and not out:
        return False, f"❌ 执行失败（exit {proc.returncode}）：{(err or '无输出')[:400]}"
    return proc.returncode == 0, out or err


def is_direct_command(prompt: str) -> bool:
    """快速判断消息是否命中任一免模型直通命令（纯内存正则，微秒级）。"""
    text = (prompt or "").strip()
    if not text or "\n" in text:
        return False
    low = text.lower()
    if (
        low in _HELP_CMDS
        or low in _USAGE_CMDS
        or low in _INSPECT_CMDS
        or low in _TEMP_CMDS
        or low in _POWER_CMDS
        or low in _SCAN2G_CMDS
        or low in _CLIENTS_CMDS
        or low in _RESTART_AGY_CMDS
        or low in _RESTART_DSH_CMDS
    ):
        return True
    return bool(
        _NETLOG_RE.match(text)
        or _WIFI_RE.match(text)
        or _DEVICE_RE.match(text)
        or _INVOICE_RE.match(text)
    )


def _format_help() -> str:
    return (
        "**⚡ 免模型直通命令**（零 token、不带历史）\n\n"
        "| 命令 | 功能 |\n"
        "|---|---|\n"
        "| `配额` | 查 Antigravity 剩余配额 |\n"
        "| `分析网络` | 当天 v4ld 出口占比与异常 |\n"
        "| `网络巡检` | 全网 5 设备状态 + AP 频段 |\n"
        "| `查温度` | OpenWrt / 交换机温度 |\n"
        "| `查功耗` | 6 台 AP PoE 实测功耗 |\n"
        "| `查无线` / `无线网络` | AP 信号巡检（可加 `1F` 等） |\n"
        "| `信道扫描` | 2.4G 信道忙闲与干扰 |\n"
        "| `在线设备` | 列出当前在线无线客户端 |\n"
        "| `查设备 IP/MAC` | 查归属 AP / SSID / 信号 |\n"
        "| `生成YYYYMM发票` | 生成指定年月发票 DOCX+PDF |\n"
        "| `重启agt` / `重启dsh` | 重启 AGY / DSH 飞书桥 |\n\n"
        "- 会话管理：`新会话` / `/before` / `/status` / `/stop`"
    )


def _cmd_netlog(day: str | None) -> str:
    args = ["--date", day] if day else []
    ok, out = _run_py("network-log-analysis", "scripts/analyze_v4ld.py", args, timeout=45.0)
    if not ok:
        return out

    m_date = re.search(r"出口流量占比 \(([^)]+)\)", out)
    date_s = m_date.group(1) if m_date else (day or "今天")
    m_tot = re.search(r"共\s+(\d+)\s+条连接", out)
    total_s = m_tot.group(1) if m_tot else "0"

    rows: list[str] = []
    for m in re.finditer(r"^\s*\[(\S+)\s*\]\s+(\d+)\s+条\s+([\d.]+)%", out, re.M):
        rows.append(f"| {m.group(1)} | {m.group(2)} | {m.group(3)}% |")

    err_sec = ""
    if "===== 异常检查 =====" in out:
        err_sec = out.split("===== 异常检查 =====", 1)[1].split("===== block", 1)[0].strip()
    has_err = bool(err_sec) and "error.log 为空" not in err_sec

    lines = [f"**网络出口分析**（{date_s}，共 {total_s} 条）", ""]
    if rows:
        lines.extend(["| 出口 | 连接 | 占比 |", "|---|---|---|", *rows, ""])
    else:
        lines.append("当天没有匹配的连接记录。\n")

    if not has_err:
        lines.append("- 异常：`error.log` 为空，无异常 ✅")
        return "\n".join(lines)

    # 仅在 error.log 非空时按口径展开报错与 block 摘要
    err_preview = "\n".join(err_sec.splitlines()[:12])
    lines.append(f"- **⚠️ 异常日志**：\n```\n{err_preview}\n```")
    if "===== block 拦截详情 =====" in out:
        blk = out.split("===== block 拦截详情 =====", 1)[1].strip()
        if blk and "没有 block" not in blk:
            blk_preview = "\n".join(blk.splitlines()[:15])
            lines.append(f"- **block 详情**：\n```\n{blk_preview}\n```")
    return "\n".join(lines)


def _extract_section(raw: str, name: str) -> str:
    pat = re.compile(rf"={{20,}}\n\[{re.escape(name)}\][^\n]*\n={{20,}}\n(.*?)(?=\n={{20,}}\n\[|\Z)", re.S)
    m = pat.search(raw)
    return m.group(1) if m else ""


def _fmt_uptime_short(text: str) -> str:
    m = re.search(r"up\s+(\d+)\s+days?,\s*(\d+):(\d+)", text)
    if m:
        return f"{m.group(1)}d{m.group(2)}h"
    m = re.search(r"up\s+(\d+)\s+days?", text)
    if m:
        return f"{m.group(1)}d"
    m = re.search(r"up\s+(\d+):(\d+)", text)
    if m:
        return f"{m.group(1)}h{m.group(2)}m"
    m = re.search(r"up\s+(\d+)\s+min", text)
    if m:
        return f"{m.group(1)}m"
    return "-"


def _cmd_inspect() -> str:
    ok, out = _run_py("home-network", "scripts/network_inspect.py", timeout=60.0)
    if not ok and "[openwrt]" not in out:
        return out

    dev_rows = []
    notes = []

    # 1. OpenWrt
    ow = _extract_section(out, "openwrt")
    if ow and "TIMEOUT" not in ow and "退出码" not in ow:
        up = _fmt_uptime_short(ow)
        m_df = re.search(r"(\d+)%\s+/\s*$", ow, re.M)
        disk = f"盘{m_df.group(1)}%" if m_df else "正常"
        svc_ok = all(re.search(rf"{p}=[1-9]", ow) for p in ("v4ld", "smartdns", "keepalived"))
        dev_rows.append(f"| OpenWrt | {'✅' if svc_ok else '⚠️'} | {up} | {disk} |")
        if not svc_ok:
            notes.append("OpenWrt 核心进程数量异常，请排查 v4ld/smartdns/keepalived")
    else:
        dev_rows.append("| OpenWrt | ❌ | - | 失败 |")

    # 2. FortiGate
    fg = _extract_section(out, "fortigate")
    if fg and "FortiGate" in fg:
        m_ver = re.search(r"Version:\s*FortiGate-\S+\s+(v[\d.]+)", fg)
        ver = m_ver.group(1) if m_ver else "OK"
        dev_rows.append(f"| FG-60E | ✅ | - | {ver} |")
    else:
        dev_rows.append("| FG-60E | ❌ | - | 失败 |")

    # 3. Switch
    sw = _extract_section(out, "switch")
    if sw and "uptime is" in sw:
        m_sw = re.search(r"uptime is\s+([^\n]+)", sw)
        up_raw = m_sw.group(1) if m_sw else ""
        w = re.search(r"(\d+)\s+week", up_raw)
        d = re.search(r"(\d+)\s+day", up_raw)
        h = re.search(r"(\d+)\s+hour", up_raw)
        days = (int(w.group(1)) * 7 if w else 0) + (int(d.group(1)) if d else 0)
        up_s = f"{days}d" if days else (f"{h.group(1)}h" if h else "OK")
        conn_cnt = len(re.findall(r"\bconnected\b", sw))
        dev_rows.append(f"| 3560CG | ✅ | {up_s} | {conn_cnt}口 |")
    else:
        dev_rows.append("| 3560CG | ❌ | - | 失败 |")

    # 4. ME (WLC)
    wlc = _extract_section(out, "wlc")
    ap_table_rows = []
    if wlc and "Number of Clients" in wlc:
        m_up = re.search(r"System Up Time\.+\s*(\d+)\s+days?\s+(\d+)\s+hrs?", wlc)
        up_s = f"{m_up.group(1)}d{m_up.group(2)}h" if m_up else "OK"
        m_ap = re.search(r"Number of APs\.+\s*(\d+)", wlc)
        m_cli = re.search(r"Number of Clients\.+\s*(\d+)", wlc)
        ap_n = m_ap.group(1) if m_ap else "?"
        cli_n = m_cli.group(1) if m_cli else "?"
        dev_rows.append(f"| ME | ✅ | {up_s} | {ap_n}AP/{cli_n} |")

        if "--- AP 客户端频段汇总" in wlc:
            sec = wlc.split("--- AP 客户端频段汇总", 1)[1]
            for line in sec.splitlines():
                m = re.match(r"^\s*(\*?\S+)\s+(\d+)\s+(\d+)\s+(\d+)(?:\s+(\d+))?\s*$", line)
                if m:
                    if m.group(5) is not None:
                        ap_table_rows.append((m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)))
                    else:
                        ap_table_rows.append((m.group(1), m.group(2), m.group(3), None, m.group(4)))
    else:
        dev_rows.append("| ME | ❌ | - | 失败 |")

    # 5. DMIT
    dmit = _extract_section(out, "dmit")
    if dmit and "load average" in dmit:
        up_s = _fmt_uptime_short(dmit)
        xray_ok = ":443" in dmit and ("xray" in dmit or "sing-box" in dmit)
        m_upg = re.search(r"upgradable_count:\s*(\d+)", dmit)
        m_reb = re.search(r"reboot_required:\s*(\w+)", dmit)
        upg_n = int(m_upg.group(1)) if m_upg else 0
        dev_rows.append(f"| DMIT | {'✅' if xray_ok else '⚠️'} | {up_s} | 443{'✓' if xray_ok else '✗'} |")
        if upg_n > 0:
            reb = "需重启" if (m_reb and m_reb.group(1) == "YES") else "无需重启"
            notes.append(f"DMIT 可升级包 {upg_n} 个（{reb}，仅报告不自动升级）")
    else:
        dev_rows.append("| DMIT | ❌ | - | 失败 |")

    lines = [
        "**家庭网络巡检**",
        "",
        "| 设备 | 状态 | 运行 | 指标 |",
        "|---|---|---|---|",
        *dev_rows,
    ]

    if ap_table_rows:
        has_wired = any(r[3] is not None for r in ap_table_rows)
        lines.append("")
        if has_wired:
            lines.extend(["| AP | 2.4G | 5G | 有线 | 合计 |", "|---|---|---|---|---|"])
            for ap, c24, c5, cw, tot in ap_table_rows:
                lines.append(f"| {ap} | {c24} | {c5} | {cw} | {tot} |")
        else:
            lines.extend(["| AP | 2.4G | 5G | 合计 |", "|---|---|---|---|"])
            for ap, c24, c5, _, tot in ap_table_rows:
                lines.append(f"| {ap} | {c24} | {c5} | {tot} |")

    notes.append("OpenWrt 每周一 04:00 定时重启；FG 特征库走离线更新。")
    lines.append("")
    lines.extend(f"- {n}" for n in notes)
    return "\n".join(lines)


def _cmd_temp() -> str:
    ok, out = _run_py("home-network", "scripts/network_temp.py", timeout=35.0)
    if not ok and "结论:" not in out:
        return out

    rows = []
    m_pkg = re.search(r"(?:package|soc)-thermal\s+([\d.]+)°C", out)
    if m_pkg:
        v = float(m_pkg.group(1))
        rows.append(f"| OpenWrt | {v:.1f}°C | 70°C | {'✅' if v < 70 else '⚠️'} |")
    m_sw = re.search(r"^\s*switch\s+([\d.]+)°C", out, re.M)
    if m_sw:
        v = float(m_sw.group(1))
        rows.append(f"| 3560CG | {v:.1f}°C | 75°C | {'✅' if v < 75 else '⚠️'} |")

    if not rows:
        return f"**设备温度巡检**\n```\n{out[:1200]}\n```"
    m_conc = re.search(r"结论:\s*(.+)", out)
    conc = m_conc.group(1).strip() if m_conc else "✅ 正常"
    return "\n".join([
        "**机柜设备温度**",
        "",
        "| 设备 | 温度 | 阈值 | 状态 |",
        "|---|---|---|---|",
        *rows,
        "",
        f"- 结论：{conc}（ME / FG-60E / DMIT 无 CLI 温度传感器已跳过）",
    ])


def _cmd_power() -> str:
    ok, out = _run_py("home-network", "scripts/network_power.py", ["--json"], timeout=40.0)
    if not ok:
        return out
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return f"**PoE 功耗**\n```\n{out[:1200]}\n```"

    ports = data.get("ports") or {}
    rows = []
    tot_m = tot_p = tot_a = 0.0
    for port in sorted(ports):
        r = ports[port]
        if r.get("oper") != "on":
            continue
        ap = _short_ap(r.get("ap") or port)
        m = float(r.get("measured_w") or 0.0)
        p = float(r.get("peak_w") or 0.0)
        a = float(r.get("allocated_w") or 0.0)
        tot_m += m
        tot_p += p
        tot_a += a
        rows.append(f"| {ap} | {m:.1f}W | {p:.1f}W | {a:.1f}W |")
    rows.append(f"| 合计 | {tot_m:.1f}W | {tot_p:.1f}W | {tot_a:.1f}W |")

    lines = [
        "**AP PoE 实测功耗**",
        "",
        "| AP | 实测 | 峰值 | 额度 |",
        "|---|---|---|---|",
        *rows,
    ]
    warns = data.get("warnings") or []
    if warns:
        lines.append("")
        lines.extend(f"- ⚠️ {w}" for w in warns[:5])
    else:
        lines.append("\n- 状态：全部正常 ✅（已记入历史库）")
    return "\n".join(lines)


def _cmd_wifi(ap_filter: str | None) -> str:
    args = ["--json"]
    if ap_filter:
        args.extend(["--ap", ap_filter, "--no-save"])
    ok, out = _run_py("home-network", "scripts/network_wifi.py", args, timeout=60.0)
    if not ok:
        return out
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return f"**无线巡检**\n```\n{out[:1500]}\n```"

    aps = data.get("aps") or {}
    has_wired = int(data.get("clients_wired") or 0) > 0
    lines = [f"**无线巡检**（共 {data.get('client_count', 0)} 台）", ""]

    if has_wired:
        lines.extend(["| AP | 2.4G | 5G | 有线 | 合计 |", "|---|---|---|---|---|"])
    else:
        lines.extend(["| AP | 2.4G | 5G | 合计 |", "|---|---|---|---|"])

    all_clients = []
    for name in sorted(aps):
        a = aps[name]
        s_ap = _short_ap(name)
        if ap_filter and name != ap_filter and s_ap.lstrip("*") != ap_filter:
            continue
        if has_wired:
            lines.append(
                f"| {s_ap} | {a.get('clients_24g', 0)} | {a.get('clients_5g', 0)} "
                f"| {a.get('clients_wired', 0)} | {a.get('client_count', 0)} |"
            )
        else:
            lines.append(
                f"| {s_ap} | {a.get('clients_24g', 0)} | {a.get('clients_5g', 0)} | {a.get('client_count', 0)} |"
            )
        all_clients.extend(a.get("clients") or [])

    if not ap_filter:
        if has_wired:
            lines.append(
                f"| 合计 | {data.get('clients_24g', 0)} | {data.get('clients_5g', 0)} "
                f"| {data.get('clients_wired', 0)} | {data.get('client_count', 0)} |"
            )
        else:
            lines.append(
                f"| 合计 | {data.get('clients_24g', 0)} | {data.get('clients_5g', 0)} | {data.get('client_count', 0)} |"
            )

    wifi_sig = sorted(
        [c for c in all_clients if c.get("rssi") is not None],
        key=lambda c: c["rssi"],
    )
    if wifi_sig:
        show_n = 10 if ap_filter else 5
        title = "客户端信号（弱→强）" if ap_filter else f"信号最弱 Top {min(show_n, len(wifi_sig))}"
        lines.append(f"\n- **{title}**：")
        for c in wifi_sig[:show_n]:
            who = c.get("hostname") or c.get("mac", "")[-8:]
            lines.append(
                f"  - `{c['rssi']}dBm` SNR `{c.get('snr', '-')}` · {c.get('band', '-')} · {who} @ {_short_ap(c.get('ap'))}"
            )
    return "\n".join(lines)


def _cmd_scan2g() -> str:
    ok, out = _run_py("home-network", "scripts/scan_2g.py", ["--json"], timeout=55.0)
    if not ok:
        return out
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return f"**2.4G 信道扫描**\n```\n{out[:1200]}\n```"
    if "error" in data:
        return f"❌ 2.4G 扫描失败：{data['error']}"

    channels = data.get("channels") or {}
    lines = [
        "**2.4G 信道扫描**",
        "",
        "| 信道 | 忙% | 干扰 | 噪声 |",
        "|---|---|---|---|",
    ]
    for ch in sorted(channels, key=lambda x: int(x)):
        v = channels[ch]
        if int(ch) not in (1, 6, 11) and not v.get("used_by"):
            continue
        busy = f"{v['max_busy_pct']}%" if v.get("max_busy_pct") is not None else "-"
        interf = f"{v['strongest_interf_dbm']}" if v.get("strongest_interf_dbm") is not None else "-"
        noise = f"{v['noise_dbm']}" if v.get("noise_dbm") is not None else "-"
        lines.append(f"| ch{ch} | {busy} | {interf} | {noise} |")

    ap_ch = data.get("ap_channel") or {}
    ap_u = data.get("ap_util_pct") or {}
    if ap_ch:
        parts = [f"{_short_ap(a)}(ch{ch}:{ap_u.get(a, '-')}%)" for a, ch in sorted(ap_ch.items())]
        lines.append("\n- 各 AP 利用率：" + "、".join(parts))
        lines.append("- 单位：干扰/噪声为 dBm；2.4G 信道保持 1/6/11 基线。")
    return "\n".join(lines)


def _cmd_clients() -> str:
    ok, out = _run_py("home-network", "scripts/query_device.py", ["--list"], timeout=35.0)
    if not ok:
        return out
    lines = [l.strip() for l in out.splitlines() if re.match(r"^[0-9a-f]{2}:[0-9a-f]{2}:", l.strip())]
    if not lines:
        return "当前控制器无在线客户端。"
    by_ap: dict[str, list[str]] = {}
    for l in lines:
        parts = l.split()
        if len(parts) >= 3:
            mac, ap, rest = parts[0], parts[1], " ".join(parts[2:])
            band = "5G" if "5G" in rest else ("有线" if "RLAN" in rest else "2.4G")
            by_ap.setdefault(ap, []).append(f"`{mac}` ({band})")
    res = [f"**在线客户端**（共 {len(lines)} 台）", ""]
    for ap in sorted(by_ap):
        res.append(f"- **{ap}**（{len(by_ap[ap])}）：" + "、".join(by_ap[ap]))
    return "\n".join(res)


def _cmd_device(target: str) -> str:
    ok, out = _run_py("home-network", "scripts/query_device.py", [target], timeout=40.0)
    if not ok and "设备:" not in out:
        return f"**设备查询 `{target}`**\n\n{out[:1000]}"
    if "=" * 20 in out:
        body = out.split("=" * 20)[-1].strip().lstrip("=").strip()
    else:
        body = out
    return f"**设备查询 `{target}`**\n\n```\n{body[:1200]}\n```"


def _cmd_invoice(ym: str) -> str:
    ok, out = _run_py("invoice-generator", "scripts/make_invoice.py", ["--ym", ym], timeout=90.0)
    if not ok:
        return f"❌ 生成 {ym} 发票失败：\n{out[:600]}"
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return f"✅ 已生成 {ym} 发票：\n{out[:800]}"
    return (
        f"✅ **已生成 {ym} 商业发票**（`#{data.get('invoice_number', '?')}`）\n\n"
        f"- PDF：`{data.get('pdf', '-')}`\n"
        f"- DOCX：`{data.get('docx', '-')}`\n"
        f"- 校验：已通过（签名/日期/发票号/备注完整）"
    )


def _cmd_restart_bridge(target: str, backend: Backend, *, from_hook: bool = False) -> str:
    display_name, label = _BRIDGE_SERVICES[target]
    uid = os.getuid()
    svc = f"gui/{uid}/{label}"
    # 重启自身桥接进程时延迟 1.2s 后台拉起，确保当前回复卡片先发回飞书
    is_self = (
        os.environ.get("XPC_SERVICE_NAME") == label
        or (not from_hook and backend.name == target)
    )
    if is_self:
        try:
            subprocess.Popen(
                ["/bin/sh", "-c", f"sleep 1.2 && /bin/launchctl kickstart -k {svc}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return f"❌ 调度重启 {display_name} 失败：{exc}"
        return f"🔄 正在重启 **{display_name}**（`{label}`），约 2 秒后恢复连接。"

    try:
        proc = subprocess.run(
            ["/bin/launchctl", "kickstart", "-k", svc],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"❌ 重启 {display_name} 失败：{exc}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return f"❌ 重启 {display_name} 失败：{err[:300]}"
    return f"✅ 已重启 **{display_name}**（`{label}`）。"


def run_direct_command(
    prompt: str,
    backend: Backend,
    *,
    config: Optional[dict] = None,
    from_hook: bool = False,
) -> Optional[str]:
    """若 prompt 命中免模型直通命令则直接执行并返回结果，否则返回 None 交由大模型处理。"""
    text = (prompt or "").strip()
    if not text or "\n" in text:
        return None
    low = text.lower()
    cfg = config or {}

    if low in _HELP_CMDS:
        return _format_help()
    if low in _USAGE_CMDS:
        agy_bin = resolve_agy_bin(cfg.get("agy_bin")) or "agy"
        primary_model = cfg.get("agy_model") if backend.name == "agy" else None
        return query_usage_direct(agy_bin, primary_model=primary_model)
    if low in _RESTART_AGY_CMDS:
        return _cmd_restart_bridge("agy", backend, from_hook=from_hook)
    if low in _RESTART_DSH_CMDS:
        return _cmd_restart_bridge("dsh", backend, from_hook=from_hook)
    if low in _INSPECT_CMDS:
        return _cmd_inspect()
    if low in _TEMP_CMDS:
        return _cmd_temp()
    if low in _POWER_CMDS:
        return _cmd_power()
    if low in _SCAN2G_CMDS:
        return _cmd_scan2g()
    if low in _CLIENTS_CMDS:
        return _cmd_clients()

    m = _NETLOG_RE.match(text)
    if m:
        return _cmd_netlog(m.group(1))

    m = _WIFI_RE.match(text)
    if m:
        return _cmd_wifi(m.group(1))

    m = _DEVICE_RE.match(text)
    if m:
        return _cmd_device(m.group(1))

    m = _INVOICE_RE.match(text)
    if m:
        return _cmd_invoice(m.group(1))

    return None
