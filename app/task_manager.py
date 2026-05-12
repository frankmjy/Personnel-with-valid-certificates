import uuid
import time
import os
import traceback
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Callable, Any
from concurrent.futures import ThreadPoolExecutor

try:
    from cleanup import cleanup_after_task
except Exception:
    cleanup_after_task = None


@dataclass
class TaskContext:
    task_id: str
    owner: str  # 任务所有者（登录用户名）
    status: str  # queued / running / completed / failed
    created_at: float
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    error: Optional[str] = None
    result: Optional[dict] = None
    logs: List[str] = field(default_factory=list)
    params: Dict[str, Any] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
    progress: float = 0.0
    intermediate_data: Dict[str, Any] = field(
        default_factory=dict
    )  # 存储运行时的中间数据（如人员列表）

    # 路径配置
    output_dir: str = ""  # 任务工作区 outputs/users/{owner}/workspace
    chrome_cache_dir: str = ""
    screenshots_dir: str = ""
    logs_file: str = ""
    result_dir: str = ""  # 用户结果目录 outputs/users/{owner}
    logging_callback: Optional[Callable[[str, str], None]] = None

    def to_dict(self):
        return {
            "task_id": self.task_id,
            "owner": self.owner,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "result": self.result,
            "params": self.params,
            "progress": self.progress,
            "logs": self.logs,  # 内存中已限制长度
            "people": self.intermediate_data.get("people", [])
            if self.intermediate_data
            else [],
            "is_running": self.status in ["queued", "running"],
        }

    def log(self, message: str):
        """添加日志：内存环形缓冲 + 文件持久化"""
        timestamp = time.strftime("[%H:%M:%S]", time.localtime())
        line = f"{timestamp} {message}"

        # 0. Global Callback
        # Access the manager instance... wait, TaskContext doesn't have reference to TaskManager
        # We need to inject the callback into TaskContext or have TaskManager set it on creation?
        # Or better yet, TaskManager creates TaskContext, so it can pass the callback?
        # A simpler way given existing structure: TaskManager sets a static log hook? No, unclean.
        # Let's see... TaskContext.log is called by the user code.
        # I'll just change TaskContext to allow setting a callback or being passed one.

        # 1. 内存：环形缓冲 (Max 500)
        self.logs.append(line)
        if len(self.logs) > 500:
            self.logs.pop(0)

        try:
            print(f"[task:{self.task_id}][user:{self.owner}] {line}", flush=True)
        except Exception:
            pass

        # 1.5 全局回调（用于 WebSocket 实时推送）
        if self.logging_callback:
            try:
                self.logging_callback(line, self.owner)
            except Exception:
                pass

        # 2. 持久化
        if self.logs_file:
            try:
                with open(self.logs_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass  # 忽略日志写入错误以免影响主流程


class QueueFullError(Exception):
    pass


class TaskManager:
    def __init__(self, outputs_root: str, max_concurrent: int = 3, max_queue: int = 5):
        self.outputs_root = outputs_root
        self.tasks: Dict[str, TaskContext] = {}
        self.executor = ThreadPoolExecutor(max_workers=max_concurrent)
        self.max_concurrent = max_concurrent
        self.max_queue = max_queue
        self.global_logger_callback = None
        self.global_event_callback = None

        # 确保基础目录存在
        os.makedirs(self.outputs_root, exist_ok=True)

    def set_global_logger_callback(self, callback: Callable[[str], None]):
        self.global_logger_callback = callback

    def set_global_event_callback(self, callback: Callable[[str, dict], None]):
        self.global_event_callback = callback

    def create_task(self, owner: str, params: dict = None) -> TaskContext:
        """创建新任务"""
        task_id = str(uuid.uuid4())
        timestamp = time.time()

        if params is None:
            params = {}

        # 规划目录结构：按用户持久化
        # outputs/users/{owner}/workspace
        user_root = os.path.join(self.outputs_root, "users", owner)
        workspace_dir = os.path.join(user_root, "workspace")
        result_dir = user_root  # 结果文件（Excel）放在用户根目录

        chrome_cache = os.path.join(workspace_dir, "chrome_cache", task_id)
        screenshots = os.path.join(workspace_dir, "screenshots")
        logs_file = os.path.join(workspace_dir, "logs.txt")

        # 创建目录
        os.makedirs(workspace_dir, exist_ok=True)
        os.makedirs(chrome_cache, exist_ok=True)
        os.makedirs(screenshots, exist_ok=True)
        os.makedirs(result_dir, exist_ok=True)

        ctx = TaskContext(
            task_id=task_id,
            owner=owner,
            params=params,
            status="queued",
            created_at=timestamp,
            output_dir=workspace_dir,  # 现在指向用户的固定工作目录
            chrome_cache_dir=chrome_cache,
            screenshots_dir=screenshots,
            logs_file=logs_file,
            result_dir=result_dir,
        )
        ctx.logging_callback = self.global_logger_callback

        self.tasks[task_id] = ctx
        return ctx

    def submit_task(self, task_id: str, func: Callable, **kwargs):
        """提交任务到线程池"""
        # 检查队列限流
        queued_count = sum(1 for t in self.tasks.values() if t.status == "queued")
        # 注意：这里的queued_count包含了当前这个刚创建但只要没进入running状态的任务
        # 但我们通常在create之后立即submit，所以应该允许一定缓冲，或者在create时就检查。
        # 更严谨的做法是：submit时检查现有queued数量（不包含自己，因为自己状态此时就是queued）
        # 但由于我们先 create(queued) 再 submit，所以 task已经在 dict 里且状态为queued。
        # 如果当前queued数量已经超过上限（包括正在submit的这个），则拒绝。

        # 简单逻辑：如果排队数量 > max_queue，则抛异常
        # 这里的 queued_count 包含了本任务
        if queued_count > self.max_queue:
            # 回滚状态为 failed
            ctx = self.tasks.get(task_id)
            if ctx:
                ctx.status = "failed"
                ctx.error = "System busy: queue full"
                ctx.finished_at = time.time()
            raise QueueFullError(f"Task queue is full (max {self.max_queue})")

        ctx = self.tasks.get(task_id)
        if not ctx:
            raise ValueError(f"Task {task_id} not found")

        # 记录启动参数
        ctx.params.update(kwargs)

        def _task_wrapper():
            ctx.status = "running"
            ctx.started_at = time.time()

            # 清理旧的日志文件内容，确保当前任务日志“新鲜”
            if ctx.logs_file and os.path.exists(ctx.logs_file):
                try:
                    with open(ctx.logs_file, "w", encoding="utf-8") as f:
                        f.write("")
                except Exception:
                    pass

            ctx.log(f"任务 {task_id} 开始执行 (Owner: {ctx.owner})")

            try:
                # 定义进度回调：将 Person 对象列表转为 dict 列表并存储
                def progress_monitor(people_objs):
                    try:
                        people_dicts = (
                            [p.to_dict() for p in people_objs] if people_objs else []
                        )
                        ctx.intermediate_data["people"] = people_dicts
                    except Exception as e:
                        print(f"Update progress failed: {e}")

                # 注入上下文相关参数到执行函数
                # 注意：被调用的函数需要负责接收 user_data_dir, screenshots_dir 和 logger
                result = func(
                    user_data_dir=ctx.chrome_cache_dir,
                    screenshots_dir=ctx.screenshots_dir,
                    result_dir=ctx.result_dir,  # 传入结果目录
                    logger=ctx.log,  # 传递日志回调
                    progress_callback=progress_monitor,
                    **kwargs,
                )
                ctx.result = result
                ctx.status = "completed"
                ctx.log("任务执行成功完成")
            except Exception as e:
                ctx.status = "failed"
                ctx.error = str(e)
                ctx.log(f"任务执行失败: {e}")
                tb = traceback.format_exc().strip()
                if tb:
                    for line in tb.splitlines():
                        ctx.log(line)
            finally:
                ctx.finished_at = time.time()
                if cleanup_after_task:
                    try:
                        active_cache_dirs = [
                            task.chrome_cache_dir
                            for task in self.tasks.values()
                            if task.task_id != ctx.task_id
                            and task.status in ("queued", "running")
                            and task.chrome_cache_dir
                        ]
                        cleanup_after_task(
                            outputs_root=self.outputs_root,
                            output_dir=ctx.output_dir,
                            result_dir=ctx.result_dir,
                            chrome_cache_dir=ctx.chrome_cache_dir,
                            screenshots_dir=ctx.screenshots_dir,
                            logs_file=ctx.logs_file,
                            status=ctx.status,
                            active_chrome_cache_dirs=active_cache_dirs,
                            logger=ctx.log,
                        )
                    except Exception as cleanup_error:
                        ctx.log(f"自动瘦身失败: {cleanup_error}")

        self.executor.submit(_task_wrapper)
        return ctx

    def get_task(self, task_id: str) -> Optional[TaskContext]:
        return self.tasks.get(task_id)

    def get_user_tasks(self, owner: str) -> List[TaskContext]:
        """获取指定用户的所有任务"""
        return [t for t in self.tasks.values() if t.owner == owner]
