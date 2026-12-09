"""Resolve BLE test-app dependencies from a local bluetooth-le checkout.

Example: python apps/ble_resolve.py --ble-checkout PATH --output PATH
This invokes Conan and may download packages and modify the checkout's workspace
configuration and Conan cache. It does not generate or build firmware.
"""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ble-checkout", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="directory for Conan-generated configuration")
    args = parser.parse_args()
    checkout = args.ble_checkout.expanduser().resolve()
    output = args.output.expanduser().resolve()
    recipe = checkout / "bluetooth_le_host/bluetooth_le_host_test/apps/test/ncp_empty"
    lock = checkout / "conan.lock"
    for path in (recipe / "conanfile.txt", checkout / "conanws.py", lock):
        if not path.is_file():
            print(f"Missing required checkout file: {path}", file=sys.stderr)
            return 1
    conan = shutil.which("conan")
    uv = shutil.which("uv")
    if conan:
        executable = [conan]
    elif uv:
        executable = [uv, "tool", "run", "--from", "conan", "conan"]
    else:
        print("Conan and uv were not found on PATH; run the setup helper first.", file=sys.stderr)
        return 1
    command = [*executable, "install", str(recipe), "--lockfile-partial", "-l", str(lock), "-of", str(output)]
    environment = os.environ.copy()
    environment["CONAN_WORKSPACE_ENABLE"] = "will_break_next"
    print(subprocess.list2cmdline(command), flush=True)
    try:
        subprocess.run(command, cwd=checkout, env=environment, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Dependency resolution failed: {error}", file=sys.stderr)
        return 1
    print(f"Conan output: {output}")
    print("Inspect the generated configuration before generating the application.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
