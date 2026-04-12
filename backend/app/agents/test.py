"""基于 LangGraph 的多智能体旅行规划系统 (优化重构版)"""

import json
import os
import asyncio
import aiohttp
from contextlib import AsyncExitStack
from typing import Dict, Any, List, TypedDict, Literal, Optional
from dotenv import load_dotenv

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import interrupt, Command
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage, ToolMessage
from langchain_core.output_parsers import PydanticOutputParser
from pydantic import BaseModel, Field

from mcp.client.sse import sse_client
from mcp.client.session import ClientSession

from ..models.schemas import TripRequest, TripPlan, DayPlan
from ..config import get_settings
from ..memory.qdrant_manager import QdrantSemanticMemory
from ..memory.episodic_manager import EpisodicMemoryManager

# ==========================================
# 全局变量与 MCP 客户端
# ==========================================
_exit_stack = AsyncExitStack()
_mcp_session: ClientSession = None
_dynamic_openai_tools: List[dict] = []

#初始化MCP工具,获取工具列表
async def init_mcp_and_discover_tools():
    global _mcp_session, _dynamic_openai_tools
    if _mcp_session is None:
        settings = get_settings()
        url = f"https://mcp.amap.com/sse?key={settings.amap_api_key}"
        try:
            sse_transport = await _exit_stack.enter_async_context(sse_client(url))
            read_stream, write_stream = sse_transport
            _mcp_session = await _exit_stack.enter_async_context(ClientSession(read_stream, write_stream))
            await _mcp_session.initialize()

            mcp_tools_response = await _mcp_session.list_tools()
            for t in mcp_tools_response.tools:
                _dynamic_openai_tools.append({
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.inputSchema
                    }
                })
            print(f"✅ 成功加载 {len(_dynamic_openai_tools)} 个 MCP 工具")
        except Exception as e:
            print(f"❌ MCP 初始化失败: {str(e)}")
            raise e


# ==========================================
# 数据模型与状态定义 (State)
# ==========================================
class SelectedPOIs(BaseModel):
    attractions: List[str] = Field(description="景点具体名称列表")
    restaurants: List[str] = Field(description="餐厅具体名称列表")
    hotels: List[str] = Field(description="住宿具体名称列表")


class OptimizedQueries(BaseModel):
    queries: List[str] = Field(description="用于向量检索的具体查询语句列表(2-3条)")


class CriticOutput(BaseModel):
    geo_score: int = Field(description="地理合理性评分 0-10")
    tier_score: int = Field(description="消费层级匹配度评分 0-10")
    preference_score: int = Field(description="偏好匹配度评分 0-10")
    should_revise: bool = Field(description="是否需要打回重做")
    revision_focus: str = Field(description="若需重做，指出具体问题；若通过填'无'")
    critique: str = Field(description="AI 综合评语")


class RefineIntent(BaseModel):
    intent_type: str = Field(description="意图类型")
    new_spending_tier: Optional[str] = Field(default=None, description="新消费层级")
    resume_from: str = Field(description="路由目标: poi_selector/master_planner/rag_expert/end")


class TripGraphState(TypedDict):
    # 1. 基础信息
    request: TripRequest
    user_id: str
    chat_history: List[Any]
    spending_tier: str

    # 2. 记忆上下文
    rag_knowledge: str
    user_memory: str

    # 3. 核心流转数据
    selected_pois: SelectedPOIs
    mcp_data: str
    final_plan: dict

    # 4. 纠错与控制流
    critic_feedback: str  # 记录质检打回的具体原因
    critic_scores: dict
    revision_count: int
    resume_from: str


# ==========================================
# 核心图引擎 (LangGraph)
# ==========================================
class GraphTripPlanner:
    def __init__(self):
        load_dotenv()
        settings = get_settings()

        actual_model = os.getenv("LLM_MODEL_ID") or settings.openai_model

        # 兼容性备用模型列表
        self.fallback_models = [
            actual_model,
            "Qwen/Qwen2.5-7B-Instruct",
            "deepseek-ai/DeepSeek-V3"
        ]

        self.base_llm = ChatOpenAI(
            model=actual_model,
            api_key=os.getenv("LLM_API_KEY") or settings.openai_api_key,
            base_url=os.getenv("LLM_BASE_URL") or settings.openai_base_url,
            temperature=0.4,
            max_retries=2
        )

        self.semantic_memory = QdrantSemanticMemory(collection_name="travel_guide")
        self.episodic_memory = EpisodicMemoryManager()
        self.checkpointer = MemorySaver()
        self.output_parser = PydanticOutputParser(pydantic_object=TripPlan)

        if _dynamic_openai_tools:
            self.llm_with_tools = self.base_llm.bind_tools(_dynamic_openai_tools)
        else:
            self.llm_with_tools = self.base_llm

        self.app = self._build_graph()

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
            lambda state: "revise" if state.get("critic_feedback") else "enrich_images",
            {"revise": "poi_selector", "enrich_images": "image_enrich"}
        )

        workflow.add_edge("image_enrich", "await_refinement")
        workflow.add_edge("await_refinement", "refine_agent")

        workflow.add_conditional_edges(
            "refine_agent",
            lambda state: state.get("resume_from", "end"),
            {"poi_selector": "poi_selector", "master_planner": "master_planner", "rag_expert": "rag_expert", "end": END}
        )
        return workflow.compile(checkpointer=self.checkpointer)

    def _extract_json_str(self, response: str) -> str:
        """JSON 清洗工具 (已修复 Markdown 截断 Bug)"""
        try:
            marker_json = "`" * 3 + "json"
            marker_plain = "`" * 3
            if marker_json in response:
                return response[response.find(marker_json) + 7: response.rfind(marker_plain)].strip()
            elif marker_plain in response:
                return response[response.find(marker_plain) + 3: response.rfind(marker_plain)].strip()
            elif "{" in response and "}" in response:
                return response[response.find("{"): response.rfind("}") + 1]
            return response
        except Exception:
            return response

    # ---------------- 节点执行逻辑 ----------------

    async def _node_knowledge_retrieval(self, state: TripGraphState):
        print("🕵️‍♂️ [本地向导节点] 正在分析用户意图并重写检索词...")
        request_obj = state['request']
        city = getattr(request_obj, 'city', '')
        prefs = getattr(request_obj, 'preferences', [])
        free_text = getattr(request_obj, 'free_text_input', '')
        user_id = state.get('user_id', 'default_guest')

        current_intent = f"去 {city}，偏好：{prefs}，要求：{free_text}"
        user_memory = self.episodic_memory.recall_lessons(user_id, current_intent)

        parser = PydanticOutputParser(pydantic_object=OptimizedQueries)
        rewrite_prompt = f"""提取以下需求生成2-3条查询语句(包含城市名)。
        需求：目的地:{city}, 偏好:{prefs}, 补充:{free_text}
        {parser.get_format_instructions()}"""

        try:
            res = await self.base_llm.ainvoke([SystemMessage(content=rewrite_prompt)])
            search_queries = parser.parse(self._extract_json_str(res.content)).queries
            print(f"重写后的查询:{search_queries}")
        except Exception:
            search_queries = [f"{city} 旅游攻略 避坑指南 {prefs} {free_text}"]

        results = await asyncio.gather(
            *[self.semantic_memory.search_knowledge_async(q, k=2) for q in search_queries]
        )
        seen_ids, unique_chunks = set(), []
        for query_result in results:
            for doc_id, content in query_result:
                if doc_id not in seen_ids:
                    seen_ids.add(doc_id)
                    unique_chunks.append(content)
        rag_knowledge = "\n\n".join(unique_chunks)

        return {"rag_knowledge": rag_knowledge, "user_memory": user_memory}

    async def _node_poi_selector(self, state: TripGraphState):
        print("🎯 [选品专家] 正在结合私有攻略与用户偏好，精准挑选地点...")
        request_obj = state['request']
        city = getattr(request_obj, 'city', '')

        # 提取动态上下文
        chat_hist = state.get("chat_history", [])
        latest_user_msg = chat_hist[-1].content if chat_hist else "无补充"
        critic_feedback = state.get("critic_feedback", "")

        parser = PydanticOutputParser(pydantic_object=SelectedPOIs)

        sys_prompt = f"""你是一名严谨的目的地选品专家。请挑选具体的景点、餐厅和酒店名称。
        【城市限制】：必须在 {city} 范围内。
        【消费层级】：{state.get('spending_tier', '舒适型')}

        【用户最新指令】(极高优先级)
        用户明确表示："{latest_user_msg}"
        如果你需要修改地点，请优先满足该指令。

        【系统质检打回记录】
        {critic_feedback if critic_feedback else "无"}
        (注: 若存在打回记录，说明你上一次选品有误，必须纠正)

        【用户历史教训】
        {state.get('user_memory', '无')}

        【本地私有攻略】
        {state.get('rag_knowledge', '无')}

        {parser.get_format_instructions()}"""

        try:
            res = await self.base_llm.ainvoke([SystemMessage(content=sys_prompt)])
            poi = parser.parse(self._extract_json_str(res.content))
            print("[INFO]:_node_poi_selector")
            print(poi)
            return {"selected_pois": poi}
        except Exception:
            return {"selected_pois": SelectedPOIs(attractions=[], restaurants=[], hotels=[])}

    async def _node_gather_info(self, state: TripGraphState):
        print("🌐 [信息收集节点] 正在调用高德 MCP 获取精确坐标与天气...")
        pois = state.get('selected_pois')
        city = getattr(state['request'], 'city', '')

        attractions = ", ".join(pois.attractions) if pois and pois.attractions else "无"
        restaurants = ", ".join(pois.restaurants) if pois and pois.restaurants else "无"
        hotels = ", ".join(pois.hotels) if pois and pois.hotels else "无"

        mcp_prompt = f"查询 {city} 天气。依次查询以下地点的经纬度与信息: 景点({attractions}), 餐厅({restaurants}), 酒店({hotels})。整合后返回。"

        messages = [HumanMessage(content=mcp_prompt)]
        mcp_data = ""

        try:
            for _ in range(3):
                response = await self.llm_with_tools.ainvoke(messages)
                messages.append(response)

                if not response.tool_calls:
                    mcp_data = response.content
                    break

                for tc in response.tool_calls:
                    print(f"调用工具:{tc["name"]},参数{tc["args"]}")
                    mcp_result = await _mcp_session.call_tool(tc["name"], tc["args"])
                    content = f"查询失败: {mcp_result.content}" if getattr(mcp_result, 'isError', False) else str(
                        mcp_result.content)
                    messages.append(ToolMessage(content=content, tool_call_id=tc["id"]))
                    await asyncio.sleep(0.5)
            else:
                final_res = await self.base_llm.ainvoke(
                    messages + [HumanMessage(content="停止调用工具，直接基于已有数据总结。")])
                mcp_data = final_res.content
        except Exception as e:
            mcp_data = f"MCP查询异常: {str(e)}"

        return {"mcp_data": mcp_data}

    async def _node_planner(self, state: TripGraphState):
        print("📋 [执行中] 结构化业务数据组装排期 (Planner)...")
        request_obj = state['request']
        chat_hist = state.get("chat_history", [])
        latest_user_msg = chat_hist[-1].content if chat_hist else "无补充"

        context = f"""
        【基本信息】
        城市: {getattr(request_obj, 'city', '')} | 日期: {getattr(request_obj, 'start_date', '')}至{getattr(request_obj, 'end_date', '')}
        天数: {getattr(request_obj, 'travel_days', 3)} | 层级: {state.get('spending_tier', '舒适型')}

        【用户最新指令与反馈】(极高优先级)
        用户最新指令："{latest_user_msg}"
        系统质检提醒: "{state.get('critic_feedback', '')}"

        【排期强制约束】
        1. 必须优先服从用户的最新指令。如果用户要求调换天数节奏，必须照做。
        2. 只能从以下选定清单中排期: {state.get('selected_pois', {})}
        3. 结合用户历史教训排期节奏: {state.get('user_memory', '')}

        【客观数据参考】
        高德数据: {state.get('mcp_data', '')}
        私有攻略: {state.get('rag_knowledge', '')}

        {self.output_parser.get_format_instructions()}"""

        try:
            res = await self.base_llm.ainvoke(
                [SystemMessage(content="你是结构化排期总监。"), HumanMessage(content=context)])
            trip_plan_obj = self.output_parser.parse(self._extract_json_str(res.content))
            return {"final_plan": trip_plan_obj}
        except Exception as e:
            # 极简的原生纠错
            fix_prompt = f"原JSON格式错误:{str(e)}\n原始内容:{res.content}\n请直接返回修复后的纯JSON。"
            try:
                fix_res = await self.base_llm.ainvoke([HumanMessage(content=fix_prompt)])
                return {"final_plan": self.output_parser.parse(self._extract_json_str(fix_res.content))}
            except Exception as retry_e:
                raise retry_e

    async def _node_qa_auditor(self, state: TripGraphState):
        print("🕵️‍♂️ [质检总监] 正在进行多维度结构化审计...")
        current_count = state.get('revision_count', 0)
        if current_count >= 2:
            return {"critic_feedback": "", "revision_count": current_count + 1}

        target_city = getattr(state['request'], 'city', '')
        spending_tier = state.get('spending_tier', '舒适型')
        parser = PydanticOutputParser(pydantic_object=CriticOutput)

        audit_prompt = f"""审查以下行程。城市:{target_city}, 层级:{spending_tier}。
        地理分数(是否存在于该城市), 层级分数, 偏好分数。分数<6打回重做。
        行程: {state.get('final_plan', {})}
        {parser.get_format_instructions()}"""

        try:
            res = await self.base_llm.ainvoke([SystemMessage(content=audit_prompt)])
            critic = parser.parse(self._extract_json_str(res.content))
            critic_dict = critic.model_dump() if hasattr(critic, 'model_dump') else critic.dict()

            if critic.should_revise:
                return {"critic_feedback": critic.revision_focus, "revision_count": current_count + 1,
                        "critic_scores": critic_dict}
            return {"critic_feedback": "", "revision_count": current_count + 1, "critic_scores": critic_dict}
        except Exception:
            return {"critic_feedback": "", "revision_count": current_count + 1}

    async def _node_image_enricher(self, state: TripGraphState):
        print("🎨 [视觉包装节点] 正在为行程拉取高清配图...")
        plan_dict = state.get('final_plan', {})
        if hasattr(plan_dict, 'model_dump'):
            plan_dict = plan_dict.model_dump()
        elif hasattr(plan_dict, 'dict'):
            plan_dict = plan_dict.dict()

        async def fetch_image(session, query):
            return "[https://images.unsplash.com/photo-1488085061387-422e29b40080?q=80&w=800&auto=format&fit=crop](https://images.unsplash.com/photo-1488085061387-422e29b40080?q=80&w=800&auto=format&fit=crop)"

        async with aiohttp.ClientSession() as session:
            tasks = [fetch_image(session, f"{plan_dict.get('city', '')} {attr.get('name', '')}")
                     for day in plan_dict.get('days', []) for attr in day.get('attractions', [])]
            if tasks:
                urls = await asyncio.gather(*tasks)
                idx = 0
                for day in plan_dict.get('days', []):
                    for attr in day.get('attractions', []):
                        attr['image_url'] = urls[idx]
                        idx += 1
        return {"final_plan": plan_dict}

    async def _node_await_refinement(self, state: TripGraphState):
        print("⏸️ [等待精修] 行程已生成，等待用户指令...")
        user_input = interrupt("等待用户精修指令")
        history = list(state.get("chat_history", []))
        history.append(HumanMessage(content=user_input))
        return {"chat_history": history}

    async def _node_refine_agent(self, state: TripGraphState):
        print("🎯 [精修路由] 正在分析用户意图...")
        chat_hist = state.get("chat_history", [])
        latest_msg = chat_hist[-1].content if chat_hist else ""

        parser = PydanticOutputParser(pydantic_object=RefineIntent)
        prompt = f"""分析意图: '{latest_msg}'
        - adjust_tier(调整层级): resume_from=poi_selector, 填 new_spending_tier
        - modify_day(修改天数/节奏): resume_from=master_planner
        - add_poi/remove_poi(改地点): resume_from=poi_selector
        - regenerate(重头规划): resume_from=rag_expert
        - end(满意): resume_from=end
        {parser.get_format_instructions()}"""

        try:
            res = await self.base_llm.ainvoke([SystemMessage(content=prompt)])
            intent = parser.parse(self._extract_json_str(res.content))
            updates = {"resume_from": intent.resume_from, "revision_count": 0, "critic_feedback": ""}
            if intent.new_spending_tier: updates["spending_tier"] = intent.new_spending_tier
            return updates
        except Exception:
            return {"resume_from": "rag_expert", "revision_count": 0, "critic_feedback": ""}

    # ---------------- 对外接口 ----------------

    async def plan_trip(self, request: TripRequest, session_id: str) -> dict:
        if not _dynamic_openai_tools:
            await init_mcp_and_discover_tools()
            self.llm_with_tools = self.base_llm.bind_tools(_dynamic_openai_tools)

        initial_state = TripGraphState(
            request=request,
            user_id=getattr(request, 'user_id', 'default_guest'),
            chat_history=[
                HumanMessage(content=f"请规划{request.city}旅行。要求:{getattr(request, 'free_text_input', '')}")],
            spending_tier=request.spending_tier,
            rag_knowledge="", user_memory="", selected_pois=None, mcp_data="", final_plan=None,
            critic_feedback="", critic_scores=None, revision_count=0, resume_from=""
        )

        try:
            result = await self.app.ainvoke(initial_state, config={"configurable": {"thread_id": session_id}})
            return {
                "session_id": session_id, "plan": result.get("final_plan"),
                "critic_scores": result.get("critic_scores"), "consumption_tier": result.get("spending_tier")
            }
        except Exception as e:
            print(f"❌ 首次规划执行异常: {str(e)}")
            return {"session_id": session_id, "plan": self._create_fallback_plan(request)}

    async def refine_trip(self, session_id: str, user_message: str) -> dict:
        result = await self.app.ainvoke(Command(resume=user_message),
                                        config={"configurable": {"thread_id": session_id}})
        return {
            "session_id": session_id, "plan": result.get("final_plan"),
            "critic_scores": result.get("critic_scores"), "consumption_tier": result.get("spending_tier")
        }

    async def get_chat_history(self, session_id: str) -> list:
        state = await self.app.aget_state({"configurable": {"thread_id": session_id}})
        return [{"role": "human" if isinstance(m, HumanMessage) else "ai", "content": m.content}
                for m in state.values.get("chat_history", [])]

    def _create_fallback_plan(self, request: TripRequest) -> TripPlan:
        from datetime import datetime, timedelta
        sd = datetime.strptime(request.start_date, "%Y-%m-%d")
        days = [DayPlan(date=(sd + timedelta(days=i)).strftime("%Y-%m-%d"), day_index=i, description=f"第{i + 1}天",
                        transportation=request.transportation, accommodation=request.accommodation, attractions=[],
                        meals=[])
                for i in range(request.travel_days)]
        return TripPlan(city=request.city, start_date=request.start_date, end_date=request.end_date,
                        days=days, weather_info=[], overall_suggestions="系统网络波动，使用备选方案",
                        exclusive_tips="暂无")


_graph_planner = None


async def get_trip_planner_agent() -> GraphTripPlanner:
    global _graph_planner
    if _graph_planner is None:
        await init_mcp_and_discover_tools()
        _graph_planner = GraphTripPlanner()
    return _graph_planner