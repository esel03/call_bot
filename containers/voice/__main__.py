"""Verify the model mount with the Python standard library only."""

import argparse

from . import studio_options


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", metavar="MODEL_DIR", required=True)
    args = parser.parse_args()
    try:
        studio_options(args.check)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print("Model files verified. Inference and GPU availability were not tested.")


if __name__ == "__main__":
    main()
