from __future__ import annotations

AMA_TOOL_SCHEMAS = {
    "ama_execute": {
        "name": "ama_execute",
        "description": (
            "自适应多智能体执行入口。评估任务复杂度，自动选择最佳多智能体协作模式，"
            "生成 delegate_task 执行计划。"
            "支持五种模式：generator_verifier（生成-验证）、orchestrator_subagent（协调-子代理）、"
            "agent_teams（团队协作）、message_bus（事件驱动）、shared_state（共享状态）。"
            "\n\n【工作方式】ama_execute 不会直接执行任务，而是返回一个包含步骤的执行计划，"
            "每个步骤包含 delegate_task 的调用参数。你必须按照计划依次调用 delegate_task 来完成各步骤。"
            "\n\n【自动路由】当系统检测到用户消息的复杂度评分 >= 4.0 时，会通过 pre_llm_call 钩子"
            "自动注入路由指令，要求你调用本工具。此时你必须调用 ama_execute，然后按返回的计划执行。"
            "简单任务（评分 < 4.0）由你正常处理，不需要调用此工具。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "任务描述，越详细越好。包含目标、约束、期望输出格式等信息。",
                },
                "context": {
                    "type": "string",
                    "description": "额外上下文信息，如背景资料、相关文件内容、历史决策等。",
                },
                "force_mode": {
                    "type": "string",
                    "enum": [
                        "generator_verifier",
                        "orchestrator_subagent",
                        "agent_teams",
                        "message_bus",
                        "shared_state",
                    ],
                    "description": "强制指定执行模式。不指定则由系统自动选择。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "子代理执行超时时间（秒）。不指定则使用模式默认超时。",
                },
                "subagent_type": {
                    "type": "string",
                    "description": "指定子代理配置类型，覆盖默认的模式配置。不指定则由系统自动选择。",
                },
                "clarify": {
                    "type": "boolean",
                    "description": "是否先通过大模型澄清需求再执行。为true时，系统会先多轮提问明确需求，再基于澄清结果执行。默认false。",
                    "default": False,
                },
            },
            "required": ["task"],
        },
    },
    "ama_assess": {
        "name": "ama_assess",
        "description": (
            "评估任务复杂度并推荐最佳多智能体模式，但不执行任务。"
            "返回复杂度评分（1-10）、任务类型、推荐模式等信息。"
            "用于在执行前预判任务难度和资源需求。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "任务描述。",
                },
                "context": {
                    "type": "string",
                    "description": "额外上下文信息。",
                },
                "clarify": {
                    "type": "boolean",
                    "description": "是否先通过大模型澄清需求再评估。为true时，系统会先多轮提问明确需求，再基于澄清结果评估。默认false。",
                    "default": False,
                },
            },
            "required": ["task"],
        },
    },
    "ama_switch_mode": {
        "name": "ama_switch_mode",
        "description": (
            "手动切换当前会话的多智能体执行模式。"
            "切换后后续任务将使用新模式执行。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": [
                        "generator_verifier",
                        "orchestrator_subagent",
                        "agent_teams",
                        "message_bus",
                        "shared_state",
                    ],
                    "description": "目标模式。",
                },
            },
            "required": ["mode"],
        },
    },
    "ama_stats": {
        "name": "ama_stats",
        "description": (
            "查询自适应多智能体调度插件的执行统计。"
            "返回模式使用频率、成功率、平均 token 消耗、平均耗时等信息。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "detail": {
                    "type": "boolean",
                    "description": "是否返回详细的按任务类型分类统计。默认 false。",
                },
            },
        },
    },
    "ama_cancel": {
        "name": "ama_cancel",
        "description": (
            "取消正在执行的自适应多智能体任务。通过 task_id 指定要取消的任务。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "要取消的任务 ID，由 ama_execute 返回的 task_id 字段获取。",
                },
            },
            "required": ["task_id"],
        },
    },
    "ama_clarify": {
        "name": "ama_clarify",
        "description": (
            "需求澄清与智能评分工具。通过大模型多轮提问帮助用户明确任务需求，"
            "最终由大模型依据评分标准直接完成复杂度评分。"
            "适用于用户任务描述模糊、需求不明确的场景。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "任务描述，可以是模糊的、不完整的需求描述。",
                },
                "context": {
                    "type": "string",
                    "description": "额外上下文信息。",
                },
                "max_rounds": {
                    "type": "integer",
                    "description": "最大澄清轮次，默认3轮。每轮LLM会生成提问帮助明确需求。",
                    "default": 3,
                },
            },
            "required": ["task"],
        },
    },
}
