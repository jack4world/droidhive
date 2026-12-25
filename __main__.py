"""Reached only when `python -m droidhive` is run one folder too high: from there Python
takes this repository folder itself for the package and finds nothing to run in it."""
import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
sys.exit(f"你现在在仓库的上一级目录。先进入仓库目录再执行：cd {here}\n"
         f"(run this from inside the repository folder: cd {here})")
