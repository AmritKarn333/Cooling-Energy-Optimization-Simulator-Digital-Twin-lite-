"""Build and check the C++ simulator used by the UI and training example."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid


HERE = Path(__file__).resolve().parent
SRC = HERE / "thermal_sim.cpp"
EXE = HERE / ("thermal_sim.exe" if os.name == "nt" else "thermal_sim")


def _msvc_setup():
    """Find the Visual Studio C++ build environment on Windows."""
    if os.name != "nt":
        return None
    roots = [os.environ.get("ProgramFiles(x86)"), r"C:\Program Files (x86)"]
    for root in filter(None, roots):
        vswhere = Path(root) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
        if not vswhere.is_file():
            continue
        try:
            result = subprocess.run(
                [str(vswhere), "-latest", "-products", "*", "-requires",
                 "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                 "-property", "installationPath"],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and result.stdout.strip():
            setup = Path(result.stdout.strip()) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
            if setup.is_file():
                return setup
    return None


def _probe_binary():
    """Check that the executable can load, without running a simulation."""
    missing_config = Path(tempfile.gettempdir()) / f"thermal_sim_probe_{uuid.uuid4().hex}.cfg"
    try:
        result = subprocess.run(
            [str(EXE), str(missing_config)], capture_output=True, text=True,
            cwd=HERE, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 1 and "thermal_sim error:" in result.stderr


def ensure_binary():
    """Return None when a working, current simulator exists; otherwise an error."""
    if not SRC.is_file():
        return f"Source file not found: {SRC}"
    if EXE.is_file() and EXE.stat().st_mtime >= SRC.stat().st_mtime and _probe_binary():
        return None

    setup = _msvc_setup()
    if setup:
        with tempfile.TemporaryDirectory() as build_dir:
            batch = Path(build_dir) / "build_sim.bat"
            batch.write_text(
                f'@echo off\ncall "{setup}" >nul\n'
                'if errorlevel 1 exit /b 1\n'
                f'cl /nologo /O2 /EHsc /std:c++17 {SRC.name} /Fe:{EXE.name}\n',
                encoding="utf-8",
            )
            try:
                result = subprocess.run(["cmd.exe", "/d", "/c", str(batch)],
                                        capture_output=True, text=True, cwd=HERE, timeout=120)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return f"Compilation failed: {exc}"
    else:
        compiler = next((shutil.which(name) for name in ("g++", "clang++", "c++")
                         if shutil.which(name)), None)
        if not compiler:
            return ("The simulator cannot run, and no C++ compiler was found. "
                    "Install Visual Studio C++ tools, g++, or clang++ and try again.")
        args = [compiler, "-O2", "-std=c++17", str(SRC), "-o", str(EXE)]
        if os.name == "nt" and Path(compiler).name.lower().startswith("g++"):
            args[1:1] = ["-static-libgcc", "-static-libstdc++"]
        try:
            result = subprocess.run(args, capture_output=True, text=True, cwd=HERE, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"Compilation failed: {exc}"
    if result.returncode != 0:
        return "Compilation failed:\n\n" + (result.stderr or result.stdout)
    if not _probe_binary():
        return "The simulator was built, but Windows could not start it. Check the C++ runtime installation."
    return None
