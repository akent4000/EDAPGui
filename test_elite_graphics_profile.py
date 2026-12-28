import tempfile
from pathlib import Path
import unittest
from elite_graphics_profile import *


def fixture(root):
    root.mkdir()
    d={k:b"" for k in FILES}
    d[CUSTOM]=b'<Root PresetName="Custom" MajorVersion="4" MinorVersion="5">'+b"".join(
        f"<{k}>{v+1}</{k}>".encode() for k,v in QUALITY.items())+b"<AAMode>1</AAMode><SSAAMultiplier>1.000000</SSAAMultiplier><GUIColourQuality>0</GUIColourQuality><ResolutionSetting>0</ResolutionSetting></Root>"
    d["DisplaySettings.xml"]=b"<DisplayConfig><ScreenWidth>2560</ScreenWidth><ScreenHeight>1600</ScreenHeight><FullScreen>2</FullScreen><MaxFramesPerSecond>120</MaxFramesPerSecond></DisplayConfig>"
    d["Settings.xml"]=b"<GraphicsOptions><FOV>57.609428</FOV><HumanoidFOV>56.249001</HumanoidFOV><GammaOffset>0.000000</GammaOffset><DisableGuiEffects>true</DisableGuiEffects><DisableCameraShake>true</DisableCameraShake><PresetName>High</PresetName></GraphicsOptions>"
    d["StartPreset.start"]=b"High"
    d["GraphicsConfigurationOverride.xml"]=b"<GraphicsConfig />"
    for name,data in d.items():
        (root/name).write_bytes(data)
    return d


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)/"graphics"
        self.backup=Path(self.temp.name)/"backup"
        self.original=fixture(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_dry_run_no_write_preserves_layout(self):
        patched,summary=plan(read_profile(self.root))
        self.assertEqual(len(summary["changes"]),len(QUALITY))
        self.assertEqual(read_profile(self.root),self.original)
        new=dict(self.original)
        new[CUSTOM]=patched
        self.assertEqual(layout(new),layout(self.original))
        self.assertEqual(summary["settings_preset"],"High")
        self.assertEqual(summary["start_preset"],"High")

    def test_apply_and_rollback(self):
        apply_profile(self.root,self.backup,custom_confirmed=True,check_exit=lambda:None)
        self.assertEqual(read_profile(self.backup),self.original)
        current=read_profile(self.root)
        for k in FILES:
            if k!=CUSTOM:self.assertEqual(current[k],self.original[k])
        self.assertEqual(validate_profile(self.root,self.backup)["status"],"patched_files_verified")
        self.assertEqual(restore_profile(self.root,self.backup,check_exit=lambda:None)["status"],"custom_restored")
        self.assertEqual(read_profile(self.root),self.original)

    def test_no_ack_and_active_game_block(self):
        with self.assertRaises(Rejected):
            apply_profile(self.root,self.backup,check_exit=lambda:None)
        def running():raise Rejected("game still running")
        with self.assertRaises(Rejected):
            apply_profile(self.root,self.backup,custom_confirmed=True,check_exit=running)
        self.assertFalse(self.backup.exists())

    def test_calibration_changed_blocks(self):
        profile=dict(self.original)
        profile["Settings.xml"]=profile["Settings.xml"].replace(b"57.609428",b"60.000")
        with self.assertRaises(Rejected):plan(profile)

    def test_patch_never_increases_existing_low_settings(self):
        profile=dict(self.original)
        profile[CUSTOM]=profile[CUSTOM].replace(b"<TextureQualityEx>2</TextureQualityEx>",b"<TextureQualityEx>0</TextureQualityEx>")
        p,s=plan(profile)
        self.assertNotIn("TextureQualityEx",s["changes"])
        self.assertIn(b"<TextureQualityEx>0</TextureQualityEx>",p)

    def test_tampered_backup_or_later_user_change_blocks(self):
        apply_profile(self.root,self.backup,custom_confirmed=True,check_exit=lambda:None)
        (self.root/CUSTOM).write_bytes((self.root/CUSTOM).read_bytes()+b" ")
        with self.assertRaises(Rejected):restore_profile(self.root,self.backup,check_exit=lambda:None)
        (self.backup/CUSTOM).write_bytes(self.original[CUSTOM]+b" ")
        with self.assertRaises(Rejected):validate_profile(self.root,self.backup)


if __name__=="__main__":
    unittest.main()
