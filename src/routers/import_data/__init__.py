"""账本数据导入 router(/api/v1/import/*)。

设计:.docs/web-ledger-import.md
"""
from fastapi import APIRouter

from . import ai_file, endpoints

router = APIRouter()
router.include_router(ai_file.router)
router.include_router(endpoints.router)

__all__ = ["router"]
