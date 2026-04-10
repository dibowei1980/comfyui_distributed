from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Set

_monotonic_start: float = time.monotonic()
_utc_start: datetime = datetime.now(timezone.utc)
_lock: threading.Lock = threading.Lock()


def monotonic_now() -> float:
    return time.monotonic()


def monotonic_elapsed_since(start_mono: float) -> float:
    return time.monotonic() - start_mono


def monotonic_to_utc(mono_time: float) -> datetime:
    elapsed = mono_time - _monotonic_start
    return _utc_start + timedelta(seconds=elapsed)


def utc_to_monotonic(utc_time: datetime) -> float | None:
    if utc_time.tzinfo is None:
        utc_time = utc_time.replace(tzinfo=timezone.utc)
    elapsed = (utc_time - _utc_start).total_seconds()
    if elapsed < 0:
        return None
    return _monotonic_start + elapsed


@dataclass
class WorkerLiveness:
    worker_id: str
    last_heartbeat_mono: float
    last_heartbeat_utc: datetime
    consecutive_misses: int = 0
    status: str = "online"
    heartbeat_count: int = 0


@dataclass
class TaskTimeout:
    task_id: int
    worker_id: str
    started_mono: float
    timeout_mono: float
    timeout_sec: int
    status: str = "running"


class LivenessTracker:
    def __init__(
        self,
        heartbeat_timeout_sec: int,
        max_consecutive_misses: int = 1,
    ) -> None:
        self._heartbeat_timeout_sec = heartbeat_timeout_sec
        self._max_consecutive_misses = max_consecutive_misses
        self._workers: dict[str, WorkerLiveness] = {}
        self._lock = threading.Lock()

    def record_heartbeat(
        self,
        worker_id: str,
        heartbeat_utc: datetime | None = None,
    ) -> int:
        now_mono = monotonic_now()
        now_utc = heartbeat_utc if heartbeat_utc is not None else datetime.now(timezone.utc)
        
        with self._lock:
            if worker_id in self._workers:
                worker = self._workers[worker_id]
                worker.last_heartbeat_mono = now_mono
                worker.last_heartbeat_utc = now_utc
                worker.consecutive_misses = 0
                worker.status = "online"
                worker.heartbeat_count += 1
                return worker.heartbeat_count
            else:
                self._workers[worker_id] = WorkerLiveness(
                    worker_id=worker_id,
                    last_heartbeat_mono=now_mono,
                    last_heartbeat_utc=now_utc,
                    consecutive_misses=0,
                    status="online",
                    heartbeat_count=1,
                )
                return 1

    def check_timeout(self, worker_id: str) -> bool:
        with self._lock:
            if worker_id not in self._workers:
                return True
            
            worker = self._workers[worker_id]
            elapsed = monotonic_now() - worker.last_heartbeat_mono
            
            if elapsed >= self._heartbeat_timeout_sec:
                worker.consecutive_misses += 1
                if worker.consecutive_misses >= self._max_consecutive_misses:
                    worker.status = "offline"
                    return True
            
            return False

    def get_elapsed_seconds(self, worker_id: str) -> float | None:
        with self._lock:
            if worker_id not in self._workers:
                return None
            return monotonic_now() - self._workers[worker_id].last_heartbeat_mono

    def get_last_heartbeat_utc(self, worker_id: str) -> datetime | None:
        with self._lock:
            if worker_id not in self._workers:
                return None
            return self._workers[worker_id].last_heartbeat_utc

    def get_heartbeat_count(self, worker_id: str) -> int:
        with self._lock:
            if worker_id not in self._workers:
                return 0
            return self._workers[worker_id].heartbeat_count

    def get_worker_status(self, worker_id: str) -> str:
        with self._lock:
            if worker_id not in self._workers:
                return "unknown"
            return self._workers[worker_id].status

    def mark_offline(self, worker_id: str) -> None:
        with self._lock:
            if worker_id in self._workers:
                self._workers[worker_id].status = "offline"

    def mark_online(self, worker_id: str) -> None:
        with self._lock:
            if worker_id in self._workers:
                self._workers[worker_id].status = "online"
                self._workers[worker_id].consecutive_misses = 0

    def remove_worker(self, worker_id: str) -> None:
        with self._lock:
            self._workers.pop(worker_id, None)

    def get_all_timed_out(self) -> Set[str]:
        now_mono = monotonic_now()
        timed_out: set[str] = set()
        
        with self._lock:
            for worker_id, worker in self._workers.items():
                elapsed = now_mono - worker.last_heartbeat_mono
                if elapsed >= self._heartbeat_timeout_sec:
                    worker.consecutive_misses += 1
                    if worker.consecutive_misses >= self._max_consecutive_misses:
                        worker.status = "offline"
                        timed_out.add(worker_id)
        
        return timed_out

    def recover_from_db(self, workers_data: list[dict]) -> None:
        now_mono = monotonic_now()
        
        with self._lock:
            for data in workers_data:
                worker_id = data.get("worker_id")
                last_heartbeat = data.get("last_heartbeat")
                status = data.get("status", "online")
                
                if not worker_id:
                    continue
                
                if last_heartbeat is None:
                    continue
                
                if isinstance(last_heartbeat, str):
                    try:
                        last_heartbeat = datetime.fromisoformat(
                            last_heartbeat.replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                
                if last_heartbeat.tzinfo is None:
                    last_heartbeat = last_heartbeat.replace(tzinfo=timezone.utc)
                
                mono_time = utc_to_monotonic(last_heartbeat)
                if mono_time is None:
                    continue
                
                self._workers[worker_id] = WorkerLiveness(
                    worker_id=worker_id,
                    last_heartbeat_mono=mono_time,
                    last_heartbeat_utc=last_heartbeat,
                    consecutive_misses=0,
                    status=status,
                )


class TaskTimeoutTracker:
    def __init__(self, default_timeout_sec: int) -> None:
        self._default_timeout_sec = default_timeout_sec
        self._tasks: dict[int, TaskTimeout] = {}
        self._lock = threading.Lock()

    def start_task(
        self,
        task_id: int,
        worker_id: str,
        timeout_sec: int | None = None,
    ) -> None:
        now_mono = monotonic_now()
        timeout = timeout_sec if timeout_sec is not None else self._default_timeout_sec
        
        with self._lock:
            self._tasks[task_id] = TaskTimeout(
                task_id=task_id,
                worker_id=worker_id,
                started_mono=now_mono,
                timeout_mono=now_mono + timeout,
                timeout_sec=timeout,
                status="running",
            )

    def complete_task(self, task_id: int) -> None:
        with self._lock:
            self._tasks.pop(task_id, None)

    def cancel_task(self, task_id: int) -> None:
        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id].status = "cancelled"

    def is_timeout(self, task_id: int) -> bool:
        with self._lock:
            if task_id not in self._tasks:
                return False
            
            task = self._tasks[task_id]
            if task.status != "running":
                return False
            
            return monotonic_now() >= task.timeout_mono

    def get_remaining_seconds(self, task_id: int) -> float | None:
        with self._lock:
            if task_id not in self._tasks:
                return None
            
            task = self._tasks[task_id]
            remaining = task.timeout_mono - monotonic_now()
            return max(0.0, remaining)

    def get_all_timed_out(self) -> Set[int]:
        now_mono = monotonic_now()
        timed_out: set[int] = set()
        
        with self._lock:
            for task_id, task in self._tasks.items():
                if task.status == "running" and now_mono >= task.timeout_mono:
                    timed_out.add(task_id)
        
        return timed_out

    def get_tasks_by_worker(self, worker_id: str) -> list[int]:
        with self._lock:
            return [
                task.task_id
                for task in self._tasks.values()
                if task.worker_id == worker_id
            ]

    def remove_worker_tasks(self, worker_id: str) -> list[int]:
        with self._lock:
            to_remove = [
                task_id
                for task_id, task in self._tasks.items()
                if task.worker_id == worker_id
            ]
            for task_id in to_remove:
                self._tasks.pop(task_id, None)
            return to_remove

    def recover_from_db(self, tasks_data: list[dict]) -> None:
        with self._lock:
            for data in tasks_data:
                task_id = data.get("task_id")
                worker_id = data.get("worker_id")
                started_at = data.get("started_at")
                timeout_at = data.get("timeout_at")
                status = data.get("status", "running")
                
                if not task_id or not worker_id:
                    continue
                
                if status != "running":
                    continue
                
                if started_at is None or timeout_at is None:
                    continue
                
                if isinstance(started_at, str):
                    try:
                        started_at = datetime.fromisoformat(
                            started_at.replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                
                if isinstance(timeout_at, str):
                    try:
                        timeout_at = datetime.fromisoformat(
                            timeout_at.replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                
                if started_at.tzinfo is None:
                    started_at = started_at.replace(tzinfo=timezone.utc)
                if timeout_at.tzinfo is None:
                    timeout_at = timeout_at.replace(tzinfo=timezone.utc)
                
                started_mono = utc_to_monotonic(started_at)
                timeout_mono = utc_to_monotonic(timeout_at)
                
                if started_mono is None or timeout_mono is None:
                    continue
                
                self._tasks[task_id] = TaskTimeout(
                    task_id=task_id,
                    worker_id=worker_id,
                    started_mono=started_mono,
                    timeout_mono=timeout_mono,
                    timeout_sec=int((timeout_at - started_at).total_seconds()),
                    status=status,
                )


@dataclass
class AssignedTask:
    task_id: int
    worker_id: str
    assigned_mono: float
    timeout_mono: float
    timeout_sec: int
    status: str = "assigned"


class AssignedTaskTracker:
    def __init__(self, default_timeout_sec: int) -> None:
        self._default_timeout_sec = default_timeout_sec
        self._tasks: dict[int, AssignedTask] = {}
        self._lock = threading.Lock()

    def assign_task(
        self,
        task_id: int,
        worker_id: str,
        timeout_sec: int | None = None,
    ) -> None:
        now_mono = monotonic_now()
        timeout = timeout_sec if timeout_sec is not None else self._default_timeout_sec
        
        with self._lock:
            self._tasks[task_id] = AssignedTask(
                task_id=task_id,
                worker_id=worker_id,
                assigned_mono=now_mono,
                timeout_mono=now_mono + timeout,
                timeout_sec=timeout,
                status="assigned",
            )

    def complete_task(self, task_id: int) -> None:
        with self._lock:
            self._tasks.pop(task_id, None)

    def start_task(self, task_id: int) -> None:
        with self._lock:
            self._tasks.pop(task_id, None)

    def cancel_task(self, task_id: int) -> None:
        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id].status = "cancelled"

    def is_timeout(self, task_id: int) -> bool:
        with self._lock:
            if task_id not in self._tasks:
                return False
            
            task = self._tasks[task_id]
            if task.status != "assigned":
                return False
            
            return monotonic_now() >= task.timeout_mono

    def get_remaining_seconds(self, task_id: int) -> float | None:
        with self._lock:
            if task_id not in self._tasks:
                return None
            
            task = self._tasks[task_id]
            remaining = task.timeout_mono - monotonic_now()
            return max(0.0, remaining)

    def get_all_timed_out(self) -> Set[int]:
        now_mono = monotonic_now()
        timed_out: set[int] = set()
        
        with self._lock:
            for task_id, task in self._tasks.items():
                if task.status == "assigned" and now_mono >= task.timeout_mono:
                    timed_out.add(task_id)
        
        return timed_out

    def get_tasks_by_worker(self, worker_id: str) -> list[int]:
        with self._lock:
            return [
                task.task_id
                for task in self._tasks.values()
                if task.worker_id == worker_id
            ]

    def remove_worker_tasks(self, worker_id: str) -> list[int]:
        with self._lock:
            to_remove = [
                task_id
                for task_id, task in self._tasks.items()
                if task.worker_id == worker_id
            ]
            for task_id in to_remove:
                self._tasks.pop(task_id, None)
            return to_remove

    def recover_from_db(self, tasks_data: list[dict]) -> None:
        with self._lock:
            for data in tasks_data:
                task_id = data.get("task_id")
                worker_id = data.get("worker_id")
                assigned_at = data.get("assigned_at")
                status = data.get("status", "assigned")
                
                if not task_id or not worker_id:
                    continue
                
                if status != "assigned":
                    continue
                
                if assigned_at is None:
                    continue
                
                if isinstance(assigned_at, str):
                    try:
                        assigned_at = datetime.fromisoformat(
                            assigned_at.replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                
                if assigned_at.tzinfo is None:
                    assigned_at = assigned_at.replace(tzinfo=timezone.utc)
                
                assigned_mono = utc_to_monotonic(assigned_at)
                if assigned_mono is None:
                    continue
                
                timeout_mono = assigned_mono + self._default_timeout_sec
                
                self._tasks[task_id] = AssignedTask(
                    task_id=task_id,
                    worker_id=worker_id,
                    assigned_mono=assigned_mono,
                    timeout_mono=timeout_mono,
                    timeout_sec=self._default_timeout_sec,
                    status=status,
                )


_liveness_tracker: LivenessTracker | None = None
_task_timeout_tracker: TaskTimeoutTracker | None = None
_assigned_task_tracker: AssignedTaskTracker | None = None
_tracker_lock = threading.Lock()


def init_liveness_tracker(
    heartbeat_timeout_sec: int,
    max_consecutive_misses: int = 1,
) -> LivenessTracker:
    global _liveness_tracker
    with _tracker_lock:
        if _liveness_tracker is None:
            _liveness_tracker = LivenessTracker(
                heartbeat_timeout_sec=heartbeat_timeout_sec,
                max_consecutive_misses=max_consecutive_misses,
            )
        return _liveness_tracker


def get_liveness_tracker() -> LivenessTracker | None:
    return _liveness_tracker


def init_task_timeout_tracker(default_timeout_sec: int) -> TaskTimeoutTracker:
    global _task_timeout_tracker
    with _tracker_lock:
        if _task_timeout_tracker is None:
            _task_timeout_tracker = TaskTimeoutTracker(default_timeout_sec=default_timeout_sec)
        return _task_timeout_tracker


def get_task_timeout_tracker() -> TaskTimeoutTracker | None:
    return _task_timeout_tracker


def init_assigned_task_tracker(default_timeout_sec: int) -> AssignedTaskTracker:
    global _assigned_task_tracker
    with _tracker_lock:
        if _assigned_task_tracker is None:
            _assigned_task_tracker = AssignedTaskTracker(default_timeout_sec=default_timeout_sec)
        return _assigned_task_tracker


def get_assigned_task_tracker() -> AssignedTaskTracker | None:
    return _assigned_task_tracker
