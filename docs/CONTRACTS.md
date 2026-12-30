# Data Contracts

Shared schemas used across api-service, worker-service, and websocket-service.

## SubmissionStatus

`QUEUED` | `RUNNING` | `COMPLETED` | `FAILED` | `TIMEOUT`

## MongoDB — `submissions`

| Field | Type |
|-------|------|
| `_id` | ObjectId |
| `language` | string (`python` in v1) |
| `code` | string |
| `status` | SubmissionStatus |
| `stdout` | string \| null |
| `stderr` | string \| null |
| `exitCode` | int \| null |
| `error` | string \| null |
| `createdAt` | datetime (UTC) |
| `updatedAt` | datetime (UTC) |

## RabbitMQ — `code_jobs` queue message

```json
{
  "submissionId": "674a1b2c3d4e5f6789012345",
  "language": "python",
  "code": "print('Hello')"
}
```

Topology: durable queue `code_jobs` dead-letters to exchange
`code_jobs.dlx` (direct) → durable queue `code_jobs.dlq`. Messages are
persistent with header `x-retry-count` (starts at 0). On infrastructure
failure the worker republishes with the header incremented, up to
`MAX_JOB_RETRIES` (default 3); the next failure (and any malformed
message immediately) is rejected without requeue → DLQ, and the
submission is marked `FAILED`. User-code failures (non-zero exit,
timeout) are terminal results, not retries.

## Redis — channel `submission:{submissionId}`

```json
{
  "submissionId": "674a1b2c3d4e5f6789012345",
  "status": "RUNNING",
  "stdout": null,
  "stderr": null,
  "exitCode": null,
  "error": null
}
```

Terminal events include `stdout`, `stderr`, and `exitCode` when available.
