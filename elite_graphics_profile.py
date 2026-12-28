"""Staged, reversible graphics quality patch for Elite Dangerous (Windows).

Default/read-only mode is --dry-run. Never launches, closes, or controls the game.
The actual active custom profile MUST be confirmed in the in-game Graphics menu
before exiting gracefully. Settings.xml and StartPreset.start are preserved:
their meaning when they disagree with Custom.4.5.fxcfg has not been verified.
"""
from pathlib import Path
import argparse
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET


FILES = ("Custom.4.5.fxcfg", "DisplaySettings.xml", "Settings.xml",
         "StartPreset.start", "GraphicsConfigurationOverride.xml")
CUSTOM = FILES[0]
# These values are copied selectively from installed Odyssey OptionDefaults/Mid.fxcfg.
QUALITY = {
    "TextureQualityEx": 1,
    "DirectionalShadowQuality": 2,
    "SpotShadowQuality": 2,
    "AOQuality": 1,
    "MaterialQuality": 1,
    "EnvironmentQuality": 1,
    "FXQuality": 1,
    "ParticleEffectsQuality": 1,
    "TerrainQuality": 1,
    "SurfaceMaterialQuality": 1,
    "VolumetricsQuality": 1,
}


class Rejected(ValueError):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_profile(root):
    root = Path(root)
    result = {}
    for name in FILES:
        path = root / name
        if not path.is_file() or path.is_symlink():
            raise Rejected(f"expected regular profile file {name}")
        result[name] = path.read_bytes()
    return result


def xml(data):
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise Rejected("malformed graphics XML") from exc


def value(root, tag):
    nodes = root.findall(tag)
    if len(nodes) != 1 or nodes[0].text is None:
        raise Rejected(f"missing or duplicate {tag}")
    return nodes[0].text.strip()


def layout(profile):
    display = xml(profile["DisplaySettings.xml"])
    settings = xml(profile["Settings.xml"])
    custom = xml(profile[CUSTOM])
    return {
        "width": value(display, "ScreenWidth"),
        "height": value(display, "ScreenHeight"),
        "fullscreen": value(display,"FullScreen"),
        "fps_cap": value(display,"MaxFramesPerSecond"),
        "fov": value(settings,"FOV"),
        "humanoid_fov": value(settings,"HumanoidFOV"),
        "gamma": value(settings,"GammaOffset"),
        "disable_gui_effects": value(settings,"DisableGuiEffects"),
        "disable_camera_shake": value(settings,"DisableCameraShake"),
        "aa": value(custom,"AAMode"),
        "ssaa": value(custom,"SSAAMultiplier"),
        "gui_colour_quality": value(custom,"GUIColourQuality"),
        "resolution_setting": value(custom,"ResolutionSetting"),
    }


def plan(profile):
    before_layout = layout(profile)
    if ((before_layout["width"],before_layout["height"]) != ("2560","1600")
            or before_layout["fov"] != "57.609428"):
        raise Rejected("display/FOV differs from calibrated profile; inspect before applying")
    source = profile[CUSTOM]
    root = xml(source)
    if (root.tag != "Root" or root.get("PresetName") != "Custom"
            or root.get("MajorVersion") != "4" or root.get("MinorVersion") != "5"):
        raise Rejected("unexpected custom graphics profile version")
    changes = {}
    patched = source
    for name, wanted in QUALITY.items():
        current = value(root, name)
        if not re.fullmatch(r"[0-9]+", current):
            raise Rejected(f"unsupported value {name}={current}")
        # Never increase settings if the user already reduced them.
        target = min(int(current), wanted)
        if target == int(current):
            continue
        tag = re.escape(name.encode("ascii"))
        pattern = rb"(<" + tag + rb">\s*)[0-9]+(\s*</" + tag + rb">)"
        patched, count = re.subn(pattern,lambda m:m.group(1)+str(target).encode()+m.group(2),patched)
        if count != 1:
            raise Rejected(f"cannot patch exactly one {name}")
        changes[name] = {"from":int(current),"to":target}
    after_profile = dict(profile)
    after_profile[CUSTOM] = patched
    if layout(after_profile)!=before_layout:
        raise Rejected("calibrated layout changed")
    old_nodes = [(e.tag,e.text,e.attrib) for e in root]
    new_nodes = [(e.tag,e.text,e.attrib) for e in xml(patched)]
    if [(t,v,a) for t,v,a in old_nodes if t not in QUALITY] != [
            (t,v,a) for t,v,a in new_nodes if t not in QUALITY]:
        raise Rejected("unexpected quality patch effect")
    summary = {"changes":changes,"layout":before_layout,
               "settings_preset":value(xml(profile["Settings.xml"]),"PresetName"),
               "start_preset":profile["StartPreset.start"].decode("utf-8-sig").strip(),
               "custom_profile":root.get("PresetName"),
               "original_sha256":sha(source),"patched_sha256":sha(patched),
               "warning":"Confirm Custom is active in Graphics UI; selectors are preserved."}
    return patched,summary


def ensure_game_exited():
    if os.name!="nt":
        raise Rejected("game process verification requires Windows")
    try:
        result=subprocess.run(["tasklist","/FO","CSV","/NH"],capture_output=True,
                              text=True,encoding="utf-8",errors="replace",timeout=10)
        if result.returncode or not result.stdout.strip():
            raise Rejected("cannot verify game process list")
        rows=list(csv.reader(io.StringIO(result.stdout)))
        if not any(len(r)>=2 and r[1].isdigit() for r in rows):
            raise Rejected("cannot parse process list")
        if any(r and r[0].casefold() in ("elitedangerous64.exe","elitedangerous32.exe","elitedangerous.exe") for r in rows):
            raise Rejected("Elite Dangerous is running; exit gracefully first")
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise Rejected("cannot verify game process list") from exc


def atomic_write(path,data):
    temp=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as handle:
            temp=Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp,path)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def apply_profile(root, backup, *, custom_confirmed=False, check_exit=ensure_game_exited):
    if not custom_confirmed:
        raise Rejected("confirm Custom is active in the actual game UI before graceful exit")
    check_exit()
    root,backup=Path(root),Path(backup)
    original=read_profile(root)
    patched,summary=plan(original)
    if not summary["changes"]:
        raise Rejected("no quality changes needed")
    if backup.exists():
        raise Rejected("backup directory already exists; choose a fresh path")
    backup.mkdir(parents=True)
    for name,data in original.items():
        (backup/name).write_bytes(data)
    manifest={"version":1,"profile_root":str(root.resolve()),
              "original":{name:sha(data) for name,data in original.items()},
              "patched_custom":sha(patched),"layout":summary["layout"]}
    (backup/"manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    if any((backup/name).read_bytes()!=original[name] for name in FILES):
        raise Rejected("backup integrity mismatch")
    # Recheck both the game and all files immediately before modifying one file.
    check_exit()
    if read_profile(root)!=original:
        raise Rejected("profile changed during backup; stop")
    atomic_write(root/CUSTOM,patched)
    validate_profile(root,backup)
    return summary


def read_manifest(root,backup):
    root,backup=Path(root),Path(backup)
    manifest=json.loads((backup/"manifest.json").read_text(encoding="utf-8"))
    if (manifest.get("version")!=1 or manifest.get("profile_root")!=str(root.resolve())
            or set(manifest.get("original",{}))!=set(FILES)):
        raise Rejected("backup manifest belongs to another profile")
    original=read_profile(backup)
    if any(sha(original[name])!=manifest["original"][name] for name in FILES):
        raise Rejected("backup checksum mismatch")
    return manifest,original


def validate_profile(root,backup):
    manifest,original=read_manifest(root,backup)
    current=read_profile(root)
    if sha(current[CUSTOM])!=manifest["patched_custom"]:
        raise Rejected("custom file changed; compare actual game menu before continuing")
    if any(current[name]!=original[name] for name in FILES if name!=CUSTOM):
        raise Rejected("other graphics files changed; inspect display/calibration")
    if layout(current)!=manifest["layout"]:
        raise Rejected("calibrated display or HUD settings changed")
    return {"status":"patched_files_verified","layout":layout(current),
            "note":"Actual active in-game Custom settings and VRAM still require post-restart verification."}


def restore_profile(root,backup,*,check_exit=ensure_game_exited):
    check_exit()
    manifest,original=read_manifest(root,backup)
    root=Path(root)
    current=read_profile(root)
    if sha(current[CUSTOM])!=manifest["patched_custom"]:
        raise Rejected("custom file no longer equals applied patch; do not overwrite later game/user edits")
    check_exit()
    if read_profile(root)!=current:
        raise Rejected("graphics changed during rollback")
    # Only the file we changed is restored. The other four original files
    # remain in the backup, for manual recovery if the game altered them.
    atomic_write(root/CUSTOM,original[CUSTOM])
    if (root/CUSTOM).read_bytes()!=original[CUSTOM]:
        raise Rejected("rollback verification failed")
    return {"status":"custom_restored","sha256":sha(original[CUSTOM]),
            "note":"Other game/user edits were not overwritten."}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    default=Path(os.environ.get("LOCALAPPDATA","."))/"Frontier Developments"/"Elite Dangerous"/"Options"/"Graphics"
    parser.add_argument("--root",type=Path,default=default)
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run",action="store_true")
    modes.add_argument("--apply",action="store_true")
    modes.add_argument("--validate",action="store_true")
    modes.add_argument("--restore",action="store_true")
    parser.add_argument("--backup",type=Path)
    parser.add_argument("--confirm-custom-ui",action="store_true")
    args=parser.parse_args()
    if (args.apply or args.validate or args.restore) and args.backup is None:
        parser.error("--backup is needed")
    try:
        if args.apply:
            result=apply_profile(args.root,args.backup,custom_confirmed=args.confirm_custom_ui)
        elif args.validate:
            result=validate_profile(args.root,args.backup)
        elif args.restore:
            result=restore_profile(args.root,args.backup)
        else:
            _,result=plan(read_profile(args.root))
            result["status"]="dry_run_no_files_changed"
        print(json.dumps(result,indent=2,ensure_ascii=False))
        return 0
    except (Rejected,OSError,ValueError) as exc:
        print(json.dumps({"status":"rejected","reason":str(exc)},ensure_ascii=False))
        return 2


if __name__=="__main__":
    raise SystemExit(main())
