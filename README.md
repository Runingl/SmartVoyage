# SmartVoyage · 智能旅行助手

> 一句话出行需求 → 意图识别 → 任务规划 → 3 个 A2A 专家按依赖协作 → 结构化契约归一 → 汇总回复。
> 一个把**多智能体编排、协议分层、状态契约与降级策略**做完整的**单用户本地演示项目**。

- 技术栈：FastAPI + LangChain + A2A + MCP + MySQL + Milvus + 原生前端（无构建步骤）
- 运行定位：**单用户、本机演示**，默认只监听 `127.0.0.1`
- 相关文档：[审查报告.md](./审查报告.md)（改造前审查）、[简历项目改造说明.md](./简历项目改造说明.md)（本轮改造与简历表述）

> 注意：本项目不是生产级系统。认证、多租户、全链路流式、容器化与压测均未实现，详见[已知限制](#十五已知限制与边界)。

---

## 一、定位与边界

**适合的定位**

| 维度 | 现状 |
| --- | --- |
| 技术跨度 | FastAPI + LangChain + A2A + MCP + MySQL + Milvus + 原生前端 |
| 工程结构 | 主控 Agent / A2A 专家 / MCP 工具三层职责清晰，共享契约层 `agent/contracts.py` |
| 核心难点 | 意图识别 → 任务规划 → 依赖合法性校验 → 分层并行 → 失败跳过下游 → 统一汇总 |
| 可演示闭环 | 7 个进程 + 1 个页面，本地可跑通“问一句 → 出结果 → 看轨迹 → 看记忆” |
| 质量保障 | 116 个离线单元测试；参数校验、错误码、安全响应头、前端 XSS 转义 |

**不适合包装成**

- 生产级 / 企业级 / 高并发 / 高可用系统
- 多租户、带权限体系的产品
- 真实预订与支付平台（下单只扣减演示表余票，不接真实库存与支付）
- 全链路 token 级流式（目前只有景点/行程正文是真流式，票务、天气等专家意图仍是执行完成后的分片回放）

---

## 二、功能特性

- **多意图理解**：一次输入可同时包含天气、火车票、机票、演出票、租车、旅游团、保险、景点推荐等意图。
- **任务规划与依赖执行**：复杂多意图进入规划器，生成带 `step` / `depends_on` 的计划；执行前做合法性校验，
  同层并行、前置失败跳过下游、前置结果摘要注入下游步骤，最后统一汇总。
- **3 个 A2A 专家**：`WeatherQueryAssistant`、`TicketAssistant`、`TripAssistant`，各自通过 MCP 工具访问数据。
- **13 个 MCP 业务工具**：查询与模拟预订分离，模型无法绕过工具编造数据。
- **统一结果契约**：`ExpertResult` 将各层返回状态归一为 `success / no_data / error / input_required` 四态，
  区分“真的没数据”和“数据源故障”。
- **记忆与持久化**：短期对话（10 条）、用户偏好、当前任务上下文、实体历史（20 条）写入 MySQL；
  数据库不可用时降级为内存并继续服务。
- **前端一体化**：FastAPI 直接托管 `static/`，包含欢迎屏、快捷灵感、Markdown 渲染、打字机输出、
  洞察面板（记忆 / 执行轨迹 / 专家与系统）、依赖健康检查；严格兼容 CSP，无外部 CDN。
- **可观测性**：请求级 `X-Request-ID`、耗时日志、最近 100 条执行轨迹（含意图、改写查询、计划、步骤结果）。

---

## 三、系统架构

```text
浏览器（static/ 原生前端，由 FastAPI 托管）
        │  GET /、/api/*、POST /api/chat/stream（SSE 分片）
        ▼
FastAPI API :8080（api/server.py）
   │  请求体 ≤ 64KB、Pydantic 严格校验、CSP 等安全响应头、全局 chat_lock
   ▼
ChatService（agent/service.py，单用户单会话）
   ├─ Intent Agent（LLM：意图识别 + 查询改写 + 追问判断）
   ├─ 路由：单意图 / 独立多意图跳过规划；复杂任务进入 Planning Agent（LLM）
   ├─ 执行器
   │    ├─ react_loop：计划合法性校验 → 按 depends_on 分层并行 → 失败跳过下游
   │    ├─ _call_agent_intent：景点推荐直连 LLM（自动补查目的地天气）
   │    └─ A2A 调用 + 结果总结（LLM）
   ├─ 契约归一：agent/contracts.py（ExpertResult / 状态别名 / 错误码 / 任务解析）
   └─ ConversationMemory（agent/conversation.py）
        ├─ 内存：短期消息 / 偏好 / 当前任务 / 实体历史
        └─ MySQL（连接不可用时降级为内存）

A2A 专家层（python-a2a，Agent Card + Skill）
   ├─ WeatherQueryAssistant :5005 ──► Weather MCP :8002 ──► MySQL 或和风天气 v1
   ├─ TicketAssistant       :5006 ──► Ticket MCP  :8001 ──► MySQL（票务查询 / 演示下单）
   └─ TripAssistant         :5007 ──► Trip MCP    :8003 ──► MySQL + Milvus（旅游团 RAG）
```

### 组件与端口

| 组件 | 启动命令（根目录执行） | 默认地址 | 说明 |
| --- | --- | --- | --- |
| 票务 MCP | `python -m mcp_server.mcp_ticket_server` | `http://127.0.0.1:8001` | 6 个工具：火车票 / 机票 / 演出票查订 |
| 天气 MCP | `python -m mcp_server.mcp_weather_server` | `http://127.0.0.1:8002` | 1 个工具：`query_weather` |
| 行程 MCP | `python -m mcp_server.mcp_trip_server` | `http://127.0.0.1:8003` | 6 个工具：租车 / 旅游团 / 保险查订 |
| 天气 A2A | `python -m a2a_server.weather_server` | `http://127.0.0.1:5005` | `WeatherQueryAssistant` |
| 票务 A2A | `python -m a2a_server.ticket_server` | `http://127.0.0.1:5006` | `TicketAssistant` |
| 行程 A2A | `python -m a2a_server.trip_server` | `http://127.0.0.1:5007` | `TripAssistant` |
| API 服务 | `python -m api.server` | `http://127.0.0.1:8080` | 后端 API + 前端静态页面 |
| MySQL | 外部服务 | `127.0.0.1:3306` | 业务演示数据 + 记忆持久化 |
| Milvus | 外部服务 | `127.0.0.1:19530` | 旅游团语义检索（RAG） |

MCP 服务使用 Streamable HTTP，路径为 `/mcp`，并提供 `GET /tools` 查看已注册工具清单。
A2A 服务通过 Agent Card 暴露技能，主控端懒加载客户端并缓存探测结果。

### 意图与专家映射

| 意图 | 处理方 | 说明 |
| --- | --- | --- |
| `weather` | WeatherQueryAssistant | 指定城市 + 日期范围天气 |
| `flight` / `train` / `concert` / `order` | TicketAssistant | 机票、火车票、演出票查询与演示预订 |
| `car_rental` / `tour_group` / `insurance` / `trip_order` | TripAssistant | 租车、旅游团（Milvus RAG）、保险查询与演示预订 |
| `attraction` | 主控直连 LLM | 景点推荐；自动提取城市并调用天气专家补充天气 |
| `out_of_scope` | 固定话术 / 追问 | 拒答或要求补充信息 |

### MCP 工具清单（13 个）

| MCP 服务 | 工具 |
| --- | --- |
| 票务 | `query_train`、`query_flight`、`query_concert`、`order_train`、`order_flight`、`order_concert` |
| 行程 | `query_car_rental`、`query_tour_group`、`query_insurance`、`order_car_rental`、`order_tour_group`、`order_insurance` |
| 天气 | `query_weather` |

说明：`order_*` 为演示流程（返回提示并扣减演示表余票），不创建真实订单、不接支付。

---

## 四、技术栈

| 层次 | 选型 |
| --- | --- |
| Web 框架 | FastAPI 0.168 + Uvicorn + Pydantic 2（`extra="forbid"` 严格模型） |
| LLM 编排 | LangChain 1.7 / langchain-openai，OpenAI 兼容接口，全程 `ainvoke()` 异步调用 |
| Agent 协议 | python-a2a 0.5.10（A2A Agent Card / Task），MCP 2.4.0（Streamable HTTP） |
| 存储 | MySQL 8.x（业务表 + 记忆表），Milvus（`tour_group` 集合，向量维度默认 1024） |
| Embedding | OpenAI 兼容 Embedding 接口（旅游团 RAG，独立密钥，不可复用 LLM Key） |
| 天气 | `weather_source=db`：MySQL 数据（`utils/spider_weather.py` 定时采集）；`weather_source=api`：和风天气 v1 |
| 前端 | 原生 HTML + CSS + ES Modules（无框架、无构建、无 CDN） |

---

## 五、目录结构

```text
SmartVoyage/
├── api/
│   └── server.py                 # FastAPI 入口：路由、校验、并发锁、执行记录、安全头
├── agent/
│   ├── service.py                # ChatService：意图 → 规划 → 执行 → 汇总
│   ├── prompts.py                # 意图识别 / 规划 / 总结 / 景点推荐提示词
│   ├── conversation.py           # ConversationMemory：内存 + MySQL 持久化
│   ├── contracts.py              # 跨层共享契约：ExpertResult、状态归一、JSON 解析
│   └── registry.py               # A2A Agent 注册表：懒加载、卡片探测缓存
├── a2a_server/
│   ├── weather_server.py         # 天气专家 :5005
│   ├── ticket_server.py          # 票务专家 :5006
│   └── trip_server.py            # 行程专家 :5007
├── mcp_server/
│   ├── mcp_weather_server.py     # 天气 MCP :8002
│   ├── mcp_ticket_server.py      # 票务 MCP :8001
│   └── mcp_trip_server.py        # 行程 MCP :8003（含 Milvus RAG 检索）
├── static/                       # 前端静态资源（由 FastAPI 挂载 /static，首页 /）
│   ├── index.html
│   ├── css/{base,layout,components,panels}.css
│   └── js/{app,api,panels,render,markdown}.js
├── sql/
│   ├── create_all_tables.sql     # 幂等建表（9 张表）
│   ├── insert_dec31_data.sql     # 12 月 31 日北京→成都演示数据（先删后插，注意影响范围）
│   ├── init_tour_group_rag.py    # 旅游团 Embedding + Milvus 集合初始化
│   └── migrations/
│       └── 001_short_term_role.sql  # 旧库 role VARCHAR(10) → VARCHAR(20)
├── utils/
│   ├── spider_weather.py         # 天气定时采集（和风 v1 → 中央气象台 → Open-Meteo）
│   └── format.py                 # JSON 日期序列化工具
├── tests/                        # 74 个离线 unittest（不依赖 MySQL / Milvus / LLM）
│   ├── test_service_helpers.py   # 日期归一、query_to_text、计划校验、失败/无数据信号
│   ├── test_conversation.py      # 记忆裁剪、偏好校验、快照、清库失败保护
│   └── test_contracts.py         # JSON 解析、状态别名、错误码、ExpertResult、消息提取
├── start_all.ps1 / start_all.bat # 一键启动 7 个进程（自动等待就绪、打开浏览器）
├── stop_all.ps1 / stop_all.bat   # 按 PID 停止由启动脚本托管的服务
├── config.py                     # .env 加载与分组件必填校验
├── create_logger.py              # RotatingFileHandler 日志
├── requirements.txt              # 固定版本依赖
├── .env.example                  # 环境变量模板（仅占位符）
├── 审查报告.md                    # 改造前审查记录
└── 简历项目改造说明.md            # 本轮改造清单、验证结果、简历表述
```

---

## 六、环境要求

- 操作系统：Windows（已验证）/ macOS / Linux
- Python：3.12.11（conda 环境 `martvoyagevenv`；`requirements.txt` 已固定全部直接与传递依赖）
- MySQL：8.0.20+（演示数据脚本使用 `INSERT ... VALUES ... AS new` 行别名语法；本机为 MySQL 8.4，字符集 `utf8mb4`）
- Milvus：与 `pymilvus==3.0.7` 兼容的独立服务（默认 `127.0.0.1:19530`）
- Node.js：非运行必需，仅用于前端语法检查（`node --check`）
- 外部凭证：LLM（必填）、Embedding（旅游团 RAG 必填）、和风天气（仅 `weather_source=api` 时需要）

---

## 七、快速开始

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

打开 `.env` 填写真实值。`.env` 已被 `.gitignore` 忽略，**禁止提交**。主要配置项：

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `llm_base_url` / `llm_api_key` / `llm_model_name` | 是 | 无 | 主控服务与 A2A 专家共用的 OpenAI 兼容模型 |
| `llm_enable_thinking` | 否 | 留空 | `false` 关闭隐藏思考（主控与行程正文，单轮快 3~5 倍）；`true` 显式开启；留空时 qwen3 系列自动关闭、其他模型不发该参数。**A2A 专家不读此开关** |
| `SMARTVOYAGE_WRITE_TIMEOUT` | 否 | 70 | 行程正文生成超时（秒）；慢模型下要留足预算 |
| `embedding_base_url` / `embedding_api_key` / `embedding_model` / `embedding_dim` | RAG 需要 | dim=1024 | 旅游团向量检索；密钥独立，不可复用 LLM Key |
| `mysql_host` / `mysql_port` / `mysql_user` / `mysql_password` / `mysql_db` | 是（密码可为空） | 127.0.0.1 / 3306 / root / 空 / travel_rag | 记忆持久化与业务数据 |
| `milvus_host` / `milvus_port` / `tour_group_name` | RAG 需要 | 127.0.0.1 / 19530 / tour_group | 旅游团向量集合 |
| `weather_source` | 否 | `db` | `db`：查 MySQL；`api`：直连和风天气 v1 |
| `weather_api_key` / `weather_api_host` / `weather_timezone` | `api` 模式需要 | — / — / Asia/Shanghai | 和风天气 v1 凭证与域名 |
| `weather_interval_minutes` / `weather_schedule_time` | 否 | 0 / 01:00 | `0` 表示每天按计划时间采集一次 |
| `SMARTVOYAGE_API_HOST` / `SMARTVOYAGE_API_PORT` | 否 | 127.0.0.1 / 8080 | API 监听地址；**不要随意改为 0.0.0.0** |
| `WEATHER_A2A_URL` / `TICKET_A2A_URL` / `TRIP_A2A_URL` | 否 | 127.0.0.1:5005/5006/5007 | 主控调用专家的地址 |
| `*_A2A_BIND_HOST` / `*_A2A_PORT` | 否 | 127.0.0.1 / 5005-5007 | 各 A2A 进程监听地址 |
| `*_MCP_URL` / `*_MCP_BIND_HOST` / `*_MCP_PORT` | 否 | 127.0.0.1:8001-8003 | MCP 工具服务地址与监听 |
| `A2A_LLM_TIMEOUT` / `A2A_LLM_MAX_RETRIES` / `A2A_AGENT_TIMEOUT` / `A2A_CLIENT_TIMEOUT` | 否 | 45 / 1 / 90 / 120 | A2A 超时预算（秒） |
| `A2A_CARD_TIMEOUT` / `A2A_PROBE_TIMEOUT` / `A2A_PROBE_TTL` | 否 | 3 / 2 / 60 | Agent Card 探测 |
| `MCP_READ_TIMEOUT_SECONDS` | 否 | 30 | MCP 工具读取超时 |
| `log_file` | 否 | `logs/app.log` | 日志文件路径 |

配置校验按组件触发：缺少 LLM 配置时主控与 A2A 启动直接报缺失项名称；缺少 Embedding 配置时 RAG 初始化报错。

### 3. 初始化数据库

```powershell
# 建表（幂等，不 DROP 已有表）
mysql -u root -p --default-character-set=utf8mb4 < sql\create_all_tables.sql

# 旧库升级：如果 short_term_messages.role 仍是 VARCHAR(10)，执行幂等迁移
mysql -u root -p --default-character-set=utf8mb4 travel_rag < sql\migrations\001_short_term_role.sql

# 可选：导入 12 月 31 日北京→成都演示数据
mysql -u root -p --default-character-set=utf8mb4 < sql\insert_dec31_data.sql
```

表清单（9 张）：`train_tickets`、`flight_tickets`、`concert_tickets`、`weather_data`、`car_rentals`、
`insurances`、`user_profiles`、`query_history`、`short_term_messages`。

> 注意：`insert_dec31_data.sql` 会先按日期/城市范围 `DELETE` 火车票、机票、演出票、租车、旅游团、天气等数据再重插。
> 仅用于演示库，执行前请确认或备份，不要在含真实数据的库上直接运行。

### 4. 初始化旅游团向量库（可选，仅旅游团 RAG 需要）

确保 Milvus 已启动，且 `.env` 中 Embedding 配置完整：

```powershell
python sql\init_tour_group_rag.py
```

脚本会先调用 Embedding 生成并校验全部向量，成功后才重建 `tour_group` 集合；脚本结尾会执行一次自检检索。
该脚本属于离线初始化工具，会删除并重建集合，不要在生产集合上运行。

### 5. 采集天气数据（`weather_source=db` 时需要）

```powershell
python -m utils.spider_weather --once     # 按新鲜度判断采集一轮后退出
python -m utils.spider_weather            # 采集一轮后常驻定时调度
python -m utils.spider_weather --force    # 忽略新鲜度，强制重新采集
```

数据源优先级：和风天气 v1 → 中央气象台（NMC）→ Open-Meteo。`weather_source=api` 时脚本拒绝启动，
天气查询直接走和风 v1（经纬度入参）。采集城市列表在 `config.py` 的 `weather_cities` 中维护。

### 6. 启动 7 个进程

**一键启动（Windows，推荐）**：双击 `start_all.bat`，或在 PowerShell 中执行 `.\start_all.ps1`。
脚本会按顺序在后台启动 MCP → A2A → API，逐个等待端口或健康检查就绪，自动打开浏览器；
启动日志位于 `logs\startup\`，启动记录写入 `logs\startup\state.json`。

```powershell
.\start_all.ps1                          # 一键启动并打开浏览器
.\start_all.ps1 -NoBrowser               # 不自动打开浏览器
.\start_all.ps1 -Python "C:\path\python.exe"  # 指定 Python 解释器
.\stop_all.ps1                           # 停止脚本启动的全部服务（也可双击 stop_all.bat）
```

脚本会读取 `.env` 中的端口配置；若目标端口已被占用会直接提示并退出，不会误杀已有进程。

**手动启动**：在项目根目录打开 7 个终端（或使用你习惯的进程管理方式），**先启动 MCP，再启动 A2A，最后启动 API**：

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

验证：

```powershell
curl.exe http://127.0.0.1:8080/api/health
curl.exe http://127.0.0.1:8080/api/health/dependencies
```

### 7. 打开前端

浏览器访问 `http://127.0.0.1:8080/`。

页面左侧为功能导航与快捷灵感，主区为欢迎屏与对话，右上角可打开「洞察面板」：
- **记忆**：查看/添加用户偏好、当前任务、最近对话、实体历史；
- **轨迹**：查看最近执行记录及步骤详情；
- **专家**：查看 3 个专家在线状态与运行配置；
- 顶栏「系统就绪 / 依赖降级」可展开 MySQL、Milvus、MCP、A2A 的连通性检查（每 30 秒自动刷新）。

---

## 八、演示脚本

以下问题与 `insert_dec31_data.sql` 的演示数据（12 月 31 日北京→成都）对应，可按顺序演示：

| 步骤 | 示例输入 | 预期现象 |
| --- | --- | --- |
| 1 | `12月31日北京到成都还有高铁票吗？` | 意图 `train` → TicketAssistant → 票务 MCP 查询并总结回复；轨迹可见步骤 |
| 2 | `12月31日北京到成都的航班有哪些？` | 意图 `flight`，展示航班与舱位价格 |
| 3 | `帮我查一下12月31日成都的天气，适合出行吗？` | 意图 `weather` → WeatherQueryAssistant → 天气 MCP |
| 4 | `帮我推荐成都三日游必去的景点` | 意图 `attraction` 直连 LLM，自动提取城市并补充目的地天气 |
| 5 | `12月31日从北京去成都，帮我查高铁票、航班和成都天气` | 多意图；独立意图跳过规划并发执行，再汇总 |
| 6 | `12月31日成都有哪些演唱会？顺便看看租车和旅行保险` | 多意图；可能进入任务规划，轨迹展示计划与依赖步骤 |
| 7 | 打开「洞察面板 → 专家」 | 查看 3 个专家在线状态；离线时可据此排查 MCP/A2A 进程 |
| 8 | 点击「清空记忆」或发送 `清空记忆` | 二次确认后先清 MySQL 再清内存；失败会提示且保留记忆 |

说明：景点推荐、航班/演出等为演示数据，若更换日期或城市可能返回“暂无数据”；此时换回 12 月 31 日或成都相关查询。
前端欢迎屏的快捷灵感是交互示例，具体可用范围以数据库中的演示数据为准。

---

## 九、前端说明

前端为原生静态资源，无打包、无第三方依赖，位于 `static/`：

| 文件 | 职责 |
| --- | --- |
| `static/index.html` | 页面骨架、内联 SVG 图标库、无障碍语义结构 |
| `static/css/base.css` | 设计令牌、重置、按钮与通用组件 |
| `static/css/layout.css` | 应用骨架、侧边栏、顶栏、对话区、输入区、抽屉、弹窗、响应式 |
| `static/css/components.css` | 欢迎屏、能力卡片、消息气泡、Markdown 样式、打字动画 |
| `static/css/panels.css` | 记忆 / 轨迹 / 专家面板、依赖浮层、骨架屏 |
| `static/js/api.js` | 统一 API 封装、错误解析、SSE 流读取与分片回调 |
| `static/js/app.js` | 页面主控制器：对话发送、渲染、复制、重试、清空记忆、初始化 |
| `static/js/panels.js` | 洞察面板：记忆、轨迹、专家与依赖健康 |
| `static/js/render.js` | 面板 HTML 渲染（所有动态值经 `escapeHtml`） |
| `static/js/markdown.js` | 轻量安全 Markdown 渲染（先转义、链接仅允许 `http/https`） |

前端与后端的安全约束保持一致：
- 后端 CSP 为 `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; ...`，
  因此前端**不使用内联脚本、内联样式、外部字体或 CDN**；
- 所有 API 请求走同源相对路径，响应缓存控制为 `no-store`；
- 助手消息、错误信息、Agent 描述等进入 `innerHTML` 前统一转义；
- SSE 接口下发三类事件：`delta`（景点/行程正文的 token 级增量）、`reset`（生成结束后用权威全文覆盖，补上代码生成的天气提示）、`chunk`（无流式正文的意图在结束后分片回放）。前端累加后渲染 Markdown，收到 `[DONE]` 结束。

前端语法检查（不需要启动服务）：

```powershell
foreach ($f in Get-ChildItem static\js\*.js) {
  Get-Content $f.FullName -Raw | node --input-type=module --check
  if ($LASTEXITCODE -eq 0) { "OK $($f.Name)" }
}
```

---

## 十、API 说明

### 约定

- 默认地址：`http://127.0.0.1:8080`
- 成功响应：`{"status": "success", "data": ...}`（`/api/health` 例外，直接返回扁平对象）
- 错误响应：`{"status": "error", "code": "...", "message": "..."}`；校验错误附带 `errors: [{field, message}]`
- 请求体上限：`64 KB`（超过返回 `413 body_too_large`；`Content-Length` 非法返回 `400 invalid_length`）
- 所有响应带 `X-Request-ID`；所有 `/api/*` 响应带 `Cache-Control: no-store`
- 当前**无鉴权**，服务默认只应绑定 `127.0.0.1`

### 接口表

| 方法 | 路径 | 说明 | 关键参数 / 说明 |
| --- | --- | --- | --- |
| GET | `/` | 前端首页 | 返回 `static/index.html`；文件不存在时返回服务信息 |
| GET | `/static/*` | 静态资源 | CSS / JS |
| GET | `/api/health` | 存活检查 | 返回 `status / version / mode / persistent_memory / agents` |
| GET | `/api/config` | 非敏感配置 | 模型名、支持意图、专家卡片、模式声明 |
| GET | `/api/health/dependencies` | 依赖连通性 | 检查 MySQL、Milvus 端口与 MCP / A2A 地址（**仅 TCP 探测**） |
| GET | `/api/agents` | 专家卡片列表 | 3 个 A2A 专家，含在线状态、技能、地址 |
| GET | `/api/agents/tools` | 专家工具清单 | 供提示词/调试读取 |
| POST | `/api/chat` | 非流式对话 | `{"message": "1~4000 字", "conversation_id": "可选，≤100"}` |
| POST | `/api/chat/stream` | SSE 分片对话 | 同上请求体；整轮执行完成后按 24 字符分片下发 |
| GET | `/api/memory` | 记忆摘要 | 最近 5 条短期消息、偏好、当前任务、最近 5 条实体历史 |
| POST | `/api/memory/clear` | 清空记忆 | 先清数据库后清内存；失败返回 `503 memory_clear_failed` 且保留记忆 |
| POST | `/api/memory/profile` | 更新用户偏好 | `{"profile": {"key": "value"}}`，最多 20 项，键 ≤50 字符、值 ≤200 字符 |
| GET | `/api/runs` | 最近执行记录列表 | 进程内最多保留 100 条，按时间倒序 |
| GET | `/api/runs/{run_id}` | 执行详情 | 含用户输入、回复、意图、查询改写、计划、步骤结果、耗时 |

### 错误码

| HTTP | code | 含义 |
| --- | --- | --- |
| 400 | `invalid_length` | `Content-Length` 非法 |
| 413 | `body_too_large` | 请求体超过 64 KB |
| 422 | `validation_error` | Pydantic 校验失败（不回显完整请求体） |
| 422 | `empty_message` | 消息为空 |
| 422 | `invalid_profile` | 偏好为空键、过长或类型错误 |
| 404 | `run_not_found` | 执行记录不存在 |
| 503 | `service_not_ready` | 服务尚未初始化完成 |
| 503 | `memory_clear_failed` | 数据库清空失败，内存记忆被保留 |
| 500 | `internal_error` | 未处理异常（不返回堆栈） |

### 示例

```powershell
# 非流式对话
curl.exe -X POST http://127.0.0.1:8080/api/chat `
  -H "Content-Type: application/json" `
  -d "{\"message\":\"12月31日北京到成都还有高铁票吗？\"}"

# SSE 分片对话（输出形如）
# data: {"chunk": "抱歉，我只能处理天气、票务、租车、旅游团", "run_id": "run_050a21593a82"}
# data: {"chunk": "、保险和景点推荐相关的问题。", "run_id": "run_050a21593a82"}
# data: [DONE]
curl.exe -N -X POST http://127.0.0.1:8080/api/chat/stream `
  -H "Content-Type: application/json" `
  -d "{\"message\":\"你好\"}"

# 记忆与轨迹
curl.exe http://127.0.0.1:8080/api/memory
curl.exe http://127.0.0.1:8080/api/runs
curl.exe http://127.0.0.1:8080/api/runs/run_xxx
```

`POST /api/chat/stream` 的行为分两种：

- **景点/行程正文**：`astream()` 边生成边推 `delta`，首字延迟不再等于全链路耗时（实测纯景点约 2 秒首字）；
  生成结束后再发一次 `reset`，用加了代码级天气提示的权威全文覆盖前端。
- **其它意图**（票务、天气、租车等）：仍要先完整执行并落记忆再按 24 字符切片下发（打字机效果），
  首字延迟约等于该链路的专家耗时（见[已知限制](#十五已知限制与边界)）。

---

## 十一、编排与核心机制

### 主流程（`agent/service.py` 的 `ChatService.chat`）

1. 特殊指令：`clear` / `重置` / `清空记忆` 直接触发清空记忆。
2. 写入用户消息到短期记忆（内存 + MySQL）。
3. 意图识别：LLM 解析 `intents`、`user_queries`、`follow_up_message`；无年份日期会按当前年份补全并校验日历合法性。
4. 分支：
   - `out_of_scope` 或无可识别意图 → 追问话术或范围说明；
   - 存在 `follow_up_message` → 直接返回追问；
   - 单意图或全部为独立查询意图 → 跳过规划，并发执行各意图；
   - 复杂多意图 → 任务规划 → 校验计划 → 分层执行 → 汇总。
5. 写入助手回复并记录执行轨迹。

### 专家调用并发策略（`_agent_lock`）

- 不同意图若路由到**同一个**专家（例如 `train` 与 `flight` 都归 `TicketAssistant`），在该专家上串行执行；
- 路由到**不同**专家时（票务 / 天气 / 行程）仍由 `asyncio.gather` 并行，不会被互相拖慢；
- 原因：一个 A2A 服务进程内部共用同一份 LLM 连接，同一服务并发收任务会显著放大单次 LLM 延迟，
  实测曾出现 `OpenAITimeoutError` 导致其中一路返回“票务处理失败”；
- 配套把 A2A 默认超时预算放宽到 `A2A_LLM_TIMEOUT=45` / `A2A_AGENT_TIMEOUT=90`。

### 计划合法性校验（`_normalize_plan_steps`）

- 计划非空且不超过 8 步；
- 每步为对象，`step` 为正整数且唯一，`intent` 非空；
- `depends_on` 为非负整数，不能依赖自身，必须指向已存在的步骤；
- 依赖链做环检测；
- 校验失败时不执行半截计划，回退为逐意图执行，并在轨迹中记录 `plan_error`。

### 依赖分层执行（`react_loop`）

- 按 `depends_on` 计算层级：同层步骤用 `asyncio.gather` 并行执行；
- 前置步骤失败（超时、服务不可用、无结果等）时，下游步骤标记为跳过而不继续执行；
- 下游步骤会收到直接前置步骤的结果摘要（最长 1500 字符）；
- 多个步骤完成后由 LLM 统一汇总；汇总失败则拼接各步骤原始结果；
- 步骤结果写入轨迹，前端「执行轨迹」可查看。

### 跨层契约（`agent/contracts.py`）

- `ExpertResult` 统一字段：`status / agent / data / message / source / error_code`；
- 状态别名归一：`ok / completed` → `success`，`failed / service_unavailable` → `error`，
  `not_found / empty` → `no_data`，`need_more_info` → `input_required`；
- 带真实 `error_code` 但状态缺失或不可识别时按 `error` 处理；成功码（`200 / 0 / ok` 等）不作为错误码；
- 提供 `TaskState` 映射与多格式消息提取，主控与专家共用，避免“工具报错被当成没数据”和“模型替工具编数值”。

### 状态上限

| 项 | 上限 | 位置 |
| --- | --- | --- |
| 进程内消息 `messages` | 20 条 | `agent/service.py` `MAX_MESSAGES` |
| 字符串历史 `conversation_history` | 8000 字符 | `MAX_HISTORY_CHARS` |
| 单个计划步骤数 | 8 步 | `MAX_PLAN_STEPS` |
| 下游步骤收到的前置结果摘要 | 1500 字符 | `MAX_STEP_CONTEXT_CHARS` |
| 短期对话消息（`ConversationMemory`） | 10 条 | `short_term_limit` |
| 短期对话提示词文本 | 6000 字符 | `get_short_term_text(max_chars=6000)` |
| 实体历史 | 20 条 | `entity_history` |
| 执行轨迹缓存 | 100 条 | `app.state.runs = deque(maxlen=100)` |

### 降级策略

- LLM 超时或异常：返回固定降级话术，不向用户回显内部地址与堆栈；
- A2A 专家不可用：返回“暂时不可用”话术，轨迹中步骤记为失败，下游跳过；
- 数据源故障（MySQL / Milvus / MCP / Embedding）：工具返回统一错误 JSON，契约归一为 `error`，
  与真正的 `no_data` 区分；
- MySQL 持久化不可用：记忆降级为纯内存运行，服务继续可用；`/api/config` 与 `/api/health` 暴露
  `persistent_memory` 标记，`/api/health/dependencies` 显示 MySQL 端口状态。

---

## 十二、记忆与持久化

`ConversationMemory`（`agent/conversation.py`）维护四类状态，并持久化到 MySQL：

| 数据结构 | 内容 | 限制 | MySQL 表 |
| --- | --- | --- | --- |
| `short_term_messages` | 最近对话 | 10 条 | `short_term_messages`（每条消息触发整段删除重插） |
| `user_profile` | 用户偏好键值 | 键 ≤50 字符、值 ≤200 字符 | `user_profiles`（UPSERT） |
| `current_task` | 当前任务类型与查询 | 单任务上下文 | 内存（随过程更新） |
| `entity_history` | 意图与查询历史 | 20 条 | `query_history` |

- 启动时通过连接池尝试恢复记忆，失败只记录日志并降级为内存。
- `clear()` 改为**先清数据库、成功后才清内存**；数据库清理失败时返回 `False` 且保留内存，
  `/api/memory/clear` 对应返回 `503 memory_clear_failed`。
- `get_memory_state()` 仅返回最近 5 条短期消息和最近 5 条实体历史，避免接口泄漏过多上下文。
- `role` 字段已放宽为 `VARCHAR(20)`；旧库需执行 `sql/migrations/001_short_term_role.sql`，
  否则可能出现 `Data too long for column 'role'` 写入失败。

---

## 十三、测试与验证

### 离线单元测试（116 个）

```powershell
python -m unittest discover -s tests -v
```

覆盖范围：日期归一、`query_to_text` 边界、计划校验（空计划 / 重复编号 / 缺失依赖 / 自依赖 / 循环依赖 /
超 8 步 / 非整数编号等）、步骤失败判定、无数据与数据源故障信号、记忆裁剪与字符预算、偏好校验、
快照往返、实体历史上限、清库失败保护、JSON 围栏解析、状态别名归一、错误码过滤、`ExpertResult` 工厂、
任务状态映射、多格式消息提取、天气结构归一（嵌套 / 扁平）、行程天气提示生成与纯景点占位符清理、
专家锁的按事件循环隔离。

### 其他检查

```powershell
# Python 语法编译
python -m compileall -q api agent a2a_server mcp_server utils config.py create_logger.py

# 应用可导入（不启动服务，不加载 LangChain）
python -c "import api.server; print('API_IMPORT_OK')"

# 前端 JS 语法
Get-ChildItem static\js\*.js | ForEach-Object { Get-Content $_.FullName -Raw | node --input-type=module --check }
```

当前结果：74 个单测全部通过；`compileall` 通过；`api.server` 可导入；前端 5 个 JS 模块语法通过；
浏览器冒烟确认首页、洞察面板、专家卡片正常渲染且控制台无报错。

---

## 十四、常见问题排查

| 现象 | 排查方向 |
| --- | --- |
| 启动报“缺少必填配置项” | `.env` 未创建或缺少 LLM / Embedding / MySQL 字段；按提示补齐 |
| 页面右上显示“依赖降级” | 展开浮层查看 MySQL、Milvus、3 个 MCP、3 个 A2A 是否可达；依赖检查只探测 TCP 端口 |
| 专家显示“离线” | 对应 A2A（5005-5007）或 MCP（8001-8003）进程未启动，或 URL/端口与 `.env` 不一致 |
| 对话返回“暂时不可用” | 查看 `logs/app.log`：A2A 调用异常、LLM 超时或 MCP 工具失败 |
| 旅游团查询无结果或报 RAG 错误 | 检查 Milvus 是否启动、`python sql\init_tour_group_rag.py` 是否成功、Embedding 配置是否独立有效 |
| 天气查询提示暂无数据 | `weather_source=db` 时先执行 `python -m utils.spider_weather --once` 并确认城市与日期在库中 |
| 持久化日志出现 `Data too long for column 'role'` | 对旧库执行 `sql/migrations/001_short_term_role.sql` |
| 清空记忆返回 503 | 数据库清理失败，内存记忆被保留；检查 MySQL 连接后重试 |

---

## 十五、已知限制与边界

以下边界来自本轮改造后的真实状态，也是简历表述中应如实说明的部分：

1. **单用户、单会话**：全局 `asyncio.Lock` 串行处理聊天；`conversation_id` 仅为兼容字段，无多用户隔离。
2. **无鉴权、无限流**：记忆、配置、执行轨迹与聊天接口均公开；默认只绑定 `127.0.0.1`，不要暴露到局域网或公网。
3. **SSE 只有部分真流式**：景点/行程正文走 `delta` 真流式；票务、天气等专家意图仍是整轮执行完成后按 24 字符分片回放，首字延迟约等于该链路耗时。
4. **短期记忆覆盖写**：每条消息“删表 + 重插”整段对话，存在写放大；尚未改为增量追加。
5. **下单是演示**：`order_*` 只回显提示并扣减演示表余票，不接支付与真实库存。
6. **强依赖外部模型**：LLM / Embedding 不可用时走固定降级话术或报错，无法离线生成答案。qwen3 系列若开启隐藏思考，单轮会多等十几到几十秒（实测 300 字回答 3.2 s vs 11~38 s），因此主控默认下发 `enable_thinking=false`；A2A 专家反过来必须保留思考，否则会把工具返回的“无数据”编造成虚构天气。
7. **健康检查仅 TCP 探测**：端口开放但协议、鉴权、Schema 异常时仍可能显示可达。
8. **持久化失败对用户不可见**：写入 MySQL 失败只记日志，当前进程内回答仍成功；重启后可能丢失最近的记忆。
9. **演示 SQL 与 RAG 脚本有副作用**：`insert_dec31_data.sql` 按范围先删后插；`init_tour_group_rag.py` 会删除重建集合。
10. **全局锁覆盖过宽**：长聊天请求期间，读取记忆 / 轨迹 / 清空记忆也会等待同一把锁。
11. **未做资源优雅释放**：应用关闭时未显式关闭 LLM 客户端、MySQL 连接池与 Milvus 连接。
12. **天气采集缺少重试 / 限流 / 熔断**：外部站点异常时采集可能长时间等待或失败。
13. **日志可能包含查询上下文**：日志记录了部分专家原始响应与查询文本，未做字段级脱敏。
14. **无容器化、CI、监控、压测**：不提供任何并发或可用性指标；`docs/` 目前为空。
15. **前端无构建与框架**：原生实现，未集成自动化 E2E 测试与国际化。

---

## 十六、后续可做

| 方向 | 说明 |
| --- | --- |
| 多会话隔离 | 记忆按 `conversation_id` 分表/分键，移除全局锁 |
| 鉴权与限流 | Token 鉴权 + 按用户限流，再考虑对外部署 |
| 增量记忆写入 | 改为追加 + 定期归档，消除写放大 |
| 剩余意图真流式 | 把票务/天气等专家结果也改成边生成边推 `delta`，去掉分片回放 |
| 协议级健康检查 | readiness 执行 `SELECT 1`、Milvus `has_collection`、MCP 工具列表、A2A Agent Card 校验 |
| 集成测试与 CI | mock 专家跑 A2A 契约、前端 E2E、依赖漏洞扫描 |
| 部署工程化 | Docker Compose 一键启动 MySQL / Milvus / 7 个进程 |

---

## 十七、简历表述建议

### 项目条目

> **SmartVoyage · 智能旅行助手（个人项目 · 本地演示）**
> FastAPI + LangChain 多智能体旅行助手：一句话出行需求 → 意图识别 → 任务规划 → 3 个 A2A 专家
> （天气/票务/行程）按依赖协作 → 结构化契约归一 → 汇总回复；工具层由 MCP 封装 13 个业务工具，
> 记忆与偏好持久化 MySQL，旅游团检索使用 Milvus 向量库；原生前端提供对话、记忆、执行轨迹与依赖健康视图。

### 三条能扛住追问的要点

1. **编排**：计划执行前做合法性校验（编号唯一、依赖存在、禁自依赖/循环、≤8 步），
   按依赖分层并行，前置失败跳过下游，非法计划回退逐意图执行。
2. **契约**：统一 `ExpertResult`（status / agent / data / message / source / error_code），
   把 `ok / completed / not_found / service_unavailable` 等别名归一为四态，
   解决“工具报错被当成没数据”和“模型替工具编数值”两类典型问题。
3. **质量**：74 个离线单测覆盖计划校验、契约解析、记忆边界；Pydantic 严格校验 +
   64 KB 请求体上限 + CSP 等安全头 + 前端 Markdown 与错误信息统一转义。

### 不要写

- 生产级 / 高并发 / 高可用 / QPS / 压测数据
- 多租户 / 权限体系
- token 级流式
- 真实预订 / 支付
- 真实用户量或请求量

### 被问“边界在哪”时的标准回答

> 它是单用户本地演示项目：并发靠全局锁串行、记忆是单会话语义、SSE 是执行完成后的分片输出、
> 下单只改演示数据。它的价值是把 Agent 编排、协议分层、状态契约和降级策略做完整；
> 要上生产，需要先补多会话隔离、鉴权限流、增量记忆写入和可观测性。

---

## 十八、相关文档

- [审查报告.md](./审查报告.md)：改造前的静态审查记录（问题清单、证据与修复路线图）。
- [简历项目改造说明.md](./简历项目改造说明.md)：本轮改造清单、验证结果、演示边界与简历表述建议。

本轮改造已覆盖审查报告中的主要高风险项：异步链路中同步 LLM / 数据库 I/O 改为 `ainvoke()` 与 `asyncio.to_thread()`、
主对话状态设置上限、计划依赖校验与失败跳过、清空记忆改为先库后内存、角色字段迁移、前端错误分支转义、
补充测试与环境模板。审查报告中的其余项（鉴权、真流式、增量写入、协议级健康检查等）仍保留在[已知限制](#十五已知限制与边界)中，如实对外说明即可。
