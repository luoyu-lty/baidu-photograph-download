# 一刻相册一键下载

百度「一刻相册」命令行一键全量备份工具。

## 核心特性

- **一键全自动流水线**：单条命令自动完成「鉴权校验 → 时间线与相册元数据同步 → 多线程流式下载 → 校验与归档」。
- **双视图零冗余存储（硬链接）**：同时生成 `timeline/YYYY-MM-DD/`（按拍摄日期浏览）和 `albums/<相册名>/`（按相册分类浏览）两套目录视图；同一张照片/视频只下载一次并通过文件系统硬链接共享，**不占用双倍磁盘空间**（不支持硬链接的文件系统自动回退为复制）。
- **无大小上限 & 安全断点续传**：移除大文件体积限制，支持数 GB 长视频流式下载；严格区分 HTTP `206` 续传与 `200` 全量回退，配合百度官方 **MD5 + 文件大小** 双重校验与原子重命名，杜绝残损或拼接错乱文件。
- **元数据与时间完整还原**：SQLite（WAL 模式）本地持久化状态，告别海量 `.json` 碎文件；无 EXIF 的视频与截图自动回退 `shoot_time / ctime / mtime`，并自动将本地文件的修改时间还原为真实拍摄时间。
- **同名防覆盖 & Windows 路径净化**：同一目录内不同照片若同名，自动追加短 `fsid` 后缀防覆盖；自动过滤相册名和文件名中的非法字符。
- **结果总结落盘**：每次运行结束自动生成 `photograph/download_summary.txt`，记录成功/跳过/失败统计，并在下一行逐条列出所有失败文件名与具体错误原因。

## 环境与依赖

推荐使用 **[uv](https://docs.astral.sh/uv/)** 管理虚拟环境与依赖（需要 **Python 3.10+**）：

```bash
uv sync
```

（若不使用 `uv`，也可自行创建虚拟环境后执行 `pip install -r requirements.txt`。）

## 配置准备（图文步骤）

1. 打开 [一刻相册网页端](https://photo.baidu.com/) 并登录，按下 `F12`，在 DevTools 内点击上方的 **网络 (Network)**，然后点击 **Fetch/XHR** 进行筛选。

![image](https://github.com/user-attachments/assets/ddbc2d08-ee89-4d47-b1a8-2363a7929e32)

2. 刷新页面，点击列表中的 `list?clienttype=70...` 请求，在 **请求标头 (Request Headers)** 中找到 `cookie`，三击全选复制。

![image](https://github.com/user-attachments/assets/f1f5b3d4-04dc-48a1-af52-e23f741d43bb)

3. 点击上方的 **负载 (Payload)**，双击 `bdstoken` 的值并复制。

![image](https://github.com/user-attachments/assets/5fcfd587-91e4-4dfe-8380-efc12a55e6ce)

4. 将仓库中的 `settings.json` 复制一份并重命名为 **`settings.local.json`**（推荐，该文件已被 `.gitignore` 忽略防泄露；直接填在 `settings.json` 中也可运行），填写对应的 `bdstoken` 和 `Cookie`。如果 `Cookie` 值中有双引号 `"`，请用转义字符 `\"` 代替：

![image](https://github.com/user-attachments/assets/d5590d6b-d8b3-4803-85d4-4c937aff8f16)

```json
{
    "clienttype": 70,
    "bdstoken": "填入你复制的bdstoken",
    "need_thumbnail": 1,
    "need_filter_hidden": 0,
    "Cookie": "填入你复制的完整Cookie"
}
```

## 使用方法

### 1. 一键全量下载（时间线 + 所有相册双视图）

```bash
uv run main.py
```

### 2. 常用可选参数

```bash
# 小批量试运行（例如先测试前 10 个文件）
uv run main.py --limit 10

# 仅下载时间线（按 YYYY-MM-DD 日期目录归档）
uv run main.py --mode timeline

# 仅下载所有相册
uv run main.py --mode albums

# 仅下载指定名称的一个或多个相册
uv run main.py --album "相机" --album "微信"

# 跳过云端列表扫描，直接基于本地数据库继续断点下载或仅重试上次失败的文件
uv run main.py --skip-sync --retry-failed

# 自定义并发线程数、直链请求速率（防 50005 频控）与输出目录
uv run main.py --workers 12 --qps 8 --output "D:/Backup/YikePhotos"
```

## 输出目录结构

```text
photograph/
├── .state/
│   └── yike.db               # SQLite 元数据与断点状态数据库
├── download.log              # 详细运行日志
├── download_summary.txt      # 运行结果总结（成功/失败统计及失败原因明细）
├── timeline/
│   └── 2026-11-23/
│       └── IMG_20261123_141838.jpg
└── albums/
    ├── 相机/
    │   └── IMG_20261123_141838.jpg
    └── 微信/
```

## 不使用 uv 的传统运行方式（Python + pip）

如果电脑上没有安装 `uv`，只要安装了 **Python 3.10+**，同样可以直接通过内置 `venv` 和 `pip` 运行：

### 1. 创建并激活虚拟环境（推荐，保持全局环境干净）

**Windows（CMD）：**
```cmd
python -m venv .venv
.venv\Scripts\activate.bat
```

**Windows（PowerShell）：**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

**macOS / Linux：**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

### 3. 运行脚本

把前文所有 `uv run main.py` 替换为 `python main.py` 即可，例如：

```bash
# 一键全量下载
python main.py

# 小批量测试前 10 个文件
python main.py --limit 10

# 跳过元数据扫描直接断点续传
python main.py --skip-sync
```

## 注意事项

你从浏览器复制的 `Cookie` 与 `bdstoken` 属于个人账号敏感凭证，请仅保存在本地 `settings.local.json` 中，切勿泄露给他人或上传至公开仓库。
