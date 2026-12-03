#!/usr/bin/env python3
"""
Give the player a 999,999,999 medal balance without 32-bit int overflow.

Why not call AddMedal(1_000_000_000) unconditionally inside MainMenuLoaded()?
Because the engine invokes Wc2Activity.MainMenuLoaded() on *every* entry into
the main menu (including after finishing/exiting each battle). Unbounded
additions overflow signed 32-bit int32 after just three menu visits, turning
m_nMedal negative and breaking commander/medal upgrade checks.

Instead, MainMenuLoaded() calls Wc2Activity.ensureInfiniteMedals(), which
reads the current balance from commander.sav (checking getFilesDir() first,
then legacy dataDir):
  - if balance is already in [100_000_000 .. 1_500_000_000], it does nothing
    (no audio spam, no unnecessary disk rewrite);
  - otherwise (fresh save, low balance, or previously overflowed negative
    balance) it computes `delta = 999_999_999 - cur` and calls AddMedal(delta)
    to bring the balance cleanly to 999,999,999.

Idempotent: re-running upgrades any legacy infinite_money.py patch and leaves
an already-patched smali file untouched.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SMALI = ROOT / "smali" / "com" / "easytech" / "wc2" / "Wc2Activity.smali"

MARKER = "# infinite_money.py v2"
LEGACY_MARKER = "# infinite_money.py"

MAIN_MENU_SNIPPET = f"""
    {MARKER}
    invoke-static {{}}, Lcom/easytech/wc2/Wc2Activity;->ensureInfiniteMedals()V
"""

HELPER_METHODS = """.method private static ensureInfiniteMedals()V
    .locals 5

    invoke-static {}, Lcom/easytech/wc2/Wc2Activity;->GetContext()Landroid/content/Context;

    move-result-object v0

    if-nez v0, :cond_ctx_ok

    return-void

    :cond_ctx_ok
    const-string v2, "commander.sav"

    const/4 v1, 0x0

    invoke-virtual {v0}, Landroid/content/Context;->getFilesDir()Ljava/io/File;

    move-result-object v0

    if-eqz v0, :cond_try_legacy

    new-instance v1, Ljava/io/File;

    invoke-direct {v1, v0, v2}, Ljava/io/File;-><init>(Ljava/io/File;Ljava/lang/String;)V

    invoke-static {v1}, Lcom/easytech/wc2/Wc2Activity;->readSavedMedals(Ljava/io/File;)Ljava/lang/Integer;

    move-result-object v1

    :cond_try_legacy
    if-nez v1, :cond_have_saved

    invoke-static {}, Lcom/easytech/wc2/Wc2Activity;->GetGameActivity()Lcom/easytech/wc2/Wc2Activity;

    move-result-object v0

    if-eqz v0, :cond_have_saved

    iget-object v0, v0, Lcom/easytech/wc2/Wc2Activity;->mApplicationInfo:Landroid/content/pm/ApplicationInfo;

    if-eqz v0, :cond_have_saved

    iget-object v0, v0, Landroid/content/pm/ApplicationInfo;->dataDir:Ljava/lang/String;

    if-eqz v0, :cond_have_saved

    new-instance v1, Ljava/io/File;

    invoke-direct {v1, v0, v2}, Ljava/io/File;-><init>(Ljava/lang/String;Ljava/lang/String;)V

    invoke-static {v1}, Lcom/easytech/wc2/Wc2Activity;->readSavedMedals(Ljava/io/File;)Ljava/lang/Integer;

    move-result-object v1

    :cond_have_saved
    if-eqz v1, :cond_default_bal

    invoke-virtual {v1}, Ljava/lang/Integer;->intValue()I

    move-result v3

    goto :goto_check_range

    :cond_default_bal
    const/16 v3, 0x32

    :goto_check_range
    const v4, 0x5f5e100

    if-lt v3, v4, :cond_apply_fix

    const v4, 0x59682f00

    if-le v3, v4, :cond_done

    :cond_apply_fix
    const v4, 0x3b9ac9ff

    sub-int v3, v4, v3

    invoke-static {v3}, Lcom/easytech/wc2/Wc2Activity;->AddMedal(I)V

    :cond_done
    return-void
.end method

.method private static readSavedMedals(Ljava/io/File;)Ljava/lang/Integer;
    .locals 7

    const/4 v0, 0x0

    if-eqz p0, :cond_null

    invoke-virtual {p0}, Ljava/io/File;->exists()Z

    move-result v2

    if-eqz v2, :cond_null

    invoke-virtual {p0}, Ljava/io/File;->length()J

    move-result-wide v4

    const-wide/16 v2, 0x17c

    cmp-long v2, v4, v2

    if-nez v2, :cond_null

    :try_start_0
    new-instance v6, Ljava/io/FileInputStream;

    invoke-direct {v6, p0}, Ljava/io/FileInputStream;-><init>(Ljava/io/File;)V
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    move-object v0, v6

    :try_start_1
    const/16 v2, 0x10

    new-array v1, v2, [B

    const/4 v2, 0x0

    const/16 v3, 0x10

    invoke-virtual {v0, v1, v2, v3}, Ljava/io/FileInputStream;->read([BII)I

    move-result v2
    :try_end_1
    .catch Ljava/lang/Throwable; {:try_start_1 .. :try_end_1} :catch_0

    :try_start_2
    invoke-virtual {v0}, Ljava/io/FileInputStream;->close()V
    :try_end_2
    .catch Ljava/lang/Throwable; {:try_start_2 .. :try_end_2} :catch_close1

    goto :goto_after_close1

    :catch_close1
    move-exception v6

    :goto_after_close1
    const/16 v3, 0x10

    if-ne v2, v3, :cond_null

    const/4 v2, 0x0

    aget-byte v2, v1, v2

    const/16 v3, 0x59

    if-ne v2, v3, :cond_null

    const/4 v2, 0x1

    aget-byte v2, v1, v2

    const/16 v3, 0x53

    if-ne v2, v3, :cond_null

    const/4 v2, 0x2

    aget-byte v2, v1, v2

    const/16 v3, 0x41

    if-ne v2, v3, :cond_null

    const/4 v2, 0x3

    aget-byte v2, v1, v2

    const/16 v3, 0x45

    if-ne v2, v3, :cond_null

    const/4 v2, 0x4

    aget-byte v2, v1, v2

    const/4 v3, 0x1

    if-ne v2, v3, :cond_null

    const/16 v2, 0xc

    aget-byte v2, v1, v2

    and-int/lit16 v2, v2, 0xff

    const/16 v3, 0xd

    aget-byte v3, v1, v3

    and-int/lit16 v3, v3, 0xff

    shl-int/lit8 v3, v3, 0x8

    or-int/2addr v2, v3

    const/16 v3, 0xe

    aget-byte v3, v1, v3

    and-int/lit16 v3, v3, 0xff

    shl-int/lit8 v3, v3, 0x10

    or-int/2addr v2, v3

    const/16 v3, 0xf

    aget-byte v3, v1, v3

    shl-int/lit8 v3, v3, 0x18

    or-int/2addr v2, v3

    invoke-static {v2}, Ljava/lang/Integer;->valueOf(I)Ljava/lang/Integer;

    move-result-object v6

    return-object v6

    :catch_0
    move-exception v6

    if-eqz v0, :cond_null

    :try_start_3
    invoke-virtual {v0}, Ljava/io/FileInputStream;->close()V
    :try_end_3
    .catch Ljava/lang/Throwable; {:try_start_3 .. :try_end_3} :catch_close2

    goto :goto_after_close2

    :catch_close2
    move-exception v6

    :goto_after_close2
    :cond_null
    const/4 v6, 0x0

    return-object v6
.end method
"""

LEGACY_BLOCK_RE = re.compile(
    r"(?:\n[ \t]*# infinite_money\.py\b[^\n]*\n|\n)"
    r"[ \t]*const v0, 0x3b9aca00\s+"
    r"invoke-static \{v0\}, Lcom/easytech/wc2/Wc2Activity;->AddMedal\(I\)V\s+"
    r"(?:const/4 v0, 0x[0-3]\s+"
    r"invoke-static \{v0\}, Lcom/easytech/wc2/Wc2Activity;->PurchaseSuccess\(I\)V\s+){4}",
    re.MULTILINE,
)


def _read_preserving_newlines(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw else "\n"
    return raw.decode("utf-8").replace("\r\n", "\n"), newline


def _write_preserving_newlines(path: Path, text: str, newline: str) -> None:
    out = text.replace("\n", newline) if newline != "\n" else text
    path.write_bytes(out.encode("utf-8"))


def _has_helpers(text: str) -> bool:
    return (
        ".method private static ensureInfiniteMedals()V" in text
        and ".method private static readSavedMedals(Ljava/io/File;)Ljava/lang/Integer;" in text
    )


def patch_main_menu_loaded() -> str:
    if not SMALI.exists():
        return f"[{SMALI}] REFUSING - file missing"

    text, newline = _read_preserving_newlines(SMALI)
    method = re.search(
        r"(?ms)^\.method public static MainMenuLoaded\(\)V\n(?P<body>.*?)^\.end method\n",
        text,
    )
    if method is None:
        return "[Wc2Activity.smali] REFUSING - MainMenuLoaded() not found"

    body = method.group("body")
    if MARKER in body and _has_helpers(text):
        return "[Wc2Activity.smali] already patched (infinite money)"

    # Strip any legacy infinite_money.py block first so upgrades stay clean.
    upgraded_from_legacy = False
    if LEGACY_BLOCK_RE.search(body):
        body = LEGACY_BLOCK_RE.sub("\n", body, count=1)
        upgraded_from_legacy = True
    elif LEGACY_MARKER in body and MARKER not in body:
        return "[Wc2Activity.smali] REFUSING - unrecognized legacy infinite_money block"

    if MARKER not in body:
        locals_match = re.search(r"(?m)^[ \t]*\.locals\s+(\d+)\s*$", body)
        if locals_match is None:
            return "[Wc2Activity.smali] REFUSING - .locals in MainMenuLoaded() not found"
        insert_at = locals_match.end()
        body = body[:insert_at] + MAIN_MENU_SNIPPET + body[insert_at:]

    new_text = text[: method.start("body")] + body + text[method.end("body") :]

    if not _has_helpers(new_text):
        anchor = "# virtual methods\n"
        idx = new_text.find(anchor)
        if idx < 0:
            return "[Wc2Activity.smali] REFUSING - '# virtual methods' anchor not found"
        new_text = new_text[:idx] + HELPER_METHODS + "\n\n" + new_text[idx:]

    _write_preserving_newlines(SMALI, new_text, newline)
    note = "upgraded from legacy" if upgraded_from_legacy else "overflow-safe"
    return f"[Wc2Activity.smali] patched MainMenuLoaded() ({note} infinite money)"


def main() -> int:
    result = patch_main_menu_loaded()
    print(result)
    return 1 if "REFUSING" in result else 0


if __name__ == "__main__":
    sys.exit(main())
