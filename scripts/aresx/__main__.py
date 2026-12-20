"""Internal entry point: `python3 <plugin>/scripts/aresx _guard ...` runs the shared job machinery for every agent."""
import sys
from pathlib import Path

if __name__ == "__main__":
    # Run as a folder, Python puts this package's own folder first on the path. Import it as a package instead.
    sys.path[0] = str(Path(__file__).resolve().parents[1])
    from aresx import processes
    processes.private_umask()
    from aresx.cli import internal
    sys.exit(internal(sys.argv[1:]))
