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

## 验收两种模式

1. 未配置密钥时仅提供离线演示。点 NVDA 或 MU 即可试用。公司样例、数据、假设、分析文案全是虚构测试输入，不会真正回答用户问题。Python 实际执行建模、校验和导出。可点“研究过程”回看每一步或切换工作流。
2. 要做真实研究，在右上角设置中填写自定义 OpenAI 兼容接口的 Base URL（如 `https://example.com/v1`）、模型名称和 API Key。所有角色共用该接口和模型，旧配置中的提供商和分角色模型不再生效。分析需要 `/chat/completions`、Bearer 认证和 JSON 文本输出。支持 HTTP 和 HTTPS；HTTP 会明文发送密钥和研究资料，容器里的 localhost 指容器自己。
3. 搜索中文别名如“谷歌”时，在多条结果中确认代码。优先覆盖美股，港股如 `00700.HK` 转为 `0700.HK`，未做全市场验证。研究过程中可关闭浏览器，再从历史页打开。报告提供 HTML、Markdown、PDF 和可编辑 DOCX。点击历史版本按公司筛选；复研会预填旧问题，确认后创建新版本。删除只影响选中的研究。

设置写入服务端 SQLite，接口只返回是否配置密钥。`LLM_BASE`、`LLM_MODEL`、`LLM_KEY` 用作首次设置前的环境默认值。保存设置后以数据库为准，修改地址会清除旧密钥。密钥在数据库中为明文（文件权限 0600），请限制数据目录、备份、Docker 管理权限和 `.env` 的访问，勿提交这些文件。需要轮换时在页面更新密钥。

配置密钥后，研究要求和公开材料会发送给模型。模型根据问题决定分析语言和详略，正文默认简体中文。每次真实研究都请研究主管模型用自带的联网搜索核查资料，搜索词和检索过程由模型服务处理。报告列出 API 返回的网页引用。若接口不支持或未返回可核验的引用，报告会标明局限，不会转用独立搜索引擎。

联网搜索要求同一接口支持 `/responses` 的 `web_search` 工具和 `url_citation` 引用。Yahoo Finance 仍提供用于计算的结构化财报与行情。

升级后，已保存密钥的实例会直接进行真实研究，即使原先选了 Mock。旧的偏好和预算不再生效。模型服务商仍可能收费。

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
ruff check research finrobot
```

测试使用临时数据库和离线数据，不调用付费服务。若遇到 `No module named finrobot`，检查工作目录和 `PYTHONPATH`；PDF 中文缺字请检查 `fc-list :lang=zh`。真实模式出现 HTTP 401 或 429 时检查模型权限、额度和并发；若提示输出未通过校验，请选用能遵守结构化输出要求的模型。Yahoo 被限流时可稍后重试，系统不会自动改用虚构样本。

## 架构与数据边界

`research/` 包含网页、FastAPI 服务和研究流程，`finrobot/` 保留来自 FinRobot V2 的金融数据和估值模块。原项目许可证、声明和商标政策见仓库根目录。

- `app.py` 保存每次状态变化及中间结果，SSE 先发最新快照再发变化。每次新研究对应一个 UUID。关闭标签不取消任务。服务重启后将中断任务标为失败，用户确认后复用完成的节点，避免自动重复扣费。重试修改当前任务，使用当下设置，要求数据源与原来一致。需要完整保留旧结论或跨交易日更新行情时请新建复研。
- `workflow.py` 用 AsyncIO 调度 13 个有依赖的节点。研究主管负责规划和终审，公司分析师分工研究业务及行业，财务分析师提出增长、税率、WACC 和永续增长假设。网页检索失败、同业或共识缺失会标注局限；关键采集或模型失败时不生成完整报告。`analysts.py` 校验字段、引用键、正文数字及参数边界，但不能保证每条推论都得到引用的支持，使用前需核对原始披露。
- `data.py` 复用 V2 代码校验、年度报表清洗和部分同业分组。Yahoo 结果缓存五分钟。行情取已收盘日线，财报取年度数据，报告期采用供应商标签；网页摘要、共识和同业快照各自注明采集时间，未做历史时点回放。暂未直连 SEC 或公司公告，不应将年度数据视为最新季度或原始财报。同业滚动倍数和本公司上一财年倍数口径不同。
- `valuation.py` 调用 V2 DCF、敏感性及反向 DCF 算子。采用最新财年比率和五年固定增速，非逐季模型。币种不匹配不反推股价；银行、保险等不套用一般企业 FCFF。`exports.py` 和在线阅读共用同一份报告数据，Markdown 和 Word 用可编辑表格呈现图表数据。导出按需生成，不额外持久化副本。
