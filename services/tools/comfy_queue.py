"""宿主拥有的本机 Comfy 队列。

职责：出图和出视频共用这一条队列。轮到谁，就由谁自己的线程执行，沙箱不能提交。
批量视频可以声明要等哪些出图任务结束；那些图还没好时，后面已经就绪的出图可以先跑。
参数：无。本模块没有进程入口。
返回值：无。
副作用：调用方会在轮到自己之前阻塞。
"""

from __future__ import annotations

import threading

_local = threading.local()


def current_kind() -> str | None:
    """当前线程正在跑的任务种类。

    职责：给测试和宿主确认这次调用确实排进了共用队列。
    参数：无。
    返回值：``image``、``video``，或当前不在队列任务里时为 None。
    副作用：无。
    """
    kind = getattr(_local, "kind", None)
    return kind if kind in ("image", "video") else None


class SharedComfyQueue:
    """一条本机队列，同时只跑一个任务。

    职责：出图和出视频按可以开始的顺序执行。视频可以等待指定的出图编号。
    参数：无。
    返回值：无。
    副作用：无后台线程。每个任务在调用 ``run`` 的那条线程里执行。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._seq = 0
        self._busy = False

    def reserve(self, kind: str, wait_for=()) -> str:
        """占一个队列位置。

        职责：立刻给出编号，供后面的视频声明要等哪一次出图。此时还不执行。
        参数：``kind`` 是 ``image`` 或 ``video``；``wait_for`` 是要等的任务编号。
        返回值：任务编号。
        副作用：把任务放进队列。沙箱没有这条入口。
        """
        if kind not in ("image", "video"):
            raise ValueError("队列只接受 image 和 video。")
        deps = tuple(item for item in wait_for if isinstance(item, str) and item)
        with self._cond:
            self._seq += 1
            job_id = f"cq_{self._seq:08d}"
            self._jobs[job_id] = {"kind": kind, "wait_for": deps, "done": False, "running": False}
            self._order.append(job_id)
            self._cond.notify_all()
        return job_id

    def run_reserved(self, job_id: str, fn, cancel_event=None):
        """在轮到这个编号时执行。

        职责：依赖还没结束，或前面有别的任务正在跑时，调用方等待。执行发生在调用方线程。
        取消事件置位时不再开始这一条，并把它从队列里拿掉。
        参数：``job_id`` 是 ``reserve`` 的返回值；``fn`` 是无参可调用对象；
        ``cancel_event`` 是可选的取消事件。
        返回值：``fn`` 的返回值。
        副作用：阻塞到任务结束。失败时原样抛出。
        """
        if not callable(fn):
            raise ValueError("任务必须是可调用对象。")
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job["done"] or job["running"]:
                raise ValueError("这个队列编号不能执行。")
            while True:
                if cancel_event is not None and getattr(cancel_event, "is_set", None) and cancel_event.is_set():
                    job["done"] = True
                    self._cond.notify_all()
                    from services.tools.video_host import VideoError

                    raise VideoError("user_cancelled", "任务已被用户中止")
                nxt = self._next_ready()
                if nxt == job_id and not self._busy:
                    self._busy = True
                    job["running"] = True
                    break
                self._cond.wait(0.2)
        try:
            _local.kind = job["kind"]
            return fn()
        finally:
            _local.kind = None
            with self._cond:
                self._busy = False
                job["running"] = False
                job["done"] = True
                self._cond.notify_all()

    def run(self, kind: str, fn, wait_for=(), cancel_event=None):
        """占位并等到自己执行完。

        职责：宿主出图和出视频都走这里。同一条队列。
        参数：``kind`` 是种类；``fn`` 是无参可调用对象；``wait_for`` 是要等的任务编号；
        ``cancel_event`` 是可选的取消事件。
        返回值：``fn`` 的返回值。
        副作用：阻塞到任务结束。
        """
        job_id = self.reserve(kind, wait_for)
        return self.run_reserved(job_id, fn, cancel_event=cancel_event)

    def _deps_done(self, job: dict) -> bool:
        """这个任务等的出图是不是都结束了。

        职责：编号还不在队列里时视为还没好，视频继续等。
        参数：``job`` 是队列里的记录。
        返回值：可以开始时为 True。
        副作用：无。
        """
        for dep in job["wait_for"]:
            other = self._jobs.get(dep)
            if other is None or not other["done"]:
                return False
        return True

    def _next_ready(self) -> str | None:
        """按提交顺序取第一个依赖已满足、还没跑的编号。

        职责：视频在等图时跳过它，让后面的出图先跑。
        参数：无。
        返回值：任务编号。现在没有可跑的任务时为 None。
        副作用：无。调用方需持有条件变量。
        """
        for job_id in self._order:
            job = self._jobs[job_id]
            if job["done"] or job["running"]:
                continue
            if self._deps_done(job):
                return job_id
        return None


# 进程内唯一的一条。出图和 Director 出视频都用它。沙箱拿不到这个对象。
shared_queue = SharedComfyQueue()
