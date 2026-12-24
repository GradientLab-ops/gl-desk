#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import platform
import subprocess
import sys


def leave_intel_mode():
    """On an Apple silicon Mac, a terminal in Intel mode cannot load the installed packages: start again in the native mode."""
    if sys.platform == "darwin" and platform.machine() == "x86_64":
        translated = subprocess.run(["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True)
        if translated.stdout.strip() == "1":  # a real Intel Mac has no such setting
            os.execv("/usr/bin/arch", ["arch", "-arm64", sys.executable, *sys.argv])


def main():
    """Run administrative tasks."""
    leave_intel_mode()
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'gldesk.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
