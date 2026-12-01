#!/usr/bin/env python3
"""Third-round single-variable fix for the cold-start first-attach blackout.

Observed symptom: after a cold VM start, the first entry into the native display
page is completely black until the guest happens to emit a new flip. With
exporter=native and simplefb=false the display path is purely event driven, so
nothing repaints on its own; a picture only appears on the next guest
RESOURCE_FLUSH.

Root cause: the round-2 patch (patch_crosvm_bridge_saved_frame_v2.py) only
fills the saved-frame slot from removeSurface(). A cold start never runs
removeSurface(), so mSavedFrameValid is false on first attach and the deferred
redraw loop has nothing to draw.

What the cold start does have: every guest RESOURCE_FLUSH while detached runs
lock() -> unlockAndPost(), and lock() hands out mSinkBuffer directly when no
native window is attached, so the CPU edge has already copied whole frames into
the sink buffer. The guest desktop is sitting in that memory. The only thing
missing is treating it as a savable frame.

Fix, five touch points in the same file:
  1. unlockAndPost(): the detached branch (surface == nullptr) records that the
     sink buffer now holds a promotable frame. Nothing is drawn, nothing is
     locked; the existing early return is unchanged apart from the flag.
  2. setNativeSurface(): inside the existing critical section that spawns the
     deferred redraw loop, promote the sink frame into the saved-frame slot
     under the same copy+geometry rules removeSurface() uses, then clear the
     flag. The drawing and its attach timing stay owned by the round-2 deferred
     loop, so this cannot reintroduce the round-1 regression (drawing inline in
     the binder call raced the app-side buffer queue setup and made every later
     flip fail with "Failed to lock window").
  3. configure(): a size change reallocates the sink buffer, so its contents
     were written at another geometry; drop the promotion candidate.
  4. SinkANativeWindow_Buffer: a const accessor for the wrapped buffer, so the
     promotion can read the geometry it is copying.
  5. A bool member for the flag, kept distinct from mSavedFrameValid because the
     two are filled by different code paths.

The AIDL saveFrameForSurface/drawSavedFrameForSurface entries keep working and
stay idempotent; no new buffer, format, alpha, fence or pixel operation, and no
change to removeSurface(), lock(), flip() or prepareNativeWindowLocked().

Apply on the round-2 output of the exact pinned packages/modules/Virtualization
tree (862c6af544ce4ca89e5dc8f1aca10a832367d77f); the input file hash is
asserted, so this patch only applies to the v2-patched file.
"""
import argparse
import hashlib
from pathlib import Path

TARGET = "libs/android_display_backend/crosvm_android_display_client.cpp"
# SHA256 of the v2-patched file (pin 862c6af5 plus patch_crosvm_bridge_saved_frame_v2.py).
PINNED_INPUT_SHA256 = "ba8d689522005b7d5b947d19595a7d614586aa5f475038a3daff15c115e8aa24"

OLD_POST_DETACHED = """        Surface* surface = mNativeSurface.get();
        if (surface == nullptr) {
            // Surface not currently available but not necessarily an error
            // if, for example, the VmLauncherApp is not in the foreground.
            return {};
        }
"""
NEW_POST_DETACHED = """        Surface* surface = mNativeSurface.get();
        if (surface == nullptr) {
            // Surface not currently available but not necessarily an error
            // if, for example, the VmLauncherApp is not in the foreground.
            // The frame just written is the guest's newest picture even though it reached no
            // screen: the CPU edge has already copied it into mSinkBuffer. Record that the sink
            // holds a promotable frame, so a first attach with no saved frame (cold start never
            // runs removeSurface) presents the desktop instead of black.
            mSinkFrameValid = true;
            return {};
        }
"""

OLD_ATTACH_SPAWN = """            std::lock_guard lk(mSurfaceMutex);
            if (mSavedFrameValid && mNativeSurface != nullptr) {
"""
NEW_ATTACH_SPAWN = """            std::lock_guard lk(mSurfaceMutex);
            // Cold start has never seen a removeSurface(), so v2's saved slot is empty while the
            // guest desktop was rendered long ago. The newest detached frame still lives in the
            // sink buffer; promote it under the same rules a removeSurface() save uses and let
            // the deferred loop below own the drawing and its attach timing.
            if (mSinkFrameValid && mNativeSurface != nullptr) {
                if (auto ret = copyBuffer(mSinkBuffer, mSavedFrameBuffer); ret.ok()) {
                    mSavedFrameValid = true;
                    mSavedFrameSavedWidth = static_cast<uint32_t>(mSinkBuffer.get().width);
                    mSavedFrameSavedHeight = static_cast<uint32_t>(mSinkBuffer.get().height);
                    LOG(INFO) << "display surface " << mName << " promoted detached sink frame ("
                              << mSavedFrameSavedWidth << "x" << mSavedFrameSavedHeight << ")";
                } else {
                    LOG(WARNING) << "display surface " << mName
                                 << " failed to promote detached sink frame: " << ret.error();
                }
                // Consumed either way: a stale sink frame must never outrank a newer
                // removeSurface() save on a later attach.
                mSinkFrameValid = false;
            }
            if (mSavedFrameValid && mNativeSurface != nullptr) {
"""

OLD_CONFIGURE = """        LOG(INFO) << "display surface " << mName << " configure " << width << "x" << height;
        mRequestedSurfaceDimensions = Rect{
"""
NEW_CONFIGURE = """        LOG(INFO) << "display surface " << mName << " configure " << width << "x" << height;
        // A resize reallocates the sink buffer: its contents were written at another geometry
        // and are no longer a picture anyone should be shown.
        if (!mRequestedSurfaceDimensions.has_value() ||
            mRequestedSurfaceDimensions->width != width ||
            mRequestedSurfaceDimensions->height != height) {
            mSinkFrameValid = false;
        }
        mRequestedSurfaceDimensions = Rect{
"""

OLD_SINK_ACCESSOR = """    operator ANativeWindow_Buffer&() { return mBuffer; }
"""
NEW_SINK_ACCESSOR = """    const ANativeWindow_Buffer& get() const { return mBuffer; }

    operator ANativeWindow_Buffer&() { return mBuffer; }
"""

OLD_MEMBERS = """    SinkANativeWindow_Buffer mSinkBuffer;
"""
NEW_MEMBERS = """    SinkANativeWindow_Buffer mSinkBuffer;
    // Whether mSinkBuffer received a full frame while no native window was attached. Set by
    // unlockAndPost()'s detached branch, consumed by setNativeSurface()'s promotion. Distinct
    // from mSavedFrameValid: that one is filled by removeSurface()/AIDL, which a cold start
    // never reaches.
    bool mSinkFrameValid = false;
"""


def transform(text):
    if hashlib.sha256(text.encode()).hexdigest() != PINNED_INPUT_SHA256:
        raise ValueError(
            "input is not the round-2 crosvm_android_display_client.cpp "
            "(fix_bridge_saved_frame_v2 must be applied first)"
        )
    for label, old in (("unlockAndPost detached branch", OLD_POST_DETACHED),
                       ("setNativeSurface spawn block", OLD_ATTACH_SPAWN),
                       ("configure() dimensions anchor", OLD_CONFIGURE),
                       ("SinkANativeWindow_Buffer accessor", OLD_SINK_ACCESSOR),
                       ("sink buffer member anchor", OLD_MEMBERS)):
        if text.count(old) != 1:
            raise ValueError(f"{label} anchor count mismatch: {text.count(old)}")
    out = text
    for old, new in ((OLD_POST_DETACHED, NEW_POST_DETACHED),
                     (OLD_ATTACH_SPAWN, NEW_ATTACH_SPAWN),
                     (OLD_CONFIGURE, NEW_CONFIGURE),
                     (OLD_SINK_ACCESSOR, NEW_SINK_ACCESSOR),
                     (OLD_MEMBERS, NEW_MEMBERS)):
        out = out.replace(old, new)
    # The fix must not alter any existing surface/window/pixel operation.
    for operation in ("clearNativeSurfaceLocked(", "prepareNativeWindowLocked(",
                      "ANativeWindow_lock(", "notify_one()", "saveFrame()",
                      "drawSavedFrameForSurface", "saveFrameForSurface",
                      "ANativeWindow_unlockAndPost(", "savedFrameRedrawLoop"):
        assert text.count(operation) == out.count(operation), operation
    # Exactly one promotion copy added, and the round-2 save/redraw shapes are untouched.
    assert out.count("copyBuffer(") == text.count("copyBuffer(") + 1
    assert out.count("savedFrameRedrawLoop") == 2
    assert out.count("drawSavedFrame()") == text.count("drawSavedFrame()")
    assert out.count("mLastBufferValid") == text.count("mLastBufferValid")
    # The flag: one declaration, one producer, one consumer, two invalidations.
    assert out.count("mSinkFrameValid") == 5
    assert out.count("mSinkFrameValid = true") == 1
    assert out.count("mSinkFrameValid = false") == 3
    # +1 for the promotion's own assignment, +1 for the member comment that names it.
    assert out.count("mSavedFrameValid") == text.count("mSavedFrameValid") + 2
    # +1 assignment, +1 in the promotion log line.
    assert out.count("mSavedFrameSavedWidth") == text.count("mSavedFrameSavedWidth") + 2
    assert out.count("mSavedFrameSavedHeight") == text.count("mSavedFrameSavedHeight") + 2
    assert out.count("const ANativeWindow_Buffer& get() const") == 1
    assert out.count("promoted detached sink frame") == 1
    assert out.count("failed to promote detached sink frame") == 1
    assert text.count("{") == text.count("}")
    assert out.count("{") == out.count("}")
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--check", action="store_true", help="validate anchor; do not write")
    args = parser.parse_args()
    path = args.root / TARGET
    old = path.read_text(encoding="utf-8")
    new = transform(old)
    if not args.check:
        path.write_text(new, encoding="utf-8", newline="\n")
    print(hashlib.sha256(new.encode()).hexdigest() + "  " + TARGET)
    print("CHECK_ONLY" if args.check else
          "APPLIED_FIX_BRIDGE_SINK_PROMOTE; BEHAVIOR_CHANGE; NOT_BUILT; NOT_DEVICE_TESTED")


if __name__ == "__main__":
    main()
