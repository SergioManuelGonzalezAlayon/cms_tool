# Current Measurement System

Current Measurement System (CMS) Tool coordinates firmware builds and current-consumption measurements for Silicon Labs devices. It's the main data
generation method for the Battery Estimator tool and aimed to aid the current
measurement between different firmware images.

## Start with the CMS guides

The guides below are the operational documentation. Use this README for orientation and the test entry points; use the guides for setup and full workflows.

| Guide | Use it for |
| --- | --- |
| [CMS Client](docs/cms_client.md) | Select a bench, build and stage firmware, run or monitor measurements, and download artifacts. |
| [CMS Bench](docs/cms_bench.md) | Configure the hardware-facing bench, understand measurement execution, and inspect results and artifacts. |
| [Bench bring-up](docs/bench_brinup_confluence.md) | Follow the current host setup steps and recovery guidance for a Raspberry Pi bench. |

## Requirements

- Python 3.10
- [uv](https://docs.astral.sh/uv/) for dependency and environment management
- [Just](https://just.systems/) for repository task recipes

Firmware builds and hardware-backed measurements also require the Silicon Labs tools, local configuration, and connected lab equipment described in the CMS guides.

Create the project environment with:

```powershell
uv sync
```

Local configuration is based on the `dev_config.json.template`, `cms_client_config.json.template`, and `cms_bench_runtime.json.template` files. Follow the relevant CMS guide for which configuration belongs on each machine.

## Run CMS tasks with Just

Run these commands from the repository root. Use the normal bench operator
account; recipes invoke `sudo` where system changes are needed. Do not run
`sudo just`, because the service installer detects the account that invoked
`sudo`.

Run `just` to list all available recipes.

### Bench host provisioning

For host setup steps described in the [Bench Bring-up Confluence guide](docs/bench_brinup_confluence.md), set the reserved bench hostname and run:

```sh
export CMS_BENCH_ID=cms-bench-002
just bench-provision
```

Replace `cms-bench-002` with this bench's reserved hostname. This recipe runs
the host provisioning script. It is separate from systemd service installation
and is not required just to install the CMS Bench service. The guide covers
manual prerequisites and recovery when a host setup step fails.

### CMS Bench systemd service

Install, enable, and start the service with:

```sh
just bench-service-install
```

This syncs the locked Python environment and installs a systemd unit that runs
`cmsd.py serve` at boot. It does not run host provisioning or create or edit
`cms_bench_runtime.json`; `cmsd.py` reads that bench-local configuration on its
own.

Use these recipes to inspect and control the service:

| Task | Command |
| --- | --- |
| Show status | `just bench-service-status` |
| Start | `just bench-service-start` |
| Stop | `just bench-service-stop` |
| Restart | `just bench-service-restart` |
| Show recent logs | `just bench-service-logs` |
| Follow live logs | `just bench-service-follow-logs` |

If provisioning or service setup fails, start with the [Bench Bring-up Confluence guide](docs/bench_brinup_confluence.md) for prerequisites and recovery steps. For daemon behavior and bench configuration, see the [CMS Bench guide](docs/cms_bench.md).

## Run tests

Run the hardware-independent unit suite with the repository task in the [Justfile](Justfile):

```powershell
just test-unit
```

The `test-unit` recipe excludes `utest/test_s3_upload_live.py`, which performs a live data-lake upload. Pytest writes JUnit results to `artifacts/pytest-results.xml`. The portable collection and dry-run checks are defined in the [GitHub Actions workflow](.github/workflows/container-portable-checks.yml).

Actual firmware builds and measurements use the CMS Client and a configured bench. Start with the [CMS Client guide](docs/cms_client.md); its bench prerequisites are covered by the [CMS Bench guide](docs/cms_bench.md).

## Repository layout

| Path | Contents |
| --- | --- |
| `apps/` | Silicon Labs application projects and the firmware build manager. |
| `tests/` | Hardware-backed test scenarios, fixtures, and test configurations. |
| `utest/` | Unit tests for orchestration, CMS components, and utilities. |
| `docs/` | CMS usage guides and architecture documentation. |
| `scripts/` | Container and repository helper scripts. |
| `utils/` | Shared runtime utilities. |
| `container/` | Container build inputs and bundled vendor-tool location. |
| `.github/workflows/` | GitHub Actions workflows. |
| `artifacts/` | Generated test reports and measurement artifacts. |
| `.fw_build/` | Generated firmware build workspace. |

The main CMS entry points are `cms_client.py` (client CLI), `cmsd.py` (bench daemon), `cms_bench.py` (local bench execution), and `cms_protocol.py` (shared request and result models). `test_orchestrator.py` runs the test campaigns used by the bench.

## GitHub Actions

The current portable workflow is [container-portable-checks.yml](.github/workflows/container-portable-checks.yml). It builds the container, collects BLE tests, and runs an orchestrator dry run; hardware-backed measurements require a configured lab bench.
