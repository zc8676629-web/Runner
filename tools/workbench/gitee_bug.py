#!/usr/bin/env python3
"""复用 bug-commit 的企业 API 提交流程，保存原稿、图片和每次写入回执。

对审核稿冻结并单次派发，支持图片像素核验、创建后的只读回查和原始回执留存。
工作台与命令行共用本实现在本机执行，无需安装智能体 Skill。
"""

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

SCHEMA = 1
USER_AGENT = "mcp-gitee-ent 0.2.3"
MAX_BYTES = 25 * 1024 * 1024
CONFIG_KEYS = {
    "schemaVersion",
    "enterpriseId",
    "programId",
    "parentUrl",
    "issueTypeId",
    "issueStateId",
    "category",
    "credential",
}


class BugError(Exception):
    """A sanitized, actionable error whose message may be shown to the user."""


class HttpFailure(BugError):
    def __init__(self, status):
        self.status = status
        super().__init__("Gitee 请求返回 HTTP %s；未重试" % status)


def fail(message):
    raise BugError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def request_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def save(path, value, exclusive=False):
    """Persist before an external mutation; fsync both file and parent directory."""
    path = Path(path)
    data = json_bytes(value)
    if exclusive:
        with path.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    else:
        temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(path))
    if hasattr(os, "O_DIRECTORY"):
        descriptor = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        fail("无法读取合法 JSON：%s" % Path(path).name)


def positive(value, label):
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        fail("%s 必须是正整数" % label)
    return int(value)


def valid_hash(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def public_image_url(value):
    if not isinstance(value, str):
        fail("图片地址必须是 HTTPS URL")
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "foruda.gitee.com"
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/images/")
    ):
        fail("仅接受无鉴权参数的 foruda.gitee.com/images/ HTTPS 图片地址")
    return value


def validate_parent_url(value):
    """单独保存父项地址时沿用绑定时的链接格式校验。"""
    if not isinstance(value, str):
        fail("请填写 Gitee 父项链接")
    parsed = urllib.parse.urlsplit(value)
    query = urllib.parse.parse_qs(parsed.query)
    match = re.fullmatch(r"/([A-Za-z0-9_-]+)/issues/table/?", parsed.path)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "e.gitee.com"
        or not match
        or parsed.fragment
        or set(query) != {"issue"}
        or len(query["issue"]) != 1
        or not re.fullmatch(r"[A-Z0-9]+", query["issue"][0])
    ):
        fail("parentUrl 必须是明确的 Gitee Enterprise 父工作项 HTTPS 链接")
    return value


def normalize_connection(data):
    """先验证企业、父项链接和凭据引用，供只读识别项目时使用。"""
    if not isinstance(data, dict) or set(data) - CONFIG_KEYS:
        fail("配置含未知字段；不得把令牌、审批或任意 API payload 写入配置")
    if data.get("schemaVersion") != SCHEMA:
        fail("配置 schemaVersion 必须是 1")
    result = dict(data)
    result["enterpriseId"] = positive(data.get("enterpriseId"), "enterpriseId")
    if data.get("category", "bug") != "bug":
        fail("本脚本只创建 category=bug；其他工作项类型应独立处理")
    result["category"] = "bug"
    validate_parent_url(data.get("parentUrl"))
    credential = data.get("credential")
    if not isinstance(credential, dict):
        fail("必须配置运行时凭据来源 credential")
    if set(credential) == {"env"}:
        if not isinstance(credential["env"], str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", credential["env"]
        ):
            fail("credential.env 必须是环境变量名称，不能填写令牌值")
    elif set(credential) == {"keychainService", "keychainAccount"}:
        if not all(
            isinstance(value, str) and value.strip() and "\n" not in value
            for value in credential.values()
        ):
            fail("钥匙串服务和账户名称不能为空")
    else:
        fail("凭据只能选择 env 或 keychainService + keychainAccount；禁止明文令牌")
    return result


def normalize_config(data):
    """核验完整提交目标，项目和 Bug 类型仍需在 Gitee 只读核对。"""
    result = normalize_connection(data)
    for key in ("programId", "issueTypeId"):
        result[key] = positive(data.get(key), key)
    if data.get("issueStateId") is not None:
        result["issueStateId"] = positive(data["issueStateId"], "issueStateId")
    else:
        result.pop("issueStateId", None)
    return result


def parent_ident(config):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(config["parentUrl"]).query)["issue"][0]


def submission_fingerprint(manifest):
    config = manifest["config"]
    stable = {
        "config": {
            key: config[key]
            for key in ("enterpriseId", "programId", "parentUrl", "issueTypeId", "category")
        },
        "title": manifest["title"],
        "bodySha256": manifest["bodySha256"],
        "assigneeId": manifest["fields"]["assigneeId"],
        "priority": manifest["fields"]["priority"],
        "images": [
            {key: item[key] for key in ("token", "kind", "sha256")} for item in manifest["images"]
        ],
    }
    # 建单后选状态仍沿用原写入指纹，换状态不能绕过新建查重。
    if "issueStateId" in config and not manifest.get("stateAfterCreate"):
        stable["config"]["issueStateId"] = config["issueStateId"]
    for frozen_image, image in zip(stable["images"], manifest["images"]):
        if image["kind"] == "remote":
            frozen_image["url"] = image["url"]
    return sha(request_bytes(stable))


def image_spans(body):
    """Return exact inline Markdown image destination spans; never global replace.

    Angle destinations and an optional quoted title are supported. Ambiguous,
    reference-style and HTML images fail closed instead of silently disappearing.
    """
    if re.search(r"<img\b", body, re.I):
        fail("请在审核稿中使用行内 Markdown 图片，不支持 HTML img")
    starts = list(re.finditer(r"!\[(?:\\.|[^\]\\])*\]\(", body))
    if len(starts) != len(re.findall(r"!\[", body)):
        fail("图片语法无法唯一解析；请使用 ![说明](图片URL) 或 ![说明](<本地路径>)")
    result = []
    for match in starts:
        cursor = match.end()
        while cursor < len(body) and body[cursor].isspace():
            cursor += 1
        if cursor >= len(body):
            fail("图片 Markdown 未闭合")
        if body[cursor] == "<":
            start = cursor + 1
            end = body.find(">", start)
            if end < 0 or "\n" in body[start:end]:
                fail("图片尖括号地址未闭合")
            cursor = end + 1
        else:
            start = cursor
            depth = 0
            while cursor < len(body):
                char = body[cursor]
                if char == "\\":
                    cursor += 2
                    continue
                if char == "(":
                    depth += 1
                elif char == ")":
                    if depth == 0:
                        break
                    depth -= 1
                elif char.isspace() and depth == 0:
                    break
                cursor += 1
            end = cursor
        tail = body[cursor:]
        if not re.match(r"\s*(?:(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')\s*)?\)", tail):
            fail("图片地址或图片标题格式不明确，未替换任何内容")
        if start == end:
            fail("图片 URL 不得为空")
        result.append({"start": start, "end": end, "token": body[start:end]})
    return result


def validate_description(body, allow_image_sources=False):
    """Catch known unfinished evidence references without rewriting approved prose."""
    candidate = body
    if allow_image_sources:
        for span in reversed(image_spans(body)):
            candidate = (
                candidate[: span["start"]] + "approved-image-source" + candidate[span["end"] :]
            )
    # Code examples can legitimately describe file://, localhost or literal image syntax.
    candidate = re.sub(r"(?ms)^([ \t]*)(`{3,}|~{3,})[^\n]*\n.*?^\1\2[ \t]*$", "", candidate)
    if (
        re.search(r"\{\{\s*image\s*:", candidate, re.I)
        or re.search(r"\[(?:截图|图片)\s*\d*\s*(?:占位|待上传)[^\]\n]*\]", candidate)
        or re.search(r"\[(?:待补充|待上传)(?:截图|图片)[^\]\n]*\]", candidate)
    ):
        fail("正文仍有截图占位，先完成图片映射或让用户确认移除，再重新审核")
    if re.search(
        r"(?i)(?:file://|blob:https?://|https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::|/|\b)|/Users/|/var/folders/)",
        candidate,
    ):
        fail("正文仍有本地或临时证据地址；请先整理审核稿，不会替用户擅自删除")


def detect_image(data):
    if len(data) > MAX_BYTES:
        fail("单张图片超过 25 MiB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    fail("只接受 PNG、JPEG、GIF 或 WebP 原图")


def validate_image(data):
    mime, suffix = detect_image(data)
    try:
        from PIL import Image
    except ImportError:
        return mime, suffix
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except Exception:
        fail("图片文件无法解码，禁止上传")
    return mime, suffix


def images_equal(left, right):
    validate_image(left)
    validate_image(right)
    if left == right:
        return "bytes"
    try:
        from PIL import Image, ImageSequence

        with Image.open(io.BytesIO(left)) as first, Image.open(io.BytesIO(right)) as second:
            if (
                first.size != second.size
                or first.info.get("icc_profile") != second.info.get("icc_profile")
                or getattr(first, "n_frames", 1) != getattr(second, "n_frames", 1)
            ):
                fail("远程图片与已批准原图不一致")
            for frame_a, frame_b in zip(
                ImageSequence.Iterator(first), ImageSequence.Iterator(second)
            ):
                if frame_a.convert("RGBA").tobytes() != frame_b.convert(
                    "RGBA"
                ).tobytes() or frame_a.info.get("duration") != frame_b.info.get("duration"):
                    fail("远程图片像素或动画时序与已批准原图不一致")
        return "pixels-and-profile"
    except ImportError:
        fail("远程图片字节有变化；可安装 Pillow 后只读核对像素，禁止盲目建单")


def prepare(
    config_path, title_path, body_path, images_path, run_dir, assignee, priority, evidence,
    *, state_after_create=False,
):
    config = normalize_config(read_json(config_path))
    if not isinstance(evidence, str) or not evidence.strip():
        fail("必须记录用户本次指定负责人和优先级的原话；配置默认值不能代替")
    assignee_id = None if assignee == "none" else positive(assignee, "assignee")
    if isinstance(priority, bool) or priority not in range(5):
        fail("priority 必须是用户明确选择的 0..4")
    title_source = Path(title_path).resolve()
    body_source = Path(body_path).resolve()
    title_bytes = title_source.read_bytes()
    body_bytes = body_source.read_bytes()
    try:
        title = title_bytes.decode("utf-8").rstrip("\r\n")
        body = body_bytes.decode("utf-8")
    except UnicodeError:
        fail("标题和正文必须是 UTF-8 文件")
    if not title.strip() or title != title.strip() or "\n" in title or "\r" in title:
        fail("标题必须是单行、无首尾空格的独立文本")
    if not body.strip():
        fail("正文不能为空")
    spans = image_spans(body)
    validate_description(body, allow_image_sources=True)
    mapping = read_json(images_path) if images_path else []
    if not isinstance(mapping, list):
        fail("images.json 必须是图片映射数组")
    images = []
    contents = {}
    seen = set()
    for index, item in enumerate(mapping):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("token"), str)
            or not item["token"]
        ):
            fail("每张图片必须具有非空 token")
        token = item["token"]
        if token in seen or not any(span["token"] == token for span in spans):
            fail("每个图片 token 只能映射一项，并至少对应正文中的一个图片 URL")
        seen.add(token)
        if set(item) == {"token", "path"}:
            source = Path(item["path"])
            if not source.is_absolute() or not source.is_file():
                fail("图片 path 必须是已提供原图的绝对文件路径")
            content = source.read_bytes()
            mime, suffix = validate_image(content)
            frozen = "images/%03d%s" % (index + 1, suffix)
            contents[frozen] = content
            images.append(
                {
                    "token": token,
                    "kind": "local",
                    "sourcePath": str(source.resolve()),
                    "frozenPath": frozen,
                    "sha256": sha(content),
                    "mime": mime,
                }
            )
        elif set(item) == {"token", "url", "sha256"}:
            public_image_url(item["url"])
            if not valid_hash(item["sha256"]):
                fail("复用远程图片必须提供已核验原图的 SHA256")
            images.append(
                {"token": token, "kind": "remote", "url": item["url"], "sha256": item["sha256"]}
            )
        else:
            fail("图片映射只能是 token+path 或 token+url+sha256")
    if {span["token"] for span in spans} != seen:
        fail("审核稿中存在未明确映射的图片；不会自动从网页抓图或猜测图片")
    run = Path(run_dir).resolve()
    if run.exists():
        fail("run-dir 必须是全新目录，禁止覆盖旧提交记录")
    fields = {"assigneeId": assignee_id, "priority": priority, "evidence": evidence.strip()}
    manifest = {
        "schemaVersion": SCHEMA,
        "preparedAt": now(),
        "config": config,
        "title": title,
        "sourceConfigPath": str(Path(config_path).resolve()),
        "sourceTitlePath": str(title_source),
        "sourceTitleSha256": sha(title_bytes),
        "sourceBodyPath": str(body_source),
        "bodySha256": sha(body_bytes),
        "fields": fields,
        "images": images,
    }
    if state_after_create:
        manifest["stateAfterCreate"] = True
    manifest["submissionFingerprint"] = submission_fingerprint(manifest)
    run.mkdir(parents=True, mode=0o700)
    (run / "images").mkdir(mode=0o700)
    (run / "body.md").write_bytes(body_bytes)
    (run / "title.txt").write_text(title, encoding="utf-8")
    for name, content in contents.items():
        (run / name).write_bytes(content)
    save(run / "fields.json", fields, exclusive=True)
    save(run / "manifest.json", manifest, exclusive=True)
    digest = sha((run / "manifest.json").read_bytes())
    (run / "manifest.sha256").write_text(digest + "\n", encoding="ascii")
    return {
        "status": "prepared",
        "runDir": str(run),
        "manifestSha256": digest,
        "bodySha256": manifest["bodySha256"],
        "imageCount": len(images),
    }


def frozen(run_dir, require_sources=True):
    run = Path(run_dir).resolve()
    manifest_bytes = (run / "manifest.json").read_bytes()
    digest = sha(manifest_bytes)
    if digest != (run / "manifest.sha256").read_text().strip():
        fail("manifest 已改变；重新审核并准备新 run，不得继续提交")
    manifest = read_json(run / "manifest.json")
    normalize_config(manifest["config"])
    if submission_fingerprint(manifest) != manifest.get("submissionFingerprint"):
        fail("稳定提交指纹与冻结内容不符")
    body = (run / "body.md").read_bytes()
    if sha(body) != manifest["bodySha256"] or (run / "title.txt").read_text() != manifest["title"]:
        fail("冻结标题或正文已改变；必须重新审核并准备新 run")
    if read_json(run / "fields.json") != manifest["fields"]:
        fail("冻结字段已改变；必须重新审核并准备新 run")
    if require_sources:
        if sha(Path(manifest["sourceBodyPath"]).read_bytes()) != manifest["bodySha256"]:
            fail("最新保存的原始正文已改变；必须以最新稿重新审核并准备新 run")
        if sha(Path(manifest["sourceTitlePath"]).read_bytes()) != manifest["sourceTitleSha256"]:
            fail("原始标题已改变；必须重新审核并准备新 run")
    for item in manifest["images"]:
        if item["kind"] == "local":
            path = run / item["frozenPath"]
            if not path.is_relative_to(run / "images") or sha(path.read_bytes()) != item["sha256"]:
                fail("冻结原图已改变")
            if require_sources and sha(Path(item["sourcePath"]).read_bytes()) != item["sha256"]:
                fail("原始图片已改变；需重新审核图片")
    return run, manifest, digest, body.decode("utf-8")


def claim_submission(run, manifest):
    """Block a new run from replaying a prior successful or uncertain submission."""
    ledger = Path(manifest["sourceConfigPath"]).parent / ".bug-commit-ledger"
    ledger.mkdir(mode=0o700, exist_ok=True)
    claim_path = ledger / (manifest["submissionFingerprint"] + ".json")
    claim = {
        "schemaVersion": SCHEMA,
        "status": "uncertain",
        "startedAt": now(),
        "fingerprint": manifest["submissionFingerprint"],
        "runDir": str(run),
        "automaticRetry": False,
    }
    try:
        save(claim_path, claim, exclusive=True)
    except FileExistsError:
        prior = read_json(claim_path)
        fail(
            "相同内容在其他 run 已尝试提交，禁止重复写入；请只读核对旧 run：%s"
            % prior.get("runDir", "未知目录")
        )
    return claim_path


def load_token(config):
    source = config["credential"]
    if "env" in source:
        token = os.environ.get(source["env"], "").strip()
    else:
        if sys.platform != "darwin":
            fail("macOS 钥匙串凭据只能在 macOS 使用；其他平台请使用 env")
        result = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                source["keychainService"],
                "-a",
                source["keychainAccount"],
                "-w",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        token = result.stdout.decode("utf-8").strip() if result.returncode == 0 else ""
    if not token or "\n" in token or "\r" in token:
        fail("运行时凭据不可用；请在环境变量或系统钥匙串中配置，不要发送令牌到聊天")
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def network_transport(method, url, headers, body):
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=40) as response:
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                fail("响应超过读取上限；未保存响应内容")
            return response.status, raw
    except urllib.error.HTTPError as error:
        raise HttpFailure(error.code)
    except BugError:
        raise
    except Exception:
        fail("网络请求结果不确定；未重试，不能据此判断写入失败")


class Client:
    def __init__(self, config, token=None, transport=None):
        self.config = config
        self.base = "https://api.gitee.com/enterprises/%d" % config["enterpriseId"]
        self._token = token if token is not None else load_token(config)
        self.transport = transport or network_transport

    def api(self, method, path, payload=None, raw=None, content_type="application/json"):
        if not path.startswith("/") or ".." in path or "#" in path or "://" in path:
            fail("API 路径无效")
        url = self.base + path
        if raw is None and payload is not None:
            raw = request_bytes(payload)
        headers = {
            "Authorization": "Bearer " + self._token,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if raw is not None:
            headers["Content-Type"] = content_type
        status, response = self.transport(method, url, headers, raw)
        if not 200 <= status < 300:
            raise HttpFailure(status)
        try:
            data = json.loads(response)
        except (ValueError, UnicodeError):
            fail("Gitee 返回内容不是可核验 JSON；未重试")
        return status, data

    def image(self, url):
        public_image_url(url)
        status, raw = self.transport(
            "GET", url, {"User-Agent": USER_AGENT, "Accept": "image/*"}, None
        )
        if status != 200:
            raise HttpFailure(status)
        validate_image(raw)
        return raw


def response_id(data, key):
    if key + "_id" in data:
        return data[key + "_id"]
    value = data.get(key)
    return value.get("id") if isinstance(value, dict) else None


def list_all(client, path):
    rows = []
    seen = set()
    total = None
    for page in range(1, 1001):
        suffix = "&" if "?" in path else "?"
        _, data = client.api("GET", path + suffix + "page=%d&per_page=100" % page)
        if isinstance(data, list):
            items = data
            count = None
        elif isinstance(data, dict):
            items = data.get("data", data.get("list"))
            count = data.get("total_count")
        else:
            fail("列表响应结构无法核验")
        if not isinstance(items, list):
            fail("列表响应缺少 data/list 数组")
        if count is not None:
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                fail("列表总数无效")
            if total is not None and total != count:
                fail("列表总数在读取期间改变；停止核验")
            total = count
        for item in items:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("id"), int)
                or item["id"] in seen
            ):
                fail("列表包含重复或缺失 ID，不能确认完整性")
            seen.add(item["id"])
            rows.append(item)
        if total is not None and len(rows) >= total:
            if len(rows) != total:
                fail("列表数量超过声明总数")
            return rows
        if len(items) < 100:
            if total is not None and len(rows) != total:
                fail("列表不完整，停止核验")
            return rows
    fail("分页超过安全上限，未确认完整性")


def check_run(run_dir, client=None):
    run, manifest, digest, body = frozen(run_dir)
    config = manifest["config"]
    client = client or Client(config)
    _, parent = client.api("GET", "/issues/%s?qt=ident" % parent_ident(config))
    if (
        not isinstance(parent, dict)
        or parent.get("ident") != parent_ident(config)
        or response_id(parent, "program") != config["programId"]
    ):
        fail("父项标识或所属项目与已审核配置不符")
    parent_id = positive(parent.get("id"), "父项 ID")
    types = list_all(
        client, "/issue_types/program_issue_types?program_id=%d&category=bug" % config["programId"]
    )
    chosen = [item for item in types if item["id"] == config["issueTypeId"]]
    if len(chosen) != 1 or chosen[0].get("category", "bug") != "bug":
        fail("指定缺陷类型不是该项目可用的 Bug 类型")
    if "issueStateId" in config:
        states = list_all(client, "/issue_types/%d/issue_states" % config["issueTypeId"])
        if config["issueStateId"] not in [item["id"] for item in states]:
            fail("指定状态不是该缺陷类型的可用状态")
    assignee = manifest["fields"]["assigneeId"]
    if assignee is not None:
        members = list_all(client, "/programs/%d/members" % config["programId"])
        if not any(
            (response_id(item, "user") if response_id(item, "user") is not None else item["id"])
            == assignee
            for item in members
        ):
            fail("指定负责人不在项目成员中；不能借用父项或登录人默认负责人")
    result = {
        "status": "checked",
        "checkedAt": now(),
        "manifestSha256": digest,
        "parentId": parent_id,
        "parentIdent": parent["ident"],
        "programId": config["programId"],
        "issueTypeId": config["issueTypeId"],
        "requestedStateId": config.get("issueStateId"),
        "stateOnCreateGuaranteed": False if "issueStateId" in config else None,
        "assigneeId": assignee,
        "priority": manifest["fields"]["priority"],
    }
    save(run / "check.json", result)
    return result


def check_approval(path, manifest, digest):
    approval = read_json(path)
    if not isinstance(approval, dict):
        fail("approval 必须是基于真实用户回复记录的 JSON")
    if (
        approval.get("schemaVersion") != SCHEMA
        or approval.get("approvedBy") != "user"
        or approval.get("remoteWriteAuthorized") is not True
        or approval.get("manifestSha256") != digest
        or approval.get("bodySha256") != manifest["bodySha256"]
    ):
        fail("缺少针对当前审核稿及目标的用户批准，或批准 hash 不匹配")
    for key in ("conversationId", "evidence", "approvedAt"):
        if not isinstance(approval.get(key), str) or not approval[key].strip():
            fail("approval 缺少当前会话标识、用户批准原话或批准时间")
    try:
        approved = datetime.fromisoformat(approval["approvedAt"].replace("Z", "+00:00"))
        if approved.tzinfo is None:
            fail("批准时间必须含时区")
    except ValueError:
        fail("approvedAt 必须为带时区 ISO8601 时间")
    required = approval.get("secondaryConfirmationRequired")
    if not isinstance(required, bool):
        fail("必须记录当前会话是否要求二次确认；脚本不能推定授权规则")
    if required and not (
        isinstance(approval.get("secondaryConfirmationEvidence"), str)
        and approval["secondaryConfirmationEvidence"].strip()
    ):
        fail("当前会话要求二次确认，缺少用户的二次确认原话")
    return approval


def mutate_once(
    run, name, client, path, payload=None, raw=None, content_type="application/json", *, method="POST"
):
    receipt_path = run / (name + "-receipt.json")
    if receipt_path.exists():
        fail("此写请求已有回执，禁止重放；请仅执行 verify 或人工只读核对")
    request_data = raw if raw is not None else request_bytes(payload)
    receipt = {
        "schemaVersion": SCHEMA,
        "operation": name,
        "status": "uncertain",
        "startedAt": now(),
        "requestSha256": sha(request_data),
        "automaticRetry": False,
    }
    save(receipt_path, receipt, exclusive=True)
    try:
        status, data = client.api(method, path, payload=payload, raw=raw, content_type=content_type)
    except HttpFailure as error:
        receipt.update(status="http_response_not_replayed", httpStatus=error.status)
        save(receipt_path, receipt)
        raise
    except Exception:
        # Leave uncertain even for an unexpected local exception after dispatch.
        fail("写请求结果不确定，已保存回执；禁止重新上传或创建，请先只读核对")
    receipt.update(status="response_received", httpStatus=status)
    if isinstance(data, dict):
        if name == "create":
            if isinstance(data.get("id"), int) and data["id"] > 0:
                receipt["issueId"] = data["id"]
            if isinstance(data.get("ident"), str) and re.fullmatch(r"[A-Z0-9]+", data["ident"]):
                receipt["issueIdent"] = data["ident"]
        else:
            file_data = data.get("file")
            if isinstance(file_data, dict):
                try:
                    receipt["imageUrl"] = public_image_url(file_data.get("url"))
                except BugError:
                    pass
    save(receipt_path, receipt)
    return data, receipt, receipt_path


def substitute_images(body, replacements):
    result = body
    spans = image_spans(body)
    if set(span["token"] for span in spans) != set(replacements):
        fail("冻结稿图片映射发生变化")
    for span in reversed(spans):
        result = result[: span["start"]] + replacements[span["token"]] + result[span["end"] :]
    return result


def expected_payload(manifest, body, parent_id, image_results):
    mapping = {}
    if len(image_results) != len(manifest["images"]):
        fail("图片回执数量与冻结清单不一致")
    for original, actual in zip(manifest["images"], image_results):
        for key in original:
            if actual.get(key) != original[key]:
                fail("图片回执与冻结清单不一致")
        mapping[original["token"]] = public_image_url(actual.get("url"))
    description = substitute_images(body, mapping)
    validate_description(description)
    payload = {
        "title": manifest["title"],
        "description": description,
        "parent_id": parent_id,
        "program_id": manifest["config"]["programId"],
        "issue_type_id": manifest["config"]["issueTypeId"],
        "category": "bug",
        "assignee_id": manifest["fields"]["assigneeId"],
        "priority": manifest["fields"]["priority"],
    }
    if "issueStateId" in manifest["config"] and not manifest.get("stateAfterCreate"):
        payload["issue_state_id"] = manifest["config"]["issueStateId"]
    return payload


class ImageHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "img":
            self.sources.append(dict(attrs).get("src"))


def verify_run(run_dir, client=None, *, allow_state_mismatch=False):
    run, manifest, digest, body = frozen(run_dir, require_sources=False)
    config = manifest["config"]
    client = client or Client(config)
    receipt = read_json(run / "create-receipt.json")
    if not receipt.get("issueId"):
        fail("未收到可核验的已创建工作项 ID；请人工只读查找，禁止再次创建")
    request = read_json(run / "create-request.json")
    if sha(request_bytes(request)) != receipt.get("requestSha256"):
        fail("创建请求与写入前持久回执不一致，拒绝误验")
    check = read_json(run / "check.json")
    if check.get("manifestSha256") != digest or check.get("parentIdent") != parent_ident(config):
        fail("父项核验回执与冻结目标不一致")
    image_results = read_json(run / "image-results.json")
    expected = expected_payload(
        manifest, body, positive(check.get("parentId"), "已核验父项 ID"), image_results
    )
    if expected != request:
        fail("创建请求与冻结审核稿、目标或图片回执不一致，拒绝误验")
    _, issue = client.api("GET", "/issues/%d" % positive(receipt["issueId"], "已创建工作项 ID"))
    checks = {
        "id": issue.get("id") == receipt["issueId"],
        "ident": (
            isinstance(receipt.get("issueIdent"), str)
            and bool(re.fullmatch(r"[A-Z0-9]+", receipt["issueIdent"]))
            and issue.get("ident") == receipt["issueIdent"]
        ),
        "title": issue.get("title") == request["title"],
        "description": issue.get("description") == request["description"],
        "parent": response_id(issue, "parent") == request["parent_id"],
        "program": response_id(issue, "program") == request["program_id"],
        "type": response_id(issue, "issue_type") == request["issue_type_id"],
        "assignee": (
            (
                "assignee_id" in issue
                or (
                    "assignee" in issue
                    and (
                        issue["assignee"] is None
                        or isinstance(issue["assignee"], dict)
                        and "id" in issue["assignee"]
                    )
                )
            )
            and response_id(issue, "assignee") == request["assignee_id"]
        ),
        "priority": issue.get("priority") == request["priority"],
    }
    if "issueStateId" in config:
        checks["state"] = response_id(issue, "issue_state") == config["issueStateId"]
    expected_image_urls = [span["token"] for span in image_spans(request["description"])]
    if expected_image_urls:
        parser = ImageHTMLParser()
        html = issue.get("description_html")
        if isinstance(html, str):
            parser.feed(html)
        checks["renderedImageReferences"] = isinstance(html, str) and Counter(
            parser.sources
        ) == Counter(expected_image_urls)
    image_checks = []
    for item in image_results:
        data = client.image(item["url"])
        if item["kind"] == "local":
            mode = images_equal((run / item["frozenPath"]).read_bytes(), data)
        else:
            if sha(data) != item["sha256"]:
                fail("复用远程图片在提交后发生变化")
            mode = "bytes"
        image_checks.append({"url": item["url"], "verifiedBy": mode})
    success = all(checks.values())
    result = {
        "schemaVersion": SCHEMA,
        "status": "verified" if success else "readback_mismatch",
        "checkedAt": now(),
        "manifestSha256": digest,
        "issueId": issue.get("id"),
        "issueIdent": receipt.get("issueIdent"),
        "checks": checks,
        "images": image_checks,
        "actualStateId": response_id(issue, "issue_state"),
        "automaticCorrection": False,
    }
    if receipt.get("issueIdent"):
        parsed = urllib.parse.urlsplit(config["parentUrl"])
        result["issueUrl"] = urllib.parse.urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urllib.parse.urlencode({"issue": receipt["issueIdent"]}),
                "",
            )
        )
    save(run / "verification.json", result)
    receipt.update(status="verified" if success else "readback_mismatch", verifiedAt=now())
    save(run / "create-receipt.json", receipt)
    only_state = checks.get("state") is False and all(
        value for field, value in checks.items() if field != "state"
    )
    if not success and not (allow_state_mismatch and only_state):
        if only_state and manifest.get("stateAfterCreate"):
            fail(f"已创建 {receipt['issueIdent']}，Gitee 回读尚未达到所选状态")
        fail(
            "创建已返回 ID，但回读字段不一致：%s；不会自动 PUT、删除或重建"
            % ", ".join(key for key, value in checks.items() if not value)
        )
    return result


def submit(run_dir, approval_path, execute=False, client=None, *, set_created_state=None):
    if not execute:
        fail("缺少 --execute；本命令没有执行远程写入")
    run, manifest, digest, body = frozen(run_dir)
    if (run / "submission.json").exists() or (run / "create-receipt.json").exists():
        fail("此 run 已尝试提交，禁止再次执行；仅可 verify 只读核对")
    approval = check_approval(approval_path, manifest, digest)
    state_after_create = manifest.get("stateAfterCreate") is True
    if state_after_create and (set_created_state is None or "issueStateId" not in manifest["config"]):
        fail("已审批的提交状态缺少工作台流转步骤")
    client = client or Client(manifest["config"])
    validate_description(body, allow_image_sources=True)
    target = check_run(run, client)
    # Reused URLs must already be approved and verifiable before any write.
    image_results = []
    for item in manifest["images"]:
        if item["kind"] == "remote":
            if sha(client.image(item["url"])) != item["sha256"]:
                fail("复用远程图片与已批准 hash 不符，未执行任何写入")
    claim_path = claim_submission(run, manifest)
    save(
        run / "submission.json",
        {
            "schemaVersion": SCHEMA,
            "status": "started_once",
            "startedAt": now(),
            "manifestSha256": digest,
            "approvalSha256": sha(json_bytes(approval)),
            "automaticRetry": False,
        },
        exclusive=True,
    )
    # Store the actual user authorization locally; never synthesize one.
    save(run / "approved-evidence.json", approval, exclusive=True)
    replacements = {}
    for index, item in enumerate(manifest["images"]):
        if item["kind"] == "local":
            content = (run / item["frozenPath"]).read_bytes()
            boundary = "BugCommit" + uuid.uuid4().hex
            values = {
                "base64": "data:%s;base64,%s"
                % (item["mime"], base64.b64encode(content).decode("ascii")),
                "from": "enterprise",
                "form": "enterprise",
            }
            upload = b"".join(
                (
                    '--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                    % (boundary, key, value)
                ).encode("utf-8")
                for key, value in values.items()
            )
            upload += ("--%s--\r\n" % boundary).encode("ascii")
            data, receipt, receipt_path = mutate_once(
                run,
                "upload-%03d" % (index + 1),
                client,
                "/attach_files/upload_with_base_64",
                raw=upload,
                content_type="multipart/form-data; boundary=" + boundary,
            )
            if (
                not isinstance(data, dict)
                or data.get("success") is not True
                or not receipt.get("imageUrl")
            ):
                fail("未取得已核验的上传结果；不会重新上传或创建缺陷")
            url = receipt["imageUrl"]
            mode = images_equal(content, client.image(url))
            receipt.update(status="image_verified", sourceSha256=item["sha256"], verifiedBy=mode)
            save(receipt_path, receipt)
            image_results.append(dict(item, url=url, verifiedBy=mode))
        else:
            url = item["url"]
            image_results.append(dict(item, verifiedBy="bytes"))
        replacements[item["token"]] = url
        save(run / "image-results.json", image_results)
    if not manifest["images"]:
        save(run / "image-results.json", [])
    payload = expected_payload(manifest, body, target["parentId"], image_results)
    description = payload["description"]
    # Uploads take time: check the latest editable sources immediately before creation.
    frozen(run)
    save(run / "create-request.json", payload, exclusive=True)
    (run / "submitted-body.md").write_bytes(description.encode("utf-8"))
    data, receipt, _ = mutate_once(run, "create", client, "/issues", payload=payload)
    if not receipt.get("issueId") or not receipt.get("issueIdent"):
        fail("创建响应缺少明确 ID/编号，禁止重复建单；先只读核对")
    result = verify_run(run, client, allow_state_mismatch=state_after_create)
    if result["status"] == "readback_mismatch":
        set_created_state(run, client, result, target["requestedStateId"])
        result = verify_run(run, client)
    save(
        claim_path,
        {
            "schemaVersion": SCHEMA,
            "status": "verified",
            "finishedAt": now(),
            "fingerprint": manifest["submissionFingerprint"],
            "runDir": str(run),
            "issueId": result["issueId"],
            "issueIdent": result["issueIdent"],
            "automaticRetry": False,
        },
    )
    save(
        run / "submission.json",
        {
            "schemaVersion": SCHEMA,
            "status": "verified",
            "finishedAt": now(),
            "manifestSha256": digest,
            "approvalSha256": sha(json_bytes(approval)),
            "issueId": result["issueId"],
            "automaticRetry": False,
        },
    )
    return result
