# filtercfipforcmliu

每天自动从 [zip.cm.edu.kg](https://zip.cm.edu.kg) 拉取 Cloudflare 优选 IP 数据包（`ip.zip`），
按 `config.txt` 指定的**端口**和**国家/地区**做组合，为每个组合单独生成一份结果文件并提交回本仓库。
本次配置不再需要的旧结果文件会在提交时一并删除。

## 数据源结构

`https://zip.cm.edu.kg` 会 302 跳转到 `https://zip.cm.edu.kg/ip.zip`，zip 内为：

```
443/AE.txt      每行一个 IP
443/HK.txt
443/ALL.txt     该端口下所有国家的合集
443/Unknown.txt
2053/...  2083/...  2087/...  2096/...  8443/...
```

目前共 6 个端口目录、200+ 个 txt，全部为 IPv4，无表头、无注释。

## 配置

编辑仓库根目录的 [`config.txt`](config.txt)：

```ini
port = "443"
country = "JP,SG,HK"
```

- `port`：逗号分隔的端口，对应 zip 里的端口目录名。
- `country`：逗号分隔的两位国家/地区代码，对应目录下的 `XX.txt`；
  填 `ALL` 表示取 `ALL.txt`，另有 `Unknown`；不区分大小写。
- 支持 `#` 注释、引号、空格。改动配置后会自动触发一次 workflow，也可手动运行。

**生成份数 = 端口数 × 国家数**，完全由配置决定。例如上面 1×3 = 3 份：

```
ip_filter_result_443_JP.txt
ip_filter_result_443_SG.txt
ip_filter_result_443_HK.txt
```

文件名的国家部分统一**大写**（与数据源 `JP.txt` 一致）。若某组合在 zip 中不存在或没有有效 IP，
会跳过并告警，不留空文件。每次运行会扫描 `ip_filter_result*.txt`，把不在本次生成集合里的
旧文件（包括早期版本的单文件 `ip_filter_result.txt`）删掉，由 workflow 一并提交删除。

## 输出格式

每个文件每行一条 `ip:端口#国家`，例如 `ip_filter_result_443_HK.txt`：

```
103.143.81.178:443#HK
149.104.24.132:443#HK
```

- 文件内按整行字符串去重；不同组合天然分属不同文件，互不混淆。
- 按 IP 数值排序，保证结果稳定、便于 diff。
- 若将来数据源出现 IPv6，会写成 `[IPv6]:端口#国家` 以免与端口分隔符混淆。

Raw 地址（可直接用于订阅/脚本）：

```
https://raw.githubusercontent.com/meishero/filtercfipforcmliu/main/ip_filter_result_443_JP.txt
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
python filter_ip.py
# 或用本地 zip 调试
python filter_ip.py --local-zip ip.zip
# 输出到别处（清理动作也只作用于该目录）
python filter_ip.py --output-dir ./out
```

## 权限说明

workflow 使用内置的 `GITHUB_TOKEN` 且声明了 `permissions: contents: write`，
用于把结果文件提交回仓库。若提交步骤报权限错误，请到
**Settings → Actions → General → Workflow permissions** 选择
**Read and write permissions** 并保存。
