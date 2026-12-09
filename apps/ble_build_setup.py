"""Set up the tools used by the BLE package build workflow.

Run with Python 3.10 or later:
    python apps/ble_build_setup.py --ble-checkout PATH

Install uv and Simplicity Installer (SLT) first. If Conan is absent, uv runs
Conan in its managed tool environment. The checkout and Conan home are modified.
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


CONAN_API = "https://artifactory.silabs.net/artifactory/api/conan"
REMOTES = (
    "silabs-conan-production",
    "bluetooth-le-conan-dev",
    "bluetooth-le-conan-sqa",
    "btmesh-stack-conan-dev",
    "btmesh-stack-conan-sqa",
)
TOOLS = ("slc-cli", "cmake", "ninja", "commander")
TOOLCHAINS = (
    "gcc-arm-none-eabi/14.2.rel1",
    "llvm-arm-toolchain-for-embedded/21.1.1",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ble-checkout", required=True, type=Path, help="path to the bluetooth-le source checkout")
    parser.add_argument("--slt", help="path to the SLT executable")
    parser.add_argument(
        "--slconf-generator", type=Path,
        default=Path.home() / ".silabs/slt/engines/conan/slt-conan-config/extensions/generators/slconf.py",
        help="path to SLT's slconf.py Conan generator (override for a nonstandard SLT installation)",
    )
    args = parser.parse_args()

    checkout = args.ble_checkout.expanduser().resolve()
    required = (checkout / "scripts/set_prerelease.py", checkout / "conan/extensions/generators/sled_env.py")
    missing_files = [str(path) for path in required if not path.is_file()]
    if missing_files:
        print(f"Invalid BLE checkout; missing: {', '.join(missing_files)}", file=sys.stderr)
        return 1
    generator = args.slconf_generator.expanduser().resolve()
    if not generator.is_file():
        print(f"SLT Conan generator not found: {generator}. Supply --slconf-generator with the path to slconf.py.", file=sys.stderr)
        return 1

    executables = {name: shutil.which(name) for name in ("uv",)}
    executables["slt"] = shutil.which(args.slt or "slt")
    missing = [name for name, path in executables.items() if not path]
    if missing:
        print(f"Install or locate these prerequisites first: {', '.join(missing)}", file=sys.stderr)
        return 1

    uv, slt = (executables[name] for name in ("uv", "slt"))
    conan_path = shutil.which("conan")
    conan = [conan_path] if conan_path else [uv, "tool", "run", "--from", "conan", "conan"]
    if not conan_path:
        print("Conan not found on PATH; uv will obtain it for this setup.", flush=True)
    commands = [
        [*conan, "remote", "add", "--force", name, f"{CONAN_API}/{name}"]
        for name in REMOTES
    ]
    commands.extend([[slt, "install", tool] for tool in TOOLS])
    commands.extend([[slt, "install", tool, "-e", "conan"] for tool in TOOLCHAINS])
    commands.append([uv, "python", "install", "3.13"])
    commands.append([*conan, "profile", "detect", "--exist-ok"])
    commands.append([uv, "run", "--python", "3.13", "--script", str(checkout / "scripts/set_prerelease.py"), "render"])
    commands.append([*conan, "config", "install", str(generator), "-tf", "extensions/generators"])
    commands.append([*conan, "config", "install", str(checkout / "conan")])

    environment = os.environ.copy()
    environment["CONAN_WORKSPACE_ENABLE"] = "will_break_next"
    try:
        for command in commands:
            print(subprocess.list2cmdline(command), flush=True)
            subprocess.run(command, check=True, cwd=checkout, env=environment)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        return 1
    print("Setup complete. Artifactory authentication may be required to download packages.")
    print("Package resolution and application builds are not yet implemented.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
