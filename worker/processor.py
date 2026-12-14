from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import Settings
from core.logging import get_logger, request_id_var
from db.models import Candidate, Job, ResumeFile, Screening, ScreeningStatus
from llm.base import CircuitOpenError, LLMError, PermanentLLMError
from llm.structured import StructuredLLM
from screening.pipeline import UnreadableResumeError, run_screening
from screening.prompts import JobSpec
from worker.queue import ClaimedJob, finish, retry_later

log = get_logger(__name__)


async def process_job(maker: async_sessionmaker[AsyncSession], llm: StructuredLLM, settings: Settings,
                      job: ClaimedJob) -> ScreeningStatus:
    async with maker() as session:
        screening = await session.get(Screening, job.screening_id)
        if screening is None:  # deleted while queued
            return ScreeningStatus.FAILED
        request_id_var.set(screening.request_id)
        job_row = await session.get(Job, screening.job_id)
        pdf = (await session.execute(
            select(ResumeFile.data).where(ResumeFile.candidate_id == screening.candidate_id)
        )).scalar_one_or_none()
        if job_row is None or pdf is None:
            await finish(session, job, status=ScreeningStatus.FAILED, last_error="job or resume file missing")
            return ScreeningStatus.FAILED
        spec = JobSpec(title=job_row.title, description=job_row.description,
                       must_have=list(job_row.must_have), nice_to_have=list(job_row.nice_to_have))
        candidate_id = screening.candidate_id

    log.info("screening_started", screening_id=str(job.screening_id), attempt=job.attempt)
    async with maker() as session:
        try:
            outcome = await run_screening(pdf, spec, llm, settings)
        except UnreadableResumeError as exc:
            log.warning("screening_failed", screening_id=str(job.screening_id), error=str(exc))
            await finish(session, job, status=ScreeningStatus.FAILED, last_error=str(exc))
            return ScreeningStatus.FAILED
        except PermanentLLMError as exc:
            log.error("screening_failed_llm_rejected", screening_id=str(job.screening_id), error=str(exc)[:500])
            await finish(session, job, status=ScreeningStatus.FAILED, last_error=f"LLM rejected request: {exc}")
            return ScreeningStatus.FAILED
        except CircuitOpenError as exc:
            log.warning("screening_deferred_circuit_open", screening_id=str(job.screening_id))
            return await retry_later(session, job, error=str(exc), delay_seconds=settings.breaker_cooldown_seconds,
                                     max_attempts=settings.worker_max_attempts, refund_attempt=True)
        except LLMError as exc:
            log.warning("screening_transient_failure", screening_id=str(job.screening_id), error=str(exc))
            return await retry_later(session, job, error=str(exc), delay_seconds=settings.worker_retry_delay_seconds,
                                     max_attempts=settings.worker_max_attempts)
        except Exception as exc:  # unknown bug: retry, then dead-letter, never kill the worker loop
            log.exception("screening_unexpected_error", screening_id=str(job.screening_id))
            return await retry_later(session, job, error=f"{type(exc).__name__}: {exc}",
                                     delay_seconds=settings.worker_retry_delay_seconds,
                                     max_attempts=settings.worker_max_attempts)

        status = ScreeningStatus.NEEDS_REVIEW if outcome.needs_review else ScreeningStatus.COMPLETED
        owned = await finish(
            session, job,
            status=status,
            last_error=outcome.review_reason,
            extracted_text=outcome.extracted_text,
            used_pdf_fallback=outcome.used_pdf_fallback,
            truncated=outcome.truncated,
            parsed=outcome.parsed,
            rubric=outcome.rubric,
            score=outcome.score,
            score_breakdown=outcome.score_breakdown,
            questions=outcome.questions,
            flags=outcome.flags,
            verification_pass_rate=outcome.verification_pass_rate,
            metrics=outcome.metrics(),
            raw_llm_output=outcome.raw_llm_output,
        )
        if owned:
            candidate = await session.get(Candidate, candidate_id)
            if candidate is not None:
                candidate.display_name = outcome.candidate_name
                candidate.email = outcome.candidate_email
                await session.commit()
        else:
            log.warning("screening_result_discarded_lost_lock", screening_id=str(job.screening_id))
    log.info("screening_finished", screening_id=str(job.screening_id), status=status.value,
             score=outcome.score, verification_pass_rate=outcome.verification_pass_rate,
             cost_usd=outcome.metrics()["total_cost_usd"])
    return status
