"""按任务和步骤关联本机截图，复核后只回收本次策略生成的临时图片。"""

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from queue_status import read_object
from runner_core.bug_reference import describe_input_actions, plain_words
from runner_core.engine import atomic_json

from . import gitee_bug as gitee
from .image_marks import marked_picture
from .local_findings import finding_body
from .screenshot_marks import ScreenshotMarks
from .store import WorkspaceError

IMAGE = re.compile(r"(?:wb-)?\d{6}-[0-9a-f]{8}\.jpg")
PHASES = {"before": "操作前", "after": "操作后", "blocked": "阻塞现场"}


class StepImages:
    """只读取 Runner 为指定运行段生成的图，使用工作台已有草稿和图片存储。"""

    def __init__(self, store, spool_roots, screenshot_marks=None):
        self.store = store
        self.spool_roots = tuple(Path(root).resolve() for root in spool_roots)
        self.screenshot_marks = screenshot_marks or ScreenshotMarks(store.directory)

    def captures(self, run):
        """校验步骤归属和 worker 回执，允许读取旧版截图但不接管其保留规则。"""
        if run != run.resolve():
            return
        summary = read_object(run / "evidence" / "summary.json")
        for step, items in summary.get("steps", {}).items():
            step_dir = run / "evidence" / "steps" / hashlib.sha256(step.encode()).hexdigest()[:20]
            spool = hashlib.sha256(str(step_dir).encode()).hexdigest()[:16]
            records = [(key, items.get(key, {})) for key in PHASES]
            records.extend(
                (Path(item.get("snapshot") or "").name.split("-", 1)[0], item)
                for item in items.get("previous_captures", [])
            )
            for phase, item in records:
                value = (item.get("screenshot") or {}).get("image")
                if phase not in PHASES or not isinstance(value, str):
                    continue
                path = Path(value)
                if (
                    not IMAGE.fullmatch(path.name)
                    or not path.is_absolute()
                    or path != path.resolve()
                ):
                    continue
                local = path.parent == step_dir / "bugs"
                shared = path.parent.parts[-2:] == ("runner-evidence", spool) and any(
                    path.is_relative_to(root) for root in (*self.spool_roots, run)
                )
                if not (local or shared):
                    continue
                metadata = path.with_suffix(".jpg.json")
                receipt = read_object(metadata) if metadata == metadata.resolve() else {}
                event = receipt.get("event") or {}
                captured = (
                    item.get("required_image_status") != "failed"
                    and receipt.get("status") == "captured"
                    and receipt.get("file") == str(path)
                    and receipt.get("capturedUrl") == receipt.get("expectedUrl")
                    and receipt.get("expectedUrl") == item.get("expected_url")
                    and event.get("step_id") == step
                    and event.get("phase") == phase
                    and path.is_file()
                )
                yield step, phase, path, captured

    def decorate(self, run, flow, queue, task, project):
        """将截图 URL 加进对应步骤，不返回磁盘路径。"""
        if run != run.resolve():
            return {"temporary": False}
        marker = read_object(run / "workbench-screenshots.json")
        by_step = {}
        saved = marker.get("saved", {})
        archived = {row["image"] for row in saved.values()}
        temporary = False
        if not marker.get("reviewed"):
            for step, phase, path, captured in self.captures(run):
                if not captured or path.name in archived:
                    continue
                temporary |= path.name.startswith("wb-")
                query = urlencode(
                    {"queue": queue, "task": task, "workspace": project, "image": path.name}
                )
                by_step.setdefault(step, []).append(
                    {
                        "label": PHASES[phase],
                        "url": "/api/task-screenshot?" + query,
                        "temporary": path.name.startswith("wb-"),
                    }
                )
        for row in saved.values():
            by_step.setdefault(row["step"], []).append(
                {
                    "label": PHASES[row["phase"]] + " · Bug 证据",
                    "url": f"/api/projects/{project}/assets/{row['sha']}",
                }
            )
        for item in flow["steps"]:
            if images := by_step.get(item.get("id")):
                item["screenshots"] = images
        return {**marker, "temporary": temporary}

    def image(self, run, name):
        """读取已核对归属的 JPEG，不向浏览器暴露目录或任意文件读取入口。"""
        if run == run.resolve() and not read_object(run / "workbench-screenshots.json").get(
            "reviewed"
        ):
            for _, _, path, captured in self.captures(run):
                if path.name == name and captured:
                    return self.image_bytes(path)
        raise WorkspaceError("截图已到期或不可用", 404)

    @staticmethod
    def image_bytes(path):
        try:
            with path.open("rb") as handle:
                content = handle.read(gitee.MAX_BYTES + 1)
            if gitee.validate_image(content)[0] == "image/jpeg":
                return content
        except (OSError, gitee.BugError):
            pass
        raise WorkspaceError("截图已到期或不可用", 404)

    def reconcile(self, run, project, *, manual=None, linked=False):
        """正式结果都已复核才清图；有确认缺陷时先将对应步骤截图写进本地 Bug。"""
        if run != run.resolve():
            if manual:
                raise WorkspaceError("任务目录无法核对", 409)
            return
        plan = read_object(run / "plan.json")
        if (plan.get("evidence_policy") or {}).get("screenshots") != "workbench":
            if manual:
                raise WorkspaceError("这条任务没有启用临时截图策略", 409)
            return
        state_path = run / "state.json"
        marker_path = run / "workbench-screenshots.json"
        marker = read_object(marker_path)
        state = read_object(state_path)
        report = read_object(run / "expectation-results.json")
        findings = report.get("confirmed_product_findings") or []
        completed = state.get("status") == "completed"
        fresh = completed and time.time() - state_path.stat().st_mtime > 35
        reviewed_findings = run / "reviewed-findings.json"
        current_report = (
            (
                report.get("route_status") == state.get("status")
                and (run / "expectation-results.json").stat().st_mtime_ns
                >= state_path.stat().st_mtime_ns
                and (
                    not reviewed_findings.is_file()
                    or (run / "expectation-results.json").stat().st_mtime_ns
                    >= reviewed_findings.stat().st_mtime_ns
                )
            )
            if state.get("status") and report.get("route_status")
            else False
        )
        cases = report.get("cases") or []
        verified = cases and all(
            (case.get("result") == "PASS" or bool(findings) and case.get("result") == "FAIL")
            and case.get("coverage_complete")
            for case in cases
        )
        final = (
            fresh
            and current_report
            and verified
            and not linked
            and not (
                report.get("findings_file_error")
                or report.get("rejected_findings")
                or plan.get("auxiliary_review")
            )
        )
        if manual == "clean" and (
            not fresh or findings or linked or marker.get("saved") or reviewed_findings.exists()
        ):
            raise WorkspaceError("任务还未结束，或已有 Bug 记录，请核对后再清理", 409)
        if manual == "bugs" and (not fresh or not marker.get("saved")):
            raise WorkspaceError("请在任务结束后先将应该保留的截图存入 Bug 草稿", 409)
        pending_marks = marker.get("pending_marks", {})
        if marker.get("reviewed") and not manual and not pending_marks:
            # 重试上次因本机文件占用而未完成的删除。
            self.discard(self.captures(run))
            return
        if not (manual or final or current_report and findings):
            return
        captures = list(self.captures(run))
        saved = marker.setdefault("saved", {})
        if current_report and findings:
            at = datetime.fromtimestamp(
                (run / "expectation-results.json").stat().st_mtime, UTC
            ).isoformat()
            for finding in findings:
                try:
                    pending = pending_marks.get(finding["id"])
                    if not marker.get("reviewed") and pending is None:
                        pending = self.archive(project, report, finding, captures, saved)
                        if pending:
                            pending_marks[finding["id"]] = pending
                    if pending is not None and self.mark_archived(project, finding, at, saved[pending]):
                        del pending_marks[finding["id"]]
                except (OSError, WorkspaceError, gitee.BugError):
                    # 本轮归档失败时保留临时图，留给下一次复核。
                    if manual:
                        raise
                    final = False
        if pending_marks:
            marker["pending_marks"] = pending_marks
        else:
            marker.pop("pending_marks", None)
        if final or manual:
            if marker.get("saved"):
                marker["reviewed"] = "bugs"
            elif findings:
                marker["reviewed"] = "bugs_without_images"
            else:
                marker["reviewed"] = "clean"
        if read_object(state_path) != state:
            if manual:
                raise WorkspaceError("运行状态有变化，请重新核对截图", 409)
            return
        marker.pop("read_error", None)
        atomic_json(marker_path, marker)
        if marker.get("reviewed"):
            self.discard(captures)

    def archive(self, project, report, finding, captures, saved):
        """复用已审核的缺陷编号；已有人工编辑时以新版本附图。"""
        step_ids = {
            item.get("step_id")
            for item in report.get("expectations", [])
            if finding["id"] in item.get("confirmed_findings", [])
        }
        chosen = [
            (step, phase, path)
            for step, phase, path, captured in captures
            if captured and step in step_ids
        ]
        identity = finding.get("object") or finding.get("scheme") or {}
        reference = {
            "finding": finding["id"],
            "runner_record": gitee.sha(
                json.dumps([report["project_id"], finding["id"], identity.get("url")]).encode()
            ),
        }
        body = finding_body(finding, lambda _: "", self.store.project(project)["template"])
        bug = self.store.new_bug(
            project,
            source=reference,
            title=describe_input_actions(
                plain_words(finding["title"]),
                include_input_text=(finding.get("reference") or {}).get("include_input_text")
                is True,
            ),
            body=body,
        )
        if not chosen:
            return None
        added = self.archive_into(project, bug, chosen, saved)
        if bug["diagnostics"].get("image_marks_version"):
            return None
        # 只选当前失败检查关联的操作后或阻塞图，操作前截图仍作为原始附件。
        eligible = [
            (phase == "after", path.stat().st_mtime_ns, key)
            for _, phase, path in chosen if phase != "before"
            if (key := bug["id"] + ":" + path.name) in added
        ]
        return max(eligible)[2] if eligible else None

    def mark_archived(self, project, finding, at, entry):
        """后台处理归档图。仅替换仍在草稿中的原附件，保留其它修改。"""
        bug = self.store.bug(project, entry["bug"])
        if bug["phase"] or bug["declined"]:
            return True
        digest = entry["sha"]
        draft = bug["draft"]
        source = "runner-asset:" + digest
        body = draft["body"]
        spans = [span for span in gitee.image_spans(body) if span["token"] == source]
        if not spans:
            return True
        image, _ = self.store.asset(project, digest)
        regions, waiting = self.screenshot_marks.resolve(
            (project, bug["source"]["runner_record"]),
            finding, at, image, {"sha256": digest}, PHASES[entry["phase"]],
        )
        if waiting:
            return False
        if regions:
            marked = marked_picture(image.read_bytes(), regions)
            digest = self.store.save_asset(project, marked)
            for span in reversed(spans):
                body = body[:span["start"]] + "runner-asset:" + digest + body[span["end"]:]
            self.store.save_bug(
                project, bug["id"], bug["revision"], {**draft, "body": body},
                reference_version=bug["diagnostics"].get("reference_version"),
            )
            entry["sha"] = digest
        return True

    def attach(self, run, project, step, bug_id):
        """人工复核可以把此步骤的截图存入同项目已有草稿。"""
        if run != run.resolve():
            raise WorkspaceError("任务目录无法核对", 409)
        marker_path = run / "workbench-screenshots.json"
        marker = read_object(marker_path)
        chosen = [
            (key, phase, path)
            for key, phase, path, captured in self.captures(run)
            if captured and key == step
        ]
        if marker.get("reviewed") or not chosen:
            raise WorkspaceError("这一步没有可归档的临时截图", 409)
        self.archive_into(
            project, self.store.bug(project, bug_id), chosen, marker.setdefault("saved", {})
        )
        marker.pop("read_error", None)
        atomic_json(marker_path, marker)

    def archive_into(self, project, bug, chosen, saved):
        """先保存 Bug 草稿版本，成功后再标记其截图为正式附件。"""
        if bug["phase"] or bug["declined"]:
            raise WorkspaceError("已有提交记录或该 Bug 已关闭", 409)
        records = {}
        additions = []
        used = {item["token"] for item in gitee.image_spans(bug["draft"]["body"])}
        for step, phase, path in chosen:
            key = bug["id"] + ":" + path.name
            if key in saved:
                continue
            sha = self.store.save_asset(project, self.image_bytes(path))
            records[key] = {
                "image": path.name,
                "step": step,
                "phase": phase,
                "sha": sha,
                "bug": bug["id"],
            }
            url = "runner-asset:" + sha
            if url not in used:
                additions.append(f"![{PHASES[phase]}]({url})")
                used.add(url)
        if additions:
            draft = {**bug["draft"], "body": bug["draft"]["body"] + "\n\n" + "\n\n".join(additions)}
            self.store.save_bug(
                project,
                bug["id"],
                bug["revision"],
                draft,
                reference_version=bug["diagnostics"].get("reference_version"),
            )
        saved.update(records)
        return records

    @staticmethod
    def discard(captures):
        """只删除本策略生成的带专用前缀的 JPG 及对应回执。"""
        for _, _, path, _ in captures:
            if path.name.startswith("wb-"):
                path.unlink(missing_ok=True)
                path.with_suffix(".jpg.json").unlink(missing_ok=True)
