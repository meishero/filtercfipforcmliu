#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
filtercfipforcmliu

从 zip.cm.edu.kg 下载 ip.zip，按 config.txt 里配置的 port / country
抽取对应 "{port}/{COUNTRY}.txt" 里的 IP，组成 "ip:端口#国家" 列表，
去重后写入 ip_filter_result.txt。

zip 内部结构（实测）：
    443/AE.txt, 443/HK.txt, 443/ALL.txt, ...
    2053/..., 2083/..., 2087/..., 2096/..., 8443/...
每个 txt 每行一个 IP，ALL.txt 为该端口下所有国家的合集。

仅使用 Python 标准库，无需 pip 安装任何依赖。

用法：
    python filter_ip.py                       # 下载线上 zip 并生成结果
    python filter_ip.py --local-zip ip.zip    # 用本地 zip 调试（不走网络）
"""

import argparse
import ipaddress
import io
import os
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.txt"
RESULT_FILE = ROOT / "ip_filter_result.txt"

# 优先直连静态文件，失败再退回会 302 的入口地址
DOWNLOAD_URLS = (
    "https://zip.cm.edu.kg/ip.zip",
    "https://zip.cm.edu.kg",
)
USER_AGENT = "filtercfipforcmliu/1.0 (+GitHub Actions)"
MAX_RETRY = 3
TIMEOUT = 60


# --------------------------------------------------------------------------- #
# 配置解析
# --------------------------------------------------------------------------- #
def parse_config(path: Path):
    """解析 key = "a,b,c" 形式的配置，返回 (ports, countries)。"""
    if not path.is_file():
        raise SystemExit(f"[ERROR] 找不到配置文件: {path}")

    cfg = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if "=" not in line:
            raise SystemExit(f"[ERROR] config.txt 第 {lineno} 行格式错误（缺少 =）: {raw!r}")

        key, value = line.split("=", 1)
        key = key.strip().lower()
        # 去掉引号（支持 "443,8443" / '443,8443'）以及行尾注释
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        value = value.split("#", 1)[0].strip()
        cfg[key] = [item.strip().strip("\"'").strip()
                    for item in value.split(",") if item.strip()]

    ports = cfg.get("port", [])
    countries = cfg.get("country", [])
    if not ports:
        raise SystemExit('[ERROR] config.txt 缺少 port，例如: port = "443,8443"')
    if not countries:
        raise SystemExit('[ERROR] config.txt 缺少 country，例如: country = "AE,HK"')

    for p in ports:
        if not p.isdigit() or not (1 <= int(p) <= 65535):
            raise SystemExit(f"[ERROR] 非法端口: {p!r}")

    # 国家代码统一大写；ALL / Unknown 也按普通文件名处理（zip 里就有 ALL.txt / Unknown.txt）
    countries = [c.upper() for c in countries]
    # 保持配置顺序但去掉重复项
    ports = list(dict.fromkeys(ports))
    countries = list(dict.fromkeys(countries))
    return ports, countries


# --------------------------------------------------------------------------- #
# 下载 / 读取 zip
# --------------------------------------------------------------------------- #
def download_zip() -> bytes:
    last_err = None
    for url in DOWNLOAD_URLS:
        for attempt in range(1, MAX_RETRY + 1):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                    data = resp.read()
                if not data.startswith(b"PK"):
                    raise ValueError(f"响应不是 zip 文件（前 4 字节: {data[:4]!r}）")
                # 提前验证 zip 完整性
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    if zf.testzip() is not None:
                        raise ValueError("zip CRC 校验失败")
                print(f"[OK] 下载成功: {url} ({len(data)} 字节)")
                return data
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                print(f"[WARN] {url} 第 {attempt}/{MAX_RETRY} 次失败: {exc}", file=sys.stderr)
                if attempt < MAX_RETRY:
                    time.sleep(3 * attempt)
    raise SystemExit(f"[ERROR] 所有下载地址均失败: {last_err}")


def build_index(zf: zipfile.ZipFile):
    """建立 (端口, 国家代码) -> zip 内文件路径 的索引，兼容多一层顶层目录。"""
    index = {}
    for name in zf.namelist():
        if name.endswith("/"):
            continue
        parts = name.replace("\\", "/").split("/")
        if len(parts) < 2:
            continue
        folder, filename = parts[-2], parts[-1]
        if not filename.lower().endswith(".txt"):
            continue
        code = filename[:-4].upper()
        index[(folder, code)] = name
    return index


def read_ips(zf: zipfile.ZipFile, name: str):
    text = zf.read(name).decode("utf-8-sig", errors="replace")
    for line in text.splitlines():
        ip = line.strip()
        if not ip or ip.startswith("#"):
            continue
        try:
            yield ipaddress.ip_address(ip)
        except ValueError:
            print(f"[WARN] 跳过非法 IP: {name} -> {ip!r}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="按端口与国家筛选 CF 优选 IP")
    ap.add_argument("--local-zip", type=Path, help="使用本地 zip 文件调试，不联网")
    ap.add_argument("--config", type=Path, default=CONFIG_FILE, help="配置文件路径")
    ap.add_argument("--output", type=Path, default=RESULT_FILE, help="输出文件路径")
    args = ap.parse_args()

    ports, countries = parse_config(args.config)
    print(f"[CFG] port    = {','.join(ports)}")
    print(f"[CFG] country = {','.join(countries)}")

    if args.local_zip:
        if not args.local_zip.is_file():
            raise SystemExit(f"[ERROR] 找不到 zip: {args.local_zip}")
        data = args.local_zip.read_bytes()
        print(f"[OK] 使用本地文件: {args.local_zip} ({len(data)} 字节)")
    else:
        data = download_zip()

    results = set()          # 去重集合，元素是 "ip:端口#国家"
    sort_keys = {}           # 行 -> 排序键，保证输出顺序稳定且按 IP 自然序
    missing = []
    stats = {}

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        index = build_index(zf)
        print(f"[ZIP] 共 {len(index)} 个 txt，端口: "
              f"{','.join(sorted({p for p, _ in index}))}")

        for port in ports:
            for country in countries:
                name = index.get((port, country))
                if name is None:
                    missing.append(f"{port}/{country}.txt")
                    continue
                count = 0
                for addr in read_ips(zf, name):
                    # IPv6 用方括号包起来，避免与端口分隔符的冒号混淆
                    host = f"[{addr.compressed}]" if addr.version == 6 else str(addr)
                    line = f"{host}:{port}#{country}"
                    if line not in results:
                        results.add(line)
                        sort_keys[line] = (addr.version, int(addr), int(port), country)
                    count += 1
                stats[f"{port}/{country}"] = count

    if missing:
        print("[WARN] zip 中不存在以下组合，已跳过: " + ", ".join(missing), file=sys.stderr)
    if not results:
        raise SystemExit("[ERROR] 结果为空，请检查 config.txt 中的 port / country 是否正确")

    lines = sorted(results, key=lambda x: sort_keys[x])
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    print("[STAT] 各组合原始 IP 数: " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    print(f"[DONE] 去重后 {len(lines)} 条，已写入 {args.output}")
    print("[PREVIEW] " + "\n[PREVIEW] ".join(lines[:5]))

    # 写入 GitHub Actions 的 Step Summary（本地运行时该变量不存在）
    summary_env = os.environ.get("GITHUB_STEP_SUMMARY", "")
    summary = Path(summary_env) if summary_env else None
    if summary and summary.parent.is_dir():
        summary.write_text(
            "## 筛选结果\n\n"
            f"- 端口: `{','.join(ports)}`\n"
            f"- 国家: `{','.join(countries)}`\n"
            f"- 去重后条数: **{len(lines)}**\n"
            + (f"- 跳过的组合: `{', '.join(missing)}`\n" if missing else "")
            + "\n| 组合 | 原始 IP 数 |\n| --- | ---: |\n"
            + "".join(f"| `{k}` | {v} |\n" for k, v in stats.items()),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
