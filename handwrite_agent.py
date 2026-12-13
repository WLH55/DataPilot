from typing import Any, Literal

from langchain.agents import AgentState, create_agent
from langchain.agents.middleware import before_model, SummarizationMiddleware
from langchain.chat_models import init_chat_model
from langchain.tools import tool
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage, RemoveMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.pregel._messages import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field


# 方式 1：使用 @tool 装饰器（适合参数简单、直接用函数文档做说明的场景）
@tool
def get_weather(city: str) -> str:
    """查询指定城市的进入天气和气温"""
    mock_db = {
        "北京": "晴，22°C，微风",
        "上海": "多云，25°C，东南风 3 级",
        "东京": "小雨，18°C，建议带伞",
    }
    return mock_db.get(city,f"{city}：晴转多云，20°C（默认模拟数据）")


# 方式 2：使用 StructuredTool + Pydantic（适合多参数、需要严格类型和字段说明的场景）
class DiscountInput(BaseModel):
    price: float = Field(gt=0, description="商品原价，必须大于 0")
    discount_rate: float = Field(gt=0, le=1, description="折扣系数，例如 8 折填 0.8")
    coupon: float = Field(default=0.0, ge=0, description="额外满减优惠券金额，默认为 0")

def _calc_discount_logic(price: float, discount_rate: float, coupon: float = 0.0) -> str:
    final_price = max(0.0, price * discount_rate - coupon)
    return (
        f"原价 {price:.2f} 元，打 {discount_rate * 10:.1f} 折，"
        f"减优惠券 {coupon:.2f} 元，最终应付：{final_price:.2f} 元"
    )
calculate_discount = StructuredTool.from_function(
    func=_calc_discount_logic,
    name="calculate_discount",
    description="计算商品打折并叠加优惠券后的最终价格。",
    args_schema=DiscountInput,
)

# ==============================================================================
# 第二部分：手写 Callback（监听 Agent 内部每一步执行过程）
# ==============================================================================

class AgentTraceCallback(BaseCallbackHandler):
    """自定义回调处理器：在终端打印模型调用、消息条数与工具执行链路。"""

    def on_chat_model_start(
            self,
            serialized: dict[str, Any],
            messages: list[list[Any]],
            **kwargs: Any,
    ) -> None:
        # messages 是二维列表，messages[0] 是本次发给 LLM 的完整上下文消息
        msg_list = messages[0] if messages else []
        print(f"\n[Callback -> 模型开始] 本次传入上下文共 {len(msg_list)} 条消息")

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        # 查看模型本轮是决定“调工具”还是“直接输出回答”
        msg = response.generations[0][0].message
        tool_calls = getattr(msg, "tool_calls", [])
        if tool_calls:
            names = [tc["name"] for tc in tool_calls]
            print(f"[Callback -> 模型决策] 准备调用工具: {names}")
        else:
            print("[Callback -> 模型结束] 生成最终文本回复")

    def on_tool_start(
            self,
            serialized: dict[str, Any],
            input_str: str,
            **kwargs: Any,
    ) -> None:
        tool_name = serialized.get("name", "unknown_tool")
        print(f"[Callback -> 工具启动] {tool_name} | 参数: {input_str}")

    def on_tool_end(self, output: Any, **kwargs: Any) -> None:
        content = getattr(output, "content", output)
        print(f"[Callback -> 工具返回] {content}")

    def on_tool_error(self, error: BaseException, **kwargs: Any) -> None:
        print(f"[Callback -> 工具报错] {error!r}")

# ==============================================================================
# 第三部分：配置 Memory（Window 中间件 + 三种模式组装函数）
# ==============================================================================

def create_window_middleware(max_messages: int = 4):
    """手写滑动窗口记忆（Window）：调用模型前只保留最近 N 条合法消息。"""

    @before_model
    def trim_window_messages(state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        messages = state["messages"]
        if len(messages) <= max_messages:
            return None  # 未超限，直接放行

        # 截取尾部窗口
        recent = messages[-max_messages:]

        # 关键防坑：不能从 ToolMessage 截断，必须从窗口内第一条 HumanMessage 开始保留，
        # 否则模型 API 会因找不到对应的 tool_calls 而报错。
        first_human_idx = next(
            (i for i, m in enumerate(recent) if isinstance(m, HumanMessage)),
            None,
        )
        if first_human_idx is None:
            return None  # 当前窗口全在连续调用工具中，暂不裁剪

        trimmed = recent[first_human_idx:]
        return {
            "messages": [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *trimmed,
            ]
        }

    return trim_window_messages


def build_agent(
    memory_mode: Literal["buffer", "window", "summary"] = "buffer",
    model_name: str = "openai:gpt-5-nano",
):
    """组装 Agent：根据 memory_mode 切换 Buffer / Window / Summary 三种记忆。"""

    # 1. 初始化聊天模型（可替换为 "openai:gpt-4o-mini" / "google_genai:gemini-3.6-flash" 等）
    model = init_chat_model(model_name, temperature=0)

    # 2. 按模式挂载中间件
    middleware = []
    if memory_mode == "buffer":
        # 全量记忆：只靠 checkpointer 保存全部历史，不需要额外裁剪中间件
        pass
    elif memory_mode == "window":
        # 滑动窗口记忆：只保留最近 4 条消息（从 HumanMessage 起算）
        middleware.append(create_window_middleware(max_messages=4))
    elif memory_mode == "summary":
        # 摘要记忆：达到触发阈值后，用模型把旧消息自动总结成摘要，并保留最近 2 条原文
        middleware.append(
            SummarizationMiddleware(
                model=model,
                trigger=("tokens", 300),  # 刻意调低阈值，方便你在几轮对话内就看到摘要生效
                keep=("messages", 2),
            )
        )
    # 3. 创建 Agent（LangChain v1.0 标准入口）
    agent = create_agent(
        model=model,
        tools=[get_weather, calculate_discount],
        system_prompt="你是一个简洁实用的助手。查询天气或计算折后价时，必须优先调用对应工具。",
        middleware=middleware,
        checkpointer=InMemorySaver(),  # 短期记忆的底层存储器
    )
    return agent


# ==============================================================================
# 第四部分：运行多轮对话，验证工具调用 + 记忆 + 回调
# ==============================================================================

def main() -> None:
    # 依次改成 "buffer" / "window" / "summary" 跑一遍，观察 Callback 打印的消息数变化
    memory_mode: Literal["buffer", "window", "summary"] = "buffer"
    print(f"========== 当前运行模式: {memory_mode.upper()} ==========")

    agent = build_agent(memory_mode=memory_mode)

    # thread_id 决定归属哪段会话；callbacks 注入自定义追踪器
    config = {
        "configurable": {"thread_id": "practice-session-01"},
        "callbacks": [AgentTraceCallback()],
    }

    # 连续 4 轮对话：覆盖“记名字 -> 调 @tool -> 调 StructuredTool -> 回忆最早信息”
    test_turns = [
        "你好，我叫阿明，今天准备去东京出差。",
        "帮我查一下东京今天的天气。",
        "我在免税店看中一件原价 1200 元的外套，打 8.5 折，还有 50 元优惠券，折后多少钱？",
        "你还记得我叫什么名字、要去哪里出差吗？",
    ]

    for idx, user_input in enumerate(test_turns, start=1):
        print(f"\n--- 第 {idx} 轮 | 用户: {user_input} ---")
        result = agent.invoke(
            {"messages": [{"role": "user", "content": user_input}]},
            config=config,
        )
        # 取状态中最后一条 AI 消息打印
        final_msg = result["messages"][-1]
        print(f"助手回复: {final_msg.content}")

    # 如果想改成自己手动输入聊天，把上面 for 循环注释掉，取消下面代码的注释：
    # while True:
    #     user_input = input("\n你: ").strip()
    #     if user_input.lower() in {"exit", "quit"}:
    #         break
    #     result = agent.invoke(
    #         {"messages": [{"role": "user", "content": user_input}]},
    #         config=config,
    #     )
    #     print(f"助手: {result['messages'][-1].content}")


if __name__ == "__main__":
    main()