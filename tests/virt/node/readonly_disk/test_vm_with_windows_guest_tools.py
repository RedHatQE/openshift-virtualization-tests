from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from ocp_resources.config_map import ConfigMap
from ocp_resources.virtual_machine_cluster_instancetype import (
    VirtualMachineClusterInstancetype,
)
from ocp_resources.virtual_machine_cluster_preference import (
    VirtualMachineClusterPreference,
)

from tests.os_params import WINDOWS_11
from utilities.constants.components import VIRTIO_WIN
from utilities.constants.images import OS_FLAVOR_WINDOWS
from utilities.constants.timeouts import TIMEOUT_3MIN
from utilities.virt import VirtualMachineForTests, migrate_vm_and_verify, running_vm

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

pytestmark = [pytest.mark.special_infra, pytest.mark.high_resource_vm]


LOGGER = logging.getLogger(__name__)
TESTS_CLASS_NAME = "TestWindowsGuestTools"


class MissingCDRomDeviceError(Exception):
    pass


class WindowsVMWithGuestTools(VirtualMachineForTests):
    def __init__(self, name, namespace, client, virtio_image, **kwargs):
        super().__init__(
            name=name,
            namespace=namespace,
            client=client,
            **kwargs,
        )
        self.virtio_image = virtio_image

    def to_dict(self):
        super().to_dict()
        spec = self.res["spec"]["template"]["spec"]
        spec["volumes"].append({
            "containerDisk": {
                "image": self.virtio_image,
                "imagePullPolicy": "IfNotPresent",
            },
            "name": "windows-guest-tools",
        })
        spec["domain"]["devices"]["disks"].append({
            "cdrom": {"bus": "sata", "readonly": True, "tray": "closed"},
            "name": "windows-guest-tools",
        })


def verify_cdrom_in_xml(vm, admin_client):
    vmi_devices = vm.vmi.get_xml_dict(privileged_client=admin_client)["domain"]["devices"]
    for device_dict in vmi_devices["disk"]:
        for entry in device_dict.items():
            if entry == ("@device", "cdrom"):
                assert not device_dict.get("readonly"), f"readonly is not set {device_dict}"
                return
    raise MissingCDRomDeviceError(f"cdrom device is missing; VMI devices: {vmi_devices}")


@pytest.fixture(scope="session")
def virtio_win_image(hco_namespace):
    virtio_win_cm = ConfigMap(client=hco_namespace.client, name=VIRTIO_WIN, namespace=hco_namespace.name)
    return virtio_win_cm.instance.data["virtio-win-image"]


@pytest.fixture(scope="session")
def hco_bundle_win_virtio_image(cnv_related_images_scope_session):
    for image_dict in cnv_related_images_scope_session:
        if "virtio" in image_dict["name"]:
            return image_dict["image"]


@pytest.fixture(scope="class")
def vm_with_guest_tools(
    modern_cpu_for_migration,
    namespace,
    unprivileged_client,
    golden_image_data_volume_template_for_test_scope_class,
    virtio_win_image,
):
    """Create Windows with guest-tools cd-rom"""
    with WindowsVMWithGuestTools(
        name="windows-vm-wth-guest-tools",
        namespace=namespace.name,
        client=unprivileged_client,
        vm_instance_type=VirtualMachineClusterInstancetype(client=unprivileged_client, name="u1.large"),
        vm_preference=VirtualMachineClusterPreference(client=unprivileged_client, name="windows.11"),
        data_volume_template=golden_image_data_volume_template_for_test_scope_class,
        termination_grace_period=TIMEOUT_3MIN,
        os_flavor=OS_FLAVOR_WINDOWS,
        disk_type=None,
        virtio_image=virtio_win_image,
        cpu_model=modern_cpu_for_migration,
    ) as vm:
        running_vm(vm=vm)
        yield vm


@pytest.fixture(scope="class")
def migrated_vm_with_guest_tools(
    admin_client: DynamicClient,
    vm_with_guest_tools: VirtualMachineForTests,
) -> VirtualMachineForTests:
    migrate_vm_and_verify(vm=vm_with_guest_tools, client=admin_client)
    return vm_with_guest_tools


def test_win_virtio_image(virtio_win_image, hco_bundle_win_virtio_image):
    """
    Jira: https://redhat.atlassian.net/browse/KNIP-481 # <skip-jira-utils-check>
    Polarion: CNV-9794
    """
    assert virtio_win_image == hco_bundle_win_virtio_image, (
        f"Mismatch between virtio images. CM image: {virtio_win_image}; CNV bundle image: {hco_bundle_win_virtio_image}"
    )


@pytest.mark.parametrize(
    "golden_image_data_source_for_test_scope_class",
    [pytest.param({"os_dict": WINDOWS_11})],
    indirect=True,
)
@pytest.mark.windows
class TestWindowsGuestTools:
    @pytest.mark.dependency(name=f"{TESTS_CLASS_NAME}::vm_with_guest_tools")
    def test_vm_with_windows_guest_tools(self, admin_client, vm_with_guest_tools):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-481 # <skip-jira-utils-check>
        Polarion: CNV-6517
        """
        LOGGER.info("Test VM with Windows guest tools")
        verify_cdrom_in_xml(vm=vm_with_guest_tools, admin_client=admin_client)

    @pytest.mark.rwx_default_storage
    @pytest.mark.dependency(depends=[f"{TESTS_CLASS_NAME}::vm_with_guest_tools"])
    @pytest.mark.usefixtures("migrated_vm_with_guest_tools")
    def test_migrate_vm_with_windows_guest_tools(self, admin_client, vm_with_guest_tools):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-481 # <skip-jira-utils-check>
        Polarion: CNV-6518
        """
        LOGGER.info("Test migration of a VM with Windows guest tools")
        verify_cdrom_in_xml(vm=vm_with_guest_tools, admin_client=admin_client)
