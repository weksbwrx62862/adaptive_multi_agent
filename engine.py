from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from plugins.adaptive_multi_agent.persistence import (
    load_performance,
    record_execution,
    save_performance,
)
from plugins.adaptive_multi_agent.subagent import (
    AgentMode,
    CircuitBreaker,
    RetryPolicy,
    SubagentConfig,
    SubagentRegistry,
    SubagentResult,
    SubagentStatus,
    TaskResultStore,
)


MODE_UPGRADE_ORDER = [
    AgentMode.GENERATOR_VERIFIER,
    AgentMode.ORCHESTRATOR_SUBAGENT,
    AgentMode.AGENT_TEAMS,
    AgentMode.MESSAGE_BUS,
    AgentMode.SHARED_STATE,
]

DEFAULT_EVENT_TOPOLOGY = {
    "events": ["task_start", "data_received", "result_ready"],
    "subscribers": {
        "task_start": ["planner", "researcher"],
        "data_received": ["analyzer", "processor"],
        "result_ready": ["validator"],
    },
    "transitions": {
        "task_start": "data_received",
        "data_received": "result_ready",
    },
}

CLARIFY_PROMPT_TEMPLATE = """你是一个任务需求分析专家。用户给出了一个任务描述，你需要判断需求是否足够明确，如果不明确则提出澄清问题。

## 评分标准（7个特征维度）

| 特征 | 说明 | 加分 | 示例关键词 |
|------|------|------|-----------|
| has_explicit_verification | 是否需要验证/检查结果 | +0.5 | 验证、检查、测试、verify、validate |
| needs_parallelism | 是否需要并行处理 | +2.0 | 并行、同时、批量、parallel、concurrent |
| has_roles | 是否涉及多角色分工 | +1.5 | 角色、分工、团队、role、team |
| is_event_driven | 是否是事件驱动 | +1.0 | 事件、监控、实时、event、monitor |
| needs_collaboration | 是否需要协作 | +2.0 | 协作、共同、collaborate、together |
| iterative_potential | 是否需要迭代改进 | +1.0 | 迭代、改进、循环、iterate、refine |
| requires_shared_knowledge | 是否需要共享知识 | +1.0 | 共享、知识库、整合、shared、integrate |

评分公式：基础分 1.0 + 各特征加分（上限 10.0）
任务类型：code_generation / research / fact_checking / software_dev / event_driven / default
模式映射：score≤3→generator_verifier, 3<score≤6→orchestrator_subagent, 6<score≤8→agent_teams, score>8→shared_state/message_bus

## 你的任务

1. 分析用户描述中哪些特征维度信息缺失或不明确
2. 如果需求已充分明确（能确定大部分特征维度），设置 needs_clarification=false
3. 如果需求不明确，生成 2-4 个简洁的澄清问题

## 输出格式（严格 JSON）

```json
{{{{
  "needs_clarification": true/false,
  "questions": ["问题1", "问题2"],
  "extracted_features": {{{{
    "has_explicit_verification": false,
    "needs_parallelism": false,
    "has_roles": false,
    "is_event_driven": false,
    "needs_collaboration": false,
    "iterative_potential": false,
    "requires_shared_knowledge": false
  }}}},
  "clarified_task": "补充完善后的任务描述",
  "reasoning": "简要说明你的判断依据"
}}}}
```

## 用户任务描述
{task_description}

## 额外上下文
{context}

## 历史问答
{previous_qa}"""

SCORE_PROMPT_TEMPLATE = """你是一个任务复杂度评分专家。请根据以下评分标准，对任务进行精确评分。

## 评分标准

### 7个特征维度

| 特征 | 说明 | 加分 | 判断依据 |
|------|------|------|---------|
| has_explicit_verification | 是否需要验证/检查结果 | +0.5 | 任务中是否明确要求验证、测试、检查结果 |
| needs_parallelism | 是否需要并行处理 | +2.0 | 任务是否需要同时处理多个子任务或数据 |
| has_roles | 是否涉及多角色分工 | +1.5 | 任务是否需要不同角色（如PM/开发/测试）协作 |
| is_event_driven | 是否是事件驱动 | +1.0 | 任务是否涉及事件监听、实时监控、消息通知 |
| needs_collaboration | 是否需要协作 | +2.0 | 任务是否需要多个参与者共同完成 |
| iterative_potential | 是否需要迭代改进 | +1.0 | 任务是否需要多轮迭代、逐步优化 |
| requires_shared_knowledge | 是否需要共享知识 | +1.0 | 任务是否需要整合多个知识源或共享状态 |

### 评分公式
基础分 = 1.0
最终分 = min(基础分 + 各特征加分, 10.0)

### 任务类型
- code_generation: 代码生成（代码、函数、实现）
- research: 研究调研（分析、搜索、资料）
- fact_checking: 事实验证（验证、检查、确认）
- software_dev: 软件开发（项目、开发、测试、部署）
- event_driven: 事件驱动（监控、警报、实时）
- default: 默认类型

### 模式映射规则
- score ≤ 3: generator_verifier（生成-验证）
- 3 < score ≤ 6: orchestrator_subagent（协调-子代理）
- 6 < score ≤ 8: agent_teams（团队协作）
- score > 8: shared_state 或 message_bus

## 任务描述（经澄清后）
{clarified_task}

## 额外上下文
{context}

## 澄清历史
{clarification_history}

## 输出格式（严格 JSON）

```json
{{{{
  "complexity_score": 5.5,
  "task_type": "code_generation",
  "features": {{{{
    "has_explicit_verification": true,
    "needs_parallelism": false,
    "has_roles": false,
    "is_event_driven": false,
    "needs_collaboration": false,
    "iterative_potential": false,
    "requires_shared_knowledge": false
  }}}},
  "recommended_mode": "orchestrator_subagent",
  "clarified_task": "完整清晰的任务描述",
  "reasoning": "评分依据说明"
}}}}
```"""


class TaskComplexityAssessor:

    TASK_PATTERNS = {
        "code_generation": [
            "代码", "生成", "函数", "class", "def", "写代码",
            "code", "generate", "function", "implement", "write code",
        ],
        "research": [
            "研究", "调研", "分析", "搜索", "资料",
            "research", "investigate", "analyze", "search", "review",
        ],
        "fact_checking": [
            "验证", "检查", "事实", "正确", "错误",
            "verify", "check", "fact", "correct", "validate",
        ],
        "software_dev": [
            "项目", "开发", "实现", "测试", "发布",
            "project", "develop", "implement", "test", "deploy", "build",
        ],
        "event_driven": [
            "监控", "警报", "事件", "实时", "通知",
            "monitor", "alert", "event", "realtime", "notification",
        ],
    }

    FEATURE_KEYWORDS = {
        "has_explicit_verification": [
            "验证", "检查", "测试", "标准", "规范",
            "verify", "check", "test", "standard", "validate",
        ],
        "needs_parallelism": [
            "同时", "并行", "多个", "分别", "批量",
            "parallel", "concurrent", "multiple", "batch", "simultaneously",
        ],
        "has_roles": [
            "角色", "分工", "负责", "团队",
            "role", "assign", "responsible", "team",
        ],
        "is_event_driven": [
            "事件", "监控", "警报", "实时", "监听",
            "event", "monitor", "alert", "realtime", "listen",
        ],
        "needs_collaboration": [
            "协作", "一起", "共同", "互相",
            "collaborate", "together", "joint", "cooperative",
        ],
        "iterative_potential": [
            "迭代", "改进", "循环", "多次",
            "iterate", "improve", "loop", "refine",
        ],
        "requires_shared_knowledge": [
            "共享", "知识库", "整合", "综合",
            "shared", "knowledge base", "integrate", "synthesize",
        ],
    }

    # 否定前缀词：当这些词紧邻关键词时，该关键词匹配无效
    NEGATION_PREFIXES = [
        "不", "没", "无", "非", "未", "别", "勿", "莫",
        "not", "no", "non", "un", "dis", "never", "without",
    ]

    # 否定词和关键词之间允许出现的助动词/连接词
    NEGATION_BRIDGE_WORDS = [
        "需", "需要", "要", "用", "必", "会", "能", "得", "是",
        "必", "须", "该", "应", "可", "经", "经过", "被",
    ]

    def assess(
        self,
        task_description: str,
        context: Optional[Dict] = None,
        external_assessment: Optional[Dict] = None,
    ) -> Dict:
        if external_assessment:
            return {
                "complexity_score": external_assessment.get("complexity_score", 3.0),
                "task_type": external_assessment.get("task_type", "default"),
                "estimated_tokens": self._estimate_tokens(
                    external_assessment.get("features", {}),
                    external_assessment.get("complexity_score", 3.0),
                ),
                "features": external_assessment.get("features", {}),
                "recommended_mode": external_assessment.get(
                    "recommended_mode", "orchestrator_subagent"
                ),
            }

        features = self._extract_features(task_description, context)
        complexity_score = self._calculate_score(features, task_description)
        task_type = self._identify_task_type(task_description)
        estimated_tokens = self._estimate_tokens(features, complexity_score)
        recommended_mode = self._preliminary_recommendation(
            complexity_score, task_type, features
        )

        return {
            "complexity_score": complexity_score,
            "task_type": task_type,
            "estimated_tokens": estimated_tokens,
            "features": {k: v for k, v in features.items() if isinstance(v, (bool, int, float))},
            "recommended_mode": recommended_mode.value,
        }

    def _extract_features(self, task_description: str, context: Optional[Dict]) -> Dict:
        combined = (task_description + " " + str(context or "")).lower()

        features = {}
        for feature_name, keywords in self.FEATURE_KEYWORDS.items():
            features[feature_name] = self._keyword_match(combined, keywords)

        features["context_size"] = len(str(context or ""))
        features["uncertainty_level"] = self._assess_uncertainty(task_description)
        features["task_length"] = len(task_description)
        return features

    def _keyword_match(self, text: str, keywords: List[str]) -> bool:
        """关键词匹配，带否定前缀过滤"""
        for kw in keywords:
            idx = text.find(kw)
            while idx != -1:
                if idx == 0 or not self._is_negated(text, idx, kw):
                    return True
                idx = text.find(kw, idx + len(kw))
        return False

    def _is_negated(self, text: str, idx: int, keyword: str) -> bool:
        """检查关键词是否被否定前缀修饰（支持中文隔词否定）"""
        # 检查关键词前方 1-6 个字符内是否有否定词
        prefix_start = max(0, idx - 6)
        prefix = text[prefix_start:idx]
        for neg in self.NEGATION_PREFIXES:
            neg_idx = prefix.find(neg)
            if neg_idx == -1:
                continue
            # 否定词和关键词之间的内容
            gap = prefix[neg_idx + len(neg):]
            # 如果中间内容为空或仅包含助动词/连接词，则视为否定
            if not gap:
                return True
            gap_stripped = gap.strip()
            if not gap_stripped:
                return True
            # 检查中间内容是否全部由助动词组成
            all_bridge = True
            remaining = gap_stripped
            for bridge in sorted(self.NEGATION_BRIDGE_WORDS, key=len, reverse=True):
                while bridge in remaining:
                    remaining = remaining.replace(bridge, "", 1)
            if not remaining.strip():
                return True
        return False

    def _calculate_score(self, features: Dict, task_description: str) -> float:
        score = 1.0
        if features["needs_parallelism"]:
            score += 2.0
        if features["has_roles"]:
            score += 1.5
        if features["is_event_driven"]:
            score += 1.0
        if features["needs_collaboration"]:
            score += 2.0
        if features["requires_shared_knowledge"]:
            score += 1.0
        if features["has_explicit_verification"]:
            score += 0.5
        if features["iterative_potential"]:
            score += 1.0
        score += features["uncertainty_level"] * 0.3
        if len(task_description) > 500:
            score += 1.0
        if len(task_description) > 1000:
            score += 1.0
        return min(score, 10.0)

    def _assess_uncertainty(self, task_description: str) -> int:
        vague_words = [
            "可能", "大概", "也许", "或许", "看看", "试试", "研究下", "探索",
            "maybe", "perhaps", "possibly", "explore", "investigate",
        ]
        return min(sum(1 for w in vague_words if w in task_description), 5)

    def _identify_task_type(self, task_description: str) -> str:
        lower = task_description.lower()
        for task_type, keywords in self.TASK_PATTERNS.items():
            if self._keyword_match(lower, keywords):
                return task_type
        return "default"

    def _estimate_tokens(self, features: Dict, complexity_score: float) -> int:
        base = 1000
        multiplier = 1 + (complexity_score / 5)
        return int(base * multiplier)

    def _preliminary_recommendation(
        self, score: float, task_type: str, features: Dict
    ) -> AgentMode:
        if features["is_event_driven"]:
            return AgentMode.MESSAGE_BUS
        if features["requires_shared_knowledge"] and score > 7:
            return AgentMode.SHARED_STATE
        if features["has_explicit_verification"] and score < 5:
            return AgentMode.GENERATOR_VERIFIER
        if features["has_roles"] and score > 6 and score <= 8:
            return AgentMode.AGENT_TEAMS
        if features["needs_collaboration"] and score > 6 and score <= 8:
            return AgentMode.AGENT_TEAMS
        if score <= 3:
            return AgentMode.GENERATOR_VERIFIER
        elif score <= 6:
            return AgentMode.ORCHESTRATOR_SUBAGENT
        elif score <= 8:
            return AgentMode.AGENT_TEAMS
        else:
            return AgentMode.SHARED_STATE


class RequirementClarifier:
    """多轮需求澄清 + LLM 评分"""

    def clarify_and_score(
        self,
        ctx,
        task_description: str,
        context: Optional[str] = None,
        max_rounds: int = 3,
        **kwargs,
    ) -> Dict:
        previous_qa = []
        questions_asked = []
        clarified_task = task_description

        for round_num in range(max_rounds):
            prompt = self._build_clarify_prompt(
                task_description, context, previous_qa
            )
            sr = ctx.dispatch_tool("delegate_task", {"goal": prompt}, **kwargs)
            raw = sr if isinstance(sr, str) else str(sr)
            clarify_result = self._parse_clarify_response(raw)

            if not clarify_result.get("needs_clarification", False):
                clarified_task = clarify_result.get("clarified_task", clarified_task)
                break

            questions = clarify_result.get("questions", [])
            questions_asked.extend(questions)

            for q in questions:
                previous_qa.append({"question": q, "answer": ""})

            clarified_task = clarify_result.get("clarified_task", clarified_task)

            if self._is_sufficient(previous_qa, clarify_result.get("extracted_features", {})):
                break

        score_prompt = self._build_score_prompt(
            task_description, context, previous_qa, clarified_task
        )
        sr2 = ctx.dispatch_tool("delegate_task", {"goal": score_prompt}, **kwargs)
        raw2 = sr2 if isinstance(sr2, str) else str(sr2)
        score_result = self._parse_score_response(raw2)

        return {
            "clarified_task": score_result.get("clarified_task", clarified_task),
            "complexity_score": score_result.get("complexity_score", 3.0),
            "task_type": score_result.get("task_type", "default"),
            "features": score_result.get("features", {}),
            "recommended_mode": score_result.get("recommended_mode", "orchestrator_subagent"),
            "clarification_rounds": len(previous_qa),
            "questions_asked": questions_asked,
            "reasoning": score_result.get("reasoning", ""),
        }

    def _build_clarify_prompt(
        self,
        task_description: str,
        context: Optional[str],
        previous_qa: List[Dict],
    ) -> str:
        qa_text = ""
        for qa in previous_qa:
            qa_text += f"问: {qa['question']}\n"
            if qa.get("answer"):
                qa_text += f"答: {qa['answer']}\n"
            else:
                qa_text += "答: (待用户回答)\n"

        return CLARIFY_PROMPT_TEMPLATE.format(
            task_description=task_description,
            context=context or "无",
            previous_qa=qa_text or "无",
        )

    def _build_score_prompt(
        self,
        task_description: str,
        context: Optional[str],
        previous_qa: List[Dict],
        clarified_task: str,
    ) -> str:
        history_text = ""
        for qa in previous_qa:
            history_text += f"问: {qa['question']}\n答: {qa.get('answer', '(待回答)')}\n"

        return SCORE_PROMPT_TEMPLATE.format(
            clarified_task=clarified_task or task_description,
            context=context or "无",
            clarification_history=history_text or "无",
        )

    @staticmethod
    def _parse_clarify_response(llm_response: str) -> Dict:
        json_match = re.search(r'```json\s*(.*?)\s*```', llm_response, re.DOTALL)
        if json_match:
            try:
                data = json.loads(json_match.group(1))
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                pass

        try:
            data = json.loads(llm_response)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass

        return {
            "needs_clarification": True,
            "questions": ["请更详细地描述您的任务目标"],
            "extracted_features": {},
            "clarified_task": llm_response,
        }

    @staticmethod
    def _parse_score_response(llm_response: str) -> Dict:
        json_match = re.search(r'```json\s*(.*?)\s*```', llm_response, re.DOTALL)
        if json_match:
            try:
                data = json.loads(json_match.group(1))
                if isinstance(data, dict) and "complexity_score" in data:
                    return data
            except json.JSONDecodeError:
                pass

        try:
            data = json.loads(llm_response)
            if isinstance(data, dict) and "complexity_score" in data:
                return data
        except json.JSONDecodeError:
            pass

        return {
            "complexity_score": 3.0,
            "task_type": "default",
            "features": {},
            "recommended_mode": "orchestrator_subagent",
            "clarified_task": "",
            "reasoning": "LLM 评分解析失败，使用默认值",
        }

    @staticmethod
    def _is_sufficient(previous_qa: List[Dict], features: Dict) -> bool:
        if not features:
            return False
        determined = sum(1 for v in features.values() if isinstance(v, bool))
        return determined >= 5


class ModeSelectionEngine:

    def __init__(self, circuit_breakers: Optional[Dict] = None):
        self.historical_performance: Dict[str, Dict[str, Dict]] = load_performance()
        self.circuit_breakers = circuit_breakers or {}

    def select_mode(self, assessment: Dict, context: Optional[Dict] = None) -> AgentMode:
        score = assessment["complexity_score"]
        task_type = assessment["task_type"]
        features = assessment["features"]

        candidates = self._apply_rules(score, task_type, features)
        available = [m for m in candidates if self._is_mode_available(m)]
        if not available:
            available = candidates
        return self._select_best_performer(available, task_type)

    def _is_mode_available(self, mode: AgentMode) -> bool:
        cb = self.circuit_breakers.get(mode)
        if cb is None:
            return True
        return cb.is_available()

    def _apply_rules(
        self, complexity_score: float, task_type: str, features: Dict
    ) -> List[AgentMode]:
        if features.get("has_explicit_verification") and complexity_score < 5:
            return [AgentMode.GENERATOR_VERIFIER]
        if features.get("is_event_driven"):
            return [AgentMode.MESSAGE_BUS]
        if features.get("requires_shared_knowledge") and complexity_score > 7:
            return [AgentMode.SHARED_STATE]
        if features.get("has_roles") and complexity_score > 8:
            return [AgentMode.SHARED_STATE, AgentMode.AGENT_TEAMS]
        if features.get("needs_collaboration") and complexity_score > 6:
            return [AgentMode.AGENT_TEAMS, AgentMode.ORCHESTRATOR_SUBAGENT]
        if features.get("needs_parallelism") and complexity_score > 6:
            return [AgentMode.AGENT_TEAMS, AgentMode.ORCHESTRATOR_SUBAGENT]

        if complexity_score <= 3:
            return [AgentMode.GENERATOR_VERIFIER]
        elif complexity_score <= 6:
            return [AgentMode.ORCHESTRATOR_SUBAGENT, AgentMode.GENERATOR_VERIFIER]
        elif complexity_score <= 8:
            return [AgentMode.AGENT_TEAMS, AgentMode.ORCHESTRATOR_SUBAGENT]
        else:
            return [AgentMode.SHARED_STATE, AgentMode.MESSAGE_BUS]

    def _select_best_performer(
        self, candidates: List[AgentMode], task_type: str
    ) -> AgentMode:
        if task_type in self.historical_performance:
            perf = self.historical_performance[task_type]
            scored = [
                (mode, self._calculate_performance_score(perf.get(mode.value)))
                for mode in candidates
            ]
            scored.sort(key=lambda x: x[1], reverse=True)
            return scored[0][0]
        # 无历史数据时，给新模式探索加分（冷启动）
        return candidates[0]

    def _calculate_performance_score(self, mode_stats: Optional[Dict]) -> float:
        if not mode_stats or mode_stats.get("trials", 0) == 0:
            # 冷启动：无数据模式给予探索加分，高于旧模式的初始分
            return 0.7

        trials = mode_stats.get("trials", 1)
        successes = mode_stats.get("successes", 0)

        # 贝叶斯平滑：加入先验（3次成功/5次试验），避免小样本极端值
        prior_successes = 3
        prior_trials = 5
        smoothed_success_rate = (successes + prior_successes) / (trials + prior_trials)

        # 效率指标使用 sigmoid 压缩到 [0, 1]，避免无上界膨胀
        avg_tokens = max(mode_stats.get("avg_tokens", 1000), 1)
        avg_time = max(mode_stats.get("avg_time", 10), 0.1)
        # sigmoid: 值越小效率越高，用 1/(1+x/基准) 压缩
        token_efficiency = 1.0 / (1.0 + avg_tokens / 2000.0)
        time_efficiency = 1.0 / (1.0 + avg_time / 30.0)

        # 统计显著性权重：试验次数越多，评分越可信
        confidence = min(trials / 20.0, 1.0)
        # 可信评分与先验评分的加权混合
        raw_score = smoothed_success_rate * 0.6 + token_efficiency * 0.2 + time_efficiency * 0.2
        prior_score = 0.5
        final_score = confidence * raw_score + (1.0 - confidence) * prior_score

        # 冷启动探索衰减：试验次数少的模式获得额外加分
        exploration_bonus = 0.1 * max(0, 1.0 - trials / 10.0)
        return final_score + exploration_bonus

    def record_performance(
        self,
        task_type: str,
        mode: AgentMode,
        success: bool,
        token_usage: int,
        time_taken: float,
    ) -> None:
        if task_type not in self.historical_performance:
            self.historical_performance[task_type] = {}
        if mode.value not in self.historical_performance[task_type]:
            self.historical_performance[task_type][mode.value] = {
                "trials": 0,
                "successes": 0,
                "avg_tokens": 0,
                "avg_time": 0,
            }

        stats = self.historical_performance[task_type][mode.value]
        total = stats["trials"]

        # 指数衰减：旧数据权重随试验次数增加而降低
        # 衰减因子 0.95 意味着 100 次前的数据权重仅为 0.95^100 ≈ 0.006
        decay = 0.95
        stats["trials"] += 1
        stats["avg_tokens"] = (
            stats["avg_tokens"] * total * decay + token_usage
        ) / (total * decay + 1)
        stats["avg_time"] = (
            stats["avg_time"] * total * decay + time_taken
        ) / (total * decay + 1)
        if success:
            stats["successes"] += 1

        save_performance(task_type, mode.value, stats)


class AdaptiveMultiAgentEngine:

    def __init__(self, config: Optional[Dict] = None):
        self.assessor = TaskComplexityAssessor()
        self.circuit_breakers: Dict[AgentMode, CircuitBreaker] = {
            mode: CircuitBreaker() for mode in AgentMode
        }
        self.selector = ModeSelectionEngine(circuit_breakers=self.circuit_breakers)
        self.session_mode_override: Optional[AgentMode] = None
        self.registry = SubagentRegistry()
        self.result_store = TaskResultStore()
        self.retry_policy = RetryPolicy()
        self._lifecycle_hooks: Dict[str, List] = {
            "on_started": [], "on_progress": [], "on_completed": [],
            "on_failed": [], "on_timeout": [], "on_cancelled": [],
        }
        self._logger = logging.getLogger("ama.engine")
        self.config = {
            "allow_mode_switch": True,
            "switch_threshold": {"max_tokens": 50000, "max_time": 300},
            "default_mode": "auto",
            "max_concurrent_children": 3,
        }
        if config:
            self.config.update(config)
            if "default_mode" in config and config["default_mode"] != "auto":
                self.session_mode_override = AgentMode(config["default_mode"])

    def update_config(self, cfg: Dict) -> None:
        self.config.update(cfg)

    @staticmethod
    def _extract_token_usage(delegate_result_str: str) -> int:
        """从 delegate_task 返回 JSON 提取 tokens.total，失败回退 len(result)//4"""
        try:
            data = json.loads(delegate_result_str)
            if isinstance(data, dict):
                results = data.get("results", [])
                total = 0
                for r in results:
                    tokens = r.get("tokens", {})
                    total += tokens.get("total", 0)
                if total > 0:
                    return total
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
        return len(delegate_result_str) // 4

    def register_hook(self, event: str, callback) -> None:
        if event in self._lifecycle_hooks:
            self._lifecycle_hooks[event].append(callback)

    def _fire_hook(self, event: str, result: SubagentResult) -> None:
        for cb in self._lifecycle_hooks.get(event, []):
            try:
                cb(result)
            except Exception as e:
                self._logger.warning("生命周期钩子 %s 执行失败: %s", event, e)

    def execute(
        self,
        ctx,
        task: str,
        context: Optional[str] = None,
        force_mode: Optional[str] = None,
        **kwargs,
    ) -> Dict:
        start_time = time.time()

        assessment = self.assessor.assess(
            task,
            {"context": context} if context else None,
            external_assessment=kwargs.get("external_assessment"),
        )

        if force_mode:
            selected_mode = AgentMode(force_mode)
        elif self.session_mode_override:
            selected_mode = self.session_mode_override
        else:
            selected_mode = self.selector.select_mode(assessment)

        result = self._execute_mode(ctx, task, context, selected_mode, **kwargs)

        switched = False
        original_mode = selected_mode
        switch_reason = None

        if self.config["allow_mode_switch"] and not result.get("success"):
            switched_result = self._try_switch_mode(
                ctx, task, context, selected_mode, result, **kwargs
            )
            if switched_result is not None:
                switched = True
                switch_reason = f"{selected_mode.value} 执行失败，升级切换"
                result = switched_result

        time_taken = time.time() - start_time
        mode_used = result.get("mode", selected_mode.value)
        if isinstance(mode_used, AgentMode):
            mode_used = mode_used.value

        success = result.get("success", False)
        token_usage = result.get("token_usage", 0)

        self.selector.record_performance(
            assessment["task_type"],
            AgentMode(mode_used) if isinstance(mode_used, str) else mode_used,
            success,
            token_usage,
            time_taken,
        )

        mode_key = AgentMode(mode_used) if isinstance(mode_used, str) else mode_used
        if success:
            self.circuit_breakers[mode_key].record_success()
        else:
            self.circuit_breakers[mode_key].record_failure()

        record_execution(
            session_id=kwargs.get("session_id"),
            task=task,
            task_type=assessment["task_type"],
            complexity_score=assessment["complexity_score"],
            mode_used=mode_used,
            original_mode=original_mode.value,
            success=success,
            token_usage=token_usage,
            time_taken=time_taken,
            switched_modes=switched,
            switch_reason=switch_reason,
            trace_id=result.get("trace_id", ""),
            status=result.get("status", ""),
            error_category=result.get("error_category"),
            retries_attempted=result.get("retries_attempted", 0),
            timeout_seconds=kwargs.get("timeout_seconds"),
        )

        return {
            "result": result.get("result", ""),
            "success": success,
            "token_usage": token_usage,
            "time_taken": time_taken,
            "mode_used": mode_used,
            "complexity_score": assessment["complexity_score"],
            "task_type": assessment["task_type"],
            "switched_modes": switched,
            "original_mode": original_mode.value,
            "switch_reason": switch_reason,
            "metadata": result.get("metadata", {}),
            "task_id": result.get("task_id", ""),
            "trace_id": result.get("trace_id", ""),
            "status": result.get("status", ""),
            "error_category": result.get("error_category"),
            "retries_attempted": result.get("retries_attempted", 0),
        }

    def build_delegation_plan(
        self,
        task: str,
        context: Optional[str],
        mode: AgentMode,
        assessment: Dict,
    ) -> Dict:
        ctx_str = f"\n上下文: {context}" if context else ""
        steps = []

        if mode == AgentMode.GENERATOR_VERIFIER:
            gen_goal = f"完成以下任务: {task}{ctx_str}"
            verify_goal = (
                f"验证以下结果是否正确完成了任务。\n\n"
                f"原始任务: {task}\n\n"
                f"请检查上一步 delegate_task 的返回结果，"
                f"判断是否完整、正确地完成了任务。"
                f"如果发现问题，请指出需要改进的地方。"
            )
            steps = [
                {
                    "description": "生成阶段 — 委派子代理完成任务",
                    "delegate_args": {"goal": gen_goal},
                    "depends_on": [],
                    "verify": None,
                },
                {
                    "description": "验证阶段 — 委派子代理验证结果",
                    "delegate_args": {"goal": verify_goal},
                    "depends_on": [1],
                    "verify": "检查验证结果是否通过，如未通过可重新执行步骤1并附上验证反馈",
                },
            ]

        elif mode == AgentMode.ORCHESTRATOR_SUBAGENT:
            subtasks = self._decompose_task(task, assessment)
            for i, st in enumerate(subtasks):
                sub_ctx = f"主任务: {task}\n子任务 {i+1}/{len(subtasks)}{ctx_str}"
                steps.append({
                    "description": f"子任务 {i+1}/{len(subtasks)}: {st}",
                    "delegate_args": {"goal": st, "context": sub_ctx},
                    "depends_on": list(range(1, i + 1)) if i > 0 else [],
                    "verify": None,
                })
            steps.append({
                "description": "汇总阶段 — 整合所有子任务结果",
                "delegate_args": {
                    "goal": f"整合以下子任务的执行结果，生成最终完整输出。\n\n原始任务: {task}",
                    "context": "请参考前面各步骤的 delegate_task 返回结果进行整合。",
                },
                "depends_on": list(range(1, len(subtasks) + 1)),
                "verify": "确认最终输出完整覆盖了原始任务的所有要求",
            })

        elif mode == AgentMode.AGENT_TEAMS:
            roles = self._assign_roles(task, assessment)
            for i, role in enumerate(roles):
                steps.append({
                    "description": f"团队角色 {i+1}: {role['name']} — {role['goal']}",
                    "delegate_args": {
                        "goal": role["goal"],
                        "context": f"团队协作任务: {task}\n你的角色: {role['name']}{ctx_str}",
                        "role": "leaf",
                    },
                    "depends_on": role.get("depends_on", []),
                    "verify": None,
                })
            steps.append({
                "description": "团队汇总 — 整合各角色输出",
                "delegate_args": {
                    "goal": f"整合团队成员的输出，生成最终结果。\n\n原始任务: {task}",
                },
                "depends_on": list(range(1, len(roles) + 1)),
                "verify": None,
            })

        elif mode == AgentMode.MESSAGE_BUS:
            phases = ["信息收集", "分析处理", "输出生成"]
            for i, phase in enumerate(phases):
                phase_goal = (
                    f"[{phase}阶段] 处理任务: {task}\n"
                    f"阶段目标: {phase}"
                )
                if i == 0:
                    phase_goal += f"{ctx_str}\n请收集完成任务所需的所有信息。"
                elif i == 1:
                    phase_goal += "\n请基于前一步收集的信息进行分析处理。"
                else:
                    phase_goal += "\n请基于分析结果生成最终输出。"
                steps.append({
                    "description": f"{phase}阶段",
                    "delegate_args": {"goal": phase_goal},
                    "depends_on": [i] if i > 0 else [],
                    "verify": None,
                })

        elif mode == AgentMode.SHARED_STATE:
            aspects = self._identify_aspects(task, assessment)
            for i, aspect in enumerate(aspects):
                steps.append({
                    "description": f"并行处理: {aspect}",
                    "delegate_args": {
                        "goal": f"从 '{aspect}' 角度处理任务: {task}{ctx_str}",
                    },
                    "depends_on": [],
                    "verify": None,
                })
            steps.append({
                "description": "合并并行结果",
                "delegate_args": {
                    "goal": f"合并以下各角度的处理结果，生成统一的最终输出。\n\n原始任务: {task}",
                },
                "depends_on": list(range(1, len(aspects) + 1)),
                "verify": None,
            })

        if not steps:
            steps = [
                {
                    "description": "执行任务",
                    "delegate_args": {"goal": f"完成以下任务: {task}{ctx_str}"},
                    "depends_on": [],
                    "verify": None,
                },
            ]

        return {
            "steps": steps,
            "post_process": "检查所有步骤结果，确保任务完整完成。如有失败步骤，可重试或切换模式。",
        }

    def _decompose_task(self, task: str, assessment: Dict) -> List[str]:
        features = assessment.get("features", {})
        subtasks = []
        if features.get("multi_step"):
            subtasks = [f"完成子步骤: {task}"]
        if features.get("parallelizable"):
            subtasks.append(f"并行处理: {task}")
        if not subtasks:
            subtasks = [f"完成: {task}"]
        if len(subtasks) < 2:
            subtasks = [
                f"调研与分析: {task}",
                f"实施与执行: {task}",
            ]
        return subtasks

    def _assign_roles(self, task: str, assessment: Dict) -> List[Dict]:
        features = assessment.get("features", {})
        roles = []
        if features.get("code_writing") or features.get("software_dev"):
            roles = [
                {"name": "架构师", "goal": f"设计架构方案: {task}", "depends_on": []},
                {"name": "开发者", "goal": f"根据架构方案实现代码: {task}", "depends_on": [1]},
                {"name": "测试员", "goal": f"测试代码实现: {task}", "depends_on": [2]},
            ]
        elif features.get("research") or features.get("analysis"):
            roles = [
                {"name": "研究员", "goal": f"收集信息: {task}", "depends_on": []},
                {"name": "分析师", "goal": f"分析数据: {task}", "depends_on": [1]},
                {"name": "撰稿人", "goal": f"撰写报告: {task}", "depends_on": [2]},
            ]
        if not roles:
            roles = [
                {"name": "执行者", "goal": f"完成任务: {task}", "depends_on": []},
                {"name": "审核者", "goal": f"审核结果: {task}", "depends_on": [1]},
            ]
        return roles

    def _identify_aspects(self, task: str, assessment: Dict) -> List[str]:
        features = assessment.get("features", {})
        aspects = []
        if features.get("multi_domain"):
            aspects = ["技术维度", "业务维度", "用户体验维度"]
        elif features.get("code_writing"):
            aspects = ["功能实现", "代码质量", "测试覆盖"]
        if not aspects:
            aspects = ["主要方面", "辅助方面"]
        return aspects

    def _execute_mode(
        self,
        ctx,
        task: str,
        context: Optional[str],
        mode: AgentMode,
        **kwargs,
    ) -> Dict:
        if mode == AgentMode.GENERATOR_VERIFIER:
            return self._run_generator_verifier(ctx, task, context, **kwargs)
        elif mode == AgentMode.ORCHESTRATOR_SUBAGENT:
            return self._run_orchestrator_subagent(ctx, task, context, **kwargs)
        elif mode == AgentMode.AGENT_TEAMS:
            return self._run_agent_teams(ctx, task, context, **kwargs)
        elif mode == AgentMode.MESSAGE_BUS:
            return self._run_message_bus(ctx, task, context, **kwargs)
        elif mode == AgentMode.SHARED_STATE:
            return self._run_shared_state(ctx, task, context, **kwargs)
        return {"success": False, "result": f"未知模式: {mode}"}

    def _execute_subagent(
        self,
        ctx,
        goal: str,
        config: Optional[SubagentConfig] = None,
        context: Optional[str] = None,
        **kwargs,
    ) -> SubagentResult:
        mode = kwargs.get("_mode", AgentMode.GENERATOR_VERIFIER)
        if config is None:
            config = self.registry.get(mode)

        result = SubagentResult(
            trace_id=kwargs.get("trace_id", str(uuid.uuid4())),
        )
        self.result_store.put(result.task_id, result)

        if ctx is None:
            from tools.registry import registry as _tool_registry

            try:
                raw = _tool_registry.dispatch(
                    "delegate_task",
                    {"goal": goal, **({"context": context} if context else {})},
                    task_id=result.task_id,
                )
                result.result = raw if isinstance(raw, str) else str(raw)
                result.token_usage = len(str(raw)) // 4
                result.status = SubagentStatus.COMPLETED
                result.elapsed_seconds = 0.0
                return result
            except Exception as e:
                result.status = SubagentStatus.FAILED
                result.error_category = self.retry_policy.classify_error(e)
                result.result = str(e)
                return result

        timeout = kwargs.get("timeout_seconds", config.timeout_seconds)
        cancel_event = result.cancel_event

        result.status = SubagentStatus.RUNNING
        self._fire_hook("on_started", result)

        start = time.time()
        retries = 0

        while retries <= config.max_retries:
            try:
                if cancel_event.is_set():
                    result.status = SubagentStatus.CANCELLED
                    self._fire_hook("on_cancelled", result)
                    return result

                elapsed = time.time() - start
                if elapsed > timeout:
                    result.status = SubagentStatus.TIMED_OUT
                    result.elapsed_seconds = elapsed
                    cancel_event.set()
                    self._fire_hook("on_timeout", result)
                    return result

                args = {"goal": goal}
                if context:
                    args["context"] = context
                if config.tools:
                    args["toolsets"] = config.tools

                delegate_result = ctx.dispatch_tool("delegate_task", args, **kwargs)
                result.result = delegate_result
                result.token_usage = self._extract_token_usage(delegate_result)
                result.status = SubagentStatus.COMPLETED
                result.elapsed_seconds = time.time() - start
                self._fire_hook("on_completed", result)
                return result

            except Exception as e:
                error_category = self.retry_policy.classify_error(e)
                result.error_category = error_category

                if self.retry_policy.should_retry(error_category) and retries < config.max_retries:
                    retries += 1
                    result.retries_attempted = retries
                    result.status = SubagentStatus.RETRYING
                    wait = self.retry_policy.get_wait_time(retries)
                    self._logger.info(
                        "子代理重试 %d/%d，等待 %.1fs，错误: %s",
                        retries, config.max_retries, wait, error_category,
                    )
                    time.sleep(wait)
                    continue

                result.status = SubagentStatus.FAILED
                result.result = str(e)
                result.elapsed_seconds = time.time() - start
                self._fire_hook("on_failed", result)
                return result

        result.status = SubagentStatus.FAILED
        result.error_category = "max_retries_exceeded"
        result.elapsed_seconds = time.time() - start
        self._fire_hook("on_failed", result)
        return result

    def _execute_subagent_parallel(
        self,
        ctx,
        tasks: List[Dict],
        **kwargs,
    ) -> List[SubagentResult]:
        """并行执行多个子代理任务，利用 delegate_task 的 tasks 参数"""
        mode = kwargs.get("_mode", AgentMode.ORCHESTRATOR_SUBAGENT)
        config = self.registry.get(mode)

        parallel_tasks = []
        for t in tasks:
            args = {"goal": t.get("goal", t.get("description", ""))}
            if t.get("context"):
                args["context"] = t["context"]
            parallel_tasks.append(args)

        results = []
        try:
            delegate_result_str = ctx.dispatch_tool(
                "delegate_task", {"tasks": parallel_tasks}, **kwargs
            )
            parsed = self._parse_delegate_results(delegate_result_str)
            for i, item in enumerate(parsed):
                sr = SubagentResult(
                    trace_id=str(uuid.uuid4()),
                )
                sr.result = item.get("result", str(item))
                sr.token_usage = item.get("tokens", {}).get("total", 0)
                sr.status = SubagentStatus.COMPLETED
                if sr.token_usage == 0:
                    sr.token_usage = len(str(item)) // 4
                results.append(sr)
        except Exception as e:
            for _ in tasks:
                sr = SubagentResult()
                sr.result = str(e)
                sr.status = SubagentStatus.FAILED
                sr.error_category = self.retry_policy.classify_error(e)
                results.append(sr)

        return results

    @staticmethod
    def _parse_delegate_results(delegate_result_str: str) -> List[Dict]:
        """解析并行调用返回的 {"results": [...]} 格式"""
        try:
            data = json.loads(delegate_result_str)
            if isinstance(data, dict) and "results" in data:
                return data["results"]
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, TypeError):
            pass
        return [{"result": delegate_result_str}]

    def _delegate(
        self,
        ctx,
        goal: str,
        context: Optional[str] = None,
        toolsets: Optional[list] = None,
        **kwargs,
    ) -> str:
        """向后兼容的委托方法，内部转为 _execute_subagent 调用"""
        mode = kwargs.get("_mode", AgentMode.GENERATOR_VERIFIER)
        config = self.registry.get(mode)
        if toolsets:
            config = SubagentConfig(
                name=config.name, description=config.description,
                system_prompt=config.system_prompt, tools=toolsets,
                disallowed_tools=config.disallowed_tools, model=config.model,
                max_turns=config.max_turns, timeout_seconds=config.timeout_seconds,
                priority=config.priority, max_retries=config.max_retries,
            )
        sr = self._execute_subagent(ctx, goal, config, context, _mode=mode, **kwargs)
        return sr.result or ""

    def _run_generator_verifier(
        self, ctx, task: str, context: Optional[str], **kwargs
    ) -> Dict:
        start_time = time.time()
        tokens_used = 0
        max_iterations = 5
        result_text = ""
        success = False
        trace_id = str(uuid.uuid4())

        for i in range(max_iterations):
            gen_goal = f"完成以下任务: {task}"
            if i > 0:
                gen_goal += f"\n\n之前版本: {result_text}\n请根据验证反馈改进。"
            if context:
                gen_goal += f"\n\n上下文: {context}"

            gen_sr = self._execute_subagent(
                ctx, gen_goal, context=context,
                _mode=AgentMode.GENERATOR_VERIFIER, trace_id=trace_id, **kwargs,
            )
            tokens_used += gen_sr.token_usage
            if gen_sr.status != SubagentStatus.COMPLETED:
                break
            gen_result = gen_sr.result or ""

            verify_goal = (
                f"验证以下结果是否正确完成了任务。\n\n"
                f"原始任务: {task}\n\n"
                f"生成结果: {gen_result}\n\n"
                f"请以 JSON 格式返回验证结果：\n"
                f'{{"passed": true/false, "feedback": "验证反馈说明"}}\n\n'
                f"如果 JSON 格式不便，也可以直接回复'通过'或指出问题。"
            )
            verify_sr = self._execute_subagent(
                ctx, verify_goal, context=context,
                _mode=AgentMode.GENERATOR_VERIFIER, trace_id=trace_id, **kwargs,
            )
            tokens_used += verify_sr.token_usage

            passed, feedback = self._parse_verification_result(verify_sr.result or "")
            result_text = gen_result

            if passed:
                success = True
                break

        return {
            "result": result_text,
            "success": success,
            "token_usage": tokens_used,
            "time_taken": time.time() - start_time,
            "mode": AgentMode.GENERATOR_VERIFIER.value,
            "metadata": {"iterations": i + 1, "converged": success},
            "task_id": gen_sr.task_id,
            "trace_id": trace_id,
            "status": SubagentStatus.COMPLETED.value if success else SubagentStatus.FAILED.value,
            "error_category": None,
            "retries_attempted": gen_sr.retries_attempted,
        }

    @staticmethod
    def _parse_verification_result(result_str: str) -> tuple:
        """解析验证结果，先尝试 JSON，失败回退关键词匹配"""
        try:
            data = json.loads(result_str)
            if isinstance(data, dict) and "passed" in data:
                return bool(data["passed"]), data.get("feedback", "")
        except (json.JSONDecodeError, TypeError):
            pass
        passed = any(kw in result_str for kw in ["通过", "满意", "pass", "approved"])
        if not passed:
            passed = "正确" in result_str and "不正确" not in result_str and "错误" not in result_str
        return passed, result_str

    def _run_orchestrator_subagent(
        self, ctx, task: str, context: Optional[str], **kwargs
    ) -> Dict:
        start_time = time.time()
        tokens_used = 0
        trace_id = str(uuid.uuid4())

        decompose_goal = (
            f"将以下任务分解为 2-4 个独立的子任务，每个子任务用一句话描述。\n"
            f"必须严格返回以下 JSON 格式，不要添加其他内容：\n"
            f'```json\n{{"subtasks": [{{"id": "1", "description": "子任务描述"}}, ...]}}\n```\n\n'
            f"任务: {task}"
        )
        if context:
            decompose_goal += f"\n\n上下文: {context}"

        decompose_sr = self._execute_subagent(
            ctx, decompose_goal,
            _mode=AgentMode.ORCHESTRATOR_SUBAGENT, trace_id=trace_id, **kwargs,
        )
        tokens_used += decompose_sr.token_usage
        subtasks = self._parse_subtasks_json(decompose_sr.result or "")

        parallel_tasks = [
            {"goal": st.get("description", str(st)), "context": f"这是大任务的一部分: {task}"}
            for st in subtasks
        ]
        parallel_results = self._execute_subagent_parallel(
            ctx, parallel_tasks, _mode=AgentMode.ORCHESTRATOR_SUBAGENT, **kwargs,
        )

        subtask_results = {}
        for idx, (st, sr) in enumerate(zip(subtasks, parallel_results)):
            tokens_used += sr.token_usage
            subtask_results[st.get("id", str(idx))] = sr.result or ""

        synth_goal = (
            f"综合以下子任务结果，完成最终任务。\n\n"
            f"任务: {task}\n\n"
            f"子任务结果:\n"
        )
        for sid, res in subtask_results.items():
            synth_goal += f"\n--- 子任务 {sid} ---\n{res}\n"

        synth_sr = self._execute_subagent(
            ctx, synth_goal,
            _mode=AgentMode.ORCHESTRATOR_SUBAGENT, trace_id=trace_id, **kwargs,
        )
        tokens_used += synth_sr.token_usage

        all_subtasks_ok = all(sr.status == SubagentStatus.COMPLETED for sr in parallel_results)
        synth_ok = synth_sr.status == SubagentStatus.COMPLETED
        success = all_subtasks_ok and synth_ok

        error_category = None
        if not all_subtasks_ok:
            error_category = "subtask_failure"
        elif not synth_ok:
            error_category = "synthesis_failure"

        return {
            "result": synth_sr.result or "",
            "success": success,
            "token_usage": tokens_used,
            "time_taken": time.time() - start_time,
            "mode": AgentMode.ORCHESTRATOR_SUBAGENT.value,
            "metadata": {
                "subtasks_executed": len(subtasks),
                "subtask_ids": list(subtask_results.keys()),
            },
            "task_id": decompose_sr.task_id,
            "trace_id": trace_id,
            "status": SubagentStatus.COMPLETED.value if success else SubagentStatus.FAILED.value,
            "error_category": error_category,
            "retries_attempted": decompose_sr.retries_attempted,
        }

    @staticmethod
    def _parse_subtasks_json(raw_str: str) -> List[Dict]:
        """多层容错解析子任务 JSON"""
        json_match = re.search(r'```json\s*(.*?)\s*```', raw_str, re.DOTALL)
        if json_match:
            try:
                data = json.loads(json_match.group(1))
                if isinstance(data, dict) and "subtasks" in data:
                    return data["subtasks"]
            except json.JSONDecodeError:
                pass

        try:
            data = json.loads(raw_str)
            if isinstance(data, dict) and "subtasks" in data:
                return data["subtasks"]
            if isinstance(data, list):
                return data
        except json.JSONDecodeError:
            pass

        items = re.findall(r'"id"\s*:\s*"(\d+)"\s*,\s*"description"\s*:\s*"([^"]*)"', raw_str)
        if items:
            return [{"id": mid, "description": desc} for mid, desc in items]

        return [
            {"id": "1", "description": "调研任务背景和相关资料"},
            {"id": "2", "description": "分析任务需求并制定方案"},
            {"id": "3", "description": "执行方案并输出结果"},
        ]

    def _run_agent_teams(
        self, ctx, task: str, context: Optional[str], **kwargs
    ) -> Dict:
        start_time = time.time()
        tokens_used = 0
        trace_id = str(uuid.uuid4())

        pm_goal = (
            f"角色: product_manager - 负责规划和需求分析\n\n"
            f"任务: {task}\n\n"
        )
        if context:
            pm_goal += f"上下文: {context}\n\n"
        pm_goal += "请输出需求分析和规划方案。"

        pm_sr = self._execute_subagent(
            ctx, pm_goal,
            _mode=AgentMode.AGENT_TEAMS, trace_id=trace_id, **kwargs,
        )
        tokens_used += pm_sr.token_usage
        if pm_sr.status != SubagentStatus.COMPLETED:
            return {
                "result": pm_sr.result or "",
                "success": False,
                "token_usage": tokens_used,
                "time_taken": time.time() - start_time,
                "mode": AgentMode.AGENT_TEAMS.value,
                "metadata": {"team_size": 3, "failed_role": "product_manager"},
                "task_id": pm_sr.task_id,
                "trace_id": trace_id,
                "status": SubagentStatus.FAILED.value,
                "error_category": "pm_failure",
                "retries_attempted": pm_sr.retries_attempted,
            }
        pm_result = pm_sr.result or ""

        eng_goal = (
            f"角色: engineer - 负责实现\n\n"
            f"任务: {task}\n\n"
            f"产品经理的规划: {pm_result}\n\n"
            f"请根据规划实现任务。"
        )
        if context:
            eng_goal += f"\n\n上下文: {context}"

        eng_sr = self._execute_subagent(
            ctx, eng_goal, context=context,
            _mode=AgentMode.AGENT_TEAMS, trace_id=trace_id, **kwargs,
        )
        tokens_used += eng_sr.token_usage
        if eng_sr.status != SubagentStatus.COMPLETED:
            return {
                "result": eng_sr.result or "",
                "success": False,
                "token_usage": tokens_used,
                "time_taken": time.time() - start_time,
                "mode": AgentMode.AGENT_TEAMS.value,
                "metadata": {"team_size": 3, "failed_role": "engineer"},
                "task_id": pm_sr.task_id,
                "trace_id": trace_id,
                "status": SubagentStatus.FAILED.value,
                "error_category": "engineer_failure",
                "retries_attempted": eng_sr.retries_attempted,
            }
        eng_result = eng_sr.result or ""

        rev_goal = (
            f"角色: reviewer - 负责质量检查\n\n"
            f"任务: {task}\n\n"
            f"产品经理的规划: {pm_result}\n\n"
            f"工程师的实现: {eng_result}\n\n"
            f"请审查工程师的实现质量，指出问题或确认通过。"
        )
        if context:
            rev_goal += f"\n\n上下文: {context}"

        rev_sr = self._execute_subagent(
            ctx, rev_goal, context=context,
            _mode=AgentMode.AGENT_TEAMS, trace_id=trace_id, **kwargs,
        )
        tokens_used += rev_sr.token_usage
        if rev_sr.status != SubagentStatus.COMPLETED:
            return {
                "result": eng_result,
                "success": False,
                "token_usage": tokens_used,
                "time_taken": time.time() - start_time,
                "mode": AgentMode.AGENT_TEAMS.value,
                "metadata": {"team_size": 3, "failed_role": "reviewer"},
                "task_id": pm_sr.task_id,
                "trace_id": trace_id,
                "status": SubagentStatus.FAILED.value,
                "error_category": "reviewer_failure",
                "retries_attempted": rev_sr.retries_attempted,
            }

        shared_results = {
            "product_manager": pm_result,
            "engineer": eng_result,
            "reviewer": rev_sr.result or "",
        }

        return {
            "result": rev_sr.result or eng_result,
            "success": True,
            "token_usage": tokens_used,
            "time_taken": time.time() - start_time,
            "mode": AgentMode.AGENT_TEAMS.value,
            "metadata": {
                "team_size": 3,
                "team_members": list(shared_results.keys()),
            },
            "task_id": pm_sr.task_id,
            "trace_id": trace_id,
            "status": SubagentStatus.COMPLETED.value,
            "error_category": None,
            "retries_attempted": pm_sr.retries_attempted + eng_sr.retries_attempted + rev_sr.retries_attempted,
        }

    def _run_message_bus(
        self, ctx, task: str, context: Optional[str], **kwargs
    ) -> Dict:
        start_time = time.time()
        tokens_used = 0
        trace_id = str(uuid.uuid4())

        topology = self._plan_event_topology(ctx, task, context, trace_id=trace_id, **kwargs)

        subscribers = topology.get("subscribers", DEFAULT_EVENT_TOPOLOGY["subscribers"])
        transitions = topology.get("transitions", DEFAULT_EVENT_TOPOLOGY["transitions"])

        event_queue = [{"type": topology.get("events", ["task_start"])[0], "task": task, "context": context}]
        results = {}
        max_events = 15
        event_count = 0

        while event_queue and event_count < max_events:
            event = event_queue.pop(0)
            event_count += 1

            if event["type"] in subscribers:
                for subscriber in subscribers[event["type"]]:
                    goal = (
                        f"订阅者: {subscriber}\n"
                        f"处理事件类型: {event['type']}\n"
                        f"任务: {event.get('task', '')}\n"
                        f"数据: {json.dumps(event, ensure_ascii=False)}"
                    )
                    sr = self._execute_subagent(
                        ctx, goal,
                        _mode=AgentMode.MESSAGE_BUS, trace_id=trace_id, **kwargs,
                    )
                    results[f"{subscriber}_{event_count}"] = sr.result or ""
                    tokens_used += sr.token_usage

                    next_event_type = transitions.get(event["type"])
                    if next_event_type:
                        event_queue.append({
                            "type": next_event_type,
                            "task": task,
                            "data": sr.result or "",
                        })

        final_parts = [v for v in results.values()]
        final_result = "\n\n".join(final_parts) if final_parts else "无结果"

        return {
            "result": final_result,
            "success": event_count > 0,
            "token_usage": tokens_used,
            "time_taken": time.time() - start_time,
            "mode": AgentMode.MESSAGE_BUS.value,
            "metadata": {
                "events_processed": event_count,
                "subscribers": list(subscribers.keys()),
            },
            "task_id": "",
            "trace_id": trace_id,
            "status": SubagentStatus.COMPLETED.value if event_count > 0 else SubagentStatus.FAILED.value,
            "error_category": None,
            "retries_attempted": 0,
        }

    def _plan_event_topology(
        self, ctx, task: str, context: Optional[str], **kwargs
    ) -> Dict:
        """通过子智能体动态生成事件拓扑"""
        topology_goal = (
            f"为以下任务设计事件驱动处理流程。\n\n"
            f"任务: {task}\n\n"
            f"请返回 JSON 格式的事件拓扑定义：\n"
            f'```json\n{{'
            f'"events": ["event1", "event2", ...],'
            f'"subscribers": {{"event1": ["subscriber1", ...], ...}},'
            f'"transitions": {{"event1": "event2", ...}}'
            f'}}\n```\n\n'
            f"如果无法确定，请返回空 JSON。"
        )
        if context:
            topology_goal += f"\n\n上下文: {context}"

        try:
            sr = self._execute_subagent(
                ctx, topology_goal,
                _mode=AgentMode.MESSAGE_BUS, **kwargs,
            )
            raw = sr.result or ""
            json_match = re.search(r'```json\s*(.*?)\s*```', raw, re.DOTALL)
            if json_match:
                raw = json_match.group(1)
            data = json.loads(raw)
            if isinstance(data, dict) and "events" in data and "subscribers" in data:
                return data
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
        return DEFAULT_EVENT_TOPOLOGY

    @staticmethod
    def _truncate_shared_state(shared_store: Dict, max_chars: int = 8000) -> Dict:
        serialized = json.dumps(shared_store, ensure_ascii=False)
        if len(serialized) <= max_chars:
            return shared_store
        if len(shared_store.get("findings", [])) > 2:
            shared_store["findings"] = shared_store["findings"][-2:]
        if len(shared_store.get("drafts", [])) > 2:
            shared_store["drafts"] = shared_store["drafts"][-2:]
        return shared_store

    @staticmethod
    def _parse_convergence(result: str) -> bool:
        json_match = re.search(r'\{[^}]*"converged"\s*:\s*true[^}]*\}', result, re.IGNORECASE)
        if json_match:
            try:
                data = json.loads(json_match.group(0))
                if data.get("converged"):
                    return True
            except (json.JSONDecodeError, AttributeError):
                pass
        return any(kw in result for kw in ["验证通过", "通过", "满意"])

    def _run_shared_state(
        self, ctx, task: str, context: Optional[str], **kwargs
    ) -> Dict:
        start_time = time.time()
        tokens_used = 0
        trace_id = str(uuid.uuid4())

        shared_store = {
            "task": task,
            "context": context,
            "findings": [],
            "drafts": [],
            "validated": False,
            "round": 0,
        }

        agents = ["explorer", "analyzer", "synthesizer", "validator"]
        max_rounds = 6
        converged = False
        round_num = 0

        for round_num in range(max_rounds):
            shared_store["round"] = round_num + 1

            for agent in agents:
                state_summary = json.dumps(
                    {k: v for k, v in shared_store.items() if k != "context"},
                    ensure_ascii=False,
                )
                goal = f"Agent 角色: {agent}\n共享状态: {state_summary}\n\n"

                if agent == "explorer":
                    goal += "请探索和调研任务相关信息，输出你的发现。"
                elif agent == "analyzer":
                    goal += "请分析已有发现，输出你的分析草稿。"
                elif agent == "synthesizer":
                    goal += "请综合所有发现和分析，输出综合草稿。"
                elif agent == "validator":
                    goal += "请验证综合结果是否满足任务要求。如果满意请回复'验证通过'，否则指出问题。"

                sr = self._execute_subagent(
                    ctx, goal,
                    _mode=AgentMode.SHARED_STATE, trace_id=trace_id, **kwargs,
                )
                tokens_used += sr.token_usage
                result = sr.result or ""

                if agent == "explorer":
                    shared_store["findings"].append(result)
                elif agent == "analyzer":
                    shared_store["drafts"].append(result)
                elif agent == "synthesizer":
                    shared_store["drafts"].append(result)
                elif agent == "validator":
                    converged = self._parse_convergence(result)
                    if converged:
                        shared_store["validated"] = True
                        shared_store["final_result"] = result

                shared_store = self._truncate_shared_state(shared_store)

            if shared_store["validated"]:
                converged = True
                break

        final_result = shared_store.get("final_result", "未产生结果")

        return {
            "result": final_result,
            "success": converged,
            "token_usage": tokens_used,
            "time_taken": time.time() - start_time,
            "mode": AgentMode.SHARED_STATE.value,
            "metadata": {
                "rounds_used": round_num + 1,
                "converged": converged,
            },
            "task_id": "",
            "trace_id": trace_id,
            "status": SubagentStatus.COMPLETED.value if converged else SubagentStatus.FAILED.value,
            "error_category": None,
            "retries_attempted": 0,
        }

    def _try_switch_mode(
        self,
        ctx,
        task: str,
        context: Optional[str],
        failed_mode: AgentMode,
        failed_result: Dict,
        **kwargs,
    ) -> Optional[Dict]:
        current_idx = MODE_UPGRADE_ORDER.index(failed_mode)

        for offset in range(1, len(MODE_UPGRADE_ORDER)):
            upgrade_idx = current_idx + offset
            if upgrade_idx < len(MODE_UPGRADE_ORDER):
                mode = MODE_UPGRADE_ORDER[upgrade_idx]
                if not self.circuit_breakers[mode].is_available():
                    continue
                result = self._execute_mode(ctx, task, context, mode, **kwargs)
                if result.get("success"):
                    return result

        for offset in range(1, len(MODE_UPGRADE_ORDER)):
            downgrade_idx = current_idx - offset
            if downgrade_idx >= 0:
                mode = MODE_UPGRADE_ORDER[downgrade_idx]
                if not self.circuit_breakers[mode].is_available():
                    continue
                result = self._execute_mode(ctx, task, context, mode, **kwargs)
                if result.get("success"):
                    return result

        return None
