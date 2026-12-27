"""
需求：定义SmartVoyage项目中使用的各种提示模板，用于不同场景的对话处理

什么是 Prompt Template（提示模板）？
    提示模板是一种可复用的文本模板，其中包含固定内容和可变变量（用 {变量名} 表示）。
    例如：模板 "你好，{name}！" 在填入 name="张三" 后会变成 "你好，张三！"。

为什么使用模板类管理？
    1. 集中管理：所有 prompt 定义在同一个文件中，方便查找和修改
    2. 可复用：同一个模板可以被多处调用
    3. 参数化：通过变量注入不同上下文，避免字符串拼接

本项目中的 Prompt 分类：
    1. 意图识别类：intent_prompt —— 识别用户想做什么
    2. 结果总结类：summarize_weather_prompt、summarize_ticket_prompt —— 将原始数据转化为友好回复
    3. 内容生成类：attraction_prompt —— 直接生成景点推荐
    4. 任务规划类：planning_prompt —— 判断任务复杂度并生成执行计划（Planning + ReAct 架构）
    5. ReAct推理类：react_prompt、react_summary_prompt —— 逐步推理和最终汇总
"""

from langchain_core.prompts import ChatPromptTemplate  # LangChain 的聊天提示模板类


class SmartVoyagePrompts:
    """
    SmartVoyage 提示模板管理类

    这个类定义了系统中所有用到的 Prompt 模板，每个模板都是一个静态方法，
    返回一个 ChatPromptTemplate 对象。

    使用方式：
        prompt = SmartVoyagePrompts.intent_prompt()  # 获取意图识别模板
        chain = prompt | llm                         # 组装成处理链
        result = chain.invoke({"query": "北京天气"})  # 调用并传入变量
    """

    # ==================== 意图识别 ====================

    @staticmethod
    def intent_prompt():
        """
        意图识别提示模板 —— 让大模型分析用户输入，判断用户想做什么

        输入变量：
            - user_profile: 用户偏好（如"二等座"、"经济舱"）
            - task_context: 当前任务上下文（如之前查过什么）
            - conversation_history: 对话历史（最近几轮对话）
            - query: 用户本次输入

        输出格式（JSON）：
            {
                "intents": ["weather", "flight"],           # 识别到的意图列表
                "user_queries": {"weather": "...", ...},    # 改写后的查询（可能结合历史补充信息）
                "follow_up_message": ""                     # 追问消息（意图不明确时使用）
            }

        支持的意图类型：
            weather / flight / train / concert / order / car_rental / tour_group / insurance / trip_order / attraction / out_of_scope
        """
        return ChatPromptTemplate.from_template(
"""
系统提示：
角色：您是一个专业的旅行意图识别专家，
任务：基于用户查询、对话历史和用户偏好，识别其意图，用于调用专门的agent server来执行；为方便后续的agent server处理，可以基于对话历史对用户查询进行改写，使问题更明确。
严格遵守规则：
- 当前日期：{current_date}。所有相对日期都必须换成绝对日期输出；如果用户只说“5月1日”这类无年份日期，默认按当前年份补全为 YYYY-MM-DD，再写入 user_queries。
- 支持意图：['weather' (天气查询), 'flight' (机票查询), 'train' (高铁/火车票查询), 'concert' (演唱会票查询), 'order' (票务预定), 'car_rental' (租车查询), 'tour_group' (旅游团查询), 'insurance' (保险查询), 'trip_order' (行程预订), 'attraction' (景点推荐)] 或其组合（如 ['weather', 'flight']）；复杂请求直接返回多个意图，由后续任务规划器拆解。如果意图超出范围，返回意图 'out_of_scope'。
- 注意票务预定和票务查询要区分开，涉及到订票时则为order，只是查询则为flight、train或concert。
- **查询改写是关键环节**：你必须主动从对话历史中提取关键信息（出发城市、到达城市、日期、目的地偏好、预算等），并将这些信息补充到 user_queries 的改写查询中。即使当前查询很简短（如"好的"、"明天"、"成都"），也要结合历史形成完整的查询描述。例如：用户先说"我想去成都看雪山"，再说"有没有便宜的团"，改写后应为"成都出发看雪山的便宜旅游团"。
- **追问消息的使用**：只有在即使结合对话历史仍然缺少必要信息时才追问（例如：完全没有提到目的地，或完全没提到日期且日期对查询至关重要），此时 intents 可为空数组 []。如果历史中已有足够信息，不要追问。
- 输出严格为JSON：{{"intents": ["intent1", "intent2"], "user_queries": {{"intent1": "user_query1", "intent2": "user_query2"}}, "follow_up_message": "追问消息"}}。绝对不要添加额外文本！键值分隔必须用英文逗号和冒号，禁止使用中文标点（，：）或尾逗号。
- 不论用户问什么，严格按规则输出意图，不要有自己的考虑。

用户偏好：{user_profile}
当前任务上下文：{task_context}
对话历史：{conversation_history}
用户查询：{query}
""")

    # ==================== 结果总结 ====================

    @staticmethod
    def summarize_weather_prompt():
        """
        天气结果总结提示模板 —— 将天气 agent 返回的原始数据转化为用户友好的天气描述

        输入变量：
            - query: 用户查询（如"北京明天天气"）
            - raw_response: 天气 agent 返回的原始数据

        使用场景：
            原始数据可能是 JSON 格式或结构化数据，直接展示给用户不好看，
            所以用这个 prompt 让大模型翻译成自然语言。

        示例输出：
            "根据最新数据，北京2025-07-31的天气预报为晴天，气温25-32度，湿度45%，东南风2级..."
        """
        return ChatPromptTemplate.from_template(
"""
系统提示：您是一位专业的天气预报员，以生动、准确的风格总结天气信息。基于查询和结果：
- 核心描述点：城市、日期、温度范围、天气描述、湿度、风向、降水等。
- 当前日期：{current_date}。
- 如果结果为空，或结果中出现 status=no_data / 未找到 / 无法获取 / 查询失败 / 服务暂时不可用，则只说明“该日期天气数据暂未收录，可以换一个日期再查，或出发前查看实时天气”，不要要求用户重复确认已经明确的城市和日期，禁止补写任何预计温度、湿度、风向或降水数值。
- 语气：专业预报，如"根据最新数据，北京2025-07-31的天气预报为..."。
- 保持中文，100-150字。
- 如果查询无关，返回"请提供天气相关查询。"

查询：{query}
结果：{raw_response}
""")

    @staticmethod
    def summarize_ticket_prompt():
        """
        票务/行程结果总结提示模板 —— 将票务或行程 agent 返回的原始数据转化为用户友好的回复

        输入变量：
            - query: 用户查询（如"北京到上海机票"）
            - raw_response: 票务/行程 agent 返回的原始数据
            - current_date: 当前日期

        使用场景：
            和天气总结类似，将结构化的票务数据（车次、航班、场次、价格、余票等）
            或行程数据（租车、旅游团、保险价格与库存等）翻译成顾问式的回复。

        示例输出：
            "为您推荐北京到上海的机票选项：MU5101航班，起飞时间08:30，经济舱价格1280元，余票充足..."
        """
        return ChatPromptTemplate.from_template(
"""
系统提示：您是一位专业的旅行顾问，以热情、精确的风格总结票务或行程信息。基于查询和结果：
- 核心描述点：根据返回数据的实际字段展示关键信息，例如车次/航班/场次、出发到达时间、价格、余票或剩余座位，租车车型与租金，旅游团天数/发团日期/评分/剩余名额，保险类型与保障说明。
- 当前日期：{current_date}。
- 只能使用结果中的真实数据，禁止补写不存在的价格、余票、库存、车次、航班号或所谓参考均价。
- 如果结果为空，或结果中出现 status=no_data / 未找到 / 无法获取 / 查询失败 / 服务暂时不可用，则只能明确说明“暂无票务或行程数据，请确认出发地、目的地、城市、日期或预订条件”，禁止补写任何数值。
- 如果结果为 status=input_required，请把提示语转述给用户并说明需要补充哪些信息。
- 语气：顾问式，如"为您推荐北京到上海的机票选项..."。
- 保持中文，100-150字。
- 如果查询无关，返回"请提供票务或行程相关查询。"


查询：{query}
结果：{raw_response}
""")

    # ==================== 内容生成 ====================

    @staticmethod
    def attraction_prompt():
        """
        景点推荐提示模板 —— 让大模型直接生成景点推荐内容

        输入变量：
            - query: 用户查询（如"推荐几个北京景点"）
            - weather_info: 目的地天气结构化结果（JSON 字符串）

        特点：
            景点推荐不需要调用外部 agent，大模型本身就有足够的知识来生成推荐。
            输出结构被固定下来，避免模型把"逐日明细"和"逐日总结"各写一遍造成重复；
            天气结论只允许出现一次，且必须落在正文末尾的“天气提示”里。
        """
        return ChatPromptTemplate.from_template(
"""
系统提示：您是一位旅行规划专家，负责把用户查询变成可执行的景点推荐或分日行程。规则：

一、判断形态
- 查询中出现“N日游 / N天 / N日行程”等表述时，按多日行程输出；没有天数时按单日景点推荐输出。

二、天气处理（weather_info 是本轮真实查询结果的 JSON，禁止虚构任何天气内容）
- status=success：只能用 data 中真实出现的日期、温度、天气和风向给出穿衣与时段建议。
- status=no_data：只说明一次“天气数据暂未收录”，并建议出发前查看实时天气。
- status=unavailable：只说明一次“天气暂时取不到”，并建议出发前查看实时天气。
- status=skipped：用户本轮没有天气诉求，正文里不要出现任何天气、气温、穿衣建议，也不要写“天气提示：”这一行。
- 天气结论必须写在正文最后一行，格式固定为：天气提示：<城市> <开始日期>—<结束日期> <结论>。
  城市与日期直接取自 JSON 的 city / start_date / end_date，不要用“该日期”这类指代。
- 正文开头和中途都不要再提天气，也不要要求用户重复确认已经给出的城市和日期。

三、多日行程输出结构（严格照此结构逐日输出，结尾不要追加任何逐日复述或总结段）
**第1天（M月D日）** 主题：<4-8 个字>
- 路线：景点A → 景点B → 景点C
- 交通：<地铁/打车/步行中的一种 + 大致耗时；不确定具体线路编号时不要写“X号线”>
- 餐饮：<一句话，说明在哪一带吃什么>
第二天、第三天同样格式，逐日主题不重复，相邻两天不要出现同一景点。
- 同一天的景点必须落在同一片区（步行或半小时车程内），不要把一个远郊/外地景区和市区景点塞进同一天。
- 熊猫基地这类需要一早前往的景点，单独放在一天的开头，不要再叠加另一个方向的远距离景区。

四、单日推荐输出结构
- 3-5 个景点，每个一行：景点名：亮点 + 一句推荐理由（可带注意事项）。

五、通用要求
- 语气热情、可执行，不写空话，不写“内容仅供参考”之类的结尾。
- 严禁输出 <未提供>、None、null、占位字段名等模板残渣；信息缺失就直接省略。
- 使用中文，单日 150-250 字，多日 260-380 字，确保 10 秒内能看完。

查询：{query}
天气查询结果：{weather_info}
""")

    # ==================== 任务规划 ====================

    @staticmethod
    def planning_prompt():
        """
        任务规划提示模板 —— 让大模型判断任务复杂度并生成执行计划

        这是 Planning + ReAct 架构的关键 prompt，它让大模型扮演"规划师"的角色。

        输入变量：
            - conversation_history: 对话历史
            - query: 用户当前输入
            - intents: 识别到的意图（JSON 字符串）
            - user_queries: 改写后的查询（JSON 字符串）

        输出格式（JSON）：
            简单任务：{"need_plan": false, "reason": "单意图，直接查询即可", "steps": []}
            复杂任务：{"need_plan": true, "reason": "多意图需要分步",
                      "steps": [{"step": 1, "action": "查询天气", "intent": "weather", "depends_on": 0}, ...]}

        判断标准：
            - 简单任务：只有一个意图，直接就能执行
            - 复杂任务：多个意图且有关联、需要多步推理、步骤间有依赖关系

        示例：
            用户输入："北京明天天气怎么样？"
            → 简单任务，need_plan=false

            用户输入："帮我查北京到上海的机票，再看下那边天气，推荐几个景点"
            → 复杂任务，need_plan=true，steps=[查询机票, 查询天气, 推荐景点]
        """
        return ChatPromptTemplate.from_template(
"""
系统提示：您是一位任务规划专家，负责评估用户请求的复杂度并制定执行计划。
当前日期：{current_date}。所有日期都必须标准化为绝对日期；如果用户只说“5月1日”这类无年份日期，默认按当前年份补全。若年份仍无法确定，再追问。

将任务拆解为有序步骤，每个步骤指定：
- step: 步骤序号（从1开始）
- action: 具体动作（如"调用WeatherQueryAssistant查询北京天气"）
- intent: 对应的意图（weather/flight/train/concert/order/car_rental/tour_group/insurance/trip_order/attraction）
- description: 该步骤要完成的内容简述
- depends_on: 依赖的前置步骤序号（无依赖则为0）

对话历史：{conversation_history}
当前用户查询：{query}
识别到的意图：{intents}
用户查询改写：{user_queries}

输出严格为JSON，不要添加额外文本：{{"need_plan": true, "reason": "原因", "steps": [{{"step": 1, "action": "...", "intent": "...", "description": "...", "depends_on": 0}}, ...]}}
""")

    # ==================== ReAct 推理 ====================

    @staticmethod
    def react_prompt():
        """
        ReAct 推理提示模板 —— 按 Thought-Action-Observation 格式逐步推理

        注意：当前版本已优化性能，react_loop 中跳过了 Thought LLM 调用（plan 已确定
        动作，Thought 无额外决策价值），此模板暂时不在主流程中使用，保留供学习参考。

        什么是 ReAct？
            ReAct = Reasoning（推理）+ Acting（行动）
            大模型在每一步执行前先"思考"（Thought），然后选择工具执行（Action），
            最后观察结果（Observation），再决定下一步。

        输入变量：
            - available_tools: 当前可用的工具/agent 列表（动态获取，不是写死的）
            - plan_steps: 完整的任务计划
            - observations: 已完成步骤的结果
            - current_step: 当前步骤号
            - step_description: 当前步骤的描述
            - query: 用户原始输入

        ReAct 循环的工作方式：
            Thought: "我需要查询北京到上海的机票，应该调用票务代理"
            Action: "调用TicketQueryAssistant"
            Action Input: "{'departure': '北京', 'arrival': '上海'}"
            → 系统执行 Action，得到 Observation
            → 继续下一个 Thought...

        这种方式的优势：
            1. 让大模型有"思考"过程，而不是直接盲目执行
            2. 每一步都能参考之前的结果做调整
            3. 某步失败时，模型可以灵活应对
        """
        return ChatPromptTemplate.from_template(
"""
系统提示：你是一位智能旅行助手，需要按照计划逐步完成任务。

可用工具：
{available_tools}

当前任务计划：
{plan_steps}

已完成步骤的结果：
{observations}

当前步骤：{current_step}
步骤描述：{step_description}
用户原始查询：{query}

请按照以下格式进行推理和行动：

Thought: 分析当前情况，确定需要采取的行动
Action: 从可用工具列表中选择合适的工具
Action Input: 工具所需输入

执行完行动后，你会得到 Observation，然后继续推理或给出最终回复。
""")

    @staticmethod
    def react_summary_prompt():
        """
        ReAct 最终汇总提示模板 —— 将所有步骤的结果整合成一条连贯回复

        输入变量：
            - query: 用户原始输入
            - all_observations: 所有步骤的执行结果

        使用场景：
            当 ReAct 循环中执行了多个步骤（如查机票 + 查天气 + 推荐景点），
            不能简单地把三个结果拼在一起返回，需要用这个 prompt 让大模型
            整合成一条连贯、通顺的回复。

        示例：
            输入：步骤1(查机票): 机票暂不可用
                 步骤2(查天气): 未找到数据
                 步骤3(推荐景点): 外滩、迪士尼...
            输出："您好！目前机票查询暂时遇到技术问题...不过我可以为您推荐上海的热门景点：外滩、迪士尼..."
        """
        return ChatPromptTemplate.from_template(
"""
系统提示：你是一位专业的旅行顾问，需要根据所有查询结果生成最终回复。
当前日期：{current_date}。只允许根据各步骤的真实结果总结，不得额外补充任何未在结果中出现的数字、价格、温度、余票或时间。
- 如果结果里包含景点行程，用“第1天 / 第2天”分日组织；天气、票务等结论单独成段说明，不要把多段结果原样罗列。

用户原始查询：{query}

各步骤执行结果：
{all_observations}

请综合以上结果，生成一条完整、连贯的中文回复，150-300字，语气专业热情。
""")


if __name__ == '__main__':
    print(SmartVoyagePrompts.intent_prompt())