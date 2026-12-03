#!/usr/bin/env python3
"""
Fix World Conqueror 2 save resets on modern Android & OEM firmware.

Why stock WC2 (and mods built from it) periodically lose progress:

  1. `Wc2Activity.onPause()` queues `nativePause()` asynchronously onto the
     GLSurfaceView GLThread and returns immediately. `onDestroy()` queues
     `nativeDone()` and on the very next UI-thread instruction calls
     `System.exit(0)` (`_exit(0)`), killing GLThread mid-write and dropping
     unflushed stdio buffers. Because `ecFile::Open(..., "wb")` uses `O_TRUNC`
     with no `.tmp`+`rename` or `fsync()`, the save file is truncated to 0 bytes
     (especially across reboots/F2FS flushes or Recents swipes).
  2. `CCommander::Load()` sets `m_bLoaded = 1` unconditionally even when
     `commander.sav` is 0 bytes or missing, so the next `Save()` overwrites the
     empty file with a blank profile.
  3. `CGameManager::BattleVictory()` updates campaign stars/progress in RAM
     without calling `CCommander::Save()`.
  4. `AndroidManifest.xml` omits `uiMode`, `density`, `smallestScreenSize`,
     `screenLayout`, `fontScale`, `locale`, etc. from `android:configChanges`,
     causing Android 12-16 background theme/DPI/window changes to trigger
     `onDestroy() -> System.exit(0)`.
  5. `Wc2Activity.setPackageName()` passes `ApplicationInfo.dataDir` (sandbox
     root) instead of `Context.getFilesDir()` (`.../files`), where OEM storage
     cleaners/OTA scripts expect app files to live in `files/`.
  6. `Java_com_easytech_wc2_Wc2Activity_nativeSetPaths()` across all 5 ABIs
     checks the JNI `GetStringUTFChars` `isCopy` output flag (uninitialized on
     the stack) instead of checking `str != NULL`, skipping `SetDocumentPath()`
     whenever ART returns `JNI_FALSE`.

What this patch does (all ABIs, idempotent):

  1. Hardens `AndroidManifest.xml` (`installLocation="internalOnly"`, full
     `android:configChanges` on `Wc2Activity`).
  2. Patches `nativeSetPaths` in `lib/<abi>/libworld-conqueror-2.so` across
     all 5 ABIs (`arm64-v8a`, `armeabi-v7a`, `armeabi`, `x86`, `x86_64`) to test
     the returned UTF-8 string pointer instead of `isCopy`.
  3. Installs `SaveGuardian` + `SaveGuardian$LatchRunnable` in smali:
     - moves active saves to `getFilesDir()` (migrating any existing valid
       saves from legacy `dataDir` automatically);
     - validates `"EASY"` v1 headers + sizes before trusting a save;
     - `fsync()`s files, maintains atomic `.bak` copies under
       `files/save_backups/`, and mirrors `commander.sav` into
       `SharedPreferences` (`commit()`) as a third fallback;
     - awaits GLThread save completion before `onPause()`/`onDestroy()` finish
       and flushes `CCommander::Save()` when returning to the main menu.
  4. Hooks `Wc2Activity.smali` (`AddMedal` visibility, `playEffect` mute gate,
     `MainMenuLoaded`, `setPackageName`, `onPause`, `onDestroy`).
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "AndroidManifest.xml"
LIB = ROOT / "lib"
SMALI_DIR = ROOT / "smali" / "com" / "easytech" / "wc2"
WC2_ACTIVITY = SMALI_DIR / "Wc2Activity.smali"
SAVE_GUARDIAN = SMALI_DIR / "SaveGuardian.smali"
LATCH_RUNNABLE = SMALI_DIR / "SaveGuardian$LatchRunnable.smali"

MARKER = "# save_persistence_fix.py"

FULL_CONFIG_CHANGES = (
    "density|fontScale|keyboard|keyboardHidden|layoutDirection|"
    "locale|mcc|mnc|navigation|orientation|screenLayout|screenSize|"
    "smallestScreenSize|uiMode"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_preserving_newlines(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw else "\n"
    return raw.decode("utf-8").replace("\r\n", "\n"), newline


def _write_preserving_newlines(path: Path, text: str, newline: str) -> None:
    out = text.replace("\n", newline) if newline != "\n" else text
    path.write_bytes(out.encode("utf-8"))


def _write_smali_if_changed(path: Path, content: str) -> str:
    newline = "\r\n" if (WC2_ACTIVITY.exists() and b"\r\n" in WC2_ACTIVITY.read_bytes()) else "\n"
    target_bytes = (content.replace("\n", newline) if newline != "\n" else content).encode("utf-8")
    if path.exists() and path.read_bytes() == target_bytes:
        return f"[{path.name}] already up-to-date"
    action = "updated" if path.exists() else "created"
    path.write_bytes(target_bytes)
    return f"[{path.name}] {action}"


# ---------------------------------------------------------------------------
# 1. AndroidManifest.xml
# ---------------------------------------------------------------------------

def patch_manifest() -> str:
    if not MANIFEST.exists():
        return f"[{MANIFEST}] REFUSING — file missing"

    text, newline = _read_preserving_newlines(MANIFEST)
    changed = False

    if 'android:installLocation="auto"' in text:
        text = text.replace('android:installLocation="auto"', 'android:installLocation="internalOnly"', 1)
        changed = True
    elif 'android:installLocation="internalOnly"' not in text:
        return "[AndroidManifest.xml] REFUSING — unexpected android:installLocation"

    act_re = re.compile(
        r'(<activity\b[^>]*android:name="com\.easytech\.wc2\.Wc2Activity"[^>]*>)'
    )
    m = act_re.search(text)
    if m is None:
        return "[AndroidManifest.xml] REFUSING — Wc2Activity <activity> element not found"

    tag = m.group(1)
    if f'android:configChanges="{FULL_CONFIG_CHANGES}"' not in tag:
        cfg_re = re.compile(r'android:configChanges="[^"]*"')
        if not cfg_re.search(tag):
            return "[AndroidManifest.xml] REFUSING — android:configChanges missing on Wc2Activity"
        new_tag = cfg_re.sub(f'android:configChanges="{FULL_CONFIG_CHANGES}"', tag, count=1)
        text = text[: m.start(1)] + new_tag + text[m.end(1) :]
        changed = True

    if not changed:
        return "[AndroidManifest.xml] already patched"

    _write_preserving_newlines(MANIFEST, text, newline)
    return "[AndroidManifest.xml] patched installLocation + configChanges"


# ---------------------------------------------------------------------------
# 2. Native JNI isCopy fix in nativeSetPaths (all 5 ABIs)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NativePatch:
    abi: str
    offset: int
    original: bytes
    patched: bytes
    note: str


NATIVE_PATCHES: tuple[NativePatch, ...] = (
    # arm64-v8a: cbz w1 -> cbz x0 ; cbnz w1 -> cbnz x0
    NativePatch(
        abi="arm64-v8a",
        offset=0x52CF0,
        original=bytes.fromhex("21010034"),
        patched=bytes.fromhex("200100b4"),
        note="nativeSetPaths dataDir: cbz x0 instead of cbz w1 (isCopy)",
    ),
    NativePatch(
        abi="arm64-v8a",
        offset=0x52D30,
        original=bytes.fromhex("e1010035"),
        patched=bytes.fromhex("e00100b5"),
        note="nativeSetPaths langDir: cbnz x0 instead of cbnz w1 (isCopy)",
    ),
    # armeabi-v7a: cbz r3 -> cbz r0
    NativePatch(
        abi="armeabi-v7a",
        offset=0x39D76,
        original=bytes.fromhex("43b1"),
        patched=bytes.fromhex("40b1"),
        note="nativeSetPaths dataDir: cbz r0 instead of cbz r3 (isCopy)",
    ),
    NativePatch(
        abi="armeabi-v7a",
        offset=0x39D9E,
        original=bytes.fromhex("43b1"),
        patched=bytes.fromhex("40b1"),
        note="nativeSetPaths langDir: cbz r0 instead of cbz r3 (isCopy)",
    ),
    # armeabi: cmp r3, #0 -> cmp r0, #0
    NativePatch(
        abi="armeabi",
        offset=0x396AC,
        original=bytes.fromhex("002b"),
        patched=bytes.fromhex("0028"),
        note="nativeSetPaths dataDir: cmp r0, #0 instead of cmp r3, #0 (isCopy)",
    ),
    NativePatch(
        abi="armeabi",
        offset=0x396D4,
        original=bytes.fromhex("002b"),
        patched=bytes.fromhex("0028"),
        note="nativeSetPaths langDir: cmp r0, #0 instead of cmp r3, #0 (isCopy)",
    ),
    # x86: cmp byte ptr [esp+0x2b], 0 -> test eax, eax; nop; nop; nop
    NativePatch(
        abi="x86",
        offset=0x3B612,
        original=bytes.fromhex("807c242b00"),
        patched=bytes.fromhex("85c0909090"),
        note="nativeSetPaths dataDir: test eax, eax instead of [esp+0x2b] (isCopy)",
    ),
    NativePatch(
        abi="x86",
        offset=0x3B653,
        original=bytes.fromhex("807c242b00"),
        patched=bytes.fromhex("85c0909090"),
        note="nativeSetPaths langDir: test eax, eax instead of [esp+0x2b] (isCopy)",
    ),
    # x86_64: cmp byte ptr [rsp+7], 0 -> test rax, rax; nop; nop
    NativePatch(
        abi="x86_64",
        offset=0x55560,
        original=bytes.fromhex("807c240700"),
        patched=bytes.fromhex("4885c09090"),
        note="nativeSetPaths dataDir: test rax, rax instead of [rsp+7] (isCopy)",
    ),
    NativePatch(
        abi="x86_64",
        offset=0x55596,
        original=bytes.fromhex("807c240700"),
        patched=bytes.fromhex("4885c09090"),
        note="nativeSetPaths langDir: test rax, rax instead of [rsp+7] (isCopy)",
    ),
)


def apply_native(p: NativePatch) -> str:
    so = LIB / p.abi / "libworld-conqueror-2.so"
    backup = so.with_suffix(so.suffix + ".orig")
    if not so.exists():
        return f"[{p.abi}] SKIP — {so} missing"

    data = bytearray(so.read_bytes())
    n = len(p.original)
    here = bytes(data[p.offset : p.offset + n])

    if here == p.patched:
        return f"[{p.abi}] already patched ({p.note})"

    if here != p.original:
        return (
            f"[{p.abi}] REFUSING — bytes at 0x{p.offset:x} are "
            f"{here.hex()} (expected {p.original.hex()}). Library may have been modified."
        )

    if not backup.exists():
        backup.write_bytes(bytes(data))

    data[p.offset : p.offset + n] = p.patched
    so.write_bytes(bytes(data))
    return f"[{p.abi}] patched 0x{p.offset:x}: {p.original.hex()} -> {p.patched.hex()}  ({p.note})"


# ---------------------------------------------------------------------------
# 3. SaveGuardian smali classes
# ---------------------------------------------------------------------------

LATCH_RUNNABLE_SMALI = """\
.class final Lcom/easytech/wc2/SaveGuardian$LatchRunnable;
.super Ljava/lang/Object;
.source ""

# interfaces
.implements Ljava/lang/Runnable;


# annotations
.annotation system Ldalvik/annotation/EnclosingClass;
    value = Lcom/easytech/wc2/SaveGuardian;
.end annotation

.annotation system Ldalvik/annotation/InnerClass;
    accessFlags = 0x18
    name = "LatchRunnable"
.end annotation


# instance fields
.field private final latch:Ljava/util/concurrent/CountDownLatch;

.field private final task:Ljava/lang/Runnable;


# direct methods
.method constructor <init>(Ljava/lang/Runnable;Ljava/util/concurrent/CountDownLatch;)V
    .locals 0

    invoke-direct {p0}, Ljava/lang/Object;-><init>()V

    iput-object p1, p0, Lcom/easytech/wc2/SaveGuardian$LatchRunnable;->task:Ljava/lang/Runnable;

    iput-object p2, p0, Lcom/easytech/wc2/SaveGuardian$LatchRunnable;->latch:Ljava/util/concurrent/CountDownLatch;

    return-void
.end method


# virtual methods
.method public run()V
    .locals 2

    :try_start_0
    iget-object v0, p0, Lcom/easytech/wc2/SaveGuardian$LatchRunnable;->task:Ljava/lang/Runnable;

    if-eqz v0, :cond_after_run

    invoke-interface {v0}, Ljava/lang/Runnable;->run()V
    :try_end_0
    .catchall {:try_start_0 .. :try_end_0} :catchall_0

    :cond_after_run
    iget-object v0, p0, Lcom/easytech/wc2/SaveGuardian$LatchRunnable;->latch:Ljava/util/concurrent/CountDownLatch;

    if-eqz v0, :cond_done

    invoke-virtual {v0}, Ljava/util/concurrent/CountDownLatch;->countDown()V

    :cond_done
    return-void

    :catchall_0
    move-exception v1

    iget-object v0, p0, Lcom/easytech/wc2/SaveGuardian$LatchRunnable;->latch:Ljava/util/concurrent/CountDownLatch;

    if-eqz v0, :cond_throw

    invoke-virtual {v0}, Ljava/util/concurrent/CountDownLatch;->countDown()V

    :cond_throw
    throw v1
.end method
"""

SAVE_GUARDIAN_SMALI = """\
.class public Lcom/easytech/wc2/SaveGuardian;
.super Ljava/lang/Object;
.source ""


# annotations
.annotation system Ldalvik/annotation/MemberClasses;
    value = {
        Lcom/easytech/wc2/SaveGuardian$LatchRunnable;
    }
.end annotation


# static fields
.field private static final SAVE_NAMES:[Ljava/lang/String;

.field private static volatile menuLoadedOnce:Z

.field public static volatile muteEffectOnce:Z


# direct methods
.method static constructor <clinit>()V
    .locals 3

    const/16 v1, 0x10

    new-array v0, v1, [Ljava/lang/String;

    const/4 v1, 0x0

    const-string v2, "commander.sav"

    aput-object v2, v0, v1

    const/4 v1, 0x1

    const-string v2, "settings.cfg"

    aput-object v2, v0, v1

    const/4 v1, 0x2

    const-string v2, "game0.sav"

    aput-object v2, v0, v1

    const/4 v1, 0x3

    const-string v2, "game1.sav"

    aput-object v2, v0, v1

    const/4 v1, 0x4

    const-string v2, "game2.sav"

    aput-object v2, v0, v1

    const/4 v1, 0x5

    const-string v2, "game3.sav"

    aput-object v2, v0, v1

    const/4 v1, 0x6

    const-string v2, "game4.sav"

    aput-object v2, v0, v1

    const/4 v1, 0x7

    const-string v2, "game5.sav"

    aput-object v2, v0, v1

    const/16 v1, 0x8

    const-string v2, "game6.sav"

    aput-object v2, v0, v1

    const/16 v1, 0x9

    const-string v2, "conquest0.sav"

    aput-object v2, v0, v1

    const/16 v1, 0xa

    const-string v2, "conquest1.sav"

    aput-object v2, v0, v1

    const/16 v1, 0xb

    const-string v2, "conquest2.sav"

    aput-object v2, v0, v1

    const/16 v1, 0xc

    const-string v2, "conquest3.sav"

    aput-object v2, v0, v1

    const/16 v1, 0xd

    const-string v2, "conquest4.sav"

    aput-object v2, v0, v1

    const/16 v1, 0xe

    const-string v2, "conquest5.sav"

    aput-object v2, v0, v1

    const/16 v1, 0xf

    const-string v2, "conquest6.sav"

    aput-object v2, v0, v1

    sput-object v0, Lcom/easytech/wc2/SaveGuardian;->SAVE_NAMES:[Ljava/lang/String;

    return-void
.end method

.method public constructor <init>()V
    .locals 0

    invoke-direct {p0}, Ljava/lang/Object;-><init>()V

    return-void
.end method

.method private static backupOrRestore(Landroid/content/Context;Ljava/io/File;Ljava/io/File;Ljava/io/File;Ljava/lang/String;)V
    .locals 4

    invoke-static {p1}, Lcom/easytech/wc2/SaveGuardian;->readBytes(Ljava/io/File;)[B

    move-result-object v0

    invoke-static {v0, p4}, Lcom/easytech/wc2/SaveGuardian;->isValidSaveBytes([BLjava/lang/String;)Z

    move-result v1

    if-eqz v1, :cond_try_restore

    invoke-static {p1}, Lcom/easytech/wc2/SaveGuardian;->fsyncFile(Ljava/io/File;)V

    invoke-static {p2, v0}, Lcom/easytech/wc2/SaveGuardian;->writeAtomicWithSync(Ljava/io/File;[B)Z

    const-string v2, "commander.sav"

    invoke-virtual {v2, p4}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z

    move-result v1

    if-eqz v1, :cond_done

    invoke-static {p0, v0}, Lcom/easytech/wc2/SaveGuardian;->saveCommanderToPrefs(Landroid/content/Context;[B)V

    :cond_done
    return-void

    :cond_try_restore
    invoke-static {p2}, Lcom/easytech/wc2/SaveGuardian;->readBytes(Ljava/io/File;)[B

    move-result-object v0

    invoke-static {v0, p4}, Lcom/easytech/wc2/SaveGuardian;->isValidSaveBytes([BLjava/lang/String;)Z

    move-result v1

    if-eqz v1, :cond_try_legacy

    goto :goto_do_restore

    :cond_try_legacy
    if-eqz p3, :cond_try_prefs

    invoke-static {p3}, Lcom/easytech/wc2/SaveGuardian;->readBytes(Ljava/io/File;)[B

    move-result-object v0

    invoke-static {v0, p4}, Lcom/easytech/wc2/SaveGuardian;->isValidSaveBytes([BLjava/lang/String;)Z

    move-result v1

    if-eqz v1, :cond_try_prefs

    goto :goto_do_restore

    :cond_try_prefs
    const-string v2, "commander.sav"

    invoke-virtual {v2, p4}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z

    move-result v1

    if-eqz v1, :cond_done

    invoke-static {p0}, Lcom/easytech/wc2/SaveGuardian;->loadCommanderFromPrefs(Landroid/content/Context;)[B

    move-result-object v0

    invoke-static {v0, p4}, Lcom/easytech/wc2/SaveGuardian;->isValidSaveBytes([BLjava/lang/String;)Z

    move-result v1

    if-eqz v1, :cond_done

    :goto_do_restore
    invoke-static {p1, v0}, Lcom/easytech/wc2/SaveGuardian;->writeAtomicWithSync(Ljava/io/File;[B)Z

    invoke-static {p2, v0}, Lcom/easytech/wc2/SaveGuardian;->writeAtomicWithSync(Ljava/io/File;[B)Z

    const-string v2, "commander.sav"

    invoke-virtual {v2, p4}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z

    move-result v1

    if-eqz v1, :cond_done

    invoke-static {p0, v0}, Lcom/easytech/wc2/SaveGuardian;->saveCommanderToPrefs(Landroid/content/Context;[B)V

    return-void
.end method

.method private static fsyncFile(Ljava/io/File;)V
    .locals 5

    const/4 v0, 0x0

    if-eqz p0, :cond_ret

    invoke-virtual {p0}, Ljava/io/File;->exists()Z

    move-result v3

    if-eqz v3, :cond_ret

    :try_start_0
    new-instance v4, Ljava/io/RandomAccessFile;

    const-string v1, "rw"

    invoke-direct {v4, p0, v1}, Ljava/io/RandomAccessFile;-><init>(Ljava/io/File;Ljava/lang/String;)V
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    move-object v0, v4

    :try_start_1
    invoke-virtual {v0}, Ljava/io/RandomAccessFile;->getFD()Ljava/io/FileDescriptor;

    move-result-object v1

    invoke-virtual {v1}, Ljava/io/FileDescriptor;->sync()V
    :try_end_1
    .catch Ljava/lang/Throwable; {:try_start_1 .. :try_end_1} :catch_0

    :try_start_2
    invoke-virtual {v0}, Ljava/io/RandomAccessFile;->close()V
    :try_end_2
    .catch Ljava/lang/Throwable; {:try_start_2 .. :try_end_2} :catch_c1

    goto :goto_done

    :catch_c1
    move-exception v2

    :goto_done
    return-void

    :catch_0
    move-exception v2

    if-eqz v0, :cond_ret

    :try_start_3
    invoke-virtual {v0}, Ljava/io/RandomAccessFile;->close()V
    :try_end_3
    .catch Ljava/lang/Throwable; {:try_start_3 .. :try_end_3} :catch_c2

    goto :goto_c2

    :catch_c2
    move-exception v2

    :goto_c2
    :cond_ret
    return-void
.end method

.method private static isValidSaveBytes([BLjava/lang/String;)Z
    .locals 4

    const/4 v3, 0x0

    if-eqz p0, :cond_false

    if-eqz p1, :cond_false

    array-length v0, p0

    const-string v2, "commander.sav"

    invoke-virtual {v2, p1}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z

    move-result v1

    if-eqz v1, :cond_not_cmd

    const/16 v1, 0x17c

    if-ne v0, v1, :cond_false

    goto :goto_check_hdr

    :cond_not_cmd
    const-string v2, "settings.cfg"

    invoke-virtual {v2, p1}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z

    move-result v1

    if-eqz v1, :cond_other

    const/16 v1, 0x20

    if-ne v0, v1, :cond_false

    goto :goto_check_hdr

    :cond_other
    const/16 v1, 0xbc

    if-lt v0, v1, :cond_false

    :goto_check_hdr
    const/4 v1, 0x0

    aget-byte v0, p0, v1

    const/16 v1, 0x59

    if-ne v0, v1, :cond_false

    const/4 v1, 0x1

    aget-byte v0, p0, v1

    const/16 v1, 0x53

    if-ne v0, v1, :cond_false

    const/4 v1, 0x2

    aget-byte v0, p0, v1

    const/16 v1, 0x41

    if-ne v0, v1, :cond_false

    const/4 v1, 0x3

    aget-byte v0, p0, v1

    const/16 v1, 0x45

    if-ne v0, v1, :cond_false

    const/4 v1, 0x4

    aget-byte v0, p0, v1

    const/4 v1, 0x1

    if-ne v0, v1, :cond_false

    const/4 v1, 0x5

    aget-byte v0, p0, v1

    if-nez v0, :cond_false

    const/4 v1, 0x6

    aget-byte v0, p0, v1

    if-nez v0, :cond_false

    const/4 v1, 0x7

    aget-byte v0, p0, v1

    if-nez v0, :cond_false

    const/4 v3, 0x1

    return v3

    :cond_false
    const/4 v3, 0x0

    return v3
.end method

.method private static loadCommanderFromPrefs(Landroid/content/Context;)[B
    .locals 5

    const/4 v3, 0x0

    if-eqz p0, :cond_null

    :try_start_0
    const-string v0, "wc2_save_guardian"

    const/4 v2, 0x0

    invoke-virtual {p0, v0, v2}, Landroid/content/Context;->getSharedPreferences(Ljava/lang/String;I)Landroid/content/SharedPreferences;

    move-result-object v0

    if-eqz v0, :cond_null

    const-string v1, "commander_sav_b64"

    const/4 v2, 0x0

    invoke-interface {v0, v1, v2}, Landroid/content/SharedPreferences;->getString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;

    move-result-object v0

    if-eqz v0, :cond_null

    invoke-virtual {v0}, Ljava/lang/String;->length()I

    move-result v2

    if-lez v2, :cond_null

    const/4 v2, 0x2

    invoke-static {v0, v2}, Landroid/util/Base64;->decode(Ljava/lang/String;I)[B

    move-result-object v3

    const-string v1, "commander.sav"

    invoke-static {v3, v1}, Lcom/easytech/wc2/SaveGuardian;->isValidSaveBytes([BLjava/lang/String;)Z

    move-result v2
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    if-eqz v2, :cond_null

    return-object v3

    :catch_0
    move-exception v4

    :cond_null
    const/4 v3, 0x0

    return-object v3
.end method

.method public static onMainMenuLoaded()V
    .locals 2

    invoke-static {}, Lcom/easytech/wc2/Wc2Activity;->GetContext()Landroid/content/Context;

    move-result-object v0

    sget-boolean v1, Lcom/easytech/wc2/SaveGuardian;->menuLoadedOnce:Z

    if-nez v1, :cond_subsequent

    const/4 v1, 0x1

    sput-boolean v1, Lcom/easytech/wc2/SaveGuardian;->menuLoadedOnce:Z

    invoke-static {v0}, Lcom/easytech/wc2/SaveGuardian;->syncAndBackupAll(Landroid/content/Context;)V

    return-void

    :cond_subsequent
    const/4 v1, 0x1

    sput-boolean v1, Lcom/easytech/wc2/SaveGuardian;->muteEffectOnce:Z

    :try_start_0
    const/4 v1, 0x0

    invoke-static {v1}, Lcom/easytech/wc2/Wc2Activity;->AddMedal(I)V
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    goto :goto_after_flush

    :catch_0
    move-exception v0

    invoke-static {}, Lcom/easytech/wc2/Wc2Activity;->GetContext()Landroid/content/Context;

    move-result-object v0

    :goto_after_flush
    const/4 v1, 0x0

    sput-boolean v1, Lcom/easytech/wc2/SaveGuardian;->muteEffectOnce:Z

    invoke-static {v0}, Lcom/easytech/wc2/SaveGuardian;->syncAndBackupAll(Landroid/content/Context;)V

    return-void
.end method

.method public static declared-synchronized prepareSaveDir(Landroid/content/Context;Ljava/lang/String;)Ljava/lang/String;
    .locals 10

    const-class v9, Lcom/easytech/wc2/SaveGuardian;

    monitor-enter v9

    const/4 v0, 0x0

    :try_start_0
    sput-boolean v0, Lcom/easytech/wc2/SaveGuardian;->menuLoadedOnce:Z

    sput-boolean v0, Lcom/easytech/wc2/SaveGuardian;->muteEffectOnce:Z

    const/4 v2, 0x0

    if-eqz p0, :cond_no_files

    invoke-virtual {p0}, Landroid/content/Context;->getFilesDir()Ljava/io/File;

    move-result-object v2

    :cond_no_files
    if-nez v2, :cond_have_dir

    if-eqz p1, :cond_ret_legacy

    new-instance v2, Ljava/io/File;

    invoke-direct {v2, p1}, Ljava/io/File;-><init>(Ljava/lang/String;)V

    :cond_have_dir
    invoke-virtual {v2}, Ljava/io/File;->mkdirs()Z

    new-instance v3, Ljava/io/File;

    const-string v5, "save_backups"

    invoke-direct {v3, v2, v5}, Ljava/io/File;-><init>(Ljava/io/File;Ljava/lang/String;)V

    invoke-virtual {v3}, Ljava/io/File;->mkdirs()Z

    sget-object v4, Lcom/easytech/wc2/SaveGuardian;->SAVE_NAMES:[Ljava/lang/String;

    array-length v1, v4

    const/4 v0, 0x0

    :goto_loop
    if-ge v0, v1, :cond_done_loop

    aget-object v5, v4, v0

    new-instance v6, Ljava/io/File;

    invoke-direct {v6, v2, v5}, Ljava/io/File;-><init>(Ljava/io/File;Ljava/lang/String;)V

    new-instance v8, Ljava/lang/StringBuilder;

    invoke-direct {v8}, Ljava/lang/StringBuilder;-><init>()V

    invoke-virtual {v8, v5}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    const-string v7, ".bak"

    invoke-virtual {v8, v7}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    invoke-virtual {v8}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;

    move-result-object v8

    new-instance v7, Ljava/io/File;

    invoke-direct {v7, v3, v8}, Ljava/io/File;-><init>(Ljava/io/File;Ljava/lang/String;)V

    const/4 v8, 0x0

    if-eqz p1, :cond_call_helper

    new-instance v8, Ljava/io/File;

    invoke-direct {v8, p1, v5}, Ljava/io/File;-><init>(Ljava/lang/String;Ljava/lang/String;)V

    :cond_call_helper
    invoke-static {p0, v6, v7, v8, v5}, Lcom/easytech/wc2/SaveGuardian;->backupOrRestore(Landroid/content/Context;Ljava/io/File;Ljava/io/File;Ljava/io/File;Ljava/lang/String;)V

    add-int/lit8 v0, v0, 0x1

    goto :goto_loop

    :cond_done_loop
    invoke-virtual {v2}, Ljava/io/File;->getAbsolutePath()Ljava/lang/String;

    move-result-object v5
    :try_end_0
    .catchall {:try_start_0 .. :try_end_0} :catchall_0

    monitor-exit v9

    return-object v5

    :cond_ret_legacy
    monitor-exit v9

    return-object p1

    :catchall_0
    move-exception v8

    monitor-exit v9

    throw v8
.end method

.method private static readBytes(Ljava/io/File;)[B
    .locals 9

    const/4 v0, 0x0

    const/4 v2, 0x0

    if-eqz p0, :cond_null

    invoke-virtual {p0}, Ljava/io/File;->exists()Z

    move-result v3

    if-eqz v3, :cond_null

    invoke-virtual {p0}, Ljava/io/File;->length()J

    move-result-wide v4

    const-wide/16 v6, 0x0

    cmp-long v3, v4, v6

    if-lez v3, :cond_null

    const-wide/32 v6, 0x1000000

    cmp-long v3, v4, v6

    if-gtz v3, :cond_null

    :try_start_0
    new-instance v8, Ljava/io/FileInputStream;

    invoke-direct {v8, p0}, Ljava/io/FileInputStream;-><init>(Ljava/io/File;)V
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    move-object v0, v8

    :try_start_1
    new-instance v1, Ljava/io/ByteArrayOutputStream;

    invoke-direct {v1}, Ljava/io/ByteArrayOutputStream;-><init>()V

    const/16 v3, 0x1000

    new-array v2, v3, [B

    :goto_read
    invoke-virtual {v0, v2}, Ljava/io/FileInputStream;->read([B)I

    move-result v3

    if-ltz v3, :cond_eof

    const/4 v6, 0x0

    invoke-virtual {v1, v2, v6, v3}, Ljava/io/ByteArrayOutputStream;->write([BII)V

    goto :goto_read

    :cond_eof
    invoke-virtual {v1}, Ljava/io/ByteArrayOutputStream;->toByteArray()[B

    move-result-object v2
    :try_end_1
    .catch Ljava/lang/Throwable; {:try_start_1 .. :try_end_1} :catch_0

    :try_start_2
    invoke-virtual {v0}, Ljava/io/FileInputStream;->close()V
    :try_end_2
    .catch Ljava/lang/Throwable; {:try_start_2 .. :try_end_2} :catch_c1

    goto :goto_c1

    :catch_c1
    move-exception v8

    :goto_c1
    return-object v2

    :catch_0
    move-exception v8

    if-eqz v0, :cond_null

    :try_start_3
    invoke-virtual {v0}, Ljava/io/FileInputStream;->close()V
    :try_end_3
    .catch Ljava/lang/Throwable; {:try_start_3 .. :try_end_3} :catch_c2

    goto :goto_c2

    :catch_c2
    move-exception v8

    :goto_c2
    :cond_null
    const/4 v2, 0x0

    return-object v2
.end method

.method public static runOnGLAndBackup(Landroid/content/Context;Landroid/opengl/GLSurfaceView;Ljava/lang/Runnable;)V
    .locals 6

    if-eqz p1, :cond_sync

    if-eqz p2, :cond_sync

    new-instance v0, Ljava/util/concurrent/CountDownLatch;

    const/4 v4, 0x1

    invoke-direct {v0, v4}, Ljava/util/concurrent/CountDownLatch;-><init>(I)V

    new-instance v1, Lcom/easytech/wc2/SaveGuardian$LatchRunnable;

    invoke-direct {v1, p2, v0}, Lcom/easytech/wc2/SaveGuardian$LatchRunnable;-><init>(Ljava/lang/Runnable;Ljava/util/concurrent/CountDownLatch;)V

    invoke-virtual {p1, v1}, Landroid/opengl/GLSurfaceView;->queueEvent(Ljava/lang/Runnable;)V

    :try_start_0
    const-wide/16 v2, 0x3e8

    sget-object v5, Ljava/util/concurrent/TimeUnit;->MILLISECONDS:Ljava/util/concurrent/TimeUnit;

    invoke-virtual {v0, v2, v3, v5}, Ljava/util/concurrent/CountDownLatch;->await(JLjava/util/concurrent/TimeUnit;)Z
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    goto :goto_after_wait

    :catch_0
    move-exception v1

    :goto_after_wait
    :cond_sync
    invoke-static {p0}, Lcom/easytech/wc2/SaveGuardian;->syncAndBackupAll(Landroid/content/Context;)V

    return-void
.end method

.method private static saveCommanderToPrefs(Landroid/content/Context;[B)V
    .locals 4

    if-eqz p0, :cond_ret

    if-eqz p1, :cond_ret

    :try_start_0
    const/4 v2, 0x2

    invoke-static {p1, v2}, Landroid/util/Base64;->encodeToString([BI)Ljava/lang/String;

    move-result-object v1

    const-string v0, "wc2_save_guardian"

    const/4 v2, 0x0

    invoke-virtual {p0, v0, v2}, Landroid/content/Context;->getSharedPreferences(Ljava/lang/String;I)Landroid/content/SharedPreferences;

    move-result-object v0

    if-eqz v0, :cond_ret

    invoke-interface {v0}, Landroid/content/SharedPreferences;->edit()Landroid/content/SharedPreferences$Editor;

    move-result-object v0

    const-string v3, "commander_sav_b64"

    invoke-interface {v0, v3, v1}, Landroid/content/SharedPreferences$Editor;->putString(Ljava/lang/String;Ljava/lang/String;)Landroid/content/SharedPreferences$Editor;

    move-result-object v0

    invoke-interface {v0}, Landroid/content/SharedPreferences$Editor;->commit()Z
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    goto :goto_done

    :catch_0
    move-exception v3

    :goto_done
    :cond_ret
    return-void
.end method

.method public static declared-synchronized syncAndBackupAll(Landroid/content/Context;)V
    .locals 10

    const-class v9, Lcom/easytech/wc2/SaveGuardian;

    monitor-enter v9

    if-nez p0, :cond_ctx_ok

    monitor-exit v9

    return-void

    :cond_ctx_ok
    :try_start_0
    invoke-virtual {p0}, Landroid/content/Context;->getFilesDir()Ljava/io/File;

    move-result-object v2
    :try_end_0
    .catchall {:try_start_0 .. :try_end_0} :catchall_0

    if-nez v2, :cond_have_dir

    monitor-exit v9

    return-void

    :cond_have_dir
    :try_start_1
    new-instance v3, Ljava/io/File;

    const-string v5, "save_backups"

    invoke-direct {v3, v2, v5}, Ljava/io/File;-><init>(Ljava/io/File;Ljava/lang/String;)V

    invoke-virtual {v3}, Ljava/io/File;->mkdirs()Z

    sget-object v4, Lcom/easytech/wc2/SaveGuardian;->SAVE_NAMES:[Ljava/lang/String;

    array-length v1, v4

    const/4 v0, 0x0

    :goto_loop
    if-ge v0, v1, :cond_done

    aget-object v5, v4, v0

    new-instance v6, Ljava/io/File;

    invoke-direct {v6, v2, v5}, Ljava/io/File;-><init>(Ljava/io/File;Ljava/lang/String;)V

    invoke-virtual {v6}, Ljava/io/File;->exists()Z

    move-result v7

    if-nez v7, :cond_process

    const-string v8, "commander.sav"

    invoke-virtual {v8, v5}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z

    move-result v7

    if-eqz v7, :cond_next

    :cond_process
    new-instance v8, Ljava/lang/StringBuilder;

    invoke-direct {v8}, Ljava/lang/StringBuilder;-><init>()V

    invoke-virtual {v8, v5}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    const-string v7, ".bak"

    invoke-virtual {v8, v7}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    invoke-virtual {v8}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;

    move-result-object v8

    new-instance v7, Ljava/io/File;

    invoke-direct {v7, v3, v8}, Ljava/io/File;-><init>(Ljava/io/File;Ljava/lang/String;)V

    const/4 v8, 0x0

    invoke-static {p0, v6, v7, v8, v5}, Lcom/easytech/wc2/SaveGuardian;->backupOrRestore(Landroid/content/Context;Ljava/io/File;Ljava/io/File;Ljava/io/File;Ljava/lang/String;)V

    :cond_next
    add-int/lit8 v0, v0, 0x1

    goto :goto_loop
    :try_end_1
    .catchall {:try_start_1 .. :try_end_1} :catchall_0

    :cond_done
    monitor-exit v9

    return-void

    :catchall_0
    move-exception v8

    monitor-exit v9

    throw v8
.end method

.method private static writeAtomicWithSync(Ljava/io/File;[B)Z
    .locals 7

    const/4 v0, 0x0

    const/4 v1, 0x0

    const/4 v5, 0x0

    if-eqz p0, :cond_false

    if-eqz p1, :cond_false

    :try_start_0
    invoke-virtual {p0}, Ljava/io/File;->getParentFile()Ljava/io/File;

    move-result-object v2

    if-eqz v2, :cond_no_parent

    invoke-virtual {v2}, Ljava/io/File;->mkdirs()Z

    :cond_no_parent
    new-instance v2, Ljava/lang/StringBuilder;

    invoke-direct {v2}, Ljava/lang/StringBuilder;-><init>()V

    invoke-virtual {p0}, Ljava/io/File;->getAbsolutePath()Ljava/lang/String;

    move-result-object v3

    invoke-virtual {v2, v3}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    const-string v3, ".tmp"

    invoke-virtual {v2, v3}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    invoke-virtual {v2}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;

    move-result-object v3

    new-instance v2, Ljava/io/File;

    invoke-direct {v2, v3}, Ljava/io/File;-><init>(Ljava/lang/String;)V

    move-object v1, v2

    new-instance v6, Ljava/io/FileOutputStream;

    invoke-direct {v6, v1}, Ljava/io/FileOutputStream;-><init>(Ljava/io/File;)V

    move-object v0, v6

    invoke-virtual {v0, p1}, Ljava/io/FileOutputStream;->write([B)V

    invoke-virtual {v0}, Ljava/io/FileOutputStream;->flush()V

    invoke-virtual {v0}, Ljava/io/FileOutputStream;->getFD()Ljava/io/FileDescriptor;

    move-result-object v2

    invoke-virtual {v2}, Ljava/io/FileDescriptor;->sync()V

    invoke-virtual {v0}, Ljava/io/FileOutputStream;->close()V

    const/4 v0, 0x0

    invoke-virtual {v1, p0}, Ljava/io/File;->renameTo(Ljava/io/File;)Z

    move-result v5

    if-nez v5, :cond_ok

    invoke-virtual {p0}, Ljava/io/File;->delete()Z

    invoke-virtual {v1, p0}, Ljava/io/File;->renameTo(Ljava/io/File;)Z

    move-result v5

    if-nez v5, :cond_ok

    invoke-virtual {v1}, Ljava/io/File;->delete()Z

    const/4 v5, 0x0

    return v5

    :cond_ok
    const/4 v5, 0x1

    return v5
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    :catch_0
    move-exception v4

    if-eqz v0, :cond_del_tmp

    :try_start_1
    invoke-virtual {v0}, Ljava/io/FileOutputStream;->close()V
    :try_end_1
    .catch Ljava/lang/Throwable; {:try_start_1 .. :try_end_1} :catch_c1

    goto :goto_c1

    :catch_c1
    move-exception v4

    :goto_c1
    :cond_del_tmp
    if-eqz v1, :cond_false

    :try_start_2
    invoke-virtual {v1}, Ljava/io/File;->delete()Z
    :try_end_2
    .catch Ljava/lang/Throwable; {:try_start_2 .. :try_end_2} :catch_c2

    goto :goto_c2

    :catch_c2
    move-exception v4

    :goto_c2
    :cond_false
    const/4 v5, 0x0

    return v5
.end method
"""


# ---------------------------------------------------------------------------
# 4. Wc2Activity.smali surgical hooks
# ---------------------------------------------------------------------------

def patch_wc2_activity() -> list[str]:
    if not WC2_ACTIVITY.exists():
        return [f"[{WC2_ACTIVITY}] REFUSING — file missing"]

    text, newline = _read_preserving_newlines(WC2_ACTIVITY)
    msgs: list[str] = []
    changed = False

    # 4a) Make AddMedal(I)V public so SaveGuardian can invoke it.
    if ".method public static native AddMedal(I)V" in text:
        msgs.append("[Wc2Activity.smali] AddMedal already public")
    elif ".method private static native AddMedal(I)V" in text:
        text = text.replace(
            ".method private static native AddMedal(I)V",
            ".method public static native AddMedal(I)V",
            1,
        )
        changed = True
        msgs.append("[Wc2Activity.smali] made AddMedal(I)V public")
    else:
        return ["[Wc2Activity.smali] REFUSING — AddMedal(I)V not found"]

    # 4b) Gate playEffect() with SaveGuardian.muteEffectOnce
    pe_re = re.compile(
        r"(?ms)(^\.method public static playEffect\(Ljava/lang/String;\)I\n)(?P<body>.*?)(^\.end method\n)"
    )
    m = pe_re.search(text)
    if m is None:
        return ["[Wc2Activity.smali] REFUSING — playEffect(Ljava/lang/String;)I not found"]
    body = m.group("body")
    if "SaveGuardian;->muteEffectOnce:Z" in body:
        msgs.append("[Wc2Activity.smali] playEffect mute gate already patched")
    else:
        loc_m = re.search(r"(?m)^[ \t]*\.locals\s+\d+\s*$", body)
        if loc_m is None:
            return ["[Wc2Activity.smali] REFUSING — .locals in playEffect() not found"]
        gate = (
            f"\n    {MARKER}\n"
            "    sget-boolean v0, Lcom/easytech/wc2/SaveGuardian;->muteEffectOnce:Z\n\n"
            "    if-eqz v0, :cond_sg_play\n\n"
            "    const/4 v0, 0x0\n\n"
            "    sput-boolean v0, Lcom/easytech/wc2/SaveGuardian;->muteEffectOnce:Z\n\n"
            "    return v0\n\n"
            "    :cond_sg_play\n"
        )
        new_body = body[: loc_m.end()] + gate + body[loc_m.end() :]
        text = text[: m.start("body")] + new_body + text[m.end("body") :]
        changed = True
        msgs.append("[Wc2Activity.smali] patched playEffect() mute gate")

    # 4c) Hook MainMenuLoaded() before return-void -> SaveGuardian.onMainMenuLoaded()
    mm_re = re.compile(
        r"(?ms)(^\.method public static MainMenuLoaded\(\)V\n)(?P<body>.*?)(^\.end method\n)"
    )
    m = mm_re.search(text)
    if m is None:
        return ["[Wc2Activity.smali] REFUSING — MainMenuLoaded() not found"]
    body = m.group("body")
    if "SaveGuardian;->onMainMenuLoaded()V" in body:
        msgs.append("[Wc2Activity.smali] MainMenuLoaded hook already patched")
    else:
        ret_m = re.search(r"(?m)^([ \t]*)return-void\s*$", body)
        if ret_m is None:
            return ["[Wc2Activity.smali] REFUSING — return-void in MainMenuLoaded() not found"]
        hook = (
            f"    {MARKER}\n"
            "    invoke-static {}, Lcom/easytech/wc2/SaveGuardian;->onMainMenuLoaded()V\n\n"
        )
        new_body = body[: ret_m.start()] + hook + body[ret_m.start() :]
        text = text[: m.start("body")] + new_body + text[m.end("body") :]
        changed = True
        msgs.append("[Wc2Activity.smali] hooked MainMenuLoaded() -> SaveGuardian.onMainMenuLoaded()")

    # 4d) Redirect setPackageName() dataDir -> SaveGuardian.prepareSaveDir(ctx, legacyDataDir)
    sp_re = re.compile(
        r"(?ms)(^\.method protected setPackageName\(Landroid/content/Context;Ljava/lang/String;\)V\n)(?P<body>.*?)(^\.end method\n)"
    )
    m = sp_re.search(text)
    if m is None:
        return ["[Wc2Activity.smali] REFUSING — setPackageName() not found"]
    body = m.group("body")
    if "SaveGuardian;->prepareSaveDir(" in body:
        msgs.append("[Wc2Activity.smali] setPackageName save dir already patched")
    else:
        target = "    iget-object p2, p2, Landroid/content/pm/ApplicationInfo;->dataDir:Ljava/lang/String;\n"
        if target not in body:
            return ["[Wc2Activity.smali] REFUSING — dataDir load in setPackageName() not found"]
        replacement = (
            target
            + f"\n    {MARKER}\n"
            + "    invoke-static {p1, p2}, Lcom/easytech/wc2/SaveGuardian;->prepareSaveDir(Landroid/content/Context;Ljava/lang/String;)Ljava/lang/String;\n\n"
            + "    move-result-object p2\n"
        )
        new_body = body.replace(target, replacement, 1)
        text = text[: m.start("body")] + new_body + text[m.end("body") :]
        changed = True
        msgs.append("[Wc2Activity.smali] redirected setPackageName() via SaveGuardian.prepareSaveDir()")

    # 4e) Synchronize onDestroy() and onPause() GLThread saves via SaveGuardian.runOnGLAndBackup()
    for method_name in ("onDestroy", "onPause"):
        lc_re = re.compile(
            rf"(?ms)(^\.method protected {method_name}\(\)V\n)(?P<body>.*?)(^\.end method\n)"
        )
        m = lc_re.search(text)
        if m is None:
            return [f"[Wc2Activity.smali] REFUSING — {method_name}() not found"]
        body = m.group("body")
        if "SaveGuardian;->runOnGLAndBackup(" in body:
            msgs.append(f"[Wc2Activity.smali] {method_name}() already patched")
            continue
        q_call = "    invoke-virtual {v0, v1}, Landroid/opengl/GLSurfaceView;->queueEvent(Ljava/lang/Runnable;)V\n"
        if q_call not in body:
            return [f"[Wc2Activity.smali] REFUSING — queueEvent call in {method_name}() not found"]
        sync_call = (
            f"    {MARKER}\n"
            "    invoke-static {p0, v0, v1}, Lcom/easytech/wc2/SaveGuardian;->runOnGLAndBackup(Landroid/content/Context;Landroid/opengl/GLSurfaceView;Ljava/lang/Runnable;)V\n"
        )
        new_body = body.replace(q_call, sync_call, 1)
        text = text[: m.start("body")] + new_body + text[m.end("body") :]
        changed = True
        msgs.append(f"[Wc2Activity.smali] patched {method_name}() -> SaveGuardian.runOnGLAndBackup()")

    if changed:
        _write_preserving_newlines(WC2_ACTIVITY, text, newline)

    return msgs


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    results: list[str] = []
    results.append(patch_manifest())
    for p in NATIVE_PATCHES:
        results.append(apply_native(p))
    results.append(_write_smali_if_changed(LATCH_RUNNABLE, LATCH_RUNNABLE_SMALI))
    results.append(_write_smali_if_changed(SAVE_GUARDIAN, SAVE_GUARDIAN_SMALI))
    results.extend(patch_wc2_activity())

    rc = 0
    for line in results:
        print(line)
        if "REFUSING" in line:
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
