"""管理本批创建额度与创建后对象绑定。

先保守预留额度，再绑定实际方案；中断后保留预留，防止恢复时重复创建。"""

import fcntl
import json
from pathlib import Path

from .engine import Blocked, atomic_json


class BatchLedger:
    """创建次数的持久化账本，保留保守预留及实际对象绑定。"""

    def __init__(self, path, grant):
        self.path = Path(path)
        self.grant = grant
        if (
            grant.get("confirmed") is not True
            or type(grant.get("create_limit")) is not int
            or grant["create_limit"] < 0
            or grant.get("ppt_limit") != 0
        ):
            raise Blocked("BATCH_AUTHORIZATION_REQUIRED")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def reserve(self, run_id, plan_hash):
        """在创建动作前预留额度；相同任务重复进入时复用原预留。"""
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = (
                json.loads(self.path.read_text())
                if self.path.exists()
                else {
                    "grant_id": self.grant["id"],
                    "project_id": self.grant.get("project_id", "example"),
                    "limit": self.grant["create_limit"],
                    "reservations": {},
                }
            )
            if state["grant_id"] != self.grant["id"]:
                raise Blocked("BATCH_GRANT_CHANGED")
            if (
                state.get("project_id", "example") != self.grant.get("project_id", "example")
                or state["limit"] != self.grant["create_limit"]
            ):
                raise Blocked("BATCH_PROJECT_OR_LIMIT_CHANGED")
            prior = state["reservations"].get(run_id)
            if prior:
                if prior["plan_hash"] != plan_hash:
                    raise Blocked("RESERVED_PLAN_CHANGED")
                return state
            if len(state["reservations"]) >= state["limit"]:
                raise Blocked("CREATE_BUDGET_EXHAUSTED")
            state["reservations"][run_id] = {
                "plan_hash": plan_hash,
                "status": "reserved_before_dispatch",
            }
            atomic_json(self.path, state)
            return state

    def bind(self, run_id, identity):
        """把预留记录关联到已确认创建成功的方案身份。"""
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(self.path.read_text())
            if state["grant_id"] != self.grant["id"] or state.get(
                "project_id", "example"
            ) != self.grant.get("project_id", "example"):
                raise Blocked("BATCH_PROJECT_OR_LIMIT_CHANGED")
            record = state["reservations"][run_id]
            if record.get("identity") and record["identity"] != identity:
                raise Blocked("CREATION_IDENTITY_CHANGED")
            record.update(status="created_verified", identity=identity)
            atomic_json(self.path, state)
