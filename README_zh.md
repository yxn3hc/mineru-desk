# MinerU Desk

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

> 轻量级、跨平台的 [MinerU](https://github.com/opendatalab/MinerU) 批量文档转 Markdown 网页工作台（完整支持 MinerU 全部 28 种输入格式）。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](#环境要求)
[![Platform](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey.svg)](#快速开始)

---

## 为什么做 MinerU Desk？

MinerU 自带的 Gradio WebUI 适合单篇体验，但在日常批量处理论文/文档和长期自托管部署时存在几个痛点：不支持多篇排队、关闭浏览器后历史丢失、输出不会按需直接落盘到指定文件夹、空载内存占用高（4–5 GB），以及公开部署时缺少服务端目录保护。

**MinerU Desk** 仅通过隔离子进程调用本机已安装的 MinerU（不修改 MinerU 任何源码），用单文件 FastAPI 后端（`main.py`）+ 按需热 Worker（`worker.py`）+ 单页原生前端（`static/index.html`）+ SQLite 持久化解决上述问题：

- **完整支持 MinerU 全部 28 种输入格式**：支持 **PDF**（`.pdf`）、**图片**（`.png`/`.jpg`/`.jpeg`/`.webp`/`.gif`/`.bmp`/`.tiff`/`.jp2`）、**Office / ODF**（`.doc`/`.docx`/`.ppt`/`.pptx`/`.xls`/`.xlsx`/`.rtf`/`.odt`/`.ods`/`.odp`）以及 **网页 / 表格 / 电子书 / 国标版式**（`.html`/`.htm`/`.shtml`/`.mhtml`/`.mht`/`.csv`/`.tsv`/`.epub`/`.ofd`）。非 PDF/图片格式自动适配 `flash` 档位，并自动过滤 Office 临时锁文件（`~$...`）。
- **批量逐篇上传 + 可控队列**：一次拖入多篇文档或图片，逐篇顺序上传，传完第 1 篇即可自动或手动点「开始转换」；默认单并发逐个转换（可配置并行度），单篇失败或上传卡住不会阻塞后续队列。
- **结果直接落盘**：转换后的独立 `.md` 直接写入本机/挂载目录，与原文件同名；默认跳过同名文件避免误覆盖，支持一键「覆盖重转」。
- **灵活输出选项**：
  - **不输出图片**：调用 MinerU `--disable-image-analysis` 并剔除 `.md` 中图片嵌入，保留图注文字，大幅减小文件体积与解析耗时。
  - **同时保存原文件**：可选将原文件按原扩展名同名存入输出目录。
  - **本地缓存管理**：支持自动/手动清理已完成任务的上传缓存和对照素材。
- **原页 ↔ Markdown 红框对照预览**：**PDF**（`pypdfium2` 渲染）与 **8 种图片**（Pillow 转 WebP，兼容 TIFF/BMP/JP2）均支持双栏红框对照、点击双向高亮联动、方向键 `↑`/`↓` 逐段核对与单段复制；Office / HTML / CSV / EPUB / OFD 自动切换为宽屏分段与原文预览。
- **跨会话持久化与报错排查**：SQLite（WAL 模式）保存全部历史记录，服务重启不丢失并自动恢复未完成队列；失败任务保留日志尾部与完整日志，支持一键重试或批量重试失败项。
- **双角色安全保护（适合自用也适合公开部署）**：
  - **管理员目录锁（`MINERU_ADMIN_PASSWORD`）**：面向多人/公开场景——普通访客无需密码即可上传、转换、对照预览和下载 `.md`，但**看不到任何服务端路径与目录结构，也不能修改输出目录、清理缓存或删除服务端磁盘文件**；管理员可在页面内点击「管理员解锁」临时解锁目录管理，用完一键重新锁定。
  - **整站访问密码（`MINERU_WEB_PASSWORD`）**：面向私有部署——全站接口均需登录校验后访问。
  - **默认免密**：仅绑定 `127.0.0.1` 自用时不设密码即可零配置使用；若尝试监听非本机地址（如 `0.0.0.0`），必须至少配置上述两种密码之一才会启动。
- **热 Worker 复用 + 空闲自动卸载**：队列来任务时自动拉起 1 个隔离的 `worker.py` 子进程复用已加载的 MinerU 模型（连续转换 0 秒冷启动，彻底避免批量短 PDF 重复冷启耗时）；队列清空并空闲一段时间（默认 `120` 秒）或达到轮换上限（默认 `50` 篇）后子进程自动退出，操作系统立即回收全部模型内存，空载常驻回归 ~45–65 MB；如遇 MinerU 版本兼容差异则自动无感回退至纯 CLI 模式。
- **极简零构建 & 跨平台**：无 Node.js / Webpack 构建链，兼容 **Linux / macOS / Windows**。

---

## 环境要求

- Python 3.10+
- 已在本机安装并可正常运行的 [MinerU](https://github.com/opendatalab/MinerU)（包含 `mineru-kit` 命令或 `mineru.kit.main` 模块）

> MinerU Desk **不会**安装或修改 MinerU 本身，建议直接复用你安装 MinerU 时所在的 Python 虚拟环境。

---

## 快速开始

### 1. 安装 Web 依赖

在已安装 MinerU 的 Python 环境中执行：

```bash
pip install -r requirements.txt
```

### 2. 启动服务

**Linux / macOS：**

```bash
python main.py
```

**Windows (PowerShell)：**

```powershell
python main.py
```

默认监听 `http://127.0.0.1:7860`，浏览器打开即可使用。首次启动会自动检测系统常用可写目录（如 `~/Papers`、`~/Documents`、`~/Downloads` 等），你也可以通过页面上的「选择文件夹」和「设为默认」自由切换并持久化默认输出目录。

---

## 公开部署与安全模式

MinerU Desk 提供两种可独立开启（也可叠加）的密码保护机制，均采用持久化随机密钥签名的 `HttpOnly; SameSite=Lax` Cookie，内置登录失败速率限制（单 IP 5 分钟内最多 10 次错误）。

### 模式 A：公开使用 + 锁定服务端目录（推荐给多人/公开部署）

访客打开网页即可直接批量转 PDF、对照预览和下载 `.md`，但服务端真实路径、文件夹浏览器、设置修改、缓存清理与磁盘文件删除全部锁定（返回 `HTTP 403`）：

**Linux / macOS：**

```bash
MINERU_WEB_HOST=0.0.0.0 \
MINERU_WEB_PORT=7860 \
MINERU_DEFAULT_OUTPUT_DIR=/path/to/public-output \
MINERU_ADMIN_PASSWORD="your-strong-admin-password" \
python main.py
```

**Windows (PowerShell)：**

```powershell
$env:MINERU_WEB_HOST="0.0.0.0"
$env:MINERU_ADMIN_PASSWORD="your-strong-admin-password"
python main.py
```

> 建议在生产环境中将密码写入权限为 `600` 的本地文件，通过 `MINERU_ADMIN_PASSWORD_FILE` 读取，避免密码出现在进程参数或 shell 历史中。

### 模式 B：整站私有密码（适合个人远程访问）

只有输入密码登录后才能访问网页与任何 API：

```bash
MINERU_WEB_HOST=0.0.0.0 \
MINERU_WEB_PASSWORD="your-site-password" \
python main.py
```

### 反向代理 / 内网穿透建议

若通过 Nginx、Caddy 或 Cloudflare Tunnel 暴露服务：
- 保持 `MINERU_WEB_HOST=127.0.0.1`，由反代转发到 `http://127.0.0.1:7860`；
- 如需限制或放宽大文件上传体积，请同步配置反向代理的请求体上限与 `MINERU_MAX_UPLOAD_MB`；
- 建议为 `/api/events`（SSE 实时推送）关闭代理缓冲（如 Nginx `proxy_buffering off;`）。

---

## 环境变量说明

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MINERU_WEB_HOST` | `127.0.0.1` | 监听地址；监听非本机地址时必须配置 `MINERU_ADMIN_PASSWORD` 或 `MINERU_WEB_PASSWORD` |
| `MINERU_WEB_PORT` | `7860` | 监听端口 |
| `MINERU_ADMIN_PASSWORD` | *(空)* | 管理员目录锁密码；设置后普通访客可正常转换但无法查看/修改服务端目录与路径 |
| `MINERU_ADMIN_PASSWORD_FILE` | *(空)* | 从指定文件读取管理员目录锁密码 |
| `MINERU_WEB_PASSWORD` | *(空)* | 整站访问密码；设置后必须登录才能使用任意功能 |
| `MINERU_WEB_PASSWORD_FILE` | *(空)* | 从指定文件读取整站访问密码 |
| `MINERU_DEFAULT_OUTPUT_DIR` | 自动探测 | 首次初始化时的默认输出目录 |
| `MINERU_ALLOWED_ROOTS` | 用户主目录 (`~`) | 允许作为输出目录的根目录白名单（Linux/macOS 用 `:` 或 `,` 分隔；Windows 用 `;` 或 `,` 分隔） |
| `MINERU_WEB_DATA_DIR` | 项目目录 | 存放 `jobs.db`、`uploads/`、`artifacts/`、`logs/`、`.secret_key` 的数据目录 |
| `MINERU_KIT_BIN` | 自动探测 | 手动指定 `mineru-kit` 可执行文件路径（未指定时自动搜索当前 venv、PATH 与常见路径，并回退 `python -m mineru.kit.main`） |
| `MINERU_DEFAULT_TIER` | `basic` | 默认解析档位（`basic` / `flash` / `standard` / `advanced`） |
| `MINERU_MAX_CONCURRENCY` | `1` | 同时运行的 MinerU 转换进程数（CPU 环境建议保持 `1`） |
| `MINERU_WARM_WORKER` | `1` | 是否启用热 Worker 子进程复用已加载模型（设为 `0` 可强制每篇调用 `mineru-kit parse` CLI） |
| `MINERU_WORKER_IDLE_TTL` | `120` | 热 Worker 空闲多少秒后自动退出释放模型内存（设为 `0` 等同关闭热 Worker） |
| `MINERU_WORKER_MAX_JOBS` | `50` | 单个热 Worker 连续处理多少篇后自动轮换重启，防止长时间大批量运行的内存碎片累积 |
| `MINERU_MAX_UPLOAD_MB` | `200` | 单个 PDF 上传大小上限（MB），设为 `0` 表示不限制 |
| `MINERU_JOB_TIMEOUT` | `3600` | 单篇转换超时时间（秒） |
| `MINERU_AUTH_TTL` | `2592000` | 登录 Cookie 有效期（秒，默认 30 天） |

---

## Linux systemd 后台常驻（可选）

仓库内提供了可直接修改使用的 systemd 用户服务模板 [deploy/mineru-desk.service.example](deploy/mineru-desk.service.example)：

```bash
mkdir -p ~/.config/systemd/user
cp deploy/mineru-desk.service.example ~/.config/systemd/user/mineru-desk.service
# 按实际虚拟环境与项目路径编辑 ~/.config/systemd/user/mineru-desk.service
systemctl --user daemon-reload
systemctl --user enable --now mineru-desk.service
```

---

## 项目结构

```text
mineru-desk/
├── main.py                             # FastAPI 后端、SQLite 队列调度、PDF 渲染、双角色鉴权
├── worker.py                           # 按需启停的热 Worker 子进程（模型复用 + 空闲自动卸载）
├── static/
│   └── index.html                      # 零构建单页前端（队列、上传器、红框对照、目录选择器）
├── deploy/
│   └── mineru-desk.service.example     # Linux systemd 用户服务配置示例
├── requirements.txt                    # Python 依赖
├── LICENSE                             # MIT 开源协议
├── README.md                           # 英文说明文档 (English)
└── README_zh.md                        # 中文说明文档
```

运行时会在 `MINERU_WEB_DATA_DIR`（默认项目目录）下自动生成 `jobs.db`、`uploads/`、`artifacts/`、`logs/` 与 `.secret_key`，这些文件已列入 `.gitignore`，不会混入源码仓库。

---

## 致谢

- 底层文档解析能力由 [MinerU](https://github.com/opendatalab/MinerU) 提供；
- 本项目使用 Gemini 4 Neon 辅助设计与开发。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
