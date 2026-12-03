import logging

import pytest
from kubernetes.dynamic.exceptions import BadRequestError
from ocp_resources.config_map import ConfigMap
from ocp_resources.hyperconverged import HyperConverged
from ocp_resources.resource import Resource
from ocp_resources.secret import Secret
from ocp_resources.virtual_machine import VirtualMachine
from pytest_testconfig import config as py_config

from tests.install_upgrade_operators.product_uninstall.constants import BLOCK_REMOVAL_TEST_NODE_ID
from utilities.constants.storage import CDI_SECRETS
from utilities.constants.timeouts import TIMEOUT_10MIN
from utilities.hco import (
    ResourceEditorValidateHCOReconcile,
    get_hco_expected_conditions,
    get_hco_version,
    wait_for_hco_conditions,
)
from utilities.virt import VirtualMachineForTests, fedora_vm_body, running_vm

BLOCK_STRATEGY = "BlockUninstallIfWorkloadsExist"
REMOVE_STRATEGY = "RemoveWorkloads"
LOGGER = logging.getLogger(__name__)
DV_PARAMS = {
    "source": "blank",
    "dv_name": "test-hco-dv",
    "image": "",
    "dv_size": "64Mi",
    "storage_class": py_config["default_storage_class"],
}


def get_uninstall_strategy(resource_obj: Resource) -> str:
    if resource_obj.kind == HyperConverged.kind:
        return resource_obj.instance.spec.deployment.uninstallStrategy
    return resource_obj.instance.spec.uninstallStrategy


def assert_expected_strategy(resource_objects: dict[str, Resource], expected_strategy: str) -> None:
    incorrect_components = {
        component: strategy
        for component, resource_obj in resource_objects.items()
        if (strategy := get_uninstall_strategy(resource_obj=resource_obj)) != expected_strategy
    }
    assert not incorrect_components, (
        f"Incorrect uninstallStrategy found for following components: {incorrect_components}"
    )


def delete_cdi_configmap_and_secret(hco_namespace_name, admin_client):
    cdi_configmaps = [
        "cdi-apiserver-signer-bundle",
        "cdi-uploadproxy-signer-bundle",
        "cdi-uploadserver-client-signer-bundle",
        "cdi-uploadserver-signer-bundle",
    ]
    secret_objects = [
        Secret(name=_secret, namespace=hco_namespace_name, client=admin_client)
        for _secret in CDI_SECRETS
        if Secret(name=_secret, namespace=hco_namespace_name, client=admin_client).exists
    ]
    configmap_objects = [
        ConfigMap(name=_cm, namespace=hco_namespace_name, client=admin_client)
        for _cm in cdi_configmaps
        if ConfigMap(name=_cm, namespace=hco_namespace_name, client=admin_client).exists
    ]

    for resource in secret_objects + configmap_objects:
        resource.clean_up()


def assert_mismatch_related_objects(actual: list[dict[str, str]], expected: list[dict[str, str]]) -> None:
    """Asserts that actual and expected HCO related objects match by name, kind, and namespace."""

    def _obj_key(obj: dict[str, str]) -> tuple[str, str, str]:
        return (obj["name"], obj["kind"], obj.get("namespace", ""))

    actual_keys = {_obj_key(obj) for obj in actual}
    expected_keys = {_obj_key(obj) for obj in expected}

    missing_from_actual = expected_keys - actual_keys
    extra_in_actual = actual_keys - expected_keys

    assert not missing_from_actual and not extra_in_actual, (
        f"Related Objects mismatch after hco recreation. Missing: {missing_from_actual}, Extra: {extra_in_actual}"
    )


def recreate_hco(client, namespace, hco_resource):
    with HyperConverged(
        name=py_config["hco_cr_name"],
        namespace=namespace.name,
        client=client,
        teardown=False,
    ):
        wait_for_hco_conditions(
            admin_client=client,
            hco_namespace=namespace,
            consecutive_checks_count=10,
        )


def assert_missing_resources(resource_objects):
    missing_resources = {
        resource_object.kind: resource_object.name for resource_object in resource_objects if not resource_object.exists
    }

    assert not missing_resources, (
        f"Resource objects are expected to exist but missing.Missing objects are: {missing_resources}"
    )


def assert_hco_exists_after_delete(
    hco_resource,
    dv_resource,
):
    with pytest.raises(BadRequestError):
        hco_resource.delete(wait=True)

    hco_instance = hco_resource.instance
    expected_conditions = get_hco_expected_conditions(hco_instance=hco_instance)
    actual_hco_status = {condition["type"]: condition["status"] for condition in hco_instance.status.conditions}
    assert actual_hco_status == expected_conditions, (
        f"HCO condition is not stable. Actual HCO condition :{actual_hco_status} "
        f"expected condition is {expected_conditions}"
    )
    assert_missing_resources(
        resource_objects=[
            hco_resource,
            dv_resource,
        ],
    )


@pytest.fixture()
def hco_uninstall_strategy_remove_workloads(
    admin_client,
    hco_namespace,
    hyperconverged_resource_scope_function,
):
    with ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        patches={
            hyperconverged_resource_scope_function: {"spec": {"deployment": {"uninstallStrategy": REMOVE_STRATEGY}}}
        },
    ):
        wait_for_hco_conditions(
            admin_client=admin_client,
            hco_namespace=hco_namespace,
            consecutive_checks_count=10,
        )
        yield


@pytest.fixture(scope="class")
def hco_fedora_vm(unprivileged_client, namespace):
    name = "cascade-delete-fedora-vm"
    with VirtualMachineForTests(
        name=name,
        namespace=namespace.name,
        body=fedora_vm_body(name=name),
        client=unprivileged_client,
        run_strategy=VirtualMachine.RunStrategy.ALWAYS,
    ) as vm:
        running_vm(vm=vm, check_ssh_connectivity=False)
        yield vm


@pytest.fixture(scope="class")
def stopped_fedora_vm(hco_fedora_vm):
    hco_fedora_vm.stop(wait=True)
    yield hco_fedora_vm
    hco_fedora_vm.start


@pytest.fixture(scope="function")
def removed_hco(admin_client, hco_namespace, hyperconverged_resource_scope_function):
    hyperconverged_resource_scope_function.delete(wait=True, timeout=TIMEOUT_10MIN)
    delete_cdi_configmap_and_secret(hco_namespace_name=hco_namespace.name, admin_client=admin_client)
    yield

    # Recreate HCO, if it doesn't exist
    if not hyperconverged_resource_scope_function.exists:
        recreate_hco(
            client=admin_client,
            namespace=hco_namespace,
            hco_resource=hyperconverged_resource_scope_function,
        )


@pytest.fixture(scope="function")
def recreated_hco(
    admin_client,
    hco_namespace,
    hyperconverged_resource_scope_function,
    removed_hco,
):
    # Recreate HCO
    recreate_hco(
        client=admin_client,
        namespace=hco_namespace,
        hco_resource=hyperconverged_resource_scope_function,
    )


@pytest.mark.destructive
@pytest.mark.parametrize("data_volume_scope_class", [pytest.param(DV_PARAMS)], indirect=True)
class TestAttemptRemoveHCO:
    def test_remove_hco_with_dv_no_vms(
        self,
        hyperconverged_resource_scope_function,
        data_volume_scope_class,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8615

        This test validates the failure to remove HCO,
        when there is only DV exists with no VM
        """
        assert_hco_exists_after_delete(
            hco_resource=hyperconverged_resource_scope_function,
            dv_resource=data_volume_scope_class,
        )

    @pytest.mark.usefixtures("hco_fedora_vm")
    def test_default_uninstall_strategy(
        self,
        hyperconverged_resource_scope_function,
        data_volume_scope_class,
        cdi_resource_scope_function,
        kubevirt_resource,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8613

        This test validates the default uninstallStrategy 'BlockUninstallIfWorkloadsExist'
        of HCO, KubeVirt, CDI CR
        """
        resource_objects = {
            "hco": hyperconverged_resource_scope_function,
            "cdi": cdi_resource_scope_function,
            "kubevirt": kubevirt_resource,
        }
        assert_expected_strategy(
            resource_objects=resource_objects,
            expected_strategy=BLOCK_STRATEGY,
        )

    @pytest.mark.usefixtures("hco_fedora_vm")
    def test_hco_removal_with_block_strategy_with_vm_and_dv(
        self,
        data_volume_scope_class,
        hyperconverged_resource_scope_function,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8614

        This test validates failure of HCO removal when both VM and DV exists
        """
        assert_hco_exists_after_delete(
            hco_resource=hyperconverged_resource_scope_function,
            dv_resource=data_volume_scope_class,
        )

    @pytest.mark.usefixtures("stopped_fedora_vm")
    def test_hco_removal_with_block_strategy_with_stopped_vm(
        self,
        hyperconverged_resource_scope_function,
        data_volume_scope_class,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8725

        This test validates that the removal of HCO fails when VM
        exists in stopped state
        """
        assert_hco_exists_after_delete(
            hco_resource=hyperconverged_resource_scope_function,
            dv_resource=data_volume_scope_class,
        )


@pytest.mark.destructive
class TestRemoveHCO:
    @pytest.mark.dependency(name=BLOCK_REMOVAL_TEST_NODE_ID)
    @pytest.mark.usefixtures("removed_hco")
    def test_block_strategy_no_dv_and_no_vm(
        self,
        hyperconverged_resource_scope_function,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8726

        Remove HCO CR with default uninstallStrategy
        BlockUninstallIfWorkloadsExist
        """
        assert not hyperconverged_resource_scope_function.exists, "hco still exists after test removed it"

    @pytest.mark.parametrize("data_volume_scope_function", [pytest.param(DV_PARAMS)], indirect=True)
    def test_remove_strategy_with_dv_no_vm(
        self,
        hco_uninstall_strategy_remove_workloads,
        data_volume_scope_function,
        hyperconverged_resource_scope_function,
        removed_hco,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8618

        Remove HCO when DV exists with no VMs
        """
        assert not hyperconverged_resource_scope_function.exists, "hco still exists after test removed it"
        LOGGER.info(f"Successfully removed HCO  with {REMOVE_STRATEGY} uninstallStrategy, with DV and no VM in cluster")

    @pytest.mark.parametrize("data_volume_scope_function", [pytest.param(DV_PARAMS)], indirect=True)
    @pytest.mark.usefixtures("hco_fedora_vm")
    def test_remove_strategy_with_vm_and_dv(
        self,
        hco_uninstall_strategy_remove_workloads,
        data_volume_scope_function,
        hyperconverged_resource_scope_function,
        removed_hco,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8617

        Test HCO removal after setting uninstallStrategy to
        RemoveWorkloads, with VMs and DVs
        """
        assert not hyperconverged_resource_scope_function.exists, "hco still exists after test removed it"
        LOGGER.info(f"Successfully removed HCO with f{REMOVE_STRATEGY} uninstallStrategywith VM and DV in the cluster")

    @pytest.mark.usefixtures("recreated_hco")
    def test_recreate_hco(
        self,
        admin_client,
        hco_namespace,
        hco_version_scope_class,
        hco_status_related_objects,
        hyperconverged_resource_scope_function,
        cdi_resource_scope_function,
        kubevirt_resource,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1218 # <skip-jira-utils-check>
        Polarion: CNV-8751

        Validate the uninstallStrategy remains at BlockUninstallIfWorkloadsExists
        after removing and creating HCO again. Also make sure that related objects
        too remain the same
        """
        # Validate 'uninstallStrategy' is "BlockUninstallIfWorkloadsExists
        resource_objects = {
            "hco": hyperconverged_resource_scope_function,
            "cdi": cdi_resource_scope_function,
            "kubevirt": kubevirt_resource,
        }

        assert_expected_strategy(
            resource_objects=resource_objects,
            expected_strategy=BLOCK_STRATEGY,
        )

        # Validate related objects before HCO removal and after recreating HCO
        related_objects_after_hco_created = hyperconverged_resource_scope_function.instance.status.relatedObjects
        assert_mismatch_related_objects(
            actual=related_objects_after_hco_created,
            expected=hco_status_related_objects,
        )

        # validate hco version after HCO creation
        hco_version_updated = get_hco_version(
            client=admin_client,
            hco_ns_name=hco_namespace.name,
        )
        assert hco_version_scope_class == hco_version_updated, (
            f"HCO version mismatch, expected {hco_version_scope_class}, but found {hco_version_updated}"
        )
