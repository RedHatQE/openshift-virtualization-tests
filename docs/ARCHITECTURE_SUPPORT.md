# Test Images Architecture Support

The tests can dynamically select test images based on the system's architecture.
By default, the architecture is extracted from the cluster nodes' `arch` label.
For CI, or to run `--collect-only` without cluster access, this is controlled by the environment variable `OPENSHIFT_VIRTUALIZATION_TEST_IMAGES_ARCH`.
Note: to run on the default architecture `amd64`, there's no need to set the environment variable.

Supported architectures include (names aligned with Kubernetes/KubeVirt):

- `amd64` (default, also refered to as x86_64)
- `arm64`
- `s390x` (currently work in progress)

## Heterogeneous (multi-arch) clusters

See [Multi-Architecture Clusters](MULTIARCH.md).

## Test markers
To run tests on a specific architecture, add `-m <architecture>` to the pytest command.

For example:

```bash
uv run pytest -m arm64 ...
uv run pytest -m s390x ...
```

Note: to run on the default architecture `amd64`, there's no need to set any architecture-specific markers.

## Adding new images or new architecture support

See [Code Organization — Constants](CODE_ORGANIZATION.md#constants-utilitiesconstants) for import rules and the constants module map.

Images for different architectures are managed under [images.py](../utilities/constants/images.py) — `ArchImages`.
The data structures are defined under [images.py](../libs/infra/images.py).

### Adding new images
To add a new image:
- Add the image name under the relevant dataclass under [images.py](../libs/infra/images.py)
- Add the image name to the `ArchImages` under the relevant architecture and OS under [images.py](../utilities/constants/images.py)
- Add the image to the image mapping under [os_utils.py](../utilities/os_utils.py); refer to existing images for the format

#### Internal registry resolution
`resolve_container_image()` (see [registry.py](../utilities/registry.py)) first looks for a mirrored `ImageStreamTag` in the `validation-os-images` namespace using the caller-provided client. When the `ImageStreamTag` or the `ImageRegistry` capability is unavailable — or RBAC forbids the read, or the mirror's manifest/metadata architectures do not include the requested architecture — it logs a warning and falls back to a digest-pinned external Quay image resolved via `oc image info`. The mirror is not guaranteed to exist on every cluster: on disconnected clusters, populate/mirror `validation-os-images` to avoid the external-registry dependency. New images intended for internal resolution must be mirrored to `validation-os-images`.

- **Mirror naming & multi-arch contract:** Mirrored `ImageStreamTag`s in `validation-os-images` must be named `<image-name>:<tag>` matching the last path segment of the external image (e.g., `qe-cnv-tests-fedora:43` for `quay.io/openshift-cnv/qe-cnv-tests-fedora:43`). On connected clusters, `oc import-image --reference-policy=local --import-mode=PreserveOriginal` sets `image.dockerImageReference` to the internal registry pull-through reference while preserving multi-arch `dockerImageManifests` (it does not copy blobs locally). On disconnected clusters, push/mirror image content directly into the internal registry with manifest lists preserved (e.g., `oc image mirror --keep-manifest-list=true` or `skopeo copy --all`) so layers are stored locally and `dockerImageManifests` retains all supported architectures.
- **Deployment-job RBAC in `validation-os-images`:**
  1. Bind `ClusterRole/system:image-puller` to `system:authenticated` (or `system:serviceaccounts`) so VM `virt-launcher` pods in per-test namespaces can pull internal-registry image layers (without it, VM pods fail with `ImagePullBackOff` / `authentication required`).
  2. Grant `get` on `image.openshift.io` `imagestreamtags` to `system:authenticated` (e.g., via a `Role`/`RoleBinding`) so `unprivileged_client` callers such as `libs/vm/factory.py:fedora_vm()` resolve the internal mirror instead of hitting `403 ForbiddenError` and falling back to external Quay.

Note: [validation_os_images.py](../tests/fixtures/images/validation_os_images.py) only provisions `cdi.kubevirt.io:clone-sourcer` for CDI cloning and does not create these image-registry `RoleBinding`s.

### Adding new architecture support
To add a new architecture:
- Add the architecture name to the `ARCHITECTURE_SUPPORT` list under [ARCHITECTURE_SUPPORT.md](ARCHITECTURE_SUPPORT.md)
- Add a new pytest marker for the architecture
- Add a new pytest global config file for the architecture under [tests/global_config_<architecture>.py](../tests/global_config_<architecture>.py)
  - The file should contain the relevant OS matrix(es); see [global_config_amd64.py](../tests/global_config_amd64.py) for an example
- Add the architecture name as a constant under [architecture.py](../utilities/constants/architecture.py)
- Add the architecture name to `SUPPORTED_CPU_ARCHITECTURES` under [architecture.py](../utilities/constants/architecture.py)
- Add the architecture name to the `ArchImages` under the relevant architecture and OS under [images.py](../utilities/constants/images.py)
