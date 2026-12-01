"""测试输入准备命令行：提交生成、查看状态、审核和发布预制文本。

辅助生成发生在完整计划入队前，已准备输入在执行时直接读取。"""

import argparse
import json
import time
from pathlib import Path

from runner_core.action_plans import compile_plan, verify_release
from runner_core.engine import atomic_json, digest
from runner_core.exploration_inputs import ExplorationInputs, validate_scenarios
from runner_core.input_preparation import materialize_spec, text_store
from runner_core.projects import load_project
from runner_core.task_queue import TaskQueue


def read(path):
    """读取本地 JSON 输入，不访问浏览器或远端。"""
    return json.loads(Path(path).read_text())


def local_path(project, raw):
    """将输出路径限制在产品工作区内，防止准备产物写到其他项目。"""
    path = Path(raw)
    path = (path if path.is_absolute() else project.workspace / path).resolve()
    if not path.is_relative_to(project.workspace.resolve()):
        raise ValueError("Preparation output must stay inside project workspace")
    return path


def parser():
    """定义固定文本保存、生成、审核及发布等准备命令。"""
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--project", default="example")
    commands = root.add_subparsers(dest="command", required=True)
    put = commands.add_parser("save-text")
    for key in ("text-file", "scenario-id", "source", "output"):
        put.add_argument("--" + key, required=True)
    put.add_argument("--context")
    put.add_argument("--store-root")
    prepare = commands.add_parser("prepare-plan")
    for key in ("spec", "release", "output"):
        prepare.add_argument("--" + key, required=True)
    stage = commands.add_parser("stage")
    for key in ("spec", "release", "queue", "task-id", "authorization"):
        stage.add_argument("--" + key, required=True)
    stage.add_argument("--dependency", action="append", default=[])
    publish = commands.add_parser("publish-task")
    for key in ("queue", "task-id"):
        publish.add_argument("--" + key, required=True)
    generate = commands.add_parser("generate")
    for key in ("request", "jobs-root"):
        generate.add_argument("--" + key, required=True)
    generate.add_argument("--job-id")
    generate.add_argument("--timeout", type=int, default=60)
    for command in (
        "status",
        "accept-texts",
        "publish-texts",
        "publish-generated-task",
    ):
        child = commands.add_parser(command)
        child.add_argument("--jobs-root", required=True)
        child.add_argument("--job-id", required=True)
        if command == "status":
            child.add_argument("--wait-seconds", type=float, default=0)
        if command == "accept-texts":
            child.add_argument("--source", required=True)
            child.add_argument("--accepted-id", action="append", default=None)
            child.add_argument("--reject-all", action="store_true")
        if command in ("publish-texts", "publish-generated-task"):
            child.add_argument("--store-root")
        if command == "publish-generated-task":
            child.add_argument("--queue", required=True)
            child.add_argument("--task-id", required=True)
    return root


def main(argv=None):
    """按命令提交、查询、审核或发布探索输入，禁止把生成草稿直接执行。"""
    args = parser().parse_args(argv)
    project = load_project(args.project)
    command = args.command
    if command == "save-text":
        reference = text_store(project, args.store_root).put(
            Path(args.text_file).read_text(),
            scenario_id=args.scenario_id,
            source=args.source,
            context=read(args.context) if args.context else {},
        )
        atomic_json(local_path(project, args.output), reference)
        return reference
    if command == "prepare-plan":
        verify_release(args.release)
        spec = materialize_spec(read(args.spec), project=project, force=True)
        spec["status"] = "ready"
        plan = compile_plan(spec, args.release)
        output = local_path(project, args.output)
        atomic_json(output, spec)
        atomic_json(output.with_name(output.stem + ".compiled.json"), plan)
        return {
            "status": "prepared",
            "spec": str(output),
            "steps": len(plan["steps"]),
            "browser_calls": 0,
            "model_calls": 0,
        }
    if command == "stage":
        queue = TaskQueue(local_path(project, args.queue), project_id=project.id)
        token = queue.stage_input_draft(
            args.task_id,
            read(args.spec),
            args.release,
            read(args.authorization),
            dependencies=args.dependency,
        )
        return {
            "status": "input_draft",
            "draft_hash": token,
            "model_calls": 0,
            "browser_calls": 0,
        }
    if command == "publish-task":
        queue = TaskQueue(local_path(project, args.queue), project_id=project.id)
        return {
            "status": "ready",
            "task_id": queue.publish_input_draft(args.task_id),
            "model_calls": 0,
            "browser_calls": 0,
        }
    generator = ExplorationInputs(local_path(project, args.jobs_root), project_id=project.id)
    if command == "generate":
        request = read(args.request)
        if not isinstance(request, dict) or set(request) != {
            "scenarios",
            "context",
            "runtime_version",
        }:
            raise ValueError("Generation request needs scenarios, context, runtime_version only")
        validate_scenarios(request["scenarios"])
        job_id = (
            args.job_id
            or "texts-"
            + digest({**request, "project_id": project.id, "timeout_s": args.timeout})[:28]
        )
        return generator.submit(job_id, **request, timeout_s=args.timeout)
    if command == "status":
        if not 0 <= args.wait_seconds <= 60:
            raise ValueError("Local wait must be 0..60 seconds")
        deadline = time.monotonic() + args.wait_seconds
        while True:
            state = generator.poll(args.job_id)
            if (
                state["status"] in {"completed", "failed", "timeout", "cancelled"}
                or time.monotonic() >= deadline
            ):
                return state
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    if command == "accept-texts":
        if args.reject_all and args.accepted_id:
            raise ValueError("Cannot accept and reject the same batch")
        return generator.approve(
            args.job_id,
            source=args.source,
            accepted_ids=[] if args.reject_all else args.accepted_id,
        )
    manifest = generator.publish(args.job_id, text_store(project, args.store_root))
    if command == "publish-texts":
        return manifest
    queue = TaskQueue(local_path(project, args.queue), project_id=project.id)
    task_id = queue.publish_input_draft(
        args.task_id,
        scenario_references=manifest["assets"],
        scenario_input_keys=manifest["input_keys"],
    )
    return {
        "status": "ready",
        "task_id": task_id,
        "model_calls_during_publication": 0,
        "browser_calls": 0,
        "generation_job": args.job_id,
    }


if __name__ == "__main__":
    try:
        result = main()
    except (OSError, ValueError, RuntimeError) as error:
        print(
            json.dumps(
                {
                    "status": "not_prepared",
                    "error_type": type(error).__name__,
                    "reason": str(error)[:500],
                },
                ensure_ascii=False,
            )
        )
        raise SystemExit(1) from None
    print(json.dumps(result, ensure_ascii=False, indent=2))
