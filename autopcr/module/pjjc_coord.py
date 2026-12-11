"""pjjc 自动换防/换组 与 清日常/定时任务 的账号级协调。

语义：清日常/定时任务优先级更高。当它们在该账号上运行时，自动换防/换组
会暂停（释放账号锁与 client），等其结束后自动继续。

实现上只依赖 asyncio.Event，不引入任何第三方依赖，也不与其它模块产生循环导入。
"""

import asyncio
from typing import Dict

# 账号 token -> 清日常/定时任务是否正在执行（set 表示正在执行）
_cron_busy: Dict[str, asyncio.Event] = {}
# 账号 token -> 自动换防/换组是否在运行
_pjjc_active: Dict[str, asyncio.Event] = {}


def _event(store: Dict[str, asyncio.Event], key: str) -> asyncio.Event:
    ev = store.get(key)
    if ev is None:
        ev = asyncio.Event()
        store[key] = ev
    return ev


def mark_cron_busy(token: str):
    """标记该账号正在执行清日常/定时任务。"""
    _event(_cron_busy, token).set()


def mark_cron_idle(token: str):
    """标记该账号的清日常/定时任务已结束。"""
    _event(_cron_busy, token).clear()


def cron_is_busy(token: str) -> bool:
    ev = _cron_busy.get(token)
    return bool(ev and ev.is_set())


async def wait_cron_idle(token: str, poll: float = 0.5):
    """等待该账号上的清日常/定时任务结束。"""
    while cron_is_busy(token):
        await asyncio.sleep(poll)


def mark_pjjc_active(token: str):
    _event(_pjjc_active, token).set()


def mark_pjjc_inactive(token: str):
    ev = _pjjc_active.get(token)
    if ev:
        ev.clear()


def pjjc_is_active(token: str) -> bool:
    ev = _pjjc_active.get(token)
    return bool(ev and ev.is_set())


class cron_guard:
    """清日常/定时任务执行期间标记 busy，让自动换防/换组让路。

    用法::

        async with cron_guard(acc.token):
            await acc.do_daily()
    """

    def __init__(self, token: str):
        self.token = token

    async def __aenter__(self):
        mark_cron_busy(self.token)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        mark_cron_idle(self.token)
