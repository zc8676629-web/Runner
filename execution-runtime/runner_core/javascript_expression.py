"""统一读取可嵌入的 JavaScript 表达式，隔离代码格式与协议拼接边界。

页面脚本文件通常是一整个箭头函数或立即执行表达式。格式器可能追加语句分号；
将它包进另一对括号前，只去掉末尾分号，保留内部代码和业务含义。
"""


def expression_source(source):
    """返回可包在括号内的源码；只规范化首尾空白和单个结尾语句分号。

    这不是 JavaScript 压缩器或容错解析器。内部语法保持原样，错误仍交给运行环境报告。
    """
    expression = source.strip()
    if expression.endswith(";"):
        expression = expression[:-1].rstrip()
    return expression
