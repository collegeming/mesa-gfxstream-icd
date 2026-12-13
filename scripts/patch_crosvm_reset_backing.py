#!/usr/bin/env python3
"""Single-variable behavior fix for Rutabaga::reset() on the exact 849e tree.

Backport of Droid-VM/crosvm PR #12 ("rutabaga: reset each resource through the
component it belongs to"; OPEN, unreviewed).  The PR base is our pinned commit
849e05f12d5c8d4c36af8e15763986d242cd43b5 and its pre-image blob
f43cee2de1505bbee9853a478ee08a8f97ea4559 is byte-identical to our
rutabaga_gfx/src/rutabaga_core.rs, so the single hunk applies unchanged.  The
result is asserted to be the PR post-image blob, i.e. this helper reproduces
that hunk and nothing else.

Defect: on a guest-initiated device reset, VirtioGpu::reset() drops its
resource map and calls Rutabaga::reset(), which unrefs every resource through
the default component only and never detaches backing.  A resource owned by
another component keeps its host-side backing, and the next guest
ATTACH_BACKING for that id is rejected with EINVAL (Droid-VM/DroidVM#99).

Fix: resolve each resource's component from its own component_mask, then
detach_backing and unref_resource through that component.

Idempotent: --check and --apply both accept the already-patched file and
report the same SHA256.
"""
import argparse
import hashlib
from pathlib import Path

TARGET = "rutabaga_gfx/src/rutabaga_core.rs"
PRISTINE_BLOB = "f43cee2de1505bbee9853a478ee08a8f97ea4559"
PATCHED_BLOB = "aeff516e4ba782b75da87e69610421d9c1a4f187"
OLD = """        let resource_ids: Vec<u32> = self.resources.keys().copied().collect();
        if let Some(component) = self.components.get_mut(&self.default_component) {
            for resource_id in resource_ids {
                component.unref_resource(resource_id);
            }
        }
"""
NEW = """        let resource_ids: Vec<u32> = self.resources.keys().copied().collect();
        for resource_id in resource_ids {
            // Resolve the component from the resource's own mask, not the
            // default. A resource can live on a different component (e.g. a
            // virgl framebuffer while the default component is gfxstream);
            // unreffing only the default leaves that component's backing
            // attached, so the next ATTACH_BACKING fails with EINVAL.
            let component_type = self
                .resources
                .get(&resource_id)
                .and_then(|r| calculate_component(r.component_mask).ok())
                .unwrap_or(self.default_component);
            if let Some(component) = self.components.get_mut(&component_type) {
                component.detach_backing(resource_id);
                component.unref_resource(resource_id);
            }
        }
"""


def blob_id(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def transform(raw):
    if blob_id(raw) == PATCHED_BLOB:
        return raw  # already applied
    if blob_id(raw) != PRISTINE_BLOB:
        raise ValueError("not exact849e rutabaga_core.rs: blob=" + blob_id(raw))
    text = raw.decode("utf-8")
    if text.count(OLD) != 1:
        raise ValueError("source anchor count mismatch: Rutabaga::reset unref loop")
    out = text.replace(OLD, NEW).encode("utf-8")
    if blob_id(out) != PATCHED_BLOB:
        raise ValueError("result is not the Droid-VM/crosvm#12 post-image")
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--check", action="store_true", help="validate exact source; do not write")
    args = parser.parse_args()
    path = args.root / TARGET
    raw = path.read_bytes()
    new = transform(raw)
    if not args.check and new != raw:
        path.write_bytes(new)
    print(hashlib.sha256(new).hexdigest() + "  " + TARGET)
    print("CHECK_ONLY" if args.check else
          "APPLIED_FIX_RESET_BACKING; BEHAVIOR_CHANGE; NOT_BUILT; NOT_DEVICE_TESTED")


if __name__ == "__main__":
    main()
