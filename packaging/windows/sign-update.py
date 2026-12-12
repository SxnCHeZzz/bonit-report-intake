"""Sign the exact installer that will be attached to a GitHub Release."""

import argparse
import base64
import os
import sys
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from bonit.update_feed import MANIFEST_NAME, SIGNATURE_NAME, _load_public_key, build_manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", required=True, type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--prerelease", required=True, choices=["true", "false"])
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--public-key", required=True, type=Path)
    args = parser.parse_args()

    private_pem = os.environ.get("BONIT_UPDATE_SIGNING_KEY")
    if not private_pem:
        parser.exit(1, "BONIT_UPDATE_SIGNING_KEY is required.\n")
    try:
        signer = serialization.load_pem_private_key(private_pem.encode("ascii"), password=None)
        expected_key = _load_public_key(args.public_key)
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        parser.exit(1, "Could not load the Ed25519 signing keys.\n")
    if not isinstance(signer, Ed25519PrivateKey):
        parser.exit(1, "The signing key must be Ed25519.\n")
    if signer.public_key().public_bytes_raw() != expected_key.public_bytes_raw():
        parser.exit(1, "The signing key does not match the public key bundled with Bonit.\n")

    try:
        manifest = build_manifest(args.installer, args.tag, args.prerelease == "true")
        signature = base64.b64encode(signer.sign(manifest)) + b"\n"
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / MANIFEST_NAME).write_bytes(manifest)
        (args.output_dir / SIGNATURE_NAME).write_bytes(signature)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Could not sign the installer: {error}\n")


if __name__ == "__main__":
    main()
