"""Expected application and adapter failures safe to represent in job state."""


class PipelineError(RuntimeError):
    """Base error for expected processing failures."""


class AudioProcessingError(PipelineError):
    """Input media cannot be decoded/converted or preprocessing failed."""


class UploadTooLarge(PipelineError):
    """The streamed upload exceeded the configured byte limit."""


class TranscriptionError(PipelineError):
    """STT backend failed or returned an unusable response."""


class DiarizationError(PipelineError):
    """Speaker diarization failed."""


class PromptError(PipelineError):
    """Prompt XML is missing or invalid."""


class ConflictError(RuntimeError):
    """A concurrent job or revision conflicts with the requested operation."""


class NotFoundError(RuntimeError):
    """An application resource is missing or unavailable to the caller."""


class LeaseLostError(ConflictError):
    """Job ownership expired or was replaced before a result could be committed."""


class QueueFullError(RuntimeError):
    """External requests have reached the persistent work backlog limit."""


class RetryableError(PipelineError):
    """A temporary infrastructure failure, optionally with a provider delay."""

    def __init__(self, message: str, retry_after: float = 0):
        """Keep a safe error message and a requested retry delay in seconds."""
        super().__init__(message)
        self.retry_after = retry_after
