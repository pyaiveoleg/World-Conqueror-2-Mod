# World-Conqueror-2-Mod

My custom World Conqueror 2 mods (package `com.easytech.wc2`, game version
1.3.14). Every change is a small, idempotent Python patch under `patches/`, and
`build_android_apk.py` turns the stock APK into an installable modded one with a
single command — no clicking around in a UI.

## What the mod does

| Feature | Script | ABIs |
|---|---|---|
| Indestructible save persistence + Android 12–16 hardening | `patches/save_persistence_fix.py` | all |
| Overflow-safe infinite medals (`999,999,999`) | `patches/infinite_money.py` | all (smali) |
| All campaign battles unlocked incl. NATO/WTO, no locked visuals | `patches/unlock_all_battles.py` | all |
| Roll back Commander rank & medals (to raise difficulty) | `patches/commander_reset.py` | arm64-v8a only |
| Add your own campaign missions | `patches/add_battle.py` | all |

`wc2.apk` is the unmodified original (stored via Git LFS). `wc2_mod_latest.apk`
is the published modded build (also written directly by `build_android_apk.py`).

## Saves (why progress reset & how `save_persistence_fix.py` stops it)

Stock World Conqueror 2 (and older mods built from it) have several bugs in the
engine and Android lifecycle that combine to wipe saves after reboots, OS/OEM
updates, or background kills:

1. **Kill-mid-write race (`onDestroy() -> System.exit(0)`):** `onPause()`
   queues `nativePause()` onto the `GLSurfaceView` thread without waiting;
   `onDestroy()` queues `nativeDone()` and immediately calls `System.exit(0)`
   (`_exit(0)`) on the UI thread, terminating the GL thread before `stdio`
   buffers flush. Because `ecFile::Open(..., "wb")` uses `O_TRUNC` with no
   `.tmp`+`rename` and no `fsync()`, the save file is left at 0 bytes (even more
   common on F2FS across reboots).
2. **`CCommander::Load()` + `BattleVictory()`:** `Load()` sets `m_bLoaded = 1`
   even on a 0-byte/missing `commander.sav`, so the next `Save()` overwrites it
   with an empty profile. Meanwhile `BattleVictory()` updates campaign stars in
   RAM without calling `CCommander::Save()`.
3. **Background restarts on modern Android/OEM ROMs:** `AndroidManifest.xml`
   only listed `keyboardHidden|orientation|screenSize`, so scheduled Dark Mode,
   Monet palette changes, DPI/window changes, or OxygenOS/ColorOS resolution
   switches triggered `onDestroy() -> System.exit(0)` in the background.
4. **Non-standard save path & JNI `isCopy` bug:** Stock WC2 wrote `.sav` files
   directly into `ApplicationInfo.dataDir` (sandbox root) instead of
   `Context.getFilesDir()` (`.../files`), and `nativeSetPaths` checked the JNI
   `GetStringUTFChars` `isCopy` output flag instead of `str != NULL` (skipping
   `SetDocumentPath()` whenever ART returned `JNI_FALSE`).

`patches/save_persistence_fix.py` fixes all of these across every ABI:

- Moves active saves to `getFilesDir()` (`SaveGuardian.prepareSaveDir()`),
  automatically migrating any existing valid `.sav`/`.cfg` files from the
  legacy `dataDir` root on first launch.
- Awaits GLThread save completion before `onPause()`/`onDestroy()` finish,
  `fsync()`s save files, keeps atomic `.bak` copies under `files/save_backups/`,
  and mirrors `commander.sav` into `SharedPreferences` (`commit()`) — validating
  `"EASY"` v1 headers + file sizes before trusting or backing up any file.
- Flushes `CCommander::Save()` whenever returning to the main menu after a
  battle, hardens `AndroidManifest.xml` (`installLocation="internalOnly"` and
  full `android:configChanges`), and fixes `nativeSetPaths` across all 5 ABIs.

**Practical guidance**
- Keep the mod on **1.3.14** (Play Store **1.3.20** split bundles are a
  different install/package setup).
- **Never change your signing key:** Android wipes `/data/data/com.easytech.wc2`
  if you have to uninstall due to a signature mismatch. Always build with the
  same `wc2.keystore` (created once by `build_android_apk.py`) and update via
  `adb install -r wc2_mod_latest.apk`. *(Note: if upgrading from the older
  pre-`wc2.keystore` `wc2_mod_latest.apk` signed with `CN=Unknown`, Android
  requires a one-time reinstall; all future builds signed with `wc2.keystore`
  update in-place with `adb install -r`.)*

## Build it (the easy way)

```sh
python build_android_apk.py
```

That unpacks `wc2.apk`, applies every patch in `patches/`, repacks (excluding
`*.so.orig` backups), zipaligns and signs (v1+v2+v3), and writes
`wc2_mod_latest.apk`. Then:

```sh
adb install -r wc2_mod_latest.apk
```

### Prerequisites

- **Java (JDK)** — provides `keytool`/`jarsigner` and runs apktool.
- **`apktool.jar`** in the repo root. It is *not* committed (15 MB); grab it
  from <https://apktool.org/> or copy the one bundled with APK Editor Studio.
- **A signer that produces v2/v3 signatures** (required to install on Android
  11+). `build_android_apk.py` picks the best available, in order:
  1. **Android SDK** `zipalign` + `apksigner` (found via `ANDROID_HOME` /
     `ANDROID_SDK_ROOT` / `PATH`). Best option.
  2. **uber-apk-signer** — one self-contained jar, no SDK needed. Download it
     from <https://github.com/patrickfav/uber-apk-signer/releases>, verify it,
     and drop it at `tools/uber-apk-signer.jar` (or pass `--uber PATH`).
  3. **jarsigner** (JDK) — *fallback only*. Produces a v1-only signature that
     will **not** install on Android 11+. Useful for a quick smoke test.

Useful flags: `--signer {auto,android-sdk,uber,jarsigner}`,
`--apk`, `--out`, `--keystore`, `--uber PATH`, `--skip-patches` (reuse the
existing work tree).

## Build it (the manual way)

If you'd rather drive it by hand (e.g. in APK Editor Studio):

1. Install **APK Editor Studio** (<https://qwertycube.com/apk-editor-studio/download/>).
   It bundles apktool, zipalign, and apksigner/jarsigner (V1/V2/V3, all on by default).
2. Unpack: `apktool d wc2.apk -o wc2_unpacked`
3. Make changes. Code lives in the `.smali` and `lib/**/*.so` files; everything
   else is normal APK content. To use these patches, copy the `patches/` folder
   into `wc2_unpacked/` and run the scripts (see order below).
4. Repack: `apktool b wc2_unpacked -o wc2_mod_unsigned.apk`
5. zipalign + sign: open the unsigned APK in APK Editor Studio and click Save
   (zipaligns and signs V1+V2+V3), saving as `wc2_mod_latest.apk`.
6. Install: `adb install -r wc2_mod_latest.apk`

### Patch order

`build_android_apk.py` runs them in this order; do the same if running by hand:

1. `save_persistence_fix.py`
2. `infinite_money.py`
3. `unlock_all_battles.py`
4. `commander_reset.py`
5. `add_battle.py`

Each script is idempotent and refuses to write if the bytes/anchors it expects
aren't there, so re-running is safe. The native patches keep a `*.so.orig`
backup next to each library; `add_battle.py` keys off those backups so you can
change `MISSIONS_TO_ADD` and rebuild without manual cleanup.

### Are the patches independent?

Yes — all five are independent and can be applied in any order or subset. The
order above is just what `build_android_apk.py` happens to use. What each patch
writes to:

| Patch | Touches | Native byte offsets |
|---|---|---|
| `save_persistence_fix.py` | `AndroidManifest.xml`, `Wc2Activity.smali`, `SaveGuardian*.smali`, `lib/<abi>/libworld-conqueror-2.so` | `nativeSetPaths` `isCopy` checks (e.g. `0x52cf0`, `0x52d30` on arm64) |
| `infinite_money.py` | `smali/com/easytech/wc2/Wc2Activity.smali` (Java/Dalvik) | none — no `.so` at all |
| `unlock_all_battles.py` | `lib/<abi>/libworld-conqueror-2.so` | `GUIBattleList::Init`, `GUIMainMenu::Init`, `CMenuState::OnEvent` |
| `commander_reset.py` | `lib/arm64-v8a/libworld-conqueror-2.so` (arm64 only) | `CCommander::*` (`0x5f79x–0x5f91x`) + `GUICommander::SetCommanderInfo` (`0xa58ac`) |
| `add_battle.py` | `assets/*` + `lib/<abi>/libworld-conqueror-2.so` | `GetNumBattles` count knob (`0x63340` on arm64) |

Why they don't collide:

- **`infinite_money.py`** edits `MainMenuLoaded()` (top of method) and adds
  private helpers before `# virtual methods`; **`save_persistence_fix.py`**
  hooks the bottom of `MainMenuLoaded()` plus `AddMedal` visibility,
  `playEffect()`, `setPackageName()`, `onPause()`, `onDestroy()`, and adds
  `SaveGuardian*.smali`, so their smali edits never overlap.
- The four native patchers all open `libworld-conqueror-2.so`, but every byte
  range they write is **disjoint** — on arm64 `save_persistence_fix`
  (`0x52cf0`, `0x52d30`), the commander cluster (`0x5f790–0x5f918`, `0xa58ac`),
  unlock's three gates (`0x833d4`, `0xaa16c`, `0xb4e40`), and add_battle's
  `GetNumBattles` knob (`0x63340`) never overlap, and the same holds on every
  other ABI.
- They share one `*.so.orig` backup, but that's safe regardless of run order:
  `unlock_all_battles.py` / `commander_reset.py` validate against the **live**
  `.so` bytes at their own offsets (the backup is only a snapshot), and
  `add_battle.py` reads pristine bytes from the backup but only at the
  `GetNumBattles` offsets, which no other script ever touches. So the backup
  always holds the right pristine value at the offset each script cares about.

The one caveat: because the backup is shared, deleting `*.so.orig` to reset one
script also drops the safety net for the others. Only delete it when the `.so`
is back to a pristine state (e.g. re-extracted from `wc2.apk`).

See `patches/ADDING_MISSIONS.md` for the full story on adding campaign missions.

## Repo layout

```
wc2.apk                  original APK (Git LFS)
wc2_mod_latest.apk       published modded APK (Git LFS)
build_android_apk.py     one-command build + sign
patches/                 the individual mods (Python) + notes
.gitattributes           routes *.apk through Git LFS
```

Build artifacts (`wc2_unpacked/`, `build/`), tooling (`apktool.jar`, `tools/`) and
your signing key (`wc2.keystore`) are git-ignored.
