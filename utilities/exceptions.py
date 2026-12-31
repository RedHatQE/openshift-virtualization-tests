import multiprocessing
from multiprocessing.context import ForkContext

# Use fork context to avoid pickling issues like Kubernetes clients containing thread locks
_FORK_CONTEXT: ForkContext = multiprocessing.get_context("fork")


class UtilityPodNotFoundError(Exception):
    def __init__(self, node):
        self.node = node

    def __str__(self):
        return f"Utility pod not found for node: {self.node}"


class ResourceValueError(Exception):
    pass


class ResourceMissingFieldError(Exception):
    pass


class ResourceMismatch(Exception):
    pass


class CnvInstallStateError(Exception):
    """The cluster state does not allow determining how CNV is installed (OLM v0 or OLM v1)."""


class CnvBundleNotFoundInCatalogError(CnvInstallStateError):
    """The catalog of the installed CNV does not hold an olm.bundle with the name of the installed bundle."""


class CnvBundleMetadataResolutionError(CnvInstallStateError):
    """The metadata of the installed CNV bundle could not be read from its catalog (catalogd or the catalog image)."""


class MissingEnvironmentVariableError(Exception):
    pass


class JiraServiceAccountError(Exception):
    pass


# code from https://stackoverflow.com/questions/19924104/python-multiprocessing-handling-child-errors-in-parent
class ProcessWithException(_FORK_CONTEXT.Process):  # type: ignore[name-defined]
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pconn, self._cconn = multiprocessing.Pipe()
        self._exception = None

    def run(self):
        try:
            super().run()
            self._cconn.send(None)
        except Exception as e:
            self._cconn.send(e)
            raise

    @property
    def exception(self):
        if self._pconn.poll():
            self._exception = self._pconn.recv()
        return self._exception


class ClusterSanityError(Exception):
    def __init__(self, err_str):
        self.err_str = err_str

    def __str__(self):
        return self.err_str


class OsDictNotFoundError(Exception):
    pass


class StorageCheckupConditionTimeoutExpiredError(Exception):
    pass


class DataVolumeConditionMessageNotFoundError(Exception):
    def __init__(
        self, dv_name: str, expected_message: str, last_conditions: list[dict[str, str]] | None = None
    ) -> None:
        self.dv_name = dv_name
        self.expected_message = expected_message
        self.last_conditions = last_conditions
        super().__init__(str(self))

    def __str__(self) -> str:
        msg = f"Expected message '{self.expected_message}' not found in DataVolume '{self.dv_name}' conditions."
        if self.last_conditions:
            msg += f" Last seen conditions: {self.last_conditions}"
        return msg


class StorageMigrationError(Exception):
    pass


class StorageSanityError(Exception):
    def __init__(self, err_str):
        self.err_str = err_str

    def __str__(self):
        return self.err_str


class ServicePortNotFoundError(Exception):
    def __init__(self, port_number, service_name):
        self.port_number = port_number
        self.service_name = service_name

    def __str__(self):
        return f"Port {self.port_number} was not found in service {self.service_name}"


class UrlNotFoundError(Exception):
    def __init__(self, url_request):
        self.url_request = url_request

    def __str__(self):
        return f"{self.url_request.url} not found. status code is: {self.url_request.status_code}"


class MissingResourceException(Exception):
    def __init__(self, resource):
        self.resource = resource

    def __str__(self):
        return f"No resources of type {self.resource} were found. Please check the test environment setup."


class UnsupportedGPUDeviceError(Exception):
    """Exception raised when a GPU device ID is not supported."""


class UnsupportedCPUArchitectureError(Exception):
    """Exception raised when a CPU architecture is not supported."""


class MigrationStuckSchedulingError(Exception):
    """Exception raised when a migration is stuck in Scheduling state."""

    def __init__(self, migration_name: str) -> None:
        self.migration_name = migration_name

    def __str__(self) -> str:
        return f"Migration {self.migration_name} is stuck in Scheduling state."


class MigrationFailedError(Exception):
    """Exception raised when a migration reaches terminal Failed phase."""

    def __init__(self, migration_name: str) -> None:
        self.migration_name = migration_name

    def __str__(self) -> str:
        return f"Migration {self.migration_name} reached terminal Failed phase."


def raise_multiple_exceptions(exceptions):
    """Raising multiple exceptions

    TODO: Move to using
    https://docs.python.org/3/tutorial/errors.html#raising-and-handling-multiple-unrelated-exceptions
    To be used when multiple exceptions need to be raised, for example when using TimeoutSampler,
    and additional information should be added (so it is viewable in junit report).
    Example:
        except TimeoutExpiredError as exp:
            raise_multiple_exceptions(
                exceptions=[
                    ValueError(f"Error message: {output}"),
                    exp,
                ]
            )

    Args:
        exceptions (list): List of exceptions to be raised. The 1st exception will appear in pytest error message;
                           all exceptions will appear in the stacktrace.

    """
    # After all exceptions were raised
    if not exceptions:
        return
    try:
        raise exceptions.pop()
    finally:
        raise_multiple_exceptions(exceptions=exceptions)
