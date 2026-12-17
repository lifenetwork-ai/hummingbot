"""Hash the complete cached environment without following links or running its Python."""

import hashlib
import os
import stat
import sys


def hash_tree(root, digest):
    with os.scandir(root) as entries:
        for entry in sorted(entries, key=lambda item: item.name):
            mode = entry.stat(follow_symlinks=False).st_mode
            # Tar extraction may apply the runner's write umask. Keep type and execution bits.
            digest.update(os.fsencode(entry.path) + b"\0")
            digest.update((stat.S_IFMT(mode) | (mode & 0o111)).to_bytes(4, "big"))
            if stat.S_ISLNK(mode):
                digest.update(os.fsencode(os.readlink(entry.path)) + b"\0")
            elif stat.S_ISDIR(mode):
                hash_tree(entry.path, digest)
            elif stat.S_ISREG(mode):
                with open(entry.path, "rb") as contents:
                    digest.update(hashlib.file_digest(contents, "sha256").digest())
            else:
                raise ValueError(f"Unexpected environment entry: {entry.path}")


if __name__ == "__main__":
    checksum = hashlib.sha256()
    hash_tree(sys.argv[1], checksum)
    print(checksum.hexdigest())
