import logging
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from kubernetes.dynamic import DynamicClient
from ocp_resources.template import Template
from ocp_resources.virtual_machine import VirtualMachine

if TYPE_CHECKING:
    from ocp_resources.cluster_service_version import ClusterServiceVersion

from ocp_resources.virtual_machine_instance_migration import (
    VirtualMachineInstanceMigration,
)
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from utilities.constants.components import VIRT_LAUNCHER
from utilities.constants.hco import DATA_SOURCE_NAME
from utilities.constants.timeouts import (
    TIMEOUT_3MIN,
    TIMEOUT_10SEC,
    TIMEOUT_180MIN,
)
from utilities.exceptions import ResourceMissingFieldError
from utilities.virt import (
    VirtualMachineForTestsFromTemplate,
    wait_for_ssh_connectivity,
)

LOGGER = logging.getLogger(__name__)

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def get_virt_launcher_images_from_csv(csv: ClusterServiceVersion) -> set[str]:
    if images := {item["image"] for item in csv.instance.spec.relatedImages if VIRT_LAUNCHER in item["name"]}:
        return images
    raise ValueError(f"Image digests for {VIRT_LAUNCHER} not found")


def verify_vms_ssh_connectivity(vms_list):
    ssh_timeout = TIMEOUT_3MIN
    ssh_failed = {}

    for vm in vms_list:
        try:
            # Only the polling budget is set; the default per-attempt TCP timeout keeps the
            # attempt deadline (tcp + io + grace) small enough for a retry within the budget.
            wait_for_ssh_connectivity(vm=vm, timeout=ssh_timeout)
        except TimeoutExpiredError as exp:
            ssh_failed[vm.name] = exp

    assert not ssh_failed, f"No ssh connectivity for VMs:\n {ssh_failed}"


def mismatching_src_pvc_names(pre_upgrade_templates, post_upgrade_templates):
    mismatched_templates = {}
    for template in post_upgrade_templates:
        matching_template = [temp for temp in pre_upgrade_templates if temp.name == template.name]

        if matching_template:
            expected = get_src_pvc_default_name(template=matching_template[0])
            found = get_src_pvc_default_name(template=template)

            if found != expected:
                mismatched_templates[template.name] = {
                    "expected": expected,
                    "found": found,
                }

    return mismatched_templates


def get_src_pvc_default_name(template):
    param_value_list = [param["value"] for param in template.instance.parameters if param["name"] == DATA_SOURCE_NAME]

    if param_value_list:
        return param_value_list[0]

    raise ResourceMissingFieldError(f"Template {template.name} does not have a parameter {DATA_SOURCE_NAME}")


def get_workload_update_migrations_list(
    namespaces: list[str], admin_client: DynamicClient
) -> list[VirtualMachineInstanceMigration]:
    workload_migrations: dict[str, VirtualMachineInstanceMigration] = {}
    for namespace in namespaces:
        for migration_job in list(VirtualMachineInstanceMigration.get(client=admin_client, namespace=namespace)):
            if migration_job.name.startswith("kubevirt-workload-update"):
                job_instance = migration_job.instance
                vmi_name = job_instance.spec.vmiName
                if vmi_name not in workload_migrations.keys() or datetime.strptime(
                    job_instance.metadata.creationTimestamp, TIMESTAMP_FORMAT
                ) > datetime.strptime(
                    workload_migrations[vmi_name].metadata.creationTimestamp,
                    TIMESTAMP_FORMAT,
                ):
                    workload_migrations[vmi_name] = job_instance

    jobs = {
        migration_job.spec.vmiName: f"{migration_job.metadata.name}-{migration_job.status.phase}"
        for migration_job in workload_migrations.values()
    }
    LOGGER.info(f"Workload migration jobs: {jobs}")

    return list(workload_migrations.values())


def vms_auto_migration_with_status_success(namespaces: list[str], admin_client: DynamicClient) -> list[str]:
    workload_migrations = get_workload_update_migrations_list(namespaces=namespaces, admin_client=admin_client)
    return [
        migration_job.spec.vmiName
        for migration_job in workload_migrations
        if migration_job.status.phase == VirtualMachineInstanceMigration.Status.SUCCEEDED
    ]


def wait_for_automatic_vm_migrations(vm_list: list[VirtualMachine], admin_client: DynamicClient) -> bool:
    vm_names = [vm.name for vm in vm_list]
    vm_namespaces = list({vm.namespace for vm in vm_list})
    LOGGER.info(f"Checking VMIMs for vms: {vm_names}")

    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_180MIN,
        sleep=TIMEOUT_10SEC,
        func=vms_auto_migration_with_status_success,
        namespaces=vm_namespaces,
        admin_client=admin_client,
    )

    sample = None
    try:
        for sample in samples:
            LOGGER.info(f"Current migration state for vms:{vm_names}: {sample}")
            if all(vm in sample for vm in vm_names):
                return True
    except TimeoutExpiredError:
        vms_with_failed_vmim = list(set(vm_names) - set(sample or []))
        LOGGER.error(
            f"Migratable vms: {vm_names}, vms with completed automatic workload update: "
            f"{sample}, and vms with failed automatic workload update: {vms_with_failed_vmim}"
        )
        raise
    return False


def validate_vms_pod_updated(
    expected_virt_launcher_images: set[str], vm_list: list[VirtualMachine]
) -> list[dict[str, str]]:
    return [
        {pod.name: pod.instance.spec.containers[0].image}
        for pod in [vm.vmi.virt_launcher_pod for vm in vm_list]
        if pod.instance.spec.containers[0].image not in expected_virt_launcher_images
    ]


def verify_run_strategy_vmi_status(run_strategy_vmi_list):
    vmi_failed = {}
    for vm in run_strategy_vmi_list[:]:
        vm_instance = vm.instance
        # Non-migratable VM with Manual runStrategy will be stopped during the upgrade
        if vm_instance.spec.runStrategy == "Manual" and "cannot migrate VMI" in str(vm_instance.status.conditions):
            LOGGER.warning("VM with runStrategy=Manual is non-migratable, skipping from check")
            run_strategy_vmi_list.remove(vm)
        else:
            vm_status = vm.printable_status
            if vm_status != VirtualMachine.Status.RUNNING:
                vmi_failed[vm.name] = vm_status

    if vmi_failed:
        pytest.fail(f"VMI in wrong state:\n {vmi_failed}")
    return run_strategy_vmi_list


@contextmanager
def vm_from_template(
    client,
    namespace,
    vm_name,
    data_source,
    template_labels,
    cpu_model=None,
    networks=None,
    run_strategy=VirtualMachine.RunStrategy.HALTED,
    eviction_strategy=None,
    node_selector=None,
    vm_affinity=None,
    gpu_name=None,
):
    with VirtualMachineForTestsFromTemplate(
        name=vm_name,
        namespace=namespace,
        client=client,
        labels=Template.generate_template_labels(**template_labels),
        data_source=data_source,
        cpu_model=cpu_model,
        run_strategy=run_strategy,
        networks=networks,
        interfaces=sorted(networks.keys()) if networks else None,
        eviction_strategy=eviction_strategy,
        node_selector=node_selector,
        vm_affinity=vm_affinity,
        gpu_name=gpu_name,
    ) as vm:
        yield vm
