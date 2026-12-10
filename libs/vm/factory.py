from __future__ import annotations

from kubernetes.dynamic import DynamicClient

from libs.vm.spec import CPU, Devices, Domain, Memory, Metadata, Template, VMISpec, VMSpec
from libs.vm.vm import BaseVirtualMachine, container_image, containerdisk_storage
from utilities import constants as constants_module
from utilities.architecture import get_multiarch_cpu_arch
from utilities.constants.images import OS_FLAVOR_FEDORA, ArchImages


def fedora_vm(
    namespace: str,
    name: str,
    client: DynamicClient,
    spec: VMSpec | None = None,
    vm_labels: dict[str, str] | None = None,
    vm_annotations: dict[str, str] | None = None,
    cpu_model: str | None = None,
) -> BaseVirtualMachine:
    """Create a Fedora-based BaseVirtualMachine.

    Args:
        namespace: Namespace where the VM should be created.
        name: Name of the VM.
        client: The Kubernetes dynamic client for resource creation.
        spec: Optional pre-composed VM spec. Defaults are filled in for unset fields.
        vm_labels: Optional labels to apply to the VM resource metadata.
        vm_annotations: Optional annotations to apply to the VM resource metadata.
        cpu_model: CPU model for spec.template.spec.domain.cpu.model. Applied also when
            `spec` already sets `domain.cpu` (an existing model is overridden).
            None leaves the CPU model unset (KubeVirt default).

    Returns:
        BaseVirtualMachine: The configured VM object ready for creation.
    """
    spec = _fill_vm_spec_defaults(spec=spec, cpu_model=cpu_model)

    return BaseVirtualMachine(
        namespace=namespace,
        name=name,
        spec=spec,
        vm_labels=vm_labels,
        vm_annotations=vm_annotations,
        os_distribution=OS_FLAVOR_FEDORA,
        client=client,
    )


def fedora_image(arch: str | None = None) -> str:
    images = getattr(ArchImages, arch.upper()) if arch else constants_module.Images

    return container_image(base_image=images.Fedora.FEDORA_CONTAINER_IMAGE, arch=arch)


def _fill_vm_spec_defaults(spec: VMSpec | None, cpu_model: str | None = None) -> VMSpec:
    spec = spec or base_vmspec()

    vmi_spec = spec.template.spec

    if not vmi_spec.architecture and (cpu_arch := get_multiarch_cpu_arch()):
        vmi_spec.architecture = cpu_arch
    vmi_spec.domain.devices = vmi_spec.domain.devices or Devices(rng={})
    vmi_spec.domain.devices.disks = vmi_spec.domain.devices.disks or []
    vmi_spec.volumes = vmi_spec.volumes or []

    disk, volume = containerdisk_storage(image=fedora_image(arch=vmi_spec.architecture))
    vmi_spec.domain.devices.disks.insert(0, disk)
    vmi_spec.volumes.insert(0, volume)

    vmi_spec.domain.cpu = vmi_spec.domain.cpu or CPU(cores=1)
    if cpu_model is not None:
        vmi_spec.domain.cpu.model = cpu_model
    vmi_spec.domain.memory = vmi_spec.domain.memory or Memory(guest="1Gi")

    return spec


def base_vmspec() -> VMSpec:
    return VMSpec(template=Template(metadata=Metadata(), spec=VMISpec(domain=Domain(devices=Devices()))))
