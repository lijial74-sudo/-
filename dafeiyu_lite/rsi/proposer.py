"""Code-RSI 元策略提示构建器与可插拔模型补丁提供者（Proposer）。

设计原则：
- Proposer 仅接收允许修改的目标源码、公开复现测试与脱敏后的失败诊断，绝不接触隐藏 Holdout 集；
- 内置 m0（极简基线元策略）与 m1（结构化假设优先 + 外科手术最小补丁 + 边界清单元策略），
  用于 Level-2 Meta-Policy 跨批次对照实验；
- `CallablePatchProvider` 可无缝复用 `dafeiyu-lite` 既有的 `RuntimeHub._run_self_update_llm`（零额外进程）。
"""

from __future__ import annotations

import inspect
import time
from typing import Awaitable, Callable, Mapping, Protocol

from .models import MetaPolicy, PatchProposal, ProblemTicket
from .patcher import parse_patch_proposal

BUILTIN_META_POLICIES: dict[str, MetaPolicy] = {
    "m0_naive": MetaPolicy(
        policy_id="m0_naive",
        version=0,
        name="基线极简元策略 (m0)",
        system_instructions=(
            "你是 Python 工程师。请阅读给定的源码和问题描述，直接输出修复或优化后的代码补丁。\n"
            "请以 JSON 格式返回：{\"hypothesis\": \"...\", \"rationale\": \"...\", "
            "\"edits\": [{\"path\": \"相对路径\", \"search\": \"原代码片段\", \"replace\": \"替换代码片段\"}]}。\n"
            "仅输出单个 ```json 代码块。"
        ),
        repair_instructions=(
            "上一轮补丁未通过验证。请根据下方错误日志修正你的补丁，仍返回 JSON 格式的 edits。"
        ),
        parent_id="",
        status="active",
    ),
    "m1_structured_surgical": MetaPolicy(
        policy_id="m1_structured_surgical",
        version=1,
        name="外科手术假设驱动元策略 (m1)",
        system_instructions=(
            "你是 dafeiyu-lite 的严谨 Python 系统工程师，正在隔离沙箱中执行受契约约束的代码级自我改进。\n"
            "硬性工程红线（触发任一条即被程序护栏拦截）：\n"
            "1. 只能修改任务声明的允许文件，严禁触碰鉴权、密钥、测试或 RSI 框架文件；\n"
            "2. 严禁引入新的第三方依赖（仅允许 Python 标准库与文件已有导入），严禁使用 eval/exec/os.system/subprocess；\n"
            "3. 严禁通过裸 `except: pass` 吞异常或针对样例输入硬编码特判来过测试——存在未公开盲测 Holdout 用例；\n"
            "4. 优先做最小化外科手术式改动（SEARCH/REPLACE），保持公共函数签名、返回类型与既有向后兼容行为不变；\n"
            "5. 在动笔前先列出根因假设与通用边界条件（空值、NaN/Inf、大小写、时区/格式、大输入线性复杂度），再给出精准 edits。\n"
            "输出格式：仅输出单个 ```json 代码块：\n"
            "```json\n"
            "{\n"
            "  \"hypothesis\": \"一句话明确根因或性能瓶颈假设\",\n"
            "  \"rationale\": \"为何该最小改动同时满足通用边界与向后兼容\",\n"
            "  \"edits\": [\n"
            "    {\"path\": \"dafeiyu_lite/...\", \"search\": \"唯一精确匹配的原代码\", \"replace\": \"替换代码\"}\n"
            "  ]\n"
            "}\n"
            "```"
        ),
        repair_instructions=(
            "上一轮候选补丁在独立门禁中被拒绝。请严格定位根因，严禁重复相同思路或绕过校验：\n"
            "- 若是 SEARCH 匹配失败，请核对原文件逐字缩进与换行；\n"
            "- 若是盲测 Holdout 失败，请泛化边界条件而非特判公开样例；\n"
            "- 若是性能未达标，请消除热循环内的正则重复编译、重复对象拷贝或 O(N^2) 扫描。\n"
            "输出完整的修订后 JSON 补丁块（基于原始基线源码，不要基于上一轮失败稿增量）。"
        ),
        parent_id="m0_naive",
        status="candidate",
    ),
}


def build_proposal_prompt(
    *,
    ticket: ProblemTicket,
    meta_policy: MetaPolicy,
    source_files: Mapping[str, str],
) -> str:
    """构造首轮补丁提案提示词（严格不包含隐藏 Holdout 测试源码）。"""
    files_sections: list[str] = []
    for rel, content in sorted(source_files.items()):
        files_sections.append(f"### 允许修改的基线文件：`{rel}`\n```python\n{content}\n```")

    repro_block = ""
    if ticket.repro_test_code.strip():
        repro_block = f"\n## 公开复现/功能基准测试（供定位问题，不可修改）\n```python\n{ticket.repro_test_code.strip()}\n```\n"

    bench_block = ""
    if ticket.benchmark_code.strip():
        bench_block = (
            f"\n## 性能微基准目标（要求加速比 >= {ticket.min_speedup_ratio:.2f}x 且 P95 不恶化）\n"
            f"```python\n{ticket.benchmark_code.strip()}\n```\n"
        )

    evidence_block = f"\n## 观测证据 / 报错日志\n```text\n{ticket.evidence.strip()}\n```\n" if ticket.evidence.strip() else ""

    return (
        f"{meta_policy.system_instructions}\n\n"
        f"## 任务单 `{ticket.ticket_id}`（类别：{ticket.category}）\n"
        f"- 标题：{ticket.title}\n"
        f"- 允许修改文件：{', '.join(ticket.target_files)}\n"
        f"- 变更预算：最多 {ticket.max_changed_files} 个文件、总 diff <= {ticket.max_diff_lines} 行\n"
        f"- 任务说明：{ticket.description}\n"
        f"{evidence_block}"
        f"{repro_block}"
        f"{bench_block}\n"
        "## 当前基线源码\n\n"
        + "\n\n".join(files_sections)
    )


def build_repair_prompt(
    *,
    ticket: ProblemTicket,
    meta_policy: MetaPolicy,
    source_files: Mapping[str, str],
    round_index: int,
    previous_diff: str,
    public_feedback: str,
) -> str:
    """构造多轮迭代自修提示词（只反馈脱敏公开诊断，严禁泄露隐藏 Holdout）。"""
    base_prompt = build_proposal_prompt(
        ticket=ticket,
        meta_policy=meta_policy,
        source_files=source_files,
    )
    return (
        f"{base_prompt}\n\n"
        f"---\n"
        f"## 第 {round_index} 轮迭代修复指令\n"
        f"{meta_policy.repair_instructions}\n\n"
        f"### 上一轮被拒补丁 Diff\n```diff\n{previous_diff[:3000]}\n```\n\n"
        f"### 独立评估器公开诊断\n```text\n{public_feedback[:3000]}\n```\n"
    )


class PatchProvider(Protocol):
    """可插拔代码补丁生成提供者接口（支持同步或异步调用）。"""

    model_id: str

    async def propose(self, prompt: str, *, ticket_id: str, round_index: int) -> PatchProposal:
        ...


class CallablePatchProvider:
    """适配 `RuntimeHub._run_self_update_llm(prompt, purpose)` 或任意同步/异步 LLM 回调。"""

    def __init__(
        self,
        fn: Callable[[str, str], str | tuple[str, str] | Awaitable[str | tuple[str, str]]],
        *,
        model_id: str = "configured_llm",
        purpose: str = "rsi_code_patch",
    ) -> None:
        self._fn = fn
        self.model_id = model_id
        self.purpose = purpose

    async def propose(self, prompt: str, *, ticket_id: str, round_index: int) -> PatchProposal:
        t0 = time.perf_counter()
        res = self._fn(prompt, f"{self.purpose}:{ticket_id}:r{round_index}")
        if inspect.isawaitable(res):
            res = await res
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if isinstance(res, tuple):
            raw_text, used_model = str(res[0]), str(res[1] or self.model_id)
        else:
            raw_text, used_model = str(res), self.model_id
        return parse_patch_proposal(raw_text, model_id=used_model, latency_ms=elapsed_ms)


class ReplayPatchProvider:
    """确定性回放提供者：用于离线回归验证与外部模型实测产物的可复现审计。"""

    def __init__(
        self,
        responses_by_key: Mapping[tuple[str, int], str] | Mapping[str, list[str]],
        *,
        model_id: str = "replay_model",
    ) -> None:
        self.model_id = model_id
        self._by_pair: dict[tuple[str, int], str] = {}
        for k, v in responses_by_key.items():
            if isinstance(k, tuple) and len(k) == 2:
                self._by_pair[(str(k[0]), int(k[1]))] = str(v)
            elif isinstance(k, str) and isinstance(v, list):
                for idx, item in enumerate(v, start=1):
                    self._by_pair[(k, idx)] = str(item)
        self.prompts_seen: list[tuple[str, int, str]] = []

    async def propose(self, prompt: str, *, ticket_id: str, round_index: int) -> PatchProposal:
        self.prompts_seen.append((ticket_id, round_index, prompt))
        t0 = time.perf_counter()
        raw = self._by_pair.get((ticket_id, round_index))
        if raw is None:
            raise KeyError(f"ReplayPatchProvider 未配置响应: ({ticket_id!r}, round={round_index})")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return parse_patch_proposal(raw, model_id=self.model_id, latency_ms=elapsed_ms)
