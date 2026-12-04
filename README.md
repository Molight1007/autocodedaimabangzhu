# autoCode

autoCode 是一套面向编程题的数据生产流水线：导入题面，自动切题、编写参考解、生成分层测试数据与对抗数据，并用"代码真跑 + 独立复核"代替模型口算。主要用于 CSP/NOI 风格题目及自编题的题库建设与教学数据准备。

## 两个版本

| | 完整版（本地单人） | 精简版 slim2（服务器多人） |
|---|---|---|
| 启动入口 | `启动.bat`（桌面窗口）/ `autoCode-browser.bat` | `启动-精简版.bat` |
| 界面 | pywebview 原生窗口，或本地网页 `127.0.0.1:8765` | 网页 `127.0.0.1:8767` |
| 数据库 | `data/autocode.db` | `data/slim2.db` |
| 账号 | 本机使用，无登录 | 管理员 `autocode` + 学生学号登录 |
| 功能侧重 | 导入、参考解、测试数据、对抗数据、提示、题解、逐行解析、自测判题、校验、导出 | 导入切题、题库与配额、测试数据、对抗数据、数据导出、建模探针/阶梯提示、解释校对、难度与反馈 |

两个版本共用 `autocode/engine`、`autocode/llm`、`autocode/store`、`autocode/prompts` 四层底座，但各自独立启动、独立数据库、互不影响。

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
- 依赖：pywebview、psutil、pymupdf、python-docx（见 `requirements.txt`；服务器精简版可用 `requirements-server.txt`）。
- 数据层：SQLite；完整版与精简版各自维护 schema。
- 模型：通过 OpenAI 兼容的 chat/completions 接口调用，默认 DeepSeek；推荐模型名 `deepseek-flash`。
- 测试：Python `unittest`。

## 目录结构

```
autocode/
  cli.py          CLI 入口（generate / prepare / ui / ingest-pdf / audit 等子命令）
  desktop/        完整版桌面入口（pywebview + JS 桥，只做路由映射）
  web/            完整版本地 HTTP 服务、业务层 api.py、static/index.html
  app/            完整版流水线：导入切题、spec、参考解、数据、提示、对抗、判题、导出、质量
  engine/         datagen（语法/约束）、runner（编译执行）、sandbox（AST 守卫）、verify（比对/对拍）
  llm/            DeepSeek 客户端、密钥、设置
  prompts/        提示词模板（.md + 插值）
  store/          完整版 SQLite 访问与 schema
  slim2/          精简版：server/api/segment/dataset/case_gen/review/tutor 等 + 独立 schema + static
  tests/          自动化测试
  tools/          分层检查脚本
deploy/           Linux 安装/systemd/Caddy/备份/更新脚本，Windows 打包脚本
examples/         题目示例
data/             运行期数据（数据库、设置、附件；不纳入仓库）
```

## 安装与启动

### Windows 完整版

要求：Windows 10/11（WebView2，Win11 自带）、Python 3.10+。

- 双击 `启动.bat`：首次运行会自动创建 `.venv` 并安装 `requirements.txt`，然后打开桌面窗口。
- 双击 `autoCode-browser.bat`：以网页模式启动，访问 `http://127.0.0.1:8765`。

手动方式：

```bat
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m autocode.desktop
rem 或网页模式
.venv\Scripts\python.exe -m autocode.cli ui --port 8765
```

### 精简版 slim2

- 双击 `启动-精简版.bat`，浏览器打开 `http://127.0.0.1:8767`。
- 管理员账号 `autocode`；首次启动生成的随机密码写在 `data/slim2-initial-password.txt`，登录后请删除该文件。
- 修改管理员密码：`.venv\Scripts\python.exe -m autocode.slim2.passwd`
- 不调模型的自测：`.venv\Scripts\python.exe -m autocode.slim2.selftest`

手动方式：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-server.txt
.venv/bin/python -m autocode.slim2.server
```

## 配置模型

- **完整版**：右上角「设置」填写 API Base、API Key 与模型；设置保存在 `data/settings.json`。也可用环境变量 `DEEPSEEK_API_KEY`、`DEEPSEEK_API_BASE`、`DEEPSEEK_MODEL`；`File/key.txt` 是本地回退。
- **精简版**：右上角「设置」写入 `data/slim2-settings.json`（权限 600）；部署时用 `/etc/autocode/slim2.env` 提供 `DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE` / `DEEPSEEK_MODEL`。
- 推荐模型名为 **`deepseek-flash`**（原生多模态）。`deepseek-chat`、`deepseek-v4-flash` 等旧名已出现路由异常或把输出预算烧空的问题，不建议再用。

## 运行测试

在项目根目录执行：

```bash
python -m unittest discover -s autocode/tests
```

测试会启动子进程编译/执行代码；Windows 与 Linux 均可运行，缺少编译器时相关用例会跳过或失败，服务器建议安装 `gcc`/`g++`。

## 服务器部署（精简版）

`deploy/` 提供 Ubuntu 22.04/24.04 的一键安装与运维脚本：

- `install-linux.sh`：安装到 `/opt/autocode`，注册 `autocode-slim` systemd 服务。
- `Caddyfile`、`logrotate.conf`、`backup.sh`、`autocode-backup.*`：反向代理、日志轮转与备份。
- `slim2.env.example`：对外部署所需环境变量模板。
- `make-package.ps1`：Windows 下打发布包。

默认只监听回环地址。公网部署请按 `使用说明.txt` 配置 HTTPS 反向代理、`ALLOWED_HOSTS`、`TRUST_PROXY`；代码执行目前是 AST 守卫 + 超时，公网环境应再加容器级隔离。

更多操作细节见 [`使用说明.txt`](使用说明.txt)。
