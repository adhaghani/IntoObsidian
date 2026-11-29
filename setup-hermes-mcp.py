"""Register IntoObsidian in a Hermes config on Windows."""

import argparse
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import NamedTemporaryFile


def yaml_string(value):
    return "'" + str(value).replace("'", "''") + "'"


def register(config):
    original = config.read_bytes()
    text = original.decode("utf-8-sig")
    project = Path(__file__).resolve().parent
    entry = (
        "mcp_servers:\n"
        "  intoobsidian:\n"
        f"    command: {yaml_string(Path(sys.executable).resolve())}\n"
        "    args:\n"
        f"      - {yaml_string(project / 'mcp_server.py')}\n"
    )
    if entry in text.replace("\r\n", "\n"):
        print(f"IntoObsidian is already configured in {config}")
        return
    if re.search(r"(?m)^(?:mcp_servers|'mcp_servers'|\"mcp_servers\")\s*:", text):
        raise ValueError("This config already has an MCP section. Add IntoObsidian to that mapping in Hermes.")
    if re.search(r"(?m)^\.\.\.(?:\s|$)", text):
        raise ValueError("Add the MCP entry before the YAML end marker in Hermes's configuration.")

    newline = b"\r\n" if b"\r\n" in original else b"\n"
    backup = config.with_name("config.before-intoobsidian.yaml")
    try:
        with backup.open("xb") as file:
            file.write(original)
    except FileExistsError:
        if backup.read_bytes() != original:
            raise ValueError("A setup backup already exists for a different version of this config.")
    temp_path = None
    try:
        with NamedTemporaryFile(dir=config.parent, delete=False) as file:
            temp_path = Path(file.name)
            file.write(original.rstrip(b"\r\n") + newline * 2 + entry.encode().replace(b"\n", newline))
        shutil.copymode(config, temp_path)
        if config.read_bytes() != original:
            raise ValueError("Hermes changed the config during setup. Close Hermes and try again.")
        os.replace(temp_path, config)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    print(f"Registered IntoObsidian in {config}. Open a new Hermes session to load the five tools.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Path to a specific Hermes profile's config.yaml")
    args = parser.parse_args()
    default_home = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "hermes"
    config_file = args.config or Path(os.environ.get("HERMES_HOME", default_home)) / "config.yaml"
    try:
        register(config_file)
    except (OSError, ValueError) as exc:
        sys.exit(f"Hermes setup failed: {exc}")
