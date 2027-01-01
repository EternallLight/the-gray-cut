import os
import sys
from pathlib import Path

home = Path(sys.argv[1])
# Offline, a wrong model.download fails at once.
os.environ.update(HOME=str(home), PATH=f"{home}/.local/bin:/usr/bin:/bin", SHELL=f"{home}/shell", HF_HOME=f"{home}/hf", HF_HUB_OFFLINE="1")
os.environ.pop("HF_HUB_CACHE", None)

from graycut.cli import main

is_file = Path.is_file
# The engine also looks here, and this Mac has real tools.
Path.is_file = lambda path, **options: path.parent not in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")) and is_file(path, **options)
sys.argv = ["graycut", "serve"]
main()
