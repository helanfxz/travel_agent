"""基于 LangGraph 的多智能体旅行规划系统 (全动态架构 + 原生轻量纠错版)"""

import json
import os
from contextlib import AsyncExitStack
from typing import Dict, Any, List, TypedDict, Literal,Optional
from dotenv import load_dotenv

from langgraph.graph import StateGraph, END
from langgraph.prebuilt import create_react_agent
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import interrupt, Command
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage
from langchain_core.output_parsers import PydanticOutputParser
# ⚠️ 注意：这里彻底移除了 langchain.output_parsers 的依赖，我们自己手写纠错！

from mcp.client.sse import sse_client
from mcp.client.session import ClientSession

from ..models.schemas import TripRequest, TripPlan, DayPlan
from ..config import get_settings
from ..memory.qdrant_manager import QdrantSemanticMemory
from ..memory.episodic_manager import EpisodicMemoryManager
# ==========================================
# 1. 纯净的 MCP 客户端与动态工具发现引擎
# ==========================================

_exit_stack = AsyncExitStack()
_mcp_session: ClientSession = None
_dynamic_openai_tools: List[dict] = []  # 存放从服务器动态拉取的工具 Schema


async def init_mcp_and_discover_tools():
    """系统启动时执行：连上服务器，拉取菜单，动态生成 OpenAI 工具列表"""
    global _mcp_session, _dynamic_openai_tools

    if _mcp_session is None:
        settings = get_settings()
        #url = f"https://mcp.amap.com/mcp?key={settings.amap_api_key}"
        url = f"https://mcp.amap.com/sse?key={settings.amap_api_key}"
        try:
            # 建立物理连接 (使用官方的 sse_client)
            sse_transport = await _exit_stack.enter_async_context(sse_client(url))
            read_stream, write_stream = sse_transport
            _mcp_session = await _exit_stack.enter_async_context(ClientSession(read_stream, write_stream))
            await _mcp_session.initialize()

            # 【核心魔法】：向服务器索要工具列表 (Dynamic Discovery)
            mcp_tools_response = await _mcp_session.list_tools()

            # 将 MCP 标准格式转换为大模型认识的 OpenAI Function Calling 格式
            for t in mcp_tools_response.tools:
                _dynamic_openai_tools.append({
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.inputSchema
                    }
                })

            print(f"✅ 成功从 MCP 服务器动态拉取了 {len(_dynamic_openai_tools)} 个工具！")
            for t in _dynamic_openai_tools:
                print(f"   - 发现可用工具: {t['function']['name']}")

        except Exception as e:
            print(f"❌ MCP 初始化失败: {str(e)}")
            raise e


async def execute_dynamic_tool(tool_name: str, tool_args: dict) -> str:
    """通用的动态工具执行器"""
    try:
        # 无论高德有什么工具，直接透传参数给 MCP Server
        result = await _mcp_session.call_tool(tool_name, arguments=tool_args)
        if result.content and len(result.content) > 0:
            return result.content[0].text
        return "无返回数据"
    except Exception as e:
        return f"动态调用 {tool_name} 失败: {str(e)}"


# ==========================================
# 2. 状态与极简提示词
# ==========================================

from pydantic import BaseModel, Field
from typing import List

# 1. 定义新智能体的专属输出格式
class SelectedPOIs(BaseModel):
    attractions: List[str] = Field(description="为用户精选的游玩景点具体名称，如 ['上海迪士尼乐园', '外滩']")
    restaurants: List[str] = Field(description="为用户精选的特色餐厅具体名称")
    hotels: List[str] = Field(description="为用户精选的住宿地点具体名称")

# 2. 扩充全局状态机
from typing import TypedDict

class TripGraphState(TypedDict):
    request: TripRequest
    user_id: str
    local_knowledge: str
    historical_lessons: str
    selected_pois: SelectedPOIs
    raw_mcp_data: str
    final_plan: dict
    revision_notes: str
    revision_count: int
    # 多轮对话新增字段
    chat_history: List                                          # 累积的对话历史（BaseMessage 列表）
    spending_tier: Literal["经济型", "舒适型", "奢侈型"]        # 消费层级，可被 refine_agent 动态修改
    resume_from: str                                            # refine_agent 设置，告知路由器从哪个节点重跑

class OptimizedQueries(BaseModel):
    """用于向量数据库检索的优化查询词列表"""
    queries: List[str] = Field(
        description="根据用户偏好生成的 2-3 条不同维度的具体查询语句，例如：['上海迪士尼排队避坑指南', '上海正宗本帮菜推荐']"
    )

class CriticOutput(BaseModel):
    """QA 审计节点的结构化评分输出"""
    geo_score: int = Field(description="地理合理性评分 0-10，检查景点是否真实存在于目标城市")
    tier_score: int = Field(description="消费层级匹配度评分 0-10，检查酒店/餐厅/景点是否符合 spending_tier")
    preference_score: int = Field(description="偏好匹配度评分 0-10，检查行程是否贴合用户偏好标签")
    should_revise: bool = Field(description="是否需要打回重做")
    revision_focus: str = Field(description="若需重做，精确描述 poi_selector 应修正的问题；若通过则填'无'")
    budget_warning: str = Field(default="无", description="若用户设置了硬性预算且明显超出，在此说明；否则填'无'")

class RefineIntent(BaseModel):
    """refine_agent 的结构化意图输出"""
    intent_type: str = Field(description="意图类型: adjust_tier/modify_day/add_poi/remove_poi/regenerate/end")
    new_spending_tier: Optional[str] = Field(default=None, description="新消费层级，仅 adjust_tier 时填写")
    revision_hint: str = Field(description="传给下游节点的具体修改指令")
    resume_from: str = Field(description="路由目标: poi_selector/master_planner/rag_expert/end")

# 基础搜索的 Prompt
SEARCH_PROMPT = "你是一个全能旅行助手。请根据用户的需求，自主选择并调用合适的工具（如查天气、查景点、查酒店等）来收集信息。你可以并行调用多个工具。"

# Planner 的 Prompt
PLANNER_PROMPT = """你是顶级的奢华旅行规划总监。请综合高德客观数据与本地专家的私有攻略，为用户制定完美且结构化的旅行计划。

【核心原则与数据使用规范】
1. 路线与客观事实（必须服从高德）：行程的地理位置、天气情况、通勤路线必须绝对服从【情报一：高德客观环境数据】。每天安排2-3个相邻景点，确保通勤合理性，并必须包含推荐的酒店和三餐预估。
2. 深度体验与避坑指南（提取私有攻略）：请极其认真地阅读【情报二：本地专家私有攻略 (RAG)】。充分提取其中的精华（如哪家店地道、如何避开人流、小众打卡点）。
3. 专属锦囊落地（exclusive_tips）：你必须将从【私有攻略】中提取到的深度建议进行总结，并准确填入最终输出格式的 `exclusive_tips` 字段中。若私有攻略无相关内容，则填"暂无独家建议"。
4. 兜底补全机制：如果原始数据缺少某些景点的经纬度(location)或预算(budget)，请务必根据你的专家常识填补合理的预估值，绝不能留空或报错。
"""

# ==========================================
# 3. 核心图引擎 (LangGraph)
# ==========================================

class GraphTripPlanner:
    def __init__(self):
        print("🔄 启动 LangGraph 旅行引擎 (全动态架构 + 原生轻量纠错版)...")

        load_dotenv()
        settings = get_settings()

        actual_api_key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or settings.openai_api_key
        actual_base_url = os.getenv("LLM_BASE_URL") or os.getenv("OPENAI_BASE_URL") or settings.openai_base_url
        actual_model = os.getenv("LLM_MODEL_ID") or os.getenv("OPENAI_MODEL") or settings.openai_model
        self.fallback_models = [
            "ZhipuAI/GLM-5",  # 主力模型
            "ZhipuAI/GLM-4.7-Flash",  # 备用1：如果 deepseek 返回 null，切到千问
            "deepseek-ai/DeepSeek-V3.2"  # 备用2：终极兜底
        ]
        self.base_llm = ChatOpenAI(
            model=actual_model,
            api_key=actual_api_key,
            base_url=actual_base_url,
            temperature=0.4,
            max_retries=3
        )
        #实例化Qdrant检索对象
        self.semantic_memory = QdrantSemanticMemory(collection_name="travel_guide")
        self.episodic_memory = EpisodicMemoryManager()
        self.checkpointer = MemorySaver()
        # 核心：将动态拉取的工具列表直接绑定给大模型
        if _dynamic_openai_tools:
            self.llm_with_tools = self.base_llm.bind_tools(_dynamic_openai_tools)
        else:
            print("⚠️ 警告: 尚未拉取到动态工具，大模型将处于无工具状态！请确保启动时调用了 init_mcp_and_discover_tools()")
            self.llm_with_tools = self.base_llm

        # 仅保留 Pydantic 基础解析器
        self.output_parser = PydanticOutputParser(pydantic_object=TripPlan)

        self.app = self._build_graph()

    async def _safe_ainvoke(self, messages, temperature=0.7):
        """
        安全调用大模型：防范 choices 为 null 等格式残缺问题
        """
        last_error = None

        for i, model_name in enumerate(self.fallback_models):
            try:
                # 仅在此处注入当前遍历到的 model_name
                current_llm = ChatOpenAI(
                    model=model_name,
                    api_key=self.api_key,
                    base_url=self.base_url,
                    temperature=temperature
                )

                if i > 0:
                    print(f"   🔁 触发降级机制，正在使用备用模型重试: [{model_name}] ...")

                # 1. 发起请求（网络层面通常不会报错）
                response = await current_llm.ainvoke(messages)

                # 2. 🛡️ 核心防御：强行检查内容是否存在
                # 如果 API 返回了 null choices，LangChain 有时不会在 ainvoke 报错，
                # 而是生成一个没有 content 属性，或者 content 为空字符串的假对象。
                if not response or not hasattr(response, 'content') or not response.content:
                    raise ValueError(f"API 返回了空内容 (可能是 choices 字段缺失或被风控拦截)")

                # 如果平安闯过校验，立刻返回，终止循环！
                return response

            except Exception as e:
                # 捕获异常（无论是 ainvoke 底层抛出的，还是我们上面主动 raise 的）
                print(f"   ⚠️ 模型 [{model_name}] 异常: {str(e)}")
                last_error = e

        # 梯队全部阵亡
        print("   ❌ 所有备用模型均已尝试完毕，数据彻底拉取失败。")
        raise last_error

    def _build_graph(self):
        workflow = StateGraph(TripGraphState)

        workflow.add_node("rag_expert", self._node_knowledge_retrieval)
        workflow.add_node("qa_audit", self._node_qa_auditor)
        workflow.add_node("poi_selector", self._node_poi_selector)
        workflow.add_node("gather_information", self._node_gather_info)
        workflow.add_node("master_planner", self._node_planner)
        workflow.add_node("image_enrich", self._node_image_enricher)
        workflow.add_node("await_refinement", self._node_await_refinement)
        workflow.add_node("refine_agent", self._node_refine_agent)

        workflow.set_entry_point("rag_expert")
        workflow.add_edge("rag_expert", "poi_selector")
        workflow.add_edge("poi_selector", "gather_information")
        workflow.add_edge("gather_information", "master_planner")
        workflow.add_edge("master_planner", "qa_audit")
        workflow.add_conditional_edges(
            "qa_audit",
            self.qa_router,
            {
                "revise": "poi_selector",
                "enrich_images": "image_enrich"
            }
        )
        workflow.add_edge("image_enrich", "await_refinement")
        workflow.add_edge("await_refinement", "refine_agent")
        workflow.add_conditional_edges(
            "refine_agent",
            self._refine_router,
            {
                "poi_selector": "poi_selector",
                "master_planner": "master_planner",
                "rag_expert": "rag_expert",
                "end": END
            }
        )
        return workflow.compile(checkpointer=self.checkpointer)

    # ---------------- 节点执行逻辑 ----------------
    #新增 RAG 检索节点
    from langchain_core.messages import SystemMessage, HumanMessage

    async def _node_knowledge_retrieval(self, state: TripGraphState):
        print("🕵️‍♂️ [本地向导节点] 正在分析用户意图并重写检索词...")

        request_obj = state['request']
        city = getattr(request_obj, 'city', '未知城市')
        prefs = getattr(request_obj, 'preferences', [])
        free_text = getattr(request_obj, 'free_text_input', '')
        user_id = state.get('user_id', 'default_guest')  # 获取当前用户ID
        # 1. 唤醒情景记忆 (Episodic Memory)
        # ==========================================
        current_intent = f"去 {city}，偏好：{prefs}，要求：{free_text}"
        # 传入 user_id，确保只捞取本人的历史记录
        historical_lessons = self.episodic_memory.recall_lessons(user_id, current_intent)
        print(f"   🧠 唤醒用户历史教训:\n{historical_lessons}")
        # 1. 自动生成严苛的 JSON 格式要求
        parser = PydanticOutputParser(pydantic_object=OptimizedQueries)
        format_instructions = parser.get_format_instructions()

        # 2. 构造包含格式说明的 Prompt
        rewrite_prompt = f"""你是一个高级旅游知识库检索优化专家。
    用户的原始需求如下：
    - 目的地：{city}
    - 核心偏好：{prefs}
    - 额外要求：{free_text}

    你的任务是将这些粗糙的需求，转化为 2 到 3 条针对性极强的查询语句。
    要求：
    1. 把偏好转化为自然语言短语（例如：不要写"美食"，写"地道特色美食推荐"）。
    2. 维度要拆开（比如：一条针对景点，一条针对餐饮）。
    3. 必须包含城市名称。

    【最严厉警告】：绝对不要输出任何废话、解释或寒暄。只允许输出合法的 JSON！
    {format_instructions}
    """

        try:
            # 3. 使用基础调用，并利用你的提取函数清洗输出
            response = await self.base_llm.ainvoke([SystemMessage(content=rewrite_prompt)])
            clean_json_str = self._extract_json_str(response.content)
            optimized_result = parser.parse(clean_json_str)

            search_queries = optimized_result.queries
            print(f"   💡 扩展出 {len(search_queries)} 条高优查询词: {search_queries}")
        except Exception as e:
            print(f"   ⚠️ 查询重写解析失败，退回基础查询: {e}")
            search_queries = [f"{city} 旅游攻略 避坑指南 {prefs} {free_text}"]

        # 4. 多路检索
        all_knowledge_chunks = []
        for q in search_queries:
            chunk = self.semantic_memory.search_knowledge(q, k=2)
            if chunk:
                all_knowledge_chunks.append(f"【基于查询: {q}】\n{chunk}")

        combined_knowledge = "\n\n" + "=" * 40 + "\n\n".join(all_knowledge_chunks)
        print(f"✅ 检索完成，总长度: {len(combined_knowledge)} 字符")

        return {"local_knowledge": combined_knowledge,
                "historical_lessons": historical_lessons
                }

    async def _node_poi_selector(self, state: TripGraphState) -> dict:
        print("🎯 [选品专家] 正在结合私有攻略与用户偏好，精准挑选地点...")

        request_obj = state['request']
        city = getattr(request_obj, 'city', '')
        prefs = getattr(request_obj, 'preferences', [])
        free_text = getattr(request_obj, 'free_text_input', '')
        rag_knowledge = state.get('local_knowledge', '暂无私有攻略')
        historical_lessons = state.get('historical_lessons', '暂无历史信息')
        revision_notes = state.get("revision_notes", "")
        spending_tier = state.get('spending_tier', '舒适型')
        # 1. 初始化解析器
        parser = PydanticOutputParser(pydantic_object=SelectedPOIs)
        format_instructions = parser.get_format_instructions()

        # 2. 注入格式说明的 Prompt
        sys_prompt = f"""你是一位极其挑剔且贴心的目的地选品专家。
你的唯一任务是：根据用户的明确偏好和本地专家的私有攻略，为用户挑选出具体的景点、餐厅和酒店名称,根据历史信息检查是否符合用户特征。

【消费层级】：{spending_tier}
- 经济型：优先选择免费或低票价景点、平价餐厅、快捷酒店
- 舒适型：选择主流热门景点、口碑餐厅、三四星酒店
- 奢侈型：选择高端体验、米其林或人均300+餐厅、五星酒店
本次选品必须严格匹配上述消费层级。
【用户历史情景教训】
{historical_lessons}
【绝对避坑原则】：仔细阅读上述用户的历史评价。如果用户曾对某类地点或某个具体地点给出过差评，本次选品时【绝对禁止】再次选中同类地点！如果曾有高度赞美的经历，请尽量挑选具备相似特征的地点。

【本地专家私有攻略 (RAG)】
{rag_knowledge}

【选品绝对原则】
1. 城市限制：必须在【{city}】范围内挑选。
2. 偏好对齐：强烈贴合旅行标签：{prefs}。
3. 特殊要求：重视额外要求："{free_text}"。如果有点名要去的地方，必须包含。
4. 命名规范：输出必须是具体的实体名称（如"上海迪士尼乐园"），绝不能是类别。
【质检总监紧急打回警告】
你上一次的选品出现了严重失误！质检意见如下：
"{revision_notes}"
本次选品请【务必】纠正上述错误。严禁推荐不在本市的地点，严格控制预算！
【最严厉警告】：绝对不要输出任何前言、后语或解释。严格遵守以下 JSON 格式！
{format_instructions}
"""

        try:
            # 3. 基础调用与清洗
            response = await self.base_llm.ainvoke([SystemMessage(content=sys_prompt)])
            clean_json_str = self._extract_json_str(response.content)
            result = parser.parse(clean_json_str)
            print(f"[INFO]:_node_poi_selector->result: {result}")
            print(
                f"✅ 选品完成: 景点 {len(result.attractions)}个, 餐厅 {len(result.restaurants)}个, 酒店 {len(result.hotels)}个")
            return {"selected_pois": result}
        except Exception as e:
            print(f"⚠️ 选品专家解析失败，使用兜底空列表。报错: {e}")
            return {"selected_pois": SelectedPOIs(attractions=[], restaurants=[], hotels=[])}

    async def _node_qa_auditor(self, state: TripGraphState) -> dict:
        print("🕵️‍♂️ [质检总监] 正在进行多维度结构化审计...")

        request_obj = state['request']
        target_city = getattr(request_obj, 'city', '')
        budget_limit = getattr(request_obj, 'budget', None)
        final_plan = state.get('final_plan', {})
        spending_tier = state.get('spending_tier', '舒适型')
        current_count = state.get('revision_count', 0)

        if current_count >= 2:
            print("   ⚠达到最大重试次数，强制放行。")
            return {"revision_notes": "", "revision_count": current_count + 1}

        parser = PydanticOutputParser(pydantic_object=CriticOutput)
        format_instructions = parser.get_format_instructions()

        audit_prompt = f"""你是一个极其严厉的旅行计划质检总监。请对以下行程进行多维度结构化审计。

【目标城市】：{target_city}
【消费层级】：{spending_tier}
【预算硬性上限】：{budget_limit if budget_limit else '未设置'}

【当前行程单】：
{final_plan}

【审查维度】：
1. geo_score（地理合理性）：逐一核查景点、酒店、餐厅是否真实存在于{target_city}。有任何地点不在该城市则扣分。
2. tier_score（消费层级匹配）：检查酒店档次、餐厅人均、景点门票是否符合"{spending_tier}"的定位。
3. preference_score（偏好匹配）：检查行程是否贴合用户偏好标签。
4. should_revise：geo_score < 7 或 tier_score < 6 时必须为 true。
5. revision_focus：若需重做，精确指出哪个地点有问题以及如何修正。
6. budget_warning：仅在设置了硬性预算且行程明显超出时填写。

【最严厉警告】：只输出合法 JSON，不要输出任何解释。
{format_instructions}
"""
        try:
            response = await self.base_llm.ainvoke([SystemMessage(content=audit_prompt)])
            clean_json = self._extract_json_str(response.content)
            critic = parser.parse(clean_json)

            print(f"   📊 审计评分 — 地理:{critic.geo_score} 层级:{critic.tier_score} 偏好:{critic.preference_score}")

            if critic.should_revise:
                print(f"   ❌ 质检不合格，打回重做。问题：{critic.revision_focus}")
                return {
                    "revision_notes": critic.revision_focus,
                    "revision_count": current_count + 1
                }
            else:
                print("   ✅ 质检通过！")
                return {"revision_notes": "", "revision_count": current_count + 1}

        except Exception as e:
            print(f"   ⚠️ 质检解析失败，强制放行: {e}")
            return {"revision_notes": "", "revision_count": current_count + 1}

    import asyncio  # 别忘了在文件顶部引入

    async def _node_gather_info(self, state: TripGraphState) -> dict:
        """MCP 节点：根据选品专家敲定的具体地点，获取精确地理坐标与天气"""
        print("🌐 [信息收集节点] 正在调用高德 MCP 获取精确坐标与天气...")

        request_obj = state['request']
        city = getattr(request_obj, 'city', '未知城市')
        pois = state.get('selected_pois')

        attractions_str = ", ".join(pois.attractions) if pois and pois.attractions else "无特定景点"
        restaurants_str = ", ".join(pois.restaurants) if pois and pois.restaurants else "无特定餐厅"
        hotels_str = ", ".join(pois.hotels) if pois and pois.hotels else "无特定酒店"

        mcp_prompt = f"""请调用你的地图与天气工具，完成以下核心任务：
    1. 查询 {city} 的未来几天实时天气。
    2. 依次查询以下具体地点的经纬度(location)和详细信息：
       - 景点: {attractions_str}
       - 餐厅: {restaurants_str}
       - 酒店: {hotels_str}

    【严格指令】：请将所有查询到的客观数据整合后返回。如果某个查询失败，请尝试更换搜索词重试。确保最终返回所有成功获取的客观数据总结。"""

        try:
            from langchain_core.messages import HumanMessage, ToolMessage
            import asyncio

            if not _mcp_session:
                raise ValueError("MCP 会话未初始化！")

            messages = [HumanMessage(content=mcp_prompt)]
            llm_with_tools = self.base_llm.bind_tools(_dynamic_openai_tools)

            # ==========================================
            # 💡 核心升级：多轮对话循环 (最多允许大模型折腾 3 次)
            # ==========================================
            max_iterations = 3
            mcp_data = ""

            for iteration in range(max_iterations):
                print(f"   🧠 [第 {iteration + 1} 轮思考] 正在请求大模型...")
                response = await llm_with_tools.ainvoke(messages)
                messages.append(response)

                # 如果大模型不再下发工具指令了，说明它认为任务完成了！
                if not response.tool_calls:
                    print("   ✅ 大模型认为情报收集完毕，直接给出了最终总结！")
                    mcp_data = response.content
                    break

                print(f"   🛠️ 拦截到 {len(response.tool_calls)} 个调用请求，开始派发...")

                for tool_call in response.tool_calls:
                    t_name = tool_call["name"]
                    t_args = tool_call["args"]
                    t_id = tool_call["id"]

                    print(f"      -> 执行: {t_name}, 参数: {t_args}")

                    # 真正向 MCP 发起请求
                    mcp_result = await _mcp_session.call_tool(t_name, t_args)
                    print(f"执行结果: {str(mcp_result.content)}")
                    if getattr(mcp_result, 'isError', False):
                        error_detail = str(mcp_result.content)
                        # 高亮打印红色报错，方便你在控制台一眼看到
                        print(f"      ❌ [高德API拒接] 工具 {t_name} 返回错误: {error_detail}")
                        result_content = f"查询失败，原因：{error_detail}。请尝试精简查询词或更换方案。"
                    else:
                        result_content = str(mcp_result.content)
                        print(f"      ✅ 工具 {t_name} 执行成功！")
                    tool_msg = ToolMessage(
                        content=result_content,
                        tool_call_id=t_id
                    )
                    messages.append(tool_msg)

                    # 💡 核心防御：每次调完 API 强制睡眠 0.5 秒，完美绕过高德的 QPS 并发限制！
                    await asyncio.sleep(0.5)

            else:
                # 如果 for 循环跑满了 3 次都没 break，说明可能陷入了死循环
                print("   ⚠️ 达到最大工具重试次数(3次)，强制终止收集。")
                # 强行让大模型做最后一次无工具的总结
                final_response = await self.base_llm.ainvoke(messages + [
                    HumanMessage(content="由于调用次数限制，请基于已有数据直接给出最终总结，不要再调用工具。")])
                mcp_data = final_response.content

            print(f"✅ 高德 MCP 数据获取成功，最终长度: {len(mcp_data)} 字符")

        except Exception as e:
            print(f"⚠️ 高德 MCP 调用失败: {e}")
            mcp_data = f"未能获取高德实时数据，错误信息: {e}"

        print(f"[INFO]:_node_gather_info->result: {mcp_data[:150]}...")
        return {"raw_mcp_data": mcp_data}

    def _extract_json_str(self, response: str) -> str:
        """健壮的 JSON 暴力清洗函数"""
        try:
            if "```json" in response:
                start = response.find("```json") + 7
                end = response.find("```", start)
                return response[start:end].strip()
            elif "```" in response:
                start = response.find("```") + 3
                end = response.find("```", start)
                return response[start:end].strip()
            elif "{" in response and "}" in response:
                start = response.find("{")
                end = response.rfind("}") + 1
                return response[start:end]
            return response
        except Exception:
            return response

    from langchain_core.messages import SystemMessage, HumanMessage

    # --- 全新的 Planner 提示词 ---
    PLANNER_PROMPT = """你是顶级的奢华旅行排期总监。请根据【选品专家】敲定的地点清单和【高德MCP】提供的客观环境数据，为用户制定完美且结构化的旅行计划。

    【核心排期原则】
    1. 强制使用指定清单：你必须、且只能从【选品专家已敲定的具体清单】中选择景点、餐厅和酒店。绝对不允许自行捏造或引入清单之外的地点！
    2. 路线合理性：严格参考【高德客观环境数据】中的经纬度，将距离相近的地点安排在同一天。每天安排2-3个景点，并必须包含酒店和三餐预估。
    3. 提取独家锦囊：仔细阅读【本地专家私有攻略(RAG)】，将其中的避坑指南、排队技巧等精华，总结归纳到输出格式的 `exclusive_tips` 字段中。若无相关内容则填"暂无独家建议"。
    4. 兜底补全机制：如果高德数据未能成功返回某个地点的经纬度或预算，请根据你的专家常识填补合理的预估值，绝不能留空或报错。
    """

    async def _node_planner(self, state: TripGraphState) -> dict:
        """总控节点：组装所有前置节点的数据，进行最终日程排期并应用原生纠错"""
        print("📋 [执行中] 结构化业务数据组装排期 (Planner)...")

        # 1. 安全提取所有前置节点的数据
        request_obj = state['request']
        rag_knowledge = state.get('local_knowledge', '暂无私有攻略')
        mcp_data = state.get('raw_mcp_data', '暂无高德数据')
        historical_lessons = state.get('historical_lessons', '暂无历史信息')
        spending_tier = state.get('spending_tier', '舒适型')
        pois = state.get('selected_pois')
        poi_list_str = f"""
            - 选定景点: {', '.join(pois.attractions) if pois and pois.attractions else '无'}
            - 选定餐厅: {', '.join(pois.restaurants) if pois and pois.restaurants else '无'}
            - 选定酒店: {', '.join(pois.hotels) if pois and pois.hotels else '无'}
            """

        # 2. 自动获取 Pydantic 翻译出的详细格式要求
        format_instructions = self.output_parser.get_format_instructions()
        preferences = getattr(request_obj, 'preferences', '无特别偏好')

        # 3. 组装终极上下文 (Context)
        context = f"""
            【用户原始需求】
            城市: {getattr(request_obj, 'city', '')}
            日期: {getattr(request_obj, 'start_date', '')} 至 {getattr(request_obj, 'end_date', '')}
            天数: {getattr(request_obj, 'travel_days', 3)}
            特别偏好: {preferences}
            消费层级: {spending_tier}（请严格按此层级控制酒店档次、餐饮人均、景点门票预算）

            【选品专家已敲定的具体清单 (排期的唯一素材库)】
            {poi_list_str}

            【情报一：高德客观环境数据 (MCP)】
            {mcp_data}

            【情报二：本地专家私有攻略 (RAG)】
            {rag_knowledge}
            【情报三：该用户的私人历史评价】
            {historical_lessons}
            
            【排期强制约束】
            请根据上述【私人历史评价】动态调整行程节奏：
            - 如果用户曾抱怨"太累"、"太密"，本次必须强制留白，减少每天的景点数量，增加休息时间。
            - 如果用户抱怨过餐饮，本次排期必须提升餐饮规格和预算。
            - 如果没有历史教训，则保持标准奢华旅行的舒适节奏。
            【输出格式严格要求】
            {format_instructions}
            """

        sys_msg = SystemMessage(content=PLANNER_PROMPT)
        user_msg = HumanMessage(content=context)

        # 4. 呼叫大模型进行首次尝试
        response = await self.base_llm.ainvoke([sys_msg, user_msg])
        raw_content = response.content

        # 调试输出
        print(f"\n{'=' * 20} 🕵️ [DEBUG] LLM 原始返回内容 {'=' * 20}")
        print(raw_content[:500] + "\n...\n" + raw_content[-500:] if len(raw_content) > 1000 else raw_content)
        print(f"{'=' * 60}\n")

        try:
            # 第一重保障：暴力截取 + 强校验
            clean_json_str = self._extract_json_str(raw_content)
            trip_plan_obj = self.output_parser.parse(clean_json_str)
            return {"final_plan": trip_plan_obj}

        except Exception as e:
            # ==========================================
            # 💡 原生轻量纠错机制
            # ==========================================
            print(f"   ⚠️ Planner 解析失败，原因: {str(e)}...")
            print(f"   🔧 启动原生轻量级自动纠错...")

            fix_prompt = f"""
                你刚才生成的 JSON 存在严重格式错误，导致系统解析崩溃。
                错误信息如下：{str(e)}

                你刚才输出的原始数据如下：
                {raw_content}

                请立刻修正上述错误！
                【最严厉警告】：绝对不要输出任何废话、解释、道歉或 Markdown 标记。只允许输出纯净的、完全合法的 JSON 对象！
                """
            try:
                fix_response = await self.base_llm.ainvoke([HumanMessage(content=fix_prompt)])
                fixed_clean_str = self._extract_json_str(fix_response.content)
                trip_plan_obj = self.output_parser.parse(fixed_clean_str)
                print("   ✅ 原生格式自动修复成功！")
                return {"final_plan": trip_plan_obj}
            except Exception as retry_e:
                print(f"   ❌ 原生修复彻底失败: {str(retry_e)}")
                raise retry_e

    def qa_router(self, state: TripGraphState):
        if state.get("revision_notes"):
            return "revise"
        return "enrich_images"

    async def _node_await_refinement(self, state: TripGraphState) -> dict:
        """暂停图执行，等待用户的精修指令"""
        print("⏸️  [等待精修] 行程已生成，图暂停，等待用户指令...")
        user_input = interrupt("等待用户精修指令")
        updated_history = list(state.get("chat_history", []))
        updated_history.append(HumanMessage(content=user_input))
        return {"chat_history": updated_history}

    async def _node_refine_agent(self, state: TripGraphState) -> dict:
        """意图分类路由器：解析用户精修指令，决定从哪个节点重新执行"""
        print("🎯 [精修路由] 正在分析用户意图...")
        chat_history = state.get("chat_history", [])
        latest_message = chat_history[-1].content if chat_history else ""
        spending_tier = state.get("spending_tier", "舒适型")

        parser = PydanticOutputParser(pydantic_object=RefineIntent)
        format_instructions = parser.get_format_instructions()

        prompt = f"""你是一个旅行计划精修意图分类器。请分析用户指令并输出结构化路由结果。

【用户指令】：{latest_message}
【当前消费层级】：{spending_tier}

【分类规则】：
- adjust_tier：用户觉得太贵/太便宜 → new_spending_tier 填目标层级，resume_from=poi_selector
- modify_day：用户想修改某天安排（太累/太密/太空）→ resume_from=master_planner
- add_poi / remove_poi：增删景点或餐厅 → resume_from=poi_selector
- regenerate：用户想完全重新规划 → resume_from=rag_expert
- end：用户表示满意 → resume_from=end

【最严厉警告】：只输出合法 JSON。
{format_instructions}
"""
        try:
            response = await self.base_llm.ainvoke([SystemMessage(content=prompt)])
            intent = parser.parse(self._extract_json_str(response.content))
            print(f"   意图: {intent.intent_type} → 路由至: {intent.resume_from}")

            updates = {
                "resume_from": intent.resume_from,
                "revision_notes": intent.revision_hint,
                "revision_count": 0,
            }
            if intent.new_spending_tier:
                updates["spending_tier"] = intent.new_spending_tier
                print(f"   💰 消费层级: {spending_tier} → {intent.new_spending_tier}")
            return updates
        except Exception as e:
            print(f"⚠️ 意图解析失败，默认重新规划: {e}")
            return {"resume_from": "rag_expert", "revision_notes": latest_message, "revision_count": 0}

    def _refine_router(self, state: TripGraphState) -> str:
        return state.get("resume_from", "end")

    async def _node_image_enricher(self, state: TripGraphState) -> dict:
        print("🎨 [视觉包装节点] 行程已定稿，正在为景点和城市拉取高清配图...")
        import aiohttp,asyncio
        # 1. 获取最终计划
        final_plan = state.get('final_plan')
        if not final_plan:
            return {"final_plan": {}}

        # 💡 核心修复：如果是 Pydantic 对象，将它转回字典
        # 兼容 Pydantic v1 (dict) 和 v2 (model_dump)
        if hasattr(final_plan, 'model_dump'):
            plan_dict = final_plan.model_dump()
        elif hasattr(final_plan, 'dict'):
            plan_dict = final_plan.dict()
        elif isinstance(final_plan, dict):
            plan_dict = final_plan
        else:
            plan_dict = {}  # 兜底

        # --- 以下代码将 final_plan 替换为 plan_dict ---

        unsplash_client_id = os.getenv("UNSPLASH_ACCESS_KEY", "你的默认KEY")

        async def fetch_image(session, query):
            # ... (保持你之前的 fetch_image 逻辑不变) ...
            return "https://images.unsplash.com/photo-1488085061387-422e29b40080?q=80&w=800&auto=format&fit=crop"

        async with aiohttp.ClientSession() as session:
            tasks = []
            # 💡 注意这里都换成了 plan_dict
            for day in plan_dict.get('days', []):
                for attraction in day.get('attractions', []):
                    query = f"{plan_dict.get('city', '')} {attraction.get('name', '')}"
                    tasks.append(fetch_image(session, query))

            if tasks:
                image_urls = await asyncio.gather(*tasks)

                url_index = 0
                for day in plan_dict.get('days', []):
                    for attraction in day.get('attractions', []):
                        attraction['image_url'] = image_urls[url_index]
                        url_index += 1

        print("   ✅ 配图完成！")

        # 将塞满图片的字典返回给状态机
        return {"final_plan": plan_dict}
    # --- 对外接口 ---
    async def plan_trip(self, request: TripRequest, session_id: str) -> dict:
        """首次规划，图执行到 await_refinement 节点时暂停并返回"""
        try:
            print(f"\n{'=' * 60}\n🚀 启动 LangGraph 图引擎 (session: {session_id})\n{'=' * 60}")

            if not _dynamic_openai_tools:
                await init_mcp_and_discover_tools()
                self.llm_with_tools = self.base_llm.bind_tools(_dynamic_openai_tools)

            initial_state = TripGraphState(
                request=request,
                user_id=getattr(request, 'user_id', 'default_guest'),
                raw_mcp_data="",
                final_plan=None,  # type: ignore
                local_knowledge="",
                historical_lessons="",
                selected_pois=None,  # type: ignore
                revision_notes="",
                revision_count=0,
                chat_history=[HumanMessage(content=f"请帮我规划{request.city}的旅行")],
                spending_tier=request.spending_tier,
                resume_from="",
            )

            config = {"configurable": {"thread_id": session_id}}
            result = await self.app.ainvoke(initial_state, config=config)
            print("✅ 首次规划完成，图已暂停等待精修。")
            return {"session_id": session_id, "plan": result.get("final_plan")}

        except Exception as e:
            print(f"❌ LangGraph 执行失败: {str(e)}")
            return {"session_id": session_id, "plan": self._create_fallback_plan(request)}

    async def refine_trip(self, session_id: str, user_message: str) -> dict:
        """多轮精修：用用户消息恢复图执行"""
        try:
            print(f"\n🔄 [精修] session={session_id}, 消息='{user_message}'")
            config = {"configurable": {"thread_id": session_id}}
            result = await self.app.ainvoke(Command(resume=user_message), config=config)
            return {"session_id": session_id, "plan": result.get("final_plan")}
        except Exception as e:
            print(f"❌ 精修失败: {str(e)}")
            raise e

    async def get_chat_history(self, session_id: str) -> list:
        """获取指定 session 的对话历史"""
        config = {"configurable": {"thread_id": session_id}}
        state = await self.app.aget_state(config)
        history = state.values.get("chat_history", [])
        return [{"role": "human" if isinstance(m, HumanMessage) else "ai", "content": m.content} for m in history]

    def _create_fallback_plan(self, request: TripRequest) -> TripPlan:
        """兜底方案"""
        from datetime import datetime, timedelta
        start_date = datetime.strptime(request.start_date, "%Y-%m-%d")
        days = []
        for i in range(request.travel_days):
            current_date = start_date + timedelta(days=i)
            days.append(DayPlan(
                date=current_date.strftime("%Y-%m-%d"), day_index=i, description=f"第{i + 1}天行程",
                transportation=request.transportation, accommodation=request.accommodation, attractions=[], meals=[]
            ))
        return TripPlan(
            city=request.city, start_date=request.start_date, end_date=request.end_date,
            days=days, weather_info=[], overall_suggestions="备选方案", budget=None,exclusive_tips="系统生成路线时遇到网络波动，本次规划暂时无法提供本地专家的独家避坑建议。"
        )


# ============ 单例导出 ============
_graph_planner = None


async def get_trip_planner_agent() -> GraphTripPlanner:
    """获取单例 (修改为异步，方便框架启动时调用)"""
    global _graph_planner
    if _graph_planner is None:
        await init_mcp_and_discover_tools()
        _graph_planner = GraphTripPlanner()
    return _graph_planner