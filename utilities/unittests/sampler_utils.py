"""Shared helpers for unit tests that run the real TimeoutSampler with a shrunken budget."""

from timeout_sampler import TimeoutSampler

_original_timeout_sampler_init = TimeoutSampler.__init__


def short_timeout_init(self: TimeoutSampler, *args: object, **kwargs: object) -> None:
    """Override TimeoutSampler.__init__ to expire almost immediately.

    Used by tests that assert the retry budget is exhausted; they must not
    depend on how many attempts fit before the deadline, so they assert only
    the raised TimeoutExpiredError and never the attempt count.
    """
    kwargs["wait_timeout"] = 0.05
    kwargs["sleep"] = 0.01
    _original_timeout_sampler_init(self, *args, **kwargs)


def retry_timeout_init(self: TimeoutSampler, *args: object, **kwargs: object) -> None:
    """Override TimeoutSampler.__init__ to leave room for a retry.

    Retry tests drive the second attempt to succeed, so the budget only has to
    outlast one attempt. A budget tied to one iteration made them flaky on
    loaded CI runners, where a single attempt can outlive the deadline.
    """
    kwargs["wait_timeout"] = 5
    kwargs["sleep"] = 0.01
    _original_timeout_sampler_init(self, *args, **kwargs)
