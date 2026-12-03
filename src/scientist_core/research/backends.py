"""执行后端标识独立于科学方法和实现版本。"""
from enum import Enum

GENERATED = "python.generated.v1"


class ExecutionBackend(str, Enum):
    REGISTERED_SKLEARN = "sklearn_registered"
    GENERATED_PYTHON = "python_generated"

    @classmethod
    def for_executor(cls, executor_id: str) -> "ExecutionBackend":
        return cls.GENERATED_PYTHON if executor_id == GENERATED else cls.REGISTERED_SKLEARN
