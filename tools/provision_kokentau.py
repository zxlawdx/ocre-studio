"""Extract and validate Kokentau resources for automatic use."""

import argparse
from pathlib import Path

from apps.model_library.native import project_root, provision_models

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("weights", type=Path)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("--target", type=Path, default=project_root() / "native-resources/kokentau")
    options = parser.parse_args()
    provision_models(options.weights, options.metadata, options.target)
    print("Kokentau: checkpoints validados e disponíveis.")
