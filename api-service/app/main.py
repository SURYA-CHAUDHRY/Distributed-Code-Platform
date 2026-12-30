import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app.auth import enforce_submission_limits
from app.cache import CacheMiddleware
from app.circuit_breaker import CircuitOpenError, publish_breaker
from app.config import settings
from app.languages import SUPPORTED_LANGUAGES
from app.database import Database
from app.queue import JobQueue
from app.stale_cleanup import stale_cleanup_loop
from app.schemas import (
    CreateSubmissionRequest,
    CreateSubmissionResponse,
    QueueJobMessage,
    SubmissionListItem,
    SubmissionResponse,
    SubmissionStatus,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await Database.connect()
    await JobQueue.connect()
    # Safety net: sweep submissions stranded in QUEUED/RUNNING when a
    # terminal update could not be written (e.g. MongoDB down at that
    # moment). See app/stale_cleanup.py.
    cleanup_task = asyncio.create_task(stale_cleanup_loop())
    logger.info("API service started")
    try:
        yield
    finally:
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)
        await JobQueue.disconnect()
        await Database.disconnect()


app = FastAPI(title="Code Platform API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Added last so it is outermost: safe GETs are served from cache before
# reaching CORS/routing.
app.add_middleware(CacheMiddleware)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post(
    "/submissions",
    response_model=CreateSubmissionResponse,
    dependencies=[Depends(enforce_submission_limits)],
)
async def create_submission(body: CreateSubmissionRequest):
    if body.language not in SUPPORTED_LANGUAGES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported language. Choose from: {', '.join(sorted(SUPPORTED_LANGUAGES))}",
        )

    code_bytes = len(body.code.encode("utf-8"))
    if code_bytes > settings.max_code_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"Code exceeds maximum size of {settings.max_code_bytes} bytes",
        )

    doc = await Database.create_submission(body.language, body.code)
    submission_id = str(doc["_id"])

    job = QueueJobMessage(
        submissionId=submission_id,
        language=body.language,
        code=body.code,
    )
    try:
        await publish_breaker.call(lambda: JobQueue.publish_job(job))
    except Exception as exc:
        # Never leave the submission stuck in QUEUED when it cannot be
        # enqueued: mark it FAILED (terminal) before returning 503.
        logger.exception("Failed to enqueue submission submissionId=%s", submission_id)
        try:
            await Database.update_status(
                submission_id,
                SubmissionStatus.FAILED,
                error=f"Failed to enqueue job: {exc}",
            )
        except Exception:
            logger.exception(
                "Failed to mark submission FAILED submissionId=%s", submission_id
            )
        if isinstance(exc, CircuitOpenError):
            detail = "Job queue unavailable (circuit breaker open)"
        else:
            detail = "Job queue unavailable"
        raise HTTPException(status_code=503, detail=detail) from exc

    logger.info("Created submission submissionId=%s", submission_id)
    return CreateSubmissionResponse(
        submissionId=submission_id,
        status=SubmissionStatus.QUEUED,
    )


@app.get("/submissions/{submission_id}", response_model=SubmissionResponse)
async def get_submission(submission_id: str):
    doc = await Database.get_submission(submission_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Submission not found")
    return SubmissionResponse(**Database.doc_to_response(doc))


@app.get("/submissions", response_model=list[SubmissionListItem])
async def list_submissions():
    docs = await Database.list_submissions(limit=50)
    return [
        SubmissionListItem(
            submissionId=str(d["_id"]),
            language=d["language"],
            status=d["status"],
            createdAt=d["createdAt"],
            updatedAt=d["updatedAt"],
        )
        for d in docs
    ]
