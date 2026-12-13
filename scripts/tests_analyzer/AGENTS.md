<!-- coderabbit-ai-generated:v1 -->

# Test Analyzer Guidelines

- When attributing `conftest.py` changes to functions or fixtures, map changed lines to AST definition ranges. Do not rely on Git diff hunk headers alone: `git diff -U3` can merge edits to multiple fixtures into one hunk headed by an import.
- In both `get_pr_file_diff` and `_prefetch_pr_diffs`, exempt removed files from the PR head check on the `contents_url` ref. GitHub points this URL to the base revision because the file is absent at the head.
- `--no-checkout` skips automatic checkout only. Pytest collection and AST fallback still read the local source tree, which must match the PR head for test discovery. GitHub PR data alone cannot discover new or modified PR tests missing from the local tree.
