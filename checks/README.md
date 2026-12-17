# Hidden Examiner Checks (`checks/`)

This directory holds the hidden behavioral gate and planted-bug mutation checks.

## Builder Isolation
- Product builders run inside `products/<product_id>/` (under `SIMHOURS_WORKDIR` or `DATA_DIR`).
- `checks/` lives at the harness root outside every product repository and outside any builder `cwd`.
- Neither `Factory._build_product_repo` nor any builder prompt ever reads, copies, mounts, or references `checks/`.
- In the container (`Dockerfile`), `checks/` is copied to `/app/checks`, separate from `SIMHOURS_WORKDIR`.
