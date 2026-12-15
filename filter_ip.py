#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
filtercfipforcmliu

数据源改为直接读取 https://zip.cm.edu.kg/all.txt（每行 "ip:端口#国家"，
不再下载或解压 ip.zip）。整个流程分两步：

  1) 按 config.txt 里配置的 port / country 过滤 all.txt，为每个 (端口, 国家)
     组合生成一份结果文件：

         ip_filter_result_{port}_{COUNTRY}.txt

     文件数量 = 端口数 x 国家数，完全由 config.txt 决定；每行内容仍为
     "ip:端口#国家"，文件内去重、按 IP 数值排序。

  2) 逐行读取上一步生成的每个结果文件，用其中的 IP + 端口去探测 Cloudflare
     边缘节点代码（colo）。按 colo 分组生成新文件：

         ip_filter_result_{port}_{COUNTRY}_{COLO}.txt

     每行内容为 "ip:端口#原备注_colo"，例如源行 103.143.81.178:443#HK
     探测到 HKG，则写入 103.143.81.178:443#HK_HKG。

     探测只读取原始结果文件，不会改写它们；网络失败 / 空结果的行会被跳过。

colo 探测方法：与 IP:端口 建立 TLS 连接（SNI/Host 用 speed.cloudflare.com），
请求 /cdn-cgi/trace，解析响应里的 "colo=XXX" 字段。该方法对 443/2053/2083/
2087/2096/8443 等 Cloudflare 监听端口均有效。

仅使用 Python 标准库，无需 pip 安装任何依赖。

用法：
    python filter_ip.py                          # 联网读取 all.txt + 探测 colo
    python filter_ip.py --local-file all.txt     # 用本地 all.txt 调试
    python filter_ip.py --no-probe               # 只生成基础结果，不做 colo 探测
    python filter_ip.py --workers 64             # 调整探测并发数
"""

import argparse
import ipaddress
import os
import re
import socket
import ssl
import sys
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.txt"

# 结果文件命名规范
RESULT_PREFIX = "ip_filter_result_"
# 清理时匹配的模式，同时覆盖早期单文件版本 ip_filter_result.txt 和各 colo 文件
RESULT_GLOB = "ip_filter_result*.txt"
BASE_NAME_TEMPLATE = RESULT_PREFIX + "{port}_{country}.txt"

DATA_URL = "https://zip.cm.edu.kg/all.txt"
USER_AGENT = "filtercfipforcmliu/2.0 (+GitHub Actions)"
MAX_RETRY = 3
TIMEOUT = 60

# colo 探测参数
PROBE_SNI = "speed.cloudflare.com"
PROBE_PATH = "/cdn-cgi/trace"
COLO_RE = re.compile(rb"(?m)^colo=([A-Z]{3})\s*$")
# colo 文件：ip_filter_result_{port}_{country}_{COLO}.txt（末段为 3 位大写机场码）
COLO_FILE_RE = re.compile(
    r"^" + re.escape(RESULT_PREFIX) + r"\d+_[A-Za-z0-9]+_[A-Z]{3}\.txt$"
)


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
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        value = value.split("#", 1)[0].strip()
        cfg[key] = [item.strip().strip("\"'").strip()
                    for item in value.split(",") if item.strip()]

    ports = cfg.get("port", [])
    countries = cfg.get("country", [])
    if not ports:
        raise SystemExit('[ERROR] config.txt 缺少 port，例如: port = "443"')
    if not countries:
        raise SystemExit('[ERROR] config.txt 缺少 country，例如: country = "JP,SG,HK"')

    for p in ports:
        if not p.isdigit() or not (1 <= int(p) <= 65535):
            raise SystemExit(f"[ERROR] 非法端口: {p!r}")

    countries = [c.upper() for c in countries]
    ports = list(dict.fromkeys(ports))
    countries = list(dict.fromkeys(countries))
    return ports, countries


# --------------------------------------------------------------------------- #
# 下载 / 解析 all.txt
# --------------------------------------------------------------------------- #
def download_all_txt() -> str:
    """带重试地从 DATA_URL 下载 all.txt 文本。"""
    last_err = None
    for attempt in range(1, MAX_RETRY + 1):
        try:
            req = urllib.request.Request(DATA_URL, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
            text = raw.decode("utf-8-sig", errors="replace")
            if not text.strip():
                raise ValueError("all.txt 内容为空")
            print(f"[OK] 下载成功: {DATA_URL} ({len(raw)} 字节)")
            return text
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(f"[WARN] {DATA_URL} 第 {attempt}/{MAX_RETRY} 次失败: {exc}", file=sys.stderr)
            if attempt < MAX_RETRY:
                time.sleep(3 * attempt)
    raise SystemExit(f"[ERROR] 下载 all.txt 失败: {last_err}")


def split_host_port(left: str):
    """从 'ip:port' 或 '[IPv6]:port' 中拆出 (host, port字符串)。失败返回 None。"""
    left = left.strip()
    if left.startswith("["):
        close = left.find("]")
        if close == -1 or close + 1 >= len(left) or left[close + 1] != ":":
            return None
        host = left[1:close]
        port_s = left[close + 2:].strip()
    else:
        if left.count(":") < 1:
            return None
        # 普通 IPv4:port 只有 1 个冒号；裸 IPv6:port 用最后一个冒号分隔
        host, port_s = left.rsplit(":", 1)
        host, port_s = host.strip(), port_s.strip()
    if not host or not port_s.isdigit():
        return None
    return host, port_s


def parse_all_txt(text: str):
    """
    解析 all.txt，返回记录列表 [(addr, port:str, country:str)]，
    以及 (非法行数)。country 统一大写以便与 config 比对。
    """
    records = []
    bad = 0
    seen = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "#" not in line:
            bad += 1
            print(f"[WARN] all.txt 跳过缺 '#备注' 的行: {line!r}", file=sys.stderr)
            continue
        left, remark = line.split("#", 1)
        pair = split_host_port(left)
        if pair is None:
            bad += 1
            print(f"[WARN] all.txt 跳过格式错误行: {line!r}", file=sys.stderr)
            continue
        host, port_s = pair
        port = int(port_s)
        if not (1 <= port <= 65535):
            bad += 1
            print(f"[WARN] all.txt 跳过非法端口: {line!r}", file=sys.stderr)
            continue
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            bad += 1
            print(f"[WARN] all.txt 跳过非法 IP: {line!r}", file=sys.stderr)
            continue
        country = remark.strip().upper()
        if not country:
            bad += 1
            continue
        # 全文件去重（同一 IP:端口#国家 只保留一条）
        key = (str(addr), port, country)
        if key in seen:
            continue
        seen.add(key)
        records.append((addr, str(port), country))
    return records, bad


# --------------------------------------------------------------------------- #
# 阶段 1：按端口/国家生成基础结果文件
# --------------------------------------------------------------------------- #
def host_text(addr) -> str:
    """IPv6 用方括号包起来，避免与端口分隔符的冒号混淆。"""
    return f"[{addr.compressed}]" if addr.version == 6 else str(addr)


def generate_base_files(records, ports, countries, combos, out_dir):
    """生成 ip_filter_result_{port}_{country}.txt，返回 (written, missing, empty)。"""
    # 先按 (port, country) 建索引，避免对每个组合都全表扫描
    buckets = defaultdict(list)
    for addr, port, country in records:
        buckets[(port, country)].append((addr, port, country))

    written = {}   # 文件名 -> 行数
    missing = []   # all.txt 中不存在该组合
    empty = []     # 组合存在但无有效记录

    for port, country in combos:
        items = buckets.get((port, country), [])
        if not items:
            missing.append(f"{port}/{country}")
            continue

        # 按整行去重，同时记录 IP 排序键
        lines = []
        seen = set()
        for addr, p, c in items:
            line = f"{host_text(addr)}:{p}#{country}"
            if line in seen:
                continue
            seen.add(line)
            lines.append((line, (addr.version, int(addr))))

        if not lines:
            empty.append(f"{port}/{country}")
            continue

        lines.sort(key=lambda x: x[1])
        filename = BASE_NAME_TEMPLATE.format(port=port, country=country)
        (out_dir / filename).write_text(
            "\n".join(l for l, _ in lines) + "\n", encoding="utf-8", newline="\n"
        )
        written[filename] = len(lines)
        print(f"[FILE] {filename}: {len(lines)} 条")
    return written, missing, empty


# --------------------------------------------------------------------------- #
# 阶段 2：探测 colo 并生成 colo 结果文件
# --------------------------------------------------------------------------- #
def parse_result_line(line: str):
    """解析结果文件里的 'ip:端口#备注'，返回 (host, port, remark, addr) 或 None。"""
    line = line.strip()
    if not line or "#" not in line:
        return None
    left, remark = line.split("#", 1)
    pair = split_host_port(left)
    if pair is None:
        return None
    host, port_s = pair
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return None
    return host, int(port_s), remark.strip(), addr


def probe_colo_once(host: str, port: int, timeout: float) -> str:
    """
    单次探测：连到 host:port，SNI/Host 用 PROBE_SNI，读 /cdn-cgi/trace，
    返回 colo 三字码；失败返回空字符串。
    """
    ctx = ssl.create_default_context()
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        tls = ctx.wrap_socket(sock, server_hostname=PROBE_SNI)
    except Exception:
        sock.close()
        raise
    with tls:
        request = (
            f"GET {PROBE_PATH} HTTP/1.1\r\n"
            f"Host: {PROBE_SNI}\r\n"
            f"User-Agent: {USER_AGENT}\r\n"
            "Connection: close\r\n"
            "\r\n"
        )
        tls.sendall(request.encode("ascii"))
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while len(buf) < 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            tls.settimeout(remaining)
            try:
                chunk = tls.recv(4096)
            except (socket.timeout, ssl.SSLError, OSError):
                break
            if not chunk:
                break
            buf.extend(chunk)
            # 拿到 colo 即可提前结束，无需等待连接关闭
            match = COLO_RE.search(bytes(buf))
            if match:
                return match.group(1).decode("ascii")
    return ""


def probe_colo(host: str, port: int, timeout: float, retries: int) -> str:
    """带重试的探测，任一成功即返回 colo；全部失败返回空字符串。"""
    last_err = None
    for attempt in range(retries + 1):
        try:
            colo = probe_colo_once(host, port, timeout)
            if colo:
                return colo
            last_err = "响应中无 colo 字段"
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        if attempt < retries:
            time.sleep(0.3 * (attempt + 1))
    return ""


def probe_and_generate(base_names, out_dir, workers, timeout, retries):
    """
    跨所有基础文件统一探测 colo，并按 colo 生成新文件。

    关键设计：colo 由目标 IP 的任播路由决定，与端口无关。实测同一 IP 的
    443/2053/2083/2087/2096/8443 端口返回的 colo 完全一致。因此：
      - 按规范化后的 IP 全局去重，每个唯一 IP 只发起一次探测；
      - 重复出现的 IP 直接复用已探测的结果，不再重复发起网络请求；
      - 探测失败的 IP 同样写入缓存（空串），避免反复重试造成拥塞；
      - 探测端口取该 IP 首次出现时携带的端口（端口不参与 colo 判断）。

    基础文件只读取、不改写；新文件按 "基础文件名_COLO.txt" 命名。
    返回 (written_colo, stats)。
    """
    # ---- 1. 汇总所有基础文件的条目 ----
    # 每条: (base_stem, host, port, remark, addr)
    entries = []
    bad_lines = 0
    for name in base_names:
        base_path = out_dir / name
        for raw in base_path.read_text(encoding="utf-8", errors="replace").splitlines():
            item = parse_result_line(raw)
            if item is None:
                bad_lines += 1
                continue
            host, port, remark, addr = item
            entries.append((base_path.stem, host, port, remark, addr))
    if bad_lines:
        print(f"[WARN] 基础文件共跳过 {bad_lines} 行格式错误", file=sys.stderr)

    # ---- 2. 按规范化 IP 去重，建立探测任务 ----
    # 去重键用 str(addr)：IPv4/IPv6 均被规范化，等价写法合并为同一 IP
    ip_to_port = {}
    for _stem, _host, port, _remark, addr in entries:
        ip_to_port.setdefault(str(addr), port)

    print(f"[PROBE] 共 {len(entries)} 行，按 IP 去重后 {len(ip_to_port)} 个唯一 IP，"
          f"跳过 {len(entries) - len(ip_to_port)} 次重复探测")

    # ---- 3. 每个唯一 IP 只探测一次，结果写入全局缓存 ----
    colo_cache = {}  # 规范化 IP -> colo；空串表示失败/无 colo（也已探测过）
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(probe_colo, ip, port, timeout, retries): ip
            for ip, port in ip_to_port.items()
        }
        for future in as_completed(futures):
            ip = futures[future]
            try:
                colo_cache[ip] = future.result()
            except Exception:  # noqa: BLE001 - 兜底，probe_colo 内部已捕获
                colo_cache[ip] = ""

    # ---- 4. 用缓存回写各基础文件对应的 colo 文件 ----
    groups = defaultdict(list)  # 新文件名 -> [(line, sort_key)]
    no_colo = 0
    for stem, _host, port, remark, addr in entries:
        colo = colo_cache.get(str(addr), "")
        if not colo:
            no_colo += 1
            continue
        filename = f"{stem}_{colo}.txt"
        line = f"{host_text(addr)}:{port}#{remark}_{colo}"
        groups[filename].append((line, (addr.version, int(addr))))

    written = {}
    for filename, items in groups.items():
        # 组内去重（防御性：不同备注可能指向同一行）
        seen = set()
        unique = []
        for line, key in items:
            if line in seen:
                continue
            seen.add(line)
            unique.append((line, key))
        unique.sort(key=lambda x: x[1])
        (out_dir / filename).write_text(
            "\n".join(l for l, _ in unique) + "\n", encoding="utf-8", newline="\n"
        )
        written[filename] = len(unique)
        print(f"[COLO] {filename}: {len(unique)} 条")

    stats = {
        "lines": len(entries),
        "unique_ips": len(ip_to_port),
        "dedup_skipped": len(entries) - len(ip_to_port),
        "failed": sum(1 for v in colo_cache.values() if not v),
        "no_colo": no_colo,
        "bad_lines": bad_lines,
    }
    return written, stats


# --------------------------------------------------------------------------- #
# 清理与汇总
# --------------------------------------------------------------------------- #
def cleanup_old_files(out_dir: Path, keep: set):
    """删除不在 keep 集合里的旧结果文件，返回被删除的文件名列表。"""
    removed = []
    for old in sorted(out_dir.glob(RESULT_GLOB)):
        if old.is_file() and old.name not in keep:
            old.unlink()
            removed.append(old.name)
    for name in removed:
        print(f"[CLEAN] 删除无用文件: {name}")
    return removed


def write_summary(ports, countries, written_base, written_colo, removed,
                  missing, empty, probe_stats):
    summary_env = os.environ.get("GITHUB_STEP_SUMMARY", "")
    summary = Path(summary_env) if summary_env else None
    if not (summary and summary.parent.is_dir()):
        return
    total_base = sum(written_base.values())
    total_colo = sum(written_colo.values())
    summary.write_text(
        "## 筛选结果\n\n"
        f"- 端口: `{','.join(ports)}`\n"
        f"- 国家: `{','.join(countries)}`\n"
        f"- 基础文件: **{len(written_base)}** 份，合计 **{total_base}** 条\n"
        f"- colo 文件: **{len(written_colo)}** 份，合计 **{total_colo}** 条\n"
        f"- 清理无用文件: {len(removed)} 份\n"
        + (f"- 跳过的组合: `{', '.join(missing)}`\n" if missing else "")
        + (f"- 无有效 IP 的组合: `{', '.join(empty)}`\n" if empty else "")
        + (f"- colo 探测: {probe_stats['lines']} 行 -> {probe_stats['unique_ips']} 个唯一 IP，"
           f"去重省去 {probe_stats['dedup_skipped']} 次探测；"
           f"失败/无结果 {probe_stats['failed']} 个 IP\n"
           if probe_stats else ""),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="按端口/国家拆分生成 CF 优选 IP，并按 colo 细分")
    ap.add_argument("--local-file", type=Path, help="使用本地 all.txt 调试，不联网")
    ap.add_argument("--config", type=Path, default=CONFIG_FILE, help="配置文件路径")
    ap.add_argument("--output-dir", type=Path, default=ROOT, help="结果文件输出目录")
    ap.add_argument("--no-probe", action="store_true", help="只生成基础结果文件，跳过 colo 探测")
    ap.add_argument("--workers", type=int, default=32, help="colo 探测并发数（默认 32）")
    ap.add_argument("--probe-timeout", type=float, default=6.0, help="单条探测超时秒数（默认 6）")
    ap.add_argument("--probe-retries", type=int, default=1, help="单条探测失败重试次数（默认 1）")
    args = ap.parse_args()

    if args.workers < 1:
        raise SystemExit("[ERROR] --workers 必须 >= 1")
    if args.probe_timeout <= 0:
        raise SystemExit("[ERROR] --probe-timeout 必须 > 0")
    if args.probe_retries < 0:
        raise SystemExit("[ERROR] --probe-retries 必须 >= 0")

    out_dir = args.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    ports, countries = parse_config(args.config)
    combos = [(p, c) for p in ports for c in countries]
    print(f"[CFG] port    = {','.join(ports)}")
    print(f"[CFG] country = {','.join(countries)}")
    print(f"[CFG] 组合数   = {len(combos)} -> 最多生成 {len(combos)} 份基础结果文件")

    if args.local_file:
        if not args.local_file.is_file():
            raise SystemExit(f"[ERROR] 找不到本地文件: {args.local_file}")
        text = args.local_file.read_text(encoding="utf-8-sig", errors="replace")
        print(f"[OK] 使用本地文件: {args.local_file} ({len(text)} 字符)")
    else:
        text = download_all_txt()

    records, bad_lines = parse_all_txt(text)
    port_dist = defaultdict(int)
    for _, p, _ in records:
        port_dist[p] += 1
    print(f"[SRC] all.txt 有效记录 {len(records)} 条，非法 {bad_lines} 行；"
          f"端口分布: {dict(sorted(port_dist.items(), key=lambda x: int(x[0])))}")

    written_base, missing, empty = generate_base_files(records, ports, countries, combos, out_dir)
    if missing:
        print("[WARN] all.txt 中不存在以下组合，已跳过: " + ", ".join(missing), file=sys.stderr)
    if empty:
        print("[WARN] 以下组合无有效 IP，未生成文件: " + ", ".join(empty), file=sys.stderr)
    if not written_base:
        raise SystemExit("[ERROR] 没有任何基础结果文件生成，请检查 config.txt 中的 port / country")

    written_colo = {}
    probe_stats = None
    if args.no_probe:
        print("[INFO] --no-probe 已指定，跳过 colo 探测")
    else:
        # 只处理本次生成的基础文件，避免碰到上一次遗留的 colo 文件
        # 跨所有文件按 IP 去重后统一探测，每个 IP 只发起一次网络请求
        written_colo, probe_stats = probe_and_generate(
            list(written_base), out_dir, args.workers,
            args.probe_timeout, args.probe_retries,
        )
        if not written_colo:
            print("[WARN] 没有探测到任何 colo，未生成 colo 文件", file=sys.stderr)

    # 清理：保留本次生成的基础文件 + colo 文件
    # --no-probe 时跳过探测，保留已有的 colo 文件（不因调试而删除历史探测结果）
    keep = set(written_base) | set(written_colo)
    if args.no_probe:
        keep |= {p.name for p in out_dir.glob(RESULT_GLOB)
                 if p.is_file() and COLO_FILE_RE.match(p.name)}
    removed = cleanup_old_files(out_dir, keep)

    print(f"[DONE] 基础文件 {len(written_base)} 份/{sum(written_base.values())} 条；"
          f"colo 文件 {len(written_colo)} 份/{sum(written_colo.values())} 条；"
          f"清理 {len(removed)} 份")
    if probe_stats:
        print(f"[DONE] colo 探测 {probe_stats['lines']} 行 -> {probe_stats['unique_ips']} 个唯一 IP"
              f"（去重省去 {probe_stats['dedup_skipped']} 次探测），"
              f"失败/无结果 {probe_stats['failed']} 个 IP")

    write_summary(ports, countries, written_base, written_colo,
                  removed, missing, empty, probe_stats)


if __name__ == "__main__":
    main()
