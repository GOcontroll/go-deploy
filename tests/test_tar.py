"""Safe extraction of the legacy tarball: with tarfile's 'data' filter and by hand (Python < 3.12)."""

import io
import os
import tarfile
import tempfile
import unittest
import warnings
from unittest import mock

import support

gd = support.go_deploy()


def member(name, kind=tarfile.REGTYPE, data=b"", mode=0o644, linkname=""):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.linkname = linkname
    info.uid, info.gid, info.uname, info.gname = 1000, 1000, "builder", "builder"
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    return info, data


def make_tar(path, members):
    with tarfile.open(path, "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if info.isfile() else None)


GOOD = [
    member("files", tarfile.DIRTYPE, mode=0o755),
    member("files/post-install.sh", data=b"#!/bin/bash\necho ok\n", mode=0o4755),
    member("files/GOcontroll_Linux.elf", data=b"\x7fELF", mode=0o777),
    member("./files/flows.json", data=b"[]"),
]

BAD = {
    "absolute": member("/etc/cron.d/evil", data=b"x"),
    "dotdot": member("../evil", data=b"x"),
    "dotdot inside": member("files/../../evil", data=b"x"),
    "symlink": member("files/link", tarfile.SYMTYPE, linkname="/etc/shadow"),
    "relative symlink": member("files/link", tarfile.SYMTYPE, linkname="post-install.sh"),
    "hardlink": member("files/hard", tarfile.LNKTYPE, linkname="files/post-install.sh"),
    "character device": member("files/dev", tarfile.CHRTYPE),
    "block device": member("files/blk", tarfile.BLKTYPE),
    "fifo": member("files/fifo", tarfile.FIFOTYPE),
    "drive": member("C:/evil", data=b"x"),
}


class MemberTests(unittest.TestCase):
    def test_good_members(self):
        for info, _data in GOOD:
            self.assertIsNone(gd.tar_member_problem(info), info.name)

    def test_bad_members(self):
        for label, (info, _data) in BAD.items():
            self.assertIsNotNone(gd.tar_member_problem(info), label)

    def test_sanitised_member(self):
        info, _ = member("files/x", data=b"x", mode=0o4777)
        clean = gd._sanitised_member(info)
        self.assertEqual(clean.mode, 0o755)
        self.assertEqual((clean.uid, clean.gid, clean.uname, clean.gname), (0, 0, "", ""))
        self.assertEqual(info.mode, 0o4777)  # the original is untouched
        info, _ = member("files/y", data=b"x", mode=0o066)
        self.assertEqual(gd._sanitised_member(info).mode, 0o644)


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tar = os.path.join(self.tmp.name, "update.tar.gz")
        self.dest = os.path.join(self.tmp.name, "x")
        os.mkdir(self.dest)

    def tearDown(self):
        self.tmp.cleanup()

    def paths(self):
        found = []
        for base, dirs, files in os.walk(self.tmp.name):
            found += [os.path.relpath(os.path.join(base, n), self.tmp.name) for n in dirs + files]
        return sorted(p.replace(os.sep, "/") for p in found)

    def check_good(self):
        make_tar(self.tar, GOOD)
        self.assertEqual(gd.safe_extract(self.tar, self.dest), 4)
        with open(os.path.join(self.dest, "files", "post-install.sh"), "rb") as f:
            self.assertEqual(f.read(), b"#!/bin/bash\necho ok\n")
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "files", "flows.json")))
        if os.name == "posix":
            mode = os.stat(os.path.join(self.dest, "files", "post-install.sh")).st_mode & 0o7777
            self.assertEqual(mode, 0o755)  # no setuid
            mode = os.stat(os.path.join(self.dest, "files", "GOcontroll_Linux.elf")).st_mode & 0o7777
            self.assertEqual(mode & 0o022, 0)  # no write for group or others

    def check_bad(self):
        for label, bad in BAD.items():
            make_tar(self.tar, GOOD + [bad])
            with self.assertRaises(gd.UnsafeArchive, msg=label):
                gd.safe_extract(self.tar, self.dest)
            # refused before anything was extracted
            self.assertEqual(self.paths(), ["update.tar.gz", "x"], label)

    def test_with_the_data_filter(self):
        if not hasattr(tarfile, "data_filter"):
            self.skipTest("this Python has no tarfile.data_filter")
        with mock.patch.object(gd, "_tar_has_data_filter", return_value=True):
            self.check_good()

    def test_by_hand_as_on_python_3_9(self):
        with mock.patch.object(gd, "_tar_has_data_filter", return_value=False), warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # 3.12/3.13 warn without a filter
            self.check_good()

    def test_bad_archives_with_the_data_filter(self):
        if not hasattr(tarfile, "data_filter"):
            self.skipTest("this Python has no tarfile.data_filter")
        with mock.patch.object(gd, "_tar_has_data_filter", return_value=True):
            self.check_bad()

    def test_bad_archives_by_hand(self):
        with mock.patch.object(gd, "_tar_has_data_filter", return_value=False):
            self.check_bad()

    def test_too_many_members(self):
        make_tar(self.tar, GOOD)
        with mock.patch.object(gd, "MAX_ARCHIVE_MEMBERS", 2):
            with self.assertRaisesRegex(gd.UnsafeArchive, "too large"):
                gd.safe_extract(self.tar, self.dest)


if __name__ == "__main__":
    unittest.main()
