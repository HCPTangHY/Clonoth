"""Keep the original command line while sharing the plugin's worker."""
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from plugins.computer_use.worker.__main__ import main
    main()
