<!-- coderabbit-ai-generated:v1 -->

# Scale Test Guidelines

- In `test_scale_benchmark.py` and its `README.md`, treat pytest markers as test selectors. Guest OS workloads come from the scale parameters YAML. For a Linux-only run, verify that both `win.ocs` and `win.nfs` have `vms_per_batch` and `number_of_batches` set to zero, including in a custom `--scale-params-file`. The expression `-m "scale and not windows"` alone does not exclude Windows workloads.
