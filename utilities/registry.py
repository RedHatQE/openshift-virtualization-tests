import json
import logging
import shlex
from functools import cache
from json import JSONDecodeError
from typing import TYPE_CHECKING, Any

from kubernetes.dynamic.exceptions import ForbiddenError, NotFoundError, ResourceNotFoundError
from ocp_resources.imagestreamtag import ImageStreamTag
from pyhelper_utils.shell import run_command
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

import utilities.infra
from utilities.constants.architecture import LINUX_AMD_64
from utilities.constants.namespaces import NamespacesNames
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_5SEC

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

LOGGER = logging.getLogger(__name__)

# OCI manifest-list conventions for architecture-agnostic images.
ARCH_AGNOSTIC_ARCHITECTURES = frozenset({"unknown", "multiple", "all"})


@cache
def get_oc_image_info(image: str, pull_secret: str | None = None, architecture: str = LINUX_AMD_64) -> dict[str, Any]:
    """
    Get image information for the given image using `oc image info`.

    Results are cached per argument tuple for the process lifetime.

    Args:
        image: Image reference to inspect (e.g. quay.io/repo/image:tag)
        pull_secret: Path to a registry pull-secret file, if the registry requires authentication
        architecture: OS/architecture filter passed to `oc image info`

    Returns:
        Parsed `oc image info` JSON output for the image.

    Raises:
        TimeoutExpiredError: When image info cannot be retrieved within the timeout.
    """
    last_err: str | None = None

    def _get_image_json(cmd: str) -> dict[str, Any] | None:
        nonlocal last_err
        succeeded, out, err = run_command(command=shlex.split(cmd), check=False, verify_stderr=False)
        if not succeeded:
            last_err = err
            LOGGER.error(f"Failed to get image info for {image}: {err}")
            return None

        try:
            return json.loads(out)
        except JSONDecodeError:
            last_err = f"unparseable output: {out}"
            raise

    base_command = f"oc image -o json info {image} --filter-by-os {architecture}"
    if pull_secret:
        base_command = f"{base_command} --registry-config={pull_secret}"

    # Quay CDN dial timeouts often exceed 10s per oc attempt; allow retries.
    try:
        return next(
            sample
            for sample in TimeoutSampler(
                wait_timeout=TIMEOUT_1MIN,
                sleep=TIMEOUT_5SEC,
                exceptions_dict={JSONDecodeError: []},
                func=_get_image_json,
                cmd=base_command,
            )
            if sample is not None
        )
    except TimeoutExpiredError:
        LOGGER.error(f"Failed to get image info for {base_command}, last error: {last_err}")
        raise


@cache
def get_internal_registry_image(
    image: str,
    client: DynamicClient,
    architecture: str | None = None,
    namespace: str = NamespacesNames.VALIDATION_OS_IMAGES,
) -> str | None:
    """Look up a mirrored ImageStreamTag in the cluster internal registry.

    Results (including ``None``) are cached per argument tuple for the process lifetime.

    Args:
        image: External container image reference (e.g. ``quay.io/repo/image:tag``).
        client: OpenShift/Kubernetes dynamic client.
        architecture: Optional target CPU architecture (e.g. ``amd64`` or ``linux/amd64``).
        namespace: Namespace containing mirrored ImageStreamTags.

    Returns:
        Internal registry ``dockerImageReference`` if found and matching, otherwise ``None``.
    """
    # resolve_container_image already normalizes; keep this strip/digest branch for direct callers.
    image_ref = image.removeprefix("docker://")
    if "@" in image_ref:
        LOGGER.warning(f"Skipping internal registry lookup for digest-pinned image {image}")
        return None

    name_and_tag = image_ref.rsplit(sep="/", maxsplit=1)[-1]
    repo_name, _, tag = name_and_tag.partition(":")
    if not repo_name or not tag or ":" in tag:
        LOGGER.warning(f"Skipping internal registry lookup for untagged or invalid image reference {image}")
        return None

    if architecture:
        arch_parts = architecture.split("/")
        target_arch: str | None = arch_parts[1] if len(arch_parts) >= 2 else arch_parts[0]
    else:
        target_arch = None

    try:
        istag_instance = ImageStreamTag(
            client=client,
            name=name_and_tag,
            namespace=namespace,
            ensure_exists=True,
        ).instance
    # Degrade gracefully when RBAC or ImageRegistry capability prevents reading validation-os-images.
    except (NotFoundError, ResourceNotFoundError, NotImplementedError, ForbiddenError) as err:
        LOGGER.warning(
            f"Internal registry ImageStreamTag {namespace}/{name_and_tag} is unavailable ({err}); "
            f"falling back to external image"
        )
        return None

    image_data = istag_instance.image or {}

    if target_arch:
        if manifest_arches := {
            manifest.get("architecture")
            for manifest in image_data.get("dockerImageManifests") or []
            if manifest.get("architecture")
        }:
            if target_arch not in manifest_arches:
                LOGGER.warning(
                    f"ImageStreamTag {namespace}/{name_and_tag} manifest architectures "
                    f"{sorted(manifest_arches)} do not include requested {target_arch}; "
                    f"falling back to external image"
                )
                return None
        elif (
            (image_arch := (image_data.get("dockerImageMetadata") or {}).get("Architecture"))
            and image_arch not in ARCH_AGNOSTIC_ARCHITECTURES
            and image_arch != target_arch
        ):
            LOGGER.warning(
                f"ImageStreamTag {namespace}/{name_and_tag} architecture {image_arch} "
                f"does not match requested {target_arch}; falling back to external image"
            )
            return None

    if not (docker_image_ref := image_data.get("dockerImageReference")):
        LOGGER.warning(
            f"ImageStreamTag {namespace}/{name_and_tag} is missing dockerImageReference; falling back to external image"
        )
        return None

    LOGGER.info(f"Using internal registry image {docker_image_ref} for {namespace}/{name_and_tag}")
    return docker_image_ref


@cache
def resolve_container_image(image: str, architecture: str, client: DynamicClient) -> str:
    """Resolve a container image from the internal registry or fall back to a digest-pinned external image.

    The ``docker://`` prefix is stripped. An already digest-pinned reference containing ``@``
    is returned unchanged without lookups. Otherwise, the internal registry is tried first,
    and the external fallback returns ``<image>@<digest>``.

    Results are cached per argument tuple for the process lifetime.

    Args:
        image: Container image reference, with an optional ``docker://`` prefix.
        architecture: Target CPU architecture (e.g. ``amd64`` or ``linux/amd64``).
        client: OpenShift/Kubernetes dynamic client.

    Returns:
        The normalized digest-pinned input unchanged, the internal registry image reference
        if available, otherwise ``<image>@<digest>`` from the external fallback.

    Raises:
        TimeoutExpiredError: If external image information cannot be retrieved within the timeout.
        ValueError: If the image information is missing a non-empty ``digest`` field.
    """
    image_ref = image.removeprefix("docker://")
    if "@" in image_ref:
        return image_ref

    if resolved_image := get_internal_registry_image(image=image_ref, client=client, architecture=architecture):
        return resolved_image

    pull_secret = utilities.infra.generate_openshift_pull_secret_file()
    image_info = get_oc_image_info(
        image=image_ref,
        pull_secret=pull_secret,
        architecture=architecture,
    )
    if not isinstance(image_info, dict) or not (digest := image_info.get("digest")):
        raise ValueError(f"Image info for {image_ref} is missing required 'digest' field")
    return f"{image_ref}@{digest}"
