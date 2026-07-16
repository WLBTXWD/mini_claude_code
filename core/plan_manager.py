"""
Plan 文件管理器 (对应 Claude Code plan mode 的 plan file 管理)

负责 plan 文件的存储和读取。简化版使用 session_id 前缀作为文件名，
存储位置为 .mini_claude_code/plans/<session_id_prefix>.md
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from state.session import SessionState

DEFAULT_PLANS_DIR = ".mini_claude_code/plans"


@dataclass
class PlanInfo:
    """Plan 文件信息"""
    path: str
    slug: str
    content: str = ""


class PlanManager:
    """Plan 文件 CRUD 管理器"""

    def __init__(self, session: Optional[SessionState] = None):
        from state.session import get_session
        self._session = session or get_session()

    @property
    def slug(self) -> str:
        """获取 plan slug（基于 session_id 前 8 位）"""
        if not self._session.plan_slug:
            self._session.plan_slug = self._session.session_id[:8]
        return self._session.plan_slug

    @staticmethod
    def get_plans_directory(project_root: str = "") -> str:
        """获取/创建 plans 目录"""
        if not project_root:
            from state.session import get_session
            project_root = get_session().project_root or get_session().cwd
        plans_dir = os.path.join(project_root, DEFAULT_PLANS_DIR)
        os.makedirs(plans_dir, exist_ok=True)
        return plans_dir

    def get_plan_file_path(self) -> str:
        """返回 plan 文件的完整路径"""
        plans_dir = self.get_plans_directory(
            self._session.project_root or self._session.cwd
        )
        return os.path.join(plans_dir, f"{self.slug}.md")

    def get_plan(self) -> Optional[str]:
        """读取 plan 内容，文件不存在返回 None"""
        path = self.get_plan_file_path()
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None

    def write_plan(self, content: str) -> None:
        """写入 plan 内容到文件（自动创建目录）"""
        path = self.get_plan_file_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def plan_exists(self) -> bool:
        """检查 plan 文件是否存在"""
        return os.path.isfile(self.get_plan_file_path())

    def get_plan_info(self) -> PlanInfo:
        """获取 plan 信息（含内容）"""
        return PlanInfo(
            path=self.get_plan_file_path(),
            slug=self.slug,
            content=self.get_plan() or "",
        )
