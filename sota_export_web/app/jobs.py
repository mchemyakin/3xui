import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .archive import build_archive
from .exporter import ExportError, ExportResult, export_subscription

ExportFunction = Callable[..., Awaitable[ExportResult]]


@dataclass(slots=True)
class ScanJob:
    id: str
    session_id: str
    created_at: float
    status: str = "queued"
    processed: int = 0
    total: int = 0
    failed: int = 0
    exported: int = 0
    error: str | None = None
    subscription: dict[str, Any] | None = None
    archive: bytes | None = None
    download_name: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "processed": self.processed,
            "total": self.total,
            "failed": self.failed,
            "exported": self.exported,
            "error": self.error,
            "subscription": self.subscription,
            "download_url": f"/api/scans/{self.id}/download" if self.archive else None,
        }


class JobManager:
    def __init__(
        self,
        export_function: ExportFunction = export_subscription,
        device_id: str = "00000000-0000-4000-8000-000000000001",
        result_ttl: int = 1800,
    ) -> None:
        self._export = export_function
        self._device_id = device_id.replace("-", "")
        self._result_ttl = result_ttl
        self._jobs: dict[str, ScanJob] = {}
        self._export_lock = asyncio.Lock()

    def create(self, session_id: str, access_key: str) -> ScanJob:
        self._purge()
        job = ScanJob(secrets.token_urlsafe(24), session_id, time.time())
        self._jobs[job.id] = job
        job.task = asyncio.create_task(self._run(job, access_key))
        return job

    def get(self, job_id: str, session_id: str | None) -> ScanJob | None:
        job = self._jobs.get(job_id)
        if not job or not session_id or not secrets.compare_digest(job.session_id, session_id):
            return None
        return job

    def delete(self, job_id: str, session_id: str | None) -> bool:
        job = self.get(job_id, session_id)
        if not job:
            return False
        if job.task and not job.task.done():
            job.task.cancel()
        job.archive = None
        self._jobs.pop(job.id, None)
        return True

    async def close(self) -> None:
        tasks = [job.task for job in self._jobs.values() if job.task and not job.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for job in self._jobs.values():
            job.archive = None
        self._jobs.clear()

    async def _run(self, job: ScanJob, access_key: str) -> None:
        try:
            async with self._export_lock:
                job.status = "running"
                result = await self._export(
                    access_key,
                    self._device_id,
                    progress=lambda processed, total, failed: self._progress(
                        job, processed, total, failed
                    ),
                )
                job.subscription = result.subscription
                job.exported = len(result.records)
                job.failed = len(result.errors)
                job.archive = build_archive(result)
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                job.download_name = f"sota-export-{stamp}.zip"
                job.status = "completed_with_errors" if result.errors else "completed"
        except asyncio.CancelledError:
            raise
        except ExportError as error:
            job.status = "failed"
            job.error = str(error)
        except Exception:
            job.status = "failed"
            job.error = "Не удалось завершить экспорт. Повторите попытку позже."
        finally:
            access_key = ""

    @staticmethod
    def _progress(job: ScanJob, processed: int, total: int, failed: int) -> None:
        job.processed = processed
        job.total = total
        job.failed = failed

    def _purge(self) -> None:
        threshold = time.time() - self._result_ttl
        expired = [
            job_id
            for job_id, job in self._jobs.items()
            if job.status in {"completed", "completed_with_errors", "failed"}
            and job.created_at < threshold
        ]
        for job_id in expired:
            job = self._jobs.pop(job_id)
            job.archive = None
