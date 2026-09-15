"""services 层：用例编排（沉淀管线、洞察任务等跨模块流程）。

依赖方向：services ──▶ core（接口/纯组件）+ conversations/users 等数据层；
server（HTTP 表现层）只调用 services，不内联业务流程。
"""
