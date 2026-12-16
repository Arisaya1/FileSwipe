"""Tests for the hard-coded never-delete list.  Run:  python -m unittest discover tests"""
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="fileswipe-test-")
os.environ["FILESWIPE_DATA"] = os.path.join(TMP, "data")
spec = importlib.util.spec_from_file_location("server", os.path.join(HERE, "..", "server.py"))
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

def touch(path, data=b"x"):
    with open(path, "wb") as f:
        f.write(data)


PROTECTED = [
    r"C:\pagefile.sys",
    r"D:\pagefile.sys",
    r"C:\hiberfil.sys",
    r"C:\swapfile.sys",
    r"C:\Users\sam\NTUSER.DAT",
    r"C:\Users\sam\ntuser.dat.LOG1",
    r"C:\Users\sam\NTUSER.DAT{53b39e88-18c4-11ea-a811-000d3aa4692b}.TM.blf",
    r"C:\Users\sam\AppData\Local\Microsoft\Windows\UsrClass.dat",
    r"C:\Users\sam\AppData\Local\Packages\CanonicalGroupLimited.Ubuntu_79rhkp1fndgsc\LocalState\ext4.vhdx",
    r"C:\Users\sam\AppData\Local\Docker\wsl\disk\docker_data.vhdx",
    r"D:\Backups\Passwords.KDBX",
    r"C:\Users\sam\Documents\Outlook Files\archive.pst",
    r"E:\BitLocker Recovery Key 1234.BEK",
    r"C:\Users\sam\.ssh\id_ed25519",
    r"C:\Users\sam\.gnupg\private-keys-v1.d\abc.key",
    r"C:\Users\sam\AppData\Roaming\Bitcoin\wallet.dat",
    r"C:\Users\sam\AppData\Roaming\Electrum\wallets\default_wallet",
    r"C:\Users\sam\AppData\Roaming\Mozilla\Firefox\Profiles\x.default\key4.db",
    r"C:\Users\sam\AppData\Local\Google\Chrome\User Data\Default\Login Data",
    r"C:\Users\sam\projects\app\release.keystore",
    r"C:\Users\sam\projects\site\.git\objects\pack\pack-1.pack",
    r"D:\System Volume Information\{3808876b-c176-4e48-b7ae-04046e6cc752}",
    r"D:\$RECYCLE.BIN\S-1-5-21\$RABC.iso",
    r"D:\Games\WindowsApps\Microsoft.Game_1.0\game.pak",
    "/home/sam/.ssh/id_rsa",
]

ORDINARY = [
    r"C:\Users\sam\Downloads\ubuntu-24.04.iso",
    r"C:\Users\sam\Videos\holiday.mp4",
    r"D:\Games\SteamLibrary\steamapps\common\Game\data.pak",
    r"C:\Users\sam\AppData\Local\Temp\installer.tmp",
    r"C:\Users\sam\Documents\my keystore notes.txt",
    r"C:\Users\sam\Documents\pagefile.sys.txt",
    r"C:\Users\sam\Documents\gitlog.zip",
]


class NeverDeleteList(unittest.TestCase):
    def test_protected_paths_are_flagged(self):
        for p in PROTECTED:
            with self.subTest(p=p):
                self.assertIsNotNone(server.never_delete_reason(p))
                self.assertIn("never-delete list", server.protected_reason(p) or "")

    def test_ordinary_files_are_not_flagged(self):
        for p in ORDINARY:
            with self.subTest(p=p):
                self.assertIsNone(server.never_delete_reason(p))

    def test_never_becomes_a_card(self):
        rows = PROTECTED[:-1] + ORDINARY  # last one is a POSIX path, WizTree is Windows-only
        csv = "File Name,Size,Allocated,Modified,Attributes\n" + "".join(
            f'"{p}",{2 * 1024 ** 3},{2 * 1024 ** 3},2026/01/01 00:00:00,32\n' for p in rows)
        raw = io.BytesIO(csv.encode())
        server.parse_csv(server.CountingRaw(raw, len(csv)), len(csv), "test.csv",
                         {"minMB": 1, "order": "size", "skipDownloads": False, "forgetKeeps": True})
        self.assertEqual(server.STATUS["state"], "ready", server.STATUS["error"])
        cards = {c[0] for c in server.CANDS}
        for p in PROTECTED[:-1]:
            self.assertNotIn(p, cards)
        for p in ORDINARY:
            self.assertIn(p, cards)

    def test_skipped_even_if_already_in_an_old_deck(self):
        # a deck imported by an older version could still contain a protected file
        folder = os.path.join(TMP, "old")
        os.makedirs(folder, exist_ok=True)
        bad, ok = os.path.join(folder, "vault.kdbx"), os.path.join(folder, "movie.mp4")
        for f in (bad, ok):
            touch(f)
        server.CANDS[:] = [(bad, 1, "", "", ""), (ok, 1, "", "", "")]
        server.STATE["decisions"] = {}
        self.assertEqual(server.next_card(0)["path"], ok)

    def test_refused_at_delete_time(self):
        # even if it somehow got into the queue, the file must survive
        target = os.path.join(TMP, "secrets.kdbx")
        touch(target, b"do not delete")
        server.CANDS[:] = [(target, 13, "", "", "")]
        server.STATE["decisions"] = {target: "delete"}
        self.assertEqual(server.queue_items(), [])  # hidden from the review queue
        res = server.do_delete(use_recycle=False)
        self.assertTrue(os.path.exists(target))
        self.assertEqual(res["deleted"], [])
        # and the last-moment check in do_delete blocks it even if the queue did list it
        real = server.queue_items
        server.queue_items = lambda: [{"path": target, "name": "secrets.kdbx", "folder": TMP, "size": 13}]
        try:
            res = server.do_delete(use_recycle=False)
        finally:
            server.queue_items = real
        self.assertTrue(os.path.exists(target))
        self.assertEqual(res["deleted"], [])
        self.assertIn("never-delete list", res["failed"][0]["error"])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
