"""tests for feishu_codex_bridge.direct_commands."""

import json

from feishu_codex_bridge import direct_commands as dc
from feishu_codex_bridge.backend import BACKENDS


def test_is_direct_command_strict_matching():
    # 正例：确定性命令词
    for cmd in (
        "配额",
        "/usage",
        "分析网络",
        "分析网络 2026-12-28",
        "网络日志分析",
        "网络巡检",
        "/inspect",
        "查温度",
        "查功耗",
        "PoE功耗",
        "查无线",
        "查无线 1F",
        "无线网络",
        "无线网络 1F",
        "信道扫描",
        "在线设备",
        "查设备 10.33.10.60",
        "查一下 10.33.10.60 设备",
        "查设备 ae:75:02:54:1f:bb",
        "生成202612发票",
        "/invoice 202612",
        "重启agt",
        "重启agy",
        "重启dsh",
        "快捷命令",
        "/help",
    ):
        assert dc.is_direct_command(cmd), f"should match: {cmd}"

    # 反例：普通对话、多行消息、模糊发票说法绝不误拦截
    for text in (
        "网络巡检脚本为什么慢",
        "分析网络的时候怎么看丢包",
        "配额这个skill有点慢，你查查",
        "开个票",
        "生成这个月的发票",
        "baba 帮我看看CT报告",
        "查设备 客厅打印机",
        "分析网络\n顺便看看温度",
    ):
        assert not dc.is_direct_command(text), f"should NOT match: {text}"


def test_netlog_formatter_empty_error_follows_default_rule(monkeypatch):
    sample = (
        "===== 出口流量占比 (2026-12-29) =====\n"
        "共 5087 条连接，出口分布：\n"
        "  [dmit   ]  4807 条   94.5%\n"
        "  [direct ]   280 条    5.5% (直连)\n"
        "\n===== 异常检查 =====\n"
        "error.log 为空，无异常。✅\n"
        "\n===== block 拦截详情 =====\n"
        "共 10 条被拦截连接 (block)：\n  10.33.10.35 10 次\n"
    )
    monkeypatch.setattr(dc, "_run_py", lambda *a, **kw: (True, sample))
    out = dc.run_direct_command("分析网络", BACKENDS["agy"])
    assert out is not None
    assert "94.5%" in out and "5.5%" in out
    assert "无异常" in out
    # error.log 为空时按口径不展开 block 详情
    assert "block 详情" not in out


def test_netlog_formatter_with_error_shows_details(monkeypatch):
    sample = (
        "===== 出口流量占比 (2026-12-29) =====\n"
        "共 100 条连接，出口分布：\n"
        "  [main   ]   90 条   90.0%\n"
        "  [block  ]   10 条   10.0% ⚠️ 被拦截\n"
        "\n===== 异常检查 =====\n"
        "error.log 有 2 行异常日志：\n"
        "  2026/12/29 10:00:01 [Warning] failed to dial\n"
        "\n===== block 拦截详情 =====\n"
        "共 10 条被拦截连接 (block)：\n  10.33.10.35 10 次\n"
    )
    monkeypatch.setattr(dc, "_run_py", lambda *a, **kw: (True, sample))
    out = dc.run_direct_command("分析网络 2026-12-29", BACKENDS["dsh"])
    assert out is not None
    assert "异常日志" in out and "failed to dial" in out and "block 详情" in out


def test_power_and_invoice_dispatch(monkeypatch):
    power_json = json.dumps({
        "ports": {
            "Gi0/1": {"oper": "on", "ap": "AP-1Floor", "measured_w": 3.8, "peak_w": 6.8, "allocated_w": 8.6},
            "Gi0/2": {"oper": "off", "allocated_w": 0.0},
        },
        "warnings": [],
    })
    monkeypatch.setattr(dc, "_run_py", lambda *a, **kw: (True, power_json))
    p_out = dc.run_direct_command("查功耗", BACKENDS["agy"])
    assert p_out is not None and "| 1F | 3.8W | 6.8W | 8.6W |" in p_out

    inv_calls = []

    def fake_run_py(skill, rel, args=None, **kw):
        inv_calls.append((skill, rel, args))
        return True, json.dumps({
            "invoice_number": "0011",
            "pdf": "/tmp/invoice_Jingtao202612.pdf",
            "docx": "/tmp/invoice_Jingtao202612.docx",
        })

    monkeypatch.setattr(dc, "_run_py", fake_run_py)
    i_out = dc.run_direct_command("生成202612发票", BACKENDS["dsh"])
    assert i_out is not None and "#0011" in i_out
    assert inv_calls == [("invoice-generator", "scripts/make_invoice.py", ["--ym", "202612"])]


def test_restart_bridge_cross_and_self(monkeypatch):
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    runs = []
    popens = []

    class FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kw):
        runs.append(cmd)
        return FakeProc()

    def fake_popen(cmd, **kw):
        popens.append((cmd, kw.get("start_new_session")))
        return FakeProc()

    monkeypatch.setattr(dc.subprocess, "run", fake_run)
    monkeypatch.setattr(dc.subprocess, "Popen", fake_popen)

    # 跨机器人重启（在 DSH 里重启 AGT）→ 同步立即执行
    r1 = dc.run_direct_command("重启agt", BACKENDS["dsh"])
    assert r1 and "已重启" in r1 and "com.antigravity.feishu-bridge" in r1
    assert len(runs) == 1 and "com.antigravity.feishu-bridge" in runs[0][-1]
    assert not popens

    # 自身重启（在 AGY 里重启 AGT）→ 脱离进程组延迟 1.2s 重启，确保先回发飞书卡片
    r2 = dc.run_direct_command("重启agt", BACKENDS["agy"])
    assert r2 and "正在重启" in r2
    assert len(popens) == 1 and popens[0][1] is True
    assert "com.antigravity.feishu-bridge" in popens[0][0][-1]

    # Hook 调用（在桌面 App 里重启 AGT）→ 同步立即执行
    r3 = dc.run_direct_command("重启dsh", BACKENDS["agy"], from_hook=True)
    assert r3 and "已重启" in r3 and "com.dsh.feishu-bridge" in r3
    assert len(runs) == 2 and "com.dsh.feishu-bridge" in runs[1][-1]
