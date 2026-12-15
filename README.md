# filtercfipforcmliu

每天自动从 [zip.cm.edu.kg](https://zip.cm.edu.kg/all.txt) 拉取 Cloudflare 优选 IP 列表
（`all.txt`，**不再下载/解压 zip**），按 `config.txt` 指定的**端口**和**国家/地区**过滤，
为每个组合生成一份基础结果文件；随后对每份基础文件里的 IP 逐条探测 Cloudflare 边缘节点
（colo），再按 colo 生成细分结果文件，最后提交回本仓库。不再需要的旧结果文件会一并删除。

## 数据源

直接读取 `https://zip.cm.edu.kg/all.txt`，每行一条，格式为：

```
ip:端口#国家代码
```

例如：

```
103.143.81.178:443#HK
101.99.75.101:8443#NL
103.102.228.113:2053#NL
```

- 端口通常有 `443 / 2053 / 2083 / 2087 / 2096 / 8443`；
- 国家代码为两位大写字母（另有 `Unknown`）；
- 脚本会跳过格式错误、非法 IP/端口的行，并对全文件及结果文件去重。

## 处理流程

1. **按端口 × 国家生成基础文件**
   从 `all.txt` 中筛出 `config.txt` 里配置的每个 `(端口, 国家)` 组合，生成：

   ```
   ip_filter_result_{port}_{COUNTRY}.txt
   ```

   每行仍为 `ip:端口#国家`，文件内去重、按 IP 数值排序。

2. **探测 colo 并生成细分文件**
   逐行读取上面生成的每个基础文件，用其中的 **IP + 端口** 建立 TLS 连接
   （SNI/Host 用 `speed.cloudflare.com`），请求 `/cdn-cgi/trace` 解析出 `colo`。
   按 colo 分组生成新文件：

   ```
   ip_filter_result_{port}_{COUNTRY}_{COLO}.txt
   ```

   例如 `ip_filter_result_443_HK.txt` 中某行探测到 `HKG`：

   ```
   # 基础文件 ip_filter_result_443_HK.txt
   103.143.81.178:443#HK

   # colo 文件 ip_filter_result_443_HK_HKG.txt
   103.143.81.178:443#HK_HKG
   ```

   - 每行为 `ip:端口#原备注_colo`，**原备注完整保留**，colo 以 `_` 追加其后；
   - 探测**只读取**基础文件，绝不改写原始结果；
   - **按 IP 跨文件去重**：colo 由目标 IP 的任播路由决定，与端口无关（实测同一 IP 的
     443/2053/2083/2087/2096/8443 端口 colo 完全一致）。因此先汇总所有基础文件的行，
     按 IP 去重后每个 IP **只探测一次**，重复出现的 IP 直接复用结果，不重复发起网络请求；
     探测失败的 IP 也会缓存为空，避免反复重试。多端口配置下能显著减少探测量；
   - 网络失败、超时、无 colo 响应的行会被跳过并计数，不影响其他条目；
   - colo 文件同样去重、按 IP 排序；同一 IP 跨端口时各端口的 colo 结果保持一致。

## 配置

编辑仓库根目录的 [`config.txt`](config.txt)：

```ini
port = "443"
country = "JP,SG,HK,US"
```

- `port`：逗号分隔的端口，对应 `all.txt` 每行 `:端口` 字段。
- `country`：逗号分隔的两位国家/地区代码，对应 `#` 后的字段；不区分大小写。
- 支持 `#` 注释、引号、空格。改动配置后会自动触发一次 workflow，也可手动运行。

**基础文件份数 = 端口数 × 国家数**。colo 文件份数取决于实际探测到的节点，每个基础文件
可能生成 0 到多份 colo 文件。

## 输出格式汇总

| 文件 | 每行格式 | 示例 |
| --- | --- | --- |
| `ip_filter_result_{port}_{COUNTRY}.txt` | `ip:端口#国家` | `103.143.81.178:443#HK` |
| `ip_filter_result_{port}_{COUNTRY}_{COLO}.txt` | `ip:端口#原备注_colo` | `103.143.81.178:443#HK_HKG` |

- IPv6 会写成 `[IPv6]:端口#备注`，以免与端口分隔符混淆。
- 结果按 IP 数值排序，保证稳定、便于 diff。
- 每次运行会扫描 `ip_filter_result*.txt`，删除不在本次生成集合里的旧文件（包括早期单文件
  `ip_filter_result.txt` 和已失效的 colo 文件），由 workflow 一并提交删除。
  使用 `--no-probe` 时会保留已有 colo 文件，不因调试而误删历史探测结果。

Raw 地址（可直接用于订阅/脚本）：

```
https://raw.githubusercontent.com/meishero/filtercfipforcmliu/main/ip_filter_result_443_HK.txt
https://raw.githubusercontent.com/meishero/filtercfipforcmliu/main/ip_filter_result_443_HK_HKG.txt
```

## 定时

`.github/workflows/daily.yml` 中 `cron: '0 21 * * *'`，
即 **UTC 21:00 = 北京时间次日 05:00**。GitHub Actions 的 cron 一律按 UTC 解释，
且高峰期可能有几分钟到几十分钟延迟，属正常现象。

另外支持：

- 在 Actions 页面点 **Run workflow** 手动执行；
- push 修改 `config.txt` 或 `filter_ip.py` 时自动重跑。

提交步骤使用 `git add -A -- 'ip_filter_result*.txt'`，因此**新增、修改、删除**都会被提交；
结果无变化时跳过提交。

## 本地运行

仅依赖 Python 3 标准库：

```bash
python filter_ip.py                          # 联网读取 all.txt + 探测 colo
python filter_ip.py --local-file all.txt     # 用本地 all.txt 调试，不联网
python filter_ip.py --no-probe               # 只生成基础结果，跳过 colo 探测（最快）
python filter_ip.py --workers 64             # 调整探测并发数（默认 32）
python filter_ip.py --probe-timeout 10       # 单条探测超时秒数（默认 6）
python filter_ip.py --probe-retries 2        # 单条探测失败重试次数（默认 1）
python filter_ip.py --output-dir ./out       # 输出到别处（清理也只作用于该目录）
```

> 提示：colo 探测需要本机能够访问 Cloudflare 的 `cdn-cgi/trace`。某些网络环境
> （如出口被拦截）会导致探测失败计数升高，可适当调大 `--workers` / `--probe-timeout`。
> 若只需基础结果，用 `--no-probe` 可完全跳过网络探测。

## 权限说明

workflow 使用内置的 `GITHUB_TOKEN` 且声明了 `permissions: contents: write`，
用于把结果文件提交回仓库。若提交步骤报权限错误，请到
**Settings → Actions → General → Workflow permissions** 选择
**Read and write permissions** 并保存。
