# 股票深度研究 Web MVP

这是基于 FinRobot 的单用户研究工具。输入代码或公司名，按需补充问题即可开始研究。首页也可以粘贴代码和多行要求。系统会保存每次研究的独立版本，生成带来源、财务表、收入和行情图、估值假设及局限说明的报告。仅供研究，不构成投资建议。

## 用 Docker 启动

在仓库根目录执行，使用 Docker Engine 和 Compose v2 或更新版本：

```sh
cp research/.env.example research/.env  # 首次可选；不要覆盖已有配置
docker compose -f research/compose.yaml up -d --pull always --no-build
docker compose -f research/compose.yaml logs -f
```

`master` 上的相关文件更新时，GitHub Actions 的 `Research image` 工作流会发布 `ghcr.io/svlic/finrobot-research:latest`，也可在 `master` 手动触发。Docker 自动选择 `linux/amd64` 或 `linux/arm64`。重新执行上面的启动命令即可更新。私有镜像需先登录 GHCR。可在 `research/.env` 设置 `RESEARCH_IMAGE` 指向 fork 的镜像或固定版本 `ghcr.io/svlic/finrobot-research:sha-<完整提交哈希>`。

首次发布前或需要运行本地代码时，在仓库根目录执行 `docker compose -f research/compose.yaml up -d --build --pull never`。

打开 `http://服务器地址:8787/`。Compose 默认在所有网卡发布 HTTP 端口，可在 `research/.env` 修改 `RESEARCH_PORT`。`docker compose -f research/compose.yaml down` 停止服务并保留 `reports` 数据卷。

**所有能连接端口的人都能读写报告、修改设置和调用付费模型。** 用防火墙限制源站端口仅允许反代访问。反代从根路径转发到 HTTP 服务，负责 HTTPS、鉴权、Host 校验和安全响应头。不要缓存 API 或缓冲 `/api/jobs/*/events` 的进度流。保持一个进程、一个副本。

## 配置模型并开始研究

未配置模型时可以搜索证券、查看历史报告，但无法创建或恢复研究。

1. 在右上角设置中填写自定义 OpenAI 兼容接口的 Base URL（如 `https://example.com/v1`）、模型名称和 API Key。所有角色共用该接口和模型，需要 `/responses`、Bearer 认证、原生 `web_search` 和 JSON 文本输出。仅兼容 `/chat/completions` 的接口不能运行。支持 HTTP 和 HTTPS；HTTP 会明文发送密钥和研究资料，容器里的 localhost 指容器自己。
2. 搜索中文别名如“谷歌”时，在多条结果中确认代码。优先覆盖美股，港股如 `00700.HK` 转为 `0700.HK`，未做全市场验证。研究过程中可关闭浏览器，再从历史页打开。报告提供 HTML、Markdown、PDF 和可编辑 DOCX。点击历史版本按公司筛选；复研会预填旧问题，确认后创建新版本。删除只影响选中的研究。

设置写入服务端 SQLite，接口只返回是否配置密钥。`LLM_BASE`、`LLM_MODEL`、`LLM_KEY` 用作首次设置前的环境默认值。保存设置后以数据库为准，修改地址会清除旧密钥。密钥在数据库中为明文（文件权限 0600），请限制数据目录、备份、Docker 管理权限和 `.env` 的访问，勿提交这些文件。需要轮换时在页面更新密钥。

配置密钥后，研究要求和公开材料会发送给模型。请勿输入隐私信息。保存设置不产生模型调用。规划、业务、行业、财务和终审各自发起原生联网研究，再由同一模型将笔记整理为报告字段。完整研究至少请求模型 10 次，拆解、追问、工具调用和重试可能另行计费。单次请求时限默认 300 秒，既有设置沿用原值。每轮联网和整理各自计时，不再共享整步倒计时。

每轮只提供 `web_search`，要求调用工具并允许实时访问外网。模型自行选择检索语言、方向和来源，可在单轮内多次调用工具，也可提出最多两个后续问题。原角色逐项核查，保存新增笔记、引用、待办和已校验的结论。“研究过程”展示实际子任务、恢复记录及接口返回的查询和引用。调用次数不等于独立来源数。

## 超时与断点续跑

每个分析节点最多安排 6 个联网任务（含被拆解的父项），最多拆两层，累计最多尝试 12 次生成请求，包含自动重试及手动续跑，不含查询原请求。单次请求内部的工具调用数和实际费用由供应商决定。连接故障、限流等按设置退避重试。同步读取空闲超过时限的 90%、执行到期、网关超时或明确的上下文/输出超限时，系统会尝试缩小核查范围或分组整理字段。拆解与原请求重试分别计数，重试次数设为零仍允许拆解。

服务重启后，在历史记录中打开任务，确认后点击「恢复研究」。保持原数据快照继续，主动刷新部分完成的数据则重算相关下游。旧版没有保存的轮次笔记无法补回。切换供应商前请注意，恢复时会把已有材料发给当前配置的模型。

- 默认同步模式使用 `store: false`。应用只能复用已返回且通过校验的内容。断网或超时不代表供应商已停止计算，未拿到响应 ID 时无法保证不重复计费。
- 若供应商支持 Responses 后台生成和按 ID 查询，可在设置中启用后台生成。此时发送 `background: true, store: true`，供应商会保存数据。取得 ID 后立即落盘，轮询中断时只查询原请求，需保持原地址、模型和有效授权。失败或过期后需手动确认再生成。取消本地任务不会撤销供应商的后台计算。

**若接口拒绝请求、没有已完成的 `web_search_call` 或缺少有效的 `url_citation`，研究失败，不生成报告。** 不使用独立搜索服务，不退回离线推测。点击正文编号可查看对应网页，导出报告末尾列出所引网址。只应使用可信模型服务，应用无法独立证明服务商实际访问了页面，也无法保证引用足以支持推论。

升级后，历史模拟报告仍可查看和导出，未完成的模拟任务无法恢复。新研究会使用已配置的模型。旧的偏好和预算不再生效。模型服务商仍可能收费。

## 本地开发和测试

在仓库根目录使用 Python 3.11。以下系统依赖适用于 Debian：

```sh
sudo apt-get update
sudo apt-get install -y python3-venv libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fontconfig fonts-wqy-zenhei
python3 -m venv .venv
. .venv/bin/activate
pip install -r research/requirements.txt
python -m uvicorn research.app:app --host 0.0.0.0 --port 8787
```

非 Docker 启动时直接导出环境变量，不自动读取 `.env`。默认数据目录 `~/.finrobot-research`，可用 `RESEARCH_HOME` 改为专用私有目录。备份时先停止服务，再复制整个数据目录；恢复时替换到空目录并确保仅运行账号可读写。静态前端直接由 FastAPI 提供，不需 Node 或 CDN。

```sh
pip install pytest pypdf ruff
python -m pytest -q research
ruff check research
```

测试使用临时数据库和离线数据，不调用付费服务。PDF 中文缺字请检查 `fc-list :lang=zh`。出现 HTTP 401 或 429 时检查模型权限、额度和并发；若提示输出未通过校验，请选用能遵守结构化输出要求的模型。Yahoo 被限流时可稍后重试，系统不会自动改用虚构样本。

## 架构与数据边界

`research/` 包含整个应用。股票代码校验、财报清洗、同业分组和估值算法改编自 FinRobot V2。原项目许可证、声明和商标政策见仓库根目录。

- `app.py` 保存每次状态变化及中间结果，SSE 先发最新快照再发变化。每次新研究对应一个 UUID。关闭标签不取消任务。重试修改当前任务，需要完整保留旧结论或跨交易日更新行情时请新建复研。
- `workflow.py` 调度 12 个节点。主管共享背景和开放问题，业务、行业、财务分支互不读取彼此的结论，终审汇总各方结论和估值后独立查证。旧版报告仍可阅读，恢复含旧 `news` 节点的任务会重新执行全部步骤。
- `analysts.py` 校验字段、引用编号及估值参数边界。每个研究节点必须引用本节点的联网来源。正文允许列出日期和数字，程序只复算估值，使用前需核对原始披露。
- `data.py` 直接读取 Yahoo Finance，结果缓存五分钟。行情取已收盘日线，财报取年度数据，报告期采用供应商标签；同业或共识缺失会标注局限。未做历史时点回放。结构化接口未直连 SEC 或公司公告，不应将年度数据视为最新季度或原始财报。同业滚动倍数和本公司上一财年倍数口径不同。
- `valuation.py` 生成财务表，基准估值、情景分析、敏感性分析和反向求解共用 `dcf.py` 的五年固定增速模型。采用最新财年比率，非逐季模型。币种不匹配不反推股价；银行、保险等不套用一般企业 FCFF。`exports.py` 和在线阅读共用同一份报告数据，Markdown 和 Word 用可编辑表格呈现图表数据。导出按需生成，不额外持久化副本。
