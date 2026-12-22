<!-- coderabbit-ai-generated:v1 -->

# Manual Tests Reporter

## HCO Bundle Version Lookup

In `cluster_info.py`, the `Pod.execute()` timeout in `_get_hco_bundle_version()`
is not a hard deadline for the full optional lookup. Do not require a daemon
thread to enforce a deadline: it cannot cancel the underlying WebSocket and can
leave the thread and socket running. Users can skip the lookup with
`--hco-bundle-version`. Connection timeout support belongs upstream in
`openshift-python-wrapper`.
