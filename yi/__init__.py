"""译阅应用包。

分层：infra（基础设施）→ domain（领域实现）→ application（应用层），main.py 为统一入口。
core/ 是独立内核包，可复用；它依赖 domain 的算法模块（docparse/llm）。
为避免导入副作用，子包不预加载模块，调用方按需 import。
"""
