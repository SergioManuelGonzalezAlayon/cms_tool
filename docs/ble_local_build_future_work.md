# Local BLE package build: handoff

## Goal

Build CMS firmware using the developer's current `bluetooth-le` checkout and
compatible Conan dependencies, on Windows, macOS, and Linux. Eventually make
this available through `cms BUILD`. The reference workflow is
[`referenceJustfile`](../referenceJustfile).

## Done

- `apps/ble_build_setup.py` installs selected build tools, registers Conan
  remotes, prepares checkout metadata and installs the checkout's `SledEnv`
  generator. It now also installs SLT's `SLConf` generator into the active
  Conan home. `uv` and SLT are prerequisites; Conan can be run through `uv`.
- `apps/ble_resolve.py` invokes Conan on the BLE checkout's `ncp_empty` test-app
  recipe with its lockfile and editable workspace enabled. This is a test-app
  dependency resolution step, not yet a CMS firmware build.
- A Windows resolution run identified the five BLE packages as editable and
  downloaded the other required packages. It failed when generating the Conan
  configuration because `SLConf` was missing from the active Conan home.
- The command to install `SLConf` was verified in a temporary Conan home. The
  patched setup and resolution have not yet been rerun together.

## Next steps

1. Rerun setup, then rerun resolution and inspect the generated `conan.slconf`
   and its package paths. Confirm that editable paths refer to the intended
   checkout and that the generator works with the selected Conan home.
2. Determine how SLED and SLC should consume that configuration from the
   chosen output directory; report the actual generation command and validate
   it before adding execution. The reference generates and builds a test app
   from its own test-app directory; this helper uses a separate output folder.
3. Generate and build a test application, then determine the requirements for
   the CMS application profiles, runtime XAPI, provenance, and cache identity
   when source files change.
4. Integrate the validated local-package workflow into `cms BUILD`, preserving
   the existing SDK build path and differential-build behavior.
5. Verify setup and build behavior on Windows, macOS, and Linux. Establish which
   reference dependencies are actually required, including SLED, Python
   packages, Mbed TLS, and the RISC-V toolchain. Check tool discovery and
   Artifactory authentication for each platform.

Setup modifies the BLE checkout and Conan configuration and can download
packages. `CONAN_WORKSPACE_ENABLE` is passed to child processes only. The
helpers do not generate or compile firmware yet.
