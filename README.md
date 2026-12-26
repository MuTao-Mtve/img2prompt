# 看图反推提示词（img2prompt）

一个 Windows 桌面工具：把参考图反推为可编辑的提示词。使用 **Electron** 做桌面外壳、**Python** 做本地服务；支持云端视觉 API、本机 HTTP 服务与外挂适配器（Hugging Face 视觉模型目录）。

> 本仓库是 **软件本体源代码**。外挂模块的接口协议、manifest schema、最小示例与参考源码见配套仓库 `img2prompt-devkit`。
> 本仓库不包含 Qwen 模型权重/Qwen 外挂成品、测试图片、测试脚本、截图、运行日志或任何 API Key。

## 功能

- **启动页**：选择本机模型或云端 API；「本机模型」下拉列出已安装外挂适配器/本机服务模型，支持「启动时」每次询问/自动本机/自动云端。
- **云端 API**：通义、智谱、硅基流动、DeepSeek、Kimi、火山方舟、OpenAI、**Anthropic（原生 Messages API）**、自定义 OpenAI 兼容接口。
- **本机模型**：
  - `adapters/hf_vision`：登记任意完整 Hugging Face 视觉模型目录（AutoProcessor + AutoModelForImageTextToText，本地离线、不启用 remote code）；
  - Ollama / LM Studio 等本机 OpenAI 兼容服务，以及 GGUF → Ollama 导入；
  - 其它模型可按 `img2prompt-devkit` 中的 protocol 1 自行开发外挂适配器。
- **工作区**：九字段 + 整段提示词编辑、原图正负提示词、快捷参数（思考强度/温度/最大输出）、模型设置、外挂适配器设置、导出、运行状态条。
- **配置与安全**：API Key 用 Windows DPAPI 加密保存；只监听 127.0.0.1 并校验 token/Host/Origin；不把密钥写入日志。
- **元数据**：解析 ComfyUI / A1111 PNG 文本块与图片方向/缩放。

## 目录

```text
img2prompt/
├─ LICENSE                     MIT 许可证
├─ app/                        Python 后端（入口 main.py）
│  ├─ main.py                  --serve / --cli / --verify-model DIR MANIFEST
│  ├─ server.py                本机 HTTP 服务、静态文件、鉴权
│  ├─ adapters.py              protocol 1 外挂管理器（扫描/注册/加载/chat/capabilities/legacy）
│  ├─ config.py                配置、云端预设、DPAPI 读写、旧配置迁移规则接入
│  ├─ llm.py                   OpenAI 兼容 + Anthropic Messages 路由与安全校验
│  ├─ generation.py            模型能力/生成参数校验
│  ├─ analyze.py               图片预处理、字段整理、提示词拼装
│  ├─ modelscan.py             本机服务/环境变量/GGUF 扫描与导入
│  ├─ pngmeta.py               ComfyUI / A1111 元数据解析
│  ├─ keyvault.py              Windows DPAPI 封装
│  └─ model_integrity.py       通用 SHA-256 清单校验
├─ electron/
│  ├─ main.js                  拉起后端、无边框窗口、IPC、导航/权限、日志脱敏
│  └─ preload.js               隔离桥（token、文件/目录选择、窗口控制、导出）
├─ ui/                         原生 HTML/CSS/JS 前端（app.js、style.css、startup.css、index.html）
├─ adapters/
│  ├─ README.md                外挂适配器协议（protocol 1）
│  └─ hf_vision/               Hugging Face 视觉模型目录适配器（参考实现）
├─ assets/icon.ico             Windows 窗口图标
├─ tools/                      Electron 运行时完整性校验与 ACL 脚本
├─ docs/                       使用说明.txt、版本与声明.txt（随便携包分发）
├─ scripts/                    构建发布包脚本（build-release.ps1、zip-release.py、patch-exe.mjs）
├─ package.json / package-lock.json
├─ requirements.txt            本机模型/图片处理依赖（Python 3.12）
└─ 启动.bat                    Windows 开发启动器（需已安装 node_modules）
```

## 环境要求

- Windows 10/11 x64
- Node.js + npm（安装 Electron 45.6.0；见 `package.json`）
- Python 3.12（本机视觉模型适配器需 torch/transformers；见 `requirements.txt`）
  - 开发时 Electron 会优先使用仓库根目录的 `.venv-qwen\Scripts\python.exe`，否则回退 `.venv\Scripts\python.exe`。
  - 轻量环境（无 torch）也能启动界面、分析纯元数据，或走云端 API。
- 若只使用云端 API，无需下载本地模型。

## 从源码运行

```powershell
# 1. 安装 Electron（按锁文件）
npm ci

# 2. Python 环境：轻量后端（可选，若不用本地模型）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install pillow

# 3. 本机视觉模型/推理环境（可选；首次安装较大）
python -m venv .venv-qwen
.\.venv-qwen\Scripts\python.exe -m pip install -r requirements.txt
# CPU-only 环境可按 requirements.txt 注释改用 CPU 版 torch

# 4. 启动（任选其一）
npm start
# 或双击 启动.bat（内部使用 node_modules\electron\dist\electron.exe）
```

后端也可以单独启动/调试：

```powershell
.\.venv-qwen\Scripts\python.exe app\main.py --serve      # 启动本机 HTTP 服务
.\.venv-qwen\Scripts\python.exe app\main.py --cli 图片.png  # 只解析元数据，不调用模型
```

配置与日志会在首次运行/保存时生成在仓库根目录：`config.json`（含你本机的 DPAPI 加密密钥）与 `img2prompt.log`。二者已在 `.gitignore` 中，**不要提交**。

## 本机模型

- **Hugging Face 视觉模型目录**：打开「模型设置 → 本机模型 → 外挂模型适配器」，选择 `hf_vision`，点「选择模型目录…」，选择完整 HF 视觉模型目录（需 `config.json`、权重、tokenizer/processor；不支持 GGUF、扩散模型、LoRA、需 remote code 的模型）；软件会登记并尝试加载。详见 [adapters/hf_vision/README.md](adapters/hf_vision/README.md)。
- **Ollama / LM Studio**：启动服务后在模型设置里重新扫描或手动填写地址与模型名；GGUF 可通过 Ollama 导入。
- **外挂适配器**：协议见 [adapters/README.md](adapters/README.md)；完整开发资料、manifest schema、echo 模板与 hf_vision/qwen35 参考源码在 `img2prompt-devkit` 仓库。Qwen 模型权重不在本仓库或配套 devkit 仓库中。
- 外挂与后端同进程执行本地 Python 代码，**不是沙箱**；只安装可信、审阅过源码的适配器。

## 配置/密钥与隐私

- 真实 `config.json` 不随仓库发布；仓库内没有 `config.json`、`.env` 或任何 API Key。
- API Key 只保存在用户本机 `config.json`，用 Windows DPAPI 按当前用户加密（`dpapi:...`）；换用户/换机器需要重新填写。
- 会话 token 不写日志；日志脱敏并在 2 MB 轮转。
- 云端地址仅允许 http(回环)/https 并校验重定向；模型地址/导入配置/外挂注册有白名单与路径限制。
- 本仓库不包含测试图片（`测试图/`）、测试脚本、截图、运行日志或开发版构建产物。

## 开发与验证

- 代码以可读源码提供：`app/*.py`、`ui/app.js`、`electron/main.js`、`electron/preload.js`、`adapters/hf_vision/adapter.py` 均可直接阅读与修改。
- 修改前端后可用真实 Electron 验证启动页/设置/结果等界面；后端可单独用 `--cli` 或 `--serve` 调试。
- 适配器开发请按 `img2prompt-devkit` 的 protocol 1 文档与检查清单；测试/模型权重请自行准备，不要提交到仓库。
- 本项目不含测试文件与测试数据，仓库不附带自动化测试套件。

## 构建发布包（克隆即构建）

前提：Windows x64、Node.js + npm、Python 3.12（用于创建 `.venv-qwen`）。首次构建需联网下载 Electron 与 Python/torch 依赖（约数 GB，耗时较长）；之后可复用环境。

```powershell
git clone <repo-url> img2prompt
cd img2prompt
npm run build:release
```

`build:release` 等价于 `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1`，流程：

1. 缺 `node_modules\electron` 或 `rcedit` 时自动执行 `npm ci`；
2. 缺 `.venv-qwen` 时自动查找 Python 3.12 创建 venv 并安装 `requirements.txt`；已有 venv 但缺 torch/transformers/Pillow 时自动安装；
3. 复制 Electron 45.6.0 运行时、`app/`、`ui/`、`adapters/hf_vision/`、`assets/`、`docs/` 到 staging；
4. 将基础 Python 与 `.venv-qwen` 的 site-packages 合并为**便携 `runtime/`**；用 `rcedit` 写入 exe 图标/产品名/版本；
5. 生成 UTF-8 文件名的 zip 与 `SHA256SUMS.txt`，保留 staging 目录。

包根目录会保留 Electron 自带的 `LICENSE`（MIT）与 `LICENSES.chromium.html`，项目自身的 MIT 许可证另存为 `LICENSE-IMG2PROMPT`，避免覆盖第三方许可证。

产物（默认在 `dist\`）：

```text
dist\看图反推提示词-1.0.0\            ← 可直接运行的目录（约 5.0 GB）
dist\看图反推提示词-1.0.0.zip         ← 便携发布包（约 3.0 GB）
dist\SHA256SUMS.txt
```

解压 zip、双击 `看图反推提示词.exe` 即可使用，目标机器无需安装 Node.js/Python。构建产物已含 `runtime/` 与 `adapters/hf_vision`，**不含 Qwen 模型/Qwen 外挂**；需要其它模型可按 `img2prompt-devkit` 协议自行安装适配器。

构建选项：

```powershell
# 指定输出目录（相对仓库根或绝对路径）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1 -OutputDir .\dist

# 复用已准备好的 venv/依赖，跳过自动安装（需要 node_modules 已存在）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1 -VenvDir D:\path\.venv-qwen -SkipInstall

# 指定基础 Python / 只暂存不压缩
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1 -PythonBase C:\Python312 -NoZip
```

说明：`requirements.txt` 含 CUDA 版 torch；CPU-only 机器可按其中注释换成 CPU 版轮子后再建 venv。`node_modules/`、`.venv*`、`runtime/`、`dist/`、模型权重与 `config.json` 都已被 `.gitignore` 忽略，不会进入 git。`img2prompt-devkit` 是独立仓库，不会由本构建自动打包；可从配套仓库或 Release 获取。

## 许可

除第三方组件外，本仓库的源代码、文档、配置、示例与资源采用 [MIT 许可证](LICENSE)（Copyright (c) 2026 MuTao）。请阅读 [LICENSE](LICENSE) 全文。

- 第三方组件（Electron、Chromium、PyTorch、Transformers、Pillow 等）按其各自许可分发，见其许可证文件。
- 本软件为本地个人工具，按现状提供；模型输出请自行核对。
