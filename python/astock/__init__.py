"""Real-data layer for 韭菜军团, built on the endpoint knowledge of
simonlin1212/a-stock-data (Apache-2.0, SKILL.md V3.10.5).

Design rules:
- 只取真实数据，不生成/填充任何 mock 值；不可得字段写 null 并给出 error。
- 每个字段带 availableAt，供 PIT（point-in-time）对齐使用。
- 端点直连官方/腾讯/东财，不依赖 akshare 的版本化包装。
"""

from . import builder, sources

__all__ = ["builder", "sources"]
__version__ = "0.1.0"
