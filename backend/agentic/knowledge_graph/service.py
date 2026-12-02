"""Service Neo4j dùng chung của agent: driver, đóng kết nối và làm ấm các mẫu context graph."""

import asyncio
import logging
import unicodedata

log = logging.getLogger(__name__)
# Giá trị canh: danh sách/map rỗng đổi kiểu tham số và làm Neo4j lập lại kế hoạch; giá trị này không khớp gì.
SENTINEL = "\x00"


def normalize(text):
    return "".join(
        c
        for c in unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
        if unicodedata.category(c) != "Mn"
    )


class GraphContextService:
    def __init__(self, settings, store=None, *, driver=None):
        self.settings = settings
        self.store = store
        self.driver = driver

    async def close(self):
        if self.driver is not None:
            await self.driver.close()

    async def keep_warm(self, interval=60.0):
        """Neo4j lập lại kế hoạch khi thống kê dữ liệu đổi (worker ghi liên tục): chạy lại các mẫu context graph
        định kỳ ở nền, để lần lập lại đó không rơi vào lượt chat của người dùng."""
        from .context.pipeline import warm_templates

        while True:
            try:
                await warm_templates(self)
            except Exception as exc:
                log.warning("kg_keep_warm_failed error_type=%s", type(exc).__name__)
            await asyncio.sleep(interval)
