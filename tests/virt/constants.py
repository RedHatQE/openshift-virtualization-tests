from copy import deepcopy

import bitmath

from tests.os_params import WINDOWS_10, WINDOWS_11
from utilities.constants import Images

VIRT_PROCESS_MEMORY_LIMITS = {
    "virt-launcher-monitor": bitmath.MiB(25),
    "virt-launcher": bitmath.MiB(100),
    "virtqemud": bitmath.MiB(40),
    "virtlogd": bitmath.MiB(25),
}


STRESS_CPU_MEM_IO_COMMAND = (
    "nohup stress-ng --vm {workers} --vm-bytes {memory} --vm-method all "
    "--verify -t {timeout} -v --hdd 1 --io 1 --vm-keep &> /dev/null &"
)

CIRROS_OS = {
    "data_source": "cirros-dv",
    "image_path": f"{Images.Cirros.DIR}/{Images.Cirros.QCOW2_IMG}",
    "dv_size": Images.Cirros.DEFAULT_DV_SIZE,
}


# AAQ
AAQ_NAMESPACE_LABEL = {"application-aware-quota/enable-gating": ""}

WINDOWS_10_WSL = deepcopy(WINDOWS_10)
WINDOWS_11_WSL = deepcopy(WINDOWS_11)
WINDOWS_10_WSL["image_path"] = f"{Images.Windows.UEFI_WIN_DIR}/{Images.Windows.WIN10_WSL2_IMG}"
WINDOWS_11_WSL["image_path"] = f"{Images.Windows.DIR}/{Images.Windows.WIN11_WSL2_IMG}"


# ACRQ
ACRQ_TEST = "acrq-test"
ACRQ_NAMESPACE_LABEL = {ACRQ_TEST: ""}


# ARQ Hard fields
PODS_STR = "pods"
LIMITS_CPU_STR = "limits.cpu"
LIMITS_MEMORY_STR = "limits.memory"
REQUESTS_CPU_STR = "requests.cpu"
REQUESTS_MEMORY_STR = "requests.memory"
REQUESTS_INSTANCES_VMI_STR = "requests.instances/vmi"
REQUESTS_CPU_VMI_STR = "requests.cpu/vmi"
REQUESTS_MEMORY_VMI_STR = "requests.memory/vmi"

# MigrationPolicy labels
VM_LABEL = {"post-copy-vm": "true"}


# BASH
REMOVE_NEWLINE = 'tr -d "\n"'


class MachineTypesNames:
    pc_q35 = "pc-q35"
    pc_q35_rhel7_6 = f"{pc_q35}-rhel7.6.0"
    pc_q35_rhel8_1 = f"{pc_q35}-rhel8.1.0"
    pc_q35_rhel9_4 = f"{pc_q35}-rhel9.4.0"
    pc_q35_rhel9_6 = f"{pc_q35}-rhel9.6.0"
    pc_q35_rhel7_4 = f"{pc_q35}-rhel7.4.0"
    pc_i440fx = "pc-i440fx"
    pc_i440fx_rhel7_6 = f"{pc_i440fx}-rhel7.6.0"
