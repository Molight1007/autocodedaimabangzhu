# autoCode

autoCode 是一套面向编程题的数据生产流水线：导入题面，自动切题、编写参考解、生成分层测试数据与对抗数据，并用"代码真跑 + 独立复核"代替模型口算。主要用于 CSP/NOI 风格题目及自编题的题库建设与教学数据准备。

## 仓库布局

仓库用两个顶层目录隔离两个版本，彼此不互相引用，可以分别检出、运行和部署：

| 目录 | 版本 | 用途 |
|---|---|---|
| `full/` | 完整版 | Windows 本地单人使用：桌面窗口或本地网页 |
| `slim/` | 精简版 slim2 | 服务器多人部署：题库、数据生成与教学层 |

`full/autocode` 与 `slim/autocode` 各带一份自己需要的底层代码，不做跨目录 import。完整版包含全部模块；精简版只保留服务器实际使用的 `slim2`、`app` 子集（`ingest_csp` / `layout_repair` / `pdf_figures`）、`engine`（runner / sandbox / verify）、`llm`、`prompts`、`store`。以后精简版在服务器侧独立维护即可，不会反向影响完整版。

## 两个版本

| | 完整版（本地单人） | 精简版 slim2（服务器多人） |
|---|---|---|
| 目录 | `full/` | `slim/` |
| 启动入口 | `full/启动.bat`（桌面窗口）/ `full/autoCode-browser.bat` | `slim/启动-精简版.bat` |
| 界面 | pywebview 原生窗口，或本地网页 `127.0.0.1:8765` | 网页 `127.0.0.1:8767` |
| 数据库 | `full/data/autocode.db` | `slim/data/slim2.db` |
| 账号 | 本机使用，无登录 | 管理员 `autocode` + 学生学号登录 |
| 功能侧重 | 导入、参考解、测试数据、对抗数据、提示、题解、逐行解析、自测判题、校验、导出 | 导入切题、题库与配额、测试数据、对抗数据、数据导出、建模探针/阶梯提示、解释校对、难度与反馈 |

## 核心流程

1. **导入切题**：完整版支持 Markdown 与 PDF（含扫描页的视觉识别）；精简版额外支持 Word（.docx）、TXT 与图片。精简版的切题由模型只标行号，题面由程序从原文切片，避免转述改字。
2. **写答案**：先让模型写一份能读入题面格式的代码答案，题面有样例时必须全部通过（锚定）。
3. **造数据**：设计 I/O 契约与分层输入（boundary / typical / stress / trap 等），由代码逐条执行参考解，stdout 直接作为期望输出。
4. **复核**：默认再写一份思路不同的实现做对拍，一致记 `dual_run`；只有冲突条目才送模型复核。
5. **对抗数据**：拿能通过样例的学生错解，定向构造卡住它的输入，并真跑验证。
6. **交付与教学**：完整版提供提示、题解、逐行解析与导出；精简版提供探针、五步阶梯提示、样例解释校对与反馈。

## 技术栈

- Python 3.10+，业务逻辑以标准库为主（`http.server`、`sqlite3`、`urllib`、`subprocess`）。
- 桌面端：pywebview + WebView2；前端为单文件原生 HTML/JS，无前端构建步骤。
- 依赖：完整版见 `full/requirements.txt`（pywebview、psutil、pymupdf、python-docx）；精简版见 `slim/requirements-server.txt`。
- 数据层：SQLite；完整版与精简版各自维护 schema。
- 模型：通过 OpenAI 兼容的 chat/completions 接口调用，默认 DeepSeek；推荐模型名 `deepseek-flash`。
- 测试：Python `unittest`。

## 目录结构

```
full/                          完整版（本地单人）
  autocode/
    cli.py                     CLI 入口（generate / prepare / ui / ingest-pdf / audit 等）
    desktop/                   桌面入口（pywebview + JS 桥）
    web/                       本地 HTTP 服务、业务层 api.py、static/index.html
    app/                       完整流水线：导入、spec、参考解、数据、提示、对抗、判题、导出、质量
    engine/                    datagen / runner / sandbox / verify
    llm/                       DeepSeek 客户端、密钥、设置
    prompts/                   提示词模板（.md + 插值）
    store/                     SQLite 访问与完整版 schema
    tests/                     完整版自动化测试
    tools/                     分层检查脚本
  examples/                    题目示例
  requirements.txt
  run_desktop.pyw
  启动.bat / autoCode-browser.bat / autoCode.bat

slim/                          精简版 slim2（服务器）
  autocode/
    app/                       仅保留 ingest_csp / layout_repair / pdf_figures
    engine/                    runner / sandbox / verify
    llm/ prompts/ store/       精简版自带的底层副本
    slim2/                     server / api / segment / dataset / case_gen / review / tutor + schema + static
    tests/                     精简版相关测试
  deploy/                      Linux 安装 / systemd / Caddy / 备份 / 更新 / Windows 打包
  requirements-server.txt
  启动-精简版.bat

README.md
使用说明.txt
```

## 安装与启动

### Windows 完整版（`full/`）

要求：Windows 10/11（WebView2，Win11 自带）、Python 3.10+。

- 双击 `full/启动.bat`：首次运行会在 `full/.venv` 创建虚拟环境并安装 `full/requirements.txt`，然后打开桌面窗口。
- 双击 `full/autoCode-browser.bat`：以网页模式启动，访问 `http://127.0.0.1:8765`。

手动方式（在 `full` 目录内执行）：

```bat
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m autocode.desktop
rem 或网页模式
.venv\Scripts\python.exe -m autocode.cli ui --port 8765
```

桌面快捷方式（可选，每台机器创建一次）：

```bat
cd full
.venv\Scripts\python.exe scripts\make_icon.py
powershell -ExecutionPolicy Bypass -File scripts\create_shortcut.ps1
```

会在当前用户桌面创建「autoCode」快捷方式，自动适应 OneDrive 重定向的桌面路径。快捷方式通过 `scripts/launch_autocode.vbs` 静默启动原生桌面窗口，不弹控制台；虚拟环境缺失或依赖损坏时会自动调用 `启动.bat` 在后台修复。图标保存在 `full/assets/autocode.ico`（16/32/48/256 多尺寸），可用 `scripts/make_icon.py` 重新生成。快捷方式 `.lnk` 是本机文件，不入库。

> 桌面窗口与网页模式是两条入口：桌面快捷方式不监听 8765；需要浏览器访问时仍用 `autoCode-browser.bat`。

### 精简版 slim2（`slim/`）

本地 Windows 预览：

- 双击 `slim/启动-精简版.bat`，浏览器打开 `http://127.0.0.1:8767`。
- 首次运行会在 `slim/.venv` 创建虚拟环境并安装 `slim/requirements-server.txt`。
- 管理员账号 `autocode`；首次启动生成的随机密码写在 `slim/data/slim2-initial-password.txt`，登录后请删除该文件。
- 修改管理员密码：`slim\.venv\Scripts\python.exe -m autocode.slim2.passwd`
- 不调模型的自测：`slim\.venv\Scripts\python.exe -m autocode.slim2.selftest`

服务器手动方式（在 `slim` 目录内执行）：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-server.txt
.venv/bin/python -m autocode.slim2.server
```

## 配置模型

- **完整版**：右上角「设置」填写 API Base、API Key 与模型；设置保存在 `full/data/settings.json`。也可用环境变量 `DEEPSEEK_API_KEY`、`DEEPSEEK_API_BASE`、`DEEPSEEK_MODEL`；`File/key.txt` 是本地回退。
- **精简版**：右上角「设置」写入 `slim/data/slim2-settings.json`（权限 600）；部署时用 `/etc/autocode/slim2.env` 提供 `DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE` / `DEEPSEEK_MODEL`。
- 推荐模型名为 **`deepseek-flash`**（原生多模态）。`deepseek-chat`、`deepseek-v4-flash` 等旧名已出现路由异常或把输出预算烧空的问题，不建议再用。

## 运行测试

完整版（在 `full` 目录内）：

```bash
.venv\Scripts\python.exe -m unittest discover -s autocode/tests
```

精简版（在 `slim` 目录内）：

```bash
python -m unittest discover -s autocode/tests
python -m autocode.slim2.selftest
```

测试会启动子进程编译/执行代码；Windows 与 Linux 均可运行，缺少编译器时相关用例会跳过或失败，服务器建议安装 `gcc`/`g++`。

## 服务器部署（精简版）

`slim/deploy/` 提供 Ubuntu 22.04/24.04 的一键安装与运维脚本：

- `install-linux.sh`：安装到 `/opt/autocode`，注册 `autocode-slim` systemd 服务。
- `Caddyfile`、`logrotate.conf`、`backup.sh`、`autocode-backup.*`：反向代理、日志轮转与备份。
- `slim2.env.example`：对外部署所需环境变量模板。
- `make-package.ps1`：Windows 下打发布包（包内根目录应是 `autocode/`、`deploy/`、`requirements-server.txt`）。

默认只监听回环地址。公网部署请按 `使用说明.txt` 配置 HTTPS 反向代理、`ALLOWED_HOSTS`、`TRUST_PROXY`；代码执行目前是 AST 守卫 + 超时，公网环境应再加容器级隔离。

## 本地只检出完整版（可选）

仓库同时保留两个版本；如果本机只维护完整版，可用 cone 模式 sparse-checkout 不检出 `slim/`：

> 注意：切换检出前先备份 `full/data/`（题库数据库）。实测启用或恢复 sparse-checkout 时，未跟踪的 `full/.venv`、`full/data/` 可能被一并清理；`.venv` 可重新生成，题库数据请自行备份。

```bash
git sparse-checkout init --cone
git sparse-checkout set full
```

恢复检出 `slim/`：

```bash
git sparse-checkout add slim
# 或彻底恢复普通检出
git sparse-checkout disable
```

sparse-checkout 只影响本地工作区，远程仓库仍保留两个目录。

更多操作细节见 [`使用说明.txt`](使用说明.txt)。
