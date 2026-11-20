"""Isolated Judge entry point: only the reviewed /tests module tree is added
to the path of the interpreter that test.sh starts with -I -B."""
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, "/tests")

if __name__ == "__main__":
    from judge import main

    sys.exit(main())
