# SmartVoyage · 智能旅行助手

[![CI](https://github.com/Runingl/SmartVoyage/actions/workflows/ci.yml/badge.svg)](https://github.com/Runingl/SmartVoyage/actions/workflows/ci.yml)

> 一句话出行需求 → 意图识别 → 任务规划 → 3 个 A2A 专家按依赖协作 → 结构化契约归一 → 汇总回复。
> 一个把**多智能体编排、协议分层、状态契约与降级策略**做完整的**单用户本地演示项目**。

- 技术栈：FastAPI + LangChain + A2A + MCP + MySQL + Milvus + 原生前端（无构建步骤）
- 部署方式：Windows 一键脚本 / 手动启动 7 个进程 / Docker Compose 单容器

***

## 一、页面预览

欢迎页：自然语言入口、快捷灵感与四大能力卡片。

![欢迎页](image/image01.png)

多专家协作对话：一次提问同时汇总高铁票、演出票与旅游团结果。

![多专家协作对话](image/image02.png)

## 二、技术亮点

- **协议分层架构**：3 个 MCP 工具服务（13 个工具）+ 3 个 A2A 专家 + 1 个 API，共 7 个进程解耦部署，注册表懒加载并缓存探测结果。
- **依赖感知编排**：意图识别与日期归一后，独立查询并发调度，多意图有依赖时生成计划分层执行；计划最多 8 步，解析失败自动回退。
- **契约化输出与降级**：专家结果统一为 `ExpertResult` 四态契约；天气支持三数据源降级，Milvus 不可用仅影响旅游团 RAG。
- **分层记忆与安全前端**：短期记忆保留最近 10 条并持久化 MySQL，主流程上下文再按 20 条 / 8000 字符裁剪；清空时先清数据库，失败保留原状态；SSE 流式对话（部分正文 token 级输出，其余分片回放），原生前端零构建并严格符合 CSP。
- **工程质量**：116 个离线单测 + GitHub Actions CI；一键启动脚本支持端口检查与失败回滚；Docker 单容器由 supervisord 托管。

## 三、演示流程

```mermaid
flowchart LR
    A[用户提问] --> B[意图识别与日期归一]
    B --> C{复杂度判断}
    C -->|单意图 / 独立查询| D[并发调度专家]
    C -->|多意图且有依赖| E[任务规划 + 依赖校验]
    E --> F[按依赖分层执行]
    D --> G[票务 / 天气 / 行程专家]
    F --> G
    G --> H[MCP 工具层 13 个工具]
    H --> I[(MySQL / Milvus / 天气数据源)]
    G --> J[ExpertResult 契约归一]
    J --> K[汇总回复 + 执行轨迹]
```

推荐按以下顺序体验（数据均对应 `insert_dec31_data.sql` 预置的 **2026-12-31 北京→成都** 场景）：

| 步骤 | 示例输入 | 预期现象 |
| --- | --- | --- |
| 1 | 帮我查 2026-12-31 北京到成都的高铁二等座，有哪些车次、价格和余票？ | 票务专家返回 G351 / G349 / G89 / G557 / G327（二等座 796 元）与 D19（二等座 623 元）及余票 |
| 2 | 帮我查 2026-12-31 北京到成都的高铁二等座，查 2026-12-31 薛之谦成都演唱会的门票，再推荐一个 2026-12-31 成都出发的旅游团（成都美食 3 日游或九寨沟 5 日游）。 | 多意图调度，依次返回【火车票】【演出票】【旅游团】三段结果（对应上方截图） |
| 3 | 我 2026-12-31 从北京飞成都，帮我看下当天的机票和成都天气，再推荐几个成都景点。 | 返回 CA4116 / MU5448 / CZ6181 等航班、成都天气与景点推荐 |
| 4 | 我想 12 月 31 日在成都租一辆自动挡 SUV，哪个平台更便宜？再推荐一份 7 天旅行保险。 | 返回租车报价（如长安 CS75 Plus 278 元/天）与保险方案（如平安综合保障 88 元） |
| 5 | 打开左侧「我的偏好 / 咨询记录 / 服务能力」或右上角「旅行档案」 | 查看偏好画像、历史执行轨迹与步骤详情、3 个专家的在线状态 |
| 6 | 点击「清空记忆」或直接发送 `清空记忆` | 二次确认后先清 MySQL 再清内存；失败时保留记忆并提示 |

> 演示数据仅覆盖 12 月 31 日北京→成都的票务与成都的演出、租车、天气、旅游团。询问北京→上海高铁或未给城市/日期的演出时，会得到“暂无匹配 / 请补充信息”的降级回复，这是预期行为。

## 四、项目结构

```text
SmartVoyage/
├── api/
│   └── server.py                 # FastAPI 入口：路由、校验、安全头、执行记录
├── agent/
│   ├── service.py                # ChatService：意图 → 规划 → 执行 → 汇总
│   ├── prompts.py                # 意图识别 / 规划 / 总结 / 景点推荐提示词
│   ├── conversation.py           # ConversationMemory：内存 + MySQL 持久化
│   ├── contracts.py              # 共享契约：ExpertResult、状态归一、JSON 解析
│   └── registry.py               # A2A Agent 注册表：懒加载、卡片探测缓存
├── a2a_server/
│   ├── weather_server.py         # 天气专家 :5005
│   ├── ticket_server.py          # 票务专家 :5006
│   └── trip_server.py            # 行程专家 :5007
├── mcp_server/
│   ├── mcp_weather_server.py     # 天气 MCP :8002
│   ├── mcp_ticket_server.py      # 票务 MCP :8001
│   └── mcp_trip_server.py        # 行程 MCP :8003（含 Milvus RAG 检索）
├── static/                       # 前端静态资源（FastAPI 挂载 /static，首页 /）
│   ├── index.html
│   ├── css/{base,layout,components,panels}.css
│   └── js/{app,api,panels,render,markdown}.js
├── sql/
│   ├── create_all_tables.sql     # 幂等建表（9 张表）
│   ├── insert_dec31_data.sql     # 12 月 31 日北京→成都演示数据（先删后插）
│   ├── init_tour_group_rag.py    # 旅游团 Embedding + Milvus 集合初始化
│   └── migrations/001_short_term_role.sql
├── utils/
│   ├── spider_weather.py         # 天气采集（和风 → NMC → Open-Meteo）
│   └── format.py                 # 日期序列化工具
├── tests/                        # 116 个离线 unittest
├── .github/workflows/ci.yml      # GitHub Actions：编译检查 + 116 个单测
├── image/                        # README 页面截图
├── docs/                         # 审查基线等文档
├── start_all.ps1 / start_all.bat # 一键启动 7 个进程
├── stop_all.ps1 / stop_all.bat   # 按 PID 停止脚本托管的服务
├── Dockerfile / supervisord.conf # 单容器镜像与 7 进程托管
├── docker-compose.yml            # 单服务编排（健康检查、日志卷）
├── .dockerignore
├── config.py                     # .env 加载与分组件必填校验
├── create_logger.py              # 轮转日志
├── requirements.txt              # 固定版本依赖
└── .env.example                  # 环境变量模板（仅占位符）
```

## 五、快速开始

**环境要求**

- 操作系统：Windows（一键脚本已验证）/ macOS / Linux（可手动或 Docker 启动）
- Python：3.12（`requirements.txt` 已固定版本）
- MySQL：8.0.20+（演示数据脚本使用 `INSERT ... AS new` 行别名语法）
- Milvus：与 `pymilvus` 兼容的独立服务（仅旅游团 RAG 需要）
- Node.js：非运行必需，仅用于前端语法检查
- 外部凭证：LLM（必填）、Embedding（RAG 必填）、和风天气（仅 `weather_source=api` 时）

### 1. 安装依赖

```powershell
# 在项目根目录执行；Python 3.12 环境
pip install -r requirements.txt
```

### 2. 配置环境变量

```powershell
copy .env.example .env      # Windows
# cp .env.example .env      # macOS / Linux
```

打开 `.env` 填写真实值。`.env` 已被 `.gitignore` 忽略，**禁止提交**。完整变量及逐项说明见 [`.env.example`](.env.example)。

### 3. 初始化数据库

```powershell
# 建表（幂等，不 DROP 已有表；共 9 张表）
mysql -u root -p --default-character-set=utf8mb4 < sql\create_all_tables.sql

# 旧库升级：如果 short_term_messages.role 仍是 VARCHAR(10)，执行幂等迁移
mysql -u root -p --default-character-set=utf8mb4 travel_rag < sql\migrations\001_short_term_role.sql

# 导入 2026-12-31 北京→成都演示数据
mysql -u root -p --default-character-set=utf8mb4 < sql\insert_dec31_data.sql
```

表清单：`train_tickets`、`flight_tickets`、`concert_tickets`、`weather_data`、`car_rentals`、`insurances`、`user_profiles`、`query_history`、`short_term_messages`。

> 注意：`insert_dec31_data.sql` 会先按日期/城市范围 DELETE 火车票、机票、演出票、租车、天气等演示数据再重插，仅用于演示库；不要在含真实数据的库上直接运行。

### 4. 初始化旅游团向量库（可选，仅旅游团 RAG 需要）

确保 Milvus 已启动且 `.env` 中 Embedding 配置完整：

```powershell
python sql\init_tour_group_rag.py
```

脚本先调用 Embedding 生成并校验全部向量，成功后才重建 `tour_group` 集合，结尾执行一次自检检索。该脚本会删除并重建集合，不要在生产集合上运行。

### 5. 采集天气数据（`weather_source=db` 时需要）

```powershell
python -m utils.spider_weather --once     # 按新鲜度判断采集一轮后退出
python -m utils.spider_weather            # 采集一轮后常驻定时调度
python -m utils.spider_weather --force    # 忽略新鲜度，强制重新采集
```

数据源优先级：和风天气 v1 → 中央气象台（NMC）→ Open-Meteo。`weather_source=api` 时脚本拒绝启动，天气查询直接走和风 v1。采集城市列表在 `config.py` 的 `weather_cities` 中维护。

### 6. 启动服务

**方式 A：Windows 一键启动（推荐）**

双击 `start_all.bat`，或在项目根目录执行：

```powershell
.\start_all.ps1                               # 启动 7 个进程并自动打开浏览器
.\start_all.ps1 -NoBrowser                    # 不自动打开浏览器
.\start_all.ps1 -Python "C:\path\python.exe"  # 指定 Python 解释器
.\start_all.ps1 -TimeoutSeconds 90            # 调整单服务就绪等待时间
.\stop_all.ps1                                # 停止脚本托管的全部服务（或双击 stop_all.bat）
```

脚本按 MCP → A2A → API 顺序在后台隐藏启动，逐个等待端口或 `/api/health` 就绪；日志在 `logs\startup\`，状态写入 `logs\startup\state.json`。目标端口已被占用时会直接提示并退出，不会误杀已有进程；任一服务启动失败会自动回滚本次已启动的进程。

**方式 B：手动启动 7 个进程**

在项目根目录打开 7 个终端，**先 MCP，再 A2A，最后 API**：

```powershell
# 终端 1-3：MCP 工具层
python -m mcp_server.mcp_ticket_server     # :8001
python -m mcp_server.mcp_weather_server    # :8002
python -m mcp_server.mcp_trip_server       # :8003

# 终端 4-6：A2A 专家层
python -m a2a_server.weather_server        # :5005
python -m a2a_server.ticket_server         # :5006
python -m a2a_server.trip_server           # :5007

# 终端 7：API + 前端
python -m api.server                       # :8080
```

**方式 C：Docker Compose（单容器托管 7 个进程）**

```powershell
docker compose up -d --build
docker compose ps
docker compose logs -f app
docker compose down
```

说明：
- `.env` 通过 `env_file` 在运行时注入，不打进镜像；compose 额外覆盖 `SMARTVOYAGE_API_HOST=0.0.0.0`、`mysql_host=host.docker.internal`、`milvus_host=host.docker.internal`
- 宿主机 MySQL / Milvus 需允许来自 Docker 的连接（不能只监听 `127.0.0.1`）
- 若本机 8080 被占用，先停止本机服务，或把 `docker-compose.yml` 的端口映射改为 `"18080:8080"`
- 若构建时拉取 `python:3.12-slim` 超时，可先配置 Docker 镜像源或代理后重试
- 访问大模型需要走本机代理时，追加环境变量 `HTTP_PROXY` / `HTTPS_PROXY=http://host.docker.internal:7897` 与 `NO_PROXY=127.0.0.1,localhost`
- 也可直接 `docker build -t smartvoyage:latest .` 后 `docker run`，详见 `Dockerfile`

### 7. 验证并打开前端

```powershell
curl.exe http://127.0.0.1:8080/api/health
curl.exe http://127.0.0.1:8080/api/health/dependencies
```

浏览器访问 `http://127.0.0.1:8080/`。页面包含：

- **旅行对话**：欢迎屏、快捷灵感、流式对话、复制、重试、清空记忆
- **我的偏好**：查看/补充偏好画像、当前任务、最近对话与实体历史
- **咨询记录**：历史执行记录与每一步的耗时、状态、计划
- **服务能力**：3 个专家在线状态与系统配置
- **旅行档案**：右上角抽屉，聚合偏好 / 咨询记录 / 服务能力三个页签
- 左下角显示助手在线状态；依赖连通性可通过 `/api/health/dependencies` 查看

前端语法检查（无需启动服务）：

```powershell
foreach ($f in Get-ChildItem static\js\*.js) {
  Get-Content $f.FullName -Raw | node --input-type=module --check
  if ($LASTEXITCODE -eq 0) { "OK $($f.Name)" }
}
```

### 8. 测试与 CI

本地运行离线单元测试（不依赖 MySQL、Milvus 与外部模型）：

```powershell
python -m unittest discover -s tests -v
```

GitHub Actions 工作流 [`.github/workflows/ci.yml`](.github/workflows/ci.yml) 会在向 `main` 推送或提交 Pull Request 时自动执行：安装 Python 3.12 与 `requirements.txt` 依赖 → `compileall` 编译检查 → 运行全部 116 个单测。运行结果可在仓库 Actions 页面或顶部 CI 徽章查看。

## 六、已知限制与后续方向

**已知限制**

- 单用户本地演示：无鉴权、无多租户、无速率限制，默认只能绑定 `127.0.0.1`
- 并发能力有限：编排链路有锁与同一专家串行策略，不适合压测或生产并发
- 流式并非全链路：仅景点/行程正文 token 级推送，票务/天气等专家意图在完整执行后分片回放
- 演示数据固定：票务、演出、租车、天气、旅游团均为 2026-12-31 北京/成都场景，其他时间地点会返回无数据或追问
- 下单与支付是演示：`order_*` 只扣减演示表库存，不产生真实订单
- 记忆语义简化：短期记忆单会话共享，执行轨迹仅保存在进程内存
- 旅游团检索依赖 Milvus：集合未初始化或服务不可用时，RAG 相关请求降级
- 容器方案是单容器 + supervisord：非生产集群、无健康自愈编排与持久化外部依赖编排

**后续方向**

- 增加鉴权、会话隔离与接口限流
- 将专家意图也改为真正的 token 级流式输出
- 记忆增量写入与执行轨迹持久化
- 补充集成测试 / 端到端测试
- 增加结构化日志、指标与链路追踪
- 将 MySQL、Milvus 与应用一起编排为完整 compose，并补充健康检查与备份脚本

## 七、许可证

本项目基于 [MIT License](LICENSE) 开源。
