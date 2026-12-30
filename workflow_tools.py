"""MCP surface for per-scene pipelines and ordered batch reductions."""
from __future__ import annotations

import asyncio
from tool_errors import tool
from workflow_plan import Integrity, Scene, Step, compile_plan, preview
from workflows import Workflows


def register(mcp, runtime, engine, handlers, read, write):
    @tool(mcp, annotations=read)
    async def envi_plan_workflow(scenes: list[Scene], steps: list[Step], output_dir: str,
                                 integrity: Integrity='metadata') -> dict:
        """预检场景、参数类型、依赖和新路径。不运行引擎，不写输出。scenes 传 id 和 inputs 字典，steps 传 id、tool、args。
        示例 [{"id":"ndvi","tool":"envi_spectral_index","args":{"input_path":"$input.image","index":"NDVI","bands":{"red":1,"nir":2}}}]。
        文件参数只能引用 $input.别名、$step.前序步骤。末尾 scope=batch 的 input_paths 可用 $all.逐景步骤。每景先按顺序执行。
        输出目录须已存在，自动生成 场景__步骤.tif。支持 format=dat。最多128景、32步模板、展开后512步。"""
        plan = await asyncio.to_thread(compile_plan, scenes, steps, output_dir, handlers, integrity)
        return preview(plan)

    @tool(mcp, annotations=write)
    async def envi_submit_workflow(scenes: list[Scene], steps: list[Step], output_dir: str,
                                   idempotency_key: str, integrity: Integrity='metadata') -> dict:
        """后台执行已预检的多景工作流。参数见 envi_plan_workflow。重复提交同键同参数返回原工作流。按依赖跳过失败下游，继续独立步骤。integrity=sha256 可加强恢复核验。"""
        return await asyncio.to_thread(Workflows(runtime).submit, idempotency_key, scenes, steps,
                                       output_dir, integrity, handlers, engine)

    @tool(mcp, annotations=read)
    async def envi_workflow_status(workflow_id: str, offset: int=0, limit: int=20) -> dict:
        """查询进度、运行轮次和分页节点。用节点的 job_id 查 envi_job_status 的统计值与验证详情，或用 envi_open_job_output 显示栅格。"""
        return await asyncio.to_thread(Workflows(runtime).status, workflow_id, offset, limit)

    @tool(mcp, annotations=read)
    async def envi_list_workflows(offset: int=0, limit: int=20) -> dict:
        """按创建时间倒序分页列出工作流，断开重连后可找回 workflow_id。"""
        return await asyncio.to_thread(Workflows(runtime).list, offset, limit)

    @tool(mcp, annotations=write)
    async def envi_cancel_workflow(workflow_id: str, finish_current: bool=True) -> dict:
        """请求停止后续步骤。默认保留当前步骤到完成，false 同时取消当前作业。保留已完成的文件及断点，轮询至终态。"""
        return await asyncio.to_thread(Workflows(runtime).cancel, workflow_id, finish_current)

    @tool(mcp, annotations=write)
    async def envi_resume_workflow(workflow_id: str, expected_run: int,
                                   timeout_sec: int | None=None) -> dict:
        """用状态中的 run 恢复失败、取消或中断的工作流。后台先复核输入与已成功步骤，文件改变或旧进程未退出时拒绝复用。可覆盖本轮单步超时 1..3600 秒。"""
        return await asyncio.to_thread(Workflows(runtime).resume, workflow_id, expected_run, timeout_sec)
