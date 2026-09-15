"""adapters 层：core.ports 接口的具体实现。

只允许两方向的依赖：
    adapters.* ──▶ core.ports（接口）
    adapters.* ──▶ users / config（基础设施）
高层模块（server / services / chat）禁止直接 import 本包内部细节，
统一走 adapters.factory 组装。
"""
