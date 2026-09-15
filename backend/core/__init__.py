"""core 层：领域接口（ports）与纯业务组件。

依赖方向约定（见 docs/ARCHITECTURE.md）：
    server / services / chat  ──依赖──▶  core.ports（接口）
    adapters.*                ──实现──▶  core.ports
    core 不 import adapters / services / fastapi（保持零框架、零适配器依赖）。
"""
