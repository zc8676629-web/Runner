"""只读提取用例和完整原预期，供 Agent 编排；不执行网页或继承旧结果。

输入可以是用例工作台 HTML、工作台状态 JSON 或已有 Runner 用例目录 JSON。
输出记录来源哈希并保留稳定 ID；路线、Action、对象及授权仍由当前 Agent 绑定。
"""

import argparse
import hashlib
import json
import re
from pathlib import Path


def read_catalog(path):
    """读取用户的已保存稿，逐项保留预期原文，拒绝丢失 ID 或空预期。"""
    path = Path(path)
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")
    if path.suffix.lower() in {".html", ".htm"}:
        nodes = re.findall(
            r"<script\b[^>]*\bid=[\"\']workbench-data[\"\'][^>]*>(.*?)</script>",
            text,
            re.S,
        )
        if len(nodes) != 1:
            raise ValueError("工作台数据节点必须存在且唯一")
        text = nodes[0]
    state = json.loads(text)
    if not isinstance(state, dict) or not isinstance(state.get("cases"), list):
        raise ValueError("用例文件需要 cases 数组")
    cases = []
    seen = set()
    for case in state["cases"]:
        if not isinstance(case, dict):
            raise ValueError("每条用例必须是对象")
        case_id = case.get("case_id") or case.get("id")
        title = case.get("title")
        if not isinstance(case_id, str) or not case_id.strip() or case_id in seen:
            raise ValueError("用例 ID 缺失或重复")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("用例标题缺失")
        seen.add(case_id)
        expectations = case.get("expectations")
        if expectations is None:
            expected = case.get("expected")
            if not isinstance(expected, list):
                raise ValueError("用例缺少完整预期数组：" + case_id)
            expectations = [
                {"id": case_id + ".E" + str(i + 1), "original": value}
                for i, value in enumerate(expected)
            ]
        if not isinstance(expectations, list) or not expectations:
            raise ValueError("用例预期不可为空：" + case_id)
        ids = set()
        for item in expectations:
            if not isinstance(item, dict):
                raise ValueError("预期必须包含 id 和 original")
            eid, original = item.get("id"), item.get("original")
            if not isinstance(eid, str) or not eid.strip() or eid in ids:
                raise ValueError("预期 ID 缺失或重复：" + case_id)
            if not isinstance(original, str) or not original.strip():
                raise ValueError("预期原文缺失：" + case_id)
            ids.add(eid)
        cases.append({"case_id": case_id, "title": title, "expectations": expectations})
    if not cases:
        raise ValueError("用例集合不可为空")
    # 设计映射需要另行审核。提取原文不意味着 Action 及当前页面已适配。
    mapping_present = isinstance(state.get("generationMeta", {}).get("runner"), dict)
    return {
        "source": {
            "path": str(path.resolve()),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "document_id": state.get("id"),
            "revision": state.get("revision"),
        },
        "status": "design_only_not_executed",
        "design_mapping": "present_requires_review" if mapping_present else "not_supplied",
        "old_results_inherited": False,
        "cases": cases,
    }


def main():
    """打印核查摘要；仅在显式指定输出时创建新目录文件，拒绝覆盖已有稿。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        catalog = read_catalog(args.path)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(catalog, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        print(
            json.dumps(
                {
                    "status": "CATALOG_EXTRACTED_NOT_EXECUTED",
                    "cases": len(catalog["cases"]),
                    "expectations": sum(len(c["expectations"]) for c in catalog["cases"]),
                    "design_mapping": catalog["design_mapping"],
                    "old_results_inherited": False,
                },
                ensure_ascii=False,
            )
        )
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, "用例提取失败：" + str(error) + "\n")


if __name__ == "__main__":
    main()
