from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import TypedDict

    class _FailureInfoDict(TypedDict):
        message: str
        log_message: str
        return_code: int
