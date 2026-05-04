# Adaptive Multi-Agent (AMA)

> **自适应多智能体调度插件** — 根据任务复杂度自动选择最佳的 Anthropic 多智能体协作模式

![Python](https://img.shields.io/badge/Python-3.10+-blue.svg)
![License](https://img.shields.io/badge/License-MIT-green.svg)
![Stars](https://img.shields.io/github/stars/weksbwrx62862/adaptive_multi_agent.svg)
![Last Commit](https://img.shields.io/github/last-commit/weksbwrx62862/adaptive_multi_agent.svg)

**AMA** 是一个智能多智能体调度插件，能够自动评估任务复杂度并选择最优的协作模式。通过 `delegate_tool` 委派子智能体执行，支持模式切换、性能持久化和历史学习。

---

## 功能矩阵

| 功能 | 描述 | 状态 |
|------|------|------|
| 复杂度评估 | 基于 7 个特征维度的任务复杂度评分 | ✅ |
| 自动模式选择 | 根据任务特征自动选择最优协作模式 | ✅ |
| 5 种协作模式 | Generator-Verifier / Orchestrator-Subagent / Agent Teams / Message Bus / Shared State | ✅ |
| 需求澄清 | 多轮 Q&A 帮助明确模糊需求 | ✅ |
| 性能持久化 | SQLite 存储历史执行数据 | ✅ |
| 断路器模式 | 故障隔离与自动恢复 | ✅ |
| 智能路由 | 自动检测复杂任务并路由到 AMA | ✅ |

---

## 架构图

```
┌─────────────────────────────────────────────────────────────┐
│                    用户任务输入                               │
└─────────────────────────┬───────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────────┐
│              TaskComplexityAssessor                          │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐         │
│  │ 关键词匹配  │  │ 特征提取    │  │ 评分计算    │         │
│  └─────────────┘  └─────────────┘  └─────────────┘         │
└─────────────────────────┬───────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────────┐
│              ModeSelectionEngine                             │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐         │
│  │ 规则引擎    │  │ 历史性能    │  │ 断路器检查  │         │
│  └─────────────┘  └─────────────┘  └─────────────┘         │
└─────────────────────────┬───────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────────┐
│              5 种协作模式                                     │
│  ┌───────────────┐  ┌───────────────┐  ┌───────────────┐   │
│  │ Generator-    │  │ Orchestrator- │  │ Agent         │   │
│  │ Verifier      │  │ Subagent      │  │ Teams         │   │
│  └───────────────┘  └───────────────┘  └───────────────┘   │
│  ┌───────────────┐  ┌───────────────┐                      │
│  │ Message       │  │ Shared        │                      │
│  │ Bus           │  │ State         │                      │
│  └───────────────┘  └───────────────┘                      │
└─────────────────────────┬───────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────────┐
│              子智能体执行 (delegate_task)                     │
└─────────────────────────┬───────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────────┐
│              Persistence Layer                               │
│  ┌─────────────┐  ┌─────────────┐                          │
│  │ 性能统计    │  │ 执行记录    │                          │
│  └─────────────┘  └─────────────┘                          │
└─────────────────────────────────────────────────────────────┘
```

---

## 快速开始

### 前置条件

- Python 3.10+
- Hermes CLI 工具（用于 `delegate_task` 调用）

### 安装

```bash
# 克隆仓库
git clone https://github.com/weksbwrx62862/adaptive_multi_agent.git

# 将插件目录复制到 Hermes plugins 目录
cp -r adaptive_multi_agent ~/.hermes/plugins/
```

### 最小示例

```python
from plugins.adaptive_multi_agent.engine import AdaptiveMultiAgentEngine

# 初始化引擎
engine = AdaptiveMultiAgentEngine()

# 评估任务复杂度
assessment = engine.assessor.assess("帮我分析这个项目的架构设计")
print(f"复杂度评分: {assessment['complexity_score']}")
print(f"推荐模式: {assessment['recommended_mode']}")
```

---

## 核心功能详解

### 1. 任务复杂度评估

基于 7 个特征维度进行评分：

| 特征 | 说明 | 加分 |
|------|------|------|
| `has_explicit_verification` | 是否需要验证/检查结果 | +0.5 |
| `needs_parallelism` | 是否需要并行处理 | +2.0 |
| `has_roles` | 是否涉及多角色分工 | +1.5 |
| `is_event_driven` | 是否是事件驱动 | +1.0 |
| `needs_collaboration` | 是否需要协作 | +2.0 |
| `iterative_potential` | 是否需要迭代改进 | +1.0 |
| `requires_shared_knowledge` | 是否需要共享知识 | +1.0 |

**评分公式**: 基础分 1.0 + 各特征加分（上限 10.0）

### 2. 五种协作模式

#### Generator-Verifier (生成-验证)
- **适用场景**: 复杂度 1-3
- **工作流程**: 生成结果 → 验证 → 迭代改进
- **优势**: 简单高效，适合单一任务

#### Orchestrator-Subagent (协调-子代理)
- **适用场景**: 复杂度 4-6
- **工作流程**: 分解任务 → 并行执行 → 综合结果
- **优势**: 适合多步骤任务

#### Agent Teams (团队协作)
- **适用场景**: 复杂度 7-8
- **工作流程**: PM 规划 → 工程师实现 → 审查员验证
- **优势**: 角色分工明确，适合复杂项目

#### Message Bus (事件驱动)
- **适用场景**: 复杂度 9
- **工作流程**: 事件发布 → 订阅者处理 → 事件传播
- **优势**: 松耦合，适合异步处理

#### Shared State (共享状态)
- **适用场景**: 复杂度 10
- **工作流程**: 多代理共享状态 → 迭代优化 → 收敛
- **优势**: 适合需要持续迭代的任务

### 3. 智能路由

系统通过 `pre_llm_call` 钩子自动检测复杂任务：

```python
# 自动路由配置 (~/.hermes/config.yaml)
ama:
  auto_route: true
  auto_route_threshold: 4.0
```

当任务复杂度评分 >= 4.0 时，系统会自动注入路由指令，要求调用 `ama_execute`。

---

## 技术栈

| 组件 | 技术 | 用途 |
|------|------|------|
| 语言 | Python 3.10+ | 核心实现 |
| 持久化 | SQLite | 性能统计和执行记录 |
| 并发 | threading | 子代理并行执行 |
| 序列化 | JSON | 数据交换格式 |
| 配置 | YAML | 用户配置 |

---

## 项目结构

```
adaptive_multi_agent/
├── __init__.py          # 插件入口，注册工具和钩子
├── engine.py            # 核心引擎，包含评估器和模式选择
├── handlers.py          # 工具处理函数
├── persistence.py       # SQLite 持久化层
├── schemas.py           # 工具 schema 定义
├── subagent.py          # 子代理配置和状态管理
├── plugin.yaml          # 插件元数据
└── .gitignore           # Git 忽略规则
```

---

## 开发指南

### 本地开发

```bash
# 克隆仓库
git clone https://github.com/weksbwrx62862/adaptive_multi_agent.git
cd adaptive_multi_agent

# 安装依赖（如有）
pip install -r requirements.txt

# 运行测试（如有）
python -m pytest tests/
```

### 添加新模式

1. 在 `subagent.py` 中添加 `AgentMode` 枚举值
2. 在 `_MODE_PRESETS` 中添加模式配置
3. 在 `engine.py` 中实现 `_run_<mode_name>` 方法
4. 在 `ModeSelectionEngine._apply_rules` 中添加模式选择规则

---

## 路线图

- [ ] 支持更多 LLM 提供商
- [ ] 添加 Web UI 监控面板
- [ ] 实现分布式子代理执行
- [ ] 添加 A/B 测试框架
- [ ] 支持自定义评分规则

---

## 常见问题 (FAQ)

### Q: 如何调整自动路由阈值？

编辑 `~/.hermes/config.yaml`:

```yaml
ama:
  auto_route_threshold: 5.0  # 调整为 5.0
```

### Q: 如何查看历史执行统计？

调用 `ama_stats` 工具：

```json
{
  "detail": true
}
```

### Q: 如何手动切换模式？

调用 `ama_switch_mode` 工具：

```json
{
  "mode": "agent_teams"
}
```

---

## Contributing

欢迎贡献！请遵循以下步骤：

1. Fork 本仓库
2. 创建特性分支 (`git checkout -b feature/amazing-feature`)
3. 提交更改 (`git commit -m 'feat: add amazing feature'`)
4. 推送到分支 (`git push origin feature/amazing-feature`)
5. 创建 Pull Request

---

## License

本项目采用 MIT License - 详见 [LICENSE](LICENSE) 文件

---

## Security

如发现安全漏洞，请通过 GitHub Issues 报告。

---

## 致谢

- [Anthropic](https://www.anthropic.com/) - 提供 Claude API
- [Hermes](https://github.com/hermes-cli) - CLI 工具框架

---

<div align="center">

**自适应多智能体，让复杂任务变得简单**

</div>
