# 股票深度研究 Web MVP

这是基于 FinRobot 的单用户研究工具。输入代码或公司名，补充问题，再选择标准或深入研究。首页也可以粘贴代码和多行要求。系统会保存每次研究的独立版本，生成带来源、财务表、收入和行情图、估值假设及局限说明的中文报告。仅供研究，不构成投资建议。

## 用 Docker 启动

在仓库根目录执行，使用 Docker Engine 和 Compose v2 或更新版本：

```sh
cp research/.env.example research/.env  # 首次可选；不要覆盖已有配置
docker compose -f research/compose.yaml up -d --pull always --no-build
docker compose -f research/compose.yaml logs -f
```

`master` 上的相关文件更新时，GitHub Actions 的 `Research image` 工作流会发布 `ghcr.io/svlic/finrobot-research:latest`，也可在 `master` 手动触发。Docker 自动选择 `linux/amd64` 或 `linux/arm64`。重新执行上面的启动命令即可更新。私有镜像需先登录 GHCR。可在 `research/.env` 设置 `RESEARCH_IMAGE` 指向 fork 的镜像或固定版本 `ghcr.io/svlic/finrobot-research:sha-<完整提交哈希>`。

首次发布前或需要运行本地代码时，在仓库根目录执行 `docker compose -f research/compose.yaml up -d --build --pull never`。

在运行机器上打开 `http://127.0.0.1:8787`。端口占用时在 `research/.env` 修改 `RESEARCH_PORT`。远程访问建议用 `ssh -N -L 8787:127.0.0.1:8787 user@server` 转发，再打开本机该地址。Compose 仅绑定回环地址，容器以非 root 用户运行。`docker compose -f research/compose.yaml down` 停止服务并保留 `reports` 数据卷。

**不要把该服务直接暴露到公网或共享局域网。** 当前没有用户鉴权、记录隔离或团队配额，所有能连接服务的人都能读取和删除报告、修改设置、调用已配置的付费模型。外部部署需自行加 HTTPS 和访问控制，限制允许的 Host（环境变量 `RESEARCH_HOSTS`，逗号分隔），并关闭反向代理对 `/api/jobs/*/events` 的响应缓冲。保持一个进程、一个副本。

## 验收两种模式

1. 默认 Mock 不用密钥，不联网。点 NVDA 或 MU，输入“未来三年的增长能否支撑当前估值？”，开始研究。公司样例、数据、假设、分析文案全是虚构测试输入，不会真正回答用户问题。Python 实际执行建模、校验和导出。任务很快时页面直接进入报告，没有人为延时，可点“研究过程”回看每一步或切换工作流。
2. 要做真实研究，点右上角设置，把金融数据源改为 Yahoo，填写模型、Base URL 和 API Key，保存后重新研究。模型必须支持 OpenAI 兼容的 `/chat/completions`、Bearer 认证和 JSON 文本输出。页面提供 OpenAI、DeepSeek、Gemini、OpenRouter、Anthropic 兼容端点和自定义地址预设，请按账号权限更新模型名。各角色可在同一端点上选不同模型。仅 HTTPS 或本机 HTTP；容器里的 localhost 指容器自己。真实模式会向模型服务发送研究要求和相关资料。不要输入敏感信息。
3. 搜索中文别名如“谷歌”时，在多条结果中确认代码。优先覆盖美股，港股如 `00700.HK` 转为 `0700.HK`，未做全市场验证。研究过程中可关闭浏览器，再从历史页打开。报告提供 HTML、Markdown、PDF 和可编辑 DOCX。点击历史版本按公司筛选；复研会预填旧问题，确认后创建新版本。删除只影响选中的研究。

设置写入服务端 SQLite，接口只返回是否配置密钥。`LLM_BASE`、`LLM_MODEL`、`LLM_KEY` 用作首次设置前的环境默认值。保存设置后以数据库为准，修改地址会清除旧密钥。密钥在数据库中为明文（文件权限 0600），请限制数据目录、备份、Docker 管理权限和 `.env` 的访问，勿提交这些文件。需要轮换时在页面更新密钥。

模型的 Token 与费用来自返回的 usage。未返回费用时可设综合单价（美元/百万 Token）；零预算表示不限。非零预算按已知费用检查，达到限额或无法计费时阻止下一次调用，**不是硬性账单上限**。并行在途请求、失败或取消请求仍可能被计费，请同时设置供应商侧限额。标准和深入使用相同数据流程，深入要求更多反证和替代解释，并提高输出上限。语言设置控制模型正文，界面、表头、计算说明始终中文。

## 本地开发和测试

在仓库根目录使用 Python 3.11，建议独立环境，避免与 V0 的同名 `finrobot` 包冲突。以下系统依赖适用于 Debian：

```sh
sudo apt-get update
sudo apt-get install -y python3-venv libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fontconfig fonts-wqy-zenhei
python3 -m venv .venv
. .venv/bin/activate
pip install -r research/requirements.txt
export PYTHONPATH=finrobot_desktop:.
python -m uvicorn research.app:app --host 127.0.0.1 --port 8787
```

非 Docker 启动时直接导出环境变量，不自动读取 `.env`。默认数据目录 `~/.finrobot-research`，可用 `RESEARCH_HOME` 改为专用私有目录。备份时先停止服务，再复制整个数据目录；恢复时替换到空目录并确保仅运行账号可读写。静态前端直接由 FastAPI 提供，不需 Node 或 CDN。

```sh
pip install pytest pypdf ruff
PYTHONPATH=finrobot_desktop:. python -m pytest -q research
ruff check research
```

测试使用临时数据库和离线数据，不调用付费服务。若遇到 `No module named finrobot`，检查工作目录和 `PYTHONPATH`；PDF 中文缺字请检查 `fc-list :lang=zh`。真实模式出现 HTTP 401 或 429 时检查模型权限、额度和并发；若提示输出未通过校验，请选用能遵守结构化输出要求的模型。Yahoo 被限流时可稍后重试，系统不会自动改用虚构样本。

## 架构与数据边界

V1 的 FastAPI 界面通过子进程串联分析、CSV 和报告脚本，活动任务依赖进程内字典。这里沿用浏览器生成研报的交互，不启动 V1 的 OpenAI Agents SDK 或 V2 桌面侧车。借鉴 GeminiStocks 的单框入口、模型配置、历史复研与预期差分析，把密钥移到服务端。原项目许可证、声明和商标政策见仓库根目录。

- `app.py` 保存每次状态变化及中间结果，SSE 先发最新快照再发变化。每次新研究对应一个 UUID。关闭标签不取消任务。服务重启后将中断任务标为失败，用户确认后复用完成的节点，避免自动重复扣费。重试修改当前任务，使用当下设置，要求数据源与原来一致。需要完整保留旧结论或跨交易日更新行情时请新建复研。
- `workflow.py` 用 AsyncIO 调度 13 个有依赖的节点。研究主管负责规划和终审，公司分析师分工研究业务及行业，财务分析师提出增长、税率、WACC 和永续增长假设。可选新闻、同业或共识缺失会标注局限；关键采集或模型失败时不生成完整报告。`analysts.py` 校验字段、引用键、正文数字及参数边界，但不能保证每条推论都得到引用的支持，使用前需核对原始披露。
- `data.py` 通过 `search`、`fetch` 隔离供应商，复用 V2 代码校验、年度报表清洗、新闻解析和部分同业分组。Yahoo 结果缓存五分钟。行情取已收盘日线，财报取年度数据，报告期采用供应商标签；新闻、共识和同业快照各自注明采集时间，未做历史时点回放。暂未直连 SEC、公司公告或全网搜索，不应将年度数据视为最新季度或原始财报。同业滚动倍数和本公司上一财年倍数口径不同。
- `valuation.py` 调用 V2 DCF、敏感性及反向 DCF 算子。采用最新财年比率和五年固定增速，非逐季模型。币种不匹配不反推股价；银行、保险等不套用一般企业 FCFF。`exports.py` 和在线阅读共用同一份报告数据，Markdown 和 Word 用可编辑表格呈现图表数据。导出按需生成，不额外持久化副本。
