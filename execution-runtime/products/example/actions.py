"""定义仅作用于浏览器本地示例表单的 Action。"""


def build(version):
    """基于同一份动作接口构建带版本的独立清单。"""
    variants = {
        "example.form.visible": (
            "等待表单显示",
            {"op": "wait", "after": "form_visible", "timeout_ms": 3000},
            [],
        ),
        "example.form.fill": (
            "填写名称并核对实际值",
            {"op": "fill", "input": "name", "after": "value_verified", "timeout_ms": 3000},
            ["name"],
        ),
    }
    actions = {
        key: {
            "id": key,
            "project_id": "example",
            "kind": "atomic",
            "version": version,
            "business_name": name,
            "enabled": True,
            "preconditions": "本地示例输入框已显示且可交互",
            "success_conditions": {"web": step["after"]},
            "effects": {"kind": "page_interaction", "real_backend_write": False},
            "recovery": "在原页面重新观察，超时保留首次结果",
            "verification": {"level": "unverified", "sources": [], "requires_current_page": True},
            "input_parameters": {"web": inputs},
            "outputs": ["步骤状态"],
            "variants": {"web": step},
        }
        for key, (name, step, inputs) in variants.items()
    }
    return {
        "action_contract_version": 1,
        "project_id": "example",
        "version": version,
        "actions": actions,
    }
