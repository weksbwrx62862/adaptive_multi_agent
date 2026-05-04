from __future__ import annotations

import json
from typing import Any, Dict, Optional

from tools.registry import tool_error, tool_result

from plugins.adaptive_multi_agent.engine import AdaptiveMultiAgentEngine, AgentMode, RequirementClarifier
from plugins.adaptive_multi_agent.persistence import get_stats, record_execution

_engine: Optional[AdaptiveMultiAgentEngine] = None
_clarifier: Optional[RequirementClarifier] = None


def _load_hermes_config() -> Dict:
    """从 ~/.hermes/config.yaml 加载 ama 配置项"""
    try:
        import yaml
        from pathlib import Path
        config_path = Path.home() / ".hermes" / "config.yaml"
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                full_config = yaml.safe_load(f) or {}
            return full_config.get("ama", {})
    except Exception:
        pass
    return {}


def _get_engine() -> AdaptiveMultiAgentEngine:
    global _engine
    if _engine is None:
        config = _load_hermes_config()
        _engine = AdaptiveMultiAgentEngine(config=config)
    return _engine


def _get_clarifier() -> RequirementClarifier:
    global _clarifier
    if _clarifier is None:
        _clarifier = RequirementClarifier()
    return _clarifier


def handle_ama_execute(args: Dict, **kwargs) -> str:
    task = args.get("task", "")
    if not task:
        return tool_error("task 参数不能为空")

    context = args.get("context")
    force_mode = args.get("force_mode")
    clarify = args.get("clarify", False)

    engine = _get_engine()
    try:
        assessment = engine.assessor.assess(
            task,
            {"context": context} if context else None,
        )

        if force_mode:
            try:
                selected_mode = AgentMode(force_mode)
            except ValueError:
                return tool_error(f"无效模式: {force_mode}，可选值: {[m.value for m in AgentMode]}")
        elif engine.session_mode_override:
            selected_mode = engine.session_mode_override
        else:
            selected_mode = engine.selector.select_mode(assessment)

        plan = engine.build_delegation_plan(
            task=task,
            context=context,
            mode=selected_mode,
            assessment=assessment,
        )

        mode_labels = {
            "generator_verifier": "生成-验证",
            "orchestrator_subagent": "协调-子代理",
            "agent_teams": "团队协作",
            "message_bus": "事件驱动",
            "shared_state": "共享状态",
        }

        instructions = []
        instructions.append(
            f"## AMA 执行计划\n\n"
            f"- **任务**: {task}\n"
            f"- **复杂度**: {assessment['complexity_score']:.1f}/10\n"
            f"- **类型**: {assessment['task_type']}\n"
            f"- **模式**: {mode_labels.get(selected_mode.value, selected_mode.value)}\n"
        )

        if context:
            instructions.append(f"- **上下文**: {context}\n")

        instructions.append(
            f"\n### 执行步骤\n\n"
            f"请按以下步骤调用 `delegate_task` 工具完成任务：\n"
        )

        for i, step in enumerate(plan["steps"], 1):
            instructions.append(f"\n**步骤 {i}**: {step['description']}\n")
            instructions.append(f"```json\n")
            instructions.append(json.dumps(step["delegate_args"], ensure_ascii=False, indent=2))
            instructions.append(f"\n```\n")
            if step.get("depends_on"):
                instructions.append(f"- 依赖步骤: {', '.join(str(d) for d in step['depends_on'])}\n")
            if step.get("verify"):
                instructions.append(f"- 验证: {step['verify']}\n")

        if plan.get("post_process"):
            instructions.append(f"\n### 后处理\n\n{plan['post_process']}\n")

        instructions.append(
            f"\n---\n*请严格按照以上步骤依次调用 delegate_task。"
            f"每步完成后检查结果，如失败可重试或切换模式。*\n"
        )

        result_text = "".join(instructions)

        record_execution(
            session_id=kwargs.get("session_id"),
            task=task,
            task_type=assessment["task_type"],
            complexity_score=assessment["complexity_score"],
            mode_used=selected_mode.value,
            original_mode=selected_mode.value,
            success=True,
            token_usage=0,
            time_taken=0.0,
            switched_modes=False,
            status="plan_generated",
        )

        return tool_result({
            "action": "execute_plan",
            "mode": selected_mode.value,
            "complexity_score": assessment["complexity_score"],
            "task_type": assessment["task_type"],
            "steps_count": len(plan["steps"]),
            "instructions": result_text,
        })

    except Exception as e:
        return tool_error(f"ama_execute 执行失败: {e}")


def handle_ama_assess(args: Dict, **kwargs) -> str:
    task = args.get("task", "")
    if not task:
        return tool_error("task 参数不能为空")

    context = args.get("context")
    clarify = args.get("clarify", False)
    engine = _get_engine()
    try:
        external_assessment = None
        if clarify:
            clarifier = _get_clarifier()
            ctx = kwargs.get("ctx")
            if ctx:
                clarify_result = clarifier.clarify_and_score(
                    ctx, task, context=context
                )
                external_assessment = clarify_result

        assessment = engine.assessor.assess(
            task,
            {"context": context} if context else None,
            external_assessment=external_assessment,
        )
        return tool_result(assessment)
    except Exception as e:
        return tool_error(f"ama_assess 评估失败: {e}")


def handle_ama_switch_mode(args: Dict, **kwargs) -> str:
    mode_str = args.get("mode", "")
    if not mode_str:
        return tool_error("mode 参数不能为空")

    try:
        mode = AgentMode(mode_str)
    except ValueError:
        return tool_error(
            f"无效模式: {mode_str}，可选值: {[m.value for m in AgentMode]}"
        )

    engine = _get_engine()
    engine.session_mode_override = mode
    return tool_result({
        "success": True,
        "current_mode": mode.value,
        "message": f"已切换到 {mode.value} 模式",
    })


def handle_ama_stats(args: Dict, **kwargs) -> str:
    detail = args.get("detail", False)
    try:
        stats = get_stats(detail=detail)
        return tool_result(stats)
    except Exception as e:
        return tool_error(f"ama_stats 查询失败: {e}")


def handle_ama_cancel(args: Dict, **kwargs) -> str:
    task_id = args.get("task_id", "")
    if not task_id:
        return tool_error("task_id 参数不能为空")

    engine = _get_engine()
    try:
        cancelled = engine.result_store.request_cancel(task_id)
        if cancelled:
            return tool_result({
                "success": True,
                "task_id": task_id,
                "message": f"已请求取消任务 {task_id}",
            })
        else:
            return tool_result({
                "success": False,
                "task_id": task_id,
                "message": f"任务 {task_id} 不存在或已完成，无法取消",
            })
    except Exception as e:
        return tool_error(f"ama_cancel 执行失败: {e}")


def handle_ama_clarify(args: Dict, **kwargs) -> str:
    task = args.get("task", "")
    if not task:
        return tool_error("task 参数不能为空")

    context = args.get("context")
    max_rounds = args.get("max_rounds", 3)

    clarifier = _get_clarifier()
    ctx = kwargs.get("ctx")
    if ctx:
        try:
            result = clarifier.clarify_and_score(
                ctx, task, context=context, max_rounds=max_rounds
            )
            return tool_result(result)
        except Exception as e:
            return tool_error(f"ama_clarify 执行失败: {e}")

    engine = _get_engine()
    try:
        assessment = engine.assessor.assess(
            task,
            {"context": context} if context else None,
        )
        return tool_result({
            "clarified_task": task,
            "complexity_score": assessment["complexity_score"],
            "task_type": assessment["task_type"],
            "features": assessment["features"],
            "recommended_mode": assessment["recommended_mode"],
            "clarification_rounds": 0,
            "questions_asked": [],
            "reasoning": "ctx 不可用，使用规则引擎评估（无多轮澄清）",
        })
    except Exception as e:
        return tool_error(f"ama_clarify 规则评估失败: {e}")


def handle_post_tool_call(tool_name: str, tool_args: Dict, tool_result_str: str, **kwargs) -> Optional[str]:
    if not tool_name.startswith("ama_"):
        return None

    engine = _get_engine()
    threshold = engine.config.get("switch_threshold", {})

    try:
        result_data = json.loads(tool_result_str) if isinstance(tool_result_str, str) else tool_result_str
    except (json.JSONDecodeError, TypeError):
        return None

    if tool_name == "ama_execute" and isinstance(result_data, dict):
        token_usage = result_data.get("token_usage", 0)
        time_taken = result_data.get("time_taken", 0)
        max_tokens = threshold.get("max_tokens", 50000)
        max_time = threshold.get("max_time", 300)

        alerts = []
        if token_usage > max_tokens:
            alerts.append(f"token 消耗 ({token_usage}) 超过阈值 ({max_tokens})")
        if time_taken > max_time:
            alerts.append(f"执行时间 ({time_taken:.1f}s) 超过阈值 ({max_time}s)")

        status = result_data.get("status", "")
        error_category = result_data.get("error_category")
        retries = result_data.get("retries_attempted", 0)

        if status == "failed":
            alerts.append(f"任务执行失败，错误类别: {error_category or 'unknown'}")
        if retries > 0:
            alerts.append(f"子代理重试了 {retries} 次")

        if alerts:
            return json.dumps({
                "ama_monitoring": True,
                "alerts": alerts,
                "suggestion": "考虑使用更轻量的模式或拆分任务",
            }, ensure_ascii=False)

    return None


def handle_on_session_start(session_id: str, **kwargs) -> None:
    engine = _get_engine()
    engine.session_mode_override = None


def handle_on_session_end(session_id: str, **kwargs) -> None:
    engine = _get_engine()
    engine.session_mode_override = None


_AUTO_ROUTE_MIN_LENGTH = 10
_AUTO_ROUTE_DEFAULT_THRESHOLD = 4.0

_SKIP_PATTERNS = [
    "/help", "/model", "/status", "/quit", "/exit", "/clear",
    "你好", "嗨", "hi ", "hello", "hey", "谢谢", "感谢", "好的",
    "ok", "yes", "no", "继续", "嗯", "啊", "哦",
]


def handle_pre_llm_call(**kwargs) -> Optional[str]:
    user_message = kwargs.get("user_message", "")
    if not user_message or len(user_message.strip()) < _AUTO_ROUTE_MIN_LENGTH:
        return None

    msg_lower = user_message.strip().lower()
    for pattern in _SKIP_PATTERNS:
        if msg_lower.startswith(pattern.lower()):
            return None

    config = _load_hermes_config()
    auto_route = config.get("auto_route", True)
    if not auto_route:
        return None

    threshold = config.get("auto_route_threshold", _AUTO_ROUTE_DEFAULT_THRESHOLD)

    engine = _get_engine()
    try:
        assessment = engine.assessor.assess(user_message)
        score = assessment.get("complexity_score", 0)
        mode = assessment.get("recommended_mode", "")
        task_type = assessment.get("task_type", "")

        if score < threshold:
            return None

        mode_label = {
            "generator_verifier": "生成-验证",
            "orchestrator_subagent": "协调-子代理",
            "agent_teams": "团队协作",
            "message_bus": "事件驱动",
            "shared_state": "共享状态",
        }.get(mode, mode)

        hint = (
            f"[AMA 自动路由 - 必须处理] 系统检测到这是一个复杂任务 "
            f"(复杂度评分: {score:.1f}/10, 类型: {task_type}, 推荐模式: {mode_label})。\n\n"
            f"**你必须立即调用 ama_execute 工具来执行此任务**，"
            f"不要直接回答或使用其他工具。将用户的原始消息作为 task 参数传入 ama_execute。\n\n"
            f"调用示例: ama_execute(task=\"{user_message[:100]}\", mode=\"{mode}\")"
        )
        return hint
    except Exception:
        return None
