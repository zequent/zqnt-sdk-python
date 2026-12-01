# zqnt-sdk-python

The Python Edge SDK (`edge/`, package `edge-python-sdk`, module `edge_sdk`: what adapters implement)
and Client SDK (`client/`, package `zqnt-client-sdk`, module `client_sdk`: what applications call),
one uv workspace released under one version. Both build on the public `zqnt-api` package; no code is
generated here. Cross-repo rules: the platform tree's `CLAUDE.md`; contract changes: the
`zqnt-proto-change` workflow.

## Layout

```
edge/edge_sdk/adapter/base.py      EdgeAdapter: the base class adapters override (only supported commands)
edge/edge_sdk/server/              EdgeServer (2.x servicer) + edge_server_v3.py, _converters.py (proto <-> models)
edge/edge_sdk/client/              platform clients + telemetry/detection/notification publishers used by adapters
edge/edge_sdk/{auth,platform_keys,internal_tls,node}.py   edge credentials, platform token checks, TLS, Edge Node attach
edge/tests/{unit,integration}/     integration = real gRPC servers on localhost with test certs, no external services
client/client_sdk/zequent_client.py   ZequentClient entry point; per-service clients under connector/, mission_autonomy/, ...
client/main.py                     runnable example
scripts/licence-gate.sh            dependency licence check, writes THIRD_PARTY.md
```

## Commands (from the repo root)

```bash
uv sync --frozen --all-packages --all-extras
(cd edge && uv run pytest -q)                      # 312 tests, ~15 s
(cd edge && uv run pytest -q tests/unit)           # fast subset, ~7 s
(cd edge && uv run pytest -q tests/unit/test_auth.py -k token)
(cd client && uv run pytest -q)                    # 129 tests, ~3 s
uv run ruff check --fix . && uv run ruff format .  # config in the root pyproject.toml
uv run pyright edge && uv run pyright client       # standard mode, must stay at 0 errors
scripts/licence-gate.sh                            # after a dependency change; commit THIRD_PARTY.md
uv build --all-packages
```

`edge/scripts/*.sh` and `client/scripts/*.sh` are older helpers; `client/scripts/setup-dev.sh` and
`client/DEVELOPMENT.md` still call a removed `generate_protos.sh`. Use the commands above.

## Traps

- uv allows one source URL per package: `zqnt-api` is pinned in `edge/pyproject.toml` and
  `client/pyproject.toml` (`[tool.uv.sources]`); keep both at the same rev, then
  `uv lock --upgrade-package zqnt-api`. Consumers must pin `zqnt-api` at that rev too.
- On the sprint branch zqnt-api may be pinned to a preview tag `pr-<n>-<sha>`; move it to the
  release tag once zqnt-api is released.
- Omitted coordinates arrive as NaN, not 0: never test them with `if value`.
- `go_to` altitude is relative to the takeoff point.
- gRPC servicer methods keep the proto's PascalCase names (ruff N802 is ignored per file for that).
- Both 2.x and v3 platform calls are supported (`test_v2_bridge.py`, `test_v3_platform_calls.py`);
  an adapter must still work against an older core.

## CI (`.github/workflows/ci.yml`, skipped for Markdown-only changes)

- Per package (edge, client): ruff check + format check, pyright, pytest, build. ~1 min.
- Licence gate (`scripts/licence-gate.sh --check`, fails when THIRD_PARTY.md is stale); gitleaks.
- Every PR pushes the preview tag `pr-<n>-<sha>` (merge commit) that consumers can pin.
- `pr-title.yml`: the PR title is the customer changelog line. Release tags: maintainer only.
