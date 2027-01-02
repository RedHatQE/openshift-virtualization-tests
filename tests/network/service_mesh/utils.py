import logging
import re

import pexpect

from utilities import console
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_3MIN
from utilities.virt import VirtualMachineForTests

LOGGER = logging.getLogger(__name__)

# Output markers that appear only after curl completed: the echoed command text keeps the
# split quotes (e.g. CURL_EX''IT=$?), so partial console output can never match them.
CURL_EXIT_MARKER = "CURL_EXIT="
HTTP_CODE_MARKER = "HTTP_CODE="


def curl_results_from_console_output(console_output: str) -> tuple[str, str] | None:
    """
    Extract curl's exit code and HTTP status code from VM console output.

    The console wraps command output in terminal escape sequences (e.g. OSC 8003 shell
    integration sequences are appended directly to the last output byte), so the values
    cannot be read via split/endswith; they are parsed with a regex that stops at the
    first non-digit.

    Args:
        console_output (str): Output returned by run_console_command.

    Returns:
        tuple[str, str] | None: (curl exit code, HTTP status code), or None when the
        completed markers are absent (e.g. partial output from a console timeout).
    """
    exit_code_match = re.search(pattern=rf"{CURL_EXIT_MARKER}(\d+)", string=console_output)
    http_code_match = re.search(pattern=rf"{HTTP_CODE_MARKER}(\d+)", string=console_output)
    if not (exit_code_match and http_code_match):
        return None
    return exit_code_match.group(1), http_code_match.group(1)


def traffic_management_request(vm, **kwargs):
    """
    Return server response to a request sent from VM console. This request allows testing traffic manipulation.

    Args:
        vm (VirtualMachine): VM that will be used for console connection

    Kwargs: (Used to allow passing args from wait_service_mesh_components_convergence in service_mesh/conftest)
        server (ServiceMeshDeployments): request destination server
        destination (str): Istio Ingress svc addr

    Returns:
        str: Server response
    """
    return run_console_command(
        vm=vm,
        command=f"curl -H host:{kwargs['server'].host} http://{kwargs['destination']}/version",
    )


def assert_traffic_management_request(vm, server, destination):
    expected_output = server.version
    request_response = traffic_management_request(vm=vm, server=server, destination=destination)
    assert_service_mesh_request(expected_output=expected_output, request_response=request_response)


def inbound_request(vm, destination_address, destination_port):
    """
    Assert that an inbound HTTP request from the VM is blocked.

    The command reports curl's HTTP status code and exit code with markers that cannot appear
    in the console echo of the command itself (the echoed text keeps the split quotes), so a
    response is accepted only when curl actually completed. A curl network timeout still
    counts as blocked traffic; a successful (200) response fails the assertion.

    Args:
        vm (VirtualMachineForTests): VM that will be used for console connection.
        destination_address (str): Destination address for the request.
        destination_port (int): Destination port for the request.

    Raises:
        AssertionError: When the request did not complete or received a successful response.
    """
    request_response = run_console_command(
        timeout=TIMEOUT_3MIN,
        vm=vm,
        command=(
            f"curl -s -o /dev/null -w 'HTTP''_CODE=%{{http_code}}' "
            f"http://{destination_address}:{destination_port}; echo CURL_EX''IT=$?"
        ),
    )
    curl_results = curl_results_from_console_output(console_output=request_response)
    assert curl_results, f"Inbound request did not complete on the VM console, output: {request_response}"
    curl_exit_code, http_code = curl_results
    assert curl_exit_code != "0" or http_code != "200", (
        f"Expected the inbound request to be blocked, but it succeeded "
        f"(curl exit code: {curl_exit_code}, HTTP status: {http_code}), output: {request_response}"
    )


def assert_service_mesh_request(expected_output, request_response):
    assert expected_output in request_response, (
        f"Server response error.Expected output - {expected_output}received - {request_response}"
    )


def run_console_command(vm: VirtualMachineForTests, command: str, timeout: int = TIMEOUT_1MIN) -> str:
    """
    Execute a command in VM console and return the output.

    Args:
        vm (VirtualMachineForTests): VM to be used for console connection.
        command (str): Command to execute.
        timeout (int, default=TIMEOUT_1MIN): Timeout for the command execution.

    Returns:
        str: Command output.
    """
    prompt = r"\$ "
    with console.Console(vm=vm, prompt=prompt) as vmc:
        LOGGER.info(f"Execute {command} on {vm.name}")
        try:
            vmc.sendline(command)
            vmc.expect(prompt, timeout=timeout)
            return vmc.before
        except pexpect.exceptions.TIMEOUT:
            LOGGER.info(f"Timeout: {vmc.before}")
            return vmc.before
        except pexpect.exceptions.EOF:
            LOGGER.info(f"EOF: {vmc.before}")
            return vmc.before
